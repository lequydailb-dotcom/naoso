"""When a Claude Code thread is too full to go on, Naota drops it, starts a primed one, and keeps
the engine's notice away from customers.

    python tests/run.py claude_thread_full

Seen on a Zalo group bot running the Claude engine: Claude Code answered "Autocompact is
thrashing: the context refilled to the limit ...". The bot resumed that very thread on every
following message, each one failed the same way, and the raw English notice was posted to the
group three times. A full thread is now treated like a lost one: its session id is thrown away,
the result is not taken as an answer, and the caller builds a new thread from the saved history
(the path lost threads already took). claude_sdk_engine.py is frozen by the native qualification
evidence, so this behaviour sits in claude_thread_full.py, wrapped around its `map_message`.
"""

from _paths import SERVER

from claude_agent_sdk import ResultMessage

import asyncio

import chatbot_runtime
import claude_sdk_engine
import claude_thread_full
import claude_warm

claude_thread_full.install()

AUTOCOMPACT_NOTICE = (
    'Autocompact is thrashing: the context refilled to the limit within 3 turns of the previous compact, '
    '3 times in a row. A file being read or a tool output is likely too large to fit in context.'
)
SESSION = 's-full'


def sdk_result(text, is_error=False, session_id=SESSION, errors=None):
    """A ResultMessage as the SDK hands it over at the end of a turn."""
    subtype = 'error_during_execution' if is_error else 'success'
    return ResultMessage(
        subtype=subtype,
        duration_ms=0,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=1,
        session_id=session_id,
        result=text,
        errors=errors,
    )


def events_of(events, kind):
    return [event for event in events if event['type'] == kind]


def server_source(name):
    return (SERVER / name).read_text(encoding='utf-8')


def test_full_thread_notice_ends_the_thread_instead_of_answering():
    for message in (
        sdk_result(AUTOCOMPACT_NOTICE),
        sdk_result(AUTOCOMPACT_NOTICE, is_error=True),
        sdk_result('', is_error=True, errors=[AUTOCOMPACT_NOTICE]),
    ):
        events, kept_session = claude_sdk_engine.map_message(message)
        assert kept_session is None, 'a thread that is full must not have its id kept'
        error_events = events_of(events, 'error')
        assert error_events and error_events[0]['resume_failed'] and error_events[0]['thread_full']
        last = events_of(events, 'final')[0]
        assert last['content'] == '' and last['session_id'] is None and last['thread_full']


def test_reply_mentioning_the_notice_still_counts_as_a_reply():
    reply = "Claude Code says 'Autocompact is thrashing' when a file is too big, here is how to avoid it."
    events, kept_session = claude_sdk_engine.map_message(sdk_result(reply))
    assert kept_session == SESSION
    assert not any(event.get('thread_full') for event in events)
    assert events_of(events, 'final')[0]['content'].startswith('Claude Code says')


def test_missing_thread_is_not_flagged_as_full():
    missing = sdk_result(
        '', is_error=True, errors=['No conversation found with session ID: s-full']
    )
    events, _ = claude_sdk_engine.map_message(missing)
    first_error = events_of(events, 'error')[0]
    assert first_error['resume_failed'] and not first_error.get('thread_full')


def test_a_tool_call_rules_out_running_the_request_again():
    full_event = {'type': 'error', 'resume_failed': True, 'thread_full': True, 'content': 'x'}
    adjust = claude_thread_full.after_tools
    assert adjust(full_event, ran_tool=False)['resume_failed'] is True
    assert (
        adjust(full_event, ran_tool=True)['resume_failed'] is False
    ), 'something may already have gone out through the tool, so the request must not run twice'
    lost_event = {'type': 'error', 'resume_failed': True}
    assert adjust(lost_event, ran_tool=True)['resume_failed'] is True
    shown = adjust(full_event, ran_tool=True)['content']
    assert shown != 'x' and (
        'next message' in shown or 'Tin nhắn kế tiếp' in shown
    ), 'when nothing is rerun the notice may not say a rerun is coming'


def test_dashboard_forgets_the_saved_thread_once_it_is_full():
    # Without this, a turn that is not rerun (a tool already ran) leaves the full thread in SQLite
    # and the next message resumes straight into it.
    source = server_source('main.py')
    assert (
        'if event.get("thread_full"):' in source
        and 'await asyncio.to_thread(t.store.clear_cli_session_id, t.sid)' in source
    )


def test_customers_never_see_the_engine_notice():
    assert chatbot_runtime.engine_notice(AUTOCOMPACT_NOTICE) == AUTOCOMPACT_NOTICE
    assert chatbot_runtime.engine_notice('Dạ shop còn hàng ạ') == ''


class EngineThatFillsUp:
    """A cold engine that optionally calls a tool, then hits a full thread and yields exactly the
    events map_message makes of that."""

    session_id = SESSION
    _stderr_tail = ()

    def __init__(self, uses_tool):
        self.uses_tool = uses_tool

    async def query(self, prompt):
        if self.uses_tool:
            yield {'type': 'tool_call', 'name': 'mcp__naota__zalo_send_message', 'input': {}}
        mapped, _ = claude_sdk_engine.map_message(sdk_result(AUTOCOMPACT_NOTICE, is_error=True))
        self.session_id = None
        for event in mapped:
            yield event


def run_cold_turn(uses_tool):
    async def gather_events():
        engine = EngineThatFillsUp(uses_tool)
        return [event async for event in claude_warm.cold_query(engine, 'hi')]

    return asyncio.run(gather_events())


def test_cold_turn_asks_for_a_rerun_only_without_tool_calls():
    plain = run_cold_turn(uses_tool=False)
    assert any(event.get('resume_failed') and event.get('thread_full') for event in plain)
    after_tool = run_cold_turn(uses_tool=True)
    assert any(event.get('thread_full') for event in after_tool) and not any(
        event.get('resume_failed') for event in after_tool
    )


def test_wrapper_is_installed_once_alongside_the_others():
    assert 'claude_thread_full.install()' in server_source('claude_cli.py')
    warm_source = server_source('claude_warm.py')
    assert (
        'yield background.merge(claude_thread_full.after_tools(item, turn.ran_tool))'
        in warm_source
    )
    claude_thread_full.install()
    wrappers = 0
    layer = claude_sdk_engine.map_message
    while layer is not None:
        wrappers += bool(getattr(layer, '_thread_full', False))
        layer = getattr(layer, '__wrapped__', None)
    assert wrappers == 1, 'a second install must not wrap map_message again'
