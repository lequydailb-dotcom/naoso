"""The autonomous Kanban queue: TaskStore claims and cleanup, the dispatcher, worker reports."""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import time
from pathlib import Path

from task_store import TaskStore
from tasks import TasksDeps, TasksFeature

DAY_SECONDS = 86400


# ---- Fixtures ----


def write_text_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def no_workflow_steps(*_args, **_kwargs):
    # An async generator that yields nothing.
    if False:
        yield {}


async def report_ok(*_args, **_kwargs):
    return True


def make_feature(tmp_path, brains):
    """A TasksFeature wired to the given brain folders; unknown brains fall back to the first."""

    def brain_root(value):
        candidate = Path(str(value))
        return str(candidate) if candidate.is_dir() else str(brains[0])

    deps = TasksDeps(
        brain_root=brain_root,
        atomic_write_text=write_text_file,
        execute_workflow=no_workflow_steps,
        workflows_dir=lambda brain: Path(brain_root(brain)) / 'workflows',
        build_system_prompt=lambda brain: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(p) for p in brains],
        report=report_ok,
    )
    return TasksFeature(deps)


def open_queue(tmp_path, make_brain=True):
    """A TaskStore in tmp_path plus the brain root string it serves."""
    store = TaskStore(tmp_path / 'queue.sqlite3')
    root = str(tmp_path / 'brain')
    if make_brain:
        Path(root).mkdir()
    return store, root


def enqueue_ready(store, root, title, intent, capability='files', **extra):
    return store.enqueue(root, title, intent, capability=capability, status='ready', **extra)


def status_of(store, task_id):
    return store.get_task(task_id)['status']


def capture_reports(feature):
    """Swap the feature's report hook for one that records (text, kwargs) pairs."""
    sent = []

    async def record(chat_id, text, **kwargs):
        sent.append((text, kwargs))

    feature.deps.report = record
    return sent


# ---- Store and migration ----


def test_legacy_json_migrates_once_and_keeps_snapshot(tmp_path):
    brain = tmp_path / 'Brain A'
    legacy_board = brain / 'Naota' / 'kanban.json'
    legacy_board.parent.mkdir(parents=True)
    legacy_task = {
        'id': 't_old',
        'title': 'Legacy task',
        'intent': 'Keep this task',
        'status': 'ready',
        'priority': 2,
        'needs_approval': False,
    }
    legacy_board.write_text(
        json.dumps({'orchestration': 'auto', 'tasks': [legacy_task]}), encoding='utf-8'
    )
    feature = make_feature(tmp_path, [brain])
    root = feature._ensure(str(brain))
    assert feature.store.board_mode(root) == 'auto'
    assert feature.store.get_task('t_old')['intent'] == 'Keep this task'

    # The JSON file stays as a read-only mirror of the SQLite store.
    feature._snapshot(root)
    mirror = json.loads(legacy_board.read_text(encoding='utf-8'))
    assert mirror['schema'] == 2
    assert mirror['source'] == 'kanban.sqlite3'
    assert [t['id'] for t in mirror['tasks']] == ['t_old']
    feature.store.close()


def test_claim_is_compare_and_set_and_targets_exact_task(tmp_path):
    store, root = open_queue(tmp_path)
    first = enqueue_ready(store, root, 'First', 'one')
    second = enqueue_ready(store, root, 'Second', 'two')

    claimed = store.claim(second, 'worker-2')
    assert claimed and claimed['id'] == second
    assert status_of(store, first) == 'ready'
    # A second worker racing for the same task loses.
    assert store.claim(second, 'worker-race') is None

    finished = store.complete(second, 'worker-2', 'finished')
    assert finished['status'] == 'done'
    assert status_of(store, first) == 'ready'
    assert len(store.list_runs(second)) == 1
    store.close()


def test_dependency_waits_and_promotes_after_parent_done(tmp_path):
    store, root = open_queue(tmp_path)
    parent = enqueue_ready(store, root, 'Parent', 'parent')
    child = store.enqueue(root, 'Child', 'child', deps=[parent], capability='files', status='todo')
    assert store.promote_dependencies(root) == 0
    assert store.claim(parent, 'worker-parent')
    store.complete(parent, 'worker-parent', 'ok')
    assert store.promote_dependencies(root) == 1
    assert status_of(store, child) == 'ready'
    store.close()


def test_recovers_only_codex_global_flag_blocks_once(tmp_path):
    store, root = open_queue(tmp_path)
    flag_victim = enqueue_ready(store, root, 'Affected', 'run', capability='code')
    waiting_on_user = enqueue_ready(store, root, 'Needs input', 'wait', capability='external-write')
    assert store.claim(flag_victim, 'worker-a')
    store.block(
        flag_victim,
        'worker-a',
        'engine',
        "Codex lỗi (exit 2): error: unexpected argument '--ask-for-approval' found",
    )
    assert store.claim(waiting_on_user, 'worker-b')
    store.block(waiting_on_user, 'worker-b', 'needs_input', 'Cần người dùng chọn tài khoản')

    # Only the block caused by the removed Codex flag is lifted, and only once.
    assert store.recover_codex_global_flag_blocks(root) == 1
    recovered = store.get_task(flag_victim)
    assert recovered['status'] == 'ready'
    assert recovered['attempts'] == 0
    assert recovered['block_reason'] == ''
    assert status_of(store, waiting_on_user) == 'blocked'
    assert store.recover_codex_global_flag_blocks(root) == 0
    events = store.list_events(flag_victim)
    assert any(event['event_type'] == 'system_recovered' for event in events)
    store.close()


# ---- Dispatcher ----


def test_dispatcher_scans_all_brains_and_workers_finish_independently(tmp_path):
    async def scenario():
        brains = [tmp_path / 'Brain A', tmp_path / 'Brain B']
        for brain in brains:
            brain.mkdir()
        feature = make_feature(tmp_path, brains)

        async def slow_success(task):
            await asyncio.sleep(0.02)
            return f'done {task["title"]}', '', False, {'provider': 'test'}

        feature._execute = slow_success
        task_ids = []
        for index, brain in enumerate(brains):
            root = feature._ensure(str(brain))
            feature.store.set_orchestration(root, 'auto')
            task_ids.append(enqueue_ready(feature.store, root, f'Task {index}', 'execute'))
        feature.start()
        for _ in range(100):
            if all(status_of(feature.store, tid) == 'done' for tid in task_ids):
                break
            await asyncio.sleep(0.02)
        assert [status_of(feature.store, tid) for tid in task_ids] == ['done', 'done']
        assert all(feature.store.list_runs(tid)[0]['status'] == 'completed' for tid in task_ids)
        await feature.shutdown()

    asyncio.run(scenario())


def test_run_selected_task_does_not_pick_older_ready_task(tmp_path):
    async def scenario():
        brain = tmp_path / 'Brain'
        brain.mkdir()
        feature = make_feature(tmp_path, [brain])
        root = feature._ensure(str(brain))
        older = enqueue_ready(feature.store, root, 'Older', 'older', priority=1)
        selected = enqueue_ready(feature.store, root, 'Selected', 'selected', priority=3)

        async def echo_id(task):
            return task['id'], '', False, {}

        feature._execute = echo_id
        assert await feature._claim_and_spawn(selected)
        await feature._workers[selected]
        assert status_of(feature.store, selected) == 'done'
        assert status_of(feature.store, older) == 'ready'
        await feature.shutdown()

    asyncio.run(scenario())


# ---- Board cleanup ----


def test_auto_archive_old_terminal_tasks(tmp_path):
    """Finished one-off jobs do not sit on the board forever: done or cancelled jobs past the
    age limit become archived during housekeeping, while fresh and live jobs stay put."""
    store, root = open_queue(tmp_path, make_brain=False)
    stale_done = store.enqueue(root, 'Xong lâu rồi', 'old-done', status='done')
    stale_cancelled = store.enqueue(root, 'Huỷ lâu rồi', 'old-cancel', status='cancelled')
    fresh_done = store.enqueue(root, 'Mới xong', 'fresh-done', status='done')
    still_ready = store.enqueue(root, 'Đang chờ', 'ready-1', status='ready')
    four_days_ago = time.time() - 4 * DAY_SECONDS
    with store._lock:
        store._db.execute(
            'UPDATE tasks SET updated_at=? WHERE id IN (?,?)',
            (four_days_ago, stale_done, stale_cancelled),
        )
        store._db.commit()

    archived_count = store.archive_old_terminal(root, age_days=3)
    assert archived_count == 2
    assert status_of(store, stale_done) == 'archived'
    assert status_of(store, stale_cancelled) == 'archived'
    assert status_of(store, fresh_done) == 'done'
    assert status_of(store, still_ready) == 'ready'
    # A second run finds nothing more to archive.
    assert store.archive_old_terminal(root, age_days=3) == 0


def test_purge_terminal_deletes_shelved_jobs(tmp_path):
    """A real cleanup: archived and cancelled jobs are deleted from the store with their events
    and runs; live and done jobs are untouched, and only the named brain is cleaned."""
    store, root = open_queue(tmp_path, make_brain=False)
    other_root = str(tmp_path / 'brain-khac')
    archived = store.enqueue(root, 'Đã cất', 'a', status='archived')
    cancelled = store.enqueue(root, 'Đã huỷ', 'c', status='cancelled')
    done = store.enqueue(root, 'Đã xong', 'd', status='done')
    ready = store.enqueue(root, 'Đang chờ', 'r', status='ready')
    other_brain_archived = store.enqueue(other_root, 'Brain khác', 'x', status='archived')

    purged = store.purge_terminal(root)
    assert purged == 2
    assert store.get_task(archived) is None
    assert store.get_task(cancelled) is None
    assert store.get_task(done) is not None
    assert store.get_task(ready) is not None
    assert store.get_task(other_brain_archived) is not None, 'không được dọn lan sang brain khác'
    # Events of a deleted job go with it, leaving no orphans.
    assert store.list_events(archived) == []
    assert store.purge_terminal(root) == 0


def test_purge_terminal_includes_done_when_asked(tmp_path):
    """Done jobs are kept by default as a record of finished work; removed only on request."""
    store, root = open_queue(tmp_path, make_brain=False)
    done = store.enqueue(root, 'Đã xong', 'd', status='done')
    ready = store.enqueue(root, 'Đang chờ', 'r', status='ready')
    assert store.purge_terminal(root, statuses=('done',)) == 1
    assert store.get_task(done) is None
    assert store.get_task(ready) is not None


def test_purge_terminal_never_touches_running_jobs(tmp_path):
    """Safety latch: even when live statuses are passed in, nothing gets deleted."""
    store, root = open_queue(tmp_path, make_brain=False)
    running = store.enqueue(root, 'Đang chạy', 'run', status='running')
    assert store.purge_terminal(root, statuses=('running', 'ready', 'triage')) == 0
    assert store.get_task(running) is not None


def test_clear_board_removes_all_but_running_jobs(tmp_path):
    """Wiping the board removes every job except one a worker currently holds: deleting that
    from the store mid-run would leave an orphaned worker."""
    store, root = open_queue(tmp_path, make_brain=False)
    other_root = str(tmp_path / 'brain-khac')
    statuses = ('triage', 'todo', 'ready', 'review', 'blocked', 'done', 'cancelled', 'archived')
    cleared = [store.enqueue(root, f'Việc {s}', s, status=s) for s in statuses]
    running = store.enqueue(root, 'Đang chạy', 'run', status='running')
    other_brain_ready = store.enqueue(other_root, 'Brain khác', 'x', status='ready')

    removed = store.clear_board(root)
    assert removed == len(cleared)
    assert all(store.get_task(task_id) is None for task_id in cleared)
    assert store.get_task(running) is not None, 'việc đang chạy phải được giữ'
    assert store.get_task(other_brain_ready) is not None, 'không được dọn lan sang brain khác'
    assert store.clear_board(root) == 0


# ---- Worker results: keep the conclusion, drop the running commentary ----

# Seen in the wild: a worker narrates ("Tôi sẽ lần theo...", "Lệnh shell vừa bị chặn...")
# before it concludes. Collecting all of that as the result sent a wall of text to Telegram.
WORKER_NARRATION = [
    'Tôi sẽ lần theo chỗ ShortMason đang xử lý IPN, tìm luồng subscription hiện có.',
    'Lệnh shell vừa bị chặn bởi môi trường sandbox, nên tôi đổi sang truy vấn tối giản.',
    'Tôi đang kiểm tra xem workspace có nguồn truy cập thay thế ngoài shell không.',
]
FINAL_ANSWER = 'Đã tạo file bonus.md, đã kiểm chứng bằng test.'


class ScriptedEngine:
    """Fake engine that replays a fixed event list, the way a real one streams text then final."""

    def __init__(self, events):
        self.events = events

    def is_available(self):
        return True

    async def query(self, _prompt):
        for event in self.events:
            yield event


def text_events(lines):
    return [{'type': 'text', 'content': line} for line in lines]


def test_query_keeps_final_and_drops_narration(tmp_path):
    """The result is the worker's conclusion, not the whole narration."""
    feature = make_feature(tmp_path, [tmp_path / 'Brain'])
    events = text_events(WORKER_NARRATION) + [{'type': 'final', 'content': FINAL_ANSWER}]
    result, error, _ = asyncio.run(feature._query(ScriptedEngine(events), 'p'))
    assert error == ''
    assert result == 'Đã tạo file bonus.md, đã kiểm chứng bằng test.'
    assert 'Tôi sẽ lần theo' not in result


def test_query_without_final_keeps_text(tmp_path):
    """An engine that never sends final (older CLIs) must still yield a non-empty result."""
    feature = make_feature(tmp_path, [tmp_path / 'Brain'])
    events = text_events(['Chỉ có dòng này.'])
    result, _, _ = asyncio.run(feature._query(ScriptedEngine(events), 'p'))
    assert result == 'Chỉ có dòng này.'


def test_needs_input_reason_is_one_short_line(tmp_path):
    """A block reason is one short idea readable on a phone, not 1000 characters of narration."""
    question = 'Cần anh cho biết bonus cộng theo gói nào.'
    raw = '[[NEEDS_INPUT]]\n' + '\n'.join(WORKER_NARRATION) + '\n' + question
    reason = TasksFeature._needs_input_reason(raw)
    assert len(reason) <= 220
    assert '\n' not in reason
    # It takes the LAST idea (the actual question), not the opening commentary.
    assert 'bonus cộng theo gói nào' in reason


def test_report_is_short_and_not_repeated(tmp_path):
    """A Telegram notice is one title line plus a short reason, never the result pasted twice."""
    feature = make_feature(tmp_path, [tmp_path / 'Brain'])
    sent = capture_reports(feature)
    blocked_job = {
        'title': 'Thiết kế credit bonus cho subscription WarriorPlus',
        'status': 'blocked',
        'result': '\n'.join(WORKER_NARRATION * 6),
        'block_reason': 'Cần anh chốt bonus cộng theo gói nào.',
        'chat_id': '1',
    }
    asyncio.run(feature._report(blocked_job))
    message, options = sent[0]
    assert len(message) <= 400, f'thông báo dài {len(message)} ký tự'
    assert 'Thiết kế credit bonus' in message
    assert 'Cần anh chốt bonus cộng theo gói nào.' in message
    # The narrated result is not pasted into a blocked-job notice.
    assert 'Tôi sẽ lần theo' not in message
    assert message.count('Cần anh chốt bonus') == 1
    # A technical stop is Naota's to deal with (Naota Core takes the incident and pings the owner
    # only when a person is truly needed), so the notice is quiet and says nothing is required.
    # Only a permission request still rings; see test_viec_nen_hop_ly.py.
    assert options.get('quiet') is True, options
    assert 'không cần làm gì' in message


def test_report_done_sends_full_result_with_short_copy(tmp_path):
    """A finished job sends the FULL result plus a short copy for outside channels.

    The contract changed because of a concrete bug: a background job finishing did not push its
    whole result into the chat where it was asked for, only onto the Tasks page.

    The old code cut the result to 240 characters for every channel. That suits Telegram, a
    glance on a phone, but not the web chat: the person who just handed over the job got a
    stub and an invitation to read the rest elsewhere. Now `_report` sends both and
    `_notify_owner` picks per channel: web and the inbox get the full `text`, Telegram and Zalo
    get `ngan`.
    """
    feature = make_feature(tmp_path, [tmp_path / 'Brain'])
    sent = capture_reports(feature)
    finished_job = {
        'title': 'Lấy bảng giá Submagic',
        'status': 'done',
        'result': 'Đã lấy xong bảng giá.\n' + ('chi tiết dài ' * 200),
        'chat_id': '1',
    }
    asyncio.run(feature._report(finished_job))
    message, options = sent[0]
    assert 'Lấy bảng giá Submagic' in message
    assert 'Đã lấy xong bảng giá.' in message
    # Canary: the full result must arrive. The old version cut it to <= 400 characters.
    assert 'chi tiết dài' in message and len(message) > 2000, len(message)
    # Plus a short copy small enough to glance at on a phone.
    assert 0 < len(options.get('ngan', '')) <= 400, options.get('ngan')
    assert 'Lấy bảng giá Submagic' in options['ngan']
    # A clean finish is reported quietly: it still reaches the chat that asked and the inbox,
    # but raises no red dot and no push notification.
    assert options.get('quiet') is True, options


if __name__ == '__main__':
    # CI runs each file as a plain script, not through pytest. Without this block the file
    # would only define functions and exit 0, "green" without running one assertion. Seven
    # files were once in that state and four of their assertions were silently red (see
    # CHANGELOG).
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
