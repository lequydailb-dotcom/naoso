"""OAuth discovery must locate the sign-in server of an MCP that sends no WWW-Authenticate hint.

    python tests/run.py mcp_oauth_prm_probe      (no network)

CapCut is the case that broke. `oauth_mcp._discover` only learned the protected resource
metadata (RFC 9728) from the `resource_metadata` hint inside a 401 `WWW-Authenticate` header.
CapCut answers `initialize` with a plain 200, so no issuer was ever found, every URL guessed from
the MCP address returned 404, and the card reported missing `.well-known` metadata. The metadata
does exist, at the path-inserted RFC 9728 URI that the MCP auth spec (2025-06-18) asks clients
to probe.

What is pinned, using the URLs the reporter confirmed:
  1. without a hint the path-inserted URI is probed, the issuer is read, and its metadata comes
     back together with the scopes
  2. when the path-inserted URI is absent, the root RFC 9728 URI is tried next
  3. until an issuer is known, every request stays on the MCP url's own origin
  4. a server that does send a hint is read from that hint and is never probed
  5. if nothing is published anywhere the result is still None
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-oauth-prm-'))

import oauth_mcp  # noqa: E402

failed = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failed.append(name)


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = {} if body is None else body

    def json(self):
        return self._payload


CAPCUT_MCP = 'https://www.capcut.com/api/external_mcp'
CAPCUT_RESOURCE_META = (
    'https://www.capcut.com/.well-known/oauth-protected-resource/api/external_mcp'
)
CAPCUT_ISSUER_META = (
    'https://www.capcut.com/.well-known/oauth-authorization-server/api/external_mcp/oauth'
)
ROOT_RESOURCE_META = 'https://www.capcut.com/.well-known/oauth-protected-resource'

ISSUER_METADATA = {
    'authorization_endpoint': 'https://www.capcut.com/api/external_mcp/oauth/authorize',
    'token_endpoint': 'https://www.capcut.com/api/external_mcp/oauth/token',
    'registration_endpoint': 'https://www.capcut.com/api/external_mcp/oauth/register',
    'code_challenge_methods_supported': ['S256'],
}
CAPCUT_RESOURCE = {
    'resource': CAPCUT_MCP,
    'authorization_servers': ['https://www.capcut.com/api/external_mcp/oauth'],
    'scopes_supported': ['capcut:mcp'],
}


def make_http_client(get_routes, post_reply=None):
    """Return an AsyncClient stand-in plus the log of (method, url) it was asked for.

    GET answers come from `get_routes` (url -> FakeResponse); any other url is a 404.
    """
    request_log = []
    default_post = FakeResponse(200, {'jsonrpc': '2.0', 'id': 1, 'result': {}})

    class StubClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            request_log.append(('POST', url))
            return post_reply or default_post

        async def get(self, url, **kwargs):
            request_log.append(('GET', url))
            return get_routes.get(url) or FakeResponse(404)

    return StubClient, request_log


def run_discovery(get_routes, url=CAPCUT_MCP, post_reply=None):
    stub, request_log = make_http_client(get_routes, post_reply)
    with patch.object(oauth_mcp.httpx, 'AsyncClient', stub):
        found = asyncio.run(oauth_mcp._discover(url))
    return found, request_log


def issuer_answer():
    return FakeResponse(200, dict(ISSUER_METADATA))


# Case 1: CapCut exactly as it behaves today.
meta, log = run_discovery(
    {CAPCUT_RESOURCE_META: FakeResponse(200, CAPCUT_RESOURCE), CAPCUT_ISSUER_META: issuer_answer()}
)
check(
    '1. CapCut: the sign-in metadata is found',
    bool(meta) and meta.get('token_endpoint') == ISSUER_METADATA['token_endpoint'],
    log,
)
check(
    '1. scopes of the protected resource are carried along',
    (meta or {}).get('_prm_scopes') == ['capcut:mcp'],
    meta,
)
check(
    '1. the declared resource is carried along',
    (meta or {}).get('_prm_resource') == CAPCUT_MCP,
    meta,
)
get_urls = [url for method, url in log if method == 'GET']
check(
    '1. the path-inserted RFC 9728 URI is the first GET',
    get_urls[:1] == [CAPCUT_RESOURCE_META],
    get_urls,
)

# Case 2: only the root metadata document exists.
meta, log = run_discovery(
    {ROOT_RESOURCE_META: FakeResponse(200, CAPCUT_RESOURCE), CAPCUT_ISSUER_META: issuer_answer()}
)
check(
    '2. the root RFC 9728 URI is used as the fallback',
    bool(meta) and meta.get('_prm_scopes') == ['capcut:mcp'],
    log,
)

# Case 3: reuse case 2's log; everything asked before the issuer must stay on capcut.com.
urls_before_issuer = []
for _method, url in log:
    if url == CAPCUT_ISSUER_META:
        break
    urls_before_issuer.append(url)
check(
    "3. every request before the issuer is on the MCP url's origin",
    all(url.startswith('https://www.capcut.com/') for url in urls_before_issuer),
    urls_before_issuer,
)

# Case 4: a WWW-Authenticate hint is still honoured and no probing happens.
HINT_URL = 'https://mcp.example.com/meta/prm'
EXAMPLE_MCP = 'https://mcp.example.com/mcp'
challenge = FakeResponse(
    401, headers={'www-authenticate': f'Bearer resource_metadata="{HINT_URL}"'}
)
hinted_resource = {'resource': EXAMPLE_MCP, 'authorization_servers': ['https://id.example.com']}
meta, log = run_discovery(
    {
        HINT_URL: FakeResponse(200, hinted_resource),
        'https://id.example.com/.well-known/oauth-authorization-server': issuer_answer(),
    },
    url=EXAMPLE_MCP,
    post_reply=challenge,
)
check('4. the hint is followed', bool(meta) and meta.get('_prm_resource') == EXAMPLE_MCP, log)
check(
    '4. no RFC 9728 probing once the hint works',
    not any('oauth-protected-resource' in url for _method, url in log),
    log,
)

# Case 5: no metadata published at all.
meta, _log = run_discovery({})
check('5. nothing published: the result is None', meta is None, meta)

module_text = (ROOT / 'server' / 'oauth_mcp.py').read_text(encoding='utf-8')
check(
    'oauth_mcp.py contains no long dash',
    chr(0x2014) not in module_text and chr(0x2013) not in module_text,
)

if failed:
    raise SystemExit(f'{len(failed)} check(s) failed: {failed}')
print('all ok')
