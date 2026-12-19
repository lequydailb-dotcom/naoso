"""A REAL chat turn down the Codex branch (ChatGPT plan) has to finish instead of dying
halfway.

Run with `python tests/run.py luot_chat_codex`.

Why this checks BEHAVIOUR and not source text: one line in an older build broke every chat
turn for ChatGPT-plan users. The inner function `_consume_codex` added to `_ctx_in` without a
`nonlocal`, so the moment Codex finished answering Python raised

    UnboundLocalError: cannot access local variable '_ctx_in'

The owner saw the answer stream in and then turn into "Lỗi xử lý", and the turn never reached
history. CI and the text-matching tests were all green: the syntax was valid and the three
`_ctx_in +=` lines the old test counted were still there. Only RUNNING that branch shows it.

Here a fake WebSocket and a fake Codex CLI push one whole turn through
`main.websocket_endpoint`, the route the dashboard uses, and three things that bug broke are
checked:
  1. Not a single `error` packet.
  2. A `response` packet with the input token count (`ctx_in`), so the counter did update.
  3. The answer is STORED in the session store (`_persist_turn` runs after the crash point,
     so with the bug the turn vanished from history).

test_codex_tien_do.py imports this file as its harness: it swaps `FakeCodexCli` and calls
`run_one_turn`, so both names stay.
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
FAKE_MODEL = 'gpt-5.6-luna'
failed_labels = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


class OneMessageSocket:
    """Delivers ONE message, then waits for the turn to finish before it disconnects.

    Waiting matters: a turn's packets go through _CHAT_RUNTIME to the SUBSCRIBED clients,
    and disconnecting early unsubscribes straight away. The turn would still run and be
    stored, but no packet would land here to look at.
    """

    cookies = {}

    def __init__(self, payload):
        self._unsent = json.dumps(payload)
        self.received = []

    async def accept(self):
        return None

    async def close(self, code=None):
        return None

    async def send_text(self, value):
        self.received.append(json.loads(value))

    def _turn_finished(self):
        return any(packet.get('type') == 'turn_done' for packet in self.received)

    async def receive_text(self):
        if self._unsent is not None:
            first, self._unsent = self._unsent, None
            return first
        # About 8 seconds at most, plenty even for a slow CI runner.
        for _ in range(400):
            if self._turn_finished():
                break
            await asyncio.sleep(0.02)
        raise WebSocketDisconnect()


class FakeCodexCli:
    """The bare surface the Codex branch of _do_turn touches."""

    def __init__(self, cwd=None, model=None, tag=None, instructions=None):
        self.session_id = None
        self.profile = None
        self.extra_config = []

    def is_available(self):
        return True

    async def query(self, prompt):
        # Codex reconnects by itself mid-turn (seen in real use); that has to reach the
        # owner as a status line, not as an error.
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


def _returns_none(*_args, **_kwargs):
    return None


async def _awaits_none(*_args, **_kwargs):
    return None


def _stubs_around_codex(runtime, store):
    """(object, attribute, replacement) for everything except the Codex branch itself."""
    # FakeCodexCli is read at call time, so a harness that swaps it in still gets its version.
    return [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main.cfgmod, 'read_settings', lambda: {'model': {}}),
        (main, '_chat_provider', lambda _cfg: ('openai-oauth', 'oauth', '', FAKE_MODEL)),
        (main, '_reasoning_level', lambda _cfg: 'off'),
        (main, '_codex_safe_model', lambda model: model or FAKE_MODEL),
        (main, 'build_system_prompt', lambda *a, **k: 'system'),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **_kw: SimpleNamespace(session_id=None)),
        (main, 'CodexCLI', FakeCodexCli),
        (main, '_apply_codex_hub', _returns_none),
        (main.openai_oauth, 'write_codex_auth', _returns_none),
        (main, '_schedule_registry_discovery_shadow', _returns_none),
        (main, 'log_conversation', _returns_none),
        (main.usage_store, 'record', _returns_none),
        (main, '_schedule_cancel_action', _awaits_none),
        (main.learn_feature, 'enqueue', _awaits_none),
    ]


def run_one_turn(monkeypatch, tmpdir):
    """Push one chat message through websocket_endpoint; return (socket, session store)."""
    runtime = ChatRuntime()
    store = SessionStore(tmpdir / 'conversations.db')
    socket = OneMessageSocket(
        {'message': 'Chào buổi chiều naota', 'brain': 'brain', 'session_id': SESSION_ID}
    )
    for target, attribute, replacement in _stubs_around_codex(runtime, store):
        monkeypatch.setattr(target, attribute, replacement)

    async def turn_then_wait():
        await main.websocket_endpoint(socket)
        # The job lives on after the socket closes; give it time to finish.
        for _ in range(60):
            if runtime.get_job(SESSION_ID) is None:
                return
            await asyncio.sleep(0.02)

    asyncio.run(turn_then_wait())
    return socket, store


def _is_reconnect_status(packet):
    text = packet.get('content') or ''
    return packet.get('type') == 'status' and 'kết nối lại' in text and '2/5' in text


def check_codex_turn(monkeypatch, tmp_path):
    socket, store = run_one_turn(monkeypatch, tmp_path)
    packets = socket.received

    def of_type(kind):
        return [packet for packet in packets if packet.get('type') == kind]

    errors = of_type('error')
    record('the Codex turn runs to the end with no error packet', not errors)
    if errors:
        print('     -> ' + str(errors[0].get('content'))[:200])

    responses = of_type('response')
    record("a 'response' packet comes back", len(responses) == 1)
    if responses:
        reply = responses[0]
        record('the response carries the right answer', reply.get('content') == ANSWER)
        record('the response names the codex engine', reply.get('engine') == 'codex')
        # 1234 is the fake final's tokens_in, which only arrives if the `_ctx_in += ...` line
        # ran: the very line that used to raise UnboundLocalError.
        record('the input token counter adds up (ctx_in = 1234)', reply.get('ctx_in') == 1234)
        record('the turn records which path it took', bool(reply.get('ctx_path')))

    # The answer has to be STORED. _persist_turn runs AFTER the old crash point, so the bug
    # wiped the turn from history even though the text had appeared on screen.
    stored = store.get_messages(SESSION_ID)
    record(
        'the turn is saved with both question and answer',
        [message['role'] for message in stored] == ['user', 'assistant'],
    )
    record('the saved content is the answer', bool(stored) and stored[-1]['content'] == ANSWER)
    session = store.get_session(SESSION_ID) or {}
    record(
        'the Codex thread is stored so the next turn can resume',
        session.get('codex_thread_id') == CODEX_THREAD,
    )
    record('text streamed out before the turn closed', bool(of_type('stream')))
    record(
        "Codex's own reconnect shows up as a status line (attempt 2/5)",
        any(_is_reconnect_status(packet) for packet in packets),
    )


def test_luot_chat_codex_khong_no(monkeypatch, tmp_path):
    check_codex_turn(monkeypatch, tmp_path)
    assert not failed_labels, failed_labels


class MiniMonkeypatch:
    """The part of pytest's monkeypatch this file needs, for runs without pytest."""

    def __init__(self):
        self._saved = []

    def setattr(self, target, name, value):
        self._saved.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo(self):
        while self._saved:
            target, name, original = self._saved.pop()
            setattr(target, name, original)


if __name__ == '__main__':
    # CI starts every file as a script. Without pytest, a small monkeypatch and a temp folder
    # stand in so the turn really runs, rather than exiting 0 with nothing checked.
    patcher = MiniMonkeypatch()
    scratch = pathlib.Path(tempfile.mkdtemp(prefix='naota-codex-run-'))
    try:
        check_codex_turn(patcher, scratch)
    finally:
        patcher.undo()
    print(('\nFAILED: ' + ', '.join(failed_labels)) if failed_labels else '\nAll passed')
    sys.exit(1 if failed_labels else 0)
