"""One chat message that fails on the server leaves the chat socket up.

    python tests/run.py chat_socket_message_error      (no network)

Reported symptom: "Mất kết nối tới máy chủ. Đang nối lại..." for a whole afternoon, and a
server restart changed nothing. The /ws receive loop caught only WebSocketDisconnect, so any
other exception raised while taking in a message ended the handler and closed the socket. The page
reconnected, its `hello` resent the message still waiting for `chat_ack` in localStorage, that
message failed again, and so the socket died every 3 seconds, forever.

This file pins:
  1. A message that raises gets a `chat_ack` marked rejected (so the page stops resending), then
     an error and a `turn_done` for its chat, and the same socket goes on to serve the next one.
  2. A frame that is not JSON is skipped and does not close the socket.
  3. Once a message has gone unacknowledged on a few sockets, the page returns it to the input
     box, so a server bug cannot lead to resending without end.
  4. When the handshake itself is refused the page asks /auth/status, and an expired login shows
     the sign-in screen rather than an endless "Mất kết nối".
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import json
import sys

import main
from chat_runtime import ChatRuntime
from sessions import SessionStore

from test_chat_ack_resend import _ScriptedWebSocket, _stub_turn, _wait, _acks

APP_JS = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')
BROKEN_SESSION = 's-bad'


def acked_frame(text, session_id, client_id):
    return {'message': text, 'brain': 'brain', 'session_id': session_id, 'client_msg_id': client_id}


def app_function(name):
    head = APP_JS.index(f'function {name}(')
    return APP_JS[head : APP_JS.index('\n}\n', head)]


def make_session_lookup_fail(monkeypatch, store, counter):
    """Make store.get_or_create raise for BROKEN_SESSION only, counting each failure."""
    original = store.get_or_create

    def get_or_create(session_id, *args, **kwargs):
        if session_id != BROKEN_SESSION:
            return original(session_id, *args, **kwargs)
        counter.append(session_id)
        raise OSError('disk went away')

    monkeypatch.setattr(store, 'get_or_create', get_or_create)


async def failing_message_scenario(monkeypatch, tmp_path) -> None:
    runtime = ChatRuntime()
    store = SessionStore(tmp_path / 'conversations.db')
    turns = []
    _stub_turn(monkeypatch, runtime, store, turns)
    lookup_failures = []
    make_session_lookup_fail(monkeypatch, store, lookup_failures)

    sock = _ScriptedWebSocket(
        [
            {'placeholder': True},
            acked_frame('boom', BROKEN_SESSION, 'c-bad'),
            acked_frame('fine', 's-ok', 'c-ok'),
        ]
    )
    # The first queued frame is swapped for raw text that is not JSON at all.
    sock._payloads[0] = 'not json'

    # The endpoint has to return normally on the scripted disconnect, not raise.
    await main.websocket_endpoint(sock)

    assert len(lookup_failures) == 1
    ack_for = {ack['client_msg_id']: ack for ack in _acks(sock)}
    rejected, accepted = ack_for['c-bad'], ack_for['c-ok']
    assert rejected.get('rejected') is True and rejected['dup'] is False, sock.sent
    assert accepted['dup'] is False and not accepted.get('rejected'), sock.sent
    broken_chat = [frame for frame in sock.sent if frame.get('session_id') == BROKEN_SESSION]
    assert [frame['type'] for frame in broken_chat] == [
        'chat_ack',
        'error',
        'turn_done',
    ], broken_chat
    assert 'OSError' in broken_chat[1]['content']
    assert await _wait(
        lambda: runtime.get_job('s-ok') is None and len(store.get_messages('s-ok')) >= 2
    ), 'the next message did not run'
    assert len(turns) == 1


def test_failing_message_keeps_the_socket(monkeypatch, tmp_path) -> None:
    asyncio.run(failing_message_scenario(monkeypatch, tmp_path))


def test_page_stops_resending_after_a_few_sockets() -> None:
    assert 'entry.tries = (entry.tries || 0) + 1;' in app_function('transmitUnacked')
    resend = app_function('resendPending')
    assert 'entry.tries >= RESEND_LIMIT' in resend
    assert "window.t('app.ws_tin_loi')" in resend


def test_refused_handshake_checks_the_login() -> None:
    onclose_at = APP_JS.index('chatSocket.onclose = (ev) => {')
    onclose = APP_JS[onclose_at : APP_JS.index('};', onclose_at)]
    assert 'if (!socketOpenedAt) recheckLoginAfterRefusal();' in onclose
    recheck = app_function('recheckLoginAfterRefusal')
    assert 'fetchAuthState(1' in recheck and 'str.auth_required && !str.authed' in recheck
    assert 'setupAuthGate()' in recheck


def test_new_text_is_in_both_languages() -> None:
    for lang in ('vi', 'en'):
        words = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
        assert words.get('app.ws_tin_loi') and words.get('app.ws_login_lost'), lang


if __name__ == '__main__':
    try:
        import pytest
    except ImportError:
        print('skipped: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
