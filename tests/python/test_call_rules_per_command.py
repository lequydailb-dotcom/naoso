"""`call_rules` sorts every sub-command of a multi-action tool into read, write or danger.

    python tests/run.py call_rules_per_command

Where it came from: GitHub's MCP folds create, update and delete into a single tool picked by a
`method` argument (`label_write`, `projects_write`, `discussion_comment_write`). A rule used to
know only "read" or "anything else", which left the store two poor options: file the whole tool as
danger (so creating a label needed Full access) or as write (so deleting labels ran at Draft
level). Rules now accept `write_values` and `danger_values` as well.

What is checked:
  1. Class per command; unknown and missing commands drop to `else` (fail-closed).
  2. At listing time (no args) the lightest class the rule can yield, so a tool made only of
     write commands is not offered at Read-only only to be refused on every call.
  3. The refusal names the blocked command, rules without `items` included.
  4. The hub hides such a tool at Read-only, lists it at Draft, runs create and refuses delete.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-call-rules-'))

import config  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

failures = []


def check(label, passed, extra=None):
    note = f'  [{extra}]' if not passed and extra is not None else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


CATALOG_ID = 'gh-test'
GITHUB = {
    'id': CATALOG_ID,
    'tool_meta': {'read': ['get_*', 'list_*'], 'write': ['*_write'], 'danger': ['label_write']},
    'call_rules': {
        'label_write': {
            'key': 'method',
            'write_values': ['create', 'update'],
            'danger_values': ['delete'],
            'else': 'danger',
        },
        'mixed': {
            'key': 'method',
            'read_values': ['get'],
            'write_values': ['create'],
            'danger_values': ['get_and_delete'],
            'else': 'danger',
        },
        'soft': {'key': 'action', 'read_values': ['list'], 'else': 'write'},
        'only_danger': {'key': 'op', 'else': 'danger'},
    },
}


def classify(tool, *args):
    return mcp_catalog.classify(GITHUB, tool, *args)


# ---- 1. one class per command ----
PER_COMMAND = [
    ('create -> write', 'label_write', {'method': 'create', 'name': 'bug'}, 'write'),
    ('update -> write', 'label_write', {'method': 'update'}, 'write'),
    ('delete -> danger', 'label_write', {'method': 'delete'}, 'danger'),
    ('values match case-insensitively', 'label_write', {'method': 'Create'}, 'write'),
    ('unknown command -> else (danger)', 'label_write', {'method': 'purge'}, 'danger'),
    ('missing command -> else (danger)', 'label_write', {}, 'danger'),
    (
        'a value is matched whole, not by prefix',
        'label_write',
        {'method': 'create_and_delete'},
        'danger',
    ),
    ('call_rules wins over the static danger list', 'label_write', {'method': 'create'}, 'write'),
    ('read value still read', 'mixed', {'method': 'get'}, 'read'),
    (
        'danger_values beats read tokens and write values',
        'mixed',
        {'method': 'get_and_delete'},
        'danger',
    ),
    ('else=write rule: unknown command -> write', 'soft', {'action': 'watch'}, 'write'),
]
for label, tool, args, expected in PER_COMMAND:
    check(label, classify(tool, args) == expected)

# ---- 2. listing time: the lightest class a rule can give ----
AT_LISTING = [
    ('only write/danger commands -> listed as write', 'label_write', 'write'),
    ('has a read command -> listed as read', 'mixed', 'read'),
    ('else=write -> listed as read when it has read values', 'soft', 'read'),
    ('no values, else=danger -> listed as danger', 'only_danger', 'danger'),
]
for label, tool, expected in AT_LISTING:
    check(label, classify(tool) == expected)
floor = mcp_catalog.call_rule_floor
check('floor: else=write with no values -> write', floor({'key': 'a', 'else': 'write'}) == 'write')
token_rule = {'items': 'tools', 'key': 'slug', 'read_tokens': ['LIST']}
check('floor: read_tokens count as a read command', floor(token_rule) == 'read')


# ---- 3. allowed() and the reason it gives ----
def allowed(level, mode, method):
    return mcp_catalog.allowed(GITHUB, level, mode, 'label_write', {'method': method})


passed, reason = allowed('readonly', 'full', 'create')
check('Read-only blocks create', not passed)
check('message names the command and the tool', "Lệnh create qua 'label_write'" in reason, reason)
check('Draft runs create', allowed('safe', 'full', 'create')[0])
passed, reason = allowed('safe', 'full', 'delete')
check('Draft blocks delete', not passed)
check(
    'Draft message names delete and says plain writes still run',
    'lệnh ghi thường vẫn chạy' in reason and "Lệnh delete qua 'label_write'" in reason,
    reason,
)
check('Full access runs delete', allowed('full', 'full', 'delete')[0])
check(
    'an auto-mode loop cannot delete even on a Full connection',
    not allowed('full', 'auto', 'delete')[0],
)
check('an auto-mode loop can update', allowed('full', 'auto', 'update')[0])

# ---- 4. through the hub: hidden at Read-only, listed at Draft, create runs, delete refused ----
server_calls = []


class RecordingPool:
    async def call_tool(self, spec, tool, args):
        server_calls.append((tool, args))
        return 'OK'


TOOL_NAMES = ('label_write', 'list_label')
ACCOUNT = dict(
    id='gh1',
    connector_id=CATALOG_ID,
    label='GitHub',
    slug='github',
    namespace='github',
    perm='readonly',
    transport='http',
    url='https://example.invalid/mcp',
    headers={},
    env={},
    deny_tools=[],
)


def discovery_at(perm):
    spec = {'transport': 'http', 'url': ACCOUNT['url'], 'headers': {}}
    shared = dict(namespace='github', label='GitHub', connector_id=CATALOG_ID)
    conn = dict(shared, id='gh1', perm=perm, deny_tools=[])
    schema = {'type': 'object', 'properties': {'method': {'type': 'string'}}}

    async def discover(conns, bo_qua=None):
        listing, routes = [], {}
        for name in TOOL_NAMES:
            fn = 'github__' + name
            routes[fn] = {'spec': spec, 'tool': name, 'conn': dict(conn)}
            listing.append(
                dict(
                    shared,
                    fn=fn,
                    server='github',
                    name=name,
                    description=name,
                    schema=schema,
                    conn_id='gh1',
                )
            )
        return listing, routes

    return discover


real_get = mcp_catalog.get
mcp_catalog.get = lambda cid: GITHUB if cid == CATALOG_ID else real_get(cid)
mcp_store.resolved = lambda enabled_only=True: [ACCOUNT]
mcp_client.pool = RecordingPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
config.read_settings = lambda: {'mcp': {'lazy_tools': 'off'}}


def hub_tools(perm):
    mcp_client.discover_resolved = discovery_at(perm)
    mcp_hub._cache.clear()
    return asyncio.run(mcp_hub.discover_all('full', include_plugins=False, force_refresh=True))


def call(route, method):
    args = {'method': method, 'name': 'bug'}
    return asyncio.run(mcp_client.call_route(route, 'github__label_write', args))


listed = {t['name'] for t in hub_tools('readonly')[0]}
check(
    'Read-only hides a tool with only write commands',
    not ({'github__label_write', 'label_write'} & listed),
    sorted(listed),
)
check(
    'Read-only still lists the read tool',
    any('list_label' in name for name in listed),
    sorted(listed),
)

tools, route = hub_tools('safe')
listed = {t['name'] for t in tools}
check('Draft lists the tool', any('label_write' in name for name in listed), sorted(listed))
out = call(route, 'create')
check(
    'Draft: create reaches the server',
    out == 'OK' and bool(server_calls) and server_calls[-1][1]['method'] == 'create',
    out,
)
calls_before = len(server_calls)
out = call(route, 'delete')
check(
    'Draft: delete is blocked before the server',
    out.startswith('ERROR:') and len(server_calls) == calls_before,
    out,
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL')
print('Tất cả xanh')
