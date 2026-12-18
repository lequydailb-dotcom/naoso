"""A connector starting for the first time must survive every engine asking the hub at once.

    python tests/run.py hub_cold_install_cross_provider      (no network; spawns a small Python server)

All brains reach MCP connectors through one hub, each through its own door:
  - Claude Code, Codex, Grok, Antigravity: HTTP POST /hub/mcp with a Bearer token and their own
    X-Naota-Mode (chat turns send "full", a Codex background job its own level such as "suggest");
  - API engines (OpenRouter, Anthropic API...): `mcp_hub.discover_all(mode)` in process.
Every door keeps its own tool-list cache entry, so right after a restart they all start discovery
of the same cold source through ONE pooled session. That is how an `npx -y` connector got killed
halfway through its first install (see test_mcp_cold_install_not_killed). An edit on the
Connections page (`invalidate_cache`) used to close it too.

Pinned here with the real hub handler and a real stdio process: while the source is still
starting, every engine gets a usable tool list without it and nobody kills it; once it is up,
every engine can call it; and it was spawned only once.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import glob
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_SCRATCH = Path(tempfile.mkdtemp(prefix='naota-hub-cold-'))
os.environ['NAOTA_STATE_DIR'] = str(_SCRATCH / 'state')
os.environ['NAOTA_SESSIONS_DB'] = str(_SCRATCH / 'conversations.db')
os.environ['BRAINS_DIR'] = str(_SCRATCH / 'brains')
os.environ['HOME'] = str(_SCRATCH / 'home')
for folder in ('state', 'brains/Brain Default/Naota', 'home'):
    (_SCRATCH / folder).mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Route  # noqa: E402

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

HELPER = str(Path(__file__).resolve().parent / '_slow_start_mcp_server.py')
MARKER = _SCRATCH / 'marker'
MARKER.mkdir()
failures = []


def expect(name, cond, detail=''):
    note = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


# One custom stdio connection whose server takes 8 seconds to become ready.
CONN = {
    'id': 'slowsrc',
    'connector_id': 'custom',
    'label': 'slow source',
    'slug': 'slowsrc',
    'namespace': 'slowsrc',
    'transport': 'stdio',
    'url': '',
    'command': sys.executable,
    'args': [HELPER, '--delay', '8.0', '--marker', str(MARKER)],
    'headers': {},
    'env': {},
    'internal': '',
    'secrets': {},
    'config': {},
    'perm': 'readonly',
    'deny_tools': [],
    'is_default': True,
    'enabled': True,
    'auth': None,
    'connector': {},
}
mcp_store.resolved = lambda enabled_only=True, *a, **k: [dict(CONN)]
mcp_store.list_connections = lambda *a, **k: [dict(CONN)]


async def hub_endpoint(request):
    return await mcp_hub.handle_http(request)


app = Starlette(routes=[Route('/hub/mcp', hub_endpoint, methods=['POST'])])
TOKEN = mcp_hub.hub_token()
# The headers each engine actually sends (mcp_hub config writers, aux_engine).
PROVIDERS = {
    'claude-code chat': {'X-Naota-Mode': 'full', 'X-Naota-Engine': 'claude'},
    'codex background job': {'X-Naota-Mode': 'suggest'},
    'grok / antigravity job': {'X-Naota-Mode': 'auto'},
}
API_ENGINE = 'api engine (in-process)'
INITIALIZE_PARAMS = {
    'protocolVersion': '2025-06-18',
    'capabilities': {},
    'clientInfo': {'name': 't', 'version': '1'},
}


async def rpc(client, headers, method, params=None, mid=1):
    body = {'jsonrpc': '2.0', 'id': mid, 'method': method}
    if params is not None:
        body['params'] = params
    auth = {'Authorization': f'Bearer {TOKEN}', **headers}
    response = await client.post('/hub/mcp', json=body, headers=auth)
    return response.status_code, (response.json() if response.content else None)


def text_of(res):
    """The tool result text, minus the brain note the hub appends after a blank line."""
    content = ((res or {}).get('result') or {}).get('content') or []
    joined = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
    return joined.split('\n\n(')[0]


def echo_tools(names):
    return [name for name in names if name.endswith('__echo')]


async def call_tool(client, headers, name, arguments, mid):
    _, output = await rpc(
        client, headers, 'tools/call', {'name': name, 'arguments': arguments}, mid=mid
    )
    return output


async def echo_over_http(client, headers):
    """Do what a model does: find the source's tool, directly or via the lazy search, and call it."""
    status, listing = await rpc(client, headers, 'tools/list', mid=2)
    listed = [tool['name'] for tool in ((listing or {}).get('result') or {}).get('tools', [])]
    direct = echo_tools(listed)
    if direct:
        output = await call_tool(client, headers, direct[0], {'text': 'hi'}, mid=3)
        return status, text_of(output)
    search = await call_tool(
        client, headers, 'naota_search_tools', {'query': 'echo slow source'}, mid=3
    )
    try:
        found = json.loads(text_of(search).split('\n\n(')[0]).get('tools', [])
    except ValueError:
        found = []
    lazy = echo_tools(tool.get('name', '') for tool in found)
    if not lazy:
        return status, ''
    output = await call_tool(
        client, headers, 'naota_run_tool', {'name': lazy[0], 'args': {'text': 'hi'}}, mid=4
    )
    return status, text_of(output)


async def api_engine_has_echo(mode):
    _tools, route = await mcp_hub.discover_all(mode, include_plugins=False)
    found = echo_tools(route)
    return bool(found), found


def spawns():
    """Start markers the helper server drops, oldest first (one per process)."""
    return sorted(glob.glob(str(MARKER / 'started.*')), key=os.path.getmtime)


def ready_markers():
    return glob.glob(str(MARKER / 'ready.*'))


def pid_of(path):
    return int(path.rsplit('.', 1)[1])


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # kill(0) still succeeds on a zombie
        return Path(f'/proc/{pid}/stat').read_text().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


def one_live_spawn():
    started = spawns()
    return len(started) == 1 and alive(pid_of(started[0]))


def engine_ok(name, outcome):
    if name == API_ENGINE:
        return outcome[0]
    return outcome[1] == 'echo: hi'


async def main():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://hub.test') as client:
        # -- Restart: every engine connects while the source is still downloading --
        for headers in PROVIDERS.values():
            await rpc(client, headers, 'initialize', INITIALIZE_PARAMS)
        *http_lists, api_view = await asyncio.gather(
            *(rpc(client, headers, 'tools/list', mid=2) for headers in PROVIDERS.values()),
            api_engine_has_echo('full'),
        )
        expect(
            'cold start: every HTTP engine still gets a tool list (no error, no hang)',
            all(
                status == 200 and (reply or {}).get('result') is not None
                for status, reply in http_lists
            ),
            [status for status, _ in http_lists],
        )
        expect(
            'cold start: the API engine does not see the source yet', api_view[0] is False, api_view
        )
        await asyncio.sleep(0.5)  # the pool closes sessions in the background
        expect(
            'cold start: the source process is alive after every engine gave up on it',
            one_live_spawn(),
            spawns(),
        )
        # A connection edit somewhere else while the source is still downloading (Connections
        # page, pack install) must not end that download. Closing it once its handshake is done
        # is intended (the edit may be about it) and lives in test_mcp_cold_install_not_killed.
        # getattr keeps this file runnable (and red) on a tree without the fix.
        starting = getattr(mcp_client.pool, 'is_starting_key', lambda key: False)
        # This is a precondition, not a result: the edit has to land while the source still
        # downloads. Eight seconds leave room for a slow, busy CI box; say so if even that ran out.
        expect(
            'precondition: the source is still downloading when the connection edit lands',
            not ready_markers(),
            ready_markers(),
        )
        mcp_hub.invalidate_cache()
        await asyncio.sleep(0.5)
        expect(
            'a connection edit (invalidate_cache) does not kill the downloading source',
            one_live_spawn() and starting('slowsrc'),
            spawns(),
        )
        while starting('slowsrc'):
            await asyncio.sleep(0.1)
        expect(
            'the source that survived the edit finished its download',
            len(ready_markers()) == 1,
            ready_markers(),
        )
        spawned_before = len(spawns())

        # -- Download done: each engine's cache entry expires and they ask again --
        deadline = time.time() + 30
        outcomes = {}
        while time.time() < deadline:
            mcp_hub._cache.clear()  # what the cache TTL expiring does, without closing sessions
            outcomes = {
                name: await echo_over_http(client, headers) for name, headers in PROVIDERS.items()
            }
            outcomes[API_ENGINE] = await api_engine_has_echo('auto')
            if all(engine_ok(name, outcome) for name, outcome in outcomes.items()):
                break
            await asyncio.sleep(0.3)
        for name in PROVIDERS:
            expect(
                f'{name}: calls the source once it is up',
                outcomes.get(name, (0, ''))[1] == 'echo: hi',
                outcomes.get(name),
            )
        expect(
            'api engine (in-process): sees the source once it is up',
            outcomes.get(API_ENGINE, (False,))[0] is True,
            outcomes.get(API_ENGINE),
        )
        # At most one more spawn: the restart the connection edit asked for.
        allowed = spawned_before + (1 if spawned_before == 1 else 0)
        expect(
            'all engines together started it once more at most (the restart the edit asked for)',
            len(spawns()) == allowed and len(spawns()) <= 2,
            spawns(),
        )
    await mcp_client.pool.close_all()


asyncio.run(main())
os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)

print()
if failures:
    print(f'RED {len(failures)}: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('All green.')
