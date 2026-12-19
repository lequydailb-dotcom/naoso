"""A Claude Code thread too full to continue is dropped and re-primed, and never shown to a customer.

    python tests/run.py claude_thread_full

From the field (a Zalo group bot on the Claude engine): Claude Code replied "Autocompact is
thrashing: the context refilled to the limit ...". The bot kept resuming that same thread, so every
later message failed identically, and the raw English line landed in the group three times. It is
now handled like a lost thread: the session id is discarded, the result does not count as an answer,
and the caller primes a fresh thread from saved history (the route a lost thread already used). It
never reaches a customer as a reply. claude_sdk_engine.py is pinned by the native qualification
evidence, so the logic lives in claude_thread_full.py as a wrapper around its `map_message`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

from claude_agent_sdk import ResultMessage

import asyncio

import chatbot_runtime
import claude_sdk_engine as eng
import claude_thread_full
import claude_warm

claude_thread_full.install()

THRASH = (
    'Autocompact is thrashing: the context refilled to the limit within 3 turns of the previous compact, '
    '3 times in a row. A file being read or a tool output is likely too large to fit in context.'
)


def result(text, is_error=False, sid='s-full', errors=None):
    return ResultMessage(
        subtype='error_during_execution' if is_error else 'success',
        duration_ms=0,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=1,
        session_id=sid,
        result=text,
        errors=errors,
    )


def of_type(events, kind):
    return [event for event in events if event['type'] == kind]


def read_server(name):
    return (SERVER / name).read_text(encoding='utf-8')


def test_the_notice_is_a_full_thread_not_an_answer():
    variants = (
        result(THRASH),
        result(THRASH, is_error=True),
        result('', is_error=True, errors=[THRASH]),
    )
    for message in variants:
        events, sid = eng.map_message(message)
        assert sid is None, "the stuck thread's id must not be kept"
        errors = of_type(events, 'error')
        assert errors and errors[0]['resume_failed'] and errors[0]['thread_full']
        final = of_type(events, 'final')[0]
        assert final['content'] == '' and final['session_id'] is None and final['thread_full']


def test_an_answer_that_quotes_the_notice_is_an_answer():
    quoting = result(
        "Claude Code says 'Autocompact is thrashing' when a file is too big, here is how to avoid it."
    )
    events, sid = eng.map_message(quoting)
    assert sid == 's-full'
    assert not any(event.get('thread_full') for event in events)
    assert of_type(events, 'final')[0]['content'].startswith('Claude Code says')


def test_a_lost_thread_keeps_its_own_flag():
    lost = result('', is_error=True, errors=['No conversation found with session ID: s-full'])
    events, _ = eng.map_message(lost)
    error = of_type(events, 'error')[0]
    assert error['resume_failed'] and not error.get('thread_full')


def test_no_rerun_from_scratch_after_a_tool_ran():
    full = {'type': 'error', 'resume_failed': True, 'thread_full': True, 'content': 'x'}
    assert claude_thread_full.after_tools(full, ran_tool=False)['resume_failed'] is True
    assert (
        claude_thread_full.after_tools(full, ran_tool=True)['resume_failed'] is False
    ), 'a tool may have sent something: the caller must not run the whole request again'
    lost = {'type': 'error', 'resume_failed': True}
    assert claude_thread_full.after_tools(lost, ran_tool=True)['resume_failed'] is True
    notice = claude_thread_full.after_tools(full, ran_tool=True)['content']
    assert notice != 'x' and (
        'next message' in notice or 'Tin nhắn kế tiếp' in notice
    ), 'with no rerun, the notice must not promise one'


def test_the_dashboard_drops_the_stored_thread_on_a_full_one():
    # A turn that is not rerun (because a tool ran) would otherwise leave SQLite holding the full
    # thread, and the next message would resume it.
    main_src = read_server('main.py')
    assert (
        'if event.get("thread_full"):' in main_src
        and 'await asyncio.to_thread(t.store.clear_cli_session_id, t.sid)' in main_src
    )


def test_the_notice_never_reaches_a_customer():
    assert chatbot_runtime.engine_notice(THRASH) == THRASH
    assert chatbot_runtime.engine_notice('Dạ shop còn hàng ạ') == ''


class ColdEngineHittingFullThread:
    """A cold engine that may call a tool and then runs into a full thread (yielding exactly what
    map_message produces for it)."""

    session_id = 's-full'
    _stderr_tail = ()

    def __init__(self, calls_tool):
        self.calls_tool = calls_tool

    async def query(self, prompt):
        if self.calls_tool:
            yield {'type': 'tool_call', 'name': 'mcp__naota__zalo_send_message', 'input': {}}
        events, _ = eng.map_message(result(THRASH, is_error=True))
        self.session_id = None
        for event in events:
            yield event


def cold_turn(calls_tool):
    async def collect():
        engine = ColdEngineHittingFullThread(calls_tool)
        return [event async for event in claude_warm.cold_query(engine, 'hi')]

    return asyncio.run(collect())


def test_cold_turns_rerun_only_when_no_tool_ran():
    assert any(e.get('resume_failed') and e.get('thread_full') for e in cold_turn(calls_tool=False))
    with_tool = cold_turn(calls_tool=True)
    assert any(e.get('thread_full') for e in with_tool) and not any(
        e.get('resume_failed') for e in with_tool
    )


def test_installed_with_the_other_wrappers():
    assert 'claude_thread_full.install()' in (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
    warm = (SERVER / 'claude_warm.py').read_text(encoding='utf-8')
    assert 'yield background.merge(claude_thread_full.after_tools(event, turn.ran_tool))' in warm
    claude_thread_full.install()
    layers = 0
    func = eng.map_message
    while func is not None:
        layers += bool(getattr(func, '_thread_full', False))
        func = getattr(func, '__wrapped__', None)
    assert layers == 1, 'installing twice must not stack the wrapper'
