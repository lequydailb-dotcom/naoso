"""When a step of a `wf:` Kanban job hits the plan's usage limit, the job waits for the reset
instead of burning through its attempts.

    python tests/python/test_kanban_workflow_limit.py

A workflow step rewrites "You've hit your limit · resets 4:40am" as a Vietnamese sentence before
the queue gets to see it. The queue could not read that sentence, and `_is_transient` caught the
bare word "reset" in it, so the job went right back to ready and spent all three attempts in about
seven seconds. The step now puts the reset time it already parsed into its `error` event, and the
queue keeps the job back until that time.
"""

from _paths import SERVER  # noqa: E402
import asyncio
import importlib.util
import time
from pathlib import Path

import tasks
from tasks import TasksDeps
from tasks import TasksFeature

TRANSLATED_LIMIT_MESSAGE = (
    'Gói Claude Code đã hết lượt trong cửa sổ hiện tại (nhà cung cấp nói: resets 4:40am). '
    'Muốn chạy ngay thì đổi sang model khác ở trang Models.'
)
FORTY_SEVEN_MINUTES = 47 * 60
SLACK_SECONDS = 30


def write_text_file(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


async def accept_any_report(*_args, **_kwargs):
    return True


def build_feature(tmp_path, workflow_runner):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    brain_dir = str(brain)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _vault: brain_dir,
            atomic_write_text=write_text_file,
            execute_workflow=workflow_runner,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [brain_dir],
            report=accept_any_report,
        )
    )
    return feature, brain_dir


def run_workflow_job(feature, brain):
    """Queue a wf: job, let one worker pass handle it, and return (root, stored task)."""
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


def test_a_step_limit_holds_the_job_until_the_reset(tmp_path):
    reset_at = time.time() + FORTY_SEVEN_MINUTES
    limit = {'engine': 'claude-code', 'reset_epoch': reset_at, 'reset_text': 'resets 4:40am'}

    async def workflow_out_of_usage(*_args, **_kwargs):
        yield {'type': 'step_start', 'i': 0}
        yield {'type': 'step_error', 'i': 0, 'content': TRANSLATED_LIMIT_MESSAGE}
        yield {'type': 'error', 'i': 0, 'content': TRANSLATED_LIMIT_MESSAGE, 'limit': limit}

    feature, brain = build_feature(tmp_path, workflow_out_of_usage)
    root, task = run_workflow_job(feature, brain)

    assert task['status'] == 'ready' and task['block_kind'] == 'limit', task
    wait = seconds_until(task)
    latest = FORTY_SEVEN_MINUTES + tasks.LIMIT_GRACE_SECONDS + SLACK_SECONDS
    assert FORTY_SEVEN_MINUTES - SLACK_SECONDS <= wait <= latest, wait
    # Sitting out a reset does not use up an attempt.
    assert int(task['attempts']) == 0
    # Nor may the dispatcher grab it again right away.
    assert feature.store.next_candidate(root) is None
    feature.store.close()


def test_a_step_limit_without_a_reset_time_waits_the_default_interval(tmp_path):
    no_reset = {'engine': 'codex', 'reset_epoch': 0}

    async def workflow_out_of_usage(*_args, **_kwargs):
        yield {'type': 'error', 'i': 0, 'content': TRANSLATED_LIMIT_MESSAGE, 'limit': no_reset}

    feature, brain = build_feature(tmp_path, workflow_out_of_usage)
    _root, task = run_workflow_job(feature, brain)

    assert task['status'] == 'ready' and task['block_kind'] == 'limit', task
    default_wait = tasks.LIMIT_UNKNOWN_WAIT_SECONDS
    assert default_wait - SLACK_SECONDS <= seconds_until(task) <= default_wait + 5
    feature.store.close()


def test_the_limit_sentence_is_not_mistaken_for_a_network_blip():
    assert not TasksFeature._is_transient(TRANSLATED_LIMIT_MESSAGE)
    # Genuine network trouble still counts as transient.
    assert TasksFeature._is_transient('ConnectionResetError: connection reset by peer')
    assert TasksFeature._is_transient('TimeoutError: timed out')


def test_metadata_without_a_limit_yields_nothing():
    for metadata in (None, {'route': 'wf:x'}, {'limit': {}}):
        assert TasksFeature._limit_from_meta(metadata) is None, metadata
    with_limit = {'limit': {'engine': 'claude-code', 'reset_epoch': '123'}}
    parsed = TasksFeature._limit_from_meta(with_limit)
    assert parsed and parsed.engine == 'claude-code' and parsed.reset_epoch == 123.0


MAIN_SNIPPETS = (
    'def _step_subscription_limit(',
    'plan_reset = _step_subscription_limit(output, engine_error, provider)',
    'closing["limit"] = plan_reset',
)


def test_the_step_error_event_carries_the_reset_time():
    main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    for snippet in MAIN_SNIPPETS:
        assert snippet in main_source, snippet


if __name__ == '__main__':
    import sys

    if importlib.util.find_spec('pytest') is None:
        print('skip: pytest is not installed')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
