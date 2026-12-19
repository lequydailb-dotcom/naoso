"""A Kanban job that runs out of subscription usage waits for the reset instead of using up its
retries.

    python tests/python/test_kanban_het_luot.py

How it went wrong: the chat box already resumed at the right moment through limit_resume, but
the queue only knew `_is_transient`. That matched "429" and returned the job to ready at once,
the dispatcher took it again five seconds later, the three attempts were gone in minutes, and
the job stayed blocked for good although the plan opened again 47 minutes later.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import aux_engine
import tasks
from task_store import TaskStore
from tasks import TasksFeature

ONE_HOUR = 3600

# The tasks table from before the not_before column was added, one column per line.
LEGACY_TASKS_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    brain_root TEXT NOT NULL,
    title TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    route TEXT NOT NULL DEFAULT 'auto',
    capability TEXT NOT NULL DEFAULT 'auto',
    execution_mode TEXT NOT NULL DEFAULT 'auto',
    priority INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'triage',
    needs_approval INTEGER NOT NULL DEFAULT 0,
    block_kind TEXT NOT NULL DEFAULT '',
    block_reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'user',
    chat_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    claimed_by TEXT NOT NULL DEFAULT '',
    claim_expires_at REAL NOT NULL DEFAULT 0,
    last_heartbeat_at REAL NOT NULL DEFAULT 0,
    current_run_id TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
INSERT INTO tasks (id, brain_root, title, normalized_title, status, created_at, updated_at)
VALUES ('t_cu', '/b', 'Cu', 'cu', 'ready', 1, 1);
"""


def save_text(path, text):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


async def no_workflow_events(*_args, **_kwargs):
    return
    yield {}


async def report_delivered(*_args, **_kwargs):
    return True


def build_feature(tmp_path, monkeypatch=None, provider=None):
    """A TasksFeature on tmp_path/brain, optionally pretending `provider` is the engine."""
    brain = tmp_path / 'brain'
    brain.mkdir()
    if provider:
        monkeypatch.setattr(aux_engine, 'read_spec', lambda *a, **k: {'provider': provider})
    feature = TasksFeature(
        tasks.TasksDeps(
            brain_root=lambda vault: str(brain),
            atomic_write_text=save_text,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda name: Path(brain) / 'workflows',
            build_system_prompt=lambda name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [str(brain)],
            report=report_delivered,
        )
    )
    return feature, feature._ensure(str(brain))


def open_store(tmp_path):
    """A bare task store plus the brain folder its jobs belong to."""
    brain = tmp_path / 'brain'
    brain.mkdir()
    return TaskStore(tmp_path / 'q.sqlite3'), str(brain)


def claimed_job(store, root, title, worker, **options):
    task_id = store.enqueue(root, title, 'lam', capability='files', status='ready', **options)
    assert store.claim(task_id, worker)
    return task_id


def seconds_until(task):
    return float(task['not_before']) - time.time()


# Store level ----------------------------------------------------------------


def test_store_holds_a_limited_job_until_reset_without_spending_an_attempt(tmp_path):
    store, root = open_store(tmp_path)
    task_id = claimed_job(store, root, 'Viec', 'w1')
    reset_at = time.time() + ONE_HOUR

    task = store.block(
        task_id,
        'w1',
        'limit',
        'het luot, cho',
        transient=True,
        not_before=reset_at,
        keep_attempt=True,
    )
    # Ready again, but held until the reset, and the attempt is not spent.
    assert task['status'] == 'ready'
    assert abs(float(task['not_before']) - reset_at) < 1
    assert int(task['attempts']) == 0, task['attempts']
    assert 'het luot' in task['block_reason']
    assert store.next_candidate(root) is None

    # An operator moving it by hand clears the hold at once.
    assert store.move(task_id, 'ready', 'operator')
    assert float(store.get_task(task_id)['not_before']) == 0
    assert store.next_candidate(root)['id'] == task_id
    assert store.claim(task_id, 'w2')
    assert float(store.get_task(task_id)['not_before']) == 0
    store.close()


def test_store_counts_the_attempt_when_keep_attempt_is_off(tmp_path):
    # Without keep_attempt the try is counted; with one attempt allowed that means blocked.
    store, root = open_store(tmp_path)
    task_id = claimed_job(store, root, 'Viec', 'w1', max_attempts=1)
    task = store.block(
        task_id,
        'w1',
        'limit',
        'khong biet moc',
        transient=True,
        not_before=time.time() + 60,
        keep_attempt=False,
    )
    assert task['status'] == 'blocked'
    assert float(task['not_before']) == 0
    store.close()


def test_older_store_gains_the_not_before_column(tmp_path):
    db_path = tmp_path / 'cu.sqlite3'
    with closing(sqlite3.connect(str(db_path))) as legacy:
        legacy.executescript(LEGACY_TASKS_SCHEMA)
        legacy.commit()

    store = TaskStore(db_path)
    assert float(store.get_task('t_cu')['not_before']) == 0
    assert store.next_candidate('/b')['id'] == 't_cu'
    store.close()


def test_block_keeps_metadata_and_artifacts(tmp_path):
    """Regression: `_finish` replaced metadata_json with whatever it was handed and
    block() handed nothing, so the specifier's acceptance criteria vanished after a
    single retry."""
    store, root = open_store(tmp_path)
    task_id = store.enqueue(root, 'Viec', 'lam', capability='auto', status='ready')
    assert store.claim(task_id, 'w0')
    store.prepared(task_id, 'w0', 'lam that', 'files', 'auto', metadata={'acceptance': ['co file']})
    assert store.claim(task_id, 'w1')

    task = store.block(
        task_id,
        'w1',
        'limit',
        'het luot',
        transient=True,
        not_before=time.time() + 60,
        keep_attempt=True,
    )
    assert task['status'] == 'ready'
    assert task['metadata'].get('acceptance') == ['co file'], task['metadata']
    store.close()


# Worker level ---------------------------------------------------------------


def test_worker_spots_usage_limits_and_waits_for_the_right_time(tmp_path, monkeypatch):
    feature, root = build_feature(tmp_path, monkeypatch, 'antigravity-cli')
    store = feature.store

    # A message with a known reset: wait that long, attempt not spent.
    with_reset = feature._het_luot(
        "Error: You've hit your session limit · resets in 47 minutes", ''
    )
    assert with_reset and with_reset.engine == 'antigravity-cli'
    assert with_reset.reset_epoch > time.time()
    first_id = claimed_job(store, root, 'IFRS', 'w1')
    task = feature._hoan_vi_het_luot(first_id, 'w1', with_reset)
    assert task['status'] == 'ready' and task['block_kind'] == 'limit'
    wait = seconds_until(task)
    assert 47 * 60 - 30 <= wait <= 47 * 60 + tasks.LIMIT_GRACE_SECONDS + 30, wait
    assert int(task['attempts']) == 0
    assert 'Google Antigravity' in task['block_reason'] and 'Tự chạy lại' in task['block_reason']
    # The dispatcher must not grab it again five seconds later.
    assert store.next_candidate(root) is None

    # A quota error with no reset time: default wait, and this time the attempt counts.
    no_reset = feature._het_luot('429 RESOURCE_EXHAUSTED: quota exceeded for quota metric', '')
    assert no_reset and not no_reset.reset_epoch
    second_id = claimed_job(store, root, 'Khac', 'w2')
    task = feature._hoan_vi_het_luot(second_id, 'w2', no_reset)
    assert task['status'] == 'ready' and int(task['attempts']) == 1
    default_wait = tasks.LIMIT_UNKNOWN_WAIT_SECONDS
    assert default_wait - 30 <= seconds_until(task) <= default_wait + 5

    # The limit sentence is still caught when it only appears in the RESULT,
    # but an article that merely quotes it is not mistaken for one.
    assert feature._het_luot('', "You've hit your session limit · resets 12pm (UTC)")
    article = 'Khi gặp thông báo "You\'ve hit your session limit" thì nên chờ. ' * 12
    assert feature._het_luot('', article) is None
    assert feature._het_luot('TimeoutError: engine', '') is None
    store.close()


def test_worker_blocks_with_a_reason_when_the_reset_is_too_far(tmp_path, monkeypatch):
    # A reset days away is not worth waiting for: block with a clear reason.
    feature, root = build_feature(tmp_path, monkeypatch, 'anthropic-cli')
    three_days_out = int(time.time()) + 3 * 24 * ONE_HOUR
    far_reset = feature._het_luot(f'Claude AI usage limit reached|{three_days_out}', '')
    assert far_reset and far_reset.engine == 'claude-code'
    task_id = claimed_job(feature.store, root, 'Xa', 'w1')
    task = feature._hoan_vi_het_luot(task_id, 'w1', far_reset)
    assert task['status'] == 'blocked' and 'quá xa' in task['block_reason']
    feature.store.close()


def test_run_level_keeps_full_and_still_caps_the_others(tmp_path):
    # (job level, requested level) -> level actually used
    expected = [
        ('full', 'auto', 'full'),
        ('full', 'suggest', 'full'),
        ('suggest', 'auto', 'suggest'),
        ('auto', 'full', 'auto'),
        ('auto', 'auto', 'auto'),
    ]
    for job_level, requested, used in expected:
        assert TasksFeature._muc_chay(job_level, requested) == used, (job_level, requested)


def test_job_time_limit_never_undercuts_the_engine_limit(monkeypatch):
    # The job's wall clock must outlast the engine's own, otherwise we kill it first.
    monkeypatch.setattr(aux_engine, 'bg_max_wall_s', lambda: ONE_HOUR)
    assert TasksFeature._tran_giay_viec() >= ONE_HOUR + 60
    monkeypatch.setattr(aux_engine, 'bg_max_wall_s', lambda: 100)
    assert TasksFeature._tran_giay_viec() == tasks.WORKER_TIMEOUT_SECONDS


# A failed final from the engine ---------------------------------------------


class ErrorFinalCli:
    """Behaves like Claude Code ending a failed turn: some work, then a final flagged is_error."""

    def __init__(self, final_text):
        self.final_text = final_text

    def is_available(self):
        return True

    async def query(self, _prompt):
        yield {'type': 'text', 'content': 'Reading the file.'}
        yield {'type': 'tool_call', 'name': 'Read'}
        yield {'type': 'final', 'content': self.final_text, 'is_error': True, 'subtype': 'success'}


def run_job_ending_in_error(tmp_path, monkeypatch, final_text):
    feature, root = build_feature(tmp_path, monkeypatch, 'anthropic-cli')
    feature._base_cli = lambda *a, **k: ErrorFinalCli(final_text)

    async def run_one():
        task_id = feature.store.enqueue(root, 'Job', 'do it', capability='files', status='ready')
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    task = asyncio.run(run_one())
    feature.store.close()
    return task


def test_error_final_with_unknown_wording_is_never_done(tmp_path, monkeypatch):
    """Regression: a job that ran out of usage ended up in Done with the provider's
    error as its "result". tasks._query ignored the final's is_error flag, and
    limit_learner did not recognise the wording. The flag by itself must now be
    enough to keep the job out of Done."""
    overloaded = 'API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}'
    task = run_job_ending_in_error(tmp_path, monkeypatch, overloaded)
    assert task['status'] != 'done', task['status']
    assert '529' in (task.get('block_reason') or '')


def test_error_final_out_of_extra_usage_waits_for_the_reset(tmp_path, monkeypatch):
    task = run_job_ending_in_error(
        tmp_path, monkeypatch, "You're out of extra usage · resets 3pm (UTC)"
    )
    assert task['status'] == 'ready' and task['block_kind'] == 'limit', (
        task['status'],
        task['block_kind'],
    )
    assert float(task['not_before']) > time.time()


if __name__ == '__main__':
    if importlib.util.find_spec('pytest') is None:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
