"""Tool steps of an Antigravity turn have to arrive in the chat box as `tool_call` frames.

    python tests/run.py buoc_tool_ve_dung_phien

Background: with an Antigravity brain the step-by-step progress block stayed empty. This file
began as a reproduction of that bug and ended up REFUTING the first explanation.

That explanation (wrong) was that the Antigravity branch emitted `tool_call` with no
`session_id`, and because `app.js` routes each frame by that field (`const sid = data.session_id
|| null`) the frame got lost. Pushing a real turn through `main.websocket_endpoint` showed every
frame did have it: `_SendProxy` in `main.py` stands between the turn and the socket and stamps the
sid onto EVERY frame, so a frame without one cannot come out of this layer.

The real fault was one level down, in the CLI event reader; `test_agy_buoc_tool.py` covers it.

The file is kept because it nails the whole road for the engine the user actually runs: engine
yields tool events, the antigravity branch of `_do_turn` turns them into WebSocket frames, and
those frames hold enough for the dashboard to draw the step list. Break any link and it goes red.
"""

import _paths  # noqa: F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-agy-'))

from fastapi import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

failed = []

SID = 'phien-agy'
QUESTION = {'message': 'Doanh thu hôm nay sao anh?', 'brain': 'brain', 'session_id': SID}
TOOLS_CALLED = ['pos_statistics', 'pos_order']
TICK = 0.02  # seconds between polls


def check(label, ok, why='') -> None:
    tail = '  [' + str(why) + ']' if why and not ok else ''
    print(('ok   ' if ok else 'FAIL ') + label + tail)
    if not ok:
        failed.append(label)


class OneShotSocket:
    """Hands over one message, then waits for the turn to finish before it disconnects.

    The same trick the fake socket in test_luot_chat_codex uses.
    """

    cookies = {}

    def __init__(self, payload) -> None:
        self.pending = [json.dumps(payload)]
        self.sent: list = []

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code=None) -> None:
        self.closed = code

    async def send_text(self, value) -> None:
        self.sent.append(json.loads(value))

    def _finished(self):
        return 'turn_done' in [f.get('type') for f in self.sent]

    async def receive_text(self):
        if self.pending:
            return self.pending.pop()
        tries = 0
        while tries < 400 and not self._finished():
            await asyncio.sleep(TICK)
            tries += 1
        raise WebSocketDisconnect()

    def of_type(self, kind):
        return [f for f in self.sent if f.get('type') == kind]


class StubAntigravity:
    """Only what the antigravity-cli branch of `_do_turn` touches; the turn makes two tool calls."""

    def __init__(self, cwd=None, model=None, tag=None, instructions=None) -> None:
        self.mode = 'full'
        self.session_id = None

    def is_available(self):
        return True

    async def query(self, prompt):
        events = [{'type': 'tool_call', 'name': name} for name in TOOLS_CALLED]
        events.append({'type': 'final', 'content': 'Doanh thu hôm nay 2,4 triệu.'})
        events.append({'type': 'usage', 'input_tokens': 900, 'output_tokens': 40})
        for event in events:
            yield event


async def noop(*args, **kwargs) -> None:
    del args, kwargs


def ignore(*args, **kwargs):
    return None


def play_turn(patch, folder):
    jobs = ChatRuntime()
    store = SessionStore(folder / 'conversations.db')
    sock = OneShotSocket(QUESTION)
    provider = ('antigravity-cli', 'oauth', '', 'gemini-3.8-flash-high')
    patches = {
        (main, '_CHAT_RUNTIME'): jobs,
        (main, 'get_store'): lambda: store,
        (main.cfgmod, 'gate_active'): lambda: False,
        (main.cfgmod, 'read_settings'): lambda: {'model': {}},
        (main, '_chat_provider'): lambda cfg: provider,
        (main, '_reasoning_level'): lambda cfg: 'off',
        (main, 'build_system_prompt'): lambda *a, **k: 'system',
        (main.channel_context, 'build_channel_block'): lambda *a, **k: '',
        (main, 'claude_engine'): lambda **kw: SimpleNamespace(session_id=None),
        (main.antigravity_cli, 'AntigravityCLI'): StubAntigravity,
        (main, '_apply_antigravity_hub'): ignore,
        (main, '_schedule_registry_discovery_shadow'): ignore,
        (main, 'log_conversation'): ignore,
        (main.usage_store, 'record'): ignore,
        (main, '_schedule_cancel_action'): noop,
        (main.learn_feature, 'enqueue'): noop,
    }
    for (target, attr), value in patches.items():
        patch.setattr(target, attr, value)

    async def go() -> None:
        await main.websocket_endpoint(sock)
        waited = 0
        while waited < 60 and jobs.get_job(SID) is not None:
            await asyncio.sleep(TICK)
            waited += 1

    asyncio.run(go())
    return sock, store


def run_checks(patch, folder) -> None:
    sock = play_turn(patch, folder)[0]
    errors = sock.of_type('error')
    calls = sock.of_type('tool_call')
    answers = sock.of_type('response')
    results = sock.of_type('tool_result')

    check(
        'lượt Antigravity chạy trọn, không gói lỗi nào',
        len(errors) == 0,
        errors[0].get('content') if errors else '',
    )
    check(
        'có gửi khung tool_call ra dashboard',
        len(calls) >= 2,
        [f.get('type') for f in sock.sent],
    )
    names = [f.get('tool') for f in calls]
    check('khung tool_call mang đúng tên công cụ', names[:2] == TOOLS_CALLED, names)

    sids = [f.get('session_id') for f in calls]
    n_missing = sum(1 for sid in sids if not sid)
    check(
        'MỌI khung tool_call đều mang session_id',
        n_missing == 0,
        'thiếu ở %d/%d khung' % (n_missing, len(calls)),
    )
    check('session_id đúng bằng phiên đang mở', all(sid == SID for sid in sids), sids)

    # Canary: the answer frame has always had session_id. If that ever broke the whole reply
    # would disappear, not only the step list, so it has to fail loudly here.
    first_answer = answers[0] if answers else {}
    check('khung response vẫn mang session_id (canary)', first_answer.get('session_id') == SID)

    check(
        'mọi khung tool_result (nếu có) đều mang session_id',
        all(f.get('session_id') for f in results),
        len(results),
    )


def test_tool_frames_carry_the_session_id(monkeypatch, tmp_path) -> None:
    run_checks(monkeypatch, tmp_path)
    assert not failed, failed


class ScriptPatcher:
    """A small stand-in for pytest's monkeypatch so the file also runs as a plain script."""

    def __init__(self) -> None:
        self.saved = []

    def setattr(self, obj, name, value) -> None:
        self.saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self) -> None:
        while self.saved:
            obj, name, value = self.saved.pop()
            setattr(obj, name, value)


if __name__ == '__main__':
    patch = ScriptPatcher()
    try:
        run_checks(patch, Path(tempfile.mkdtemp(prefix='naota-agy-run-')))
    finally:
        patch.undo()
    print('\nFAILED: ' + ', '.join(failed) if failed else '\nAll passed')
    sys.exit(1 if failed else 0)
