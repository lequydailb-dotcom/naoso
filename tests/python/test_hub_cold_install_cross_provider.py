"""A connector starting for the first time must survive every engine querying the hub at once.

Run with: python tests/run.py hub_cold_install_cross_provider
(no network; spawns a small Python server)

Every brain reaches MCP connectors through the same hub, by different doors:
  - Claude Code, Codex, Grok, Antigravity: HTTP POST /hub/mcp with a Bearer token, each sending
    its own X-Naota-Mode (chat turns "full", a Codex background job its own level, e.g. "suggest");
  - API engines (OpenRouter, Anthropic API...): in-process `mcp_hub.discover_all(mode)`.
Each door has its own tool-list cache entry, so right after a restart all of them trigger
discovery of the same cold source, through ONE pooled session. That is how an `npx -y` connector
got killed halfway through its first install (see test_mcp_cold_install_not_killed). An edit on
the Connections page (`invalidate_cache`) used to close it as well.

Pinned here, with the real hub handler and a real stdio process: while the source is still
starting, every engine gets a working tool list without it and nothing kills it; once it is up,
every engine can call it; and it was spawned exactly once.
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

scratch = Path(tempfile.mkdtemp(prefix='naota-hub-cold-'))
os.environ['NAOTA_STATE_DIR'] = str(scratch / 'state')
os.environ['NAOTA_SESSIONS_DB'] = str(scratch / 'conversations.db')
os.environ['BRAINS_DIR'] = str(scratch / 'brains')
os.environ['HOME'] = str(scratch / 'home')
for folder in ('state', 'brains/Brain Default/Naota', 'home'):
    (scratch / folder).mkdir(parents=True, exist_ok=True)
os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.4'

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Route  # noqa: E402

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

SLOW_SERVER = str(Path(__file__).resolve().parent / '_slow_start_mcp_server.py')
MARKERS = scratch / 'marker'
MARKERS.mkdir()
failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


CONNECTION = {
    'id': 'slowsrc',
    'connector_id': 'custom',
    'label': 'slow source',
    'slug': 'slowsrc',
    'namespace': 'slowsrc',
    'transport': 'stdio',
    'url': '',
    'command': sys.executable,
    'args': [SLOW_SERVER, '--delay', '8.0', '--marker', str(MARKERS)],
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
mcp_store.resolved = lambda enabled_only=True, *args, **kwargs: [dict(CONNECTION)]
mcp_store.list_connections = lambda *args, **kwargs: [dict(CONNECTION)]


async def hub_route(request):
    return await mcp_hub.handle_http(request)


app = Starlette(routes=[Route('/hub/mcp', hub_route, methods=['POST'])])
HUB_TOKEN = mcp_hub.hub_token()
# The headers each engine really sends (mcp_hub config writers, aux_engine).
HTTP_ENGINES = {
    'claude-code chat': {'X-Naota-Mode': 'full', 'X-Naota-Engine': 'claude'},
    'codex background job': {'X-Naota-Mode': 'suggest'},
    'grok / antigravity job': {'X-Naota-Mode': 'auto'},
}
API_ENGINE = 'api engine (in-process)'


async def rpc(client, headers, method, params=None, mid=1):
    body = {'jsonrpc': '2.0', 'id': mid, 'method': method}
    if params is not None:
        body['params'] = params
    reply = await client.post(
        '/hub/mcp', json=body, headers={'Authorization': f'Bearer {HUB_TOKEN}', **headers}
    )
    return reply.status_code, (reply.json() if reply.content else None)


def result_text(response):
    """A tool result's text, minus the brain note the hub appends after a blank line."""
    content = ((response or {}).get('result') or {}).get('content') or []
    joined = ''.join(item.get('text', '') for item in content if isinstance(item, dict))
    return joined.split('\n\n(')[0]


async def call_tool(client, headers, name, arguments, mid):
    _status, response = await rpc(
        client, headers, 'tools/call', {'name': name, 'arguments': arguments}, mid=mid
    )
    return result_text(response)


async def echo_through_hub(client, headers):
    """What a model does: find the source's tool (directly or via the lazy search) and call it."""
    status, listing = await rpc(client, headers, 'tools/list', mid=2)
    tool_names = [tool['name'] for tool in ((listing or {}).get('result') or {}).get('tools', [])]
    echo_tools = [name for name in tool_names if name.endswith('__echo')]
    if echo_tools:
        return status, await call_tool(client, headers, echo_tools[0], {'text': 'hi'}, 3)
    search_text = await call_tool(
        client, headers, 'naota_search_tools', {'query': 'echo slow source'}, 3
    )
    try:
        matches = json.loads(search_text.split('\n\n(')[0]).get('tools', [])
    except ValueError:
        matches = []
    echo_tools = [tool['name'] for tool in matches if tool.get('name', '').endswith('__echo')]
    if not echo_tools:
        return status, ''
    run_args = {'name': echo_tools[0], 'args': {'text': 'hi'}}
    return status, await call_tool(client, headers, 'naota_run_tool', run_args, 4)


async def api_engine_sees_echo(mode):
    _tools, routes = await mcp_hub.discover_all(mode, include_plugins=False)
    echo_routes = [name for name in routes if name.endswith('__echo')]
    return bool(echo_routes), echo_routes


def spawned():
    return sorted(glob.glob(str(MARKERS / 'started.*')), key=os.path.getmtime)


def ready_markers():
    return glob.glob(str(MARKERS / 'ready.*'))


def marker_pid(path):
    return int(path.rsplit('.', 1)[1])


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie still answers kill(0)
        return Path(f'/proc/{pid}/stat').read_text().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


def one_live_spawn():
    started = spawned()
    return len(started) == 1 and process_alive(marker_pid(started[0]))


def every_engine_reached_echo(results):
    for engine, outcome in results.items():
        reached = outcome[0] if engine == API_ENGINE else outcome[1] == 'echo: hi'
        if not reached:
            return False
    return True


async def scenario():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://hub.test') as client:
        # A restart: every engine connects while the source is still downloading.
        handshake = {
            'protocolVersion': '2025-06-18',
            'capabilities': {},
            'clientInfo': {'name': 't', 'version': '1'},
        }
        for headers in HTTP_ENGINES.values():
            await rpc(client, headers, 'initialize', handshake)
        *http_listings, api_view = await asyncio.gather(
            *(rpc(client, headers, 'tools/list', mid=2) for headers in HTTP_ENGINES.values()),
            api_engine_sees_echo('full'),
        )
        check(
            'cold start: every HTTP engine still gets a tool list (no error, no hang)',
            all(
                status == 200 and (body or {}).get('result') is not None
                for status, body in http_listings
            ),
            [status for status, _body in http_listings],
        )
        check(
            'cold start: the API engine does not see the source yet', api_view[0] is False, api_view
        )
        await asyncio.sleep(0.5)  # the pool closes sessions in the background
        check(
            'cold start: the source process is alive after every engine gave up on it',
            one_live_spawn(),
            spawned(),
        )
        # A connection edit elsewhere while the source is still downloading (Connections page, pack
        # install): the download must survive it. Closing it after its handshake is intended (the
        # edit may concern it) and is covered by test_mcp_cold_install_not_killed. Read through
        # getattr so this file still runs (and turns red) on a tree without the fix.
        still_starting = getattr(mcp_client.pool, 'is_starting_key', lambda key: False)
        # A precondition, not a result: the edit must land while the source is still downloading.
        # The 8 s download leaves room for a slow, busy CI box; if even that ran out, say so.
        check(
            'precondition: the source is still downloading when the connection edit lands',
            not ready_markers(),
            ready_markers(),
        )
        mcp_hub.invalidate_cache()
        await asyncio.sleep(0.5)
        check(
            'a connection edit (invalidate_cache) does not kill the downloading source',
            one_live_spawn() and still_starting('slowsrc'),
            spawned(),
        )
        while still_starting('slowsrc'):
            await asyncio.sleep(0.1)
        check(
            'the source that survived the edit finished its download',
            len(ready_markers()) == 1,
            ready_markers(),
        )
        spawns_when_up = len(spawned())

        # The download is done: each engine's own cache entry expires and it asks again.
        deadline = time.time() + 30
        results = {}
        while time.time() < deadline:
            mcp_hub._cache.clear()  # the cache TTL running out, without closing sessions
            results = {
                engine: await echo_through_hub(client, headers)
                for engine, headers in HTTP_ENGINES.items()
            }
            results[API_ENGINE] = await api_engine_sees_echo('auto')
            if every_engine_reached_echo(results):
                break
            await asyncio.sleep(0.3)
        for engine in HTTP_ENGINES:
            outcome = results.get(engine, (0, ''))
            check(
                f'{engine}: calls the source once it is up',
                outcome[1] == 'echo: hi',
                results.get(engine),
            )
        check(
            'api engine (in-process): sees the source once it is up',
            results.get(API_ENGINE, (False,))[0] is True,
            results.get(API_ENGINE),
        )
        total = len(spawned())
        allowed = spawns_when_up + (1 if spawns_when_up == 1 else 0)
        check(
            'all engines together started it once more at most (the restart the edit asked for)',
            total == allowed and total <= 2,
            spawned(),
        )
    await mcp_client.pool.close_all()


asyncio.run(scenario())
os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)

print()
if failures:
    print(f'RED {len(failures)}: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('All green.')
