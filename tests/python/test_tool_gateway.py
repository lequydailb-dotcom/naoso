"""Tools that sit behind a gateway (Composio, or a Composio/Gmail connector on the Claude account)
can still be found.

    python tests/run.py tool_gateway      (no network)

Reported by the owner on 2026-11-23. Composio exposes only a few meta tools
(COMPOSIO_SEARCH_TOOLS, COMPOSIO_MULTI_EXECUTE_TOOL); the hundreds of app tools behind them
(GMAIL_SEND_EMAIL, NOTION_CREATE_PAGE...) never show up in Naota's list. naota_search_tools ranked
only what it saw, so "gmail" turned into Resend, "gửi tin slack" into Zalo, and the model claimed
the app was missing. A claude.ai account connector matched only on its exact name, so "đọc email
mới nhất" never reached the Gmail connector and an account "Composio" never matched "notion".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-toolgateway-'))
# The Codex hub profile lands in ~/.codex, so point HOME somewhere disposable.
os.environ['HOME'] = tempfile.mkdtemp(prefix='naota-toolgateway-home-')

import tool_finder  # noqa: E402
import mcp_hub  # noqa: E402

failed = []


def check(label, passed, info=None):
    note = '' if passed or info is None else f'  [{info}]'
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed.append(label)


# Composio's real search tool description, trimmed, including the list of connected apps.
COMPOSIO_SEARCH_DESC = (
    'Tool Server Info: Composio connects 500+ apps\u2014Slack, GitHub, Notion, Google Workspace '
    '(Gmail, Sheets, Drive, Calendar), Microsoft (Outlook, Teams), X/Twitter, Figma, and '
    'more\u2014for seamless cross-app automation.\n  Use this tool to discover relevant tools plus '
    'the recommended plan.\n- User has manually connected the apps: ahrefs_mcp, facebook, gmail, '
    'google_analytics, googlecalendar, googledrive, googlesheets, pinterest. Prefer these apps '
    'when intent is unclear.\nSplitting guidelines (Important):\n  1. Atomic queries: 1 query = 1 '
    'tool call.'
)

DIRECT_SOURCES = [
    (
        'pos-demo',
        'Demo Shop',
        'pos',
        'pos_list_orders',
        'List orders of the shop, filter by status and created date.',
    ),
    (
        'pos-demo',
        'Demo Shop',
        'pos',
        'pos_statistic_revenue',
        'Revenue statistics: total sales and order count per day.',
    ),
    (
        'zalo-owner',
        'Shop Owner',
        'zalo',
        'zalo_send_message',
        'Send a text message to a Zalo user or group thread.',
    ),
    (
        'zalo-owner',
        'Shop Owner',
        'zalo',
        'zalo_get_history',
        'Get the message history of a Zalo thread.',
    ),
    ('resend', 'Resend', 'resend', 'send-email', 'Send an email with Resend.'),
    ('resend', 'Resend', 'resend', 'list-emails', 'List sent emails.'),
]
COMPOSIO_TOOLS = [
    ('COMPOSIO_SEARCH_TOOLS', COMPOSIO_SEARCH_DESC),
    (
        'COMPOSIO_MULTI_EXECUTE_TOOL',
        'Fast and parallel tool executor for tools discovered through COMPOSIO_SEARCH_TOOLS.',
    ),
    (
        'COMPOSIO_MANAGE_CONNECTIONS',
        "Create or manage connections to user's apps. Supports multiple accounts per toolkit.",
    ),
]


def tool(ns, name, desc, cid='', label=''):
    return {
        'fn': f'{ns}__{name}',
        'name': name,
        'namespace': ns,
        'server': ns,
        'label': label or ns,
        'description': desc,
        'connector_id': cid,
        'schema': {'type': 'object', 'properties': {}},
    }


def make_pool(with_composio=True):
    tools = [tool(ns, name, desc, cid, label) for ns, label, cid, name, desc in DIRECT_SOURCES]
    if with_composio:
        tools += [
            tool('composio', name, desc, 'composio', 'Composio') for name, desc in COMPOSIO_TOOLS
        ]
    return tools


def in_namespace(ns):
    return [t for t in make_pool() if t['namespace'] == ns]


# === 1. recognising a gateway
gateway = tool_finder.gateway_info(in_namespace('composio'))
check('Composio counts as a gateway', bool(gateway))
check(
    'COMPOSIO_SEARCH_TOOLS is its search tool',
    gateway and gateway['tool']['name'] == 'COMPOSIO_SEARCH_TOOLS',
)
check(
    'the connected apps come from its description with normalised slugs',
    gateway and gateway['connected'][:3] == ['ahrefs', 'facebook', 'gmail'],
    gateway and gateway['connected'],
)
check("'500+ apps' lets it cover every known app", gateway and gateway['universal'])
check('a plain source is no gateway', tool_finder.gateway_info(in_namespace('pos-demo')) is None)
spellings = ('googlecalendar', 'Google Calendar', 'google_calendar')
check(
    'googlecalendar, Google Calendar and google_calendar share one app id',
    {tool_finder.app_id(s) for s in spellings} == {'googlecalendar'},
)
check('apps_in understands a Composio slug', tool_finder.apps_in('GMAIL_SEND_EMAIL') == ['gmail'])
check(
    'apps_in finds no app where none is named', tool_finder.apps_in('doanh thu pos hôm nay') == []
)

# === 2. ranking
index = tool_finder.Index(make_pool())


def ranked(query, idx=index):
    found = idx.search(query)
    return [t['name'] for t, _score in found['hits']], found


APP_REQUESTS = [
    'gmail',
    'đọc email gmail mới nhất',
    'tạo trang notion',
    'gửi tin slack',
    'tạo issue github',
    'ghi vào google sheet',
    'xem lịch google calendar hôm nay',
    'GMAIL_SEND_EMAIL',
]
for query in APP_REQUESTS:
    names, found = ranked(query)
    check(
        f"'{query}' puts the Composio search on top",
        names[:1] == ['COMPOSIO_SEARCH_TOOLS'],
        names[:3],
    )
    check(f"'{query}' is named in via", any(v['named'] for v in found['via']), found['via'])

names, found = ranked('đọc email mới nhất')
via = found['via']
check(
    'an app task with no app name gets the gateway as related only, not above the hits',
    [v['apps'] for v in via] == [['gmail']] and not via[0]['named'],
    via,
)
names, found = ranked('doanh thu pos hôm nay')
check(
    'a request for a direct source is left alone',
    names[:1] == ['pos_statistic_revenue'] and not found['via'],
    names,
)
names, found = ranked('gửi tin zalo cho Lan')
check('Zalo still means Zalo', names[:1] == ['zalo_send_message'] and not found['via'], names)
names, found = ranked('COMPOSIO_MANAGE_CONNECTIONS')
check('an exact tool name still comes first', names == ['COMPOSIO_MANAGE_CONNECTIONS'], names)

# With Gmail connected directly, that source leads and the gateway only sits beside it.
gmail_tool = tool('gmail', 'gmail_search_threads', 'Search Gmail threads.', 'gmail', 'Gmail')
names, found = ranked('gmail', tool_finder.Index(make_pool() + [gmail_tool]))
check('a direct Gmail source outranks the gateway', names[:1] == ['gmail_search_threads'], names)
check(
    '... while the gateway is still mentioned',
    any(v['ns'] == 'composio' for v in found['via']),
    found['via'],
)

# Without any gateway nothing is different.
found = tool_finder.Index(make_pool(with_composio=False)).search('tạo trang notion')
check('no gateway means no via', found['via'] == [])

# === 3. what the hub's search tool answers
pool = make_pool()
route = {t['fn']: {'call': None} for t in pool}


def hub_tools(ambient=None):
    return mcp_hub._lazy_tools_and_route([], {}, pool, route, 8, ambient=ambient)


def search_description(tools):
    return next(t['description'] for t in tools if t['fn'] == 'naota_search_tools')


def search_call(router, query):
    return asyncio.run(router['naota_search_tools']['call']({'query': query}))


menu = search_description(hub_tools()[0])
check(
    'the source menu lists the apps behind the gateway',
    'cổng tới app đã nối: ahrefs, facebook, gmail' in menu,
)


def ask(query, ambient=None):
    reply = search_call(hub_tools(ambient)[1], query)
    return json.loads(reply) if reply.startswith('{') else reply


reply = ask('tạo trang notion')
guide = (reply.get('qua_cong') or [{}])[0] if isinstance(reply, dict) else {}
check(
    'the answer carries a qua_cong guide',
    guide.get('tim_tool_an') == 'composio__COMPOSIO_SEARCH_TOOLS',
    reply,
)
how = guide.get('cach_goi', '')
check("... using the catalog's search arguments", '"use_case"' in how, guide)
check(
    '... and naming the executor with its source prefix',
    'composio__COMPOSIO_MULTI_EXECUTE_TOOL' in how,
    guide,
)
check(
    '... and the search tool itself is the first hit, schema included',
    reply['tools'][0]['name'] == 'composio__COMPOSIO_SEARCH_TOOLS',
)
reply = ask('doanh thu pos hôm nay')
check(
    'a POS request gets no gateway guide',
    isinstance(reply, dict) and 'qua_cong' not in reply,
    reply,
)

# === 4. connectors on the Claude account
ACCOUNT = [{'name': n} for n in ('Gmail', 'Google Calendar', 'Composio', 'Notion')]


def account_match(query):
    return [s['name'] for s in mcp_hub._match_ambient(ACCOUNT, query)]


ACCOUNT_CASES = [
    (
        "'đọc email mới nhất' -> Gmail connector, though Gmail is never said",
        'đọc email mới nhất',
        ['Gmail'],
    ),
    ("'lịch hẹn tuần này' -> Google Calendar", 'lịch hẹn tuần này', ['Google Calendar']),
    ("'tạo issue github' -> the account's Composio connector", 'tạo issue github', ['Composio']),
    ("'tạo trang notion' -> Composio and Notion", 'tạo trang notion', ['Composio', 'Notion']),
    ("'doanh thu pos' -> none", 'doanh thu pos', []),
    ("'gửi tin zalo' -> none", 'gửi tin zalo cho Lan', []),
]
for label, query, wanted in ACCOUNT_CASES:
    got = account_match(query)
    check(label, got == wanted, got)
reply = ask('tạo issue github', ambient=ACCOUNT)
on_account = reply.get('tai_khoan_claude')
check(
    "the hub's answer also points at the Composio connector on the account",
    [a['connector'] for a in reply.get('tai_khoan_claude', [])] == ['Composio'],
    on_account,
)

# === 5. MCP servers the user put in their own Codex config
# Composio or Notion written straight into ~/.codex/config.toml is called by Codex itself, not
# through the hub. The hub never mentioned them, so a Codex turn looking for "notion" was told
# there was no such tool (owner request 2026-11-23).
import claude_cli  # noqa: E402

codex_home = tempfile.mkdtemp(prefix='naota-codexhome-')
os.environ['CODEX_HOME'] = codex_home
CODEX_TOML = (
    'model = "gpt-5"\n\n'
    '[mcp_servers.composio]\nurl = "https://connect.composio.dev/mcp"\n\n'
    '[mcp_servers.notion]\ncommand = "npx"\n\n'
    '[mcp_servers.old]\ncommand = "x"\nenabled = false\n\n'
    '[mcp_servers.naota]\nurl = "http://127.0.0.1/hub/mcp"\n'
)
with open(os.path.join(codex_home, 'config.toml'), 'w', encoding='utf-8') as fh:
    fh.write(CODEX_TOML)
check('CODEX_HOME is respected', str(claude_cli._codex_home()) == codex_home)
kind = mcp_hub._ambient_kind
check(
    "_ambient_kind: Claude remains 'claude'", kind(True) == 'claude' and kind('claude') == 'claude'
)
check("_ambient_kind: 'codex'", kind('codex') == 'codex')
check(
    '_ambient_kind: everything else is off',
    kind('') == '' and kind('gemini') == '' and kind(False) == '',
)
codex = mcp_hub._ambient_for('codex')
check(
    'Codex servers are read, skipping naota and disabled entries',
    [s['name'] for s in codex] == ['composio', 'notion'],
    codex,
)
check(
    '... each tagged as coming from the Codex config',
    all(s['source'] == 'codex_config' for s in codex),
)
check(
    "Codex search for 'tạo trang notion' names both",
    [s['name'] for s in mcp_hub._match_ambient(codex, 'tạo trang notion')]
    == ['composio', 'notion'],
)

codex_tools, codex_router = hub_tools(codex)
menu = search_description(codex_tools)
check(
    "the source menu mentions Codex's own servers",
    'mcp__notion__* (notion, cấu hình Codex riêng' in menu,
    menu[-300:],
)
reply = json.loads(search_call(codex_router, 'tạo trang notion'))
check(
    "the search answer points at Codex's own servers",
    [a['connector'] for a in reply.get('codex_rieng', [])] == ['composio', 'notion'],
    reply.get('codex_rieng'),
)
check('... and does not file them under the Claude account', 'tai_khoan_claude' not in reply)
check('... with the Codex hint attached', 'config.toml' in reply['codex_rieng'][0]['goi_the_nao'])
listed = json.loads(mcp_hub._connections_json(include_ambient='codex'))
check(
    'naota_connections shows them on Codex',
    [c['connector'] for c in listed if c.get('source') == 'codex_config'] == ['composio', 'notion'],
)
profile_written = mcp_hub.codex_profile('full')
check(
    'the Codex hub profile tells the hub the engine is Codex',
    profile_written
    and 'X-Naota-Engine" = "codex"' in open(mcp_hub.codex_profile_path(), encoding='utf-8').read(),
)

# === 6. Grok Build and Antigravity keep their own MCP servers as well
home = os.environ['HOME']
grok_dir = os.path.join(home, '.grok')
os.makedirs(grok_dir, exist_ok=True)
with open(os.path.join(grok_dir, 'config.toml'), 'w', encoding='utf-8') as fh:
    fh.write(
        '[mcp_servers.composio]\nurl = "https://connect.composio.dev/mcp"\n\n'
        '[mcp_servers.naota]\nurl = "http://127.0.0.1/hub/mcp"\n'
    )
agy_dir = os.path.join(home, '.gemini', 'config')
os.makedirs(agy_dir, exist_ok=True)
agy_servers = {
    'notion': {'serverUrl': 'https://mcp.notion.com/mcp'},
    'cu': {'command': 'x', 'disabled': True},
    'naota': {'serverUrl': 'http://127.0.0.1/hub/mcp'},
}
with open(os.path.join(agy_dir, 'mcp_config.json'), 'w', encoding='utf-8') as fh:
    json.dump({'mcpServers': agy_servers}, fh)
check(
    '_ambient_kind recognises grok and antigravity',
    kind('grok') == 'grok' and kind('antigravity') == 'antigravity',
)
grok = mcp_hub._ambient_for('grok')
check(
    'Grok: ~/.grok/config.toml is read, naota skipped',
    [s['name'] for s in grok] == ['composio'],
    grok,
)
agy = mcp_hub._ambient_for('antigravity')
check(
    'Antigravity: mcp_config.json is read, naota and disabled skipped',
    [s['name'] for s in agy] == ['notion'],
    agy,
)
check(
    'Grok and Antigravity get no invented mcp__ pattern',
    mcp_hub._amb_tools(grok[0]) == "tool của MCP 'composio'"
    and mcp_hub._amb_tools(agy[0]) == "tool của MCP 'notion'",
)
check('Codex still has its mcp__ pattern', mcp_hub._amb_tools(codex[0]) == 'mcp__composio__*')
reply = json.loads(search_call(hub_tools(agy)[1], 'tạo trang notion'))
check(
    'an Antigravity search names its own Notion server',
    [a['connector'] for a in reply.get('antigravity_rieng', [])] == ['notion'],
    reply.get('antigravity_rieng'),
)
check(
    '... with the Antigravity hint attached',
    'mcp_config.json' in reply['antigravity_rieng'][0]['goi_the_nao'],
)
listed = json.loads(mcp_hub._connections_json(include_ambient='grok'))
check(
    "naota_connections shows Grok's own servers",
    [c['connector'] for c in listed if c.get('source') == 'grok_config'] == ['composio'],
)
with open(mcp_hub.antigravity_config_path('full', None), encoding='utf-8') as fh:
    agy_hub = json.load(fh)
check(
    'the Antigravity hub file tells the hub the engine is Antigravity',
    agy_hub['mcpServers']['naota']['headers'].get('X-Naota-Engine') == 'antigravity',
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    raise SystemExit(1)
print('all ok')
