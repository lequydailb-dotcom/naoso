"""After an update the MCP connections must not go missing (Pancake POS and every other cold
source).

    python tests/run.py mcp_nong_sau_update      (NO network, no process is spawned)

The bug: right after an update Naota often lost its MCP connections, POS above all. Nothing was
broken; the source was simply ABSENT from the toolbox of the chat that had just opened, and it
came back by itself a little later. The chain of causes, bottom up:

  1. An update means a new process with an EMPTY session pool. The Docker build also loses the
     npm/uv cache of the old image, so `npx -y ...` / `uvx ...` download the package again.
  2. `_warm_mcp_hub` (written for exactly this) called `discover_all` directly, i.e. the CHAT
     probe with its 20 second cap per source. That number is right for a chat turn, where
     someone is waiting, but nobody waits on the warm-up, and the cap cut off the very thing the
     warm-up exists to do.
  3. A source colder than 20 seconds fell out of the probe, and that INCOMPLETE tool list was
     cached for 60 seconds.
  4. The user clicks update and types straight away, landing right in that 60 second window.
  5. CLI engines (Claude Code, Codex, Grok) read the tool list ONCE, when the session opens, so
     the source stays missing for the WHOLE chat, long after step 3 expired.

Three fixes are locked here: the warm-up cap is far wider than the chat cap, `warm_pool` opens a
session for a source the chat probe dropped, and an INCOMPLETE probe is cached only briefly.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import time
from pathlib import Path

import mcp_client  # noqa: E402

_fails = []


def check(label, passed, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        _fails.append(label)


def resolved_connection(number, **overrides):
    """A connection as mcp_store.resolved hands it out, http by default."""
    connection = {
        'id': f'c{number}',
        'connector_id': 'x',
        'label': f'nguồn {number}',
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
    connection.update(overrides)
    return connection


def chat_probe(connections):
    """Run the chat-turn probe and return (servers that delivered tools, ids it skipped)."""
    skipped = set()
    tools, _ = asyncio.run(mcp_client.discover_resolved(connections, bo_qua=skipped))
    return {tool['server'] for tool in tools}, skipped


# == 1. Two probes, two caps, and the warm-up cap must be MUCH wider ==
for name in ('NAOTA_MCP_DISCOVER_TIMEOUT', 'NAOTA_MCP_WARM_TIMEOUT'):
    os.environ.pop(name, None)

check('the chat cap is still 20 s (the critical path is untouched)', mcp_client.tran_dial() == 20.0)
check(
    f'trần làm nóng rộng hơn hẳn ({mcp_client.tran_warm()}s > {mcp_client.tran_dial()}s)',
    mcp_client.tran_warm() >= 5 * mcp_client.tran_dial(),
    mcp_client.tran_warm(),
)
os.environ['NAOTA_MCP_WARM_TIMEOUT'] = '45'
check('NAOTA_MCP_WARM_TIMEOUT tunes it', mcp_client.tran_warm() == 45.0)
os.environ['NAOTA_MCP_WARM_TIMEOUT'] = '0'
check('0 removes the warm-up cap', mcp_client.tran_warm() is None)
os.environ.pop('NAOTA_MCP_WARM_TIMEOUT')


# == 2. A COLD source: the chat probe drops it, the warm-up must rescue it ==
# "Cold" means a package download or a service side session rebuild. Here it shrinks to 0.25 s
# and both caps shrink in proportion: chat 0.1 s (dropped), warm-up 5 s (in time). That is the
# gap Pancake POS fell into on the real VPS, only in other units.
COLD_START_S = 0.25
opened = set()  # sessions that FINISHED opening; one cut halfway is not counted, the pool drops it


async def first_open_of_c1_is_slow(spec):
    """Stand-in for `pool.list_tools`: c1 is slow the FIRST time it opens, instant after."""
    key = spec.get('key')
    if key == 'c1' and key not in opened:
        await asyncio.sleep(COLD_START_S)
    opened.add(key)  # reached only when the call completes, not when it is cut
    return [{'name': 't', 'description': 'd', 'inputSchema': {'type': 'object'}}]


real_list_tools = mcp_client.pool.list_tools
mcp_client.pool.list_tools = first_open_of_c1_is_slow
os.environ['NAOTA_MCP_DISCOVER_TIMEOUT'] = '0.1'
os.environ['NAOTA_MCP_WARM_TIMEOUT'] = '5'
try:
    connections = [resolved_connection(1), resolved_connection(2)]

    servers, skipped = chat_probe(connections)
    check(
        'chat probe: the cold source is dropped (as today, unchanged)',
        servers == {'ns2'},
        sorted(servers),
    )
    check(
        'and the caller KNOWS the list is incomplete (bo_qua holds the dropped id)',
        skipped == {'c1'},
        skipped,
    )

    warmed, still_cold = asyncio.run(mcp_client.warm_pool(connections))
    check(
        'warm-up: a session opens for the cold source TOO', sorted(warmed) == ['c1', 'c2'], warmed
    )
    check('and nothing is left cold', still_cold == [], still_cold)

    # Once the pool is warm, the SAME 0.1 s chat probe must see both sources: what the user
    # really gets is every tool on the first message after an update. The slow stand-in stays in
    # place on purpose, so what is proven is the WARM-UP, not an easier test setup.
    servers, skipped = chat_probe(connections)
    check(
        'warm pool -> the next chat turn sees EVERY source',
        servers == {'ns1', 'ns2'},
        sorted(servers),
    )
    check('and no source is dropped any more', skipped == set(), skipped)

    # A VIRTUAL connector (no url, no command) is not a dropped source: it never had a session
    # to open. Counting it would keep the short cache on for good on every machine with Meta Ads.
    virtual = resolved_connection(
        9, url='', command='', auth='oauth', connector_id='meta-ads-graph'
    )
    _, skipped = chat_probe([virtual])
    check('a virtual connector is NOT counted as dropped', skipped == set(), skipped)
    warm_result = asyncio.run(mcp_client.warm_pool([virtual]))
    check(
        'nor counted as cold during the warm-up',
        warm_result == ([], []),
        warm_result,
    )
finally:
    mcp_client.pool.list_tools = real_list_tools
    os.environ.pop('NAOTA_MCP_DISCOVER_TIMEOUT', None)
    os.environ.pop('NAOTA_MCP_WARM_TIMEOUT', None)


# == 3. An INCOMPLETE probe is cached only BRIEFLY ==
import mcp_hub  # noqa: E402

check('cache bản đủ vẫn 60s', mcp_hub._CACHE_TTL == 60)
check(
    f'cache bản thiếu ngắn hơn nhiều ({mcp_hub._CACHE_TTL_THIEU}s)',
    0 < mcp_hub._CACHE_TTL_THIEU <= mcp_hub._CACHE_TTL / 4,
    mcp_hub._CACHE_TTL_THIEU,
)

probe_drops_a_source = {'on': True}


async def fake_discover(conns, bo_qua=None):
    if probe_drops_a_source['on'] and bo_qua is not None:
        bo_qua.add('c1')
    return [], {}


def fresh_cache_ttls():
    mcp_hub._cache.clear()
    asyncio.run(mcp_hub.discover_all('full'))
    return [entry.get('ttl') for entry in mcp_hub._cache.values()]


real_discover, real_resolved = mcp_client.discover_resolved, mcp_hub.mcp_store.resolved
mcp_client.discover_resolved = fake_discover
mcp_hub.mcp_store.resolved = lambda enabled_only=True: []
try:
    ttls = fresh_cache_ttls()
    check(
        'incomplete probe -> short cache',
        ttls and all(ttl == mcp_hub._CACHE_TTL_THIEU for ttl in ttls),
        ttls,
    )

    probe_drops_a_source['on'] = False
    ttls = fresh_cache_ttls()
    check(
        'complete probe -> the usual 60 s cache',
        ttls and all(ttl == mcp_hub._CACHE_TTL for ttl in ttls),
        ttls,
    )

    # The short cache must REALLY expire early: move its timestamp just past the short limit,
    # call again, and the probe must run once more.
    probe_drops_a_source['on'] = True
    fresh_cache_ttls()
    probe_runs = {'n': 0}

    async def counting_discover(conns, bo_qua=None):
        probe_runs['n'] += 1
        return [], {}

    mcp_client.discover_resolved = counting_discover
    for entry in mcp_hub._cache.values():
        entry['ts'] = time.time() - (mcp_hub._CACHE_TTL_THIEU + 1)
    asyncio.run(mcp_hub.discover_all('full'))
    check(
        'the incomplete list expires after a few seconds -> probe again (no 60 s wait)',
        probe_runs['n'] == 1,
        probe_runs['n'],
    )
finally:
    mcp_client.discover_resolved = real_discover
    mcp_hub.mcp_store.resolved = real_resolved
    mcp_hub._cache.clear()


# == 4. Source CANARY: the startup warm-up must go through warm_pool ==
main_source = Path(SERVER, 'main.py').read_text(encoding='utf-8')
warm_body = main_source.split('async def _warm_mcp_hub', 1)[1].split('\n@app.on_event', 1)[0]
check('CANARY: _warm_mcp_hub warms the pool before probing', 'mcp_client.warm_pool(' in warm_body)
check(
    'CANARY: and refreshes the cache once warm (force_refresh)',
    'discover_all("full", force_refresh=True)' in warm_body,
)
check('CANARY: sources still cold get another warm-up later', 'for pause in (20, 60)' in warm_body)

print()
if _fails:
    print(f'FAIL {len(_fails)}: ' + '; '.join(_fails))
    raise SystemExit(1)
print('TẤT CẢ PASS')
