"""When a Claude Code chat turn finishes without any words, Naota asks it one more time.

    python tests/run.py claude_empty_answer      (offline: a scripted Claude engine behind the real WebSocket)

What happened: an ordinary question in the dashboard chat came back as "(không có
nội dung trả về - thử lại hoặc đổi model)". Claude Code had closed the turn
normally but produced no text at all (no tool call, no error); the model now
and then stops right after thinking. Naota now sends one follow-up in the same
thread. Errors and plan limits are never retried, and a turn that did answer is
never asked again.
"""

import _paths  # noqa: F401
import json
import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-empty-answer-')

import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond, extra='') -> None:
    note = ('  [' + str(extra)[:300] + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')
store = main.get_store()
engine_calls = []
queued_turns = {'turns': []}
LOCAL_HEADERS = {'host': '127.0.0.1:7777', 'origin': 'http://127.0.0.1:7777'}


class ScriptedClaude:
    """Honours the ClaudeSDK.query contract (text, final and error events); each
    query replays the next queued turn and records what it was asked."""

    def __init__(self, **kw) -> None:
        self.system_prompt = kw.get('system_prompt')
        self.model = None
        self.session_id = None
        self.effort = None
        self.mcp_config = None

    def reset_session(self) -> None:
        self.session_id = None

    def __getattr__(self, name) -> None:
        # Any other setting main applies (fast mode, MCP, hub...) does nothing here.
        return

    async def query(self, prompt):
        engine_calls.append(
            {
                'prompt': prompt if isinstance(prompt, str) else str(prompt),
                'resume': self.session_id,
            }
        )
        events = queued_turns['turns'].pop(0) if queued_turns['turns'] else []
        for event in events:
            yield dict(event)


main.claude_engine = lambda **kw: ScriptedClaude(**kw)
main._apply_mcp = lambda *a, **k: None


def ask(text):
    """Send one message in a new chat; return (response frames, every frame)."""
    sid = store.create_session(brain='brain', channel='web')
    frames = []
    with client.websocket_connect('/ws', headers=LOCAL_HEADERS) as sock:
        sock.send_text(json.dumps({'message': text, 'brain': 'brain', 'session_id': sid}))
        began = time.time()
        while time.time() - began < 20:
            frame = json.loads(sock.receive_text())
            frames.append(frame)
            if frame.get('type') == 'turn_done':
                break
    return [frame for frame in frames if frame.get('type') == 'response'], frames


def final(text, sid='cs-1'):
    return {
        'type': 'final',
        'content': text,
        'session_id': sid,
        'tokens_in': 5,
        'tokens_out': 1,
        'cost_usd': 0,
    }


def spoken(text):
    return [{'type': 'text', 'content': text}, final(text)]


def start_scenario(*turns):
    engine_calls.clear()
    queued_turns['turns'] = list(turns)


# An empty turn followed by a real answer: one retry, in the same thread.
start_scenario([final('')], spoken('Do YouTube ạ.'))
responses, _ = ask('Là do composio hay do YouTube vậy')
check('the turn reached the (fake) Claude engine', len(engine_calls) >= 1, engine_calls)
check('an empty Claude turn is asked once more', len(engine_calls) == 2, engine_calls)
check(
    'in the same thread (resumed), with the nudge',
    len(engine_calls) == 2
    and engine_calls[1]['resume'] == 'cs-1'
    and engine_calls[1]['prompt'] == main.EMPTY_ANSWER_NUDGE,
    engine_calls[1:],
)
check(
    'the owner gets the answer, not an empty bubble',
    responses and responses[-1].get('content') == 'Do YouTube ạ.',
    responses,
)

# A turn that answered straight away is not touched.
start_scenario(spoken('Chào anh.'))
responses, _ = ask('chào')
check(
    'an answer with words: one call only',
    len(engine_calls) == 1 and responses and responses[-1].get('content') == 'Chào anh.',
    engine_calls,
)

# An engine error is already shown to the user, so no retry.
start_scenario([{'type': 'error', 'content': 'Claude lỗi gì đó'}, final('')])
responses, frames = ask('hỏi')
check(
    'an engine error: no second ask (the error is already on screen)',
    len(engine_calls) == 1,
    engine_calls,
)
check(
    'and the error reached the chat',
    any(frame.get('type') == 'error' for frame in frames),
    frames,
)

# Empty twice: only one retry, after which the old empty bubble stands.
start_scenario([final('')], [final('')], [final('x')])
responses, _ = ask('hỏi lần nữa')
check(
    'still empty: exactly one retry, then the old empty bubble',
    len(engine_calls) == 2 and responses and responses[-1].get('content') == '',
    engine_calls,
)

check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())
if fails:
    print(f'\nFAIL - test_claude_empty_answer: {len(fails)}: ' + '; '.join(fails))
    raise SystemExit(1)
print('\nOK - test_claude_empty_answer: all pass')
