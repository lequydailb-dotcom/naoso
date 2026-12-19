"""When a sign-in server refuses Naota's public callback, signing in still works via loopback.

Run alone, offline:  python tests/run.py oauth_loopback_paste

From a VPS install: the web sign-in of Webcake Landing (a third-party MCP server) rejected dynamic
client registration for https://<domain>/connect/oauth/callback with invalid_redirect_uri,
"redirect_uris must be a known MCP client callback (claude.ai, chatgpt.com, gemini.google.com,
...) or an http loopback URI". Naota then told the owner, on a Webcake card, that Meta Ads was
still rolling out its beta. The checks:

  1. a refused public callback is registered once more as http://127.0.0.1:<port>, and the
     sign-in asks the owner to paste an address;
  2. the next attempt reuses that client and callback instead of registering again;
  3. pasting the address of the page that failed to load completes the sign-in with the same
     callback and PKCE verifier;
  4. a paste is accepted only for a pending loopback sign-in; a bare or broken one is refused;
  5. a server that also refuses loopback, or has registration switched off, is described as
     such: no Meta wording outside Meta, and the sibling card of the same service (the JWT one)
     is pointed to;
  6. CANARY: a server that accepts the public callback signs in as before, with no paste step.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile
import urllib.parse
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauth-loop-')
os.environ['NAOTA_PORT'] = '7788'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402
import oauth_mcp  # noqa: E402

problems = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        problems.append(label)


MCP_URL = 'https://mcp.webcake-tool.example/mcp'
PUBLIC = 'https://naota.example/connect/oauth/callback'
LOOP = 'http://127.0.0.1:7788/connect/oauth/callback'
REFUSED = {
    'error': 'invalid_redirect_uri',
    'error_description': 'redirect_uris must be a known MCP client callback (claude.ai, chatgpt.com, '
    'gemini.google.com, ...) or an http loopback URI',
}
METADATA = {
    'authorization_endpoint': 'https://id.example/authorize',
    'token_endpoint': 'https://id.example/token',
    'registration_endpoint': 'https://id.example/register',
}


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body
        self.headers = {}

    def json(self):
        return self._body


posted = []


def auth_server(accepts):
    """Build a fake httpx.AsyncClient for an authorization server; `accepts(redirect)` decides
    whether a registration for that redirect address succeeds."""

    class FakeClient:
        def __init__(self, *_args, **_options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, json=None, data=None, headers=None, **_options):
            posted.append((url, json, data))
            if url.endswith('/register'):
                redirect = (json or {}).get('redirect_uris', [''])[0]
                if not accepts(redirect):
                    return FakeResponse(400, REFUSED)
                kind = 'loop' if oauth_mcp.is_loopback(redirect) else 'pub'
                return FakeResponse(201, {'client_id': 'cid-' + kind})
            if url.endswith('/token'):
                return FakeResponse(
                    200, {'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600}
                )
            return FakeResponse(404)

    return FakeClient


async def fixed_metadata(_url):
    return dict(METADATA)


def query_of(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def registered_redirects():
    return [body['redirect_uris'][0] for url, body, _ in posted if url.endswith('/register')]


async def begin_sign_in(connection_id, callback, accepts=oauth_mcp.is_loopback):
    with (
        patch.object(oauth_mcp, '_discover', fixed_metadata),
        patch.object(oauth_mcp.httpx, 'AsyncClient', auth_server(accepts)),
    ):
        reply = await oauth_mcp.start_auth(connection_id, callback)
    return reply, query_of(reply.get('url', ''))


def add_custom(label):
    return mcp_store.add_connection('custom', {'label': label, 'url': MCP_URL, 'auth': 'oauth'})


loopback_samples = ('http://localhost:7777/x', 'http://127.0.0.1/x', 'http://[::1]:7777/x')
check(
    'loopback: localhost, 127.0.0.1 and [::1]',
    all(oauth_mcp.is_loopback(sample) for sample in loopback_samples),
)
check(
    'loopback: a public address is not',
    not oauth_mcp.is_loopback(PUBLIC)
    and not oauth_mcp.is_loopback('http://127.0.0.1.evil.example/x'),
)
check(
    "the loopback callback uses this server's port",
    oauth_mcp.loopback_redirect() == LOOP,
    oauth_mcp.loopback_redirect(),
)
pasted_forms = (
    LOOP + '?code=c1&state=s1',
    'code=c1&state=s1',
    '?state=s1&code=c1',
    '  http://127.0.0.1:7788/connect/oauth/callback?state=s1&code=c1&iss=x  ',
)
for pasted in pasted_forms:
    state, code, error, _ = oauth_mcp.parse_return_address(pasted)
    check(
        f'parse: {pasted.strip()[:40]}',
        state == 's1' and code == 'c1' and not error,
        (state, code, error),
    )
denied = oauth_mcp.parse_return_address(LOOP + '?error=access_denied&error_description=no&state=s9')
check('parse: a provider error is read', denied[2:] == ('access_denied', 'no'))

original_catalog_load = mcp_catalog.load
WEBCAKE_CATALOG = {
    'webcake-landing-web': {
        'id': 'webcake-landing-web',
        'name': 'Webcake Landing (web)',
        'group': 'webcake',
        'auth': {'type': 'oauth'},
    },
    'webcake-landing': {
        'id': 'webcake-landing',
        'name': 'Webcake Landing',
        'group': 'webcake',
        'auth': {'type': 'apikey'},
    },
    'other': {'id': 'other', 'name': 'Other', 'group': 'x', 'auth': {'type': 'apikey'}},
}


def check_refusal_wording():
    """Point 5: the messages shown when the server will not take any callback."""
    mcp_catalog.load = lambda: WEBCAKE_CATALOG
    try:
        web_card = {
            'connector_id': 'webcake-landing-web',
            'connector': {
                'id': 'webcake-landing-web',
                'group': 'webcake',
                'auth': {'type': 'oauth'},
            },
        }
        refused = oauth_mcp._sign_in_refused(web_card, PUBLIC, True, REFUSED['error_description'])
        check(
            'refused callback: says the address is refused, not that DCR is off',
            'địa chỉ quay về' in refused or 'return address' in refused,
            refused,
        )
        check('refused callback: no Meta Ads wording for Webcake', 'Meta' not in refused, refused)
        check(
            'refused callback: names the JWT card of the same service',
            'Webcake Landing' in refused and '(web)' not in refused and 'Other' not in refused,
            refused,
        )
        check(
            "refused callback: keeps the server's own words",
            REFUSED['error_description'] in refused,
            refused,
        )
        no_dcr = oauth_mcp._sign_in_refused(
            {'connector_id': 'custom', 'connector': {}}, PUBLIC, False, ''
        )
        check(
            'DCR off: no Meta wording for another connector',
            'Meta' not in no_dcr and 'DCR' in no_dcr,
            no_dcr,
        )
        meta_ads = oauth_mcp._sign_in_refused(
            {'connector_id': 'meta-ads', 'connector': {}}, PUBLIC, False, ''
        )
        check('DCR off on Meta Ads: the beta note stays', 'Meta Ads' in meta_ads, meta_ads)
        for message in (refused, no_dcr, meta_ads):
            check(
                'no em dash or en dash',
                '\u2014' not in message and '\u2013' not in message,
                message,
            )
    finally:
        mcp_catalog.load = original_catalog_load


async def scenario():
    # Point 1: the public callback is refused, so registration falls back to loopback.
    webcake_id, error = add_custom('Webcake')
    assert not error, error
    posted.clear()
    first, first_query = await begin_sign_in(webcake_id, PUBLIC)
    check(
        'refused public callback: registered again on the loopback address',
        registered_redirects() == [PUBLIC, LOOP],
        registered_redirects(),
    )
    check(
        'the sign-in opens with the loopback client and callback',
        first.get('ok')
        and first_query.get('client_id') == 'cid-loop'
        and first_query.get('redirect_uri') == LOOP,
        (first, first_query),
    )
    check('the dialog is told to ask for the pasted address', first.get('paste') is True, first)
    check(
        'the loopback callback is remembered with the client',
        (oauth_mcp._load().get(webcake_id) or {}).get('loopback_redirect') == LOOP,
    )

    # Point 2: the following attempt reuses the remembered client.
    posted.clear()
    retry, retry_query = await begin_sign_in(webcake_id, PUBLIC)
    check(
        'next try: no new registration, same client and callback, paste again',
        registered_redirects() == []
        and retry_query.get('client_id') == 'cid-loop'
        and retry_query.get('redirect_uri') == LOOP
        and retry.get('paste') is True,
        (registered_redirects(), retry_query, retry),
    )
    on_machine, on_machine_query = await begin_sign_in(
        webcake_id, 'http://localhost:7788/connect/oauth/callback'
    )
    check(
        'a browser on the Naota machine itself needs no paste (the callback reaches Naota)',
        on_machine.get('ok')
        and not on_machine.get('paste')
        and on_machine_query.get('redirect_uri') == LOOP,
        on_machine,
    )
    tunnelled, tunnelled_query = await begin_sign_in(
        webcake_id, 'http://localhost:8080/connect/oauth/callback'
    )
    check(
        'a dashboard tunnelled to another local port still gets the paste box (nothing answers on 7788 there)',
        tunnelled.get('ok')
        and tunnelled.get('paste') is True
        and tunnelled_query.get('redirect_uri') == LOOP,
        tunnelled,
    )

    # Points 3 and 4: pasting the failed page's address completes the sign-in.
    pending_state = retry_query['state']
    check('a pending loopback sign-in awaits a paste', oauth_mcp.awaits_paste(pending_state))
    check('an unknown state does not', not oauth_mcp.awaits_paste('nope'))
    posted.clear()
    with patch.object(oauth_mcp.httpx, 'AsyncClient', auth_server(oauth_mcp.is_loopback)):
        state, code, _, _ = oauth_mcp.parse_return_address(
            LOOP + '?code=the-code&state=' + pending_state
        )
        finished = await oauth_mcp.handle_callback(state, code)
    exchanges = [form for url, _, form in posted if url.endswith('/token')]
    check(
        'the pasted code is exchanged',
        finished.get('ok') and oauth_mcp.status(webcake_id).get('connected'),
        finished,
    )
    check(
        'the exchange names the same loopback callback and the PKCE verifier',
        exchanges
        and exchanges[0].get('redirect_uri') == LOOP
        and exchanges[0].get('code') == 'the-code'
        and exchanges[0].get('code_verifier'),
        exchanges,
    )
    check('a finished sign-in no longer awaits a paste', not oauth_mcp.awaits_paste(pending_state))

    # Point 5: nothing is accepted, or registration is off.
    check_refusal_wording()

    strict_id, _ = add_custom('Strict')
    posted.clear()
    strict, _ = await begin_sign_in(strict_id, PUBLIC, accepts=lambda _redirect: False)
    check(
        'refused on both addresses: an honest error, no sign-in page',
        strict.get('ok') is False
        and not strict.get('url')
        and registered_redirects() == [PUBLIC, LOOP],
        (strict, registered_redirects()),
    )
    check(
        'refused on both: no client is remembered',
        not (oauth_mcp._load().get(strict_id) or {}).get('client_id'),
    )

    # Point 6, CANARY: a server that takes the public callback behaves as it always did.
    open_id, _ = add_custom('Open')
    posted.clear()
    accepted, accepted_query = await begin_sign_in(open_id, PUBLIC, accepts=lambda _redirect: True)
    check(
        'CANARY: an accepted public callback signs in as before, no paste',
        accepted.get('ok')
        and not accepted.get('paste')
        and accepted_query.get('redirect_uri') == PUBLIC
        and registered_redirects() == [PUBLIC],
        (accepted, registered_redirects()),
    )


asyncio.run(scenario())


# The HTTP endpoint and the dashboard dialog.
def read(*parts):
    with open(os.path.join(*parts), encoding='utf-8') as handle:
        return handle.read()


main_py = read(SERVER, 'main.py')
endpoint = main_py[main_py.index('@app.post("/connect/oauth/paste")') :]
endpoint = endpoint[: endpoint.index('\n\n\n')]
check(
    'the paste endpoint only accepts a pending loopback sign-in',
    'oauth_mcp.awaits_paste(state)' in endpoint,
)
check(
    "the paste endpoint shares the callback's follow-up",
    'await _finish_oauth(state, code, error, desc)' in endpoint,
)
check(
    'the paste endpoint is not open without a password (not in the public list)',
    '"/connect/oauth/paste"' not in main_py[: main_py.index('@app.')],
)
console_js = read(ROOT, 'dashboard', 'console.js')
start_calls = console_js.count("postJson('/connect/oauth/start'")
paste_offers = console_js.count('openOauthPaste(node, resp)') - console_js.count(
    'function openOauthPaste(node, resp)'
)
check(
    'every dashboard sign-in start offers the paste box',
    start_calls == paste_offers > 0,
    (start_calls, paste_offers),
)
paste_box = read(ROOT, 'dashboard', 'oauth-paste.js')
index_html = read(ROOT, 'dashboard', 'index.html')
LAZY_BLOCK = r'<script id="naota-lazy" type="application/json">(.*?)</script>'
lazy_groups = json.loads(re.search(LAZY_BLOCK, index_html, re.S).group(1))
html_without_lazy = re.sub(r'<script id="naota-lazy".*?</script>', '', index_html, flags=re.S)
lazy_opener = r"window\.NaotaNapCham\.goi\('oauthpaste', \(\) =>\s*window\.NaotaOauthPaste\.open\("
check(
    'the paste box loads on demand (lazy group oauthpaste), not at start-up',
    any(url.startswith('/static/oauth-paste.js?v=') for url in lazy_groups.get('oauthpaste', []))
    and 'oauth-paste.js' not in html_without_lazy
    and re.search(lazy_opener, console_js) is not None,
)
check(
    'the paste box posts the pasted address and keeps the long explanation behind (i)',
    "postJson('/connect/oauth/paste', { url })" in paste_box
    and "window.NaotaInfo.pair(esc(label('cs.cn_paste_why'))" in paste_box,
)
box_keys = set(re.findall(r"label\('(cs\.cn_paste_\w+)'\)", paste_box))
for lang in ('vi', 'en'):
    strings = json.loads(read(ROOT, 'dashboard', 'i18n', lang + '.json'))
    check(
        f'every paste box string exists in {lang}.json',
        box_keys and all(strings.get(key) for key in box_keys),
        sorted(key for key in box_keys if not strings.get(key)),
    )

print()
if problems:
    print(f'{len(problems)} FAIL')
    sys.exit(1)
print('all ok')
