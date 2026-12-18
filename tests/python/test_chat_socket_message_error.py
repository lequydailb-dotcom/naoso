"""A single message that fails on the server must not bring the chat socket down.

    python tests/run.py chat_socket_message_error      (no network)

What users saw: "Mất kết nối tới máy chủ. Đang nối lại..." all afternoon, and restarting
the server did not help. The /ws receive loop only caught WebSocketDisconnect, so any
exception while accepting a message ended the handler and closed the socket. The page
reconnected, its `hello` resent the unconfirmed message (kept in localStorage until
`chat_ack`), that failed the same way, and the socket died every 3 seconds without end.

Locked in:
  1. A message that raises gets a rejected `chat_ack` (so the page stops resending it),
     an error and a `turn_done` for its chat, and the same socket keeps serving the next
     message.
  2. A frame that is not JSON is skipped rather than closing the socket.
  3. After a few sockets that never acked a message, the page puts it back in the input
     box, so no server bug can cause endless resending.
  4. A socket refused at the handshake makes the page call /auth/status: an expired
     login brings up the sign-in screen instead of an endless "Mất kết nối".
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import json

import main
from chat_runtime import ChatRuntime
from sessions import SessionStore

from test_chat_ack_resend import _ScriptedWebSocket, _stub_turn, _wait, _acks

APP = (DASHBOARD / 'app.js').read_bytes().decode('utf-8')


def _message(text, session_id, client_id):
    return {'message': text, 'brain': 'brain', 'session_id': session_id, 'client_msg_id': client_id}


def _js_function(name):
    start = APP.index(f'function {name}(')
    return APP[start : APP.index('\n}\n', start)]


def test_failing_message_keeps_the_socket(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        runtime = ChatRuntime()
        store = SessionStore(tmp_path / 'conversations.db')
        turn_calls = []
        _stub_turn(monkeypatch, runtime, store, turn_calls)

        real_get_or_create = store.get_or_create
        failures = {'failed': 0}

        def breaks_for_bad_session(session_id, *args, **kwargs):
            if session_id == 's-bad':
                failures['failed'] += 1
                raise OSError('disk went away')
            return real_get_or_create(session_id, *args, **kwargs)

        monkeypatch.setattr(store, 'get_or_create', breaks_for_bad_session)
        socket = _ScriptedWebSocket(
            [
                {'placeholder': True},
                _message('boom', 's-bad', 'c-bad'),
                _message('fine', 's-ok', 'c-ok'),
            ]
        )
        # Replace the first frame with raw text that is not JSON at all.
        socket._payloads[0] = 'not json'

        # Must return on the scripted disconnect instead of raising.
        await main.websocket_endpoint(socket)

        assert failures['failed'] == 1
        acks_by_id = {ack['client_msg_id']: ack for ack in _acks(socket)}
        bad_ack, good_ack = acks_by_id['c-bad'], acks_by_id['c-ok']
        assert bad_ack.get('rejected') is True and bad_ack['dup'] is False, socket.sent
        assert good_ack['dup'] is False and not good_ack.get('rejected'), socket.sent
        bad_frames = [frame for frame in socket.sent if frame.get('session_id') == 's-bad']
        assert [frame['type'] for frame in bad_frames] == [
            'chat_ack',
            'error',
            'turn_done',
        ], bad_frames
        assert 'OSError' in bad_frames[1]['content']
        assert await _wait(
            lambda: runtime.get_job('s-ok') is None and len(store.get_messages('s-ok')) >= 2
        ), 'the next message did not run'
        assert len(turn_calls) == 1

    asyncio.run(scenario())


def test_page_stops_resending_after_a_few_sockets() -> None:
    assert 'entry.tries = (entry.tries || 0) + 1;' in _js_function('transmitUnacked')
    resend_body = _js_function('resendPending')
    assert 'entry.tries >= RESEND_LIMIT' in resend_body
    assert "window.t('app.ws_tin_loi')" in resend_body


def test_refused_handshake_checks_the_login() -> None:
    close_start = APP.index('chatSocket.onclose = (ev) => {')
    on_close = APP[close_start : APP.index('};', close_start)]
    assert 'if (!socketOpenedAt) recheckLoginAfterRefusal();' in on_close
    login_probe = _js_function('recheckLoginAfterRefusal')
    assert 'fetchAuthState(1' in login_probe and 'str.auth_required && !str.authed' in login_probe
    assert 'setupAuthGate()' in login_probe


def test_new_text_is_in_both_languages() -> None:
    for lang in ('vi', 'en'):
        strings = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
        assert strings.get('app.ws_tin_loi') and strings.get('app.ws_login_lost'), lang


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
