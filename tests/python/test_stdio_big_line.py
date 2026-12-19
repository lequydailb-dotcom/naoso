"""A stdio MCP server is allowed to answer tools/list with a single NDJSON line over 64 KB.

    python tests/run.py stdio_big_line

No pytest, no network: the child process is a `python -c` script written inline below.

The reason: asyncio.create_subprocess_exec limits each StreamReader line to 64 KB by default.
The Google Workspace connector (workspace-mcp) returns tools/list as one JSON line of several
hundred KB (dozens of tools with long docstrings), so readline() failed with "Separator is
found, but chunk is longer than limit", a LimitOverrunError that shows up as ValueError. All the
Connect button then said was "Không kết nối được (ValueError)", with nothing to go on. This test
keeps the line limit wide enough.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see _paths.py)
import asyncio
import json
import sys

import mcp_client  # noqa: E402

failed_names = []


def check(name, passed):
    print(f"{'ok  ' if passed else 'FAIL'} {name}")
    if not passed:
        failed_names.append(name)


DESCRIPTION_SIZE = 200_000
SCHEMA = {'type': 'object'}

# The child: answers initialize normally and tools/list with one line of roughly 200 KB.
# Notifications (no id) get no reply, exactly as JSON-RPC wants.
FAKE_SERVER = f"""
import json, sys

SIZE = {DESCRIPTION_SIZE}
REPLIES = {{
    "initialize": {{"capabilities": {{}}, "protocolVersion": "2025-06-18",
                    "serverInfo": {{"name": "fake", "version": "1"}}}},
    "tools/list": {{"tools": [{{"name": "big_tool", "description": "x" * SIZE,
                                "inputSchema": {{"type": "object"}}}}]}},
}}

while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("id") is None:
        continue
    out = {{"jsonrpc": "2.0", "id": msg["id"], "result": REPLIES.get(msg.get("method"), {{}})}}
    print(json.dumps(out), flush=True)
"""

# The connection spec mcp_client expects for a local command server.
spec = dict(
    key='test-big-line',
    transport='stdio',
    command=sys.executable,
    args=['-c', FAKE_SERVER],
    env={},
    label='fake-big',
)


async def list_tools_once():
    pool = mcp_client.pool
    try:
        return await pool.list_tools(spec)
    finally:
        await pool.close_all()


# Canary: the reply line has to really exceed asyncio's 64 KB default or the test proves nothing.
sample = {'name': 'big_tool', 'description': 'x' * DESCRIPTION_SIZE, 'inputSchema': SCHEMA}
line_len = len(json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': [sample]}})) + 1
check(
    f'CANARY: dòng tools/list giả ({line_len} byte) vượt trần 64KB mặc định', line_len > 64 * 1024
)

# Any error while listing or inspecting turns into one FAIL line that names it.
try:
    tools = asyncio.run(list_tools_once())
    check('đọc được tools/list một dòng lớn (không nổ LimitOverrun/ValueError)', True)
    only = tools[0] if len(tools) == 1 else {}
    check('bóc đúng 1 tool', only.get('name') == 'big_tool')
    check(
        'mô tả tool về đủ, không mất đuôi',
        len(tools[0].get('description') or '') == DESCRIPTION_SIZE,
    )
except Exception as error:
    reason = f'{type(error).__name__}: {str(error)[:80]}'
    check(f'đọc được tools/list một dòng lớn (không nổ {reason})', False)

if not failed_names:
    print('\nOK - test_stdio_big_line: tất cả pass')
else:
    print(f'\nFAIL - test_stdio_big_line: {len(failed_names)} lỗi: {failed_names}')
    sys.exit(1)
