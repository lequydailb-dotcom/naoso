"""Kanban work that runs on its own: TaskStore claims and cleanup, the dispatcher, worker reports."""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import time
from pathlib import Path

from task_store import TaskStore
from tasks import TasksDeps, TasksFeature

DAY_SECONDS = 86400
LIVE_STATUSES = ('running', 'ready', 'triage')


# ---- shared helpers ----


def save_text(path, text):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


async def empty_workflow(*_args, **_kwargs):
    """Async generator with no steps at all."""
    return
    yield  # pragma: no cover - only makes this function a generator


async def accept_report(*_args, **_kwargs):
    return True


def build_feature(tmp_path, brains):
    """TasksFeature over `brains`; a value that is not an existing folder maps to brains[0]."""
    fallback = str(brains[0])

    def resolve_brain(value):
        folder = Path(str(value))
        if folder.is_dir():
            return str(folder)
        return fallback

    return TasksFeature(
        TasksDeps(
            brain_root=resolve_brain,
            atomic_write_text=save_text,
            execute_workflow=empty_workflow,
            workflows_dir=lambda brain: Path(resolve_brain(brain)) / 'workflows',
            build_system_prompt=lambda brain: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [str(folder) for folder in brains],
            report=accept_report,
        )
    )


def new_store(tmp_path, with_brain_dir=True):
    """Fresh TaskStore under tmp_path, together with the brain path it works for."""
    brain_path = tmp_path / 'brain'
    if with_brain_dir:
        brain_path.mkdir()
    return TaskStore(tmp_path / 'queue.sqlite3'), str(brain_path)


def add_ready(store, root, title, intent, capability='files', **extra):
    return store.enqueue(root, title, intent, capability=capability, status='ready', **extra)


def current_status(store, task_id):
    return store.get_task(task_id)['status']


def gone(store, *task_ids):
    return all(store.get_task(task_id) is None for task_id in task_ids)


def kept(store, *task_ids):
    return all(store.get_task(task_id) is not None for task_id in task_ids)


def record_reports(feature):
    """Replace the report hook with one that keeps every (text, options) it is given."""
    delivered = []

    async def keep(chat_id, text, **options):
        delivered.append((text, options))

    feature.deps.report = keep
    return delivered


# ---- store and the one-time JSON migration ----


def test_old_kanban_json_is_imported_and_mirrored(tmp_path):
    brain = tmp_path / 'Brain A'
    board_file = brain / 'Naota' / 'kanban.json'
    board_file.parent.mkdir(parents=True)
    old_board = {
        'orchestration': 'auto',
        'tasks': [
            {
                'id': 't_old',
                'title': 'Legacy task',
                'intent': 'Keep this task',
                'status': 'ready',
                'priority': 2,
                'needs_approval': False,
            }
        ],
    }
    board_file.write_text(json.dumps(old_board), encoding='utf-8')
    feature = build_feature(tmp_path, [brain])
    brain_key = feature._ensure(str(brain))
    assert feature.store.board_mode(brain_key) == 'auto'
    assert feature.store.get_task('t_old')['intent'] == 'Keep this task'

    # Afterwards the JSON file is only a read-only copy of what SQLite holds.
    feature._snapshot(brain_key)
    mirror = json.loads(board_file.read_text(encoding='utf-8'))
    assert mirror['schema'] == 2
    assert mirror['source'] == 'kanban.sqlite3'
    assert [task['id'] for task in mirror['tasks']] == ['t_old']
    feature.store.close()


def test_claim_takes_only_the_named_task_once(tmp_path):
    store, root = new_store(tmp_path)
    untouched = add_ready(store, root, 'First', 'one')
    target = add_ready(store, root, 'Second', 'two')

    taken = store.claim(target, 'worker-2')
    assert taken and taken['id'] == target
    assert current_status(store, untouched) == 'ready'
    # Whoever comes second for the same task gets nothing.
    assert store.claim(target, 'worker-race') is None

    assert store.complete(target, 'worker-2', 'finished')['status'] == 'done'
    assert current_status(store, untouched) == 'ready'
    assert len(store.list_runs(target)) == 1
    store.close()


def test_child_becomes_ready_once_parent_is_done(tmp_path):
    store, root = new_store(tmp_path)
    parent = add_ready(store, root, 'Parent', 'parent')
    child = store.enqueue(root, 'Child', 'child', deps=[parent], capability='files', status='todo')
    assert store.promote_dependencies(root) == 0, 'parent still open'
    assert store.claim(parent, 'worker-parent')
    store.complete(parent, 'worker-parent', 'ok')
    assert store.promote_dependencies(root) == 1
    assert current_status(store, child) == 'ready'
    store.close()


def test_only_the_removed_codex_flag_block_is_lifted_once(tmp_path):
    store, root = new_store(tmp_path)
    codex_victim = add_ready(store, root, 'Affected', 'run', capability='code')
    asks_owner = add_ready(store, root, 'Needs input', 'wait', capability='external-write')
    old_flag_error = "Codex lỗi (exit 2): error: unexpected argument '--ask-for-approval' found"
    assert store.claim(codex_victim, 'worker-a')
    store.block(codex_victim, 'worker-a', 'engine', old_flag_error)
    assert store.claim(asks_owner, 'worker-b')
    store.block(asks_owner, 'worker-b', 'needs_input', 'Cần người dùng chọn tài khoản')

    # The first sweep lifts exactly the Codex-flag block; a second sweep finds nothing.
    assert store.recover_codex_global_flag_blocks(root) == 1
    lifted = store.get_task(codex_victim)
    assert lifted['status'] == 'ready'
    assert lifted['attempts'] == 0
    assert lifted['block_reason'] == ''
    assert current_status(store, asks_owner) == 'blocked'
    assert store.recover_codex_global_flag_blocks(root) == 0
    event_types = {event['event_type'] for event in store.list_events(codex_victim)}
    assert 'system_recovered' in event_types
    store.close()


# ---- dispatcher ----


async def wait_until(condition, rounds=100, pause=0.02):
    for _ in range(rounds):
        if condition():
            return
        await asyncio.sleep(pause)


def test_dispatcher_serves_every_brain_and_each_worker_finishes(tmp_path):
    async def finish_slowly(task):
        await asyncio.sleep(0.02)
        return f'done {task["title"]}', '', False, {'provider': 'test'}

    async def drive():
        brains = [tmp_path / 'Brain A', tmp_path / 'Brain B']
        for folder in brains:
            folder.mkdir()
        feature = build_feature(tmp_path, brains)
        feature._execute = finish_slowly
        queued = []
        for number, folder in enumerate(brains):
            brain_key = feature._ensure(str(folder))
            feature.store.set_orchestration(brain_key, 'auto')
            queued.append(add_ready(feature.store, brain_key, f'Task {number}', 'execute'))

        def statuses():
            return [current_status(feature.store, task_id) for task_id in queued]

        feature.start()
        await wait_until(lambda: all(status == 'done' for status in statuses()))
        assert statuses() == ['done', 'done']
        assert all(
            feature.store.list_runs(task_id)[0]['status'] == 'completed' for task_id in queued
        )
        await feature.shutdown()

    asyncio.run(drive())


def test_running_a_chosen_task_leaves_older_ready_work_alone(tmp_path):
    async def return_own_id(task):
        return task['id'], '', False, {}

    async def drive():
        brain = tmp_path / 'Brain'
        brain.mkdir()
        feature = build_feature(tmp_path, [brain])
        brain_key = feature._ensure(str(brain))
        earlier = add_ready(feature.store, brain_key, 'Older', 'older', priority=1)
        chosen = add_ready(feature.store, brain_key, 'Selected', 'selected', priority=3)
        feature._execute = return_own_id
        assert await feature._claim_and_spawn(chosen)
        await feature._workers[chosen]
        assert current_status(feature.store, chosen) == 'done'
        assert current_status(feature.store, earlier) == 'ready'
        await feature.shutdown()

    asyncio.run(drive())


# ---- tidying the board ----


def backdate(store, days, *task_ids):
    placeholders = ','.join('?' for _ in task_ids)
    stamp = time.time() - days * DAY_SECONDS
    with store._lock:
        store._db.execute(
            f'UPDATE tasks SET updated_at=? WHERE id IN ({placeholders})', (stamp, *task_ids)
        )
        store._db.commit()


def test_old_finished_jobs_are_archived_by_housekeeping(tmp_path):
    """One-off jobs that ended (done or cancelled) longer ago than the limit get archived, so the
    board does not fill up forever; recent and still-open jobs are left as they are."""
    store, root = new_store(tmp_path, with_brain_dir=False)
    long_done = store.enqueue(root, 'Xong lâu rồi', 'old-done', status='done')
    long_cancelled = store.enqueue(root, 'Huỷ lâu rồi', 'old-cancel', status='cancelled')
    recent_done = store.enqueue(root, 'Mới xong', 'fresh-done', status='done')
    waiting = store.enqueue(root, 'Đang chờ', 'ready-1', status='ready')
    backdate(store, 4, long_done, long_cancelled)

    assert store.archive_old_terminal(root, age_days=3) == 2
    assert current_status(store, long_done) == 'archived'
    assert current_status(store, long_cancelled) == 'archived'
    assert current_status(store, recent_done) == 'done'
    assert current_status(store, waiting) == 'ready'
    assert store.archive_old_terminal(root, age_days=3) == 0, 'nothing left to archive'


def test_purge_removes_archived_and_cancelled_of_one_brain(tmp_path):
    """Purging really deletes archived and cancelled jobs, events and runs included; open and done
    jobs stay, and no other brain is touched."""
    store, root = new_store(tmp_path, with_brain_dir=False)
    neighbour = str(tmp_path / 'brain-khac')
    shelved = store.enqueue(root, 'Đã cất', 'a', status='archived')
    dropped = store.enqueue(root, 'Đã huỷ', 'c', status='cancelled')
    finished = store.enqueue(root, 'Đã xong', 'd', status='done')
    waiting = store.enqueue(root, 'Đang chờ', 'r', status='ready')
    neighbour_shelved = store.enqueue(neighbour, 'Brain khác', 'x', status='archived')

    assert store.purge_terminal(root) == 2
    assert gone(store, shelved)
    assert gone(store, dropped)
    assert kept(store, finished)
    assert kept(store, waiting)
    assert kept(store, neighbour_shelved), 'không được dọn lan sang brain khác'
    # The deleted job's events leave with it.
    assert store.list_events(shelved) == []
    assert store.purge_terminal(root) == 0


def test_purge_deletes_done_jobs_only_on_request(tmp_path):
    """Done jobs are kept as a log of finished work unless the caller asks for them."""
    store, root = new_store(tmp_path, with_brain_dir=False)
    finished = store.enqueue(root, 'Đã xong', 'd', status='done')
    waiting = store.enqueue(root, 'Đang chờ', 'r', status='ready')
    assert store.purge_terminal(root, statuses=('done',)) == 1
    assert gone(store, finished)
    assert kept(store, waiting)


def test_purge_refuses_live_statuses(tmp_path):
    """Even when a caller passes live statuses, the purge deletes nothing."""
    store, root = new_store(tmp_path, with_brain_dir=False)
    in_progress = store.enqueue(root, 'Đang chạy', 'run', status='running')
    assert store.purge_terminal(root, statuses=LIVE_STATUSES) == 0
    assert kept(store, in_progress)


def test_clearing_the_board_spares_the_running_job(tmp_path):
    """Clearing the board deletes everything except a job a worker holds right now, since
    removing it mid-run would strand that worker."""
    store, root = new_store(tmp_path, with_brain_dir=False)
    neighbour = str(tmp_path / 'brain-khac')
    every_other_status = (
        'triage',
        'todo',
        'ready',
        'review',
        'blocked',
        'done',
        'cancelled',
        'archived',
    )
    removable = [
        store.enqueue(root, f'Việc {status}', status, status=status)
        for status in every_other_status
    ]
    in_progress = store.enqueue(root, 'Đang chạy', 'run', status='running')
    neighbour_waiting = store.enqueue(neighbour, 'Brain khác', 'x', status='ready')

    assert store.clear_board(root) == len(removable)
    assert gone(store, *removable)
    assert kept(store, in_progress), 'việc đang chạy phải được giữ'
    assert kept(store, neighbour_waiting), 'không được dọn lan sang brain khác'
    assert store.clear_board(root) == 0


# ---- worker output: keep the conclusion, not the thinking aloud ----

# Taken from real runs: a worker talks through its steps ("Tôi sẽ lần theo...", "Lệnh shell vừa
# bị chặn...") before it concludes, and keeping all of it sent a wall of text to Telegram.
THINKING_ALOUD = [
    'Tôi sẽ lần theo chỗ ShortMason đang xử lý IPN, tìm luồng subscription hiện có.',
    'Lệnh shell vừa bị chặn bởi môi trường sandbox, nên tôi đổi sang truy vấn tối giản.',
    'Tôi đang kiểm tra xem workspace có nguồn truy cập thay thế ngoài shell không.',
]
CONCLUSION = 'Đã tạo file bonus.md, đã kiểm chứng bằng test.'


class ReplayEngine:
    """Engine double that streams a fixed list of events, like a real engine's text then final."""

    def __init__(self, events):
        self._events = list(events)

    def is_available(self):
        return True

    async def query(self, _prompt):
        for event in self._events:
            yield event


def as_text_events(lines):
    return [{'type': 'text', 'content': line} for line in lines]


def run_query(tmp_path, events):
    feature = build_feature(tmp_path, [tmp_path / 'Brain'])
    return asyncio.run(feature._query(ReplayEngine(events), 'p'))


def test_result_is_the_final_answer_without_the_narration(tmp_path):
    """What gets stored is the worker's conclusion, not everything it said on the way."""
    stream = as_text_events(THINKING_ALOUD) + [{'type': 'final', 'content': CONCLUSION}]
    result, error, _ = run_query(tmp_path, stream)
    assert error == ''
    assert result == 'Đã tạo file bonus.md, đã kiểm chứng bằng test.'
    assert 'Tôi sẽ lần theo' not in result


def test_text_is_kept_when_no_final_event_arrives(tmp_path):
    """Older CLIs never send a final event; the result must still not be empty."""
    result, _, _ = run_query(tmp_path, as_text_events(['Chỉ có dòng này.']))
    assert result == 'Chỉ có dòng này.'


def test_needs_input_reason_fits_one_short_line(tmp_path):
    """The block reason must read as one short line on a phone, not a page of narration."""
    owner_question = 'Cần anh cho biết bonus cộng theo gói nào.'
    worker_output = '\n'.join(['[[NEEDS_INPUT]]', *THINKING_ALOUD, owner_question])
    reason = TasksFeature._needs_input_reason(worker_output)
    assert len(reason) <= 220
    assert '\n' not in reason
    # The LAST idea is the real question; the opening commentary is not it.
    assert 'bonus cộng theo gói nào' in reason


def deliver_report(tmp_path, job):
    feature = build_feature(tmp_path, [tmp_path / 'Brain'])
    delivered = record_reports(feature)
    asyncio.run(feature._report(job))
    return delivered[0]


def test_blocked_notice_is_short_quiet_and_said_once(tmp_path):
    """A Telegram notice for a blocked job: a title line and a short reason, nothing doubled."""
    text, options = deliver_report(
        tmp_path,
        {
            'title': 'Thiết kế credit bonus cho subscription WarriorPlus',
            'status': 'blocked',
            'result': '\n'.join(THINKING_ALOUD * 6),
            'block_reason': 'Cần anh chốt bonus cộng theo gói nào.',
            'chat_id': '1',
        },
    )
    assert len(text) <= 400, f'thông báo dài {len(text)} ký tự'
    assert 'Thiết kế credit bonus' in text
    assert 'Cần anh chốt bonus cộng theo gói nào.' in text
    # The narrated result is not copied into a blocked notice.
    assert 'Tôi sẽ lần theo' not in text
    assert text.count('Cần anh chốt bonus') == 1
    # A technical stop is Naota's own problem (Naota Core takes the incident and only pings the
    # owner when a person is truly needed), so the notice is quiet and says no action is needed.
    # Permission requests are the one kind that still rings; see test_viec_nen_hop_ly.py.
    assert options.get('quiet') is True, options
    assert 'không cần làm gì' in text


def test_done_notice_carries_the_whole_result_and_a_short_copy(tmp_path):
    """A finished job reports its FULL result, plus a short copy for outside channels.

    This changed after a real bug: a background job that finished only showed its result on the
    Tasks page, not in the chat that asked for it.

    The old code cut every result to 240 characters. Fine for a glance on Telegram, wrong for the
    web chat, where the person who handed over the job got a stub and a pointer elsewhere.
    `_report` now sends both versions and `_notify_owner` picks per channel: web and the inbox
    use the full `text`, Telegram and Zalo use `ngan`.
    """
    long_result = 'Đã lấy xong bảng giá.\n' + ('chi tiết dài ' * 200)
    text, options = deliver_report(
        tmp_path,
        {'title': 'Lấy bảng giá Submagic', 'status': 'done', 'result': long_result, 'chat_id': '1'},
    )
    assert 'Lấy bảng giá Submagic' in text
    assert 'Đã lấy xong bảng giá.' in text
    # Canary for the full result; the previous version cut it to at most 400 characters.
    assert 'chi tiết dài' in text and len(text) > 2000, len(text)
    short_copy = options.get('ngan', '')
    assert 0 < len(short_copy) <= 400, options.get('ngan')
    assert 'Lấy bảng giá Submagic' in options['ngan']
    # A clean finish is quiet: it reaches the asking chat and the inbox, but no red dot or push.
    assert options.get('quiet') is True, options


if __name__ == '__main__':
    # CI runs every file as a plain script rather than through pytest. Without this block the
    # module would just define functions and exit 0, green without a single assertion run. Seven
    # files once sat in that state, hiding four red assertions (see CHANGELOG).
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
