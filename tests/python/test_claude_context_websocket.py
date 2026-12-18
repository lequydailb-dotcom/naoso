"""After a tool-heavy Claude turn, the next dashboard turn must resume the same thread.

The turn's billed total (1.2M tokens across the tool loop) would trigger a thread rotation;
the window size of the last request (160k) is what must decide, so the thread survives.
"""

import _paths  # noqa: F401
import json
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-context-websocket-')

from starlette.testclient import TestClient  # noqa: E402
import main  # noqa: E402

THREAD_ID = 'claude-test-thread'
LOOP_TOTAL_TOKENS = 1200000
LAST_REQUEST_TOKENS = 160000

main.cfgmod.gate_active = lambda: False
main._apply_mcp = lambda *args, **kwargs: None
starting_threads = []


class FakeClaude:
    """Replaces the SDK engine and notes which thread id each turn begins with."""

    def __init__(self, **options) -> None:
        self.system_prompt = options.get('system_prompt')
        self.effort = None
        self.mcp_config = None
        self.model = None
        self.session_id = None

    def __getattr__(self, name):
        return None

    async def query(self, prompt):
        starting_threads.append(self.session_id)
        yield {'type': 'request_context', 'input_tokens': LAST_REQUEST_TOKENS}
        yield {'type': 'text', 'content': 'Hello'}
        yield {
            'type': 'final',
            'content': 'Hello',
            'cost_usd': 0,
            'session_id': THREAD_ID,
            'tokens_in': LOOP_TOTAL_TOKENS,
            'tokens_out': 3,
        }


def send_and_wait_for_done(client, session_id, text):
    local_headers = {'host': '127.0.0.1:7777', 'origin': 'http://127.0.0.1:7777'}
    with client.websocket_connect('/ws', headers=local_headers) as socket:
        socket.send_text(json.dumps({'message': text, 'brain': 'brain', 'session_id': session_id}))
        while json.loads(socket.receive_text()).get('type') != 'turn_done':
            pass


main.claude_engine = lambda **options: FakeClaude(**options)
store = main.get_store()
session_id = store.create_session(brain='brain', channel='web')
client = TestClient(main.app, base_url='http://127.0.0.1')

for question in ('First question', 'Second question'):
    send_and_wait_for_done(client, session_id, question)
    saved = store.get_session(session_id)
    assert saved['last_input_tokens'] == LOOP_TOTAL_TOKENS
    assert saved['last_context_input_tokens'] == LAST_REQUEST_TOKENS
    assert saved['last_context_provider'] == 'claude-code'

assert starting_threads == [None, THREAD_ID], starting_threads
print('PASS: tool-heavy turns keep their Claude thread')
