"""A stdio MCP server may answer tools/list with one very long NDJSON line (over 64 KB).

    python tests/run.py stdio_big_line

Needs no pytest and no network: the child process is an inline `python -c` script.

Why: asyncio.create_subprocess_exec caps each line of its StreamReader at 64 KB by default. The
Google Workspace connector (workspace-mcp) sends tools/list as a single JSON line of a few hundred
KB (dozens of tools with long docstrings), so readline() blew up with "Separator is found, but
chunk is longer than limit", a LimitOverrunError that surfaces as ValueError. The Connect button
then only said "Không kết nối được (ValueError)", leaving nothing to go on. This test keeps the
line limit wide enough.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import os
import sys

import mcp_client

failed_names = []


def check(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        failed_names.append(name)


DESCRIPTION_SIZE = 200_000

# A stand-in MCP server: a normal initialize reply, and a tools/list reply on one ~200 KB line.
FAKE_SERVER = (
    r"""
import json
import sys

def answer(method):
    if method == "initialize":
        return {"capabilities": {}, "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "fake", "version": "1"}}
    if method == "tools/list":
        tool = {"name": "big_tool", "description": "x" * %d, "inputSchema": {"type": "object"}}
        return {"tools": [tool]}
    return {}

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    request = json.loads(raw)
    if request.get("id") is None:
        continue
    reply = {"jsonrpc": "2.0", "id": request["id"], "result": answer(request.get("method"))}
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()
"""
    % DESCRIPTION_SIZE
)

spec = {
    'key': 'test-big-line',
    'transport': 'stdio',
    'command': sys.executable,
    'args': ['-c', FAKE_SERVER],
    'env': {},
    'label': 'fake-big',
}


async def list_tools_once():
    try:
        return await mcp_client.pool.list_tools(spec)
    finally:
        await mcp_client.pool.close_all()


# Canary: the reply line really has to be longer than asyncio's 64 KB default, or the test proves nothing.
big_tool = {
    'name': 'big_tool',
    'description': 'x' * DESCRIPTION_SIZE,
    'inputSchema': {'type': 'object'},
}
reply_line = json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': [big_tool]}}) + '\n'
line_len = len(reply_line)
check(f'CANARY: dòng tools/list giả ({line_len} byte) vượt trần 64KB mặc định', line_len > 65536)

try:
    tools = asyncio.run(list_tools_once())
    check('đọc được tools/list một dòng lớn (không nổ LimitOverrun/ValueError)', True)
    check('bóc đúng 1 tool', len(tools) == 1 and tools[0].get('name') == 'big_tool')
    check(
        'mô tả tool về đủ, không mất đuôi',
        len(tools[0].get('description') or '') == DESCRIPTION_SIZE,
    )
except Exception as error:
    reason = f'{type(error).__name__}: {str(error)[:80]}'
    check(f'đọc được tools/list một dòng lớn (không nổ {reason})', False)

if failed_names:
    print(f'\nFAIL - test_stdio_big_line: {len(failed_names)} lỗi: {failed_names}')
    sys.exit(1)
print('\nOK - test_stdio_big_line: tất cả pass')
