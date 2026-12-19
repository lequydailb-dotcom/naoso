"""Third-party MCPs run their official release (a project rule), plus the permission fixes
that applying the rule brought to light.

Run with `python tests/run.py mcp_official_release` (offline).

Guarded here:

1. Each built-in connector started with npx or uvx gets its MCP from npm or PyPI and ends the
   package with `@latest`. A bare name will not do: npx and uvx keep using whatever version a
   machine cached first, so two machines would run two versions for good. The single exception
   has to explain itself in `ngoai_le_ban_chinh_thuc`: Zalo no longer follows upstream; Naota
   is moving to its own CLI and only zca-js keeps following official releases. Until then it
   runs the untouched zalo-agent-cli 1.6.2, whose formats Naota reads directly, so its three
   pins (catalog, zalo_cli.py, zalo_login.py) must agree. naota-store/tools/ban_chinh_thuc.py
   applies the same rule to the store.
2. workspace-mcp 2.x brought `run_script_function` (runs Apps Script) and `import_to_google_*`.
   Neither name hints at writing, so classify() used to file both under READ.
3. `call_rules` without `items` covers a single-action gateway such as Hostinger 2.x `execute`,
   which names its one sub-action at the top level of the arguments. Until now every such call
   failed closed to danger, so a read-only connection could not even list its domains.
4. Connections made before a command change move to the new command (`lenh_cu`).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-official-release-'))

import mcp_catalog  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_login  # noqa: E402

failures = []


def check(name, cond, extra=None):
    note = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


# Options that consume the following word, and the option that names the package outright.
FLAGS_TAKING_A_VALUE = {
    'npx': {'-p', '--package'},
    'uvx': {'--with', '--python', '-p', '--index-url'},
}
PACKAGE_FLAG = {'npx': {'-p', '--package'}, 'uvx': {'--from'}}
CATALOG = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
GOOGLE_ADS_FIELDS = {'client_id': 'x', 'client_secret': 'y', 'developer_token': 'D'}


def package_of(command, args):
    """The package npx or uvx will fetch, parsed the way the store's ban_chinh_thuc.py does."""
    words = [str(word) for word in args or []]
    position = 0
    while position < len(words):
        word = words[position]
        if word in PACKAGE_FLAG[command]:
            return words[position + 1] if position + 1 < len(words) else ''
        if word in FLAGS_TAKING_A_VALUE[command]:
            position += 2
        elif word.startswith('-'):
            position += 1
        else:
            return word
    return ''


def is_remote_code(package):
    lowered = package.lower()
    return (
        lowered.startswith(('git+', 'http:', 'https:', 'file:', '.', '/'))
        or 'github.com' in lowered
    )


def catalog_entry(connector_id):
    return next(entry for entry in CATALOG['connectors'] if entry['id'] == connector_id)


def official_latest_release():
    launched = [
        entry
        for entry in CATALOG['connectors']
        if str(entry.get('command') or '') in ('npx', 'uvx')
    ]
    check('catalog still has npx/uvx connectors to check', len(launched) >= 5, len(launched))
    for entry in launched:
        cid = entry['id']
        package = package_of(entry['command'], entry.get('args'))
        if str(entry.get('ngoai_le_ban_chinh_thuc') or '').strip():
            check(
                f'{cid}: pinned on purpose and says why', len(entry['ngoai_le_ban_chinh_thuc']) > 40
            )
            continue
        check(f'{cid}: package found in the command', bool(package), entry.get('args'))
        check(f'{cid}: official release, not GitHub code ({package})', not is_remote_code(package))
        check(f'{cid}: follows the latest release ({package})', package.lower().endswith('@latest'))

    zalo = catalog_entry('zalo')
    zalo_package = package_of('npx', zalo['args'])
    check(
        'Zalo is the documented exception and says it no longer follows upstream',
        'KHÔNG đi theo bản gốc' in str(zalo.get('ngoai_le_ban_chinh_thuc') or ''),
    )
    check(
        'Zalo MCP, zalo_cli and zalo_login pin the SAME CLI version',
        zalo_package == zalo_cli.CLI_PACKAGE == zalo_login._CLI_PACKAGE,
        (zalo_package, zalo_cli.CLI_PACKAGE, zalo_login._CLI_PACKAGE),
    )

    google_ads = mcp_catalog.get('google-ads')
    check(
        'Google Ads runs the PyPI release, not GitHub main',
        google_ads.get('args') == ['google-ads-mcp@latest'],
    )
    check('Google Ads guide no longer asks for Git', 'Git ' not in google_ads['auth']['guide'])


def workspace_2x_tools():
    workspace = mcp_catalog.get('google-workspace')

    def kind(tool):
        return mcp_catalog.classify(workspace, tool)

    check(
        'run_script_function (runs Apps Script) is danger', kind('run_script_function') == 'danger'
    )
    for tool in ('import_to_google_doc', 'import_to_google_sheets', 'import_to_google_slides'):
        check(f'{tool} is write', kind(tool) == 'write', kind(tool))
    check('generate_trigger_code only returns code: read', kind('generate_trigger_code') == 'read')
    check(
        'existing classes unchanged: send_gmail_message danger, get_doc_content read',
        kind('send_gmail_message') == 'danger' and kind('get_doc_content') == 'read',
    )
    allowed, _ = mcp_catalog.allowed(
        workspace, 'safe', 'full', 'run_script_function', {'function_name': 'f'}
    )
    check('Draft level (the Workspace default) can no longer run Apps Script', allowed is False)


def single_action_gateway():
    rule = {
        'key': 'operation',
        'else': 'danger',
        'read_values': ['domains_portfolio_list', 'vps_virtual-machines_list'],
    }
    gateway = {
        'id': 'gw',
        'tool_meta': {'read': ['search']},
        'call_rules': {'execute': dict(rule), 'multi-execute': {'items': 'steps', **rule}},
    }

    def kind(tool, *args):
        return mcp_catalog.classify(gateway, tool, *args)

    def steps(*operations):
        return {'steps': [{'operation': operation} for operation in operations]}

    check(
        'single action, listed read operation: read',
        kind('execute', {'operation': 'domains_portfolio_list', 'params': {}}) == 'read',
    )
    check(
        'single action, unlisted operation: danger',
        kind('execute', {'operation': 'domains_portfolio_purchase'}) == 'danger',
    )
    check(
        'single action, no operation at all: danger (fail-closed)', kind('execute', {}) == 'danger'
    )
    check(
        'single action, read value is matched whole, not by prefix',
        kind('execute', {'operation': 'domains_portfolio_list_and_delete'}) == 'danger',
    )
    check(
        'listing time (no args): gateway shown so it can be listed',
        kind('execute') == 'read' and kind('multi-execute') == 'read',
    )
    check(
        'list gateway: all reads -> read',
        kind('multi-execute', steps('domains_portfolio_list', 'vps_virtual-machines_list'))
        == 'read',
    )
    check(
        'list gateway: one write among reads -> danger',
        kind('multi-execute', steps('domains_portfolio_list', 'dns_zone_update')) == 'danger',
    )
    check(
        'list gateway: steps missing or not a list -> danger',
        kind('multi-execute', {}) == 'danger' and kind('multi-execute', {'steps': 'x'}) == 'danger',
    )
    allowed, _ = mcp_catalog.allowed(
        gateway, 'readonly', 'full', 'execute', {'operation': 'domains_portfolio_list'}
    )
    check('read-only connection can run a read operation through the gateway', allowed is True)
    allowed, _ = mcp_catalog.allowed(
        gateway, 'safe', 'full', 'execute', {'operation': 'domains_portfolio_purchase'}
    )
    check('Draft level cannot run an unlisted operation through the gateway', allowed is False)


def existing_connections_move():
    # A connection stores its command when it is made. Without `lenh_cu` an existing Google Ads
    # connection would run GitHub main forever and the rule would only reach new connections.
    import mcp_store

    def resolved(connection_id):
        return next(
            item for item in mcp_store.resolved(enabled_only=False) if item['id'] == connection_id
        )

    def add_google_ads(label, **command):
        connection_id, _ = mcp_store.add_connection(
            'google-ads', {'label': label, **command, 'fields': GOOGLE_ADS_FIELDS}
        )
        return connection_id

    github_args = [
        '--from',
        'git+https://github.com/googleads/google-ads-mcp.git',
        'google-ads-mcp',
    ]
    moved = resolved(add_google_ads('old', command='uvx', args=github_args))
    check(
        'old Google Ads connection now runs the official release',
        moved['command'] == 'uvx' and moved['args'] == ['google-ads-mcp@latest'],
        (moved['command'], moved['args']),
    )
    hand_edited = ['--from', 'google-ads-mcp==0.0.3', 'google-ads-mcp']
    custom_id = add_google_ads('custom', command='uvx', args=hand_edited)
    check('a command the user changed by hand is kept', resolved(custom_id)['args'] == hand_edited)
    fresh_id = add_google_ads('new')
    check(
        'a new connection takes the catalog command',
        resolved(fresh_id)['args'] == ['google-ads-mcp@latest'],
    )
    zalo_id, _ = mcp_store.add_connection(
        'zalo',
        {'label': 'zalo-old', 'command': 'npx', 'args': ['-y', 'zalo-agent-cli', 'mcp', 'start']},
    )
    check(
        'old unpinned Zalo connection moves to the pinned command',
        resolved(zalo_id)['args'] == catalog_entry('zalo')['args'],
        resolved(zalo_id)['args'],
    )
    for entry in CATALOG['connectors']:
        for old in entry.get('lenh_cu') or []:
            check(
                f"{entry['id']}: an old command is never the current one",
                (old.get('command'), old.get('args')) != (entry.get('command'), entry.get('args')),
            )


official_latest_release()
workspace_2x_tools()
single_action_gateway()
existing_connections_move()

if failures:
    print(f'\nFAIL - test_mcp_official_release: {len(failures)} failed: {failures}')
    raise SystemExit(1)
print('\nOK - test_mcp_official_release')
