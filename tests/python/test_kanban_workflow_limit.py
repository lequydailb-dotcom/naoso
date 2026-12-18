"""A `wf:` Kanban job whose workflow step runs out of plan usage waits for the
reset rather than spending its attempts.

    python tests/python/test_kanban_workflow_limit.py

Workflow steps translate "You've hit your limit · resets 4:40am" into a
Vietnamese sentence before the queue ever sees it. The queue could not parse
that sentence, and `_is_transient` matched the plain word "reset" inside it, so
the job bounced straight back to ready and used up all three attempts in about
seven seconds. Now the step passes the reset point it already parsed inside its
`error` event, and the queue holds the job until then.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import time
from pathlib import Path

import tasks as tasks_mod
from tasks import TasksDeps
from tasks import TasksFeature

TRANSLATED_LIMIT_MESSAGE = (
    'Gói Claude Code đã hết lượt trong cửa sổ hiện tại (nhà cung cấp nói: resets 4:40am). '
    'Muốn chạy ngay thì đổi sang model khác ở trang Models.'
)
FORTY_SEVEN_MINUTES = 47 * 60


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def _accept_report(*_args, **_kwargs):
    return True


def build_feature(tmp_path, workflow_runner):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    deps = TasksDeps(
        brain_root=lambda vault: str(brain),
        atomic_write_text=_write_file,
        execute_workflow=workflow_runner,
        workflows_dir=lambda name: Path(brain) / 'workflows',
        build_system_prompt=lambda name: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(brain)],
        report=_accept_report,
    )
    return TasksFeature(deps), str(brain)


def run_workflow_job(feature, brain):
    """Queue a wf: job, run one worker pass over it, and return (root, stored task)."""
    root = feature._ensure(brain)
    task_id = feature.store.enqueue(
        root, 'Clip', 'chạy quy trình', capability='files', status='ready', route='wf:san-xuat-clip'
    )
    claimed = feature.store.claim(task_id, 'w')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w'))
    return root, feature.store.get_task(task_id)


def seconds_until(task):
    return float(task['not_before']) - time.time()


def test_step_limit_defers_the_job_to_the_reset(tmp_path):
    reset_at = time.time() + FORTY_SEVEN_MINUTES
    limit_info = {'engine': 'claude-code', 'reset_epoch': reset_at, 'reset_text': 'resets 4:40am'}

    async def failing_workflow(*_args, **_kwargs):
        yield {'type': 'step_start', 'i': 0}
        yield {'type': 'step_error', 'i': 0, 'content': TRANSLATED_LIMIT_MESSAGE}
        yield {'type': 'error', 'i': 0, 'content': TRANSLATED_LIMIT_MESSAGE, 'limit': limit_info}

    feature, brain = build_feature(tmp_path, failing_workflow)
    root, task = run_workflow_job(feature, brain)

    assert task['status'] == 'ready' and task['block_kind'] == 'limit', task
    wait = seconds_until(task)
    upper = FORTY_SEVEN_MINUTES + tasks_mod.LIMIT_GRACE_SECONDS + 30
    assert FORTY_SEVEN_MINUTES - 30 <= wait <= upper, wait
    # Waiting out a reset is not a failed try.
    assert int(task['attempts']) == 0
    # And the dispatcher must not pick it straight back up.
    assert feature.store.next_candidate(root) is None
    feature.store.close()


def test_step_limit_without_a_reset_time_waits_the_fixed_interval(tmp_path):
    async def failing_workflow(*_args, **_kwargs):
        yield {
            'type': 'error',
            'i': 0,
            'content': TRANSLATED_LIMIT_MESSAGE,
            'limit': {'engine': 'codex', 'reset_epoch': 0},
        }

    feature, brain = build_feature(tmp_path, failing_workflow)
    _root, task = run_workflow_job(feature, brain)

    assert task['status'] == 'ready' and task['block_kind'] == 'limit', task
    default_wait = tasks_mod.LIMIT_UNKNOWN_WAIT_SECONDS
    assert default_wait - 30 <= seconds_until(task) <= default_wait + 5
    feature.store.close()


def test_plan_limit_sentence_is_not_a_transient_network_error():
    assert not TasksFeature._is_transient(TRANSLATED_LIMIT_MESSAGE)
    # Real network hiccups are still treated as transient.
    assert TasksFeature._is_transient('ConnectionResetError: connection reset by peer')
    assert TasksFeature._is_transient('TimeoutError: timed out')


def test_meta_without_limit_is_ignored():
    for meta in (None, {'route': 'wf:x'}, {'limit': {}}):
        assert TasksFeature._limit_from_meta(meta) is None, meta
    parsed = TasksFeature._limit_from_meta(
        {'limit': {'engine': 'claude-code', 'reset_epoch': '123'}}
    )
    assert parsed and parsed.engine == 'claude-code' and parsed.reset_epoch == 123.0


def test_workflow_step_error_carries_the_reset_point():
    main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    for snippet in (
        'def _step_subscription_limit(',
        'plan_reset = _step_subscription_limit(output, engine_error, provider)',
        'closing["limit"] = plan_reset',
    ):
        assert snippet in main_src, snippet


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skip: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
