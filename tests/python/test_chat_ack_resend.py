"""Every typed chat message is acknowledged, and sending it again on a fresh socket does no harm.

    python tests/run.py chat_ack_resend      (no network)

Why: on phones a message could disappear, now and then, with no trace even in History. The user
hits Enter, the spinner shows, they switch apps, they come back and the exchange is gone. The OS
had dropped the socket while the page still saw it as OPEN, so the message was lost and the next
resync drew the chat without it.

Pinned here:
  1. A message with a `client_msg_id` gets a `chat_ack` once the server has stored it.
  2. When that same `client_msg_id` comes in again (the page resends on its next socket) the ack
     says `dup` and no second turn starts.
  3. The page holds every typed message until acked, resends on `hello`, drops a socket that
     never acked, and keeps a pending message visible when the chat is redrawn from the server.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import functools
import json
import sys
import time
from types import SimpleNamespace

from fastapi import WebSocketDisconnect

import main
from chat_runtime import ChatRuntime
from sessions import SessionStore

APP_JS = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')
FAKE_PROVIDER = ('openrouter', 'api', 'test-key', 'test-model')


class _ScriptedWebSocket:
    """Feeds the endpoint a fixed queue of client frames, keeps what it sends back, and reports a
    disconnect once the queue is empty."""

    cookies = {}

    def __init__(self, frames, pause=0.0) -> None:
        self._payloads = [json.dumps(frame) for frame in frames]
        self.pause = pause
        self.sent = []
        self.accepted = False
        self.close_code = None

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code=None) -> None:
        self.close_code = code

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if not self._payloads:
            raise WebSocketDisconnect()
        if self.pause:
            await asyncio.sleep(self.pause)
        return self._payloads.pop(0)

    def frames_of(self, kind):
        return [frame for frame in self.sent if frame.get('type') == kind]


def _acks(sock):
    """The chat_ack frames a socket was sent (test_chat_socket_message_error imports this)."""
    return sock.frames_of('chat_ack')


async def async_noop(*_args, **_kwargs) -> None:
    return


async def no_compaction(*_args, **_kwargs):
    return False


def _stub_turn(monkeypatch, runtime, store, turn_log) -> None:
    """Replace what a chat turn calls into, so the only real logic left is ack bookkeeping."""

    async def stream_one_answer(*_args, **_kwargs):
        turn_log.append(1)

        async def answer_chunks():
            await asyncio.sleep(0.02)
            yield {'type': 'text', 'content': 'answer'}

        return answer_chunks()

    def nothing(*_args, **_kwargs):
        return None

    patches = {
        main: {
            '_CHAT_RUNTIME': runtime,
            'get_store': lambda: store,
            '_chat_provider': lambda _cfg: FAKE_PROVIDER,
            '_reasoning_level': lambda _cfg: 'off',
            'build_system_prompt': lambda _brain, **_kw: 'system',
            'claude_engine': lambda **_kwargs: SimpleNamespace(session_id=None),
            'log_conversation': nothing,
            '_schedule_cancel_action': async_noop,
            '_api_stream_mcp': stream_one_answer,
        },
        main.cfgmod: {
            'gate_active': lambda: False,
            'read_settings': lambda: {'model': {}},
        },
        main.channel_context: {'build_channel_block': lambda *_a, **_k: ''},
        main.usage_store: {'record': nothing},
        main.compaction: {'maybe_compact': no_compaction},
        main.learn_feature: {'enqueue': async_noop},
    }
    for target, attributes in patches.items():
        for name, value in attributes.items():
            monkeypatch.setattr(target, name, value)


def fresh_chat(monkeypatch, tmp_path):
    runtime = ChatRuntime()
    store = SessionStore(tmp_path / 'conversations.db')
    turn_log = []
    _stub_turn(monkeypatch, runtime, store, turn_log)
    return runtime, store, turn_log


def typed(text, session_id, client_id=None):
    frame = {'message': text, 'brain': 'brain', 'session_id': session_id}
    if client_id is not None:
        frame['client_msg_id'] = client_id
    return frame


async def _wait(predicate, timeout=10.0):
    give_up_at = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= give_up_at:
            return predicate()
        await asyncio.sleep(0.01)
    return True


def stored_roles(store, session_id):
    return [row['role'] for row in store.get_messages(session_id)]


def turn_finished(runtime, store, session_id):
    return runtime.get_job(session_id) is None and len(store.get_messages(session_id)) >= 2


def runs_async(scenario):
    """Let pytest call an async test (with its fixtures) as a plain function."""

    @functools.wraps(scenario)
    def runner(*args, **kwargs):
        asyncio.run(scenario(*args, **kwargs))

    return runner


@runs_async
async def test_resend_is_acked_once_and_runs_once(monkeypatch, tmp_path) -> None:
    runtime, store, turn_log = fresh_chat(monkeypatch, tmp_path)
    frame = typed('hello there', 's-ack', 'c1')

    first = _ScriptedWebSocket([frame])
    await main.websocket_endpoint(first)
    acks = _acks(first)
    assert acks and acks[0]['client_msg_id'] == 'c1' and acks[0]['dup'] is False, first.sent
    assert await _wait(lambda: turn_finished(runtime, store, 's-ack')), 'turn did not finish'

    # Same frame again, as the page does after it reconnects.
    again = _ScriptedWebSocket([frame])
    await main.websocket_endpoint(again)
    acks = _acks(again)
    assert acks and acks[0]['dup'] is True and acks[0]['running'] is False, again.sent
    await asyncio.sleep(0.05)
    roles = stored_roles(store, 's-ack')
    assert roles == ['user', 'assistant'], roles
    assert len(turn_log) == 1, 'the resend ran the turn a second time'


@runs_async
async def test_resend_while_running_is_dup_and_running(monkeypatch, tmp_path) -> None:
    runtime, store, turn_log = fresh_chat(monkeypatch, tmp_path)
    frame = typed('long job', 's-run', 'c2')
    sock = _ScriptedWebSocket([frame, frame])
    await main.websocket_endpoint(sock)

    acks = _acks(sock)
    assert [ack['dup'] for ack in acks] == [False, True], sock.sent
    assert acks[1]['running'] is True
    assert not sock.frames_of('error'), 'a resend must not get the busy error'
    assert await _wait(lambda: runtime.get_job('s-run') is None)
    assert stored_roles(store, 's-run') == ['user', 'assistant']
    assert len(turn_log) == 1


@runs_async
async def test_message_without_id_is_unchanged(monkeypatch, tmp_path) -> None:
    runtime, store, _ = fresh_chat(monkeypatch, tmp_path)
    sock = _ScriptedWebSocket([typed('no id', 's-old')])
    await main.websocket_endpoint(sock)
    # A page from before acks existed sends no id: no ack comes back, the turn still runs.
    assert not _acks(sock)
    assert await _wait(lambda: turn_finished(runtime, store, 's-old'))


def js_function_body(name):
    """Text of a top-level app.js function, from `function name(` to its closing brace."""
    head = APP_JS.index(f'function {name}(')
    return APP_JS[head : APP_JS.index('\n}\n', head)]


def test_page_holds_and_resends_until_ack() -> None:
    send = js_function_body('sendMessage')
    assert 'packet.client_msg_id = newSid();' in send and 'rememberUnacked(' in send
    assert 'transmitUnacked(heldText)' in send and 'forgetUnacked(heldText.id)' in send
    transmit = js_function_body('transmitUnacked')
    assert 'discardDeadSocket()' in transmit and 'ACK_TIMEOUT_MS' in transmit

    hello_at = APP_JS.index("if (pkt.type === 'hello') {")
    on_hello = APP_JS[hello_at : APP_JS.index('flushOffline();', hello_at)]
    # Order on hello: put running jobs back, then resend what is held, then drop the spinner.
    assert (
        on_hello.index('(pkt.running || []).forEach')
        < on_hello.index('resendPending();')
        < on_hello.index('clearActivity()')
    )
    assert "if (pkt.type === 'chat_ack') {\n\t\thandleChatAck(pkt);\n\t\treturn;\n\t}" in APP_JS
    on_ack = js_function_body('handleChatAck')
    assert 'forgetUnacked(obj.client_msg_id)' in on_ack and 'loadSession(chatId)' in on_ack
    assert 'paintUnacked(sessId, list);' in js_function_body('repaintSession')
    assert 'unackedLate()' in js_function_body('resumeAfterSleep')
    assert 'unackedList.filter((entry) => entry.sid !== chatId)' in js_function_body('stopTurn')
    assert 'localStorage.setItem(PENDING_KEY' in js_function_body('persistUnacked')


if __name__ == '__main__':
    try:
        import pytest
    except ImportError:
        print('skipped: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
