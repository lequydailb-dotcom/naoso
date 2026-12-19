"""mcp_hub serves a complete tool list after its 60 s window and refreshes it in the background.

A chat turn that opened an engine after a quiet spell used to wait while every MCP source was
dialled again. Now a complete list no older than _CACHE_STALE_MAX is returned straight away and a
single background refresh replaces it. A partial list, a changed connection store or a call to
invalidate_cache() still follow the old synchronous rule.

Run with:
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

failed_checks = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  -> {detail!r}'
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


dials = []  # one entry per real dial of the sources
simulate_dead_source = {'on': False}


async def counting_discover(conns, bo_qua=None):
    dials.append(1)
    if simulate_dead_source['on'] and bo_qua is not None:
        bo_qua.add('dead-source')
    return [], {}


mcp_client.discover_resolved = counting_discover
mcp_store.resolved = lambda enabled_only=True: []


def make_older(seconds):
    for entry in mcp_hub._cache.values():
        entry['ts'] -= seconds


async def discover(**extra):
    return await mcp_hub.discover_all('suggest', vault_root=str(BRAIN), **extra)


async def let_background_run():
    for _ in range(50):
        await asyncio.sleep(0.01)


def dial_count():
    return len(dials)


async def scenario():
    await discover()
    check('the first call dials the sources', dial_count() == 1)
    await discover()
    check('within 60 s the cache answers, no dial', dial_count() == 1)

    make_older(120)
    tools, _route = await discover()
    check(
        'after 60 s the stored list is returned at once, ahead of any dial',
        dial_count() == 1 and isinstance(tools, list),
    )
    await discover()
    await let_background_run()
    check(
        'a single background refresh, even if asked twice in the meantime',
        dial_count() == 2 and not mcp_hub._refreshing,
    )
    await discover()
    check('the refreshed list counts as fresh again', dial_count() == 2)

    make_older(mcp_hub._CACHE_STALE_MAX + 5)
    await discover()
    check('too old to be served: a synchronous dial, as before', dial_count() == 3)
    mcp_hub.invalidate_cache()
    await discover()
    check('invalidate_cache: an immediate dial', dial_count() == 4)

    simulate_dead_source['on'] = True
    mcp_hub.invalidate_cache()
    await discover()
    make_older(30)
    before = dial_count()
    await discover()
    check('a partial list keeps the short synchronous rule', dial_count() == before + 1)

    # 2026-11-10: when the same source is missing on two dials in a row it is staying down. From
    # then on the partial list is answered at once and the dial moves to the background, rather
    # than every turn sitting through the timeout.
    make_older(30)
    before = dial_count()
    await discover()
    check(
        'the same source missing twice running: the partial list is returned at once',
        dial_count() == before,
    )
    await let_background_run()
    check(
        'and one dial runs in the background',
        dial_count() == before + 1 and not mcp_hub._refreshing,
    )
    make_older(mcp_hub._CACHE_STALE_THIEU_MAX + 5)
    before = dial_count()
    await discover()
    check('a partial list too old to serve gets a synchronous dial', dial_count() == before + 1)

    # The source comes back: the background dial stores a complete list and the streak resets.
    make_older(30)
    simulate_dead_source['on'] = False
    before = dial_count()
    await discover()
    await let_background_run()
    entries = list(mcp_hub._cache.values())
    check(
        'the background dial notices the recovery',
        dial_count() == before + 1
        and all(not e.get('missing') and e.get('missing_streak') == 0 for e in entries),
        [(e.get('missing'), e.get('missing_streak')) for e in entries],
    )

    simulate_dead_source['on'] = True
    mcp_hub.invalidate_cache()
    await discover()
    make_older(30)
    before = dial_count()
    await discover()
    check(
        'after a recovery the next miss gets its synchronous second chance again',
        dial_count() == before + 1,
    )

    simulate_dead_source['on'] = False
    make_older(120)
    before = dial_count()
    await discover(force_refresh=True)
    check('force_refresh always dials', dial_count() == before + 1)


asyncio.run(scenario())

# 2026-11-10: the module cache has a cap. Keys ending in a session id never come back, and each
# entry holds an entire tool table.
BASE_TS = 1_000_000
mcp_hub._cache.clear()
for index in range(mcp_hub._CACHE_MAX + 40):
    key = ('full', 'v', True, False, False, '', False, '', '', False, f's{index}')
    mcp_hub._cache[key] = {
        'tools': [],
        'route': {},
        'ts': BASE_TS + index,
        'mtime': 0,
        'epoch': 0,
    }

real_clock = mcp_hub.time.time
mcp_hub.time.time = lambda: BASE_TS + 500
try:
    removed = mcp_hub._prune_cache()
finally:
    mcp_hub.time.time = real_clock
check(
    'the cache is trimmed down to its cap',
    len(mcp_hub._cache) == mcp_hub._CACHE_MAX and removed == 40,
    len(mcp_hub._cache),
)
check(
    'the oldest entries are the ones removed',
    min(entry['ts'] for entry in mcp_hub._cache.values()) == BASE_TS + 40,
)
mcp_hub._cache.clear()

LONG_DASHES = '\u2013\u2014'
hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
check('mcp_hub.py has no long dashes', not any(dash in hub_source for dash in LONG_DASHES))

print()
print('FAIL' if failed_checks else 'PASS', f'({len(failed_checks)} failed)')
raise SystemExit(1 if failed_checks else 0)
