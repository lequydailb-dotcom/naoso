"""Mức TOÀN QUYỀN phải thật sự toàn quyền, ở CẢ BỐN đường chạy nền.

    python tests/run.py full_quyen      (KHÔNG mạng, KHÔNG cần Claude CLI)

Lỗi thật: một nhắc hẹn định kỳ "tới giờ đọc Google Sheet rồi đăng bài lên
Fanpage" chạy tới nơi rồi dừng, báo về Telegram:

    "Sheet Google cần đọc qua Google Drive, nhưng phiên chạy nhắc hẹn này bị chặn quyền, chỉ
     dùng được tool file nội bộ và mcp__naota, không gọi được Google Drive."

Chủ vào bảo "đăng lại đi" trong chat thường thì nó đăng ngay. Tức là việc
làm ĐƯỢC, chỉ phiên nền là không.

Gốc rễ: Gmail / Google Drive / Google Calendar đấu vào TÀI KHOẢN Claude,
không nằm trong registry MCP của Naota. Chúng chỉ gọi được bằng tool NATIVE
`mcp__<tên>__*`, mà tool native chỉ xuất hiện khi phiên Claude chạy KHÔNG có
allowlist (`allowed_tools=None` → SDK nạp
`setting_sources`). Bất kỳ thứ gì âm thầm dựng lại rào ở mức full đều giết cả nhóm công cụ đó,
và model - vốn chỉ thấy "gọi tool không được" - sẽ đổ cho quyền, làm chủ đi
sửa nhầm chỗ.

Bốn đường nền không chia chung một hàm dựng engine (cố ý: rào của chúng khác
nhau thật), nên luật "full ⇒ ungated" phải được canh ở từng đường một. Đó là
việc của file này.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import aux_engine  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


# ============================================================
# 1. Việc Kanban - đường DUY NHẤT từng bỏ quên `execution_mode`
# ============================================================
from tasks import TasksFeature  # noqa: E402


class _Deps:
    safe_tools = ['Read', 'Write', 'Glob']
    readonly_tools = ['Read', 'Glob']
    mcp_allow_patterns = staticmethod(lambda: ['mcp__naota'])


_fake = object.__new__(TasksFeature)
_fake.deps = _Deps()


def _lane(mode, capability='files'):
    return TasksFeature._lane_tools(_fake, {'execution_mode': mode, 'capability': capability})


_tools, _mode, _dis = _lane('full')
expect('việc Kanban mức full -> KHÔNG allowlist', _tools is None)
expect('việc Kanban mức full -> KHÔNG chặn tool nào', _dis == [])
expect('và mode vẫn đi tiếp xuống hub đúng chữ', _mode == 'full')

# Mức full phải ungated ở MỌI capability: "external-write" (đăng bài, gửi
# tin) chính là nhóm cần connector ambient nhất, và cũng là nhóm server chỉ
# cho chạy khi mode=full.
for _cap in ('files', 'code', 'research', 'mcp-read', 'external-write'):
    expect(f"full + capability '{_cap}' -> vẫn ungated", _lane('full', _cap)[0] is None)

# Ba mức dưới GIỮ NGUYÊN rào. Nới chúng ra là mất chỗ dựa của chính chúng.
for _m in ('auto', 'suggest', '', None, 'FULL_', 'toanquyen'):
    _t, _, _d = _lane(_m)
    expect(f'mức {_m!r} (không phải full) -> VẪN có allowlist', isinstance(_t, list) and _t)
    expect(f'mức {_m!r} -> vẫn chặn Task', 'Task' in _d)
_t_mcp, _, _ = _lane('mcp-read' and 'auto', 'mcp-read')
expect('mức auto vẫn được gọi MCP qua hub', 'mcp__naota' in _t_mcp)


# ============================================================
# 2. Mức full CÓ chuỗi dự phòng nhờ luật dừng sau khi gọi công cụ
# ============================================================ Trước đây mức
# full không có chuỗi: rơi engine giữa chừng có thể đăng lại bài đã đăng.
# Spec model-routing-spec 2.7 giải đúng chỗ đó: mắt nào đã gọi công cụ rồi
# mới hỏng thì _FallbackChain DỪNG, không chạy lại bằng engine khác
# (test_aux_fallback canh luật dừng). Hỏng TRƯỚC công cụ đầu tiên (hết lượt
# ngay từ đầu, mất đăng nhập) thì chưa có gì xảy ra ra ngoài, chuyển là an
# toàn.
class _FakeCli:
    def __init__(self):
        self.model = None
        self.system_prompt = 'sys'
        self.naota_vault = '/tmp/brain'
        self.naota_mode = None
        self.tag = 'reminder'
        self.cwd = '/tmp/brain'


_S_OR = {
    'model': {'openrouter_key': 'sk-or', 'auxiliary': {'provider': 'anthropic-cli', 'model': ''}}
}

_cli_full = _FakeCli()
_output_full = aux_engine.swap(_cli_full, mode='full', tag='reminder', settings=_S_OR)
expect(
    'mức full có chuỗi dự phòng, mắt đầu vẫn là engine Claude của nơi gọi (giữ nguyên rào/allowlist)',
    isinstance(_output_full, aux_engine._FallbackChain) and _output_full._all()[0] is _cli_full,
)
expect(
    'mức full: mắt API trong chuỗi chạy ĐÚNG mức full ở hub',
    all(getattr(error, 'naota_mode', 'full') == 'full' for error in _output_full._all()[1:]),
)

_output_auto = aux_engine.swap(_FakeCli(), mode='auto', tag='loop', settings=_S_OR)
expect(
    'mức auto VẪN có chuỗi dự phòng (việc nhẹ thì chạy được là hơn)',
    isinstance(_output_auto, aux_engine._FallbackChain),
)

# User chọn hẳn một provider API cho việc nền thì mắt đầu là đúng provider
# đó.
_S_API = {
    'model': {
        'openrouter_key': 'sk-or',
        'groq_api_key': 'sk-groq',
        'auxiliary': {'provider': 'groq', 'model': 'llama'},
    }
}
_output_api = aux_engine.swap(_FakeCli(), mode='full', tag='reminder', settings=_S_API)
_initial = (
    _output_api._all()[0] if isinstance(_output_api, aux_engine._FallbackChain) else _output_api
)
expect(
    'full + user chọn provider API -> mắt đầu dùng đúng provider đó',
    getattr(_initial, 'provider', None) == 'groq',
)

# Provider chưa có key thì lui về Claude chứ không chết - hành vi cũ, giữ
# nguyên ở mức full.
_S_LACKING = {'model': {'auxiliary': {'provider': 'groq', 'model': 'llama'}}}
_cli_lacking = _FakeCli()
expect(
    'full + provider chưa có key -> lui về Claude, không chết',
    aux_engine.swap(_cli_lacking, mode='full', settings=_S_LACKING) is _cli_lacking,
)


# ============================================================
# 3. Engine API phải KHAI THẬT là nó thiếu tool native
# ============================================================ Không có lời
# khai này thì model chỉ thấy "gọi tool không được" rồi tự dựng lý do nghe
# hợp lý mà sai. Đúng cái đã xảy ra: nó đổ cho quyền, chủ đi sửa mức quyền,
# mà mức quyền không hề sai.
_src_aux = (SERVER / 'aux_engine.py').read_text(encoding='utf-8')
for _phai_co in ('Google Drive', 'mcp__<tên>__*', 'Bash', 'không có công cụ'):
    expect(f'engine API khai rõ {_phai_co!r}', _phai_co in _src_aux)
expect('và cấm thẳng chuyện đổ cho quyền', 'không mô tả chuyện này là bị chặn quyền' in _src_aux)


# ============================================================
# 4. Ba đường nền còn lại - canary nguồn
# ============================================================ Nhắc hẹn và
# loop vốn ĐÃ đúng; canary ở đây để không ai vô tình bịt lại như tasks.py
# từng bị.
_src_rem = (SERVER / 'reminders.py').read_text(encoding='utf-8')
expect(
    'nhắc hẹn mức full -> allowed_tools=None',
    "tools = None if level == 'full' else" in _src_rem
    and 'tag=_engine_tag(),\n            allowed_tools=tools,' in _src_rem,
)  # per-reminder tag since then
_src_loop = (SERVER / 'self_improve.py').read_text(encoding='utf-8')
expect('loop mức full -> allowed_tools=None', "tag='loop', allowed_tools=None" in _src_loop)

# `strict` = chỉ dùng MCP của Naota. Ở mức full nó phải bị bỏ qua, nếu không thì mở allowlist
# rồi lại khoá cửa sau: connector ambient nằm NGOÀI registry của Naota.
_src_main = (SERVER / 'main.py').read_text(encoding='utf-8')
_function = _src_main[
    _src_main.index('def _apply_mcp(') : _src_main.index('def _apply_mcp(') + 2200
]
expect(
    'CANARY: mức full KHÔNG bao giờ bật strict-mcp-config',
    'cli.mcp_strict = (mode != "full"' in _function,
)

# Tự học cố ý CHỈ ĐỌC - đây không phải thiếu sót, nên canary giữ nó ở nguyên
# trạng.
_src_learn = (SERVER / 'learn.py').read_text(encoding='utf-8')
expect(
    'tự học vẫn chỉ đọc (cố ý, không nới)', 'allowed_tools=self.deps.readonly_tools' in _src_learn
)

print()
if _failures:
    print(f'{len(_failures)} test HỎNG: ' + ', '.join(_failures))
    sys.exit(1)
print('Tất cả test full_quyen_ungated đã qua.')
