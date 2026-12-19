"""Background jobs may not raise their own permission level, and a blocked job needs a way out.

    python tests/run.py viec_nen_hop_ly      (no network, no engine spawned)

What happened: the "Cần bạn xử lý" column piled up 20 exceptions, most of them carrying the
same sentence ("Task cần hành động ra ngoài. Chỉ worker mode=full mới được thực thi."), and the
bell was full of "Việc ... bị chặn, cần bạn xem" notices.

Two separate faults, both in the DESIGN rather than in one broken line:

1. A GUARANTEED DEAD END. The specifier prompt said that work touching the outside world should
   stay at auto "so the kernel blocks it and asks for permission". The kernel did block, but
   there was never a way to ASK. `naota_task` deliberately refuses to create full-level jobs and
   the Jobs page had no permission switch, so deleting was the only exit. The "Retry" button
   right there ran the very same blocked branch, got blocked again and rang the bell once more.

2. SAYING ONE THING, RUNNING ANOTHER. `prepared()` overwrote execution_mode with whatever the
   specifier returned. A job created at `suggest` (read only, exactly what the tool told the
   user) quietly ran at `auto`; and the specifier, itself just a model, could answer "full" and
   hand itself the level with every guard removed, the level `naota_task` refuses to create and
   CLAUDE.md says only a person may set.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-viecnen-'))

from fastapi import FastAPI  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import tasks as tasks_mod  # noqa: E402
from tasks import TasksDeps, TasksFeature  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


# ---------------- 1. The ceiling: a specifier may LOWER the level, never raise it ----------------
clamp = TasksFeature._kep_quyen

check(
    'việc tạo mức suggest thì specifier đòi auto cũng vẫn là suggest',
    clamp('suggest', 'auto') == 'suggest',
    clamp('suggest', 'auto'),
)
check('và đòi full cũng vẫn là suggest', clamp('suggest', 'full') == 'suggest')
check(
    'việc tạo mức auto thì specifier KHÔNG tự cấp được full',
    clamp('auto', 'full') == 'auto',
    clamp('auto', 'full'),
)
check(
    'chiều HẠ vẫn mở: trần auto, specifier xin suggest thì được suggest',
    clamp('auto', 'suggest') == 'suggest',
)
check('người dùng đã đặt full thì specifier dùng full được', clamp('full', 'full') == 'full')
check(
    'trần lạ/rỗng rơi về auto chứ không rơi về full',
    clamp('', 'full') == 'auto' and clamp('linh tinh', 'full') == 'auto',
)
check(
    'mức xin lạ cũng rơi về auto, không leo lên trần',
    clamp('full', 'linh tinh') == 'auto',
    clamp('full', 'linh tinh'),
)

tasks_source = (SERVER / 'tasks.py').read_text(encoding='utf-8')
# prepared() calls `_muc_chay`, which still clamps through `_kep_quyen` with one exception: a
# ceiling of `full` set by the owner stays full. The specifier is a model and never answers
# full, so clamping to its answer would drop a "full access" job to auto and make it stop to
# ask, the opposite of what was promised.
check(
    'CANARY: kẹp trần nằm ĐÚNG chỗ specifier ghi vào kho (prepared)',
    "self._muc_chay(task.get('execution_mode'), spec['execution_mode'])" in tasks_source
    and 'return _clamp_level(tran, xin)' in tasks_source,
)
run_level = TasksFeature._muc_chay
check(
    'người dùng đặt full thì GIỮ full dù specifier đề xuất thấp hơn',
    run_level('full', 'auto') == 'full' and run_level('full', 'suggest') == 'full',
)
check(
    'mức khác vẫn kẹp: suggest không leo lên auto, auto không leo lên full',
    run_level('suggest', 'auto') == 'suggest' and run_level('auto', 'full') == 'auto',
)
check('trần rỗng/lạ vẫn rơi về auto, không thành full', run_level('', 'full') == 'auto')


# ---------------- 2. A real job board behind the endpoints ----------------
work_dir = Path(tempfile.mkdtemp(prefix='naota-viecnen-brain-'))
brain_dir = work_dir / 'Brain Test'
brain_dir.mkdir(parents=True)
BRAIN_ROOT = str(brain_dir)


def write_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def no_workflow(*_a, **_k):
    if False:
        yield {}


async def report_ok(*_a, **_k):
    return True


feature = TasksFeature(
    TasksDeps(
        brain_root=lambda v='brain': BRAIN_ROOT,
        atomic_write_text=write_text,
        execute_workflow=no_workflow,
        workflows_dir=lambda brain: Path(brain_dir) / 'workflows',
        build_system_prompt=lambda brain: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=work_dir / 'state',
        scheduler_brains=lambda: [BRAIN_ROOT],
        report=report_ok,
    )
)
app = FastAPI()
app.include_router(feature.router)
client = TestClient(app, base_url='http://127.0.0.1')
store = feature.store


def new_job(title, capability='files', execution_mode='auto'):
    return feature.enqueue(
        BRAIN_ROOT, title, title, 'auto', 2, None, False, 'chat', '', capability, execution_mode, ''
    )


def block_job(job_id, kind, reason):
    """Leave the job blocked for `kind`, just as a real worker would."""
    assert store.claim(job_id, 'w-test', 60), job_id
    store.block(job_id, 'w-test', kind, reason)


def finish_job(job_id, needs_approval=False):
    store.claim(job_id, 'w-test', 60)
    if needs_approval:
        store.complete(job_id, 'w-test', 'xong', needs_approval=True)
    else:
        store.complete(job_id, 'w-test', 'xong')


def post(path, **form):
    return client.post(path, data={**form, 'brain': 'brain'}).json()


# Granting permission is only offered for a job blocked FOR LACK OF PERMISSION.
needs_permission = new_job('Gửi báo cáo cho khách', capability='external-write')
block_job(needs_permission, 'capability', tasks_mod.LY_DO_CAN_QUYEN)
needs_data = new_job('Test kịch bản webinar')
block_job(needs_data, 'needs_input', 'Không có thông tin nào về số lượng buyer hiện tại.')

granted = post('/kanban/task/grant', id=needs_permission)
check('cấp quyền cho việc kẹt vì thiếu quyền: OK', granted.get('ok'), granted)
after_grant = store.get_task(needs_permission)
check('mức quyền lên full', after_grant['execution_mode'] == 'full', after_grant['execution_mode'])
check(
    'và việc quay lại hàng chờ chạy (ready), không còn nằm ở cột kẹt',
    after_grant['status'] == 'ready',
    after_grant['status'],
)
check('lý do chặn được xoá sạch', not after_grant['block_reason'] and not after_grant['block_kind'])
check(
    'số lần thử đặt lại 0 (không mang theo lần thử đã cháy)',
    after_grant['attempts'] == 0,
    after_grant['attempts'],
)
lifecycle = [event.get('event_type') for event in store.list_events(needs_permission)]
check(
    'có dấu vết ai đó đã cấp quyền trong nhật ký vòng đời', 'operator_grant' in lifecycle, lifecycle
)

refused = post('/kanban/task/grant', id=needs_data)
check(
    'KHÔNG cấp quyền được cho việc kẹt vì lý do khác (thiếu dữ liệu)',
    refused.get('ok') is False,
    refused,
)
check(
    'và việc đó không bị đụng vào mức quyền',
    store.get_task(needs_data)['execution_mode'] == 'auto',
)
unknown = post('/kanban/task/grant', id='khong-co-that')
check('id không tồn tại -> báo lỗi, không nổ', unknown.get('ok') is False, unknown)


# Clearing a whole panel at once.
stuck_job = new_job('Kẹt 1')
block_job(stuck_job, 'capability', tasks_mod.LY_DO_CAN_QUYEN)
awaiting_review = new_job('Chờ duyệt 1')
finish_job(awaiting_review, needs_approval=True)
done_job = new_job('Đã xong 1')
finish_job(done_job)


def panel(name):
    return feature.board_view('brain')['operations'][name]


check(
    'trước khi dọn: khu Cần bạn xử lý có việc',
    len(panel('attention')) >= 2,
    len(panel('attention')),
)
check('trước khi dọn: khu Lịch sử có việc', len(panel('history')) >= 1, len(panel('history')))

cleared = post('/kanban/panel/clear', panel='attention')
check(
    'xoá tất cả khu Cần bạn xử lý: OK', cleared.get('ok') and cleared.get('removed') >= 2, cleared
)
check('khu Cần bạn xử lý sạch', not panel('attention'), panel('attention'))
check(
    'nhưng việc chỉ ARCHIVE chứ không xoá hẳn (vẫn tra lại được)',
    store.get_task(stuck_job) is not None and store.get_task(stuck_job)['status'] == 'archived',
    (store.get_task(stuck_job) or {}).get('status'),
)
check(
    'dọn khu này KHÔNG đụng tới khu Lịch sử',
    len(panel('history')) >= 1,
    len(panel('history')),
)

cleared = post('/kanban/panel/clear', panel='history')
check('xoá tất cả khu Lịch sử: OK', cleared.get('ok') and cleared.get('removed') >= 1, cleared)
check('khu Lịch sử là xoá HẲN khỏi kho', store.get_task(done_job) is None)
bogus = post('/kanban/panel/clear', panel='linh-tinh')
check('panel lạ -> báo lỗi, không dọn bừa', bogus.get('ok') is False, bogus)

# A RUNNING job is never swept up: pulling the record out from under a worker orphans it.
running_job = new_job('Đang chạy')
store.claim(running_job, 'w-live', 600)
store.archive_by_status(BRAIN_ROOT, ('blocked', 'review', 'running'))
check(
    'việc đang chạy KHÔNG bị dọn dù có gọi kèm',
    store.get_task(running_job)['status'] == 'running',
    store.get_task(running_job)['status'],
)


# ---------------- 3. The message is written for a person, not for a machine ----------------
check(
    "lý do chặn nói rõ VIỆC PHẢI LÀM chứ không nói 'mode=full'",
    'mode=full' not in tasks_mod.LY_DO_CAN_QUYEN
    and 'Cho phép chạy thật' in tasks_mod.LY_DO_CAN_QUYEN,
    tasks_mod.LY_DO_CAN_QUYEN,
)
check(
    'và nói luôn lối thoát thứ hai: xoá nếu đã xử lý trong chat',
    'xoá khỏi bảng' in tasks_mod.LY_DO_CAN_QUYEN.lower(),
)


# ---------------- 4. One burst of blocked jobs = ONE message, not five bells ----------------
# The scheduler pulls jobs in batches, so blocked jobs tend to arrive in bursts within the same
# minute. One bell per job tells the same story five times and interrupts the person chatting
# five times (an inbox full of "bị chặn, cần bạn xem").
delivered = []


async def record_report(chat_id, text, quiet=False, **kw):
    # `**kw` absorbs `ngan` (the short form for Telegram/Zalo). Only `text` is inspected here,
    # since that is what the web chat receives, and it is the FULL version.
    delivered.append({'chat': chat_id, 'text': text, 'quiet': quiet, 'ngan': kw.get('ngan', '')})
    return True


feature.deps.report = record_report
tasks_mod.BAO_GOM_GIAY = 0.15  # shortened for the test; 120 seconds in real life


def blocked_record(title, chat_id):
    """The smallest blocked-job record of the shape `_report` accepts."""
    return {
        'id': 'x',
        'title': title,
        'status': 'blocked',
        'chat_id': chat_id,
        'block_reason': 'Việc này cần thao tác THẬT ra ngoài',
        'block_kind': 'capability',
    }


def run_scenario(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def report_then_wait(records, wait=0.4):
    delivered.clear()
    for record in records:
        await feature._report(record)
    await asyncio.sleep(wait)
    return list(delivered)


async def burst_of_three():
    delivered.clear()
    for title in ('Gửi báo cáo', 'Đăng bài Facebook', 'Tạo đơn hàng'):
        await feature._report(blocked_record(title, 'web:abc'))
    sent_at_once = list(delivered)
    await asyncio.sleep(0.4)
    return sent_at_once, list(delivered)


sent_at_once, sent_later = run_scenario(burst_of_three())
check('ba việc kẹt liền nhau KHÔNG bắn ngay ba tin', sent_at_once == [], sent_at_once)
check('mà gộp thành ĐÚNG MỘT tin', len(sent_later) == 1, sent_later)
digest = sent_later[0]['text']
# All three wait for a PERMISSION, the one thing about a stopped job only the owner decides, and
# the message says so instead of the old "waiting for you to handle".
check('tin đó đếm đúng số việc', '3 việc đang chờ bạn cho phép' in digest, digest)
check(
    'và kể tên cả ba để biết là việc nào',
    all(title in digest for title in ('Gửi báo cáo', 'Đăng bài Facebook', 'Tạo đơn hàng')),
    digest,
)
check('tin gộp vẫn KÊU (đây là thứ cần người ra tay)', sent_later[0]['quiet'] is False)

single = run_scenario(report_then_wait([blocked_record('Chỉ một việc', 'web:abc')]))
# For a single job, "1 việc đang chờ bạn xử lý:" followed by a bullet would make the sentence
# worse just to serve a list nobody needs.
check(
    'chỉ MỘT việc kẹt thì giữ một câu, không biến thành danh sách',
    len(single) == 1 and single[0]['text'].startswith("🔐 Việc 'Chỉ một việc' cần bạn cho phép"),
    single,
)
check(
    'và nói rõ không đồng ý thì không cần làm gì',
    'không cần làm gì' in single[0]['text'],
    single[0]['text'],
)
check('và vẫn nói lý do', 'Lý do:' in single[0]['text'], single[0]['text'])

two_people = run_scenario(
    report_then_wait(
        [blocked_record('Của người A', 'web:aaa'), blocked_record('Của người B', 'web:bbb')]
    )
)
check('hai người nhận khác nhau KHÔNG bị trộn vào một tin', len(two_people) == 2, two_people)
text_by_chat = {message['chat']: message['text'] for message in two_people}
check(
    'mỗi người chỉ nhận việc của mình',
    'Của người A' in text_by_chat.get('web:aaa', '')
    and 'Của người A' not in text_by_chat.get('web:bbb', ''),
    text_by_chat,
)


async def done_and_review():
    delivered.clear()
    for job_id, title, status in (('y', 'Xong rồi', 'done'), ('z', 'Chờ duyệt', 'review')):
        await feature._report(
            {
                'id': job_id,
                'title': title,
                'status': status,
                'chat_id': 'web:abc',
                'result': 'kết quả',
            }
        )
    return list(delivered)


other_statuses = run_scenario(done_and_review())
check(
    'việc XONG vẫn báo ngay và báo lặng',
    any(message['quiet'] and 'Xong rồi' in message['text'] for message in other_statuses),
    other_statuses,
)
# `review` carries a RESULT the owner needs to read; squeezing it into a bullet list would spoil
# exactly the part worth reading, so it deliberately skips the batching.
check(
    'việc CHỜ DUYỆT vẫn báo ngay, không bị gom',
    any(not message['quiet'] and 'Chờ duyệt' in message['text'] for message in other_statuses),
    other_statuses,
)


async def shutdown_before_timer():
    delivered.clear()
    await feature._report(blocked_record('Kẹt lúc sắp tắt', 'web:abc'))
    await feature.xa_het_bao()  # the server stops before the batching timer fires
    return list(delivered)


flushed = run_scenario(shutdown_before_timer())
check(
    'tắt server thì rổ còn treo được bắn nốt, không nuốt mất',
    len(flushed) == 1 and 'Kẹt lúc sắp tắt' in flushed[0]['text'],
    flushed,
)

check(
    'CANARY: cửa gom nằm ở nhánh blocked của _report',
    "if status == 'blocked':\n            await self._report_blocked(task)" in tasks_source
    and '        else:\n            await self._gom_bao(task)' in tasks_source,
)

print()
if failures:
    print(f'FAIL {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('TẤT CẢ PASS')
