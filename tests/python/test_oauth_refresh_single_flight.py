"""An OAuth MCP connection keeps working across a token refresh.

The report: Canva kept losing its connection in the middle of a session, or hung on
"connecting". Four causes were found; each part of this file pins one of the fixes.

1. Several callers close to expiry all refreshed with the same refresh token. Canva's refresh
   tokens are single use, so the second attempt failed and could even revoke the grant. A
   connection now refreshes once and everyone else waits for that result.
2. A refresh forced by a 401 is skipped when some other caller already replaced the token that
   the server rejected.
3. A tool call that comes back 401 refreshes once and is sent again. The server refused before
   doing anything, so repeating it is safe.
4. A new bearer no longer tears down the open MCP session. The spec hash leaves the bearer out
   and the live session just starts sending the new header.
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

failures = []


def check(label, passed, note=''):
    tail = f'  ({note})' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


def save_entry(connection_id, entry):
    tokens = oauth_mcp._load()
    tokens[connection_id] = entry
    oauth_mcp._save(tokens)


def store_tokens(connection_id, access, refresh, expires_in):
    """Record an OAuth sign-in for `connection_id` that ends `expires_in` seconds from now."""
    save_entry(
        connection_id,
        {
            'access_token': secrets_store.encrypt(access),
            'refresh_token': secrets_store.encrypt(refresh),
            'token_endpoint': 'https://auth.example/token',
            'client_id': 'cid',
            'expires_at': time.time() + expires_in,
        },
    )


# Part 1: five callers arriving near expiry cause one refresh, not five.
spent_refresh_tokens = []


async def rotating_refresh(connection_id, entry):
    spent_refresh_tokens.append(secrets_store.decrypt(entry.get('refresh_token', '')))
    # Hold the lock long enough for the other callers to line up behind it.
    await asyncio.sleep(0.05)
    rotated = dict(
        entry,
        access_token=secrets_store.encrypt('tok-2'),
        refresh_token=secrets_store.encrypt('rt-2'),
        expires_at=time.time() + 3600,
    )
    save_entry(connection_id, rotated)
    return rotated


original_refresh = oauth_mcp._refresh
oauth_mcp._refresh = rotating_refresh
oauth_mcp.mcp_store.connection_secrets = lambda _connection_id: {}

# Ten seconds left falls inside the 60-second refresh margin.
store_tokens('c1', 'tok-1', 'rt-1', expires_in=10)


async def five_at_once():
    return await asyncio.gather(*(oauth_mcp.auth_headers('c1') for _ in range(5)))


handed_out = asyncio.run(five_at_once())
check(
    'five callers near expiry: one refresh request',
    spent_refresh_tokens == ['rt-1'],
    spent_refresh_tokens,
)
check(
    'every caller gets the new token',
    all(headers == bearer('tok-2') for headers in handed_out),
    handed_out,
)
check(
    'the rotated refresh token is stored',
    secrets_store.decrypt(oauth_mcp._load()['c1']['refresh_token']) == 'rt-2',
)

# Part 2: a forced refresh goes ahead only if the rejected token is still the stored one.
spent_refresh_tokens.clear()
store_tokens('c2', 'tok-new', 'rt-x', expires_in=3000)


def headers_for(connection_id, **options):
    return asyncio.run(oauth_mcp.auth_headers(connection_id, **options))


already_replaced = headers_for('c2', force=True, rejected='Bearer tok-old')
check(
    '401 on a token someone already replaced: no refresh',
    spent_refresh_tokens == [] and already_replaced == bearer('tok-new'),
    (spent_refresh_tokens, already_replaced),
)
headers_for('c2', force=True, rejected='Bearer tok-new')
check(
    '401 on the stored token: refresh even before expires_at',
    spent_refresh_tokens == ['rt-x'],
    spent_refresh_tokens,
)
spent_refresh_tokens.clear()
headers_for('c2')
check('a fresh token needs no network', spent_refresh_tokens == [], spent_refresh_tokens)
oauth_mcp._refresh = original_refresh


# Part 3: a tool call answered with 401 refreshes once, then runs again.
class FakeHttpSession(mcp_client.McpHttpSession):
    """Answers 401 to every bearer except 'good'. Never opens a socket."""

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


def offline_pool():
    pool = mcp_client.SessionPool()
    pool._make = lambda spec: FakeHttpSession(spec.get('url', ''), spec.get('headers'))
    return pool


CANVA_SPEC = {
    'key': 'canva',
    'transport': 'http',
    'url': 'https://mcp.canva.example/mcp',
    'headers': {},
    'oauth_conn_id': 'canva',
    'label': 'Canva',
}
tool_pool = offline_pool()
auth_calls = []


async def auth_that_refreshes(connection_id, force=False, rejected=''):
    auth_calls.append((connection_id, force, rejected))
    return bearer('good' if force else 'stale')


oauth_mcp.auth_headers = auth_that_refreshes
outcome = asyncio.run(tool_pool.call_tool(CANVA_SPEC, 'generate-design', {'query': 'poster'}))
check('401 then refresh: the call succeeds', outcome == 'design created', outcome)
check(
    'the forced refresh names the rejected bearer',
    ('canva', True, 'Bearer stale') in auth_calls,
    auth_calls,
)
check(
    'the tool ran once with the good token',
    FakeHttpSession.sent.count('Bearer good') == 1,
    FakeHttpSession.sent,
)


async def auth_stuck_on_stale(connection_id, force=False, rejected=''):
    return bearer('stale')


# When the refresh token has been revoked no better token exists; the 401 must surface once.
oauth_mcp.auth_headers = auth_stuck_on_stale
FakeHttpSession.sent = []
outcome = asyncio.run(tool_pool.call_tool(dict(CANVA_SPEC, key='canva2'), 'generate-design', {}))
check(
    'no new token (refresh token revoked): the 401 comes back, no loop',
    str(outcome).startswith('ERROR') and '401' in str(outcome) and len(FakeHttpSession.sent) == 1,
    (outcome, FakeHttpSession.sent),
)

# Part 4: swapping the bearer keeps the session that is already open.
with_first_token = dict(CANVA_SPEC, headers={'Authorization': 'Bearer one'})
with_second_token = dict(CANVA_SPEC, headers={'Authorization': 'Bearer two'})
check(
    'the spec hash ignores the OAuth bearer',
    mcp_client._spec_hash(with_first_token) == mcp_client._spec_hash(with_second_token),
)
check(
    'a non-OAuth header still changes the hash',
    mcp_client._spec_hash(dict(with_first_token, oauth_conn_id=''))
    != mcp_client._spec_hash(dict(with_second_token, oauth_conn_id='')),
)
reuse_pool = offline_pool()
_, earlier = reuse_pool._get(with_first_token)
_, later = reuse_pool._get(with_second_token)
check('same session object after the token changed', earlier is later)
check(
    'and it now sends the new bearer',
    later.base_headers.get('Authorization') == 'Bearer two',
    later.base_headers,
)
oauth_spec = mcp_client._conn_spec({'id': 'x', 'auth': 'oauth', 'url': 'u'})
plain_spec = mcp_client._conn_spec({'id': 'y', 'url': 'u'})
check(
    'the connection spec carries the OAuth id',
    oauth_spec.get('oauth_conn_id') == 'x' and plain_spec.get('oauth_conn_id') == '',
)

if failures:
    print(f'\nFAIL - test_oauth_refresh_single_flight: {len(failures)}: {failures}')
    raise SystemExit(1)
print('\nOK - test_oauth_refresh_single_flight: all pass')
