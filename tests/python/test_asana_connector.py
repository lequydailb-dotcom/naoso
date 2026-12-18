"""The Asana connector signs in to the official MCP V2 with the owner's own MCP app.

    python tests/run.py asana_connector      (no network)

Asana V2 (https://mcp.asana.com/v2/mcp) refuses dynamic client registration, so the card takes the
Client ID and secret of an MCP app that the owner creates once, and goes through the EXPLICIT
OAuth branch with Asana's own endpoints. The token is bound to the resource
https://mcp.asana.com/v2 (without /mcp), which that branch cannot discover, so the catalog declares
it and the authorize request, the code exchange and the refresh must all send it. Asana asks for
no scope parameter. The retired V1 server (https://mcp.asana.com/sse) must not come back."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import urllib.parse
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-asana-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402

_failures = []


def record(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(detail) + ']') if detail and not passed else '')
    )
    if not passed:
        _failures.append(label)


RESOURCE_URL = 'https://mcp.asana.com/v2'
REDIRECT_URI = 'https://naota.example/connect/oauth/callback'


# Part 1: the catalog card.
cat = {
    item['id']: item
    for item in json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))[
        'connectors'
    ]
}
entry = cat.get('asana') or {}
auth_cfg = entry.get('auth') or {}
record('the catalog has an Asana card', bool(entry))
record(
    'it points at the V2 server over HTTP',
    entry.get('url') == 'https://mcp.asana.com/v2/mcp' and entry.get('transport') == 'http',
    entry.get('url'),
)
record(
    'CANARY: the retired V1 SSE server is not used',
    '/sse' not in entry.get('url', '') and entry.get('transport') != 'sse',
    entry.get('url'),
)
record(
    "explicit OAuth with Asana's endpoints",
    auth_cfg.get('type') == 'oauth'
    and auth_cfg.get('authorize_url') == 'https://app.asana.com/-/oauth_authorize'
    and auth_cfg.get('token_url') == 'https://app.asana.com/-/oauth_token',
    auth_cfg.get('authorize_url'),
)
record(
    'the resource is declared', auth_cfg.get('resource') == RESOURCE_URL, auth_cfg.get('resource')
)
record('no scopes are asked for', not auth_cfg.get('scopes'), auth_cfg.get('scopes'))
record(
    'the owner pastes client_id and client_secret',
    [f.get('key') for f in auth_cfg.get('fields') or []] == ['client_id', 'client_secret'],
)
record(
    "a wizard step copies Naota's redirect URL",
    any(s.get('copy') == 'redirect' for s in auth_cfg.get('steps') or []),
)
record('starts at read-only', entry.get('default_perm') == 'readonly', entry.get('default_perm'))
record('the logo file exists', (ROOT / 'dashboard' / 'logos' / 'asana.svg').exists())

conn_entry = mcp_catalog.get('asana')
record('mcp_catalog loads the card', bool(conn_entry))
for tool, want in (
    ('get_tasks', 'read'),
    ('search_objects', 'read'),
    ('get_me', 'read'),
    ('list_workspaces', 'read'),
    ('create_task', 'write'),
    ('update_tasks', 'write'),
    ('add_comment', 'write'),
    ('delete_task', 'danger'),
    ('remove_followers_for_task', 'danger'),
):
    got = mcp_catalog.classify(conn_entry, tool)
    record(f'{tool} is {want}', got == want, got)
record(
    'read-only blocks creating a task',
    not mcp_catalog.allowed(conn_entry, 'readonly', 'full', 'create_task')[0],
)
record(
    'draft allows creating a task',
    mcp_catalog.allowed(conn_entry, 'safe', 'full', 'create_task')[0],
)
record(
    'CANARY: draft does not reach delete',
    not mcp_catalog.allowed(conn_entry, 'safe', 'full', 'delete_task')[0],
)


# Part 2: the sign-in flow, run against a fake network.
class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.headers = status, body or {}, {}

    def json(self):
        return self._body


POSTED = []


class Client:
    def __init__(self, *entry, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *entry):
        return False

    async def post(self, link, json=None, data=None, headers=None, **k):
        POSTED.append((link, data))
        if link == 'https://app.asana.com/-/oauth_token':
            return FakeResp(
                200, {'access_token': 'at-1', 'refresh_token': 'rt-1', 'expires_in': 3600}
            )
        return FakeResp(404)

    async def get(self, link, **k):
        POSTED.append((link, None))
        return FakeResp(404)


def q_of(link):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(link).query))


async def flow():
    conn_key, add_err = mcp_store.add_connection(
        'asana', {'fields': {'client_id': 'app-123', 'client_secret': 'sec-xyz'}}
    )
    record('a connection is added from the card', not add_err, add_err)
    with patch.object(oauth_mcp.httpx, 'AsyncClient', Client):
        started = await oauth_mcp.start_auth(conn_key, REDIRECT_URI)
        record(
            "start_auth opens Asana's authorize page",
            started.get('ok')
            and started.get('url', '').startswith('https://app.asana.com/-/oauth_authorize?'),
            started,
        )
        query = q_of(started.get('url', ''))
        record("the owner's client_id is used", query.get('client_id') == 'app-123', query)
        record(
            'the authorize request names the resource', query.get('resource') == RESOURCE_URL, query
        )
        record('no scope parameter is sent', 'scope' not in query, query)
        record('PKCE is used', query.get('code_challenge_method') == 'S256', query)
        record('no discovery or registration call was made', not POSTED, POSTED)
        callback_result = await oauth_mcp.handle_callback(query.get('state'), 'code-1')
        record('the callback stores a token', callback_result.get('ok'), callback_result)
        token_posts = [
            form
            for (posted_url, form) in POSTED
            if posted_url == 'https://app.asana.com/-/oauth_token'
        ]
        record(
            'the code exchange sends the secret and the resource',
            token_posts
            and token_posts[0].get('client_secret') == 'sec-xyz'
            and token_posts[0].get('resource') == RESOURCE_URL,
            token_posts,
        )
        ent = oauth_mcp._load().get(conn_key) or {}
        POSTED.clear()
        await oauth_mcp._refresh(conn_key, ent)
        refresh_posts = [
            form
            for (posted_url, form) in POSTED
            if posted_url == 'https://app.asana.com/-/oauth_token'
        ]
        record(
            'the refresh sends the secret and the same resource',
            refresh_posts
            and refresh_posts[0].get('grant_type') == 'refresh_token'
            and refresh_posts[0].get('client_secret') == 'sec-xyz'
            and refresh_posts[0].get('resource') == RESOURCE_URL,
            refresh_posts,
        )

    # Canary: an explicit card without `resource` (Google) must still send none, so adding Asana's
    # audience binding did not leak into other connectors.
    g, add_err = mcp_store.add_connection(
        'google-calendar', {'fields': {'client_id': 'g-1', 'client_secret': 'g-s'}}
    )
    record('CANARY: Google card still added', not add_err, add_err)
    with patch.object(oauth_mcp.httpx, 'AsyncClient', Client):
        started_b = await oauth_mcp.start_auth(g, REDIRECT_URI)
    record(
        'CANARY: an explicit card without resource sends none',
        started_b.get('ok') and 'resource' not in q_of(started_b['url']),
        started_b,
    )


asyncio.run(flow())

if _failures:
    print(f'\n{len(_failures)} FAIL')
    sys.exit(1)
print('\nOK - test_asana_connector: all passed')
