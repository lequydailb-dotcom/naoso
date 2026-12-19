"""Meta Ads over the Graph API with the owner's own app (BYO). Run by hand or in CI:

    python tests/run.py meta_graph

Offline (httpx is swapped out). Covers the Meta branch of oauth_mcp (authorize without PKCE,
redirect rewritten to localhost, scopes; the code is exchanged by GET and then upgraded to a
long-lived token; _refresh goes through fb_exchange_token), and the bundled plugin: it loads,
every tool is read-only, the not-connected gate works, and Graph errors are formatted.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path, see tests/python/_paths.py)

import asyncio
import importlib.util
import os
import sys
import tempfile
import time
import urllib.parse

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-metagraph-'))

failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


# The connector template `meta-ads-graph` no longer lives in `system/mcp-catalog.json`: it moved
# to the `naota.meta-ads-graph` pack of the store repo (vuongtex/naota-store), and the checks on
# its shape (provider, scopes, fields, default_perm, tool classes, warning text) moved with it;
# `tools/kiem-tra.py` there runs them on every Pull Request. Keeping copies here would only guard
# a snapshot, since the store can change the data without a new Naota release. The plugin below
# is still app code, so it is still checked here.


# oauth_mcp, Meta branch

import oauth_mcp  # noqa: E402
import secrets_store  # noqa: E402

META_AUTH = {
    'provider': 'meta',
    'authorize_url': 'https://www.facebook.com/v25.0/dialog/oauth',
    'token_url': 'https://graph.facebook.com/v25.0/oauth/access_token',
    'scopes': ['ads_read', 'business_management'],
}
CALLBACK = 'http://127.0.0.1:7777/connect/oauth/callback'
SHORT_TOKEN_REPLY = {'access_token': 'SHORTLIVED', 'token_type': 'bearer', 'expires_in': 3600}


class JsonReply:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class MetaTokenClient:
    """Stands in for httpx.AsyncClient: GET with fb_exchange_token gives the 60-day token."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url, params=None):
        if (params or {}).get('grant_type') == 'fb_exchange_token':
            long_lived = {
                'access_token': 'LONGLIVED60D',
                'token_type': 'bearer',
                'expires_in': 5184000,
            }
            return JsonReply(long_lived)
        return JsonReply(SHORT_TOKEN_REPLY)

    async def post(self, url, data=None, headers=None):
        return JsonReply({'access_token': 'should-not-be-used'})


class RejectingClient(MetaTokenClient):
    """Facebook turns the code down."""

    async def get(self, url, params=None):
        return JsonReply({'error': {'message': "redirect_uri isn't valid"}})


class NoLongLivedClient(MetaTokenClient):
    """The code works, but upgrading to a long-lived token is refused."""

    async def get(self, url, params=None):
        if (params or {}).get('grant_type') == 'fb_exchange_token':
            return JsonReply({'error': {'message': 'Error validating client secret.', 'code': 1}})
        return JsonReply(SHORT_TOKEN_REPLY)


def httpx_with(client_class):
    return type('FakeHttpx', (), {'AsyncClient': client_class})


def state_of(started):
    return urllib.parse.parse_qs(urllib.parse.urlparse(started['url']).query)['state'][0]


def stored_token(entry, field='access_token'):
    return secrets_store.decrypt(entry.get(field, ''))


async def check_oauth_flow():
    saved = (oauth_mcp._conn, oauth_mcp.mcp_store.connection_secrets, oauth_mcp.httpx)
    oauth_mcp._conn = lambda conn_id: {'id': conn_id, 'url': '', 'connector': {'auth': META_AUTH}}
    oauth_mcp.mcp_store.connection_secrets = lambda conn_id: {
        'client_id': 'APPID',
        'client_secret': 'SECRET',
    }
    oauth_mcp.httpx = httpx_with(MetaTokenClient)
    try:
        started = await oauth_mcp.start_auth('cmeta', CALLBACK)
        check('start_auth succeeds and returns a URL', started.get('ok') and started.get('url'))
        query = urllib.parse.parse_qs(urllib.parse.urlparse(started['url']).query)
        check(
            'authorize: 127.0.0.1 in the redirect becomes localhost',
            query['redirect_uri'][0] == 'http://localhost:7777/connect/oauth/callback',
        )
        check('authorize: no PKCE code_challenge', 'code_challenge' not in query)
        check(
            'authorize: scopes joined by a space',
            query['scope'][0] == 'ads_read business_management',
        )
        check('authorize: client_id taken from the BYO secrets', query['client_id'][0] == 'APPID')
        # Without auth_type=rerequest a reconnect takes Facebook's "Continue as X" shortcut and
        # skips the Page / ad account picker, so a newly added Page can never be granted.
        check(
            'authorize: auth_type=rerequest forces the Page picker to show again',
            query.get('auth_type', [''])[0] == 'rerequest',
        )

        finished = await oauth_mcp.handle_callback(query['state'][0], 'THE_CODE')
        check('callback succeeds', finished.get('ok'))
        entry = oauth_mcp._load().get('cmeta') or {}
        check(
            'callback stores the LONG-LIVED token from fb_exchange_token',
            stored_token(entry) == 'LONGLIVED60D',
        )
        check(
            'callback: provider meta, no refresh_token, expiry about 60 days out',
            entry.get('provider') == 'meta'
            and not stored_token(entry, 'refresh_token')
            and entry.get('expires_at', 0) > time.time() + 5000000,
        )

        # Meta has no refresh_token, so a refresh is another fb_exchange_token
        refreshed = await oauth_mcp._refresh('cmeta', oauth_mcp._load()['cmeta'])
        check(
            '_refresh gets a new token through fb_exchange_token on the meta branch',
            refreshed and stored_token(refreshed) == 'LONGLIVED60D',
        )

        oauth_mcp.httpx = httpx_with(RejectingClient)
        rejected = await oauth_mcp.handle_callback(
            state_of(await oauth_mcp.start_auth('cmeta2', CALLBACK)), 'BADCODE'
        )
        check(
            "a rejected callback shows Meta's message plus the localhost hint",
            rejected.get('ok') is False
            and "redirect_uri isn't valid" in rejected['error']
            and 'localhost' in rejected['error'],
        )

        # The code exchange works but the long-lived upgrade fails. Quietly keeping the 1-2 hour
        # token would break later, so the sign-in fails with Meta's reason and stores nothing.
        oauth_mcp.httpx = httpx_with(NoLongLivedClient)
        short_only = await oauth_mcp.handle_callback(
            state_of(await oauth_mcp.start_auth('cmeta3', CALLBACK)), 'THE_CODE'
        )
        check(
            "long-lived upgrade refused: the sign-in fails with Meta's reason",
            short_only.get('ok') is False
            and 'Error validating client secret.' in short_only.get('error', ''),
        )
        leftover = oauth_mcp._load().get('cmeta3') or {}
        check(
            'long-lived upgrade refused: the short-lived token is not kept',
            not leftover.get('access_token') or stored_token(leftover) != 'SHORTLIVED',
        )
    finally:
        oauth_mcp._conn, oauth_mcp.mcp_store.connection_secrets, oauth_mcp.httpx = saved


asyncio.run(check_oauth_flow())


# The bundled plugin

plugin_file = ROOT / 'system' / 'plugins' / 'meta-ads-graph' / 'plugin.py'
plugin_spec = importlib.util.spec_from_file_location('meta_ads_graph_test', str(plugin_file))
plugin = importlib.util.module_from_spec(plugin_spec)
plugin_spec.loader.exec_module(plugin)


class ToolCollector:
    def __init__(self):
        self.tools = []

    def register_tool(
        self, name, description, handler, schema=None, min_mode='readonly', check_fn=None, **extra
    ):
        self.tools.append(
            {'name': name, 'handler': handler, 'min_mode': min_mode, 'check_fn': check_fn}
        )


collector = ToolCollector()
plugin.register(collector)
registered = {tool['name'] for tool in collector.tools}
check(
    'the plugin registers its 4 tools',
    registered == {'meta_ads_accounts', 'meta_ads_insights', 'meta_ads_campaigns', 'meta_ads_get'},
)
check(
    'every plugin tool is read-only',
    all(tool['min_mode'] == 'readonly' for tool in collector.tools),
)

# with nothing connected the gate blocks the tools
plugin._connected_id = lambda: None
check('the gate blocks while nothing is connected', 'Chưa kết nối' in (plugin._check() or ''))


async def check_plugin_tools():
    # a fake token and a fake _get so the handlers run without a network
    plugin._connected_id = lambda: 'cmeta'
    last_request = {}

    async def fixed_token():
        return 'TOK'

    async def canned_graph(path, params, token):
        last_request['call'] = (path, params, token)
        if path == 'me/adaccounts':
            if (params or {}).get('limit') == 1:
                return {'data': [{'account_id': '123'}]}
            return {'data': [{'account_id': '123', 'name': 'Shop A', 'currency': 'VND'}]}
        if path.endswith('/insights'):
            return {'data': [{'spend': '50000', 'impressions': '1000'}]}
        if path.endswith('/campaigns'):
            return {'data': [{'name': 'CD1', 'status': 'ACTIVE'}]}
        return {'data': []}

    plugin._token = fixed_token
    plugin._get = canned_graph

    def last_path():
        return last_request['call'][0]

    def last_params():
        return last_request['call'][1]

    accounts = await plugin._accounts({}, None)
    check('the accounts tool returns the account list as JSON', 'Shop A' in accounts)
    insights = await plugin._insights({}, None)
    check(
        'the insights tool picks the first account (act_123) and defaults to last_7d',
        '50000' in insights
        and last_path() == 'act_123/insights'
        and last_params()['date_preset'] == 'last_7d',
    )
    await plugin._insights(
        {'account_id': 'act_999', 'since': '2026-07-01', 'until': '2026-07-10'}, None
    )
    check(
        'the insights tool sends time_range when since and until are given',
        'time_range' in last_params() and last_path() == 'act_999/insights',
    )
    campaigns = await plugin._campaigns({'account_id': '123'}, None)
    check(
        'the campaigns tool adds the act_ prefix and returns JSON',
        'CD1' in campaigns and last_path() == 'act_123/campaigns',
    )
    await plugin._raw_get({'path': 'me/businesses'}, None)
    check('the get tool calls whatever path it is given', last_path() == 'me/businesses')
    no_path = await plugin._raw_get({}, None)
    check('the get tool without a path answers ERROR', no_path.startswith('ERROR'))

    formatted = plugin._fmt({'error': {'message': 'boom'}})
    check(
        '_fmt turns a Graph error into an ERROR message',
        formatted.startswith('ERROR: Facebook API: boom'),
    )


asyncio.run(check_plugin_tools())

if failed:
    print(f'\nFAIL - {len(failed)} test: {failed}')
    sys.exit(1)
print('\nOK - test_meta_graph: tất cả pass')
