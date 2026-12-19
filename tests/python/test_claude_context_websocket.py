"""A Claude turn that used many tools must not stop the next dashboard turn resuming its thread.

Counted over the whole tool loop the turn was billed 1.2M tokens, which would rotate the thread.
What has to decide is the size of the last request's window (160k), so the thread is kept.
"""

import _paths  # noqa: F401
import json
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-context-websocket-')

from starlette.testclient import TestClient  # noqa: E402
import main  # noqa: E402

CLAUDE_THREAD = 'claude-test-thread'
BILLED_ACROSS_LOOP = 1200000
LAST_WINDOW = 160000
LOCAL = {'host': '127.0.0.1:7777', 'origin': 'http://127.0.0.1:7777'}


def no_access_gate():
    return False


def skip_mcp_setup(*_args, **_kwargs):
    return None


main.cfgmod.gate_active = no_access_gate
main._apply_mcp = skip_mcp_setup
resumed_from = []


class EngineStandIn:
    """Takes the SDK engine's place and records the thread id each turn starts from."""

    def __init__(self, **options) -> None:
        self.system_prompt = options.get('system_prompt')
        self.session_id = self.model = self.mcp_config = self.effort = None

    def __getattr__(self, _name):
        return None

    async def query(self, _prompt):
        resumed_from.append(self.session_id)
        yield {'type': 'request_context', 'input_tokens': LAST_WINDOW}
        yield {'type': 'text', 'content': 'Hello'}
        final = {'type': 'final', 'content': 'Hello', 'cost_usd': 0, 'session_id': CLAUDE_THREAD}
        final.update(tokens_in=BILLED_ACROSS_LOOP, tokens_out=3)
        yield final


def run_turn(http, chat_id, text):
    """Send one dashboard message over the socket and read until the turn is finished."""
    payload = json.dumps({'message': text, 'brain': 'brain', 'session_id': chat_id})
    with http.websocket_connect('/ws', headers=LOCAL) as ws:
        ws.send_text(payload)
        done = False
        while not done:
            done = json.loads(ws.receive_text()).get('type') == 'turn_done'


main.claude_engine = lambda **options: EngineStandIn(**options)
sessions = main.get_store()
chat_id = sessions.create_session(brain='brain', channel='web')
http = TestClient(main.app, base_url='http://127.0.0.1')

for text in ('First question', 'Second question'):
    run_turn(http, chat_id, text)
    row = sessions.get_session(chat_id)
    assert row['last_input_tokens'] == BILLED_ACROSS_LOOP
    assert row['last_context_input_tokens'] == LAST_WINDOW
    assert row['last_context_provider'] == 'claude-code'

assert resumed_from == [None, CLAUDE_THREAD], resumed_from
print('PASS: tool-heavy turns keep their Claude thread')
