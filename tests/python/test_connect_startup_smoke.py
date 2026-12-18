"""After a restart or update, Naota pings each connection once and tells the owner what broke.

    python tests/run.py connect_startup_smoke      (no network; spawns small Python servers)

Background: a connector broke during a container rebuild and nobody noticed for three and
a half days. The periodic health sweep only colours the Connections page, and nobody opens
that page right after an update.

Pinned: a single notice listing only the sources that still fail after a second try; a
source that was just slow on its first start (first download) is not reported; nothing is
sent when everything works; a source still starting shows as "starting", not as an error;
Node's MODULE_NOT_FOUND reads as a broken install that Check can repair, not as a generic
start failure.
"""

import _paths  # noqa: F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-smoke-'))
os.environ['NAOTA_STATE_DIR'] = str(_TMP / 'state')
os.environ['HOME'] = str(_TMP / 'home')
for _folder in ('state', 'home'):
    (_TMP / _folder).mkdir(parents=True, exist_ok=True)

import connect_health  # noqa: E402
import mcp_client  # noqa: E402
import mcp_store  # noqa: E402

HELPER = str(Path(__file__).resolve().parent / '_slow_start_mcp_server.py')
VERSION = '9.9.9'
MODULE_NOT_FOUND = (
    "RuntimeError: process đóng stdout (Error: Cannot find module 'ajv' | code: 'MODULE_NOT_FOUND')"
)
fails = []
notices = []


def check(name, cond, detail='') -> None:
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        fails.append(name)


def stdio_source(source_id, label, delay=0.0, command=None):
    """A stdio MCP entry backed by the slow-start helper server."""
    marker_dir = _TMP / f'm-{source_id}'
    marker_dir.mkdir(exist_ok=True)
    return {
        'args': [HELPER, '--delay', str(delay), '--marker', str(marker_dir)],
        'auth': None,
        'command': command or sys.executable,
        'config': {},
        'connector_id': 'custom',
        'deny_tools': [],
        'enabled': True,
        'env': {},
        'headers': {},
        'id': source_id,
        'label': label,
        'perm': 'readonly',
        'secrets': {},
        'transport': 'stdio',
        'url': '',
    }


def enable_only(*sources):
    mcp_store.resolved = lambda enabled_only=True, *a, **k: [dict(source) for source in sources]


async def smoke(retry_after=0.1):
    return await connect_health.startup_smoke(VERSION, retry_after=retry_after)


async def record_notice(text) -> None:
    notices.append(text)


connect_health.on_connections_down = record_notice
# A single ping window; the slow source needs longer than this on its first start.
connect_health._CHECK_TIMEOUT = 0.5


async def main() -> None:
    good = stdio_source('good', 'Good source')
    slow = stdio_source('slow', 'Slow first start', delay=1.2)
    broken = stdio_source('broken', 'Broken source', command=str(_TMP / 'no-such-binary'))

    # One healthy, one slow on its first start, one broken.
    enable_only(good, slow, broken)
    first_ping = await connect_health.check_one(dict(slow))
    check(
        "first ping of a source still starting reads as 'starting', not as an error",
        first_ping.get('kind') == 'starting' and not first_ping.get('ok'),
        first_ping,
    )
    report = await smoke(retry_after=1.5)
    check('smoke test checked every enabled source', report.get('checked') == 3, report)
    check(
        'the slow first start got a second chance and is not reported',
        [item['id'] for item in report.get('failed', [])] == ['broken'],
        report.get('failed'),
    )
    check('exactly one notice to the owner', len(notices) == 1, notices)
    notice_text = notices[0] if notices else ''
    check(
        'the notice names the broken source and the version',
        'Broken source' in notice_text
        and VERSION in notice_text
        and 'Slow first start' not in notice_text,
        notice_text,
    )
    check(
        'last_smoke() keeps the report for the Connections page',
        connect_health.last_smoke().get('failed') == report.get('failed'),
    )
    await mcp_client.pool.close_all()

    # Everything healthy: stay silent.
    notices.clear()
    enable_only(good)
    report = await smoke()
    check(
        'all sources up: no notice',
        report.get('ok') == 1 and not report.get('failed') and notices == [],
        (report, notices),
    )
    await mcp_client.pool.close_all()

    # The same failure across two restarts is announced once, not once per restart.
    notices.clear()
    enable_only(good, broken)
    await smoke()
    check('broken after a restart that was clean: reported', len(notices) == 1, notices)
    await smoke()
    check(
        'still the same broken source after the next restart: not reported again',
        len(notices) == 1,
        notices,
    )
    enable_only(good)
    await smoke()
    enable_only(good, broken)
    await smoke()
    check('fixed, then broken again: reported again', len(notices) == 2, notices)
    await mcp_client.pool.close_all()

    # Without a dedicated hook the notice falls back to the owner hook main.py wires.
    owner_notices = []

    async def record_owner_notice(text) -> None:
        owner_notices.append(text)

    connect_health.on_connections_down = None
    connect_health.on_engine_down = record_owner_notice
    enable_only(good)
    await smoke()
    enable_only(good, broken)
    await smoke()
    check(
        'without a dedicated hook the notice uses the owner hook (on_engine_down)',
        len(owner_notices) == 1 and 'Broken source' in owner_notices[0],
        owner_notices,
    )
    connect_health.on_connections_down = record_notice
    await mcp_client.pool.close_all()

    # Nobody to notify yet: the failure set must not be remembered as already told,
    # so a later restart with a notifier still reports it.
    notices.clear()
    enable_only(good)
    await smoke()  # a clean start resets the remembered state
    saved_hooks = (connect_health.on_connections_down, connect_health.on_engine_down)
    connect_health.on_connections_down = None
    connect_health.on_engine_down = None
    enable_only(good, broken)
    report = await smoke()
    check(
        'no notifier wired: the report says nothing was sent',
        report.get('notified') is False,
        report,
    )
    check(
        'and the failure set is not saved as already reported',
        connect_health._last_notified() == [],
        connect_health._last_notified(),
    )
    connect_health.on_connections_down, connect_health.on_engine_down = saved_hooks
    report = await smoke()
    check(
        'next restart with a notifier: the same failure set is reported after all',
        len(notices) == 1 and 'Broken source' in notices[0] and report.get('notified') is True,
        (notices, report.get('notified')),
    )
    check(
        'and only then is it saved as reported',
        connect_health._last_notified() == ['broken:spawn'],
        connect_health._last_notified(),
    )

    # A notice that could not be delivered is not remembered either.
    notices.clear()
    enable_only(good)
    await smoke()

    async def notifier_that_fails(text) -> None:
        raise RuntimeError('channel down')

    connect_health.on_connections_down = notifier_that_fails
    enable_only(good, broken)
    report = await smoke()
    check(
        'a notice that failed is not saved as reported',
        report.get('notified') is False and connect_health._last_notified() == [],
        (report.get('notified'), connect_health._last_notified()),
    )
    connect_health.on_connections_down = record_notice
    await mcp_client.pool.close_all()

    # Wording of the error.
    npx_source = {'command': 'npx', 'args': ['-y', 'mcp-server-gsc@latest']}
    kind, message = connect_health.classify_error(MODULE_NOT_FOUND, npx_source)
    check(
        'MODULE_NOT_FOUND on an npx connector reads as a broken install that Check repairs',
        kind == 'install' and 'Kiểm tra' in message,
        (kind, message),
    )
    check('and it has an English text for English screens', message in connect_health._EN)
    # npx_cache leaves any folder touched within QUIET_SECONDS alone, so pressing Check
    # immediately would fix nothing; the text tells the user to wait first.
    check(
        'it tells the user to wait about two minutes before Check (the npx quiet window)',
        'hai phút' in message and 'two minutes' in connect_health._EN.get(message, ''),
        message,
    )
    node_kind, _ = connect_health.classify_error(
        MODULE_NOT_FOUND, {'command': 'node', 'args': ['/srv/x.js']}
    )
    check(
        'not an npx connector: Check cannot repair it, so no such promise',
        node_kind != 'install',
        node_kind,
    )


asyncio.run(main())

print()
if fails:
    print(f'RED {len(fails)}: ' + '; '.join(fails[:4]))
    raise SystemExit(1)
print('All green.')
