"""Closing the browser tab mid-turn must not cancel the chat turn behind it."""

import _paths  # noqa: F401
import asyncio
import json
import time

import main
from chat_runtime import ChatRuntime
from fastapi import WebSocketDisconnect
from sessions import SessionStore
from types import SimpleNamespace

SESSION = 'session-background'
BACKGROUND_REPLY = 'ket qua nen'


class _DisconnectingWebSocket:
    """A client that sends a single message and then goes away."""

    cookies: dict = {}

    def __init__(self, payload) -> None:
        self._unsent = json.dumps(payload)
        self.sent: list = []

    async def accept(self) -> None:
        return None

    async def close(self, code=None) -> None:
        return None

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        message = self._unsent
        if message is None:
            raise WebSocketDisconnect()
        self._unsent = None
        return message


async def _ignore(*_args, **_kwargs) -> None:
    pass


async def _skip_compaction(*_args, **_kwargs):
    return False


async def _slow_single_reply(*_args, **_kwargs):
    async def reply_stream():
        await asyncio.sleep(0.030)
        yield {'type': 'text', 'content': BACKGROUND_REPLY}

    return reply_stream()


async def _poll(condition, limit_s=10.0):
    """Re-check `condition` until it holds or the time limit passes.

    A fixed sleep used to live here (80 ms for a reply that itself sleeps 30 ms plus a
    SQLite write). On a loaded CI runner that was too short and the test failed with no
    bug in the code; it only got noticed once CI started naming the failing test (see
    test_ci_noi_ro_test_do.py). Polling returns as soon as the work is done, so the long
    limit costs nothing, and a turn that truly dies still fails after 10 seconds.
    """
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.010)
    return condition()


def test_websocket_disconnect_does_not_cancel_turn(monkeypatch, tmp_path) -> None:
    async def scenario() -> None:
        runtime = ChatRuntime()
        store = SessionStore(tmp_path / 'conversations.db')
        socket = _DisconnectingWebSocket(
            {'message': 'lam tiep khi dong tab', 'brain': 'brain', 'session_id': SESSION}
        )

        provider = ('openrouter', 'api', 'test-key', 'test-model')
        stubs = [
            (main, '_CHAT_RUNTIME', runtime),
            (main, 'get_store', lambda: store),
            (main.cfgmod, 'gate_active', lambda: False),
            (main.cfgmod, 'read_settings', lambda: {'model': {}}),
            (main, '_chat_provider', lambda _cfg: provider),
            (main, '_reasoning_level', lambda _cfg: 'off'),
            # build_system_prompt now also receives `lang`. A one-argument stub would raise
            # TypeError, the turn would die silently and the test would exercise the error
            # path instead of the one it is meant to check; hence `**_kw`.
            (main, 'build_system_prompt', lambda _brain, **_kw: 'system'),
            (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
            (main, 'claude_engine', lambda **_kwargs: SimpleNamespace(session_id=None)),
            (main, 'log_conversation', lambda *a, **k: None),
            (main.usage_store, 'record', lambda *a, **k: None),
            (main, '_schedule_cancel_action', _ignore),
            (main, '_api_stream_mcp', _slow_single_reply),
            (main.compaction, 'maybe_compact', _skip_compaction),
            (main.learn_feature, 'enqueue', _ignore),
        ]
        for owner, attribute, replacement in stubs:
            monkeypatch.setattr(owner, attribute, replacement)

        await main.websocket_endpoint(socket)

        # The socket is gone, yet the turn is still registered and running.
        assert runtime.get_job(SESSION) is not None

        finished = await _poll(
            lambda: runtime.get_job(SESSION) is None and len(store.get_messages(SESSION)) >= 2
        )
        assert finished, 'việc nền không chạy xong trong 10 giây'

        saved = store.get_messages(SESSION)
        assert [item['role'] for item in saved] == ['user', 'assistant']
        assert saved[-1]['content'] == BACKGROUND_REPLY
        assert runtime.get_job(SESSION) is None

    asyncio.run(scenario())


if __name__ == '__main__':
    # CI runs every file as a plain script rather than through pytest. Without this block
    # the file would only define functions and exit 0, a green result with zero assertions
    # executed. Seven files were once in that state, four of their assertions failing
    # unnoticed (see CHANGELOG).
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
