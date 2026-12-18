"""A REAL chat turn through the Codex branch (ChatGPT plan) must run to the end
without blowing up halfway.

    python tests/run.py luot_chat_codex

Why this tests BEHAVIOUR rather than source text: an older build broke every
chat turn for ChatGPT-plan users with a single line. The inner function
`_consume_codex` added to `_ctx_in` without declaring it `nonlocal`, so as soon
as Codex finished answering Python raised

    UnboundLocalError: cannot access local variable '_ctx_in'

The user watched the answer stream in and then turn into "Lỗi xử lý", and the
turn was never saved to history. CI and the text-matching tests all passed: the
syntax was fine and there were still three `_ctx_in +=` lines, as the old test
counted. Only ACTUALLY running that branch exposes it.

This file builds a fake WebSocket and a fake Codex CLI, then pushes one whole
turn through `main.websocket_endpoint`, the same route the dashboard uses. It
checks the three things that bug destroyed:
  1. No `error` packet at all.
  2. A `response` packet carrying the input token count (`ctx_in`), proving the
     counter was updated.
  3. The answer is SAVED in the session store (`_persist_turn` comes after the
     crash point, so the bug made the turn vanish from history).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import pathlib
import sys
import tempfile
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-codex-'))

from fastapi import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

SESSION_ID = 'phien-codex'
ANSWER = 'Vâng anh, Naota đây.'
CODEX_THREAD = 'thread-codex-1'
failed_labels = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


class OneMessageSocket:
    """Sends exactly ONE message, keeps listening until the turn is finished, then disconnects.

    It has to stay: a turn's packets are delivered through _CHAT_RUNTIME to the
    clients that are SUBSCRIBED, and an early disconnect unsubscribes at once.
    The turn would still run and be saved, but no packet would arrive here to
    inspect.
    """

    cookies = {}

    def __init__(self, payload):
        self._pending_message = json.dumps(payload)
        self.received = []

    async def accept(self):
        pass

    async def close(self, code=None):
        pass

    async def send_text(self, value):
        self.received.append(json.loads(value))

    async def receive_text(self):
        if self._pending_message is not None:
            message, self._pending_message = self._pending_message, None
            return message
        for _ in range(400):  # up to ~8 seconds, generous for a slow CI machine
            if any(packet.get('type') == 'turn_done' for packet in self.received):
                break
            await asyncio.sleep(0.02)
        raise WebSocketDisconnect()


class FakeCodexCli:
    """Just enough surface for the Codex branch of _do_turn."""

    def __init__(self, cwd=None, model=None, tag=None, instructions=None):
        self.session_id = None
        self.profile = None
        self.extra_config = []

    def is_available(self):
        return True

    async def query(self, prompt):
        # Codex retries on its own mid-turn (a bug seen in the wild); it must
        # surface as a status line, not as an error.
        yield {
            'type': 'retry',
            'content': 'Reconnecting... 2/5 (stream disconnected before '
            'completion: websocket closed by server before response.completed)',
        }
        yield {'type': 'text', 'content': ANSWER}
        yield {
            'type': 'final',
            'content': ANSWER,
            'session_id': CODEX_THREAD,
            'tokens_in': 1234,
            'tokens_out': 56,
        }


async def _do_nothing(*_args, **_kwargs):
    return None


def _ignore(*_args, **_kwargs):
    return None


def run_one_turn(monkeypatch, tmpdir):
    runtime = ChatRuntime()
    store = SessionStore(tmpdir / 'conversations.db')
    socket = OneMessageSocket(
        {'message': 'Chào buổi chiều naota', 'brain': 'brain', 'session_id': SESSION_ID}
    )

    # Everything around the Codex branch is stubbed so only that branch really runs.
    patches = [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': {}}),
        (main, '_chat_provider', lambda _cfg: ('openai-oauth', 'oauth', '', 'gpt-5.6-luna')),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, '_codex_safe_model', lambda model: model or 'gpt-5.6-luna'),
        (main, 'build_system_prompt', lambda *a, **k: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kw: SimpleNamespace(session_id=None)),
        (main, 'CodexCLI', FakeCodexCli),
        (main, '_apply_codex_hub', _ignore),
        (main.openai_oauth, 'write_codex_auth', _ignore),
        (main, '_schedule_registry_discovery_shadow', _ignore),
        (main, 'log_conversation', _ignore),
        (main.usage_store, 'record', _ignore),
        (main, '_schedule_cancel_action', _do_nothing),
        (main.learn_feature, 'enqueue', _do_nothing),
    ]
    for target, attribute, replacement in patches:
        monkeypatch.setattr(target, attribute, replacement)

    async def drive_turn():
        await main.websocket_endpoint(socket)
        # The job outlives the socket; wait for it to wind down.
        for _ in range(60):
            if runtime.get_job(SESSION_ID) is None:
                break
            await asyncio.sleep(0.02)

    asyncio.run(drive_turn())
    return socket, store


def check_codex_turn(monkeypatch, tmp_path):
    socket, store = run_one_turn(monkeypatch, tmp_path)
    packets = socket.received
    packet_types = [packet.get('type') for packet in packets]
    errors = [packet for packet in packets if packet.get('type') == 'error']
    responses = [packet for packet in packets if packet.get('type') == 'response']

    record('the Codex turn runs to the end with no error packet', not errors)
    if errors:
        print('     -> ' + str(errors[0].get('content'))[:200])

    record("a 'response' packet comes back", len(responses) == 1)
    if responses:
        response = responses[0]
        record('the response carries the right answer', response.get('content') == ANSWER)
        record('the response names the codex engine', response.get('engine') == 'codex')
        # 1234 is the fake final's tokens_in. It can only get here if the
        # `_ctx_in += ...` line ran, which is exactly the line that used to
        # raise UnboundLocalError.
        record('the input token counter adds up (ctx_in = 1234)', response.get('ctx_in') == 1234)
        record('the turn records which path it took', bool(response.get('ctx_path')))

    # 3. The answer must be SAVED. _persist_turn runs AFTER the old crash point,
    # so the bug erased the turn from history even though the text had shown.
    saved = store.get_messages(SESSION_ID)
    record(
        'the turn is saved with both question and answer',
        [message['role'] for message in saved] == ['user', 'assistant'],
    )
    record('the saved content is the answer', bool(saved) and saved[-1]['content'] == ANSWER)
    record(
        'the Codex thread is stored so the next turn can resume',
        (store.get_session(SESSION_ID) or {}).get('codex_thread_id') == CODEX_THREAD,
    )
    record('text streamed out before the turn closed', 'stream' in packet_types)

    def is_reconnect_status(packet):
        content = packet.get('content') or ''
        return packet.get('type') == 'status' and 'kết nối lại' in content and '2/5' in content

    record(
        "Codex's own reconnect shows up as a status line (attempt 2/5)",
        any(is_reconnect_status(packet) for packet in packets),
    )


def test_luot_chat_codex_khong_no(monkeypatch, tmp_path):
    check_codex_turn(monkeypatch, tmp_path)
    assert not failed_labels, failed_labels


class MiniMonkeypatch:
    """Just enough of pytest's monkeypatch to run without pytest."""

    def __init__(self):
        self._originals = []

    def setattr(self, target, name, value):
        self._originals.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo(self):
        for target, name, original in reversed(self._originals):
            setattr(target, name, original)


if __name__ == '__main__':
    # CI runs EACH FILE as a script. Without pytest we supply a minimal
    # monkeypatch and tmp_path so the test still really runs, instead of
    # exiting 0 having checked nothing.
    patcher = MiniMonkeypatch()
    scratch = pathlib.Path(tempfile.mkdtemp(prefix='naota-codex-run-'))
    try:
        check_codex_turn(patcher, scratch)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(failed_labels)) if failed_labels else '\nAll passed')
    sys.exit(1 if failed_labels else 0)
