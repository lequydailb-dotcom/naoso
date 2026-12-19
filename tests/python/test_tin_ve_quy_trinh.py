"""Một tin bàn VỀ quy trình thì không được đem đi chạy quy trình. Chạy tay hoặc CI:

    python tests/run.py tin_ve_quy_trinh

Chuyện đã xảy ra: trong phiên workflow:<slug> ở trang Cộng sự, tin nào cũng bị lấy làm
`{{input}}` cho một lần chạy. Người dùng gõ hai câu hỏi về chính quy trình đó:

    "tôi muốn cập nhật lại workflow là có xuất bài viết ngay cả khi chưa đạt..."
    "Tự đánh giá lại quy trình với 7 bước hiện tại... Giảm số bước xuống..."

Thế là quy trình đem cả hai câu đi VIẾT BÀI: 7 bước, 640 giây, ăn vào hạn mức gói thuê bao, và
cuối cùng trả về bản kiểm duyệt article.md chẳng dính gì tới câu hỏi. Cũng lần chạy đó, câu báo
tiếng Anh của nhà cung cấp còn được in ra như KẾT QUẢ.

Test này kiểm ba lớp:
1. `workflow_chat.quyet_dinh_luot`, hàm thuần: phân biệt đề bài với câu bàn về quy trình, tiền
   tố "chạy:" để ép chạy, và cờ của nút Chạy.
2. `_run_workflow_step` (đường graph Phase 10): câu báo hết lượt không được thành kết quả của
   bước, và cũng KHÔNG được chuyển cho agent kiểm chứng (đốt thêm lượt của gói đã cạn).
3. Chỗ nối ở bộ điều phối lượt và hai file dashboard (soi mã nguồn): hàm thuần có test cũng vô
   ích nếu không ai GỌI tới nó.

Không dùng mạng, không dùng engine thật: lớp 2 chạy bằng engine giả. Không có em dash.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import re
import os
import sys
import tempfile
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tinwf-'))

import workflow_chat  # noqa: E402

loi = []


def check(ten, dat):
    print(('ok   ' if dat else 'FAIL ') + ten)
    if not dat:
        loi.append(ten)


# --- 1. hàm thuần: đề bài thì CHẠY, bàn về quy trình thì TRẢ LỜI
def huong_di(tin, ep_chay=False):
    return workflow_chat.quyet_dinh_luot(tin, ep_chay=ep_chay)[0]


# Hai câu người dùng gõ THẬT. Các câu còn lại giữ cho hàm không đoán trúng nhờ may.
CAU_THAT_CAP_NHAT = (
    'tôi muốn cập nhật lại workflow là có xuất bài viết ngay cả khi chưa đạt để tôi '
    'sửa lại sau, thêm một ghi chú bổ sung dưới mỗi bài viết xem còn thiếu gì'
)
CAU_THAT_DANH_GIA = (
    '- Tự đánh giá lại quy trình với 7 bước hiện tại đã đáp ứng đầu ra 1 bài viết tốt '
    'nhất hay chưa. - Giảm số bước xuống nhưng vẫn sở hữu đủ các nội dung yêu cầu của '
    '7 bước. - Tóm tắt các ý chính của quy trình này'
)
check(
    "câu thật 16/09 'cập nhật lại workflow...' không làm quy trình chạy",
    huong_di(CAU_THAT_CAP_NHAT) == 'tra_loi',
)
check(
    "câu thật 16/09 'đánh giá lại 7 bước, giảm số bước' không làm quy trình chạy",
    huong_di(CAU_THAT_DANH_GIA) == 'tra_loi',
)

BAN_VE_QUY_TRINH = [
    'Sau đó giản lược lại thành 3 bước nhưng đáp ứng tiêu chí cốt lõi của 7 bước.',
    'quy trình này có gộp bớt bước nào được không',
    'bỏ bước kiểm chứng đi',
    'thêm bước QC ảnh vào cuối',
    'gộp bước 2 và 3 lại',
    'sửa quy trình hiện tại: cho phép xuất bản khi chưa đạt',
    # không dấu cũng phải nhận ra
    'giai thich quy trinh nay cho toi',
    'update the workflow to always export the draft',
    'can you simplify this workflow to 3 steps',
    # động từ sửa đứng sát danh từ, phía sau không phải tên riêng của một quy trình nào
    'cập nhật quy trình: luôn xuất bài dù chưa đạt',
    'sửa quy trình đi',
    'rút gọn quy trình còn 4 bước',
    'đánh giá quy trình, có dư bước nào không',
]
for tin in BAN_VE_QUY_TRINH:
    check(f'bàn về quy trình thì trả lời: {tin[:44]!r}', huong_di(tin) == 'tra_loi')

# Chiều ngược lại cũng quan trọng không kém: đề bài phải được chạy. Nhận nhầm ở chiều này thì
# người dùng mất đúng lần chạy họ cần, và cái lợi "một lượt chat rẻ" cũng mất theo.
DE_BAI = [
    'Viết bài về cách chơi baccarat cho người mới, tone thân thiện, 1500 từ',
    'Viết bài tóm tắt quy trình làm nước mắm truyền thống của gia đình',
    'Viết bài: quy trình 5 bước chăm sóc khách hàng VIP của casino online',
    'Viết hướng dẫn 7 bước đăng ký tài khoản cho người mới',
    'liệt kê các bước làm bánh mì rồi viết thành bài',
    'viết bài theo từng bước một, đừng gộp ý',
    'chủ đề: top 5 nhà cung cấp game slot 2026, từ khoá chính: slot uy tín',
    'Tóm tắt bài viết vừa rồi thành 5 gạch đầu dòng',
    # "quy trình nạp tiền", "quy trình làm nước mắm" là quy trình khác chứ không phải workflow
    # đang mở, nên động từ đứng sát danh từ ở đây cũng không được tính
    'viết bài cập nhật quy trình nạp tiền mới của nhà cung cấp',
    'Viết bài tóm tắt quy trình, chi tiết từng bước cho người mới',
    'Viết bài hướng dẫn nạp rút tiền: quy trình nạp gồm 4 bước, nêu rõ từng bước',
    'Kiểm tra lại bài viết vừa rồi xem còn lỗi chính tả không',
]
for tin in DE_BAI:
    check(f'đề bài thì vẫn chạy: {tin[:44]!r}', huong_di(tin) == 'chay')

# Lối thoát khi hàm đoán sai: tiền tố đầu tin, và cờ do nút Chạy gửi.
huong, tin_sach = workflow_chat.quyet_dinh_luot('chạy: đánh giá lại quy trình 7 bước')
check("tiền tố 'chạy:' bắt chạy dù câu nghe như bàn về quy trình", huong == 'chay')
check(
    'tiền tố bị cắt khỏi đầu vào, không lọt vào {{input}}',
    tin_sach == 'đánh giá lại quy trình 7 bước',
)
check("tiền tố 'run:' cũng bắt chạy", huong_di('run: rebuild the article') == 'chay')
check(
    'cờ của nút Chạy (wf_run) thắng hàm đoán', huong_di(CAU_THAT_DANH_GIA, ep_chay=True) == 'chay'
)
check('tin trống không bị xem là bàn về quy trình', huong_di('') == 'chay')

# Câu trả về phải nói thẳng là chưa chạy, kèm đủ hai cách bắt chạy.
bao = workflow_chat.tin_khong_chay('Viết bài chuyên sâu')
check('câu báo có tên quy trình', 'Viết bài chuyên sâu' in bao)
check(
    'câu báo nói rõ là không chạy và chỉ ra hai cách bắt chạy',
    all(chu in bao for chu in ('trả lời thay vì chạy', 'Chạy', 'chạy:')),
)

# Khối ngữ cảnh: bộ não chính cần biết file nào, bước nào, và KHÔNG tự chạy quy trình.
DUONG_DAN = '/brains/Trang Naota/workflows/viet-bai.md'
cac_buoc = [
    {'agent': 'nguoi-viet', 'task': 'viết bản thảo'},
    {'agent': 'nguoi-sua', 'task': 'sửa {{prev}}'},
]
khoi = workflow_chat.khoi_quy_trinh_dang_mo(
    'Viết bài chuyên sâu', 'viet-bai-chuyen-sau', DUONG_DAN, 2, cac_buoc
)
check('khối ngữ cảnh có đường dẫn file quy trình', DUONG_DAN in khoi)
check(
    'khối ngữ cảnh kể từng bước cùng agent',
    'B1. nguoi-viet: viết bản thảo' in khoi and 'B2. nguoi-sua' in khoi,
)
check('khối ngữ cảnh cấm tự chạy quy trình', 'KHÔNG tự chạy' in khoi)
check('khối ngữ cảnh mở đầu bằng dấu máy đọc được', khoi.startswith('[QUY TRÌNH ĐANG MỞ'))

# --- 2. đường graph: câu báo hết lượt không được làm kết quả của bước
# Runner cũ đã chặn chuyện này (tests/python/test_workflow_turn_ws.py). Đường graph Phase 10
# dùng chung _run_workflow_step nhưng không soi câu trả về, nên cùng một câu tiếng Anh mà hai
# đường cho hai kết cục: đúng kiểu lỗi mà chú thích ở _workflow_agent_helpers dặn tránh bằng
# cách dùng chung code.
import main  # noqa: E402

HET_LUOT = "You've hit your session limit · resets 12pm (UTC)"
prompt_da_gui = []


class EngineGia:
    def __init__(self, su_kien):
        self.su_kien = su_kien

    async def query(self, prompt):
        prompt_da_gui.append(prompt)
        for ev in self.su_kien:
            yield ev


def xuong_engine(kich_ban):
    con_lai = list(kich_ban)
    prompt_da_gui.clear()

    def tao(sysprompt, model=None, provider='', extra_tools=()):
        if con_lai:
            return EngineGia(con_lai.pop(0))
        return EngineGia([{'type': 'final', 'content': ''}])

    return tao


def ho_so_agent(slug, surface=None):
    ten = {'nguoi-viet': 'Người viết'}.get(slug, slug)
    return ten, 'bạn là agent', 'claude-sonnet-4', 'anthropic-cli'


def chay_mot_buoc(noi_dung_tra_ve, verify=''):
    node = SimpleNamespace(id='n1', kind='model_step', agent='nguoi-viet')
    node.verify_agent, node.max_retries, node.metadata = verify, 1, {'legacy_index': 0}
    su_kien = []

    async def sink(ev):
        su_kien.append(ev)

    tao = xuong_engine([[{'type': 'final', 'content': noi_dung_tra_ve}]])
    buoc = main._run_workflow_step(node, 'viết bài', tao, ho_so_agent, sink, session_id='s1')
    return asyncio.run(buoc), su_kien


def loai(su_kien, kieu):
    return [ev for ev in su_kien if ev.get('type') == kieu]


ket_qua, su_kien = chay_mot_buoc(HET_LUOT, verify='nguoi-sua')
bao_loi = ket_qua.get('error', '')
check(
    'graph: hết lượt thì bước HỎNG và không có kết quả',
    ket_qua.get('error') and not ket_qua.get('output'),
)
check(
    'graph: thông báo lỗi bằng tiếng Việt, không chép nguyên câu tiếng Anh',
    'Hết lượt' in bao_loi and 'session limit' not in bao_loi,
)
check('graph: vẫn nhắc lại giờ reset mà nhà cung cấp báo', '12pm' in bao_loi)
check('graph: có phát step_error cho cột bên phải', loai(su_kien, 'step_error'))
check(
    'graph: KHÔNG gọi agent kiểm chứng, khỏi đốt thêm lượt của gói vừa cạn',
    len(prompt_da_gui) == 1 and not loai(su_kien, 'step_verify'),
)

# Ngược lại: bài viết có TRÍCH câu báo đó vẫn là bài viết thật.
BAI_CO_TRICH = (
    'Bài viết: khi gặp thông báo "You have reached your session limit" thì nên chờ '
    'tới giờ reset rồi làm tiếp.'
)
ket_qua, _ = chay_mot_buoc(BAI_CO_TRICH)
check(
    'graph: câu được TRÍCH trong bài không bị hiểu là hết lượt',
    not ket_qua.get('error') and ket_qua.get('output') == BAI_CO_TRICH,
)
ket_qua, _ = chay_mot_buoc('BẢN THẢO')
check(
    'graph: lần chạy bình thường giữ nguyên',
    not ket_qua.get('error') and ket_qua.get('output') == 'BẢN THẢO',
)

# --- 3. chỗ nối: hàm thuần phải được GỌI, và nút Chạy phải gửi cờ
main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: bộ điều phối lượt có gọi quyet_dinh_luot cho phiên workflow',
    'workflow_chat.quyet_dinh_luot(' in main_py,
)
check(
    'cờ wf_run của nút Chạy được lấy từ payload', 'ep_chay=bool(payload.get("wf_run"))' in main_py
)
check(
    'nhánh trả lời gọi run_turn kèm khối QUY TRÌNH ĐANG MỞ',
    'wf_name, wf_block = _khoi_quy_trinh_mo(brain, persona[1])' in main_py
    and 'conv_sid, wf_block +' in main_py,
)
check(
    'nhánh trả lời báo rõ là không chạy (khung system)', 'workflow_chat.tin_khong_chay(' in main_py
)
check(
    'nhánh chạy dùng tin đã cắt tiền tố, không dùng tin gốc',
    re.search(r'run_workflow_turn\(\n\s+conv_sid, wf_message,', main_py) is not None,
)

dashboard = ROOT / 'dashboard'
app_js = (dashboard / 'app.js').read_text(encoding='utf-8')
workspace_js = (dashboard / 'workspace.js').read_text(encoding='utf-8')
check('app.js gửi cờ wf_run trong gói WebSocket', 'wf_run: !!(options && options.wfRun)' in app_js)
check('workspace.js: nút Chạy gửi wfRun', '{ wfRun: true }' in workspace_js)

if loi:
    print(f'\nFAIL {len(loi)} muc: ' + ', '.join(loi))
    sys.exit(1)
print('\nOK - test_tin_ve_quy_trinh: tat ca pass')
