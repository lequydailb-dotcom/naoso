"""Google Maps card: Naota reaches Google's Maps Grounding Lite MCP server with an API key.

    python tests/run.py google_maps_connector      (offline: an httpx stand-in plays the server)

The live server (https://mapstools.googleapis.com/mcp) expects the key in X-Goog-Api-Key. tools/list replies
even with NO key, so any check that stops at listing tools turns green whatever the key is. The card's
real call (`validate`) therefore has to run in three places:
  - Connect, and Test the connection (/connect/test);
  - Save and check after the key is changed (/connect/health/check);
  - the status light: once the real call refused a key it stays red, and the 10-minute ping does not
    paint it green again while that key is unchanged.
The stand-in replies the way the live server did: tools/list for anyone, and a call with a bad key as
HTTP 400 with {"result": {"isError": true, "content": [{"text": "API key not valid..."}]}}.
Each tool Google exposes there is read-only (fixture captured from the live server), so Read only suffices.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-maps-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
import main  # noqa: E402
import connect_health  # noqa: E402
import localefmt  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_store  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def expect(label, passed, detail=''):
    tail = '  [' + str(detail)[:400] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


def read_json(*parts):
    return json.loads(ROOT.joinpath(*parts).read_text(encoding='utf-8'))


MAPS_URL = 'https://mapstools.googleapis.com/mcp'
LIVE_TOOLS = read_json('tests', 'python', 'fixtures', 'google_maps_tools.json')['tools']
KEY_OK, KEY_WRONG = 'AIzaGOOD', 'AIzaBAD'
REFUSED = 'API key not valid. Please pass a valid API key.'

# ---- 1. what the catalog card declares
cards = {c['id']: c for c in read_json('system', 'mcp-catalog.json')['connectors']}
card = cards.get('google-maps') or {}
auth = card.get('auth') or {}
steps = auth.get('steps') or []
expect('a Google Maps card exists in the catalog', bool(card))
expect(
    "the card targets Google's own server over HTTP",
    card.get('url') == MAPS_URL and card.get('transport') == 'http',
    card.get('url'),
)
expect(
    'one field, holding an API key',
    auth.get('type') == 'apikey'
    and [f.get('key') for f in auth.get('fields') or []] == ['api_key'],
)
expect(
    'the key is sent as the X-Goog-Api-Key header',
    (auth.get('fields') or [{}])[0].get('header') == 'X-Goog-Api-Key: {api_key}',
)
expect(
    'the default permission is read-only',
    card.get('default_perm') == 'readonly',
    card.get('default_perm'),
)
icons = (ROOT / 'dashboard' / 'icons.manifest.json').read_text(encoding='utf-8')
expect(
    'its icon is shipped with the dashboard',
    '"' + card.get('icon', '') + '"' in icons,
    card.get('icon'),
)
# With steps present the connect dialog shows them IN PLACE of the guide, next to the risk box, so
# everything the owner needs to know has to be there and not just in the guide.
step_text = ' '.join(s.get('text', '') for s in steps)
expect('one wizard step says billing must be switched on', 'Billing' in step_text)
expect(
    'one wizard step links directly to the API that has to be enabled',
    any('apis/library/mapstools.googleapis.com' in s.get('link', '') for s in steps),
)
expect(
    'one wizard step warns a restricted key has to allow this API',
    'API restrictions' in step_text and 'từ chối' in step_text,
)
expect(
    'one wizard step gives the gcloud way as a fallback',
    'gcloud beta services mcp enable mapstools.googleapis.com' in step_text,
)
risk = card.get('risk', '')
expect(
    'the always-visible risk box mentions cost and Experimental',
    'phí' in risk and 'Experimental' in risk,
    risk,
)

spec = mcp_catalog.get('google-maps')
expect('mcp_catalog can load the card', bool(spec))
headers = mcp_catalog.build_headers(spec, {'api_key': 'AIzaTEST'})
expect('the headers come from the key', headers == {'X-Goog-Api-Key': 'AIzaTEST'}, headers)

# ---- 2. each tool Google exposes is classified deliberately
declared = set((spec.get('tool_meta') or {}).get('read') or [])
expect(
    'tool_meta names exactly the tools seen live',
    declared == set(LIVE_TOOLS),
    sorted(declared ^ set(LIVE_TOOLS)),
)
for tool_name, meta in LIVE_TOOLS.items():
    kind = mcp_catalog.classify(spec, tool_name)
    expect(
        f'{tool_name}: read-only per Google, and classified as read',
        meta['read_only'] and kind == 'read',
        kind,
    )
    expect(
        f'{tool_name} is allowed at Read only',
        mcp_catalog.allowed(spec, 'readonly', 'full', tool_name)[0],
    )
expect(
    'CANARY: a tool whose name sounds like a write is not read, so Read only stops it',
    mcp_catalog.classify(spec, 'delete_place') != 'read'
    and not mcp_catalog.allowed(spec, 'readonly', 'full', 'delete_place')[0],
)

probe = spec.get('validate') or {}
probe_tool = probe.get('tool')
expect(
    'validate uses a read tool the server really has',
    probe_tool in LIVE_TOOLS and mcp_catalog.classify(spec, probe_tool or '') == 'read',
    probe_tool,
)
required = (LIVE_TOOLS.get(probe_tool) or {}).get('required') or ['?']
probe_args = probe.get('args') or {}
expect('validate passes every required argument', all(k in probe_args for k in required), required)
expect(
    'every query carries the text that resolve_names needs',
    all(
        isinstance(q, dict) and str(q.get('text', '')).strip()
        for q in probe_args.get('queries') or [None]
    ),
)

# ---- 3. the real path, against a stand-in of the server
traffic = []  # (JSON-RPC method or tool name, key header)
project = {'billing': True}  # what the owner fixes on the Google side without a new key


def rpc(body, status=200, **payload):
    return httpx.Response(status, json={'id': body['id'], 'jsonrpc': '2.0', **payload})


def fake_maps(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content or b'{}')
    method = body.get('method')
    key = request.headers.get('x-goog-api-key', '')
    if method == 'initialize':
        return rpc(
            body,
            result={
                'capabilities': {'tools': {'listChanged': False}},
                'protocolVersion': '2025-06-18',
                'serverInfo': {'name': 'StatelessServer', 'version': 'x'},
            },
        )
    if 'id' not in body:  # notifications/initialized
        return httpx.Response(202)
    if method == 'tools/list':
        traffic.append(('tools/list', key))
        listing = [
            {'name': n, 'inputSchema': {'type': 'object'}, 'annotations': {'readOnlyHint': True}}
            for n in LIVE_TOOLS
        ]
        return rpc(body, result={'tools': listing})
    if method != 'tools/call':
        return httpx.Response(400)
    called = (body.get('params') or {}).get('name')
    traffic.append((called, key))
    if called not in LIVE_TOOLS:
        return rpc(
            body,
            error={'code': -32602, 'message': 'Tools Call name is not found in the list of tools'},
        )
    if key != KEY_OK or not project['billing']:
        return rpc(
            body, 400, result={'content': [{'text': REFUSED, 'type': 'text'}], 'isError': True}
        )
    hit = '{"results": [{"entity": {"displayName": "Hoan Kiem Lake"}}]}'
    return rpc(body, result={'content': [{'type': 'text', 'text': hit}]})


original_init = mcp_client.McpHttpSession.__init__


def routed_init(self, url, headers=None):
    original_init(self, url, headers)
    expect('each session is opened against the Maps address', url == MAPS_URL, url)
    self._client = httpx.AsyncClient(transport=httpx.MockTransport(fake_maps), timeout=10)


mcp_client.McpHttpSession.__init__ = routed_init

api = TestClient(main.app, base_url='http://127.0.0.1:8080')
same_origin = {'origin': 'http://127.0.0.1:8080'}
ok_id, _ = mcp_store.add_connection('google-maps', {'label': 'good', 'fields': {'api_key': KEY_OK}})
bad_id, _ = mcp_store.add_connection(
    'google-maps', {'label': 'bad', 'fields': {'api_key': KEY_WRONG}}
)
expect('both connections are created from keys', bool(ok_id and bad_id))


def hit(path, cid):
    return api.post(path, json={'id': cid}, headers=same_origin).json()


def lamp(cid):
    return connect_health.snapshot().get(cid) or {}


def sweep(cid):
    return asyncio.run(connect_health.check_by_id(cid))


def probe_calls():
    return sum(1 for entry in traffic if entry[0] == probe['tool'])


res = hit('/connect/test', ok_id)
expect('right key: Test comes back green', res.get('ok') is True, res)
expect('right key: the six tools are all counted', res.get('tools') == 6, res.get('tools'))
expect(
    'the key header was sent both on tools/list AND on the call',
    ('tools/list', KEY_OK) in traffic and (probe['tool'], KEY_OK) in traffic,
    traffic,
)
expect('right key: the light is green', lamp(ok_id).get('ok') is True, lamp(ok_id))

res = hit('/connect/test', bad_id)
err = res.get('error', '')
expect(
    'wrong key: Test is red even though tools/list replied',
    res.get('ok') is False and ('tools/list', KEY_WRONG) in traffic,
    res,
)
expect(
    'wrong key: the message is about the key, not a JSON dump',
    'API key' in err and '{"id"' not in err and 'jsonrpc' not in err,
    err,
)
expect(
    'wrong key: the message points to where it is fixed (Credentials page)',
    'Credentials' in err,
    err,
)


class FakeResponse:
    text = ''

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


tool_error = {
    'id': 1,
    'jsonrpc': '2.0',
    'result': {'isError': True, 'content': [{'type': 'text', 'text': REFUSED}]},
}
summary = mcp_client.McpHttpSession._tom_tat_loi(FakeResponse(tool_error))
expect(
    'an HTTP error wrapping a tool result is summarised by its sentence',
    summary == REFUSED,
    summary,
)
expect(
    'a JSON-RPC error still takes precedence',
    mcp_client.McpHttpSession._tom_tat_loi(FakeResponse({'error': {'message': 'boom'}})) == 'boom',
)
red = lamp(bad_id)
expect(
    'wrong key: the light goes red along with it (Test no longer paints it green)',
    red.get('ok') is False and red.get('kind') == 'auth',
    red,
)
expect('the light shows that same diagnosis', red.get('message') == err, red)
expect('the light holds no internal key signature', 'key_failed' not in red)

state = sweep(bad_id)
expect('the 10-minute ping leaves a refused key red', state.get('ok') is False, state)
connect_health.forget(bad_id)
state = sweep(bad_id)
expect(
    'CANARY: with no real call, the ping by itself goes green on the wrong key',
    state.get('ok') is True,
    state,
)

# Save and check after changing the key (Reconnect / change key dialog in the account menu).
res = hit('/connect/health/check', bad_id)
expect(
    'Save and check on a wrong key: red, and it says why',
    res.get('ok') is False and 'API key' in res.get('message', ''),
    res,
)
mcp_store.update_connection(bad_id, {'fields': {'api_key': KEY_OK}})
calls_before = probe_calls()
res = hit('/connect/health/check', bad_id)
expect('Save and check on the corrected key: green', res.get('ok') is True, res)
expect('the real call was made with the new key', probe_calls() == calls_before + 1, traffic[-3:])
expect('the light is back to green', lamp(bad_id).get('ok') is True, lamp(bad_id))

# Key unchanged, fault on the project side (billing off, API not enabled): after the owner fixes it
# there, Test makes the light green again. Since the key did not change, only a passing Test can lift
# the red that the sweep has been told to keep.
project['billing'] = False
res = hit('/connect/test', ok_id)
expect(
    'unchanged key, project side broken: Test is red',
    res.get('ok') is False and lamp(ok_id).get('ok') is False,
    res,
)
expect('and the sweep leaves it red', sweep(ok_id).get('ok') is False)
project['billing'] = True
res = hit('/connect/test', ok_id)
expect('project side repaired, same key: Test is green', res.get('ok') is True, res)
expect('and the light turns green again', lamp(ok_id).get('ok') is True, lamp(ok_id))
expect('and the following sweep keeps it green', sweep(ok_id).get('ok') is True)

# If the server renames the tool the card probes with, a good key still has to connect, not get blamed.
kept_tool = spec['validate']['tool']
spec['validate']['tool'] = 'resolve_names_renamed'
try:
    mark = len(traffic)
    res = hit('/connect/test', ok_id)
finally:
    spec['validate']['tool'] = kept_tool
expect('a renamed probe tool does not stop a good key', res.get('ok') is True, res)
expect(
    'and the tool that is gone never gets called',
    not any(entry[0] == 'resolve_names_renamed' for entry in traffic[mark:]),
    traffic[mark:],
)

mcp_client.McpHttpSession.__init__ = original_init

# ---- 4. English
lang = localefmt.dat_ngon_ngu_yeu_cau('en')
try:
    shown = {c['id']: c for c in mcp_catalog.public_catalog()}.get('google-maps') or {}
finally:
    localefmt.bo_ngon_ngu_yeu_cau(lang)
desc = shown.get('description', '')
expect(
    'English: the description comes translated',
    desc.startswith('Google Maps right in chat'),
    desc[:60],
)
expect(
    'English: the risk box comes translated',
    shown.get('risk', '').startswith('Every Maps tool'),
    shown.get('risk', '')[:60],
)
expect(
    'English: the field placeholder comes translated',
    (shown.get('fields') or [{}])[0].get('placeholder') == 'e.g. AIzaSy...',
)
en_steps = shown.get('steps') or []
expect(
    'English: each wizard step comes translated',
    len(en_steps) == len(steps)
    and all(
        s.get('text') and s.get('link_label') and 'gcloud' not in s.get('link_label', '')
        for s in en_steps
    )
    and 'gcloud beta services mcp enable' in ' '.join(s.get('text', '') for s in en_steps),
)

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nOK - test_google_maps_connector: all passed')
