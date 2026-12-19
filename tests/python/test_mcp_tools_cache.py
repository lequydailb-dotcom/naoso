"""SessionPool.list_tools reuses the previous answer of a live MCP session.

Run with `python tests/run.py mcp_tools_cache`; no network.

A /health/loop report showed `mcp_client _rpc < list_tools` six times in thirty minutes, the
slowest taking 1.37 s. The hub keeps one tool list per mode, plugin set, bot and coding
session, and each was refreshed every 60 s by asking every server for its whole list and
parsing the reply on the event loop. Now the pool hands back the live session's last list for
`_TOOLS_TTL` seconds.

Checked: repeated discovery reaches the server once; the health check and the Test button
still ask the server; the cached list is dropped when it is too old, when the process died,
when the connection settings change, when the session is replaced, and when the server says
its tools changed (the last one with a real stdio server sending
notifications/tools/list_changed).
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-toolscache-'))

import mcp_client  # noqa: E402

failures = []


def expect(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def stored_connection(number, **changes):
    """A resolved connection the way the hub keeps it; HTTP to a closed port by default."""
    connection = {
        'id': f'c{number}',
        'slug': f's{number}',
        'namespace': f'ns{number}',
        'label': f'source {number}',
        'connector_id': 'x',
        'connector': {},
        'transport': 'http',
        'url': f'http://127.0.0.1:9/{number}',
        'headers': {},
        'command': '',
        'args': [],
        'env': {},
        'internal': '',
        'auth': None,
        'secrets': {},
        'config': {},
        'perm': 'full',
        'deny_tools': [],
        'is_default': False,
    }
    connection.update(changes)
    return connection


def names(tools):
    return [tool['name'] for tool in tools]


def source_text(file_name):
    return (_paths.SERVER / file_name).read_text(encoding='utf-8')


class TallySession:
    """Fake session that counts how many tools/list requests really reach it.

    `running` stands for the child process and `tools_changed` for the server's change notice.
    Each answer carries its request number, so a reused answer shows at once.
    """

    def __init__(self):
        self.requests = 0
        self.running = True
        self.tools_changed = False

    def alive(self):
        return self.running

    async def list_tools(self):
        self.requests += 1
        self.tools_changed = False
        tool = {'name': f'tool_v{self.requests}', 'description': 'd'}
        tool['inputSchema'] = {'type': 'object'}
        return [tool]

    async def call_tool(self, name, arguments):
        return 'done'

    async def close(self):
        pass


# Part 1: pool behaviour with fake sessions.

built = []


def build_tally_session(spec):
    built.append(TallySession())
    return built[-1]


real_make = mcp_client.SessionPool._make
mcp_client.SessionPool._make = staticmethod(build_tally_session)
fake_pool = mcp_client.SessionPool()
mcp_client.pool = fake_pool


async def fake_session_checks():
    connection = stored_connection(1)
    spec = mcp_client._conn_spec(connection)

    first, _ = await mcp_client.discover_resolved([connection])
    second, _ = await mcp_client.discover_resolved([connection])
    await fake_pool.list_tools(mcp_client._conn_spec(connection))
    session = built[0]
    expect(
        'three discoveries in a row ask the server once', session.requests == 1, session.requests
    )
    expect(
        'and every one of them gets the tools',
        names(first) == ['tool_v1'] and names(second) == ['tool_v1'],
        (first, second),
    )

    slot = fake_pool._sessions[spec['key']]
    slot['last'] = time.time() - 100
    await fake_pool.list_tools(spec)
    expect(
        'a cache hit counts as use of the session (the idle sweep keeps it)',
        time.time() - slot['last'] < 5,
    )

    await fake_pool.list_tools(spec, fresh=True)
    expect(
        'fresh=True (health check, Test button) reaches the server',
        session.requests == 2,
        session.requests,
    )

    slot['tools_at'] = time.time() - mcp_client._TOOLS_TTL - 1
    refreshed = await fake_pool.list_tools(spec)
    expect(
        'an answer older than _TOOLS_TTL is asked again',
        session.requests == 3 and refreshed[0]['name'] == 'tool_v3',
        (session.requests, refreshed),
    )

    session.tools_changed = True
    await fake_pool.list_tools(spec)
    expect(
        'the server said its tools changed: asked again', session.requests == 4, session.requests
    )
    await fake_pool.list_tools(spec)
    expect('then cached again', session.requests == 4, session.requests)

    session.running = False
    await fake_pool.list_tools(spec)
    expect(
        'a dead process is never answered from the cache', session.requests == 5, session.requests
    )
    session.running = True

    # Other settings give another pool key, and so a session of its own.
    other_spec = mcp_client._conn_spec(stored_connection(1, url='http://127.0.0.1:9/other'))
    await fake_pool.list_tools(other_spec)
    expect(
        'a changed config gets a new session and a real tools/list',
        len(built) == 2 and built[1].requests == 1,
        (len(built), built[-1].requests),
    )

    fake_pool.invalidate(other_spec['key'])
    await fake_pool.list_tools(other_spec)
    expect(
        'after the session is replaced the new one is asked',
        len(built) == 3 and built[2].requests == 1,
        (len(built), built[-1].requests),
    )

    expect(
        'the health check asks the server for real',
        'active.list_tools(spec, fresh=True)' in source_text('connect_health.py'),
    )
    expect(
        'the Test button asks the server for real',
        'mcp_client.pool.list_tools(spec, fresh=True)' in source_text('mcp_hub.py'),
    )


asyncio.run(fake_session_checks())


# Part 2: a real stdio server whose tool list grows.

# Every tools/call bumps the version and sends notifications/tools/list_changed before replying.
GROWING_SERVER = r"""
import json
import sys

TOOLS_CAPABILITY = {"tools": {"listChanged": True}}
version = 1


def send(message):
    message["jsonrpc"] = "2.0"
    print(json.dumps(message), flush=True)


for raw in sys.stdin:
    request = json.loads(raw or "{}")
    request_id = request.get("id")
    if request_id is None:
        continue
    method = request.get("method")
    if method == "initialize":
        info = {"name": "changing", "version": "1"}
        reply = {"protocolVersion": "2025-06-18", "capabilities": TOOLS_CAPABILITY, "serverInfo": info}
    elif method == "tools/list":
        tool = {"name": "tool_v%d" % version, "description": "d", "inputSchema": {"type": "object"}}
        reply = {"tools": [tool]}
    elif method == "tools/call":
        version += 1
        send({"method": "notifications/tools/list_changed"})
        reply = {"content": [{"type": "text", "text": "added a tool"}]}
    else:
        continue
    send({"id": request_id, "result": reply})
"""
server_path = Path(tempfile.mkdtemp(prefix='naota-toolscache-srv-')) / 'changing_server.py'
server_path.write_text(GROWING_SERVER, encoding='utf-8')
mcp_client.SessionPool._make = real_make
real_pool = mcp_client.SessionPool()
mcp_client.pool = real_pool


async def stdio_checks():
    connection = stored_connection(
        9, transport='stdio', url='', command=sys.executable, args=[str(server_path)]
    )
    spec = mcp_client._conn_spec(connection)
    try:
        listed = await real_pool.list_tools(spec)
        listed_again = await real_pool.list_tools(spec)
        expect(
            'stdio: the second list comes from the cache',
            listed_again is listed,
            (listed, listed_again),
        )
        await real_pool.call_tool(spec, 'add', {})
        after_change = await real_pool.list_tools(spec)
        expect(
            'stdio: after notifications/tools/list_changed the new tool list is fetched',
            names(after_change) == ['tool_v2'],
            after_change,
        )
        expect(
            'stdio: and that new list is cached in turn',
            await real_pool.list_tools(spec) is after_change,
        )
    finally:
        await real_pool.close_all()


asyncio.run(stdio_checks())

print()
if failures:
    print(f'FAIL {len(failures)}: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('OK - test_mcp_tools_cache: all pass')
