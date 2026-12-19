"""Codex's own MCP servers (the ones in ~/.codex/config.toml) as claude_cli.py reads and adds them.

    python tests/run.py codex_native_mcp

Only pure helpers are exercised: reading `codex mcp list --json` or its older text table, and
building the argv for `mcp add`. Codex does not need to be installed and nothing is spawned.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import json
import sys

from claude_cli import (  # noqa: E402
    _codex_mcp_add_args as add_argv,
    codex_mcp_parse_list as parse_json,
    codex_mcp_parse_list_text as parse_table,
)

failures = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL "}{label}')
    if not passed:
        failures.append(label)


def names(servers):
    return [server['name'] for server in servers]


def by_name(servers, name):
    return next(server for server in servers if server['name'] == name)


# A flat list where each transport is a dict.
servers = parse_json(
    json.dumps(
        [
            {
                'name': 'github',
                'transport': {'type': 'streamable_http', 'url': 'https://api.github.com/mcp'},
            },
            {
                'name': 'docs',
                'transport': {'type': 'stdio', 'command': 'npx', 'args': ['docs-mcp', '--x']},
            },
        ]
    )
)
github, docs = servers
check('flat list: both servers come back', names(servers) == ['github', 'docs'])
check('flat list: the http server keeps its url', github['url'] == 'https://api.github.com/mcp')
check(
    'flat list: command and args of the stdio server are joined',
    docs['command'] == 'npx docs-mcp --x',
)
check(
    'flat list: the transport type is read from the dict',
    github['transport'] == 'streamable_http' and docs['transport'] == 'stdio',
)
check(
    'flat list: servers count as connected by default',
    all(server['connected'] for server in servers),
)

# A name-to-settings map, shaped like mcp_servers in config.toml.
servers = parse_json(
    json.dumps(
        {
            'mcp_servers': {
                'zalo': {'command': 'python', 'args': ['-m', 'zalo_mcp']},
                'pos': {'url': 'https://mcp.pos.vn/mcp'},
            }
        }
    )
)
check('map: both servers, named after their keys', sorted(names(servers)) == ['pos', 'zalo'])
check(
    'map: a plain url field is read too', by_name(servers, 'pos')['url'] == 'https://mcp.pos.vn/mcp'
)

# Wrapped in {"servers": [...]}, with enabled and auth states.
disabled, needs_login, normal = parse_json(
    json.dumps(
        {
            'servers': [
                {'name': 'a', 'url': 'https://a/mcp', 'enabled': False},
                {'name': 'b', 'url': 'https://b/mcp', 'auth_status': 'unauthenticated'},
                {'name': 'c', 'url': 'https://c/mcp'},
            ]
        }
    )
)
check(
    'wrapped: enabled=False shows as off and not connected',
    disabled['status'] == 'tắt' and disabled['connected'] is False,
)
check(
    'wrapped: unauthenticated asks for a sign-in and is not connected',
    'đăng nhập' in needs_login['status'] and needs_login['connected'] is False,
)
check('wrapped: an ordinary server is connected', normal['connected'] is True)

# Bad input never raises.
check('text that is not JSON gives []', parse_json('codex: error blah') == [])
check('an empty string gives []', parse_json('') == [])
check('a bare JSON number gives []', parse_json('42') == [])
only_valid = {
    'name': 'ok',
    'url': '',
    'command': '',
    'transport': '',
    'status': 'đã khai báo',
    'connected': True,
}
check(
    'junk items and items without a name are skipped',
    parse_json('[1, {"url": "https://x"}, {"name": "ok"}]') == [only_valid],
)

# Older Codex builds have no --json and print a table instead.
TABLE = """Name    Command    Args
────    ───────    ────
docs    npx        docs-mcp
zalo    python     -m zalo_mcp
"""
check(
    'table: names read, header and rule lines skipped',
    names(parse_table(TABLE)) == ['docs', 'zalo'],
)
check(
    "table: 'No MCP servers configured' gives []", parse_table('No MCP servers configured.\n') == []
)
check('table: empty text gives []', parse_table('') == [])

# Building the `mcp add` argv.
HTTP_ADD = ['mcp', 'add', 'pos', '--url', 'https://x/mcp']
check('add over http uses --url', add_argv('pos', url='https://x/mcp') == HTTP_ADD)
check(
    'bearer_env adds --bearer-token-env-var with the variable NAME, never a token',
    add_argv('pos', url='https://x/mcp', bearer_env='POS_TOKEN')
    == HTTP_ADD + ['--bearer-token-env-var', 'POS_TOKEN'],
)
check(
    "a stdio command given as a string goes after '--'",
    add_argv('d', command='npx docs-mcp --x')
    == ['mcp', 'add', 'd', '--', 'npx', 'docs-mcp', '--x'],
)
check(
    'a stdio command given as a list keeps its items',
    add_argv('d', command=['python', '-m', 'm']) == ['mcp', 'add', 'd', '--', 'python', '-m', 'm'],
)
check(
    'with both given, url wins over command',
    add_argv('d', url='https://x', command='npx y') == ['mcp', 'add', 'd', '--url', 'https://x'],
)

if failures:
    print(f'\nFAIL - test_codex_native_mcp: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_codex_native_mcp: tất cả pass')
