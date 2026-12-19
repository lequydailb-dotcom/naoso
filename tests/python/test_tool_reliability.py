"""Chống tái phát: provider nào cũng phải gọi tool thật khi hỏi cron hay dữ liệu đang chạy.

Chạy:
    python tests/run.py tool_reliability
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (đưa server/ vào sys.path, xem _paths.py)
import asyncio
import json
import os

# Vòng tool mặc định gọi model kiểu stream. File này thử logic vòng tool trên nhánh không stream
# (client.post giả, máy chủ trả JSON), nhánh đó vẫn là đường lui. Nhánh stream có
# test_api_stream_vong.py lo.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tool-reliability-')

import engine  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

loi = []


def check(ten, dat):
    print(('ok   ' if dat else 'FAIL ') + ten)
    if not dat:
        loi.append(ten)


def noi(text):
    return [{'role': 'user', 'content': text}]


schedule_tool = [
    {
        'fn': 'naota_schedule',
        'description': 'lịch',
        'schema': {'type': 'object', 'properties': {'op': {'type': 'string'}}},
    }
]
ROUTE = {'naota_schedule': {}}

HOI_DAT_LICH_TU_VAN = (
    'Cái khung hơi xấu và giá trị ưu tiên hỏi đáp quá đắt, liệu thay bằng việc đặt lịch tư vấn '
    '1-1 có ok không?'
)
BAI_DAI = 'Hãy biên tập bài dưới đây thành một bài viết tự nhiên hơn.\n\n' + (
    'Nội dung nói về cách ứng dụng automation để nhắc hẹn khách hàng. ' * 20
)
HUONG_DAN_HUY = 'Viết hướng dẫn về cách hủy reminder trong một ứng dụng'
XOA_CRON_BRAINSTORM = 'Xóa cron brainstorm cách làm việc giúp anh'
CO_FILE_DINH_KEM = (
    '[File đính kèm để ĐỌC (đường dẫn):\n- /tmp/a.txt\n'
    'Mặc định: chỉ đọc file rồi trả lời.]\n\nHuỷ lịch làm việc tại cafe giúp anh'
)

PHAN_LOAI = {
    'can_tool': lambda text: engine._tool_requirement(noi(text), schedule_tool),
    'can_tool_google': lambda text: engine._tool_requirement(
        noi(text), [{'fn': 'naota_search_tools'}]
    ),
    'xem': lambda text: bool(engine._schedule_read_request(noi(text))),
    'tao': lambda text: bool(engine._schedule_create_request(noi(text))),
    'huy': lambda text: bool(engine._schedule_cancel_request(noi(text))),
    'cho_goi_list': lambda text: bool(
        engine._schedule_tool_allowed(noi(text), 'naota_schedule', {'op': 'list'})
    ),
}
# (nhãn, loại, câu người dùng, kết quả mong đợi), đúng thứ tự cũ
CA_Y_DINH = [
    (
        'ý định cron tiếng Việt -> ép đúng naota_schedule',
        'can_tool',
        'Kiểm tra toàn bộ cron/nhắc hẹn đang chạy và lịch thuốc hôm nay',
        'naota_schedule',
    ),
    ('hỏi kiến thức thuần -> không ép tool', 'can_tool', 'Cron expression là gì?', None),
    (
        'dữ liệu Google hiện tại -> ép gọi ít nhất một tool',
        'can_tool_google',
        'Xem Google Tasks hiện có giúp anh',
        'required',
    ),
    (
        'câu chỉ muốn xem lịch -> nhận ra nhánh chỉ đọc',
        'xem',
        'Kiểm tra cron đang chạy và lịch thuốc hôm nay',
        True,
    ),
    (
        'câu tạo lịch -> không bị đẩy nhầm sang nhánh chỉ đọc',
        'xem',
        'Tạo lịch nhắc thuốc lúc 8h',
        False,
    ),
    ('câu tạo nhắc hẹn trực tiếp -> nhận là create', 'tao', 'Tạo lịch nhắc thuốc lúc 8h', True),
    ('câu nhắc sau 30 phút -> nhận là create', 'tao', '30 phút nữa nhắc anh gọi khách', True),
    (
        'bàn chuyện đặt lịch tư vấn -> không phải lệnh tạo lịch Naota',
        'tao',
        HOI_DAT_LICH_TU_VAN,
        False,
    ),
    (
        'bàn chuyện đặt lịch tư vấn -> không ép naota_schedule',
        'can_tool',
        HOI_DAT_LICH_TU_VAN,
        None,
    ),
    (
        'model tự gọi list trong câu tư vấn -> cổng thực thi chặn lại',
        'cho_goi_list',
        HOI_DAT_LICH_TU_VAN,
        False,
    ),
    (
        'hỏi có nên xem lịch nhắc -> không tự đọc kho lịch',
        'xem',
        'Có nên xem lịch nhắc mỗi ngày để tối ưu quy trình không?',
        False,
    ),
    (
        'hỏi ý kiến về việc tạo reminder -> không tự tạo',
        'tao',
        'Tạo reminder như vậy có hợp lý không?',
        False,
    ),
    ('câu XÓA cron -> ép đúng naota_schedule', 'can_tool', XOA_CRON_BRAINSTORM, 'naota_schedule'),
    ('câu XÓA cron -> nhận là thao tác cancel', 'huy', XOA_CRON_BRAINSTORM, True),
    ("câu nối tiếp 'xoá cái vừa báo' -> vẫn là huỷ lịch", 'huy', 'Xóa cái vừa báo đi em', True),
    (
        "câu tự nhiên 'huỷ lịch Làm việc tại cafe' -> đi vào cổng huỷ",
        'huy',
        'Huỷ lịch Làm việc tại cafe sáng nay giúp anh',
        True,
    ),
    (
        "câu 'tắt lịch' không cần chữ cron/reminder -> đi vào cổng huỷ",
        'huy',
        'Tắt lịch Làm việc tại cafe đi em',
        True,
    ),
    (
        'lịch Google Calendar -> cổng reminder không giành lấy',
        'huy',
        'Huỷ lịch họp trên Google Calendar giúp anh',
        False,
    ),
    (
        "bài dài có 'ứng dụng' + 'nhắc hẹn' -> chữ dụng không bị hiểu thành dừng",
        'huy',
        BAI_DAI,
        False,
    ),
    ('câu mô tả ngắn về huỷ reminder -> không phải lệnh huỷ', 'huy', HUONG_DAN_HUY, False),
    (
        "'đừng huỷ lịch' -> không chạy thao tác huỷ",
        'huy',
        'Đừng hủy lịch uống thuốc của anh',
        False,
    ),
    (
        "'tất cả lịch nhắc' -> chữ tất không bị hiểu thành tắt",
        'huy',
        'Tất cả lịch nhắc hẹn hoạt động như thế nào?',
        False,
    ),
    ('bài nội dung không bị ép gọi naota_schedule', 'can_tool', HUONG_DAN_HUY, None),
    (
        "lệnh không dấu 'dung lich' vẫn được nhận",
        'huy',
        'Dung lich lam viec tai cafe giup anh',
        True,
    ),
    ('câu huỷ nằm sau dấu file của dashboard vẫn được nhận', 'huy', CO_FILE_DINH_KEM, True),
]
for nhan, loai, cau, mong_doi in CA_Y_DINH:
    check(nhan, PHAN_LOAI[loai](cau) == mong_doi)


class FakeResponse:
    def __init__(self, data, status=200):
        self.status_code = status
        self.payload = data
        self.text = json.dumps(data)

    def json(self):
        return self.payload


class FakeClient:
    """Đứng thay httpx.AsyncClient: ghi lại từng payload gửi đi, trả lần lượt các câu soạn sẵn."""

    payloads = []
    responses = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        FakeClient.payloads.append(json)
        return FakeClient.responses.pop(0)


def model_noi(*messages):
    """Soạn sẵn các lượt trả lời của model, mỗi lượt một message."""
    FakeClient.payloads = []
    FakeClient.responses = [FakeResponse({'choices': [{'message': m}]}) for m in messages]


async def vong_tool(messages):
    chay = engine._cc_tool_loop(
        'https://fake',
        {},
        'free-model',
        messages,
        schedule_tool,
        ROUTE,
        {},
        'OpenRouter',
    )
    return [ev async for ev in chay]


def co_su_kien(events, kieu, **dieu_kien):
    return any(
        ev.get('type') == kieu and all(chu in ev.get(k, '') for k, chu in dieu_kien.items())
        for ev in events
    )


async def thu_vong_tool():
    client_that, goi_that = engine.httpx.AsyncClient, mcp_client.call_route
    da_goi = []

    async def fake_call(route, name, args):
        da_goi.append((name, dict(args)))
        return 'Lịch thật từ tool'

    engine.httpx.AsyncClient = FakeClient
    mcp_client.call_route = fake_call
    try:
        model_noi({'content': 'Đã đọc lịch thật.'})
        events = await vong_tool(noi('Kiểm tra cron đang chạy và lịch thuốc hôm nay'))
        check(
            'server tự chạy op=list trước khi gọi model',
            any(
                ev.get('type') == 'tool_call' and ev.get('name') == 'naota_schedule'
                for ev in events
            ),
        )
        check(
            'sau lượt list chạy trước, không ép model function-calling nữa',
            'tool_choice' not in FakeClient.payloads[0],
        )
        check(
            'có kết quả tool thì model trả lời được',
            any(ev.get('content') == 'Đã đọc lịch thật.' for ev in events),
        )

        model_noi({'content': 'Tôi đoán là đã tạo.'}, {'content': 'Vẫn không gọi tool.'})
        bo_qua = await vong_tool(noi('Tạo cron nhắc thuốc lúc 8h'))
        lua_chon = FakeClient.payloads[0].get('tool_choice', {})
        check(
            'thao tác tạo vẫn ép tool_choice đích danh naota_schedule',
            lua_chon.get('function', {}).get('name') == 'naota_schedule',
        )
        check(
            'model hai lần bỏ tool -> chặn câu trả lời bịa',
            co_su_kien(bo_qua, 'error', content='bỏ qua tool bắt buộc'),
        )
        check(
            'model bỏ tool thì không phát ra nội dung đoán mò',
            not any(ev.get('type') == 'text' for ev in bo_qua),
        )

        # Dù cổng không ép, model vẫn có thể tự function-call. Cổng cuối phải trả về tool-result
        # "bị chặn" để model sửa lại câu trả lời, nhưng tuyệt đối không động vào kho lịch thật.
        da_goi.clear()
        goi_list = {
            'id': 'call_bad_schedule',
            'type': 'function',
            'function': {'name': 'naota_schedule', 'arguments': '{"op":"list"}'},
        }
        model_noi(
            {'content': '', 'tool_calls': [goi_list]},
            {'content': 'Đây là một phương án offer hợp lý; mình nên cân đối biên lợi nhuận.'},
        )
        bi_chan = await vong_tool(noi(HOI_DAT_LICH_TU_VAN))
        check('function-call lịch sai ý định không được chạy', da_goi == [])
        check(
            'function-call lịch bị chặn không hiện ra như tool đã chạy',
            not any(ev.get('type') == 'tool_call' for ev in bi_chan),
        )
        check(
            'chặn xong, model quay lại trả lời đúng câu hỏi',
            co_su_kien(bi_chan, 'text', content='phương án offer'),
        )
    finally:
        engine.httpx.AsyncClient, mcp_client.call_route = client_that, goi_that


asyncio.run(thu_vong_tool())

DANH_SACH_LICH = (
    'Nhắc hẹn / lịch (kho reminders):\n'
    '- [rem_a] Uống thuốc buổi sáng - 08:00 (lặp cron 0 8 * * *)\n'
    '- [rem_b] Brainstorm cách làm việc quan trọng hôm nay - 09:00 (lặp cron 0 9 * * *)'
)
LIST_ROI_HUY_B = [
    ('naota_schedule', {'op': 'list'}),
    ('naota_schedule', {'op': 'cancel', 'id': 'rem_b'}),
]


async def thu_cong_huy():
    goi_that = mcp_client.call_route
    da_goi = []

    async def kho_co_hai_lich(route, name, args):
        da_goi.append((name, dict(args)))
        op = args.get('op')
        if op == 'list':
            return DANH_SACH_LICH
        if op == 'cancel':
            return f'Đã huỷ nhắc hẹn {args.get("id")}.'
        return 'ERROR: op'

    async def kho_trong(route, name, args):
        return 'Chưa có việc định kỳ hay nhắc hẹn nào.'

    async def cong_huy(text):
        da_goi.clear()
        return await engine.schedule_cancel_gateway(noi(text), schedule_tool, ROUTE)

    mcp_client.call_route = kho_co_hai_lich
    try:
        ket_qua = await cong_huy('Xóa cron brainstorm cách làm việc quan trọng hôm nay')
        check(
            'cổng huỷ chọn đúng cron theo cái tên duy nhất',
            ket_qua.get('handled') and ket_qua.get('id') == 'rem_b',
        )
        check(
            'cổng tự gọi list rồi cancel, không trông vào function-calling',
            da_goi == LIST_ROI_HUY_B,
        )

        ket_qua = await cong_huy('Huỷ lịch Brainstorm cách làm việc quan trọng hôm nay')
        check(
            "cổng huỷ đúng lịch khi người dùng chỉ nói 'huỷ lịch <tên>'",
            ket_qua.get('handled') and ket_qua.get('id') == 'rem_b',
        )
        check('câu huỷ lịch tự nhiên cũng chỉ gọi list rồi cancel', da_goi == LIST_ROI_HUY_B)

        ket_qua = await cong_huy('Xóa cron giúp anh')
        check(
            'nhiều cron mà người dùng không nói rõ cái nào -> không xoá nhầm',
            ket_qua.get('needs_choice')
            and not any(args.get('op') == 'cancel' for _n, args in da_goi),
        )

        mcp_client.call_route = kho_trong
        ket_qua = await cong_huy('Xóa cron giúp anh')
        check(
            'kho lịch trống -> báo là không có, không nói mơ hồ hay thiếu tool',
            ket_qua.get('not_found') and not ket_qua.get('needs_choice'),
        )
    finally:
        mcp_client.call_route = goi_that


asyncio.run(thu_cong_huy())


async def thu_hub_nhan_vault():
    vault = tempfile.mkdtemp(prefix='naota-brain-')
    vault_da_nhan = []
    discover_that = mcp_hub.discover_all

    async def fake_discover(mode='full', vault_root=None, **kwargs):
        vault_da_nhan.append(vault_root)
        return [], {}

    class FakeRequest:
        headers = {
            'authorization': f'Bearer {mcp_hub.hub_token()}',
            'x-naota-mode': 'full',
            'x-naota-vault': vault,
        }

        async def json(self):
            return {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}}

    mcp_hub.discover_all = fake_discover
    try:
        tra_ve = await mcp_hub.handle_http(FakeRequest())
        check('hub HTTP tools/list chạy được', tra_ve.status_code == 200)
        check(
            'hub chuyển X-Naota-Vault xuống bước tìm plugin',
            vault_da_nhan and Path(vault_da_nhan[0]).resolve() == Path(vault).resolve(),
        )
    finally:
        mcp_hub.discover_all = discover_that


asyncio.run(thu_hub_nhan_vault())

codex_vault = tempfile.mkdtemp(prefix='naota-codex-brain-')
ghi_de = mcp_hub.codex_vault_override(codex_vault)
codex = CodexCLI(cwd=codex_vault)
codex.cli_path, codex.profile = 'codex', 'naota'
codex.extra_config.append(ghi_de)
argv = codex._build_args()
check(
    'argv của Codex mang phần ghi đè X-Naota-Vault cho từng phiên',
    '-c' in argv and ghi_de in argv and 'X-Naota-Vault' in ghi_de,
)

main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
doan_telegram = main_py.split('async def _tg_answer', 1)[1].split('async def _tg_help_text', 1)[0]
check(
    'ChatGPT trên Telegram đi qua CodexCLI chứ không chat thuần',
    'if prov == "openai-oauth":' in doan_telegram and 'CodexCLI(' in doan_telegram,
)
check(
    'ChatGPT trên Telegram được gắn MCP hub của đúng brain',
    'root = turn.root' in doan_telegram and '_apply_codex_hub(runner, root)' in doan_telegram,
)
check(
    'lệnh /or không còn báo sai là thiếu MCP',
    'chat thuần, không MCP' not in main_py and 'chat + MCP đa-model' in main_py,
)

if loi:
    print(f'\nFAIL - test_tool_reliability: {len(loi)} lỗi: {loi}')
    sys.exit(1)
print('\nOK - test_tool_reliability: tất cả pass')
