"""An API engine completes one coding turn end to end, in a Coding session with Full access.

    python tests/run.py vong_lap_trinh_e2e

A scripted model (in place of httpx) asks, in order, to search the code, read a range, edit one
place, run the tests through a terminal pipe, and then answers. Each call travels the REAL path:
the engine tool loop (`_cc_tool_loop`) to `mcp_client.call_route` to the hub builtin routes made
for the Coding session. That shows breakage in the joins between parts, which per-part tests miss.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os

# By default the tool loop streams from the model. Here the loop runs on the non-stream fallback
# (a fake client.post that returns JSON); streaming has its own file, test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import sys
import tempfile
from pathlib import Path

SANDBOX = tempfile.mkdtemp(prefix='naota-e2e-code-')
os.environ['NAOTA_STATE_DIR'] = SANDBOX

import coding_checkpoint  # noqa: E402
import coding_terminal  # noqa: E402
import engine  # noqa: E402
import mcp_hub  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

failures = []
SESSION = 'e2e'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


if os.name == 'nt' or not coding_terminal._git_bash():
    print('bỏ qua: cần bash (Windows CI)')
    print('OK - test_vong_lap_trinh_e2e: bỏ qua trên máy không có bash')
    sys.exit(0)

VAULT = Path(SANDBOX) / 'brain'
PROJECT = Path(SANDBOX) / 'du-an'
SOURCE_FILE = PROJECT / 'src' / 'tinh.py'
VAULT.mkdir()
SOURCE_FILE.parent.mkdir(parents=True)
# The planted bug: "cong" (add) subtracts.
SOURCE_FILE.write_text('def cong(a, b):\n    return a - b\n', encoding='utf-8')

session_ctx = CodingToolContext(
    session_id=SESSION,
    workspace_root=str(PROJECT),
    workspace_roots=(str(PROJECT),),
    permission_mode='full',
)
tools, route = mcp_hub._builtin_tools(
    'full', str(VAULT), workspace_root=[str(PROJECT)], coding_ctx_cua_phien=session_ctx
)
coding_checkpoint.luot_moi(SESSION)

# One tool call per model request, in this order, before the closing answer.
PLANNED_CALLS = (
    ('naota_search_files', {'pattern': 'def cong'}),
    ('naota_read_file', {'path': 'src/tinh.py', 'offset': 1, 'limit': 50}),
    (
        'naota_edit_file',
        {'path': 'src/tinh.py', 'old_string': 'return a - b', 'new_string': 'return a + b'},
    ),
    (
        'naota_terminal',
        {'command': "cd src && python3 -c 'import tinh; print(tinh.cong(2, 3))' | tr -d '\\n'"},
    ),
)
EXPECTED_TOOLKIT = {
    'naota_read_file',
    'naota_edit_file',
    'naota_search_files',
    'naota_terminal',
    'naota_process',
}
CLOSING_ANSWER = {'choices': [{'message': {'role': 'assistant', 'content': 'Đã sửa hàm cong.'}}]}
posted_bodies = []


def assistant_tool_call(index, name, arguments):
    call = {
        'id': f'c{index}',
        'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(arguments)},
    }
    message = {'role': 'assistant', 'content': None, 'tool_calls': [call]}
    return {'choices': [{'message': message}]}


class CannedResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = ''

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class PlannedClient:
    """httpx.AsyncClient double: each post returns the next planned tool call, then the answer."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        posted_bodies.append(json)
        step = len(posted_bodies) - 1
        if step < len(PLANNED_CALLS):
            return CannedResponse(assistant_tool_call(step, *PLANNED_CALLS[step]))
        return CannedResponse(CLOSING_ANSWER)


engine.httpx.AsyncClient = PlannedClient


async def run_coding_turn():
    messages = [{'role': 'user', 'content': 'sửa hàm cong'}]

    async def loop():
        async for event in engine._cc_tool_loop(
            'http://x', {}, 'm', messages, tools, route, {}, 'test'
        ):
            yield event

    return [event async for event in engine.chay_trong_phien_coding(loop)]


events = asyncio.run(run_coding_turn())
last_messages = posted_bodies[-1]['messages']
outputs = [item['content'] for item in last_messages if item.get('role') == 'tool']

tool_names = [event['name'] for event in events if event.get('type') == 'tool_call']
check('the model called all 4 tools', tool_names == [name for name, _ in PLANNED_CALLS])
check('the function is found in the repo', 'src/tinh.py:1:def cong' in outputs[0])
check('the read comes with line numbers', outputs[1].startswith('1|def cong'))
check(
    'exactly one spot edited, with a diff',
    outputs[2].startswith('Đã sửa') and '+    return a + b' in outputs[2],
)
check('the file on disk has changed', 'return a + b' in SOURCE_FILE.read_text())
check(
    'the terminal handled the pipe and cd, and printed the fixed result',
    outputs[3].startswith('exit=0') and '5' in outputs[3],
)
answered = any(
    event.get('type') == 'text' and 'Đã sửa' in event.get('content', '') for event in events
)
check('the turn ends with an answer', answered)
restore_points = coding_checkpoint.danh_sach(SESSION)
check('exactly one restore point for this turn', len(restore_points) == 1)
before_edit = coding_checkpoint.diff_file(SESSION, restore_points[0]['id'], 'src/tinh.py')
check(
    'the restore point holds the version from BEFORE the edit', '-    return a - b' in before_edit
)
offered = {tool['function']['name'] for tool in posted_bodies[0]['tools']}
check('the tools offered to the model include the full coding kit', offered >= EXPECTED_TOOLKIT)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_vong_lap_trinh_e2e: tất cả pass')
