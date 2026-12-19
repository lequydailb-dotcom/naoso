"""The chat tool can cancel a Kanban job, using the same path as the Tasks page.

    python tests/run.py kanban_cancel_from_chat

`naota_task` used to queue, answer, accept and fix jobs, yet cancelling still
meant a trip to the Tasks page. These tests hold the new op=cancel to the
page's behaviour: both call `TasksFeature.cancel`, so a running job loses its
worker and anything else simply becomes cancelled. The reason the owner gives
is written to the job's log. Unknown ids, jobs owned by another brain and jobs
that have already ended are all refused, and the permission gate for cancel is
identical to the one for op=fix.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-cancel-'))

import plugins_host  # noqa: E402
import tasks  # noqa: E402
import turn_context  # noqa: E402

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'


async def no_workflow_events(*_args, **_kwargs):
    # No workflow ever runs here, so this async generator ends without yielding.
    return
    yield {}


async def report_delivered(*_args, **_kwargs):
    return True


def build_feature(tmp_path):
    """Return the feature plus two brain folders: ours and a stranger's."""
    own_brain = tmp_path / 'brain'
    foreign_brain = tmp_path / 'other'
    for folder in (own_brain, foreign_brain):
        folder.mkdir(exist_ok=True)

    def resolve_brain(name):
        # A real directory names itself; any other value falls back to ours.
        return name if name and Path(name).is_dir() else str(own_brain)

    feature = tasks.TasksFeature(
        tasks.TasksDeps(
            brain_root=resolve_brain,
            atomic_write_text=lambda path, text: None,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda brain: Path(brain) / 'workflows',
            build_system_prompt=lambda brain: '',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            report=report_delivered,
        )
    )
    return feature, str(own_brain), str(foreign_brain)


def queue_ready_job(feature, brain, title='Report'):
    return feature.store.enqueue(
        feature._ensure(brain),
        title,
        'write report.md',
        capability='files',
        status='ready',
        dedupe_title=False,
    )


def status_of(feature, task_id):
    return feature.store.get_task(task_id)['status']


def event_log(feature, task_id):
    """The job's events as (type, message) pairs."""
    return [(ev['event_type'], ev['message']) for ev in feature.store.list_events(task_id, 50)]


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_cancel', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tool_context(vault):
    """The smallest plugin context: only the brain folder the tool runs in."""
    return type('ToolContext', (), {'vault_root': vault})()


# Shared cancel service ------------------------------------------------------


def test_queued_job_is_cancelled_with_the_reason_in_its_log(tmp_path):
    feature, brain, _ = build_feature(tmp_path)
    task_id = queue_ready_job(feature, brain)

    result = asyncio.run(feature.cancel(task_id, brain=brain, reason='plans changed', by='chat'))

    assert result == {'ok': True, 'cancelled': True, 'stopped': False}, result
    assert status_of(feature, task_id) == 'cancelled'
    expected_event = ('operator_move', 'ready -> cancelled: operator cancel (chat): plans changed')
    assert expected_event in event_log(feature, task_id)


def test_tasks_page_button_writes_the_same_log_line_as_before(tmp_path):
    # With no reason and no caller given, the log line must stay as the page wrote it.
    feature, brain, _ = build_feature(tmp_path)
    task_id = queue_ready_job(feature, brain)
    assert asyncio.run(feature.cancel(task_id, brain='brain'))['ok']
    assert ('operator_move', 'ready -> cancelled: operator cancel') in event_log(feature, task_id)


def test_unknown_foreign_and_finished_jobs_are_not_cancelled(tmp_path):
    feature, brain, foreign = build_feature(tmp_path)

    missing = asyncio.run(feature.cancel('nope', brain=brain))
    assert not missing['ok'] and missing['code'] == 'not_found'

    # Another brain's job looks absent from here and must stay untouched.
    foreign_id = queue_ready_job(feature, foreign)
    refused = asyncio.run(feature.cancel(foreign_id, brain=brain))
    assert not refused['ok'] and refused['code'] == 'not_found'
    assert status_of(feature, foreign_id) == 'ready'

    for end_state in ('done', 'cancelled', 'archived'):
        task_id = queue_ready_job(feature, brain, f'Finished {end_state}')
        assert feature.store.move(task_id, end_state)
        result = asyncio.run(feature.cancel(task_id, brain=brain))
        assert (
            not result['ok'] and result['code'] == 'finished' and result['status'] == end_state
        ), result
        assert status_of(feature, task_id) == end_state


def page_client(feature):
    """A test client for an app that mounts only the Tasks routes."""
    import fastapi
    import fastapi.testclient

    app = fastapi.FastAPI()
    app.include_router(feature.router)
    return fastapi.testclient.TestClient(app)


def test_tasks_page_route_uses_the_shared_cancel(tmp_path):
    feature, brain, _ = build_feature(tmp_path)
    client = page_client(feature)

    def post_cancel(task_id, brain_name):
        return client.post('/kanban/task/cancel', data={'id': task_id, 'brain': brain_name}).json()

    task_id = queue_ready_job(feature, brain)
    assert post_cancel(task_id, 'brain')['ok']
    assert status_of(feature, task_id) == 'cancelled'
    second_try = post_cancel(task_id, 'brain')
    assert second_try['ok'] is False and second_try['error']

    # Swap in a recorder to see exactly what the route hands the service.
    recorded_calls = []

    async def recording_cancel(task_id, brain='', reason='', by='owner'):
        recorded_calls.append((task_id, brain, reason, by))
        return {'ok': True, 'cancelled': True, 'stopped': False}

    feature.cancel = recording_cancel
    post_cancel('k1', '')
    assert recorded_calls == [('k1', 'brain', '', 'owner')], recorded_calls


# The naota_task chat tool ---------------------------------------------------


def test_naota_task_tool_cancels_a_queued_job(tmp_path, monkeypatch):
    feature, brain, foreign = build_feature(tmp_path)
    monkeypatch.setattr(tasks, 'current', lambda: feature)
    plugin = load_task_plugin()
    task_id = queue_ready_job(feature, brain)

    def call_tool(args, vault=brain):
        return asyncio.run(plugin._chay(args, tool_context(vault)))

    # Without an id the tool points the model at op=list and changes nothing.
    reply = call_tool({'op': 'cancel'})
    assert reply.startswith('ERROR') and 'op=list' in reply, reply
    assert status_of(feature, task_id) == 'ready'

    reply = call_tool({'op': 'cancel', 'id': task_id, 'reason': 'khách đổi ý'})
    assert reply.startswith('Đã huỷ việc ' + task_id), reply
    assert status_of(feature, task_id) == 'cancelled'
    logged = [message for _kind, message in event_log(feature, task_id)]
    assert any('operator cancel (chat): khách đổi ý' in message for message in logged)

    reply = call_tool({'op': 'cancel', 'id': task_id})
    assert reply.startswith('ERROR') and 'đã kết thúc' in reply, reply

    reply = call_tool({'op': 'cancel', 'id': 'khong-co'})
    assert reply.startswith('ERROR') and 'không có việc khong-co' in reply, reply

    foreign_id = queue_ready_job(feature, foreign)
    reply = call_tool({'op': 'cancel', 'id': foreign_id})
    assert reply.startswith('ERROR') and status_of(feature, foreign_id) == 'ready', reply

    reply = call_tool({'op': 'cancel', 'id': task_id}, vault='')
    assert reply.startswith('ERROR') and 'brain' in reply


def test_naota_task_tool_stops_a_running_worker_and_keeps_the_reason(tmp_path, monkeypatch):
    feature, brain, _ = build_feature(tmp_path)
    monkeypatch.setattr(tasks, 'current', lambda: feature)
    plugin = load_task_plugin()
    task_id = queue_ready_job(feature, brain)

    async def cancel_while_running():
        worker_started = asyncio.Event()

        async def never_finishes(task):
            worker_started.set()
            await asyncio.sleep(60)
            return 'never', '', False, {}

        feature._execute = never_finishes
        assert await feature._claim_and_spawn(task_id)
        worker = feature._workers[task_id]
        await asyncio.wait_for(worker_started.wait(), 5)
        args = {'op': 'cancel', 'id': task_id, 'reason': 'too slow'}
        reply = await plugin._chay(args, tool_context(brain))
        # The worker ends by being cancelled; collect it without raising.
        await asyncio.gather(worker, return_exceptions=True)
        return reply

    reply = asyncio.run(cancel_while_running())
    assert reply.startswith('Đã dừng và huỷ việc ' + task_id), reply
    task = feature.store.get_task(task_id)
    reason = 'worker cancelled (chat): too slow'
    assert task['status'] == 'cancelled' and task['block_reason'] == reason, task['block_reason']
    assert ('cancelled', reason) in event_log(feature, task_id)
    # Once the worker is gone its pending reason has been used up.
    assert not feature._cancel_reasons


# Permission levels ----------------------------------------------------------


def test_cancel_has_the_same_permission_gate_as_fix():
    handler_ops = []

    def remember_op(args, ctx):
        handler_ops.append(args.get('op'))
        return 'ran'

    tool = {'handler': remember_op, 'min_mode': 'safe', 'name': 'naota_task'}

    def blocked_and_ran(op, mode, as_bot=False):
        """Return (was the call refused, did the handler actually run)."""
        token = None
        if as_bot:
            turn = turn_context.make('telegram', sender_id='u1', chat_id='c1', la_chu=False)
            turn['bot_id'] = 'bot_abc'
            token = turn_context.bind(turn)
        handler_ops.clear()
        call = plugins_host._make_call(tool, None, mode)
        try:
            reply = asyncio.run(call({'op': op, 'id': 'k1'}))
        finally:
            if token is not None:
                turn_context.reset(token)
        return reply.startswith('ERROR') or reply != 'ran', bool(handler_ops)

    for mode in ('full', 'auto', 'suggest', 'gated'):
        for as_bot in (False, True):
            same_as_fix = blocked_and_ran('fix', mode, as_bot)
            assert blocked_and_ran('cancel', mode, as_bot) == same_as_fix, (mode, as_bot)

    # Spelled out: the owner may cancel at full or auto. A read-only turn, a
    # Team step without a gate, and a customer-facing bot below full may not.
    refused = (True, False)
    allowed = (False, True)
    assert blocked_and_ran('cancel', 'full') == allowed
    assert blocked_and_ran('cancel', 'auto') == allowed
    assert blocked_and_ran('cancel', 'suggest') == refused and (
        blocked_and_ran('cancel', 'gated') == refused
    )
    assert blocked_and_ran('cancel', 'auto', as_bot=True) == refused
    assert blocked_and_ran('cancel', 'full', as_bot=True) == allowed
    cancel_args = {'op': 'cancel', 'id': 'k1'}
    assert plugins_host._cap_job_level('naota_task', dict(cancel_args), 'auto') == (cancel_args, '')


if __name__ == '__main__':
    if importlib.util.find_spec('pytest') is None:
        print('skipped: pytest is not installed')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
