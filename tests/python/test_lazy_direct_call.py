"""Calling a tool by name works even when the hub's lazy tier keeps it off the visible list.

The bug (2026-11-19): with lazy mode on, `naota_team` was only reachable through
`naota_search_tools`. The prompt tells the model to use `naota_team`, so it called it directly
and the hub replied "ERROR: tool 'naota_team' không tồn tại". When asked, the model blamed having
too many tools, yet the tool had been registered all along.

Run with `python tests/run.py lazy_direct_call`; no network is used.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-lazy-direct-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402

failures = []
VAULT_DIR = tempfile.mkdtemp(prefix='naota-lazy-direct-vault-')


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def lazy_tools(**options):
    """Discover the full toolset with the lazy tier forced on, plus any extra options."""
    return asyncio.run(
        mcp_hub.discover_all(
            'full', vault_root=VAULT_DIR, force_refresh=True, force_lazy=True, **options
        )
    )


def call(route, name, arguments):
    return str(asyncio.run(mcp_client.call_route(route, name, arguments)))


owner_tools, owner_route = lazy_tools()
visible_names = {tool['fn'] for tool in owner_tools}
check(
    'with lazy on, naota_team sits behind the search tool',
    'naota_team' not in visible_names and mcp_hub._LAZY_RUN in visible_names,
)
check('with lazy on, naota_team is absent from the visible route', 'naota_team' not in owner_route)

reply = call(owner_route, 'naota_team', {'op': 'list'})
check(
    "naota_team called by name reaches the tool instead of 'không tồn tại'",
    'không tồn tại' not in reply,
    reply[:200],
)

reply = call(owner_route, 'khong_co_tool_nay', {})
check('a name that truly does not exist still errors', reply.startswith('ERROR'), reply[:200])
check(
    '...and the error steers the model to the search tool',
    mcp_hub._LAZY_SEARCH in reply,
    reply[:200],
)

reply = call(owner_route, mcp_hub._LAZY_RUN, {'name': mcp_hub._LAZY_RUN})
check(
    'naota_run_tool is not allowed to invoke itself through the fallback',
    reply.startswith('ERROR'),
    reply[:200],
)

# Customer bots never get an owner-only tool, neither by name nor via the lazy tier.
_bot_tools, bot_route = lazy_tools(for_bot=True)
reply = call(bot_route, 'naota_team', {'op': 'list'})
check(
    'a bot asking for naota_team by name is still turned away',
    reply.startswith('ERROR'),
    reply[:200],
)

# A workflow restricted by an allowlist has no lazy tier, so nothing outside the list slips in.
_workflow_tools, workflow_route = lazy_tools(tool_allowlist=['naota_read_file'])
reply = call(workflow_route, 'naota_team', {'op': 'list'})
check(
    'a workflow with an allowlist cannot reach a tool outside it',
    reply.startswith('ERROR'),
    reply[:200],
)

# The menu describes the naota group, so a model hunting for team chats knows where to search.
menu = mcp_hub._connector_menu([{'fn': 'naota_team', 'server': 'naota', 'namespace': 'naota'}])
check('the lazy menu mentions team chats under the naota group', 'nhóm chat' in menu, menu)

summary = 'ALL PASS'
if failures:
    summary = 'FAILED (%d): %s' % (len(failures), ', '.join(failures))
print(f'\n{summary}')
sys.exit(1 if failures else 0)
