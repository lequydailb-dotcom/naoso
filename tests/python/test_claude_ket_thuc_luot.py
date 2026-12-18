"""Once Claude has clearly finished answering, Naota must not hang waiting for the CLI result.

The CLI normally closes a turn with a ResultMessage carrying cost and usage. Sometimes that
envelope never arrives; the turn should then be closed from the answer itself (marked as
recovered), but only when nothing else is still running: tools, sub-agents, hooks, tasks or
a stream that has started a new message all mean the turn is not over yet.
"""

import _paths  # noqa: F401
import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-completion-'))
import claude_agent_sdk as sdk
from claude_sdk_engine import ClaudeSDK

FAST_TIMEOUTS = {
    'NAOTA_CLAUDE_RESULT_TIMEOUT': '0.05',
    'NAOTA_CLAUDE_IDLE_TIMEOUT': '0',
    'NAOTA_CLAUDE_FIRST_TIMEOUT': '0',
}
# Longer than the result timeout above, so a late result proves Naota really waited.
LATE = 0.12


def answer(text='Xong', stop='end_turn', parent=None):
    return sdk.AssistantMessage(
        content=[sdk.TextBlock(text=text)],
        model='sonnet',
        stop_reason=stop,
        parent_tool_use_id=parent,
    )


def result():
    return sdk.ResultMessage(
        subtype='success',
        duration_ms=100,
        duration_api_ms=90,
        is_error=False,
        num_turns=1,
        session_id='s1',
        result='Xong',
        total_cost_usd=0.01,
        usage={'input_tokens': 7, 'output_tokens': 3},
    )


def stream(event, parent=None):
    return sdk.StreamEvent(uuid='u1', session_id='s1', event=event, parent_tool_use_id=parent)


def system(subtype, **data):
    return sdk.SystemMessage(subtype=subtype, data=data)


class FakeClient:
    """Stands in for ClaudeSDKClient and replays a scripted message stream."""

    def __init__(self, script) -> None:
        self.script = script
        self.closed = False

    async def connect(self) -> None:
        pass

    async def query(self, prompt) -> None:
        pass

    async def interrupt(self) -> None:
        raise AssertionError('completed answer needs no interrupt request')

    async def disconnect(self) -> None:
        self.closed = True

    def receive_response(self):
        return self.script()


async def run_case(script, monitored=True):
    client = FakeClient(script)
    fake_options = SimpleNamespace(include_hook_events=monitored)
    with (
        patch.object(sdk, 'ClaudeSDKClient', return_value=client),
        patch.object(ClaudeSDK, 'is_available', return_value=True),
        patch.object(ClaudeSDK, '_options', return_value=fake_options),
        patch('claude_token_gate.xep_hang', return_value=''),
        patch.dict(os.environ, FAST_TIMEOUTS),
    ):
        engine = ClaudeSDK(tag='completion-test')
        engine.session_id = 's1'
        collected = []

        async def drain() -> None:
            async for event in engine.query('test'):
                collected.append(event)

        try:
            await asyncio.wait_for(drain(), 0.5)
        except asyncio.TimeoutError:
            raise AssertionError(
                'Claude reported end_turn but Naota kept waiting for result'
            ) from None
    assert client.closed, 'SDK connection must be closed'
    return collected


def finals_in(events):
    return [event for event in events if event['type'] == 'final']


async def final_of(script, monitored=True):
    return finals_in(await run_case(script, monitored=monitored))[0]


async def check_missing_and_normal_result():
    async def result_never_comes():
        yield answer()
        await asyncio.Event().wait()

    events = await run_case(result_never_comes)
    finals = finals_in(events)
    assert len(finals) == 1 and finals[0]['content'] == 'Xong'
    assert finals[0]['session_id'] == 's1'
    assert finals[0].get('completion_recovered') is True
    assert not any(event['type'] == 'error' for event in events)
    assert 'cost_usd' not in finals[0], 'do not fabricate missing billing data'

    async def answer_then_result():
        yield answer()
        yield result()

    finals = finals_in(await run_case(answer_then_result))
    assert len(finals) == 1 and finals[0]['cost_usd'] == 0.01
    assert finals[0]['tokens_in'] == 7 and not finals[0].get('completion_recovered')


async def check_unfinished_answers_wait_for_result():
    # None of these answers ends the turn on its own, so the real result must be awaited.
    unfinished_answers = [
        answer(stop=None),
        answer(parent='child-tool'),
        answer(stop='tool_use'),
        answer(stop='max_tokens'),
    ]
    for first_message in unfinished_answers:

        async def result_arrives_late():
            yield first_message
            await asyncio.sleep(LATE)
            yield result()

        assert (await final_of(result_arrives_late)).get('cost_usd') == 0.01

    async def tool_still_running():
        yield sdk.AssistantMessage(
            content=[sdk.ToolUseBlock(id='t1', name='mail', input={})], model='m'
        )
        yield answer()
        await asyncio.sleep(LATE)
        yield sdk.UserMessage(content=[sdk.ToolResultBlock(tool_use_id='t1', content='sent')])
        yield result()

    assert (await final_of(tool_still_running)).get('cost_usd') == 0.01

    async def keeps_talking_after_answer():
        yield answer()
        yield answer('Continuing', stop=None)
        await asyncio.sleep(LATE)
        yield result()

    assert (await final_of(keeps_talking_after_answer)).get('cost_usd') == 0.01


async def check_status_pings_do_not_block():
    async def endless_status_pings():
        yield answer()
        while True:
            await asyncio.sleep(0.01)
            yield system('status')

    assert (await final_of(endless_status_pings)).get('completion_recovered')


async def check_hooks_and_tasks_keep_turn_open():
    busy_signals = [
        system('hook_started', hook_id='h1'),
        system('task_started', task_id='t1'),
    ]
    for signal in busy_signals:
        for signal_first in [True, False]:

            async def busy_around_answer():
                if signal_first:
                    yield signal
                yield answer()
                if not signal_first:
                    yield signal
                await asyncio.sleep(LATE)
                yield result()

            assert (await final_of(busy_around_answer)).get('cost_usd') == 0.01


async def check_stream_driven_endings():
    text_delta = {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Xong'}}
    end_turn_delta = {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}}

    async def stream_says_end_turn():
        yield stream({'type': 'message_start', 'message': {'id': 'm1'}})
        yield stream(text_delta)
        yield answer(stop=None)
        yield stream(end_turn_delta)
        yield stream({'type': 'message_stop'})
        await asyncio.Event().wait()

    assert (await final_of(stream_says_end_turn)).get('completion_recovered')

    async def full_message_after_stream_stop():
        yield stream({'type': 'message_start', 'message': {'id': 'm1'}})
        yield stream(text_delta)
        yield stream(end_turn_delta)
        yield stream({'type': 'message_stop'})
        same_message = answer(stop=None)
        same_message.message_id = 'm1'
        yield same_message
        await asyncio.Event().wait()

    assert (await final_of(full_message_after_stream_stop)).get('completion_recovered')

    async def task_killed_before_answer():
        yield system('task_started', task_id='t1')
        yield system('task_updated', task_id='t1', patch={'status': 'killed'})
        yield answer()
        await asyncio.Event().wait()

    assert (await final_of(task_killed_before_answer)).get('completion_recovered')

    async def new_message_starts_after_answer():
        yield answer()
        yield stream({'type': 'message_start', 'message': {'id': 'm2'}})
        await asyncio.sleep(LATE)
        yield result()

    assert (await final_of(new_message_starts_after_answer)).get('cost_usd') == 0.01


async def check_cli_without_monitoring():
    # An older CLI emits no hook events, so Naota cannot tell when it is idle: wait.
    async def plain_answer_then_late_result():
        yield answer()
        await asyncio.sleep(LATE)
        yield result()

    final = await final_of(plain_answer_then_late_result, monitored=False)
    assert final.get('cost_usd') == 0.01


async def main() -> None:
    await check_missing_and_normal_result()
    await check_unfinished_answers_wait_for_result()
    await check_status_pings_do_not_block()
    await check_hooks_and_tasks_keep_turn_open()
    await check_stream_driven_endings()
    await check_cli_without_monitoring()
    print(
        'OK - Claude completion: missing result, normal billing, tool/subagent safety, continuation, heartbeat'
    )


asyncio.run(main())

# Monitoring is switched on only when the CLI that will actually run supports it.
with (
    patch('claude_cli.tim_binary', return_value='/test/claude'),
    patch('claude_cli.find_claude_cli', return_value='/test/claude'),
    patch.object(ClaudeSDK, '_mcp_servers', return_value=(None, False)),
    patch.dict(os.environ, {'NAOTA_CLAUDE_CLI': '/test/claude'}),
):
    with patch('claude_cli.co_co', return_value=True):
        capable = ClaudeSDK()._options()
        assert capable.include_hook_events and capable.include_partial_messages
    with patch('claude_cli.co_co', return_value=False):
        limited = ClaudeSDK()._options()
        assert not limited.include_hook_events and not limited.include_partial_messages
    with (
        patch('claude_cli.co_co', return_value=True),
        patch('claude_cli.find_claude_cli', return_value='/other/claude'),
    ):
        assert not ClaudeSDK()._options().include_hook_events
print('OK - completion monitoring respects actual CLI capability')
