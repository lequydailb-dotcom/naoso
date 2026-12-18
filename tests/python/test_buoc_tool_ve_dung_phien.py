"""When an Antigravity turn calls tools, its `tool_call` frames must reach the chat box.

    python tests/run.py buoc_tool_ve_dung_phien

History: the step-by-step progress block showed nothing for an Antigravity brain. This file
was written to reproduce that, and it ended up DISPROVING the first theory.

The theory (wrong): the Antigravity branch sent `tool_call` without `session_id`, and since
`app.js` routes every frame by that field (`const sid = data.session_id || null`), the frame
was dropped. Running a real turn through `main.websocket_endpoint` showed every frame did
carry `session_id`: `_SendProxy` in `main.py` stands in for the socket and stamps the sid on
EVERY frame of the turn, so a missing sid cannot happen at this layer.

The actual cause sat one layer lower, in the CLI event reader; see `test_agy_buoc_tool.py`.

This file stays because it pins the complete path for the engine the user runs: engine
emits tool events -> antigravity branch of `_do_turn` -> WebSocket frames -> enough fields
for the dashboard to build the step list. A break anywhere along that path turns it red.
"""

import _paths  # noqa: F401
import asyncio
import json
import os
import sys
import tempfile
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-agy-'))

from fastapi import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

_fails = []

SESSION_ID = 'phien-agy'


def check(name, cond, detail='') -> None:
    suffix = ('  [' + str(detail) + ']') if (not cond and detail) else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        _fails.append(name)


class _ListeningSocket:
    """Sends one message, then keeps listening until the turn is done before hanging up.

    Same idea as the fake socket in test_luot_chat_codex.
    """

    cookies = {}

    def __init__(self, payload) -> None:
        self._first_message = json.dumps(payload)
        self.sent = []

    async def accept(self) -> None:
        pass

    async def close(self, code=None) -> None:
        pass

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    async def receive_text(self):
        if self._first_message is not None:
            message, self._first_message = self._first_message, None
            return message
        for _ in range(400):
            if any(frame.get('type') == 'turn_done' for frame in self.sent):
                break
            await asyncio.sleep(0.02)
        raise WebSocketDisconnect()

    def frames(self, kind):
        return [frame for frame in self.sent if frame.get('type') == kind]


class _FakeAntigravity:
    """Just the surface `_do_turn` uses on the antigravity-cli branch, with two tool calls."""

    def __init__(self, cwd=None, model=None, tag=None, instructions=None) -> None:
        self.session_id = None
        self.mode = 'full'

    def is_available(self):
        return True

    async def query(self, prompt):
        for tool_name in ('pos_statistics', 'pos_order'):
            yield {'type': 'tool_call', 'name': tool_name}
        yield {'type': 'final', 'content': 'Doanh thu hôm nay 2,4 triệu.'}
        yield {'type': 'usage', 'input_tokens': 900, 'output_tokens': 40}


async def _do_nothing(*_args, **_kwargs) -> None:
    return


def _run_one_turn(patcher, workdir):
    runtime = ChatRuntime()
    store = SessionStore(workdir / 'conversations.db')
    socket = _ListeningSocket(
        {'message': 'Doanh thu hôm nay sao anh?', 'brain': 'brain', 'session_id': SESSION_ID}
    )
    provider = ('antigravity-cli', 'oauth', '', 'gemini-3.8-flash-high')
    replacements = [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': {}}),
        (main, '_chat_provider', lambda _cfg: provider),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, 'build_system_prompt', lambda *a, **k: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kw: SimpleNamespace(session_id=None)),
        (main.antigravity_cli, 'AntigravityCLI', _FakeAntigravity),
        (main, '_apply_antigravity_hub', lambda *a, **k: None),
        (main, '_schedule_registry_discovery_shadow', lambda *a, **k: None),
        (main, 'log_conversation', lambda *a, **k: None),
        (main.usage_store, 'record', lambda *a, **k: None),
        (main, '_schedule_cancel_action', _do_nothing),
        (main.learn_feature, 'enqueue', _do_nothing),
    ]
    for owner, attribute, replacement in replacements:
        patcher.setattr(owner, attribute, replacement)

    async def scenario() -> None:
        await main.websocket_endpoint(socket)
        for _ in range(60):
            if runtime.get_job(SESSION_ID) is None:
                break
            await asyncio.sleep(0.02)

    asyncio.run(scenario())
    return socket, store


def run_checks(patcher, tmp_path) -> None:
    socket, _store = _run_one_turn(patcher, tmp_path)
    error_frames = socket.frames('error')
    tool_frames = socket.frames('tool_call')
    answer_frames = socket.frames('response')

    check(
        'lượt Antigravity chạy trọn, không gói lỗi nào',
        not error_frames,
        error_frames[0].get('content') if error_frames else '',
    )
    check(
        'có gửi khung tool_call ra dashboard',
        len(tool_frames) >= 2,
        [frame.get('type') for frame in socket.sent],
    )
    tool_names = [frame.get('tool') for frame in tool_frames]
    check(
        'khung tool_call mang đúng tên công cụ',
        tool_names[:2] == ['pos_statistics', 'pos_order'],
        tool_names,
    )

    without_sid = [frame for frame in tool_frames if not frame.get('session_id')]
    check(
        'MỌI khung tool_call đều mang session_id',
        not without_sid,
        'thiếu ở %d/%d khung' % (len(without_sid), len(tool_frames)),
    )
    check(
        'session_id đúng bằng phiên đang mở',
        all(frame.get('session_id') == SESSION_ID for frame in tool_frames),
        [frame.get('session_id') for frame in tool_frames],
    )

    # Canary: the answer frame has always carried session_id. Should that ever break, the
    # whole reply would vanish, not just the progress list, so it must fail loudly.
    check(
        'khung response vẫn mang session_id (canary)',
        bool(answer_frames) and answer_frames[0].get('session_id') == SESSION_ID,
    )

    result_frames = socket.frames('tool_result')
    check(
        'mọi khung tool_result (nếu có) đều mang session_id',
        all(frame.get('session_id') for frame in result_frames),
        len(result_frames),
    )


def test_khung_tool_mang_session_id(monkeypatch, tmp_path) -> None:
    run_checks(monkeypatch, tmp_path)
    assert not _fails, _fails


class _UndoablePatcher:
    """Tiny monkeypatch replacement for running this file without pytest."""

    def __init__(self) -> None:
        self._originals = []

    def setattr(self, obj, name, value) -> None:
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self) -> None:
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


if __name__ == '__main__':
    import pathlib

    patcher = _UndoablePatcher()
    scratch = pathlib.Path(tempfile.mkdtemp(prefix='naota-agy-run-'))
    try:
        run_checks(patcher, scratch)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(_fails)) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
