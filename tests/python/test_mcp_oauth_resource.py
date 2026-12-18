"""OAuth for a custom MCP names the canonical resource and is honest about a shared DCR client.

    python tests/run.py mcp_oauth_resource      (no network)

Found with the official Spacemail MCP. The server lives at https://mcp.spacemail.com/mcp, but its
protected resource metadata (RFC 9728) declares the resource https://mcp.spacemail.com/. Naota
sent the transport URL as the RFC 8707 `resource`, and the authorization server answered
invalid_target. Its dynamic client registration also hands out a shared client
("starlight.mcp") whose callback allowlist lacks Naota's callback, so the provider's sign-in
page fails and never returns to Naota.

Guarded here:
  1. canonical_resource uses the declared resource only when it covers the MCP URL (same
     origin, path prefix).
  2. _discover keeps the declared resource; start_auth sends it, and both the code exchange and
     the refresh send the same value.
  3. A registration answer whose redirect_uris lack Naota's callback stops before the sign-in
     page with an honest error.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import urllib.parse
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauth-resource-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import oauth_mcp  # noqa: E402
import mcp_store  # noqa: E402
import secrets_store  # noqa: E402

_fails = []


def check(label, passed, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        _fails.append(label)


MCP_URL = 'https://mcp.spacemail.com/mcp'
DECLARED = 'https://mcp.spacemail.com/'
CALLBACK = 'https://naota.example/connect/oauth/callback'
METADATA_URL = 'https://mcp.spacemail.com/.well-known/oauth-protected-resource'
AUTH_SERVER = 'https://id.example'

# == 1. canonical_resource ==
canonical = oauth_mcp.canonical_resource
for label, mcp_url, declared, expected in (
    ('the declared origin resource covers /mcp', MCP_URL, DECLARED, DECLARED),
    (
        'a declared resource without a trailing slash still covers /mcp',
        MCP_URL,
        'https://mcp.spacemail.com',
        'https://mcp.spacemail.com',
    ),
    ('a declared resource equal to the URL is kept', MCP_URL, MCP_URL, MCP_URL),
    ('CANARY: no declared resource falls back to the URL', MCP_URL, '', MCP_URL),
    (
        'another host is refused (the grant must not name another site)',
        MCP_URL,
        'https://evil.example/',
        MCP_URL,
    ),
    ('another scheme is refused', MCP_URL, 'http://mcp.spacemail.com/', MCP_URL),
    ('a sibling path is refused', MCP_URL, 'https://mcp.spacemail.com/other', MCP_URL),
    (
        'a path that only shares a prefix is refused',
        'https://h.example/mcpx',
        'https://h.example/mcp',
        'https://h.example/mcpx',
    ),
    ('a fragment is dropped', MCP_URL, 'https://mcp.spacemail.com/#x', DECLARED),
    (
        'host case does not matter',
        MCP_URL,
        'https://MCP.Spacemail.com/',
        'https://MCP.Spacemail.com/',
    ),
):
    check(label, canonical(mcp_url, declared) == expected)


# == A fake network for the whole OAuth dance ==
class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}

    def json(self):
        return self._body


requests_sent = []  # (method, url, json body, form data)

GET_ANSWERS = {
    METADATA_URL: {'resource': DECLARED, 'authorization_servers': [AUTH_SERVER]},
    AUTH_SERVER + '/.well-known/oauth-authorization-server': {
        'authorization_endpoint': AUTH_SERVER + '/authorize',
        'token_endpoint': AUTH_SERVER + '/token',
        'registration_endpoint': AUTH_SERVER + '/register',
    },
}


def network_with_registration(registration_answer):
    """An httpx.AsyncClient stand in whose /register endpoint returns `registration_answer`."""

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, data=None, headers=None, **k):
            requests_sent.append(('POST', url, json, data))
            if url == MCP_URL:
                challenge = f'Bearer resource_metadata="{METADATA_URL}"'
                return FakeResponse(401, headers={'www-authenticate': challenge})
            if url.endswith('/register'):
                return FakeResponse(201, registration_answer)
            if url.endswith('/token'):
                tokens = {'access_token': 'at-1', 'refresh_token': 'rt-1', 'expires_in': 3600}
                return FakeResponse(200, tokens)
            return FakeResponse(404)

        async def get(self, url, **k):
            requests_sent.append(('GET', url, None, None))
            if url in GET_ANSWERS:
                return FakeResponse(200, GET_ANSWERS[url])
            return FakeResponse(404)

    return patch.object(oauth_mcp.httpx, 'AsyncClient', FakeClient)


def query_of(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def token_requests():
    return [
        form
        for (method, url, _json, form) in requests_sent
        if method == 'POST' and url.endswith('/token')
    ]


def new_oauth_connection(label):
    connection_id, failure = mcp_store.add_connection(
        'custom', {'label': label, 'url': MCP_URL, 'auth': 'oauth'}
    )
    return connection_id, failure


async def oauth_flow():
    # == 2. Discovery keeps the declared resource; authorize, token and refresh all name it ==
    metadata = None
    with network_with_registration({}):
        metadata = await oauth_mcp._discover(MCP_URL)
    check(
        '_discover keeps the declared resource',
        (metadata or {}).get('_prm_resource') == DECLARED,
        metadata,
    )

    connection_id, failure = new_oauth_connection('Mail')
    assert not failure, failure
    with network_with_registration({'client_id': 'own-client', 'redirect_uris': [CALLBACK]}):
        started = await oauth_mcp.start_auth(connection_id, CALLBACK)
        check(
            'start_auth opens the sign-in page',
            started.get('ok') and started.get('url', '').startswith(AUTH_SERVER + '/authorize'),
            started,
        )
        authorize_query = query_of(started.get('url', ''))
        check(
            'the authorize request names the canonical resource',
            authorize_query.get('resource') == DECLARED,
            authorize_query,
        )
        check(
            'the client from DCR is used',
            authorize_query.get('client_id') == 'own-client',
            authorize_query,
        )
        requests_sent.clear()
        callback = await oauth_mcp.handle_callback(authorize_query.get('state'), 'code-1')
        check('the callback stores a token', callback.get('ok'), callback)
        exchange = token_requests()
        check(
            'the code exchange names the same resource',
            exchange and exchange[0].get('resource') == DECLARED,
            exchange,
        )
        stored = oauth_mcp._load().get(connection_id) or {}
        requests_sent.clear()
        await oauth_mcp._refresh(connection_id, stored)
        refresh = token_requests()
        check(
            'the refresh names the same resource',
            refresh
            and refresh[0].get('resource') == DECLARED
            and refresh[0].get('grant_type') == 'refresh_token',
            refresh,
        )

    # == 3. A shared client that does not allow Naota's callback stops before sign-in ==
    shared_id, failure = new_oauth_connection('Mail 2')
    assert not failure, failure
    shared_client = {
        'client_id': 'starlight.mcp',
        'redirect_uris': ['https://provider-app.example/callback'],
    }
    with network_with_registration(shared_client):
        refused = await oauth_mcp.start_auth(shared_id, CALLBACK)
    check(
        'a callback mismatch is reported, no sign-in URL',
        refused.get('ok') is False and not refused.get('url'),
        refused,
    )
    check("the error names Naota's callback", CALLBACK in str(refused.get('error')), refused)
    check(
        'the shared client is not saved for the next attempt',
        (oauth_mcp._load().get(shared_id) or {}).get('client_id', '') == '',
    )
    plain_id, failure = new_oauth_connection('Mail 3')
    with network_with_registration({'client_id': 'c3'}):
        plain = await oauth_mcp.start_auth(plain_id, CALLBACK)
    check(
        'CANARY: a DCR answer without redirect_uris still proceeds',
        plain.get('ok') and query_of(plain['url']).get('client_id') == 'c3',
        plain,
    )


asyncio.run(oauth_flow())
_ = secrets_store

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nOK - test_mcp_oauth_resource: all passed')
