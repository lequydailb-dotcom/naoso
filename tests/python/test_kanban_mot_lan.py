"""A Kanban task that is retried must not send, post or order a second time.

once_ledger.py writes every outside action of a task into a ledger, keyed by a fingerprint of
task id, tool and arguments, before the call goes out. A finished entry answers the repeat with
the stored result. An entry left half way (timeout, cancel, crashed server) is not retried on its
own: the owner is asked whether it really went out.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
from pathlib import Path

import once_ledger
import turn_context
from tasks import TasksDeps, TasksFeature

JOB = 'kanban:t_demo'
QUOTE_ARGS = {'threadId': 'lan', 'message': 'Báo giá'}
TIMEOUT_REPLY = 'ERROR: gọi tool lỗi: TimeoutError: '


def use_fresh_ledger(tmp_path):
    once_ledger.configure(tmp_path / 'once.sqlite3')


def recording_tool(reply='Đã gửi'):
    """A fake outside tool: returns (list of argument dicts it got, the coroutine function)."""
    received = []

    async def tool(args):
        received.append(dict(args))
        return reply

    return received, tool


def run_once(tool_name, args, tool, **job):
    return asyncio.run(once_ledger.run(tool_name, args, tool, **job))


def leave_started_entry(job, args, target):
    """Pretend an earlier server process died right after logging `started` for this call."""
    fingerprint = once_ledger.fingerprint(job, 'zalo_send_message', args)
    connection = once_ledger._conn()
    connection.execute(
        'INSERT INTO writes(fp, job, tool, target, status, boot, started_at) VALUES (?,?,?,?,?,?,?)',
        (fingerprint, job, 'zalo_send_message', target, 'started', 'tien-trinh-cu', 1.0),
    )
    connection.commit()


async def inside_kanban_job(*calls):
    """Await each zero argument coroutine factory while the turn is bound to JOB."""
    token = turn_context.bind(turn_context.make('kanban', job=JOB))
    try:
        for make_call in calls:
            await make_call()
    finally:
        turn_context.reset(token)


# == the ledger on its own ==


def test_same_call_in_one_job_runs_once_and_outside_a_job_every_time(tmp_path):
    use_fresh_ledger(tmp_path)
    received, tool = recording_tool()
    args = {'threadId': '123', 'message': 'Chào chị Lan'}
    assert run_once('zalo_send_message', args, tool, job=JOB) == 'Đã gửi'
    repeat = run_once('zalo_send_message', dict(args), tool, job=JOB)
    assert len(received) == 1 and repeat.startswith(once_ledger.DONE_NOTE) and 'Đã gửi' in repeat
    # Different arguments, a different job, or no job at all are separate calls.
    run_once('zalo_send_message', {'threadId': '456', 'message': 'Chào'}, tool, job=JOB)
    assert len(received) == 2
    run_once('zalo_send_message', args, tool, job='kanban:t_khac')
    assert len(received) == 3
    run_once('zalo_send_message', args, tool)
    run_once('zalo_send_message', args, tool)
    assert len(received) == 5


def test_clear_error_may_retry_but_an_ambiguous_one_may_not(tmp_path):
    use_fresh_ledger(tmp_path)
    received, tool = recording_tool('ERROR: 400 thread không tồn tại')
    run_once('zalo_send_message', {'threadId': '1'}, tool, job=JOB)
    run_once('zalo_send_message', {'threadId': '1'}, tool, job=JOB)
    assert len(received) == 2  # the service said no, so nothing went out and a retry is safe

    received, tool = recording_tool(TIMEOUT_REPLY)
    run_once('dang_bai', {'page_id': 'p1'}, tool, job=JOB)
    repeat = run_once('dang_bai', {'page_id': 'p1'}, tool, job=JOB)
    # A timeout may have posted already, so the second attempt is held back.
    assert len(received) == 1 and repeat == once_ledger.UNKNOWN_NOTE
    assert [entry['tool'] for entry in once_ledger.unknowns(JOB)] == ['dang_bai']


def test_cancel_during_the_call_leaves_it_unknown(tmp_path):
    use_fresh_ledger(tmp_path)

    async def cancelled(args):
        raise asyncio.CancelledError()

    try:
        run_once('tao_don', {'order_id': '9'}, cancelled, job=JOB)
    except BaseException:
        pass
    assert len(once_ledger.unknowns(JOB)) == 1


def test_entry_left_by_a_dead_process_is_unknown_and_not_called(tmp_path):
    use_fresh_ledger(tmp_path)
    leave_started_entry(JOB, {'threadId': '1'}, 'zalo_send_message tới 1')
    stuck = once_ledger.unknowns(JOB)
    assert len(stuck) == 1 and stuck[0]['target'] == 'zalo_send_message tới 1'
    received, tool = recording_tool()
    assert (
        run_once('zalo_send_message', {'threadId': '1'}, tool, job=JOB) == once_ledger.UNKNOWN_NOTE
    )
    assert not received


def test_reading_the_owner_answer():
    for redo in ('Chưa gửi', 'chưa, gửi lại giúp', 'not sent', 'Gửi lại đi'):
        assert once_ledger.answer_means_redo(redo)
    for already_done in ('Đã gửi rồi', 'đã gửi rồi, không cần gửi lại', 'sent', 'ok'):
        assert not once_ledger.answer_means_redo(already_done)


# == the two doors to the outside world ==


def test_plugin_with_full_mode_goes_through_the_ledger_lower_modes_do_not(tmp_path):
    import plugins_host

    use_fresh_ledger(tmp_path)
    handled = []

    def handler(args, ctx):
        handled.append(args)
        return 'ok'

    def make(min_mode, name):
        spec = {'handler': handler, 'min_mode': min_mode, 'name': name}
        return plugins_host._make_call(spec, None, 'full')

    send = make('full', 'zalo_send_message')
    listing = make('safe', 'naota_task')
    message = {'threadId': '1', 'message': 'hi'}
    asyncio.run(
        inside_kanban_job(
            lambda: send(message),
            lambda: send(message),
            lambda: listing({'op': 'list'}),
            lambda: listing({'op': 'list'}),
        )
    )
    assert len(handled) == 3  # one send, while the safe tool runs on every call
    asyncio.run(send({'threadId': '1', 'message': 'hi'}))
    assert len(handled) == 4  # outside a background job nothing changes


def test_mcp_guard_logs_writes_but_lets_reads_repeat(tmp_path, monkeypatch):
    import mcp_catalog
    import mcp_client
    import mcp_hub

    use_fresh_ledger(tmp_path)
    routed = []

    async def call_route(route, fn, args):
        routed.append((fn, dict(args)))
        return 'sent'

    tool_class = {'cls': 'danger'}
    monkeypatch.setattr(mcp_client, 'call_route', call_route)
    monkeypatch.setattr(mcp_catalog, 'get', lambda cid: {})
    monkeypatch.setattr(mcp_catalog, 'classify', lambda c, t, a: tool_class['cls'])
    monkeypatch.setattr(mcp_catalog, 'allowed', lambda *a, **k: (True, ''))
    monkeypatch.setattr(mcp_hub, '_audit_append', lambda rec: None)
    entry = {
        'conn': {'id': 'c1', 'connector_id': 'x', 'label': 'Shop'},
        'tool': 'create_order',
        'spec': {},
    }
    guarded = mcp_hub._guard(entry, 'shop__create_order', 'full')

    async def switch_to_read():
        tool_class['cls'] = 'read'

    asyncio.run(
        inside_kanban_job(
            lambda: guarded({'sku': 'A'}),
            lambda: guarded({'sku': 'A'}),
            switch_to_read,
            lambda: guarded({'sku': 'A'}),
            lambda: guarded({'sku': 'A'}),
        )
    )
    assert len(routed) == 3  # the order is created once, reads go out every time


# == a real Kanban worker ==


def write_text_atomically(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


async def no_workflow(*_a, **_k):
    if False:
        yield {}


def build_feature(tmp_path):
    """A TasksFeature on a scratch brain with one ready task; returns (feature, id, reports)."""
    brain = tmp_path / 'Brain'
    brain.mkdir(exist_ok=True)
    reports = []

    async def report(chat_id, text, **kw):
        reports.append({'chat_id': chat_id, 'text': text, **kw})
        return True

    deps = TasksDeps(
        brain_root=lambda v: str(brain),
        atomic_write_text=write_text_atomically,
        execute_workflow=no_workflow,
        workflows_dir=lambda b: brain / 'workflows',
        build_system_prompt=lambda b: 'system',
        aux_model=lambda: None,
        safe_tools=['Read'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(brain)],
        report=report,
    )
    feature = TasksFeature(deps)
    task_id = feature.store.enqueue(
        feature._ensure(str(brain)),
        'Gửi báo giá',
        'gửi báo giá cho chị Lan',
        capability='files',
        status='ready',
        chat_id='web:s1',
    )
    return feature, task_id, reports


def run_worker(feature, task_id, execute):
    feature._execute = execute
    claimed = feature.store.claim(task_id, 'w')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w'))
    return feature.store.get_task(task_id)


def leave_quote_half_sent(task_id):
    leave_started_entry(f'kanban:{task_id}', QUOTE_ARGS, 'zalo_send_message tới lan "Báo giá"')


def quote_sender(sent):
    """Task body that sends the quote through the ledger and reports what it got back."""

    async def zalo(args):
        sent.append(args)
        return 'Đã gửi tin'

    async def execute(task):
        reply = await once_ledger.run('zalo_send_message', dict(QUOTE_ARGS), zalo)
        return f'Xong. {reply}', '', False, {}

    return zalo, execute


def test_retry_after_a_failure_does_not_send_again(tmp_path):
    use_fresh_ledger(tmp_path)
    feature, task_id, _ = build_feature(tmp_path)
    sent = []
    zalo, _ = quote_sender(sent)

    async def execute(task):
        assert once_ledger.current_job() == f"kanban:{task['id']}"
        reply = await once_ledger.run('zalo_send_message', dict(QUOTE_ARGS), zalo)
        if len(sent) == 1 and reply == 'Đã gửi tin':
            # A transient error AFTER the send makes the task retry.
            return '', '429 rate limit', False, {}
        return f'Xong. {reply}', '', False, {}

    task = run_worker(feature, task_id, execute)
    assert task['status'] == 'ready'  # scheduled for another try
    task = run_worker(feature, task_id, execute)
    assert len(sent) == 1  # the retry did NOT send twice
    assert task['status'] == 'done' and once_ledger.DONE_NOTE.strip()[:20] in task['result']
    feature.store.close()


def test_crash_mid_send_asks_the_owner_then_skips_when_told_it_went_out(tmp_path):
    use_fresh_ledger(tmp_path)
    feature, task_id, reports = build_feature(tmp_path)
    leave_quote_half_sent(task_id)
    sent = []
    _, execute = quote_sender(sent)

    task = run_worker(feature, task_id, execute)
    assert task['status'] == 'blocked' and task['block_kind'] == 'needs_input'
    assert task['metadata'].get('once_pending') is True
    assert 'zalo_send_message tới lan' in task['metadata']['qa'][-1]['q']
    assert not sent
    assert any(report.get('viec', {}).get('status') == 'hoi' for report in reports)

    assert asyncio.run(feature.answer(task_id, 'Đã gửi rồi'))['ok']
    assert 'once_pending' not in feature.store.get_task(task_id)['metadata']
    task = run_worker(feature, task_id, execute)
    assert not sent and task['status'] == 'done'  # the owner says it went out: no resend
    feature.store.close()


def test_owner_says_not_sent_so_it_is_sent_exactly_once(tmp_path):
    use_fresh_ledger(tmp_path)
    feature, task_id, _ = build_feature(tmp_path)
    leave_quote_half_sent(task_id)
    sent = []
    _, execute = quote_sender(sent)

    run_worker(feature, task_id, execute)
    assert asyncio.run(feature.answer(task_id, 'Chưa gửi'))['ok']
    task = run_worker(feature, task_id, execute)
    assert len(sent) == 1 and task['status'] == 'done'
    feature.store.close()


def test_timeout_mid_call_asks_the_owner_instead_of_reporting_done(tmp_path):
    use_fresh_ledger(tmp_path)
    feature, task_id, _ = build_feature(tmp_path)

    async def zalo(args):
        return TIMEOUT_REPLY

    async def execute(task):
        await once_ledger.run('zalo_send_message', {'threadId': 'lan'}, zalo)
        return 'Đã cố gửi', '', False, {}

    task = run_worker(feature, task_id, execute)
    assert task['status'] == 'blocked' and task['metadata'].get('once_pending') is True
    feature.store.close()


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
