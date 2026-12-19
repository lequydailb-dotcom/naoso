"""Cross-host `resource_metadata` hints in OAuth discovery (#1343, found on impact.com).

Run with `python tests/run.py mcp_oauth_cross_host_prm`; nothing here touches the network.

What went wrong: `oauth_mcp._discover` only fetched the `resource_metadata` URL from a 401
`WWW-Authenticate` header when that URL was on the same host as the MCP endpoint. impact.com
serves MCP at https://mcp.impact.com/mcp, and its 401 points at a metadata document on
app.impact.com without naming a scope. All the usual guesses on mcp.impact.com give 404 or 401,
so Naota reported "no OAuth" for a server that Claude, Cursor and VS Code sign in to fine. The
documents below copy what impact.com returned on 2026-11-11.

Sections:
  1. the impact.com setup: the cross-host hint leads to sign-in metadata, with resource and scopes
  2. that cross-host fetch does not follow redirects
  3. a metadata `resource` that differs from the called URL is thrown away (RFC 9728 3.3)
  4. refused hints: plain http, IP literals, userinfo, ports other than 443, hosts whose
     addresses are private, loopback, link-local or a public/private mix, lookups that fail or
     time out, and MCP urls that are themselves plain http
  5. a hint on the MCP host itself behaves as before: client defaults, no address lookup
  6. scope choice per connection level: read-only drops write verbs and the write half of a
     read-marked family; other levels, write-only menus and blocked scopes are unchanged
  7. start_auth as a whole: read-only asks for scope=mcp:read with the MCP url as resource,
     full asks for both scopes
  8. the 401 has to come from the URL the owner entered, never from a redirect target
  9. the real resolver (offline, localhost via the hosts file) and a refused localhost hint
"""

from _paths import SERVER  # noqa: E402
import asyncio
import os
import tempfile
import urllib.parse
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-oauth-xhost-'))

import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402

failed = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  ' + str(detail)[:400]
    print(line)
    if not passed:
        failed.append(label)


class FakeResponse:
    """The few httpx.Response attributes oauth_mcp reads."""

    def __init__(self, status=200, body=None, headers=None, url=None):
        self.status_code = status
        self.headers = headers or {}
        self.url = url
        self.payload = {} if body is None else body

    def json(self):
        return self.payload


MCP_URL = 'https://mcp.impact.com/mcp'
HINT_URL = 'https://app.impact.com/.well-known/oauth-protected-resource'
AUTH_SERVER_URL = 'https://app.impact.com/.well-known/oauth-authorization-server'
REGISTER_URL = 'https://app.impact.com/oauth2/register'
RESOURCE_DOC = {
    'bearer_methods_supported': ['header'],
    'resource': MCP_URL,
    'scopes_supported': ['mcp:read', 'mcp:write'],
    'authorization_servers': ['https://app.impact.com'],
}
AUTH_SERVER_DOC = {
    'issuer': 'https://app.impact.com',
    'authorization_endpoint': 'https://app.impact.com/oauth2/authorize',
    'token_endpoint': 'https://app.impact.com/oauth2/token',
    'registration_endpoint': REGISTER_URL,
    'grant_types_supported': ['authorization_code', 'client_credentials', 'refresh_token'],
    'token_endpoint_auth_methods_supported': ['client_secret_basic', 'client_secret_post', 'none'],
    'code_challenge_methods_supported': ['S256'],
}
PUBLIC_ADDRESSES = {'151.101.1.1'}
IMPACT_DNS = {'app.impact.com': PUBLIC_ADDRESSES}


def unauthorized(hint=HINT_URL, final_url=None):
    """A 401 whose WWW-Authenticate header points at `hint`."""
    return FakeResponse(
        401,
        {'message': 'Unauthorized'},
        {'www-authenticate': f'Bearer resource_metadata="{hint}"'},
        url=final_url,
    )


def impact_pages(resource_doc=None, hint=HINT_URL):
    """GET answers for the hint and the authorization server; any other URL is a 404."""
    doc = dict(RESOURCE_DOC) if resource_doc is None else resource_doc
    return {hint: FakeResponse(200, doc), AUTH_SERVER_URL: FakeResponse(200, dict(AUTH_SERVER_DOC))}


def make_http(pages, post_reply=None, register_reply=None):
    """Return an AsyncClient stand-in plus the list it logs (method, url, kwargs) into.

    GETs are answered from `pages` (404 otherwise). A POST to REGISTER_URL gets `register_reply`
    (404 if none), every other POST gets `post_reply` or an empty JSON-RPC result.
    """
    requests = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            requests.append(('GET', url, kwargs))
            return pages.get(url) or FakeResponse(404)

        async def post(self, url, **kwargs):
            requests.append(('POST', url, kwargs))
            if url == REGISTER_URL:
                return register_reply or FakeResponse(404)
            reply = post_reply or FakeResponse(200, {'jsonrpc': '2.0', 'id': 1, 'result': {}})
            if reply.url is None:
                # Nothing redirected, so the reply came from the URL that was asked.
                reply.url = url
            return reply

    return FakeClient, requests


def make_dns(table):
    """Return an async resolver answering from `table`, plus the list of hosts it was asked."""
    asked = []

    async def resolve(host):
        asked.append(host)
        if host not in table:
            raise OSError('no such host')
        return set(table[host])

    return resolve, asked


def run_discover(pages, url=MCP_URL, post_reply=None, dns=None):
    client, requests = make_http(pages, post_reply)
    resolve, asked = make_dns(IMPACT_DNS if dns is None else dns)
    with (
        patch.object(oauth_mcp.httpx, 'AsyncClient', client),
        patch.object(oauth_mcp, '_resolve', resolve),
    ):
        found = asyncio.run(oauth_mcp._discover(url))
    return found, requests, asked


def touched(requests, url, method=None):
    return any(u == url and (method is None or m == method) for m, u, _ in requests)


IMPACT_PAGES = impact_pages()

# 1. The impact.com setup as served.
found, requests, asked = run_discover(IMPACT_PAGES, post_reply=unauthorized())
check(
    '1. impact.com: sign-in metadata found',
    bool(found) and found.get('token_endpoint') == AUTH_SERVER_DOC['token_endpoint'],
    requests,
)
found = found or {}
check('1. the declared resource comes along', found.get('_prm_resource') == MCP_URL, found)
check(
    '1. the scopes of the protected resource come along',
    found.get('_prm_scopes') == ['mcp:read', 'mcp:write'],
    found,
)
check('1. the hint host was looked up before the fetch', asked == ['app.impact.com'], asked)
hint_fetch_args = [kwargs for m, u, kwargs in requests if m == 'GET' and u == HINT_URL]
check('1. the hint is fetched exactly once', len(hint_fetch_args) == 1, requests)

# 2. The cross-host fetch must not chase redirects.
check(
    '2. the cross-host hint is fetched with follow_redirects=False',
    hint_fetch_args[:1] == [{'follow_redirects': False}],
    hint_fetch_args,
)

# 3. RFC 9728 3.3: the resource in the document must be the URL that was called.
for label, resource in (
    ('another URL on the same host', 'https://mcp.impact.com/other'),
    ('the metadata host', 'https://app.impact.com/'),
    ('missing', None),
):
    doc = {key: value for key, value in RESOURCE_DOC.items() if key != 'resource'}
    if resource is not None:
        doc['resource'] = resource
    found, requests, _ = run_discover(impact_pages(doc), post_reply=unauthorized())
    check(f'3. resource {label}: metadata dropped, nothing found', found is None, found)
    check(
        f'3. resource {label}: the authorization server named in it is never asked',
        not touched(requests, AUTH_SERVER_URL),
        requests,
    )


def discover_with_resource(resource):
    found, _, _ = run_discover(
        impact_pages(dict(RESOURCE_DOC, resource=resource)), post_reply=unauthorized()
    )
    return found


found = discover_with_resource(MCP_URL + '/')
check('3. a trailing slash on resource still matches', bool(found), found)
found = discover_with_resource('HTTPS://MCP.IMPACT.COM/mcp')
check('3. scheme and host compare case-insensitively', bool(found), found)
for label, resource in (
    ('another query', MCP_URL + '?tenant=x'),
    ('path parameters', MCP_URL + ';x'),
    ('two trailing slashes', MCP_URL + '//'),
    ('another path case', 'https://mcp.impact.com/MCP'),
):
    found = discover_with_resource(resource)
    check(f'3. resource with {label}: dropped', found is None, found)

# 4. Hints the cross-host fetch must refuse.
WELL_KNOWN = '/.well-known/oauth-protected-resource'
REFUSED_HINTS = [
    ('http hint', 'http://app.impact.com' + WELL_KNOWN, IMPACT_DNS),
    ('IP literal hint', 'https://151.101.1.1' + WELL_KNOWN, {'151.101.1.1': {'151.101.1.1'}}),
    ('loopback IP literal hint', 'https://127.0.0.1' + WELL_KNOWN, {'127.0.0.1': {'127.0.0.1'}}),
    ('userinfo in hint', 'https://user@app.impact.com' + WELL_KNOWN, IMPACT_DNS),
    ('non-443 port', 'https://app.impact.com:8443' + WELL_KNOWN, IMPACT_DNS),
    ('host resolving to a private address', HINT_URL, {'app.impact.com': {'10.1.2.3'}}),
    ('host resolving to loopback', HINT_URL, {'app.impact.com': {'127.0.0.1'}}),
    (
        'host resolving to link-local (cloud metadata)',
        HINT_URL,
        {'app.impact.com': {'169.254.169.254'}},
    ),
    ('host resolving to IPv6 loopback', HINT_URL, {'app.impact.com': {'::1'}}),
    (
        'host resolving to shared CGNAT space (not private, not global)',
        HINT_URL,
        {'app.impact.com': {'100.64.0.1'}},
    ),
    ('host resolving to IPv6 unique-local', HINT_URL, {'app.impact.com': {'fd00::1'}}),
    (
        'host resolving to a NAT64 address carrying 10.0.0.1',
        HINT_URL,
        {'app.impact.com': {'64:ff9b::a00:1'}},
    ),
    (
        'non-ASCII host',
        'https://b\u00fccher.example' + WELL_KNOWN,
        {'b\u00fccher.example': PUBLIC_ADDRESSES},
    ),
    (
        'host resolving to a public and a private address',
        HINT_URL,
        {'app.impact.com': {'151.101.1.1', '10.0.0.7'}},
    ),
    ('host that does not resolve', HINT_URL, {}),
    ('host resolving to no address at all', HINT_URL, {'app.impact.com': set()}),
]
for label, hint, dns in REFUSED_HINTS:
    found, requests, _ = run_discover(
        impact_pages(hint=hint), post_reply=unauthorized(hint), dns=dns
    )
    check(f'4. {label}: hint not fetched', not touched(requests, hint, 'GET'), requests)
    check(f'4. {label}: nothing found', found is None, found)

found, requests, _ = run_discover(
    IMPACT_PAGES, post_reply=unauthorized(), dns={'app.impact.com': {'64:ff9b::9765:101'}}
)
check('4. NAT64 address carrying a public IPv4 is accepted', bool(found), requests)


async def resolve_too_slowly(host):
    await asyncio.sleep(2)
    return set(PUBLIC_ADDRESSES)


slow_client, slow_requests = make_http(IMPACT_PAGES, unauthorized())
with (
    patch.object(oauth_mcp.httpx, 'AsyncClient', slow_client),
    patch.object(oauth_mcp, '_resolve', resolve_too_slowly),
    patch.object(oauth_mcp, '_RESOLVE_TIMEOUT', 0.05),
):
    found = asyncio.run(oauth_mcp._discover(MCP_URL))
check(
    '4. a lookup slower than the timeout: hint not fetched',
    found is None and not touched(slow_requests, HINT_URL),
    slow_requests,
)
found, requests, asked = run_discover(
    IMPACT_PAGES, url='http://mcp.impact.com/mcp', post_reply=unauthorized()
)
check('4. http MCP url: cross-host hint not fetched', not touched(requests, HINT_URL), requests)
check('4. http MCP url: no address lookup', asked == [], asked)

# 5. A hint on the MCP host itself keeps the old path.
SAME_HOST_HINT = 'https://mcp.example.com/.well-known/oauth-protected-resource/mcp'
same_host_pages = {
    SAME_HOST_HINT: FakeResponse(
        200,
        {
            'resource': 'https://mcp.example.com/mcp',
            'authorization_servers': ['https://id.example.com'],
            'scopes_supported': ['read'],
        },
    ),
    'https://id.example.com/.well-known/oauth-authorization-server': FakeResponse(
        200, dict(AUTH_SERVER_DOC)
    ),
}
found, requests, asked = run_discover(
    same_host_pages,
    url='https://mcp.example.com/mcp',
    post_reply=unauthorized(SAME_HOST_HINT),
    dns={},
)
check('5. same-host hint: found', bool(found) and found.get('_prm_scopes') == ['read'], requests)
check(
    "5. same-host hint: fetched with the client's defaults",
    [kwargs for _, u, kwargs in requests if u == SAME_HOST_HINT] == [{}],
    requests,
)
check('5. same-host hint: no address lookup', asked == [], asked)

# 6. Which scopes each connection level asks for.
NO_LEVEL = object()
TWO_SCOPES = {'_prm_scopes': ['mcp:read', 'mcp:write'], 'scopes_supported': ['openid']}
WALLET = {'scopes_supported': ['perps.trade', 'perps.readonly']}
SCOPE_CASES = [
    ('6. readonly: read scope only', TWO_SCOPES, {}, 'readonly', ['mcp:read']),
    ('6. full: both scopes', TWO_SCOPES, {}, 'full', ['mcp:read', 'mcp:write']),
    ('6. safe: both scopes', TWO_SCOPES, {}, 'safe', ['mcp:read', 'mcp:write']),
    (
        '6. no level given (old callers): both scopes',
        TWO_SCOPES,
        {},
        NO_LEVEL,
        ['mcp:read', 'mcp:write'],
    ),
    (
        '6. readonly, write-only menu: kept so sign-in still works',
        {'_prm_scopes': ['mcp:write']},
        {},
        'readonly',
        ['mcp:write'],
    ),
    (
        '6. readonly: other write spellings dropped',
        {'_prm_scopes': ['files.read', 'files.write', 'write', 'user/write', 'rewrite_rules']},
        {},
        'readonly',
        ['files.read', 'rewrite_rules'],
    ),
    (
        '6. readonly: WWW-Authenticate scope still wins',
        {'_www_scope': 'read', '_prm_scopes': ['mcp:read', 'mcp:write']},
        {},
        'readonly',
        ['read'],
    ),
    (
        '6. readonly: blocked scopes still dropped',
        {'_prm_scopes': ['mcp:read', 'profile', 'mcp:write']},
        {'blocked_scopes': ['profile']},
        'readonly',
        ['mcp:read'],
    ),
    ('6. scope_omit still sends nothing', TWO_SCOPES, {'scope_omit': True}, 'readonly', []),
    (
        '6. readonly: sign-in scopes alone do not count, write menu kept',
        {'_prm_scopes': ['offline_access', 'mcp:write']},
        {},
        'readonly',
        ['offline_access', 'mcp:write'],
    ),
    (
        '6. readonly: sign-in scopes stay next to the read scope',
        {'_prm_scopes': ['openid', 'offline_access', 'mcp:read', 'mcp:write']},
        {},
        'readonly',
        ['openid', 'offline_access', 'mcp:read'],
    ),
    (
        '6. readonly: Telegram Wallet keeps perps.readonly, drops perps.trade',
        WALLET,
        {},
        'readonly',
        ['perps.readonly'],
    ),
    ('6. full: Telegram Wallet keeps both', WALLET, {}, 'full', ['perps.trade', 'perps.readonly']),
    (
        '6. readonly: other write verbs dropped',
        {'_prm_scopes': ['mail.read', 'mail.send', 'orders:manage', 'mcp:admin', 'pay:transfer']},
        {},
        'readonly',
        ['mail.read'],
    ),
    (
        '6. readonly: a read-marked scope takes its whole family',
        {'_prm_scopes': ['perps.readonly', 'perps.execute', 'repo', 'rewrite_rules']},
        {},
        'readonly',
        ['perps.readonly', 'repo', 'rewrite_rules'],
    ),
    (
        '6. readonly: no read scope, unknown names kept',
        {'_prm_scopes': ['repo', 'Mail.ReadWrite']},
        {},
        'readonly',
        ['repo', 'Mail.ReadWrite'],
    ),
    (
        '6. readonly: trade-only menu kept so sign-in still works',
        {'_prm_scopes': ['perps.trade']},
        {},
        'readonly',
        ['perps.trade'],
    ),
]
for label, metadata, connection, level, expected in SCOPE_CASES:
    if level is NO_LEVEL:
        picked = oauth_mcp._pick_scopes(metadata, connection)
    else:
        picked = oauth_mcp._pick_scopes(metadata, connection, level)
    check(label, picked == expected)

# 7. start_auth from a saved connection to the sign-in URL.
CALLBACK = 'https://naota.example.com/connect/oauth/callback'


def begin_sign_in(perm):
    conn_id, error = mcp_store.add_connection(
        'custom', {'label': f'Impact {perm}', 'url': MCP_URL, 'auth': 'oauth', 'perm': perm}
    )
    assert not error, error
    registered = FakeResponse(201, {'client_id': f'dcr-{perm}', 'redirect_uris': [CALLBACK]})
    client, requests = make_http(IMPACT_PAGES, post_reply=unauthorized(), register_reply=registered)
    resolve, _ = make_dns(IMPACT_DNS)
    with (
        patch.object(oauth_mcp.httpx, 'AsyncClient', client),
        patch.object(oauth_mcp, '_resolve', resolve),
    ):
        result = asyncio.run(oauth_mcp.start_auth(conn_id, CALLBACK))
    query = urllib.parse.urlsplit(result.get('url') or '').query
    return result, dict(urllib.parse.parse_qsl(query)), requests


result, params, requests = begin_sign_in('readonly')
check(
    '7. readonly: sign-in URL built',
    result.get('ok') is True
    and result['url'].startswith(AUTH_SERVER_DOC['authorization_endpoint'] + '?'),
    result,
)
check('7. readonly: asks for mcp:read only', params.get('scope') == 'mcp:read', params)
check('7. readonly: resource is the MCP url', params.get('resource') == MCP_URL, params)
check(
    '7. readonly: client from registration, PKCE S256',
    params.get('client_id') == 'dcr-readonly' and params.get('code_challenge_method') == 'S256',
    params,
)
registrations = [
    kwargs.get('json') for m, u, kwargs in requests if m == 'POST' and u == REGISTER_URL
]
check(
    '7. registration names the Naota callback',
    registrations[:1] and registrations[0].get('redirect_uris') == [CALLBACK],
    registrations,
)
result, params, _ = begin_sign_in('full')
check(
    '7. full: keeps both scopes',
    result.get('ok') is True and params.get('scope') == 'mcp:read mcp:write',
    params,
)

# 8. Only a 401 from the URL the owner typed may supply the hint.
found, requests, asked = run_discover(
    IMPACT_PAGES, post_reply=unauthorized(final_url='https://c.attacker.example/mcp')
)
check(
    '8. initialize redirected to another host: hint not fetched',
    found is None and not touched(requests, HINT_URL) and asked == [],
    requests,
)
found, _, _ = run_discover(
    IMPACT_PAGES, post_reply=unauthorized(final_url='https://mcp.impact.com:443/mcp/')
)
check('8. a redirect on the same host and port is fine', bool(found), found)
found, requests, _ = run_discover(
    IMPACT_PAGES, post_reply=unauthorized(final_url='http://mcp.impact.com/mcp')
)
check(
    '8. initialize downgraded to http: hint not fetched',
    found is None and not touched(requests, HINT_URL),
    requests,
)
no_url_reply = FakeResponse(
    401, {}, {'www-authenticate': f'Bearer resource_metadata="{HINT_URL}"'}, url=''
)
found, requests, _ = run_discover(IMPACT_PAGES, post_reply=no_url_reply)
check('8. answer with no URL: hint not fetched', found is None, requests)

# 9. The real resolver, offline.
localhost_addresses = asyncio.run(oauth_mcp._resolve('localhost'))
check(
    '9. real resolver: localhost gives a loopback address',
    bool({'127.0.0.1', '::1'} & set(localhost_addresses)),
    localhost_addresses,
)
localhost_hint_ok = asyncio.run(oauth_mcp._public_https_url('https://localhost' + WELL_KNOWN))
check('9. real resolver: a localhost hint is refused', localhost_hint_ok is False)

module_text = (SERVER / 'oauth_mcp.py').read_text(encoding='utf-8')
check(
    'oauth_mcp.py has no long dash',
    chr(0x2014) not in module_text and chr(0x2013) not in module_text,
)

print('\n' + (f'{len(failed)} FAIL' if failed else 'all ok'))
raise SystemExit(1 if failed else 0)
