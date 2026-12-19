"""The MCP session pool answers list_tools from a live session's last answer.

    python tests/run.py mcp_tools_cache      (no network)

A /health/loop report caught `mcp_client _rpc < list_tools` six times in half an
hour, the slowest at 1.37 s. The hub keeps a separate tool list for every mode,
plugin set, bot and coding session, and each of them refreshed every 60 s by
asking every server for its full list and parsing the reply on the event loop.
`SessionPool.list_tools` now reuses the live session's previous list for
`_TOOLS_TTL` seconds.

What is checked: repeated discovery asks the server once; the health check and
the Test button still go to the server; and the cached list is thrown away when
it is too old, when the process has died, when the connection settings change,
when the session is replaced, or when the server announces that its tools
changed (exercised with a real stdio server that sends
notifications/tools/list_changed).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-toolscache-'))

import mcp_client  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def connection_row(number, **overrides):
    """A resolved connection as the hub stores it; HTTP to a closed port unless overridden."""
    row = {
        'id': f'c{number}',
        'connector_id': 'x',
        'label': f'source {number}',
        'slug': f's{number}',
        'namespace': f'ns{number}',
        'transport': 'http',
        'url': f'http://127.0.0.1:9/{number}',
        'command': '',
        'args': [],
        'headers': {},
        'env': {},
        'internal': '',
        'secrets': {},
        'config': {},
        'perm': 'full',
        'deny_tools': [],
        'is_default': False,
        'auth': None,
        'connector': {},
    }
    row.update(overrides)
    return row


def tool_names(tools):
    return [tool['name'] for tool in tools]


class CountingSession:
    """Stands in for a session and counts real tools/list requests.

    `process_up` plays the role of the child process and `tools_changed` the
    server's change notice. Every answer is numbered, so a stale reply is easy
    to spot.
    """

    def __init__(self):
        self.list_calls = 0
        self.process_up = True
        self.tools_changed = False

    def alive(self):
        return self.process_up

    async def list_tools(self):
        self.list_calls += 1
        self.tools_changed = False
        return [
            {
                'name': f'tool_v{self.list_calls}',
                'description': 'd',
                'inputSchema': {'type': 'object'},
            }
        ]

    async def call_tool(self, name, arguments):
        return 'done'

    async def close(self):
        pass


# Part 1: fake sessions ------------------------------------------------------

created_sessions = []


def create_counting_session(spec):
    session = CountingSession()
    created_sessions.append(session)
    return session


original_make = mcp_client.SessionPool._make
mcp_client.SessionPool._make = staticmethod(create_counting_session)
fake_pool = mcp_client.SessionPool()
mcp_client.pool = fake_pool


async def run_fake_session_checks():
    row = connection_row(1)
    spec = mcp_client._conn_spec(row)

    first_discovery, _ = await mcp_client.discover_resolved([row])
    second_discovery, _ = await mcp_client.discover_resolved([row])
    await fake_pool.list_tools(mcp_client._conn_spec(row))
    session = created_sessions[0]
    expect(
        'three discoveries in a row ask the server once',
        session.list_calls == 1,
        session.list_calls,
    )
    expect(
        'and every one of them gets the tools',
        tool_names(first_discovery) == ['tool_v1'] and tool_names(second_discovery) == ['tool_v1'],
        (first_discovery, second_discovery),
    )

    entry = fake_pool._sessions[spec['key']]
    entry['last'] = time.time() - 100
    await fake_pool.list_tools(spec)
    expect(
        'a cache hit counts as use of the session (the idle sweep keeps it)',
        time.time() - entry['last'] < 5,
    )

    await fake_pool.list_tools(spec, fresh=True)
    expect(
        'fresh=True (health check, Test button) reaches the server',
        session.list_calls == 2,
        session.list_calls,
    )

    entry['tools_at'] = time.time() - mcp_client._TOOLS_TTL - 1
    expired_answer = await fake_pool.list_tools(spec)
    expect(
        'an answer older than _TOOLS_TTL is asked again',
        session.list_calls == 3 and expired_answer[0]['name'] == 'tool_v3',
        (session.list_calls, expired_answer),
    )

    session.tools_changed = True
    await fake_pool.list_tools(spec)
    expect(
        'the server said its tools changed: asked again',
        session.list_calls == 4,
        session.list_calls,
    )
    await fake_pool.list_tools(spec)
    expect('then cached again', session.list_calls == 4, session.list_calls)

    session.process_up = False
    await fake_pool.list_tools(spec)
    expect(
        'a dead process is never answered from the cache',
        session.list_calls == 5,
        session.list_calls,
    )
    session.process_up = True

    # Different settings mean a different key, so a brand new session.
    moved_spec = mcp_client._conn_spec(connection_row(1, url='http://127.0.0.1:9/other'))
    await fake_pool.list_tools(moved_spec)
    expect(
        'a changed config gets a new session and a real tools/list',
        len(created_sessions) == 2 and created_sessions[1].list_calls == 1,
        (len(created_sessions), created_sessions[-1].list_calls),
    )

    fake_pool.invalidate(moved_spec['key'])
    await fake_pool.list_tools(moved_spec)
    expect(
        'after the session is replaced the new one is asked',
        len(created_sessions) == 3 and created_sessions[2].list_calls == 1,
        (len(created_sessions), created_sessions[-1].list_calls),
    )

    health_src = (ROOT / 'server' / 'connect_health.py').read_text(encoding='utf-8')
    hub_src = (ROOT / 'server' / 'mcp_hub.py').read_text(encoding='utf-8')
    expect(
        'the health check asks the server for real',
        'active.list_tools(spec, fresh=True)' in health_src,
    )
    expect(
        'the Test button asks the server for real',
        'mcp_client.pool.list_tools(spec, fresh=True)' in hub_src,
    )


asyncio.run(run_fake_session_checks())


# Part 2: a real stdio server whose tool list grows ---------------------------

# Each tools/call adds a tool and sends notifications/tools/list_changed.
GROWING_SERVER_SCRIPT = r"""
import json, sys
version = 1
for line in sys.stdin:
    msg = json.loads(line or "{}")
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": True}},
                  "serverInfo": {"name": "changing", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": f"tool_v{version}", "description": "d", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        version += 1
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}), flush=True)
        result = {"content": [{"type": "text", "text": "added a tool"}]}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
"""
server_script = Path(tempfile.mkdtemp(prefix='naota-toolscache-srv-')) / 'changing_server.py'
server_script.write_text(GROWING_SERVER_SCRIPT, encoding='utf-8')
mcp_client.SessionPool._make = original_make
stdio_pool = mcp_client.SessionPool()
mcp_client.pool = stdio_pool


async def run_stdio_checks():
    row = connection_row(
        9, transport='stdio', url='', command=sys.executable, args=[str(server_script)]
    )
    spec = mcp_client._conn_spec(row)
    try:
        first_list = await stdio_pool.list_tools(spec)
        repeat_list = await stdio_pool.list_tools(spec)
        expect(
            'stdio: the second list comes from the cache',
            repeat_list is first_list,
            (first_list, repeat_list),
        )
        await stdio_pool.call_tool(spec, 'add', {})
        grown_list = await stdio_pool.list_tools(spec)
        expect(
            'stdio: after notifications/tools/list_changed the new tool list is fetched',
            tool_names(grown_list) == ['tool_v2'],
            grown_list,
        )
        cached_list = await stdio_pool.list_tools(spec)
        expect('stdio: and that new list is cached in turn', cached_list is grown_list)
    finally:
        await stdio_pool.close_all()


asyncio.run(run_stdio_checks())

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)}: ' + '; '.join(failed_labels[:4]))
    raise SystemExit(1)
print('OK - test_mcp_tools_cache: all pass')
