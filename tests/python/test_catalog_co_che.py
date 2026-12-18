"""The connector catalog's mechanics, tested with FAKE templates rather than real
connectors.

    python tests/run.py catalog_co_che

No pytest, no network.

Why this file exists
--------------------
The four mechanisms below (static env, url_template, inject_args, permission
classes) are APP CODE (`server/mcp_catalog.py`). They used to be tested
indirectly through four real connectors: webcake-landing (env), n8n
(url_template), shopify (inject_args), hostinger (classes). That had a leak: one
clean-up moved 16 connector templates to the store repo, and all four tests went
red at once, not because a mechanism broke but because the data they borrowed
had moved away.

So the axis changed: every mechanism is tested with a FAKE template built right
in the test. A fake template never gets moved away, does not depend on which
connectors the app still ships, and says outright which mechanism is under test:
read the test and you know the rule, no need to look up a connector.

The data side (does the `n8n` template have the right url_template, are
Hostinger's 330 tools in the right groups) moved with the data to the store repo
`vuongtex/naota-store`, where `tools/kiem-tra.py` runs on every Pull Request.
Keeping a snapshot of them here would only be self-reassurance: the store can
change without a new Naota release, so tests in this repo cannot guard what users
actually install.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import sys

import mcp_catalog as mc

failures = []


def check(name, condition, detail='') -> None:
    note = ('  [' + str(detail) + ']') if detail and not condition else ''
    print(('ok   ' if condition else 'FAIL ') + name + note)
    if not condition:
        failures.append(name)


# Part 1: connector-level static env, and which value wins.
# Some MCP servers need an environment variable the USER should not have to know
# about (an API base URL, an environment name). Declaring `env` on the connector
# supplies it without adding a technical input box to the sign-in screen.
ENV_TEMPLATE = {
    'id': 'gia-env',
    'transport': 'stdio',
    'command': 'npx',
    'env': {'FOO_BASE': 'https://foo.example', 'FOO_ENV': 'prod', 'TRONG_RONG': ''},
    'auth': {
        'type': 'apikey',
        'fields': [
            {'key': 'tok', 'env': 'FOO_TOKEN'},
            {'key': 'org', 'env': 'FOO_ORG', 'optional': True},
        ],
    },
}
full_env = mc.build_env(ENV_TEMPLATE, {'tok': 'T1', 'org': 'O1'})
check('connector-level static env is loaded', full_env.get('FOO_BASE') == 'https://foo.example')
check('an empty static env value is skipped', 'TRONG_RONG' not in full_env, full_env)
check(
    'static env and sign-in fields live together',
    full_env.get('FOO_TOKEN') == 'T1' and full_env.get('FOO_ORG') == 'O1',
)

# An optional field left blank must NOT produce an empty variable: many packages
# treat "set but empty" very differently from "not set", and that case breaks in
# ways that are hard to trace.
env_without_optional = mc.build_env(ENV_TEMPLATE, {'tok': 'T1'})
check(
    'a blank optional field -> NO empty variable',
    'FOO_ORG' not in env_without_optional,
    env_without_optional,
)
check(
    'leaving the optional field blank keeps the static env',
    env_without_optional.get('FOO_ENV') == 'prod',
)

CLASHING_TEMPLATE = {
    'id': 'gia-dung',
    'transport': 'stdio',
    'command': 'npx',
    'env': {'FOO_TOKEN': 'mac-dinh'},
    'auth': {'type': 'apikey', 'fields': [{'key': 'tok', 'env': 'FOO_TOKEN'}]},
}
check(
    "same variable name: the user's value BEATS the static env",
    mc.build_env(CLASHING_TEMPLATE, {'tok': 'user-go'}).get('FOO_TOKEN') == 'user-go',
)
check(
    'same variable name but the user left it blank: the static env stays as default',
    mc.build_env(CLASHING_TEMPLATE, {'tok': ''}).get('FOO_TOKEN') == 'mac-dinh',
)


# Part 2: url_template, a server living on the user's OWN domain.
# People type all sorts of things. The rule: if it can be joined, normalise it;
# if not, return EMPTY so the caller falls back to a static url or reports it
# missing. Never produce a half-built URL and leave the user guessing why the
# connection is red.
URL_TEMPLATE = {
    'id': 'gia-url',
    'transport': 'http',
    'url_template': '{base_url}/mcp-server/http',
    'auth': {
        'type': 'apikey',
        'fields': [
            {'key': 'base_url', 'url_base': True},
            {'key': 'token', 'header': 'Authorization: Bearer {token}'},
        ],
    },
}


def url_from(typed_address):
    return mc.build_url(URL_TEMPLATE, {'base_url': typed_address, 'token': 'tok'})


N8N_URL = 'https://cty.app.n8n.cloud/mcp-server/http'
GOOD_ADDRESSES = [
    ('https://cty.app.n8n.cloud', N8N_URL),
    ('cty.app.n8n.cloud', N8N_URL),
    ('https://cty.app.n8n.cloud/', N8N_URL),
    ('https://cty.app.n8n.cloud/home/workflows?x=1', N8N_URL),
    ('  https://cty.app.n8n.cloud  ', N8N_URL),
    ('HTTPS://Cty.App.N8N.Cloud', N8N_URL),
    ('http://192.168.1.9:5678', 'http://192.168.1.9:5678/mcp-server/http'),
    ('http://localhost:5678/', 'http://localhost:5678/mcp-server/http'),
]
for typed, expected in GOOD_ADDRESSES:
    check('address ' + repr(typed) + ' -> right', url_from(typed) == expected, url_from(typed))

JUNK_ADDRESSES = [
    '',
    '   ',
    'không phải url',
    'ftp://a.b',
    'javascript:alert(1)',
    'https://a.b/x y',
    'https:///',
]
for typed in JUNK_ADDRESSES:
    check('CANARY: junk input ' + repr(typed) + ' -> empty', url_from(typed) == '', url_from(typed))

missing_address_url = mc.build_url(URL_TEMPLATE, {'token': 'tok'})
check(
    'CANARY: no address field at all -> empty, not a stub URL',
    missing_address_url == '',
    missing_address_url,
)
static_url_connector = {'id': 'x', 'url': 'https://a.b/mcp', 'auth': {'fields': [{'key': 'k'}]}}
check(
    'a static-url connector is unaffected by url_template',
    mc.build_url(static_url_connector, {'k': 'v'}) == '',
)
check(
    'the header is built from the token',
    mc.build_headers(URL_TEMPLATE, {'base_url': 'https://a.b', 'token': 'TOK'})
    == {'Authorization': 'Bearer TOK'},
)


# Part 3: inject_args, REQUIRED arguments the model has no way of knowing.
# Some servers want a meta block on every tool call (e.g. Shopify's UCP agent
# profile). The model cannot know what to put there, so the catalog declares it
# and the client layer merges it in. Vital rules: the MODEL's arguments always
# win, and the merge must be DEEP, since a shallow merge swallows a branch.
DEFAULT_PROFILE = 'https://vi.du/system/ucp-agent-profile.json'
INJECT_TEMPLATE = {
    'id': 'gia-inj',
    'auth': {'type': 'apikey', 'fields': [{'key': 'agent_profile', 'default': DEFAULT_PROFILE}]},
    'inject_args': {'meta': {'ucp-agent': {'profile': '{agent_profile}'}}},
}


def profile_block(profile):
    return {'meta': {'ucp-agent': {'profile': profile}}}


default_injection = mc.build_inject_args(INJECT_TEMPLATE, {})
check(
    "a blank field -> falls back to the catalog's default",
    default_injection == profile_block(DEFAULT_PROFILE),
    default_injection,
)
check(
    'a user pointing to their own value -> the user wins',
    mc.build_inject_args(INJECT_TEMPLATE, {'agent_profile': 'https://toi.com/p.json'})
    == profile_block('https://toi.com/p.json'),
)

UNSOURCED_TEMPLATE = {
    'id': 'x',
    'auth': {'fields': [{'key': 'k'}]},
    'inject_args': {'meta': {'a': '{k}'}, 'giu': 'hang so'},
}
unsourced = mc.build_inject_args(UNSOURCED_TEMPLATE, {})
check(
    'CANARY: a placeholder with no source -> the branch is dropped, no raw string sent',
    unsourced == {'giu': 'hang so'},
    unsourced,
)
check(
    'CANARY: a connector without inject_args -> empty, nothing touched',
    mc.build_inject_args({'id': 'x', 'auth': {'fields': [{'key': 'k'}]}}, {'k': 'v'}) == {},
)

check(
    "the model's arguments are kept and meta is added",
    mc.merge_inject_args({'catalog': {'query': 'giày'}}, default_injection)
    == {'catalog': {'query': 'giày'}, **profile_block(DEFAULT_PROFILE)},
)
merged_meta = mc.merge_inject_args({'meta': {'idempotency-key': 'abc'}}, default_injection)
check(
    "CANARY: deep merge - the model's key lives alongside the injected block",
    merged_meta == {'meta': {'idempotency-key': 'abc', 'ucp-agent': {'profile': DEFAULT_PROFILE}}},
    merged_meta,
)
check(
    'CANARY: a profile set by the model is NOT overwritten',
    mc.merge_inject_args(profile_block('CUA-MODEL'), default_injection)
    == profile_block('CUA-MODEL'),
)
check(
    "empty injection -> the model's arguments come back unchanged",
    mc.merge_inject_args({'a': 1}, {}) == {'a': 1},
)


# Part 4: permission classes. The most important safety rule of the whole
# connector layer: put a money-spending or data-deleting tool in the ordinary
# write group by mistake, and the Draft-write level can run it on its own. Two
# ways in: `tool_meta` DECLARED by the connector (wins), and a heuristic on the
# tool name (covering servers that expose hundreds of tools the catalog cannot
# list).
PERMISSION_TEMPLATE = {
    'id': 'gia-quyen',
    'default_perm': 'readonly',
    'auth': {'type': 'apikey', 'fields': [{'key': 'k'}]},
    'tool_meta': {
        'read': ['search_workflows', 'get_workflow'],
        'write': ['create_workflow', 'update_workflow'],
        # Running a workflow sends mail, publishes posts, calls paid APIs: that
        # is dangerous, not an ordinary write. Its name has NO "delete" in it, so
        # the heuristic would not catch it.
        'danger': ['execute_workflow', 'delete_workflow'],
    },
}
EXPECTED_CLASSES = {
    'search_workflows': 'read',
    'get_workflow': 'read',
    'create_workflow': 'write',
    'update_workflow': 'write',
    'execute_workflow': 'danger',
    'delete_workflow': 'danger',
}
for tool, expected in EXPECTED_CLASSES.items():
    actual = mc.classify(PERMISSION_TEMPLATE, tool)
    check('classify ' + tool + ' -> ' + expected, actual == expected, actual)

# A tool NOT declared in tool_meta falls to the name heuristic: signs of writing
# mean "write", anything else "read". NO branch guesses "danger" on its own, and
# that is the single most important thing to know about this layer: the DANGER
# level only exists when the connector DECLARES it. A server exposing hundreds of
# tools (Hostinger has over 330) mixes delete and spend tools in, and if the
# template forgets to declare them they drop to ordinary write, which the Draft
# level can run. Most templates live in the store repo, so the "is everything
# declared" check belongs to `tools/kiem-tra.py` there. Here exactly one thing is
# pinned: what the default behaviour is, so every reader knows they rely on the
# declaration and not on magic.
unknown_delete = mc.classify(PERMISSION_TEMPLATE, 'delete_dns_record')
check(
    'an unknown tool with signs of writing -> write (does NOT become danger by itself)',
    unknown_delete == 'write',
    unknown_delete,
)
check(
    'an unknown tool with no signs -> read',
    mc.classify(PERMISSION_TEMPLATE, 'list_domains') == 'read',
)

# Declaring by GLOB is the only way to cover hundreds of tools. Hostinger relies
# on it entirely (`DNS_delete*V1`), so breaking it would fail silently on a large
# scale.
GLOB_TEMPLATE = dict(
    PERMISSION_TEMPLATE, tool_meta={'read': ['DNS_get*'], 'danger': ['DNS_delete*', '*_purchase*']}
)
glob_delete = mc.classify(GLOB_TEMPLATE, 'DNS_deleteDNSRecordsV1')
check('a glob in tool_meta.danger works', glob_delete == 'danger', glob_delete)
check('a glob in tool_meta.read works', mc.classify(GLOB_TEMPLATE, 'DNS_getDNSRecordsV1') == 'read')
check(
    'a glob in the middle of the name matches too',
    mc.classify(GLOB_TEMPLATE, 'domains_purchaseNewDomainV1') == 'danger',
)
check(
    'CANARY: the Draft level CANNOT touch a tool declared danger by glob',
    not mc.allowed(GLOB_TEMPLATE, 'safe', 'full', 'DNS_deleteDNSRecordsV1')[0],
)


def is_allowed(connection_level, loop_mode, tool):
    return mc.allowed(PERMISSION_TEMPLATE, connection_level, loop_mode, tool)[0]


check('Read only can still look', is_allowed('readonly', 'full', 'get_workflow'))
check(
    'CANARY: Read only blocks creating too', not is_allowed('readonly', 'full', 'create_workflow')
)
check(
    'the Draft level can create and edit',
    is_allowed('safe', 'full', 'create_workflow') and is_allowed('safe', 'full', 'update_workflow'),
)
check(
    'CANARY: the Draft level may NOT run a workflow on its own',
    not is_allowed('safe', 'full', 'execute_workflow'),
)
check('only Full access can run it', is_allowed('full', 'full', 'execute_workflow'))
check(
    'CANARY: a loop in suggest mode cannot run it even on a Full access connection',
    not is_allowed('full', 'suggest', 'execute_workflow'),
)


# Part 5: the UCP agent profile is an APP file, so it is still tested here.
# `system/ucp-agent-profile.json` stays in the app even though the Shopify
# connector moved to the store: the store's shopify pack points at the copy served
# from this repo through GitHub raw, so what it declares is still Naota's word,
# not the store's.
profile_path = ROOT / 'system' / 'ucp-agent-profile.json'
check('the agent profile file exists in the repo', profile_path.exists(), str(profile_path))
if profile_path.exists():
    profile = json.loads(profile_path.read_text(encoding='utf-8'))
    check('the profile declares a UCP version', bool((profile.get('ucp') or {}).get('version')))
    capability_names = [cap.get('name') for cap in (profile.get('capabilities') or [])]
    check(
        'the profile declares catalog + cart capabilities',
        'dev.ucp.shopping.catalog' in capability_names
        and 'dev.ucp.shopping.cart' in capability_names,
        capability_names,
    )
    # Naota stops at the cart and hands a link to a real person to click.
    # Declaring checkout would claim a payment right the app has no path to.
    check(
        'CANARY: the profile does NOT declare a payment capability',
        not any('checkout' in str(name) for name in capability_names),
        capability_names,
    )


# Part 6: the real catalog must still be whole after the move.
catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
connectors = catalog.get('connectors', [])
connector_ids = [entry.get('id') for entry in connectors]
check('ids are unique', len(connector_ids) == len(set(connector_ids)), connector_ids)
check('the catalog is not empty', len(connector_ids) >= 5, len(connector_ids))
# These three CANNOT be packaged (see tools/tu-catalog.py in the store repo: the
# internal transport is an allowlist guarding import_module, and qr auth is
# Zalo's own path inside the app). They must stay in the catalog for good:
# removing one by mistake loses the ability entirely, with no pack to reinstall.
for connector_id in ('zalo', 'botcake', 'substack'):
    check(
        "CANARY: '" + connector_id + "' is still in the app (cannot be packaged)",
        connector_id in connector_ids,
    )
STATIC_PREFIX = '/static/'
for entry in connectors:
    icon = entry.get('icon') or ''
    if icon.startswith(STATIC_PREFIX):
        icon_file = ROOT / 'dashboard' / icon[len(STATIC_PREFIX) :]
        check('the logo file exists: ' + icon, icon_file.exists(), str(icon_file))

# A security invariant for the WHOLE catalog: no template may put a credential in
# `url`. Some servers' docs suggest links like `https://.../mcp?jwt=<token>`.
# Naota must not: `mcp_store.add_connection` stores `url` WITHOUT going through
# `secrets_store`, and `public_catalog` hands `url` to the frontend as is; only
# headers/env/secrets are masked. A token in the url lands straight on the
# dashboard and in the logs.
CREDENTIAL_MARKERS = (
    'jwt=',
    'token=',
    'api_key=',
    'apikey=',
    'secret=',
    'password=',
    'access_token=',
)


def has_credential(url):
    return any(marker in url.lower() for marker in CREDENTIAL_MARKERS)


leaking_ids = [entry.get('id') for entry in connectors if has_credential(entry.get('url') or '')]
check('no template puts a credential in its url', not leaking_ids, leaking_ids)
check(
    'CANARY: a paste-the-link-with-token url is caught',
    has_credential('https://a.b/mcp?jwt=TOKEN-THAT'),
)

# Part 7: the real path, add a connection -> resolved() rebuilds the URL from the
# template. The easiest thing to break in a refactor: the URL must be rebuilt in
# `resolved()`, not only when the connection is added. Build it once and store it,
# and after the user fixes the address the connection silently keeps pointing at
# the old one until they delete it and reconnect. Runs on a FAKE catalog written
# to a temp folder: since the move no real connector declares `url_template`, yet
# the mechanism must live on, because store packs use it.
import os  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

FAKE_CATALOG = {
    'version': 1,
    'connectors': [
        dict(URL_TEMPLATE, name='Giả URL', category='Khác', status='ready', default_perm='readonly')
    ],
}


def url_connection():
    return [
        entry
        for entry in mcp_store.resolved(enabled_only=False)
        if entry['connector_id'] == 'gia-url'
    ][0]


with tempfile.TemporaryDirectory() as tmp:
    os.environ['NAOTA_STATE_DIR'] = tmp
    # Two steps; skip either and the test writes straight into the REAL
    # connection store of whoever runs it: (1) Reload `config` too, not just the
    # two modules below: `config.STATE_DIR` is computed ONCE at import, and
    # `mcp_store` takes it with `from config import STATE_DIR`. (2) Create an
    # EMPTY store file in the temp folder first. `mcp_store._load` falls back to
    # `server/mcp_servers.json` when the STATE_DIR file does not exist yet, so an
    # empty temp folder would still land on the real store. It really happened:
    # a server built up 7 junk connections over many runs, then a later run
    # picked up an earlier run's row and the test went red for no reason.
    (Path(tmp) / 'mcp_servers.json').write_text(
        '{"version": 2, "connections": []}', encoding='utf-8'
    )
    fake_catalog_path = Path(tmp) / 'catalog-gia.json'
    fake_catalog_path.write_text(json.dumps(FAKE_CATALOG, ensure_ascii=False), encoding='utf-8')
    for module_name in ('mcp_store', 'secrets_store', 'config'):
        sys.modules.pop(module_name, None)
    import config as fresh_config  # noqa: E402

    check(
        'STATE_DIR points at the temp folder',
        str(fresh_config.STATE_DIR) == tmp,
        fresh_config.STATE_DIR,
    )
    mc.CATALOG_PATH = fake_catalog_path
    mc._cache.update(sig=None, by_id={})
    import mcp_store  # noqa: E402

    check(
        'the temp store is empty - the real one is not read by mistake',
        not mcp_store.list_connections(),
    )

    connection_id, err = mcp_store.add_connection(
        'gia-url',
        {
            'fields': {'base_url': 'cty.vi.du/home/workflows?x=1', 'token': 'TOK123'},
            'label': 'thử url_template',
        },
    )
    check('a connection can be added from a url_template template', not err, err)
    if not err:
        first = url_connection()
        check(
            'resolved: the URL is joined from the address field',
            first['url'] == 'https://cty.vi.du/mcp-server/http',
            first['url'],
        )
        check(
            'resolved: the Bearer header carries the token',
            first['headers'] == {'Authorization': 'Bearer TOK123'},
            first['headers'],
        )
        check('resolved: Read only by default', first['perm'] == 'readonly', first['perm'])

        mcp_store.update_connection(
            connection_id, {'fields': {'base_url': 'https://moi.vi.du', 'token': 'TOK456'}}
        )
        edited = url_connection()
        check(
            'CANARY: when the user edits the address the URL follows, not stuck on the old one',
            edited['url'] == 'https://moi.vi.du/mcp-server/http',
            edited['url'],
        )
        check(
            'when the user changes the token the header follows',
            edited['headers'] == {'Authorization': 'Bearer TOK456'},
            edited['headers'],
        )

print()
if failures:
    print('ĐỎ ' + str(len(failures)) + ': ' + ', '.join(failures))
    sys.exit(1)
print('XANH - cơ chế catalog còn nguyên')
