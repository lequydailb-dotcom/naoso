"""Team chat T1, task 4: the `team` lane of the Kanban store (team-chat-design spec, 5.4 and 8).

    python tests/run.py team_queue

No model involved. Cases covered: TC14 (A running, C prioritised over B, so A then C then B),
TC15 (priority pressed twice, removed, several prioritised jobs), TC16 (two tabs editing at once,
settled by compare-and-swap), TC17 (a restart while a job is claimed), TC18 (a blocked job gives
up the running slot), TC9 (the same assignment sent twice), and the rule that ordinary Kanban
code never picks up a team job.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-queue-')

import task_store as TS  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


kanban = TS.TaskStore(Path(os.environ['NAOTA_STATE_DIR']) / 'kanban.sqlite3')
BRAIN = 'D:/brain'
TEAM = 'tm_1'


def enqueue_job(title, source, team=TEAM, assignee=''):
    """Queue a team job the way the chat does; returns (task id, created)."""
    return kanban.enqueue_team(
        BRAIN,
        team,
        title,
        title,
        source_ref=source,
        assignee_key=assignee,
        coordinator_key='ag_lan',
        chat_id='web:s1',
    )


def claim_next(team=TEAM, worker='w1'):
    return kanban.claim_team_next(team, worker, lease_s=90)


def waiting_ids(queue):
    return [row['id'] for row in queue['waiting']]


def status_of(task_id):
    return kanban.get_task(task_id)['status']


# Assigning, and an assignment that arrives twice.
job_a, created = enqueue_job('A', 'msg:s1:1')
check(
    'giao việc tạo đúng một việc team_queued',
    created and status_of(job_a) == 'team_queued' and kanban.get_task(job_a)['lane'] == 'team',
)
repeat_a, repeat_created = enqueue_job('A', 'msg:s1:1')
check(
    'TC9 cùng tin nguồn: trả việc cũ, không tạo thêm', repeat_a == job_a and repeat_created is False
)
job_b, _ = enqueue_job('Viết bài', 'msg:s1:2')
job_c, _ = enqueue_job('Viết bài', 'msg:s1:3')
check('hai việc khác nhau cùng tên vẫn là hai việc (không gộp theo tiêu đề)', job_b != job_c)
check('mã Kanban thường không nhặt việc nhóm', kanban.next_candidate(BRAIN) is None)

claimed = claim_next()
check(
    'nhận việc đầu hàng',
    claimed and claimed['id'] == job_a and status_of(job_a) == 'team_running',
)
check('một việc chạy mỗi nhóm: không nhận thêm', claim_next() is None)
queue = kanban.team_queue(TEAM)
check(
    'hàng đợi: đang làm A, chờ B rồi C theo thứ tự thêm',
    [row['title'] for row in queue['running']] == ['A'] and waiting_ids(queue) == [job_b, job_c],
)

# TC14: C is prioritised while A runs.
queue = kanban.team_priority(job_c, True, queue['version'])
check(
    'TC14 ưu tiên C: thứ tự chờ thành C, B; A vẫn đang chạy',
    waiting_ids(queue) == [job_c, job_b] and status_of(job_a) == 'team_running',
)
version_before = queue['version']
pressed_again = kanban.team_priority(job_c, True, queue['version'])
check(
    'TC15 bấm Ưu tiên lần nữa: không đổi gì',
    waiting_ids(pressed_again) == [job_c, job_b] and pressed_again['version'] == version_before,
)
kanban.team_finish(job_a, 'xong A')
claimed = claim_next()
check(
    'TC14 A xong thì C chạy (A không chạy lại, C không chen ngang A)',
    claimed['id'] == job_c and status_of(job_a) == 'done',
)
kanban.team_finish(job_c, 'xong C')
check('TC14 rồi tới B', claim_next()['id'] == job_b)
kanban.team_finish(job_b, 'xong B')

# TC15: several prioritised jobs run in the order they were pressed; removing returns a job home.
job_d, _ = enqueue_job('D', 'msg:s1:4')
job_e, _ = enqueue_job('E', 'msg:s1:5')
job_f, _ = enqueue_job('F', 'msg:s1:6')
queue = kanban.team_queue(TEAM)
for job in (job_f, job_e):
    queue = kanban.team_priority(job, True, queue['version'])
check(
    'TC15 hai việc ưu tiên chạy theo thứ tự bấm, trước việc thường',
    waiting_ids(queue) == [job_f, job_e, job_d],
)
queue = kanban.team_priority(job_f, False, queue['version'])
check(
    'TC15 bỏ ưu tiên: về đúng vị trí theo thứ tự thêm ban đầu',
    waiting_ids(queue) == [job_e, job_d, job_f],
)

# TC16: a second tab still holding the old version.
stale_version = queue['version']
queue = kanban.team_priority(job_d, True, stale_version)
try:
    kanban.team_priority(job_f, True, stale_version)
    check('TC16 tab thứ hai dùng version cũ: 409 kèm hàng đợi mới', False)
except TS.QueueConflict as conflict:
    check(
        'TC16 tab thứ hai dùng version cũ: 409 kèm hàng đợi mới',
        conflict.queue['version'] == queue['version']
        and waiting_ids(conflict.queue) == [job_e, job_d, job_f],
    )
claimed = claim_next()
check(
    'điều phối nhận việc làm đổi version (lệnh ưu tiên cũ sau đó bị từ chối)',
    claimed['id'] == job_e and kanban.team_queue(TEAM)['version'] > queue['version'],
)
try:
    kanban.team_priority(job_f, True, queue['version'])
    check('ưu tiên với version trước lúc nhận việc bị từ chối', False)
except TS.QueueConflict:
    check('ưu tiên với version trước lúc nhận việc bị từ chối', True)

# TC18: a blocked job leaves the running slot, the line moves on, and unblocking puts it back.
kanban.team_block(job_e, 'waiting_user', 'thiếu ngày quay')
queue = kanban.team_queue(TEAM)
check(
    'TC18 bị chặn: rời chỗ chạy, hiện ở mục bị chặn kèm lý do',
    [row['id'] for row in queue['blocked']] == [job_e]
    and queue['running'] == []
    and queue['blocked'][0]['block_kind'] == 'waiting_user',
)
check('TC18 hàng đi tiếp khi một việc bị chặn', claim_next()['id'] == job_d)
kanban.team_unblock(job_e)
check(
    'gỡ chặn: về hàng chờ với vị trí cũ (ưu tiên giữ nguyên, đứng đầu)',
    waiting_ids(kanban.team_queue(TEAM))[0] == job_e,
)

# Amending and cancelling.
revision = kanban.team_amend(job_d, 'thêm: làm bản tiếng Anh')
check(
    'sửa yêu cầu tăng revision',
    revision == 2
    and kanban.get_task(job_d)['team_rev'] == 2
    and 'tiếng Anh' in kanban.get_task(job_d)['intent'],
)
status_before = kanban.team_cancel(job_d)
check(
    'huỷ việc đang chạy: trả trạng thái trước, việc cancelled, chỗ chạy trống',
    status_before == 'team_running'
    and status_of(job_d) == 'cancelled'
    and kanban.team_queue(TEAM)['running'] == [],
)

# TC17: a restart mid-run; the plain Kanban recovery must leave team jobs alone.
orphan = kanban.claim_team_next(TEAM, 'w-old', lease_s=1)
kanban.reclaim_stale(BRAIN, set())
check(
    'reclaim_stale của Kanban không trả việc nhóm về ready',
    status_of(orphan['id']) == 'team_running',
)
check(
    'danh sách việc nhóm đang chạy cho bộ chạy khôi phục',
    [task['id'] for task in kanban.team_running_tasks()] == [orphan['id']],
)
taken_over = kanban.team_take_over(orphan['id'], 'w-new', lease_s=90)
check(
    'tiến trình mới nhận lại việc đang chạy',
    taken_over and kanban.get_task(orphan['id'])['claimed_by'] == 'w-new',
)

# Another team has its own line.
job_x, _ = enqueue_job('X', 'msg:s2:1', team='tm_2')
check('nhóm khác có hàng riêng, chạy song song được', claim_next('tm_2')['id'] == job_x)
check('danh sách nhóm còn việc chờ', set(kanban.teams_with_waiting()) == {TEAM})
check(
    'lịch sử việc xong, huỷ',
    {row['id'] for row in kanban.team_history(TEAM)} >= {job_a, job_b, job_c, job_d},
)

# The plain Kanban board neither sees, edits nor deletes team jobs.
board_task = kanban.enqueue(BRAIN, 'Việc Kanban', 'Việc Kanban')
check(
    'bảng Việc chỉ liệt kê việc Kanban', [t['id'] for t in kanban.list_tasks(BRAIN)] == [board_task]
)
check(
    'kéo thả trên bảng Việc không đụng việc nhóm',
    kanban.move(job_f, 'ready') is False and status_of(job_f) == 'team_queued',
)
check('cấp toàn quyền trên bảng Việc không đụng việc nhóm', kanban.grant_full(job_f) is False)
check('thống kê bảng Việc không đếm việc nhóm', sum(kanban.health(BRAIN)['counts'].values()) == 1)
kanban.archive_by_status(BRAIN, ('done', 'cancelled'))
kanban.purge_terminal(BRAIN, ('done', 'cancelled', 'archived'))
kanban.clear_board(BRAIN)
check(
    'xoá trắng, dọn, lưu trữ bảng Việc giữ nguyên việc nhóm',
    status_of(job_f) == 'team_queued'
    and status_of(job_a) == 'done'
    and kanban.get_task(board_task) is None,
)
same_title = kanban.enqueue(BRAIN, 'F', 'F')
check(
    'gộp theo tiêu đề của Kanban không trả về việc nhóm',
    same_title not in {job_a, job_b, job_c, job_d, job_e, job_f},
)
raise SystemExit(1 if failures else 0)
