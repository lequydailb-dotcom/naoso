"""When Claude has plainly finished its answer, Naota must not sit waiting for the CLI result.

A turn normally ends with a ResultMessage that carries cost and usage. Now and then that envelope
never comes; the turn should then be closed from the answer itself (flagged as recovered), but
only if nothing is still going on: a tool, a sub-agent, a hook, a task, or a stream that began a
new message all mean the turn is not finished.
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

QUICK_LIMITS = {
    'NAOTA_CLAUDE_RESULT_TIMEOUT': '0.05',
    'NAOTA_CLAUDE_IDLE_TIMEOUT': '0',
    'NAOTA_CLAUDE_FIRST_TIMEOUT': '0',
}
# Longer than the result timeout above: a result this late proves Naota really did wait.
DELAY = 0.12
BILLED = 0.01


def reply(text='Xong', stop='end_turn', parent=None):
    return sdk.AssistantMessage(
        content=[sdk.TextBlock(text=text)],
        model='sonnet',
        stop_reason=stop,
        parent_tool_use_id=parent,
    )


def envelope():
    return sdk.ResultMessage(
        subtype='success',
        duration_ms=100,
        duration_api_ms=90,
        is_error=False,
        num_turns=1,
        session_id='s1',
        result='Xong',
        total_cost_usd=BILLED,
        usage={'input_tokens': 7, 'output_tokens': 3},
    )


def raw(event, parent=None):
    return sdk.StreamEvent(uuid='u1', session_id='s1', event=event, parent_tool_use_id=parent)


def sys_msg(subtype, **data):
    return sdk.SystemMessage(subtype=subtype, data=data)


async def forever():
    await asyncio.Event().wait()


class ScriptedClient:
    """Takes ClaudeSDKClient's place and plays back a scripted message stream."""

    def __init__(self, script) -> None:
        self.script = script
        self.closed = False

    async def connect(self) -> None:
        return None

    async def query(self, prompt) -> None:
        return None

    async def interrupt(self) -> None:
        raise AssertionError('completed answer needs no interrupt request')

    async def disconnect(self) -> None:
        self.closed = True

    def receive_response(self):
        return self.script()


async def play(script, monitored=True):
    client = ScriptedClient(script)
    with (
        patch.object(sdk, 'ClaudeSDKClient', return_value=client),
        patch.object(ClaudeSDK, 'is_available', return_value=True),
        patch.object(
            ClaudeSDK, '_options', return_value=SimpleNamespace(include_hook_events=monitored)
        ),
        patch('claude_token_gate.xep_hang', return_value=''),
        patch.dict(os.environ, QUICK_LIMITS),
    ):
        engine = ClaudeSDK(tag='completion-test')
        engine.session_id = 's1'
        seen = []

        async def consume() -> None:
            async for item in engine.query('test'):
                seen.append(item)

        try:
            await asyncio.wait_for(consume(), 0.5)
        except asyncio.TimeoutError:
            raise AssertionError(
                'Claude reported end_turn but Naota kept waiting for result'
            ) from None
    assert client.closed, 'SDK connection must be closed'
    return seen


def finals(events):
    return [item for item in events if item['type'] == 'final']


async def first_final(script, monitored=True):
    return finals(await play(script, monitored=monitored))[0]


async def missing_versus_normal_result():
    async def envelope_never_arrives():
        yield reply()
        await forever()

    events = await play(envelope_never_arrives)
    closed = finals(events)
    assert len(closed) == 1 and closed[0]['content'] == 'Xong'
    assert closed[0]['session_id'] == 's1'
    assert closed[0].get('completion_recovered') is True
    assert not any(item['type'] == 'error' for item in events)
    assert 'cost_usd' not in closed[0], 'do not fabricate missing billing data'

    async def reply_and_envelope():
        yield reply()
        yield envelope()

    closed = finals(await play(reply_and_envelope))
    assert len(closed) == 1 and closed[0]['cost_usd'] == BILLED
    assert closed[0]['tokens_in'] == 7 and not closed[0].get('completion_recovered')


async def open_replies_wait():
    # None of these replies closes the turn by itself, so the real envelope has to be awaited.
    for opener in (
        reply(stop=None),
        reply(parent='child-tool'),
        reply(stop='tool_use'),
        reply(stop='max_tokens'),
    ):

        async def envelope_after_delay():
            yield opener
            await asyncio.sleep(DELAY)
            yield envelope()

        assert (await first_final(envelope_after_delay)).get('cost_usd') == BILLED

    async def tool_not_back_yet():
        yield sdk.AssistantMessage(
            content=[sdk.ToolUseBlock(id='t1', name='mail', input={})], model='m'
        )
        yield reply()
        await asyncio.sleep(DELAY)
        yield sdk.UserMessage(content=[sdk.ToolResultBlock(tool_use_id='t1', content='sent')])
        yield envelope()

    assert (await first_final(tool_not_back_yet)).get('cost_usd') == BILLED

    async def more_text_follows():
        yield reply()
        yield reply('Continuing', stop=None)
        await asyncio.sleep(DELAY)
        yield envelope()

    assert (await first_final(more_text_follows)).get('cost_usd') == BILLED


async def heartbeats_do_not_hold():
    async def status_forever():
        yield reply()
        while True:
            await asyncio.sleep(0.01)
            yield sys_msg('status')

    assert (await first_final(status_forever)).get('completion_recovered')


async def hooks_and_tasks_hold():
    for busy in (sys_msg('hook_started', hook_id='h1'), sys_msg('task_started', task_id='t1')):
        for busy_before_reply in (True, False):

            async def busy_next_to_reply():
                if busy_before_reply:
                    yield busy
                yield reply()
                if not busy_before_reply:
                    yield busy
                await asyncio.sleep(DELAY)
                yield envelope()

            assert (await first_final(busy_next_to_reply)).get('cost_usd') == BILLED


async def endings_from_the_stream():
    text_chunk = {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Xong'}}
    stop_end_turn = {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}}
    opens_m1 = {'type': 'message_start', 'message': {'id': 'm1'}}
    message_stop = {'type': 'message_stop'}

    async def stream_reports_end_turn():
        yield raw(opens_m1)
        yield raw(text_chunk)
        yield reply(stop=None)
        yield raw(stop_end_turn)
        yield raw(message_stop)
        await forever()

    assert (await first_final(stream_reports_end_turn)).get('completion_recovered')

    async def whole_message_after_stop():
        yield raw(opens_m1)
        yield raw(text_chunk)
        yield raw(stop_end_turn)
        yield raw(message_stop)
        echoed = reply(stop=None)
        echoed.message_id = 'm1'
        yield echoed
        await forever()

    assert (await first_final(whole_message_after_stop)).get('completion_recovered')

    async def task_killed_first():
        yield sys_msg('task_started', task_id='t1')
        yield sys_msg('task_updated', task_id='t1', patch={'status': 'killed'})
        yield reply()
        await forever()

    assert (await first_final(task_killed_first)).get('completion_recovered')

    async def second_message_begins():
        yield reply()
        yield raw({'type': 'message_start', 'message': {'id': 'm2'}})
        await asyncio.sleep(DELAY)
        yield envelope()

    assert (await first_final(second_message_begins)).get('cost_usd') == BILLED


async def cli_without_hook_events():
    # An older CLI sends no hook events, so Naota cannot tell it is idle and has to wait.
    async def reply_then_slow_envelope():
        yield reply()
        await asyncio.sleep(DELAY)
        yield envelope()

    closing = await first_final(reply_then_slow_envelope, monitored=False)
    assert closing.get('cost_usd') == BILLED


async def run_all() -> None:
    for scenario in (
        missing_versus_normal_result,
        open_replies_wait,
        heartbeats_do_not_hold,
        hooks_and_tasks_hold,
        endings_from_the_stream,
        cli_without_hook_events,
    ):
        await scenario()
    print(
        'OK - Claude completion: missing result, normal billing, tool/subagent safety, continuation, heartbeat'
    )


asyncio.run(run_all())

# Hook monitoring is turned on only when the CLI that will really run can do it.
with (
    patch('claude_cli.tim_binary', return_value='/test/claude'),
    patch('claude_cli.find_claude_cli', return_value='/test/claude'),
    patch.object(ClaudeSDK, '_mcp_servers', return_value=(None, False)),
    patch.dict(os.environ, {'NAOTA_CLAUDE_CLI': '/test/claude'}),
):
    with patch('claude_cli.co_co', return_value=True):
        able = ClaudeSDK()._options()
        assert able.include_hook_events and able.include_partial_messages
    with patch('claude_cli.co_co', return_value=False):
        unable = ClaudeSDK()._options()
        assert not unable.include_hook_events and not unable.include_partial_messages
    with (
        patch('claude_cli.co_co', return_value=True),
        patch('claude_cli.find_claude_cli', return_value='/other/claude'),
    ):
        assert not ClaudeSDK()._options().include_hook_events
print('OK - completion monitoring respects actual CLI capability')
