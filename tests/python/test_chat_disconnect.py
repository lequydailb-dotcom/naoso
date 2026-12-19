"""A chat turn keeps running in the background when the browser tab closes in the middle of it."""

import _paths  # noqa: F401
import asyncio
import json
import sys
import time
from types import SimpleNamespace

from fastapi import WebSocketDisconnect

import main
from chat_runtime import ChatRuntime
from sessions import SessionStore

SESSION = 'session-background'
BACKGROUND_REPLY = 'ket qua nen'
FAKE_PROVIDER = ('openrouter', 'api', 'test-key', 'test-model')


class OneShotSocket:
    """Client that sends exactly one frame and then hangs up."""

    cookies: dict = {}

    def __init__(self, frame) -> None:
        self.pending = [json.dumps(frame)]
        self.sent: list = []
        self.accepted = False
        self.close_code = None

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code=None) -> None:
        self.close_code = code

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if self.pending:
            return self.pending.pop()
        raise WebSocketDisconnect()


async def ignore(*_args, **_kwargs) -> None:
    return


async def no_compaction(*_args, **_kwargs):
    return False


async def slow_answer(*_args, **_kwargs):
    async def chunks():
        await asyncio.sleep(0.030)
        yield {'type': 'text', 'content': BACKGROUND_REPLY}

    return chunks()


async def eventually(predicate, timeout=10.0):
    """Keep asking `predicate` until it is true or `timeout` seconds have gone by.

    This used to be a flat 80 ms sleep, for a reply that sleeps 30 ms itself and then writes to
    SQLite. A busy CI machine needed longer, so the test failed without any bug; that only came
    to light once CI printed the name of the red test (test_ci_noi_ro_test_do.py). Polling stops
    the moment the work is done, so the generous limit is free, and a turn that really dies still
    fails after 10 seconds.
    """
    stop_at = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= stop_at:
            return predicate()
        await asyncio.sleep(0.010)
    return True


def install_fakes(monkeypatch, runtime, store) -> None:
    def nothing(*_args, **_kwargs):
        return None

    # build_system_prompt is called with a `lang` keyword as well. A stub taking only the brain
    # would raise TypeError, the turn would quietly die and the test would cover the error path
    # rather than the one it is about, so the stub accepts extra keywords.
    def system_prompt(_brain, **_kw):
        return 'system'

    for target, name, value in (
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main, '_chat_provider', lambda _cfg: FAKE_PROVIDER),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, 'build_system_prompt', system_prompt),
        (main, 'claude_engine', lambda **_kwargs: SimpleNamespace(session_id=None)),
        (main, 'log_conversation', nothing),
        (main, '_schedule_cancel_action', ignore),
        (main, '_api_stream_mcp', slow_answer),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': {}}),
        (main.channel_context, 'build_channel_block', lambda *_a, **_k: ''),
        (main.usage_store, 'record', nothing),
        (main.compaction, 'maybe_compact', no_compaction),
        (main.learn_feature, 'enqueue', ignore),
    ):
        monkeypatch.setattr(target, name, value)


async def close_tab_mid_turn(monkeypatch, tmp_path) -> None:
    runtime = ChatRuntime()
    store = SessionStore(tmp_path / 'conversations.db')
    install_fakes(monkeypatch, runtime, store)
    frame = {'message': 'lam tiep khi dong tab', 'brain': 'brain', 'session_id': SESSION}

    await main.websocket_endpoint(OneShotSocket(frame))

    # The client has left, but the turn is still on the books and running.
    assert runtime.get_job(SESSION) is not None

    done = await eventually(
        lambda: runtime.get_job(SESSION) is None and len(store.get_messages(SESSION)) >= 2
    )
    assert done, 'việc nền không chạy xong trong 10 giây'

    rows = store.get_messages(SESSION)
    assert [row['role'] for row in rows] == ['user', 'assistant']
    assert rows[-1]['content'] == BACKGROUND_REPLY
    assert runtime.get_job(SESSION) is None


def test_websocket_disconnect_does_not_cancel_turn(monkeypatch, tmp_path) -> None:
    asyncio.run(close_tab_mid_turn(monkeypatch, tmp_path))


if __name__ == '__main__':
    # CI starts each file as a script, not through pytest. Without this block the file would just
    # define its test and exit 0: green, with not one assert run. Seven files once sat like that,
    # hiding four failing asserts (see CHANGELOG).
    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
