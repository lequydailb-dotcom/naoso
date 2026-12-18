"""An MCP that Naota adds when asked in chat has to SHOW UP on the Connections page.

    python tests/run.py them_mcp_qua_chat

The original bug: asking Naota to add an MCP left nothing on the connections page. Naota had no
tool that could write to the connection store, so its only way was `claude mcp add`, which lands
in Claude Code's own config. That is not the "Đã kết nối" area of the Connections page but the
folded "Kết nối sẵn của Claude Code và Codex" section underneath, CLOSED by default.

This file guards the bundled `naota-connect` plugin, and most of all the thing the user needs:
even when the test connection FAILS, the entry stays in the store so they can see it and learn
why it is not working. That is the opposite of `/connect/add`, which wipes the entry when
validation fails (right for a form, wrong for chat).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import mcp_store

PLUGIN_DIR = ROOT / 'system' / 'plugins' / 'naota-connect'
SIGN_IN_URL = 'https://auth.example/authorize?state=abc'

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def load_plugin():
    spec = importlib.util.spec_from_file_location('naota_connect_plugin', PLUGIN_DIR / 'plugin.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


plugin = load_plugin()

# A private store for the test, never the real mcp_servers.json. _LEGACY_STORE has to be redirected
# as well: _load() falls back to the old location (server/mcp_servers.json) when STORE does not
# exist yet, and on a dev machine that file is real.
scratch = Path(tempfile.mkdtemp(prefix='naota-mcp-test-'))
mcp_store.STORE = scratch / 'mcp_servers.json'
mcp_store._LEGACY_STORE = scratch / 'khong-co.json'
mcp_store.CONFIG = scratch / '.mcp_config.json'


def ask(**arguments):
    """Call the plugin tool the way an engine would."""
    return asyncio.run(plugin._chay(arguments, None))


def stored_count():
    return len(mcp_store.list_connections())


def stored_named(label):
    return next((c for c in mcp_store.list_connections() if c.get('label') == label), None)


def validation_result(ok, tools=0, error=''):
    async def validate(cid):
        return {'ok': ok, 'label': '', 'tools': tools, 'error': error}

    return validate


# The manifest
manifest = (PLUGIN_DIR / 'plugin.yaml').read_text(encoding='utf-8')
plugin_source = (PLUGIN_DIR / 'plugin.py').read_text(encoding='utf-8')
check('the manifest declares the naota_add_mcp tool', 'naota_add_mcp' in manifest)
check(
    'the manifest says min_mode: safe (read-only mode cannot wire a source)',
    'min_mode: safe' in manifest,
)
check(
    'the plugin has no em dash (U+2014)',
    chr(0x2014) not in manifest and chr(0x2014) not in plugin_source,
)

# Reading the headers, env and args a model types out
PARSE_CASES = (
    ('headers as a dict', {'Authorization': 'Bearer x'}, ':', {'Authorization': 'Bearer x'}),
    (
        "headers as 'Key: value' lines",
        'Authorization: Bearer abc\nX-Shop: 12',
        ':',
        {'Authorization': 'Bearer abc', 'X-Shop': '12'},
    ),
    ('headers as a JSON string', '{"X-Key":"abc"}', ':', {'X-Key': 'abc'}),
    ("env as 'KEY=value' lines", 'API_KEY=abc\nMODE=live', '=', {'API_KEY': 'abc', 'MODE': 'live'}),
)
for label, typed, separator, expected in PARSE_CASES:
    check(label, plugin._cap_key_value(typed, separator) == expected)
check(
    'args as a command line string',
    plugin._tham_so('-y @abc/mcp-server') == ['-y', '@abc/mcp-server'],
)
check('args as a list', plugin._tham_so(['-y', 'abc']) == ['-y', 'abc'])

# Unknown op or missing arguments
check('an unknown op is refused', ask(op='xoa').startswith('ERROR'))
check('a missing name is reported', ask(op='add', url='https://a.b/mcp').startswith('ERROR'))
check(
    'neither url nor command is reported',
    ask(op='add', name='Nguồn lạ chưa từng có').startswith('ERROR'),
)
check('the store is still empty after those failures', stored_count() == 0)

# A service that ALREADY exists in the connection catalog only points to its card instead of
# spawning a parallel custom entry.
reply = ask(op='add', name='Gmail')
check('Gmail (in the catalog) is not added as a custom entry', 'Kho kết nối' in reply)
check('Gmail does not create a connection without a token', stored_count() == 0)
check('op=find searches the catalog', 'Gmail' in ask(op='find', name='gmail'))

# stdio: added, but left OFF (a test dial would run a command on the server).
reply = ask(op='add', name='Máy chủ thử', command='npx -y @abc/mcp-server')
entry = stored_named('Máy chủ thử')
check('a stdio server is added to the store', entry is not None)
check(
    'the stdio entry stays OFF until the user approves',
    bool(entry) and entry.get('enabled') is False,
)
check(
    'a command typed as one string is split correctly',
    bool(entry)
    and entry.get('command') == 'npx'
    and list(entry.get('args') or []) == ['-y', '@abc/mcp-server'],
)
check('the reply points to the Connections page', 'trang Kết nối' in reply)

# http: a successful test turns it on, and the default permission is read-only.
import mcp_hub  # noqa: E402  - loaded after the store points at the scratch folder

mcp_hub.validate_connection = validation_result(True, tools=7)
reply = ask(
    op='add',
    name='Context7',
    url='https://mcp.context7.com/mcp',
    headers='Authorization: Bearer abc',
)
entry = stored_named('Context7')
check('a network MCP can be wired from chat', entry is not None)
check('a successful test leaves it ON', bool(entry) and entry.get('enabled') is True)
check(
    'the default permission is read-only (Naota never raises it on its own)',
    bool(entry) and entry.get('perm') == 'readonly',
)
check(
    'the auth header is stored', bool(entry) and 'Authorization' in (entry.get('header_keys') or [])
)
check('the reply reports how many tools were found', '7 tool' in reply)

# THE KEY POINT: a FAILED test still leaves the entry in the store for the user to see.
mcp_hub.validate_connection = validation_result(False, error='Không kết nối được (ConnectError)')
count_before = stored_count()
reply = ask(op='add', name='Nguồn hỏng', url='https://khong-ton-tai.example/mcp')
entry = stored_named('Nguồn hỏng')
check('a failing connection is kept in the store (not wiped like the web form)', entry is not None)
check('the store grows by exactly one', stored_count() == count_before + 1)
check('the failing entry is OFF', bool(entry) and entry.get('enabled') is False)
check('the reply quotes the error verbatim', 'ConnectError' in reply)

# Asking again does not create a copy.
mcp_hub.validate_connection = validation_result(True, tools=7)
count_before = stored_count()
reply = ask(op='add', name='Context7 lần hai', url='https://mcp.context7.com/mcp/')
check('a duplicate URL is not added again', stored_count() == count_before)
check('the reply says it already exists', 'Đã có sẵn' in reply)
count_before = stored_count()
ask(op='add', name='stdio lần hai', command='npx', args='-y @abc/mcp-server')
check('a duplicate stdio command is not added again', stored_count() == count_before)

# The permission only goes up when passed explicitly.
ask(op='add', name='Nguồn full quyền', url='https://x.example/mcp', perm='full')
entry = stored_named('Nguồn full quyền')
check('an explicit perm is respected', bool(entry) and entry.get('perm') == 'full')

# A 401 from a server that speaks OAuth: chat hands back the sign-in link, no dead end.
import connect_health  # noqa: E402
import mcp_probe  # noqa: E402
import oauth_mcp  # noqa: E402
import routes.domain as domain_routes  # noqa: E402

real_probe = mcp_probe.probe_mcp
probe_kind = {'kind': 'oauth'}
sign_in_started = {}


async def fake_probe(url, key=''):
    return {'ok': True, 'kind': probe_kind['kind'], 'name': '', 'status': 401, 'error': ''}


def fake_sign_in(url, paste=False):
    async def begin(cid, redirect_uri, after=None):
        sign_in_started.update(cid=cid, redirect=redirect_uri, after=after)
        answer = {'ok': True, 'url': url}
        if paste:
            answer['paste'] = True
        return answer

    return begin


async def no_health_check(cid):
    return {}


mcp_hub.validate_connection = validation_result(False, error='HTTP 401 Unauthorized')
mcp_probe.probe_mcp = fake_probe
oauth_mcp.begin_custom_sign_in = fake_sign_in(SIGN_IN_URL)
connect_health.check_by_id = no_health_check
domain_routes.public_base_url = lambda: 'https://naota.example'

reply = ask(op='add', name='Ví OAuth', url='https://wallet.example/mcp')
entry = stored_named('Ví OAuth')
check(
    '401 + OAuth: still saved, kept OFF until sign-in',
    bool(entry) and entry.get('enabled') is False,
)
check('401 + OAuth: reply carries the sign-in link', SIGN_IN_URL in reply)
check(
    '401 + OAuth: callback goes to the public address',
    sign_in_started.get('redirect') == 'https://naota.example/connect/oauth/callback',
)
check(
    '401 + OAuth: callback is told to switch it on',
    (sign_in_started.get('after') or {}).get('enable') is True,
)
check('401 + OAuth: reply names the permission level', 'readonly' in reply)

probe_kind['kind'] = 'key'
reply = ask(op='add', name='Nguồn đòi key', url='https://key.example/mcp')
check('401 without OAuth: asks for an API key', 'API key' in reply and 'Bearer' in reply)

probe_kind['kind'] = 'oauth'
sign_in_started.clear()
reply = ask(
    op='add',
    name='Nguồn có key sai',
    url='https://badkey.example/mcp',
    headers='Authorization: Bearer x',
)
check(
    '401 with a key already given: no sign-in link, generic error',
    not sign_in_started and '401' in reply,
)

# #2289: a server that only redirects back to 127.0.0.1 needs the paste box on the card; a link
# in chat would end on a dead page.
oauth_mcp.begin_custom_sign_in = fake_sign_in(
    'https://auth.example/authorize?state=loop', paste=True
)
reply = ask(op='add', name='Loopback only', url='https://loop.example/mcp')
check(
    "loopback-only sign-in: no link in chat, points to the card's Sign in and the paste box",
    'authorize' not in reply and 'Sign in' in reply and 'paste' in reply,
)
oauth_mcp.begin_custom_sign_in = fake_sign_in(SIGN_IN_URL)
sign_in_started.clear()

domain_routes.public_base_url = lambda: ''
reply = ask(op='add', name='Không tên miền', url='https://nodomain.example/mcp')
check(
    "no public address: points to the card's Sign in button",
    'nút Đăng nhập' in reply and 'authorize' not in reply,
)
check('no public address: no link started', not sign_in_started)

# Probe helpers
check('bearer_value adds the prefix', mcp_probe.bearer_value('abc') == 'Bearer abc')
check(
    'bearer_value keeps a pasted prefix once',
    mcp_probe.bearer_value(' bearer  abc ') == 'Bearer abc',
)
check('bearer_value empty stays empty', mcp_probe.bearer_value('') == '')
check(
    'name_from_url strips mcp.',
    mcp_probe.name_from_url('https://mcp.context7.com/mcp') == 'context7.com',
)
check(
    'name_from_url keeps a bare domain', mcp_probe.name_from_url('https://api.com/x') == 'api.com'
)
check('probe refuses a non-http link', asyncio.run(real_probe('ftp://x')).get('ok') is False)

# The system prompt rule: engines must use this tool instead of claude mcp add.
prompt_rules = (SERVER / 'channel_context.py').read_text(encoding='utf-8')
check('the system prompt asks for naota_add_mcp', 'naota_add_mcp' in prompt_rules)
check('the system prompt forbids claude mcp add', 'claude mcp add' in prompt_rules)

# The store is written as a v2 JSON file.
saved = json.loads(mcp_store.STORE.read_text(encoding='utf-8'))
check(
    'the store file uses the v2 format',
    saved.get('version') == 2 and isinstance(saved.get('connections'), list),
)

print()
if failures:
    print(f'{len(failures)} lỗi: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả OK')
