"""An OAuth MCP connection survives its token being refreshed.

Symptom reported: Canva kept dropping its connection mid-session, or sat on "connecting".
There were four causes, and each section below pins one fix:

1. Several callers close to expiry each refreshed with the SAME refresh token. Canva issues
   single-use refresh tokens, so the second attempt failed and could revoke the grant. Now a
   connection refreshes once and the other callers reuse that result.
2. A refresh forced by a 401 is skipped if another caller has already replaced the token
   that was rejected.
3. A tool call answered with 401 refreshes once and is sent again (the server refused before
   doing any work, so a retry is safe).
4. A new bearer no longer tears down the open MCP session: the spec hash ignores it and the
   existing session simply picks up the new header.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauth-refresh-')

import mcp_client  # noqa: E402
import oauth_mcp  # noqa: E402
import secrets_store  # noqa: E402

fails = []


def check(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  ({note})' if note and not passed else ''))
    if not passed:
        fails.append(label)


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


def store_tokens(conn_id, access, refresh, expires_in):
    """Save an OAuth entry for `conn_id` that expires `expires_in` seconds from now."""
    store = oauth_mcp._load()
    store[conn_id] = {
        'access_token': secrets_store.encrypt(access),
        'refresh_token': secrets_store.encrypt(refresh),
        'token_endpoint': 'https://auth.example/token',
        'client_id': 'cid',
        'expires_at': time.time() + expires_in,
    }
    oauth_mcp._save(store)


# ---- 1. Concurrent callers near expiry trigger exactly one refresh --------------------------
refresh_tokens_used = []


async def fake_refresh(conn_id, entry):
    refresh_tokens_used.append(secrets_store.decrypt(entry.get('refresh_token', '')))
    await asyncio.sleep(0.05)  # give the other callers time to queue behind the lock
    rotated = dict(
        entry,
        access_token=secrets_store.encrypt('tok-2'),
        refresh_token=secrets_store.encrypt('rt-2'),
        expires_at=time.time() + 3600,
    )
    store = oauth_mcp._load()
    store[conn_id] = rotated
    oauth_mcp._save(store)
    return rotated


real_refresh = oauth_mcp._refresh
oauth_mcp._refresh = fake_refresh
oauth_mcp.mcp_store.connection_secrets = lambda conn_id: {}

store_tokens('c1', 'tok-1', 'rt-1', expires_in=10)  # within the 60 s refresh margin


async def five_callers_at_once():
    return await asyncio.gather(*(oauth_mcp.auth_headers('c1') for _ in range(5)))


headers_seen = asyncio.run(five_callers_at_once())
check(
    'five callers near expiry: one refresh request',
    refresh_tokens_used == ['rt-1'],
    refresh_tokens_used,
)
check(
    'every caller gets the new token',
    all(headers == bearer('tok-2') for headers in headers_seen),
    headers_seen,
)
check(
    'the rotated refresh token is stored',
    secrets_store.decrypt(oauth_mcp._load()['c1']['refresh_token']) == 'rt-2',
)

# ---- 2. A forced refresh happens only if the rejected token is still the stored one ---------
refresh_tokens_used.clear()
store_tokens('c2', 'tok-new', 'rt-x', expires_in=3000)
headers = asyncio.run(oauth_mcp.auth_headers('c2', force=True, rejected='Bearer tok-old'))
check(
    '401 on a token someone already replaced: no refresh',
    refresh_tokens_used == [] and headers == bearer('tok-new'),
    (refresh_tokens_used, headers),
)
asyncio.run(oauth_mcp.auth_headers('c2', force=True, rejected='Bearer tok-new'))
check(
    '401 on the stored token: refresh even before expires_at',
    refresh_tokens_used == ['rt-x'],
    refresh_tokens_used,
)
refresh_tokens_used.clear()
asyncio.run(oauth_mcp.auth_headers('c2'))
check('a fresh token needs no network', refresh_tokens_used == [], refresh_tokens_used)
oauth_mcp._refresh = real_refresh


# ---- 3. A tool call answered 401 refreshes once and runs again ------------------------------
class FakeHttpSession(mcp_client.McpHttpSession):
    """Rejects any bearer except 'good' with a 401; never touches the network."""

    sent = []

    def __init__(self, url, headers=None):
        super().__init__(url, headers)

    async def ensure_init(self):
        return None

    async def call_tool(self, name, arguments):
        authorization = self.base_headers.get('Authorization', '')
        FakeHttpSession.sent.append(authorization)
        if authorization != 'Bearer good':
            raise mcp_client.McpHttpError('HTTP 401: invalid_token')
        return 'design created'

    async def close(self):
        return None


def fake_pool():
    pool = mcp_client.SessionPool()
    pool._make = lambda spec: FakeHttpSession(spec.get('url', ''), spec.get('headers'))
    return pool


pool = fake_pool()
auth_requests = []


async def auth_that_refreshes(conn_id, force=False, rejected=''):
    auth_requests.append((conn_id, force, rejected))
    return bearer('good' if force else 'stale')


oauth_mcp.auth_headers = auth_that_refreshes
CANVA_SPEC = {
    'key': 'canva',
    'transport': 'http',
    'url': 'https://mcp.canva.example/mcp',
    'headers': {},
    'oauth_conn_id': 'canva',
    'label': 'Canva',
}
result = asyncio.run(pool.call_tool(CANVA_SPEC, 'generate-design', {'query': 'poster'}))
check('401 then refresh: the call succeeds', result == 'design created', result)
check(
    'the forced refresh names the rejected bearer',
    ('canva', True, 'Bearer stale') in auth_requests,
    auth_requests,
)
check(
    'the tool ran once with the good token',
    FakeHttpSession.sent.count('Bearer good') == 1,
    FakeHttpSession.sent,
)


async def auth_that_cannot_refresh(conn_id, force=False, rejected=''):
    return bearer('stale')


oauth_mcp.auth_headers = auth_that_cannot_refresh
FakeHttpSession.sent = []
result = asyncio.run(pool.call_tool(dict(CANVA_SPEC, key='canva2'), 'generate-design', {}))
check(
    'no new token (refresh token revoked): the 401 comes back, no loop',
    str(result).startswith('ERROR') and '401' in str(result) and len(FakeHttpSession.sent) == 1,
    (result, FakeHttpSession.sent),
)

# ---- 4. A new bearer keeps the session that is already open ---------------------------------
spec_token_one = dict(CANVA_SPEC, headers={'Authorization': 'Bearer one'})
spec_token_two = dict(CANVA_SPEC, headers={'Authorization': 'Bearer two'})
check(
    'the spec hash ignores the OAuth bearer',
    mcp_client._spec_hash(spec_token_one) == mcp_client._spec_hash(spec_token_two),
)
check(
    'a non-OAuth header still changes the hash',
    mcp_client._spec_hash(dict(spec_token_one, oauth_conn_id=''))
    != mcp_client._spec_hash(dict(spec_token_two, oauth_conn_id='')),
)
session_pool = fake_pool()
_, session_before = session_pool._get(spec_token_one)
_, session_after = session_pool._get(spec_token_two)
check('same session object after the token changed', session_before is session_after)
check(
    'and it now sends the new bearer',
    session_after.base_headers.get('Authorization') == 'Bearer two',
    session_after.base_headers,
)
check(
    'the connection spec carries the OAuth id',
    mcp_client._conn_spec({'id': 'x', 'auth': 'oauth', 'url': 'u'}).get('oauth_conn_id') == 'x'
    and mcp_client._conn_spec({'id': 'y', 'url': 'u'}).get('oauth_conn_id') == '',
)

if fails:
    print(f'\nFAIL - test_oauth_refresh_single_flight: {len(fails)}: {fails}')
    raise SystemExit(1)
print('\nOK - test_oauth_refresh_single_flight: all pass')
