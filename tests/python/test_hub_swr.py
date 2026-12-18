"""mcp_hub keeps serving a complete tool list after 60 s and refreshes it in the background.

Before this, the first chat turn after a pause opened an engine and then waited while every MCP
source was dialled again. Now a complete list no older than _CACHE_STALE_MAX is returned at once
and a single background refresh replaces it. A partial list, a changed connection store or
invalidate_cache() still follow the old rule and dial synchronously.

Run:
    python tests/run.py hub_swr
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-hub-swr-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-hub-swr-brain-'))

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

failures = []


def expect(name, cond, detail=None):
    suffix = '' if cond or detail is None else f'  -> {detail!r}'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


dials = []
source_down = {'on': False}


async def fake_discover(conns, bo_qua=None):
    """Count every dial; while a source is 'down', report it in the skip set."""
    dials.append(1)
    if source_down['on'] and bo_qua is not None:
        bo_qua.add('dead-source')
    return [], {}


mcp_client.discover_resolved = fake_discover
mcp_store.resolved = lambda enabled_only=True: []


def age_cache(seconds):
    """Pretend every cached entry was stored `seconds` earlier."""
    for entry in mcp_hub._cache.values():
        entry['ts'] -= seconds


async def discover(**options):
    return await mcp_hub.discover_all('suggest', vault_root=str(BRAIN), **options)


async def let_background_finish():
    for _ in range(50):
        await asyncio.sleep(0.01)


def reset_with_source_down():
    """Fill the cache from scratch with one source missing."""
    source_down['on'] = True
    mcp_hub.invalidate_cache()


async def main():
    await discover()
    expect('first call dials the sources', len(dials) == 1)
    await discover()
    expect('inside 60 s: cached, no dial', len(dials) == 1)

    age_cache(120)
    tools, _route = await discover()
    expect(
        'past 60 s: the stored list comes back at once, before any dial',
        len(dials) == 1 and isinstance(tools, list),
    )
    await discover()
    await let_background_finish()
    expect(
        'one background refresh, even when asked twice meanwhile',
        len(dials) == 2 and not mcp_hub._refreshing,
    )
    await discover()
    expect('the refreshed list is fresh again', len(dials) == 2)

    age_cache(mcp_hub._CACHE_STALE_MAX + 5)
    await discover()
    expect('too old to serve: dials synchronously, as before', len(dials) == 3)
    mcp_hub.invalidate_cache()
    await discover()
    expect('invalidate_cache: dials at once', len(dials) == 4)

    # Partial lists.
    reset_with_source_down()
    await discover()
    age_cache(30)
    before = len(dials)
    await discover()
    expect('a partial list keeps the short synchronous rule', len(dials) == before + 1)

    # Since 2026-11-10: a source absent on two dials in a row is treated as staying down. The
    # partial list is then answered at once and the dial goes to the background, so turns no
    # longer sit through its timeout every time.
    age_cache(30)
    before = len(dials)
    await discover()
    expect(
        'same source missing twice in a row: the partial list comes back at once',
        len(dials) == before,
    )
    await let_background_finish()
    expect(
        'and one dial runs in the background', len(dials) == before + 1 and not mcp_hub._refreshing
    )
    age_cache(mcp_hub._CACHE_STALE_THIEU_MAX + 5)
    before = len(dials)
    await discover()
    expect('a partial list too old to serve dials synchronously', len(dials) == before + 1)

    # The source comes back: the background dial stores a complete list and clears the streak.
    age_cache(30)
    source_down['on'] = False
    before = len(dials)
    await discover()
    await let_background_finish()
    states = [
        (entry.get('missing'), entry.get('missing_streak')) for entry in mcp_hub._cache.values()
    ]
    expect(
        'recovery is picked up by the background dial',
        len(dials) == before + 1 and all(not missing and streak == 0 for missing, streak in states),
        states,
    )

    reset_with_source_down()
    await discover()
    age_cache(30)
    before = len(dials)
    await discover()
    expect(
        'after a recovery the first new miss gets its synchronous second chance again',
        len(dials) == before + 1,
    )

    source_down['on'] = False
    age_cache(120)
    before = len(dials)
    await discover(force_refresh=True)
    expect('force_refresh always dials', len(dials) == before + 1)


asyncio.run(main())

# Since 2026-11-10 the module cache has a cap: keys ending in a session id never come back, and
# each entry holds a whole tool table.
BASE_TS = 1_000_000
EXTRA = 40
mcp_hub._cache.clear()
for index in range(mcp_hub._CACHE_MAX + EXTRA):
    session_key = ('full', 'v', True, False, False, '', False, '', '', False, f's{index}')
    mcp_hub._cache[session_key] = {
        'tools': [],
        'route': {},
        'ts': BASE_TS + index,
        'mtime': 0,
        'epoch': 0,
    }

real_clock = mcp_hub.time.time
mcp_hub.time.time = lambda: BASE_TS + 500
try:
    dropped = mcp_hub._prune_cache()
finally:
    mcp_hub.time.time = real_clock
expect(
    'the cache is cut back to its cap',
    len(mcp_hub._cache) == mcp_hub._CACHE_MAX and dropped == EXTRA,
    len(mcp_hub._cache),
)
expect(
    'the oldest entries are the ones dropped',
    min(entry['ts'] for entry in mcp_hub._cache.values()) == BASE_TS + EXTRA,
)
mcp_hub._cache.clear()

hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
expect('no long dashes in mcp_hub.py', not any(dash in hub_source for dash in '\u2013\u2014'))

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
