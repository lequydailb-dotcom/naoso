"""Trang Nhóm T5 (gọn như một app chat): phần phía server.

    python tests/run.py team_ux -v

Việc bị dừng vì hết lượt chỉ có MỘT nút gỡ ("Cho thêm lượt": nâng đúng cái trần vừa chạm rồi cho
việc chạy tiếp). Lý do dừng viết bằng lời thường, kèm số lần đã dùng trong ngày. Dùng kho SQLite
thật trong thư mục tạm, engine giả, không gọi model nào.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-ux-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-ux-w-'))

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

loi = []


def check(ten, dat, chi_tiet=''):
    duoi = f'  {str(chi_tiet)[:400]}' if chi_tiet and not dat else ''
    print(('ok   ' if dat else 'FAIL ') + ten + duoi)
    if not dat:
        loi.append(ten)


HET_LUOT = 'Việc đã dùng hết số lần trả lời'


class Fake:
    def __init__(self):
        self.calls = []

    def engine_for(self, team, key, role):
        async def tra_loi(req):
            self.calls.append(req)
            return {'text': f'{key} xong {len(self.calls)}'}

        return 'fake', 'fake', tra_loi


def thanh_vien(root, key):
    return {'slug': key, 'name': key.title(), 'system': ''}


class The:
    """Một nhóm trong thư mục riêng, kèm runner và các kho của nó."""

    dem = 0

    def __init__(self, nhan):
        The.dem += 1
        thu_muc = TEMP / f'{The.dem:02d}-{nhan}'
        thu_muc.mkdir()
        self.chats = sessions.SessionStore(db_path=thu_muc / 'chat.db')
        self.tasks = task_store.TaskStore(thu_muc / 'kanban.sqlite3')
        self.teams = team_store.TeamStore(thu_muc / 'team.sqlite3')
        self.fake = Fake()
        self.runner = TR.TeamRunner(
            teams=self.teams,
            tasks=self.tasks,
            sessions=self.chats,
            engine_for=self.fake.engine_for,
            agent_info=thanh_vien,
        )
        self.tid = team_store.new_team_id()
        phien = self.chats.create_session(brain=str(thu_muc), channel=f'team:{self.tid}')
        self.teams.create_team(str(thu_muc), nhan, '', phien, team_id=self.tid)
        for key in ('lan', 'minh'):
            self.teams.add_member(self.tid, key, key)
        self.teams.set_leader(self.tid, 'lan')
        self.team = self.teams.get(self.tid)

    def tran(self, **gia_tri):
        self.teams.set_caps(self.tid, gia_tri)

    def caps(self):
        return self.teams.get(self.tid)['caps']

    def dung_engine(self, ham):
        self.runner.engine_for = lambda team, key, role: ('fake', 'fake', ham)

    def chao(self, noi_dung, ma):
        tin = self.runner.submit(self.tid, noi_dung, client_msg_id=ma)
        asyncio.run(self.runner.run_replies(tin))

    def giao(self, noi_dung, ma, cho=None):
        them = {'mentions': cho} if cho else {}
        return self.runner.submit(self.tid, noi_dung, as_job=True, client_msg_id=ma, **them)[
            'task_id'
        ]

    def chay(self):
        asyncio.run(self.runner.dispatch_once())

    def viec(self, job):
        return self.tasks.get_task(job)

    def trang_thai(self, job):
        return self.viec(job)['status']

    def cac_buoc(self, job):
        return [(buoc['kind'], buoc['status']) for buoc in self.teams.steps(job)]

    def su_kien(self, *n):
        return self.teams.events(self.tid, *n)

    def tin_trong_nhom(self):
        return self.chats.get_team_messages_page(self.team['session_id'], limit=50)['messages']

    def lam_day_su_kien(self):
        # 600 sự kiện ghim / bỏ ghim đẩy mọi thứ cũ ra khỏi đuôi 500 sự kiện
        for _ in range(300):
            self.teams.set_pinned(self.tid, True)
            self.teams.set_pinned(self.tid, False)


async def chia_mot_nguoi(req):
    if req['role'] != 'plan':
        return {'text': 'Bài'}
    return {'text': 'Chia.\n<!-- NAOTA_TEAM: {"op": "assign", "agent": "minh", "brief": "a"} -->'}


async def chia_hai_nguoi(req):
    if req['role'] != 'plan':
        return {'text': 'Phần ' + req['role']}
    return {
        'text': 'Chia.\n<!-- NAOTA_TEAM: {"op": "assign", "agent": "minh", "brief": "a"} -->\n'
        '<!-- NAOTA_TEAM: {"op": "assign", "agent": "lan", "brief": "b"} -->'
    }


# --- từ 17/11/2026 không còn trần lượt mỗi ngày; Cho thêm lượt nâng trần lượt mỗi việc rồi chạy
w = The('daily')
w.tran(daily_turns=1)
w.chao('Chào', 'c1')
dau = w.giao('Việc đầu', 'j0', cho=['minh'])
w.chay()
check(
    'hết trần ngày: số 1 gửi lên bị bỏ qua, việc sau câu chào vẫn chạy xong',
    w.caps()['daily_turns'] is None and w.trang_thai(dau) == 'done',
    (w.caps()['daily_turns'], w.trang_thai(dau), w.viec(dau)['block_reason']),
)
w.tran(task_turns=0)
job = w.giao('Viết bài', 'j1', cho=['minh'])
w.chay()
v = w.viec(job)
check(
    "việc dừng vì hết lượt của việc, lý do viết bằng lời thường (không có chữ 'trần')",
    v['status'] == 'team_blocked'
    and v['block_kind'] == 'cap_reached'
    and 'trần' not in v['block_reason']
    and v['block_reason'].startswith(HET_LUOT),
    v['block_reason'],
)
ket_qua = w.runner.extend_job(job)
check(
    'Cho thêm lượt: nâng đúng trần lượt mỗi việc (+6), việc quay về hàng chờ',
    ket_qua
    and (ket_qua['cap'], ket_qua['value']) == ('task_turns', 6)
    and w.caps()['task_turns'] == 6
    and w.trang_thai(job) == 'team_queued',
    ket_qua,
)
check(
    'Cho thêm lượt: có ghi sự kiện và có tin hệ thống nói rõ',
    any(e['kind'] == 'caps_extended' for e in w.su_kien())
    and any(m['author_kind'] == 'system' and '6' in m['content'] for m in w.tin_trong_nhom()),
)
w.chay()
check('cho thêm lượt xong thì việc chạy hết', w.trang_thai(job) == 'done')

# --- hết lượt của việc: nâng trần lượt mỗi việc
w = The('task')
w.tran(task_turns=1)
job = w.giao('Việc nhiều bước', 'j2')
w.dung_engine(chia_mot_nguoi)
w.chay()
v = w.viec(job)
check(
    'việc dừng vì hết lượt của việc',
    v['block_kind'] == 'cap_reached' and v['block_reason'].startswith(HET_LUOT),
    v['block_reason'],
)
ket_qua = w.runner.extend_job(job)
check(
    'Cho thêm lượt: nâng trần lượt mỗi việc (+6)',
    ket_qua and ket_qua['cap'] == 'task_turns' and ket_qua['value'] == 7,
    ket_qua,
)
w.chay()
check('chạy tiếp cho tới khi xong', w.trang_thai(job) == 'done', w.trang_thai(job))

# --- review T5 C1: dừng vì trần bước thì các bước bị từ chối được giữ; Cho thêm lượt thêm lại
w = The('steps')
w.tran(task_steps=2)
w.dung_engine(chia_hai_nguoi)
job = w.giao('Việc hai người', 's1')
w.chay()
v = w.viec(job)
check(
    'C1 kế hoạch giao cho hai người vượt trần 2 bước: dừng vì hết lượt',
    v['block_kind'] == 'cap_reached' and v['block_reason'].startswith('Việc đã dùng hết'),
    v['block_reason'],
)
ket_qua = w.runner.extend_job(job)
check(
    'C1 Cho thêm lượt: trần bước đủ chỗ cho hai bước bị từ chối (+4 trên số cần)',
    ket_qua and ket_qua['cap'] == 'task_steps' and ket_qua['value'] == 3 + 4,
    ket_qua,
)
w.chay()
buoc = w.cac_buoc(job)
check(
    'C1 chạy tiếp tới xong: hai bước được thêm lại, có bước tổng hợp',
    w.trang_thai(job) == 'done'
    and buoc.count(('work', 'done')) == 2
    and ('synthesize', 'done') in buoc,
    (w.trang_thai(job), buoc),
)

# --- review T5 I1: chủ đã tự nâng trần nên không còn gì chặn, Cho thêm lượt không nâng gì nữa
w = The('stale')
w.tran(task_turns=0)
w.chao('Chào', 'd1')
job = w.giao('Viết', 'd2', cho=['minh'])
w.chay()
check('I1 việc dừng vì hết lần trả lời của việc', w.viec(job)['block_kind'] == 'cap_reached')
w.tran(task_turns=12)
truoc = dict(w.caps())
ket_qua = w.runner.extend_job(job)
check(
    'I1 chủ đã tự nâng: Cho thêm lượt không đụng trần nào (cả trần bước), chỉ cho việc chạy tiếp',
    ket_qua is not None
    and ket_qua['cap'] is None
    and w.caps() == truoc
    and w.trang_thai(job) == 'team_queued'
    and not any(e['kind'] == 'caps_extended' for e in w.su_kien()),
    (ket_qua, w.caps()),
)

# --- review T5 I2: trần bị hạ xuống dưới số đã dùng thì nâng tính từ số đã dùng
w = The('below')
w.dung_engine(chia_mot_nguoi)
w.tran(task_turns=1)
job = w.giao('Việc nhiều bước', 'b9')
w.chay()
da_dung = w.teams.count_task_turns(job)
w.tran(task_turns=0)
ket_qua = w.runner.extend_job(job)
check(
    'I2 đã dùng 1, trần hạ về 0: Cho thêm lượt đặt 1 + 6 để việc chạy được ngay',
    da_dung == 1 and ket_qua and ket_qua['cap'] == 'task_turns' and ket_qua['value'] == 7,
    (da_dung, ket_qua),
)
w.chay()
check('I2 việc chạy tới xong, không bị dừng lại', w.trang_thai(job) == 'done', w.trang_thai(job))

# --- Toàn quyền đặt trần: nâng trần trong hộp cấp quyền (cả trần tối đa), trần nhóm giữ nguyên
w = The('auth')
w.runner.grant_authority(w.tid, {'caps': {'task_turns': 0}, 'ceilings': {'task_turns': 0}})
w.chao('Chào', 'a1')
job = w.giao('Viết', 'a2', cho=['minh'])
w.chay()
check(
    'Toàn quyền với trần lượt mỗi việc 0: việc dừng vì hết lượt',
    w.viec(job)['block_kind'] == 'cap_reached',
)
ket_qua = w.runner.extend_job(job)
cap_quyen = w.teams.active_authority(w.tid)['grant']
check(
    'Cho thêm lượt khi có Toàn quyền: nâng trần trong hộp cấp quyền lẫn trần tối đa, trần nhóm giữ nguyên',
    (ket_qua['cap'], ket_qua['value']) == ('task_turns', 6)
    and cap_quyen['caps']['task_turns'] == 6
    and cap_quyen['ceilings']['task_turns'] == 6
    and w.caps()['task_turns'] == 12,
    (ket_qua, cap_quyen),
)
check(
    'trần đang dùng là của Toàn quyền, số lần mỗi ngày không bị giới hạn',
    w.runner.effective_caps(w.tid)['task_turns'] == 6 and w.runner.usage(w.tid)['cap'] is None,
    (w.runner.effective_caps(w.tid), w.runner.usage(w.tid)),
)
w.runner.grant_authority(w.tid, {'caps': {'daily_turns': 1}, 'ceilings': {'daily_turns': 1}})
cap_quyen = w.teams.active_authority(w.tid)['grant']
check(
    'hộp cấp quyền gửi daily_turns (trang cũ): không lưu và không áp dụng',
    'daily_turns' not in cap_quyen['caps']
    and 'daily_turns' not in cap_quyen['ceilings']
    and w.runner.effective_caps(w.tid)['daily_turns'] is None
    and w.runner.usage(w.tid)['cap'] is None,
    (cap_quyen, w.runner.usage(w.tid)),
)

# --- việc không dừng vì hết lượt thì nút không làm gì
w = The('other')
job = w.giao('Việc', 'j3')
truoc = dict(w.caps())
check(
    'việc không dừng vì hết lượt: Cho thêm lượt không làm gì cả',
    w.runner.extend_job(job) is None and w.caps() == truoc,
)

# --- số lần đã dùng hôm nay
w = The('usage')
w.chao('Một', 'u1')
w.chao('Hai', 'u2')
dung = w.runner.usage(w.tid)
check('đếm số lần dùng hôm nay, không có giới hạn ngày', dung == {'today': 2, 'cap': None}, dung)

# --- lý do dừng viết bằng lời thường
runner_py = (ROOT / 'server' / 'team_runner.py').read_text(encoding='utf-8')
CHU_CU_LY_DO = ('Đã chạm trần', 'f"Lượt lỗi:', 'Server khởi động lại khi bước')
CHU_CU_QUYEN = ('đã bật Toàn quyền', 'Nhóm về Quyền giới hạn', 'đã đặt trần')
check(
    "lý do dừng không còn chữ 'trần', 'Lượt lỗi', 'Server khởi động lại'",
    not any(chu in runner_py for chu in CHU_CU_LY_DO),
)
check(
    "tin hệ thống về quyền tự quyết dùng lời thường (không 'Toàn quyền', 'Quyền giới hạn', 'đặt trần')",
    not any(chu in runner_py for chu in CHU_CU_QUYEN),
)
w = The('authmsg')
w.runner.grant_authority(w.tid, {'ceilings': {'task_turns': 50}})
w.runner.revoke_authority(w.tid)
tin_he_thong = [m['content'] for m in w.tin_trong_nhom() if m['author_kind'] == 'system']
check(
    'bật rồi thu lại quyền tự quyết: có hai tin hệ thống nói rõ',
    any('tự quyết' in s for s in tin_he_thong) and any('thu lại' in s for s in tin_he_thong),
    tin_he_thong,
)

# --- review b93c46bd #3: bản ghi dừng bị đẩy khỏi 500 sự kiện cuối vẫn tìm được theo việc
w = The('cap500')
w.tran(task_steps=2)
w.dung_engine(chia_hai_nguoi)
job = w.giao('Việc hai người', 'e1')
w.chay()
check(
    '#3 dừng vì trần bước, giữ lại hai bước bị từ chối', w.viec(job)['block_kind'] == 'cap_reached'
)
khac = w.giao('Việc khác', 'e2')
ghi_dung = {'task_id': khac, 'cap': 'task_turns', 'specs': [], 'continues': None}
w.teams.log_event(w.tid, 'cap_blocked', 'host', None, ghi_dung)
w.lam_day_su_kien()
check(
    '#3 sau lần dừng có hơn 600 sự kiện khác (đuôi 500 sự kiện không còn bản ghi)',
    not any(
        e['kind'] == 'cap_blocked' and e['after'].get('task_id') == job for e in w.su_kien(500)
    ),
)
ban_ghi = w.teams.cap_record(w.tid, job)
check(
    '#3 kho tìm được bản ghi dừng mới nhất của ĐÚNG việc đó, đủ hai bước bị từ chối',
    ban_ghi is not None and ban_ghi['cap'] == 'task_steps' and len(ban_ghi['specs']) == 2,
    ban_ghi,
)
check(
    '#3 bản ghi của việc khác không lẫn vào',
    (w.teams.cap_record(w.tid, khac) or {}).get('cap') == 'task_turns',
)
ket_qua = w.runner.extend_job(job)
check('#3 Cho thêm lượt nâng trần bước', ket_qua and ket_qua['cap'] == 'task_steps', ket_qua)
w.chay()
buoc = w.cac_buoc(job)
check(
    '#3 hai bước được thêm lại đủ, việc chạy tới xong',
    w.trang_thai(job) == 'done' and buoc.count(('work', 'done')) == 2,
    (w.trang_thai(job), w.viec(job)['block_reason'], buoc),
)

# --- review tích hợp: lời nhắc của MỌI lượt trong nhóm nói rõ đây là lượt chỉ có chữ
w = The('textonly')
LOI_NHAC_TRO_LY = 'Bạn có toàn bộ bộ công cụ của hub, làm việc trong vault.'
w.runner.agent_info = lambda root, key: dict(thanh_vien(root, key), system=LOI_NHAC_TRO_LY)
w.chao('Chào', 'x1')
job = w.giao('Viết', 'x2', cho=['minh'])
w.chay()
theo_vai = {call['role']: call['system'] for call in w.fake.calls}
# Câu trả lời trong chat giữ đoạn chỉ chữ; bước Làm của một việc thì nhận đoạn có công cụ (bộ
# công cụ riêng của thành viên).
khong_cong_cu = [s for vai, s in theo_vai.items() if vai not in TR.TOOL_ROLES]
check(
    'lượt trả lời có đoạn chỉ chữ, nằm SAU lời nhắc của trợ lý (đè lên lời hứa về bộ công cụ)',
    set(theo_vai) >= {'leader_reply', 'work'}
    and all(
        s.startswith('Bạn có toàn bộ bộ công cụ')
        and TR.TEXT_ONLY_NOTE in s
        and s.index(TR.TEXT_ONLY_NOTE) > 0
        for s in khong_cong_cu
    ),
    {vai: s[-200:] for vai, s in theo_vai.items()},
)
lam = theo_vai['work']
check(
    'bước Làm của việc có đoạn CÓ công cụ thay cho đoạn chỉ chữ, nằm SAU lời nhắc của trợ lý',
    TR.WORK_TOOLS_NOTE in lam
    and TR.TEXT_ONLY_NOTE not in lam
    and lam.index(TR.WORK_TOOLS_NOTE) > 0,
    lam[-300:],
)
check(
    'đoạn chỉ chữ nói rõ là không có công cụ và gọi công cụ sẽ làm hỏng lượt',
    'không có công cụ' in TR.TEXT_ONLY_NOTE and 'hỏng' in TR.TEXT_ONLY_NOTE,
)

# --- review tích hợp: việc dừng quá 24 giờ chỉ được nhắc một lần, kể cả sau hơn 500 sự kiện
w = The('remind')
da_nhac = []
w.runner._notify = lambda team_id, text: da_nhac.append(text)
w.tran(task_turns=0)
job = w.giao('Việc chờ', 'r1', cho=['minh'])
w.chay()
check('có việc dừng để thử nhắc', w.trang_thai(job) == 'team_blocked')
da_nhac.clear()  # bỏ tin báo lúc dừng, chỉ đếm tin nhắc
sau_hai_ngay = time.time() + 2 * 86400
check(
    'qua 24 giờ thì nhắc lần đầu', w.runner.remind_blocked(sau_hai_ngay) == 1 and len(da_nhac) == 1
)
w.lam_day_su_kien()
check(
    'thêm hơn 600 sự kiện: KHÔNG nhắc lại cùng lần dừng đó',
    w.runner.remind_blocked(sau_hai_ngay + 3600) == 0 and len(da_nhac) == 1,
    da_nhac,
)

# --- review tích hợp: việc nền của API nhóm được giữ tham chiếu tới khi xong (không bị dọn giữa chừng)
import team_api  # noqa: E402


async def thu_viec_nen():
    deps = team_api.TeamApiDeps(
        brain_key=str,
        session_store=lambda: None,
        task_store=lambda: None,
        resonance_store=lambda: None,
        agents_meta=lambda root: [],
        agent_info=lambda root, key: None,
        engine_for=lambda *a: None,
    )
    api = team_api.TeamApi(deps)
    cho_mo = asyncio.Event()

    async def viec_nen():
        await cho_mo.wait()

    api._spawn(viec_nen())
    dang_giu = len(getattr(api, '_bg', ()))
    cho_mo.set()
    await asyncio.sleep(0.01)
    return dang_giu, len(getattr(api, '_bg', ()))


dang_giu, con_lai = asyncio.run(thu_viec_nen())
check(
    'việc nền đang chạy nằm trong tập giữ tham chiếu, xong thì được bỏ ra',
    (dang_giu, con_lai) == (1, 0),
    (dang_giu, con_lai),
)

# --- ghim nhóm lên đầu danh sách
thu_muc_ghim = TEMP / 'pin'
thu_muc_ghim.mkdir()
kho = team_store.TeamStore(thu_muc_ghim / 'team.sqlite3')
ma_nhom = []
for i, ten in enumerate(['Cũ', 'Giữa', 'Mới']):
    ma = team_store.new_team_id()
    kho.create_team('B', ten, '', f's{i}', team_id=ma)
    ma_nhom.append(ma)
    time.sleep(0.01)
cu, _giua, moi = ma_nhom


def ten_nhom(**kw):
    return [nhom['name'] for nhom in kho.list_teams('B', **kw)]


kho.touch(moi)
check(
    'chưa ghim: nhóm mới cập nhật đứng đầu',
    ten_nhom() == ['Mới', 'Giữa', 'Cũ'] and kho.get(cu)['pinned_at'] is None,
)
kho.set_pinned(cu, True)
danh_sach = kho.list_teams('B')
thu_tu = [nhom['name'] for nhom in danh_sach]
check(
    'ghim nhóm cũ: lên đầu trang đầu và có mốc ghim',
    thu_tu == ['Cũ', 'Mới', 'Giữa'] and danh_sach[0]['pinned_at'] is not None,
    thu_tu,
)
check(
    'trang sau (con trỏ updated_at) không lặp lại nhóm đã ghim',
    ten_nhom(before=kho.get(moi)['updated_at']) == ['Giữa'],
)
check('ghim có ghi sự kiện', any(e['kind'] == 'pinned' for e in kho.events(cu)))
kho.set_pinned(cu, False)
check('bỏ ghim: trở về đúng thứ tự cập nhật', ten_nhom() == ['Mới', 'Giữa', 'Cũ'])

print(f'\n{"FAIL" if loi else "PASS"} - test_team_ux: {len(loi)} lỗi')
raise SystemExit(1 if loi else 0)
