"""The server confirms each typed message, and resending one after a dead socket is harmless.

    python tests/run.py chat_ack_resend      (no network)

The bug this guards: on a phone, the user types, presses Enter, sees the spinner, switches
to another app, and on coming back the exchange has vanished, not even in History, and only
some of the time. The phone had silently killed the socket while the page still believed it
was OPEN; the message went nowhere and the resync redrew the chat without it.

What is locked in:
  1. Once a message carrying `client_msg_id` is stored, the server replies `chat_ack`.
  2. The same `client_msg_id` arriving again (the page resends on its next socket) is acked
     with `dup` and never starts a second turn.
  3. The page keeps every typed message until it is acked, resends from `hello`, abandons
     a socket that never acked, and still shows a pending message when the chat is redrawn
     from server data.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import json
import time
from types import SimpleNamespace

from fastapi import WebSocketDisconnect

import main
from chat_runtime import ChatRuntime
from sessions import SessionStore

APP = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')


class _ScriptedWebSocket:
    """Delivers a fixed list of client payloads, records replies, then disconnects."""

    cookies = {}

    def __init__(self, payloads, gap=0.0) -> None:
        self._payloads = [json.dumps(payload) for payload in payloads]
        self._delay = gap
        self.sent = []

    async def accept(self) -> None:
        pass

    async def close(self, code=None) -> None:
        pass

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if not self._payloads:
            raise WebSocketDisconnect()
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._payloads.pop(0)


async def _do_nothing(*_args, **_kwargs) -> None:
    return


async def _never_compact(*_args, **_kwargs):
    return False


def _stub_turn(monkeypatch, runtime, store, calls) -> None:
    """Swap out everything a chat turn touches so only the ack bookkeeping is real."""

    async def counting_stream(*_args, **_kwargs):
        calls.append(1)

        async def one_reply():
            await asyncio.sleep(0.02)
            yield {'type': 'text', 'content': 'answer'}

        return one_reply()

    provider = ('openrouter', 'api', 'test-key', 'test-model')
    replacements = [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': {}}),
        (main, '_chat_provider', lambda _cfg: provider),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, 'build_system_prompt', lambda _brain, **_kw: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kwargs: SimpleNamespace(session_id=None)),
        (main, 'log_conversation', lambda *a, **k: None),
        (main.usage_store, 'record', lambda *a, **k: None),
        (main, '_schedule_cancel_action', _do_nothing),
        (main, '_api_stream_mcp', counting_stream),
        (main.compaction, 'maybe_compact', _never_compact),
        (main.learn_feature, 'enqueue', _do_nothing),
    ]
    for owner, attribute, replacement in replacements:
        monkeypatch.setattr(owner, attribute, replacement)


def _prepare(monkeypatch, tmp_path):
    runtime = ChatRuntime()
    store = SessionStore(tmp_path / 'conversations.db')
    turn_calls = []
    _stub_turn(monkeypatch, runtime, store, turn_calls)
    return runtime, store, turn_calls


def _user_message(text, session_id, client_id=None):
    payload = {'message': text, 'brain': 'brain', 'session_id': session_id}
    if client_id is not None:
        payload['client_msg_id'] = client_id
    return payload


async def _wait(cond, limit_s=10.0):
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


def _acks(sock):
    return [frame for frame in sock.sent if frame.get('type') == 'chat_ack']


def _roles(store, session_id):
    return [stored['role'] for stored in store.get_messages(session_id)]


def test_resend_is_acked_once_and_runs_once(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        runtime, store, turn_calls = _prepare(monkeypatch, tmp_path)
        message = _user_message('hello there', 's-ack', 'c1')

        def turn_done():
            return runtime.get_job('s-ack') is None and len(store.get_messages('s-ack')) >= 2

        first_socket = _ScriptedWebSocket([message])
        await main.websocket_endpoint(first_socket)
        first_acks = _acks(first_socket)
        assert (
            first_acks and first_acks[0]['client_msg_id'] == 'c1' and first_acks[0]['dup'] is False
        ), first_socket.sent
        assert await _wait(turn_done), 'turn did not finish'

        # The page reconnects and sends the very same message again.
        retry_socket = _ScriptedWebSocket([message])
        await main.websocket_endpoint(retry_socket)
        retry_acks = _acks(retry_socket)
        assert (
            retry_acks and retry_acks[0]['dup'] is True and retry_acks[0]['running'] is False
        ), retry_socket.sent
        await asyncio.sleep(0.05)
        roles = _roles(store, 's-ack')
        assert roles == ['user', 'assistant'], roles
        assert len(turn_calls) == 1, 'the resend ran the turn a second time'

    asyncio.run(scenario())


def test_resend_while_running_is_dup_and_running(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        runtime, store, turn_calls = _prepare(monkeypatch, tmp_path)
        message = _user_message('long job', 's-run', 'c2')
        socket = _ScriptedWebSocket([message, message])
        await main.websocket_endpoint(socket)

        acks = _acks(socket)
        assert [ack['dup'] for ack in acks] == [False, True], socket.sent
        assert acks[1]['running'] is True
        error_frames = [frame for frame in socket.sent if frame.get('type') == 'error']
        assert not error_frames, 'a resend must not get the busy error'
        assert await _wait(lambda: runtime.get_job('s-run') is None)
        assert _roles(store, 's-run') == ['user', 'assistant']
        assert len(turn_calls) == 1

    asyncio.run(scenario())


def test_message_without_id_is_unchanged(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        runtime, store, _ = _prepare(monkeypatch, tmp_path)
        socket = _ScriptedWebSocket([_user_message('no id', 's-old')])
        await main.websocket_endpoint(socket)
        # Older pages send no id; they get no ack but the turn runs as before.
        assert not _acks(socket)
        assert await _wait(
            lambda: runtime.get_job('s-old') is None and len(store.get_messages('s-old')) >= 2
        )

    asyncio.run(scenario())


def _js_function(name):
    """Source of a top-level function in app.js, from its header to the closing brace."""
    start = APP.index(f'function {name}(')
    return APP[start : APP.index('\n}\n', start)]


def test_page_holds_and_resends_until_ack() -> None:
    send_body = _js_function('sendMessage')
    assert 'packet.client_msg_id = newSid();' in send_body and 'rememberUnacked(' in send_body
    assert 'transmitUnacked(heldText)' in send_body and 'forgetUnacked(heldText.id)' in send_body
    resend_body = _js_function('transmitUnacked')
    assert 'discardDeadSocket()' in resend_body and 'ACK_TIMEOUT_MS' in resend_body

    hello_start = APP.index("if (pkt.type === 'hello') {")
    hello_branch = APP[hello_start : APP.index('flushOffline();', hello_start)]
    # Running jobs are restored first, then held messages resent, then the spinner hidden.
    assert (
        hello_branch.index('(pkt.running || []).forEach')
        < hello_branch.index('resendPending();')
        < hello_branch.index('clearActivity()')
    )
    assert "if (pkt.type === 'chat_ack') {\n\t\thandleChatAck(pkt);\n\t\treturn;\n\t}" in APP
    ack_body = _js_function('handleChatAck')
    assert 'forgetUnacked(obj.client_msg_id)' in ack_body and 'loadSession(chatId)' in ack_body
    assert 'paintUnacked(sessId, list);' in _js_function('repaintSession')
    assert 'unackedLate()' in _js_function('resumeAfterSleep')
    assert 'unackedList.filter((entry) => entry.sid !== chatId)' in _js_function('stopTurn')
    assert 'localStorage.setItem(PENDING_KEY' in _js_function('persistUnacked')


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
