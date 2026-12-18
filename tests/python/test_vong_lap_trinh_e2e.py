"""One full coding turn of an API engine inside a Coding session at Full-access level.

    python tests/run.py vong_lap_trinh_e2e

A scripted model (standing in for httpx) calls, in order: search the code, read a range, edit one
spot, run the tests in a terminal with a pipe, then answer. Every call goes down the REAL path:
the engine's tool loop (`_cc_tool_loop`) -> `mcp_client.call_route` -> the hub's builtin routes
built for the Coding session. This catches breakage at the seams between parts, which tests of
each part on its own cannot see.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os

# The tool loop streams from the model by default. This file exercises the loop's logic on the
# non-stream path (a faked client.post returning JSON), which remains the fallback. The streaming
# path is covered by test_api_stream_vong.py.
os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-e2e-code-')
os.environ['NAOTA_STATE_DIR'] = _TMP

import coding_checkpoint  # noqa: E402
import coding_terminal  # noqa: E402
import engine  # noqa: E402
import mcp_hub  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

_fails = []
SESSION = 'e2e'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


if os.name == 'nt' or not coding_terminal._git_bash():
    print('bỏ qua: cần bash (Windows CI)')
    print('OK - test_vong_lap_trinh_e2e: bỏ qua trên máy không có bash')
    sys.exit(0)

VAULT = Path(_TMP) / 'brain'
WORKSPACE = Path(_TMP) / 'du-an'
TARGET = WORKSPACE / 'src' / 'tinh.py'
VAULT.mkdir()
TARGET.parent.mkdir(parents=True)
TARGET.write_text('def cong(a, b):\n    return a - b\n', encoding='utf-8')  # the bug to fix

coding_context = CodingToolContext(
    session_id=SESSION,
    workspace_root=str(WORKSPACE),
    workspace_roots=(str(WORKSPACE),),
    permission_mode='full',
)
tools, route = mcp_hub._builtin_tools(
    'full', str(VAULT), workspace_root=[str(WORKSPACE)], coding_ctx_cua_phien=coding_context
)
coding_checkpoint.luot_moi(SESSION)

# What the fake model asks for, one tool call per request, before it gives its final answer.
SCRIPTED_CALLS = [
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
]
CODING_TOOLKIT = {
    'naota_read_file',
    'naota_edit_file',
    'naota_search_files',
    'naota_terminal',
    'naota_process',
}
requests_sent = []


def tool_call_reply(index, tool_name, arguments):
    call = {
        'id': f'c{index}',
        'type': 'function',
        'function': {'name': tool_name, 'arguments': json.dumps(arguments)},
    }
    return {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [call]}}]}


FINAL_REPLY = {'choices': [{'message': {'role': 'assistant', 'content': 'Đã sửa hàm cong.'}}]}


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = ''

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class ScriptedClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        requests_sent.append(json)
        index = len(requests_sent) - 1
        if index < len(SCRIPTED_CALLS):
            return FakeResponse(tool_call_reply(index, *SCRIPTED_CALLS[index]))
        return FakeResponse(FINAL_REPLY)


engine.httpx.AsyncClient = ScriptedClient


async def run_turn():
    async def tool_loop():
        async for event in engine._cc_tool_loop(
            'http://x',
            {},
            'm',
            [{'role': 'user', 'content': 'sửa hàm cong'}],
            tools,
            route,
            {},
            'test',
        ):
            yield event

    return [event async for event in engine.chay_trong_phien_coding(tool_loop)]


events = asyncio.run(run_turn())
tool_results = [m['content'] for m in requests_sent[-1]['messages'] if m.get('role') == 'tool']

called = [event['name'] for event in events if event.get('type') == 'tool_call']
check('the model called all 4 tools', called == [name for name, _ in SCRIPTED_CALLS])
check('the function is found in the repo', 'src/tinh.py:1:def cong' in tool_results[0])
check('the read comes with line numbers', tool_results[1].startswith('1|def cong'))
check(
    'exactly one spot edited, with a diff',
    tool_results[2].startswith('Đã sửa') and '+    return a + b' in tool_results[2],
)
check('the file on disk has changed', 'return a + b' in TARGET.read_text())
check(
    'the terminal handled the pipe and cd, and printed the fixed result',
    tool_results[3].startswith('exit=0') and '5' in tool_results[3],
)
check(
    'the turn ends with an answer',
    any(e.get('type') == 'text' and 'Đã sửa' in e.get('content', '') for e in events),
)
checkpoints = coding_checkpoint.danh_sach(SESSION)
check('exactly one restore point for this turn', len(checkpoints) == 1)
check(
    'the restore point holds the version from BEFORE the edit',
    '-    return a - b'
    in coding_checkpoint.diff_file(SESSION, checkpoints[0]['id'], 'src/tinh.py'),
)
offered = {tool['function']['name'] for tool in requests_sent[0]['tools']}
check('the tools offered to the model include the full coding kit', offered >= CODING_TOOLKIT)

print()
if _fails:
    print(f'FAILED {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_vong_lap_trinh_e2e: tất cả pass')
