"""The custom API connector: any REST API plus an API key, reachable from every engine via the hub.

    python tests/run.py http_api_connector     (offline: requests go to an httpx.MockTransport)

The owner asked for this on 15/11/2026, because plenty of tools (POS, CRM, shipping, e-invoicing)
offer a REST API and a key but no MCP server. Until then the choices were a Python plugin, which
had nowhere to keep the key and starts disabled, or the terminal, where the key ends up in the chat.

Guarantees checked here:
- the model never sees the key: the server attaches it and wipes it from every result;
- the key is sent only to the host of the base URL, whether the target is a path, an absolute URL
  or a redirect;
- GET, HEAD and OPTIONS count as reads and everything else needs Full access (hub `call_rules`);
  ways of sneaking a write into a GET, such as a body or a method-override header, are rejected.
"""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile

# Saved API maps are written under this state directory.
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-http-api-'))

import asyncio  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402

import httpx  # noqa: E402

import api_map  # noqa: E402
import api_spec  # noqa: E402
import http_api_mcp as api  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import tool_result_shaper  # noqa: E402
import tool_result_tools  # noqa: E402

failed_names = []


def check(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_names.append(label)


SECRET = 'sk-live-9f8e7d6c5b4a3210'
BEARER = 'Bearer ' + SECRET
BASE_HOST = 'api.shop.example'
sent = []


def fake_server(request: httpx.Request):
    """Stand-in for the remote API; every request it receives is recorded in `sent`."""
    sent.append(request)
    route = request.url.path
    if route == '/v1/orders':
        return httpx.Response(200, json={'orders': [{'id': 1}], 'echo_key': SECRET})
    if route == '/v1/hop':
        return httpx.Response(302, headers={'location': 'https://evil.example/steal'})
    if route == '/v1/hop-local':
        return httpx.Response(302, headers={'location': '/v1/orders'})
    if route == '/v1/big':
        return httpx.Response(200, text='x' * 200_000, headers={'content-type': 'text/plain'})
    if route == '/v1/bin':
        png = b'\x89PNG\r\n' + b'\x00' * 50
        return httpx.Response(200, content=png, headers={'content-type': 'image/png'})
    if route == '/v1/denied':
        return httpx.Response(401, json={'error': 'invalid key'})
    return httpx.Response(200, json={'method': request.method, 'path': route})


api._transport = httpx.MockTransport(fake_server)


def connection(**overrides):
    secrets = {'base_url': 'https://api.shop.example/v1', 'api_key': SECRET}
    secrets.update(overrides)
    return {'secrets': secrets, 'label': 'Shop API'}


def call_tool(tool, args, conn):
    return asyncio.run(api.call(tool, args, conn))


def request(args, conn=None):
    return call_tool('api_request', args, conn or connection())


def latest():
    return sent[-1]


def is_refused_unsent(reply, count_before):
    return reply.startswith('ERROR') and len(sent) == count_before


# Section 1: the server attaches the key, as a Bearer token unless told otherwise.
reply = request({'method': 'GET', 'path': '/orders'})
parsed = json.loads(reply)
check(
    'a GET reports the status and the decoded JSON body',
    parsed.get('status') == 200 and parsed['body']['orders'] == [{'id': 1}],
    reply,
)
check(
    'without an auth style the key goes in Authorization: Bearer',
    latest().headers.get('authorization') == BEARER,
)
check(
    'the path is appended to the base URL',
    str(latest().url) == 'https://api.shop.example/v1/orders',
    str(latest().url),
)
check('a key echoed back by the API is removed from the reply', SECRET not in reply, reply)
check('the reply carries the host, used to label the connection', parsed.get('host') == BASE_HOST)

# Section 2: other places the key can be put.
request({'path': 'orders'}, connection(auth_style='X-API-Key: {key}'))
check(
    'a custom header template with {key}',
    latest().headers.get('x-api-key') == SECRET and 'authorization' not in latest().headers,
)
request({'path': 'orders'}, connection(auth_style='X-Token'))
check('a bare header name carries the key as is', latest().headers.get('x-token') == SECRET)
request(
    {'path': 'orders', 'query': {'api_key': 'model-guess', 'page': 2}},
    connection(auth_style='?api_key={key}'),
)
check(
    'a query-string style sets the key and beats whatever the model passed',
    latest().url.params.get('api_key') == SECRET and latest().url.params.get('page') == '2',
    str(latest().url),
)
reply = request({'path': 'orders'}, connection(auth_style='?api_key={key}'))
check('the reported URL has the query key wiped as well', SECRET not in reply, reply)
request(
    {'path': 'orders'},
    connection(auth_style='Authorization: Basic {key}', api_key='ck_user:cs_secret'),
)
check(
    'Basic auth base64-encodes user:secret',
    latest().headers.get('authorization') == 'Basic Y2tfdXNlcjpjc19zZWNyZXQ=',
    latest().headers.get('authorization'),
)
reply = request(
    {'path': 'orders'},
    connection(extra_headers='X-Shop-Id: 4242\n# a comment\n\nX-Secret: hush-hush-77'),
)
check(
    'the extra headers are attached',
    latest().headers.get('x-shop-id') == '4242'
    and latest().headers.get('x-secret') == 'hush-hush-77',
)
check('values of the extra headers are wiped from the reply', 'hush-hush-77' not in reply)

# Section 3: nothing carrying the key leaves the base host.
before = len(sent)
reply = request({'path': 'https://evil.example/collect'})
check(
    'an absolute URL on a foreign host is rejected before anything is sent',
    is_refused_unsent(reply, before),
    reply,
)
request({'path': 'https://api.shop.example/v1/orders'})
check(
    'an absolute URL on the base host goes through',
    latest().url.host == BASE_HOST and len(sent) == before + 1,
)
before = len(sent)
reply = request({'path': '/hop'})
check(
    'a redirect to a foreign host is not followed',
    len(sent) == before + 1 and json.loads(reply)['status'] == 302,
    reply,
)
check('the reply still shows the foreign Location so the model knows', 'evil.example' in reply)
before = len(sent)
reply = request({'path': '/hop-local'})
check(
    'a redirect within the base host is followed, key included',
    len(sent) == before + 2 and json.loads(reply)['status'] == 200,
    reply,
)
before = len(sent)
reply = request({'path': '//evil.example/x'})
check(
    'a scheme-relative path cannot change the host',
    reply.startswith('ERROR') or sent[-1].url.host == BASE_HOST,
    reply,
)

# Section 4: headers from the model can neither replace auth nor disguise a write.
request({'path': 'orders', 'headers': {'Authorization': 'Bearer stolen', 'X-Request-Id': 'r1'}})
check('the model cannot replace the auth header', latest().headers.get('authorization') == BEARER)
check('harmless model headers are passed along', latest().headers.get('x-request-id') == 'r1')
before = len(sent)
REFUSED_UNSENT = [
    (
        'a method-override header is rejected',
        {'method': 'GET', 'path': 'orders', 'headers': {'X-HTTP-Method-Override': 'DELETE'}},
    ),
    (
        'a GET that carries a body is rejected',
        {'method': 'GET', 'path': 'orders', 'body': {'a': 1}},
    ),
    ('a method outside the known list is rejected', {'method': 'TRACE', 'path': 'orders'}),
    (
        'a header value containing a line break is rejected',
        {'path': 'orders', 'headers': {'X-Bad': 'a\r\nInjected: 1'}},
    ),
]
for label, args in REFUSED_UNSENT:
    reply = request(args)
    check(label, is_refused_unsent(reply, before), reply)

# Section 5: request bodies.
request({'method': 'POST', 'path': 'orders', 'body': {'sku': 'A1', 'qty': 2}})
check(
    'a dict body is sent as JSON',
    latest().method == 'POST'
    and json.loads(latest().content) == {'sku': 'A1', 'qty': 2}
    and latest().headers.get('content-type', '').startswith('application/json'),
)
form_args = {
    'method': 'POST',
    'path': 'orders',
    'body': {'amount': 100, 'currency': 'vnd'},
    'body_format': 'form',
}
request(form_args)
check(
    'body_format=form sends it urlencoded',
    latest().content == b'amount=100&currency=vnd'
    and 'x-www-form-urlencoded' in latest().headers.get('content-type', ''),
)

# Section 6: replies are kept short and truthful.
reply = request({'path': 'big'})
check('an oversized body is cut', len(reply) < 40_000 and 'truncated' in reply.lower(), len(reply))
reply = request({'path': 'bin'})
check(
    'a binary body is summarised rather than pasted',
    'image/png' in reply and '\\u0000' not in reply and 'PNG' not in reply,
    reply[:200],
)
reply = request({'path': 'denied'})
check(
    'a 401 comes back as a normal reply with that status', json.loads(reply)['status'] == 401, reply
)

# Section 7: what counts as a usable base URL.
for bad_base in ('', 'ftp://x.example', 'not a url', 'http://api.public-shop.example/v1'):
    reply = request({'path': 'orders'}, connection(base_url=bad_base))
    check(f'base URL refused: {bad_base!r}', reply.startswith('ERROR'), reply)
before = len(sent)
request({'path': 'orders'}, connection(base_url='http://192.168.1.20:8080/api'))
check(
    'plain http is fine for a private address',
    len(sent) == before + 1 and latest().url.host == '192.168.1.20',
)
request({'path': 'orders'}, connection(base_url='http://localhost:3000'))
check('plain http is fine for localhost', latest().url.host == 'localhost')
reply = request({'path': 'orders'}, connection(auth_style='Authorization: Bearer'))
check("an auth style with ':' and no {key} is rejected", reply.startswith('ERROR'), reply)
reply = call_tool('api_request', {'path': 'orders'}, {'secrets': {'base_url': 'https://a.example'}})
check('a connection without a key is rejected', reply.startswith('ERROR'), reply)

# Section 8: the tool list the model gets.
documented = connection(docs_url='https://docs.shop.example', notes='Orders live under /orders.')
tools = asyncio.run(api.list_tools(documented))
check(
    'exactly two tools, api_request then api_search',
    [tool['name'] for tool in tools] == ['api_request', 'api_search'],
)
description = tools[0]['description']
check(
    "the description mentions the base URL, the docs link and the owner's notes",
    'https://api.shop.example/v1' in description
    and 'https://docs.shop.example' in description
    and '/orders' in description,
    description,
)
check('the key appears nowhere in the tool list', SECRET not in json.dumps(tools))
check(
    'the schema declares method as an enum',
    'GET' in tools[0]['inputSchema']['properties']['method']['enum'],
)
reply = call_tool('other_tool', {}, connection())
check('calling a tool that does not exist is an error', reply.startswith('ERROR'))

# Section 9: catalog entry, permission classes, and the hub being able to dial it.
catalog_entry = mcp_catalog.get('http-api')
check(
    'the catalog lists an internal http-api connector',
    bool(catalog_entry)
    and catalog_entry.get('transport') == 'internal'
    and catalog_entry.get('internal') == 'http_api',
    catalog_entry,
)
check(
    'its default permission is read-only', (catalog_entry or {}).get('default_perm') == 'readonly'
)
check(
    'the hub knows how to dial it',
    mcp_client.co_server_de_dial({'transport': 'internal', 'internal': 'http_api'}),
)


def classify(args):
    return mcp_catalog.classify(catalog_entry, 'api_request', args)


check('GET is classed as a read', classify({'method': 'GET', 'path': 'x'}) == 'read')
check('a missing method defaults to GET, so a read', classify({'path': 'x'}) == 'read')
check('get in lower case is still a read', classify({'method': 'get'}) == 'read')
for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'post', 'weird'):
    check(f'{method} needs Full access', classify({'method': method}) == 'danger')
check(
    'with no arguments it is listed under Read-only, since it has reads', classify(None) == 'read'
)


def permitted(conn_level, job_level, tool, args):
    allowed, _ = mcp_catalog.allowed(catalog_entry, conn_level, job_level, tool, args)
    return allowed


check(
    'a read-only connection can GET',
    permitted('readonly', 'full', 'api_request', {'method': 'GET'}),
)
check(
    'a read-only connection cannot POST',
    not permitted('readonly', 'full', 'api_request', {'method': 'POST'}),
)
check(
    'a draft-level connection cannot DELETE',
    not permitted('safe', 'full', 'api_request', {'method': 'DELETE'}),
)
check(
    'a full connection can DELETE',
    permitted('full', 'full', 'api_request', {'method': 'DELETE'}),
)
check(
    'a loop in suggest mode cannot POST, even over a full connection',
    not permitted('full', 'suggest', 'api_request', {'method': 'POST'}),
)

# Section 10: the API map. Searching it, unclipped replies in code mode, marking endpoints as
# verified, and the key format it inferred.
OPENAPI3_MIN = {
    'openapi': '3.0.3',
    'info': {'title': 'Shop API'},
    'servers': [{'url': 'https://api.shop.example/v1'}],
    'paths': {
        '/orders': {
            'get': {
                'operationId': 'listOrders',
                'summary': 'List orders',
                'parameters': [{'name': 'status', 'in': 'query', 'schema': {'type': 'string'}}],
            }
        },
        '/orders/{id}': {
            'get': {
                'operationId': 'getOrder',
                'summary': 'Get one order',
                'parameters': [
                    {'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}
                ],
            }
        },
    },
}
MAP_ID = 'conn-a'
parsed_ops = api_spec.parse_document(OPENAPI3_MIN, 'https://api.shop.example/v1')['operations']
api_map.save(MAP_ID, api_map.merge(None, parsed_ops, 'openapi'))
mapped = dict(connection(), key=MAP_ID, namespace='shop')


def endpoint_verified(method, path):
    return api_map.match(api_map.load(MAP_ID), method, path)['verified']


tools = asyncio.run(api.list_tools(mapped))
check(
    'exactly two tools, api_request then api_search',
    [tool['name'] for tool in tools] == ['api_request', 'api_search'],
)
check(
    'api_request refers to the search tool by its hub name',
    'shop__api_search' in tools[0]['description'],
    tools[0]['description'],
)
check(
    'api_search refers to the request tool by its hub name',
    'shop__api_request' in tools[1]['description'],
)
plain_description = asyncio.run(api.list_tools(connection()))[0]['description']
check(
    'with no namespace the tool name is left bare',
    'api_search' in plain_description and '__api_search' not in plain_description,
)
reply = call_tool('api_search', {'query': 'orders'}, mapped)
check(
    'a search gives short rows',
    json.loads(reply)['results'][0]['op'].startswith('GET /orders'),
    reply,
)
reply = call_tool('api_search', {'detail': 'GET /orders'}, mapped)
check(
    'asking for detail lists the params',
    'status' in json.loads(reply)['endpoint']['params'][0]['name'],
    reply,
)
reply = call_tool('api_search', {'detail': 'DELETE /nothing'}, mapped)
check(
    'detail on an endpoint not in the map says so',
    reply.startswith('ERROR') and 'api_search' in reply,
    reply,
)
reply = call_tool('api_search', {}, mapped)
check('a search without query or detail is an error', reply.startswith('ERROR'), reply)
with_docs = dict(mapped, key='no-map', secrets=dict(mapped['secrets'], docs_url='https://docs.x/'))
reply = call_tool('api_search', {'query': 'x'}, with_docs)
check(
    'no map yet: it says so and sends the model to docs_url',
    'no api map' in reply.lower() and 'https://docs.x/' in reply,
    reply,
)
reply = call_tool('api_search', {'query': 'x'}, dict(mapped, key='no-map'))
check(
    'no map and no docs link: the docs sentence is left out',
    'no api map' in reply.lower() and 'documentation at' not in reply,
    reply,
)
with tool_result_shaper.raw_results():
    reply = request({'path': 'big'}, mapped)
check(
    'for a raw audience a 200k body is passed whole',
    len(reply) > 200_000 and 'truncated' not in reply.lower(),
    len(reply),
)
reply = request({'path': 'big'}, mapped)
check('for the normal audience it is still cut at 24k', len(reply) < 40_000)
request({'path': '/orders/7?x=1'}, mapped)
check('a 2xx reply marks the matching template as verified', endpoint_verified('GET', '/orders/7'))
check(
    'hitting only the template leaves the list endpoint unverified',
    not endpoint_verified('GET', '/orders'),
)
request({'path': 'https://api.shop.example/v1/orders'}, mapped)
check(
    'an absolute URL on the base host verifies the matching relative operation',
    endpoint_verified('GET', '/orders'),
)
saved_map = api_map.load(MAP_ID)
saved_map['operations'].append(
    {
        'method': 'GET',
        'path': '/denied',
        'summary': '',
        'params': [],
        'tags': [],
        'source': 'openapi',
        'verified': False,
    }
)
api_map.save(MAP_ID, saved_map)
request({'path': 'denied'}, mapped)
check('a 401 reply never marks an endpoint verified', not endpoint_verified('GET', '/denied'))
saved_map = api_map.load(MAP_ID)
saved_map['auth'] = {'style': 'X-API-Key: {key}', 'note': '', 'apply': True}
api_map.save(MAP_ID, saved_map)
request({'path': 'orders'}, mapped)
check(
    'with auth_style empty, an inferred style marked apply is used',
    latest().headers.get('x-api-key') == SECRET and 'authorization' not in latest().headers,
    dict(latest().headers),
)
reply = request({'path': 'orders'}, mapped)
check('a key placed by the inferred style is still wiped', SECRET not in reply, reply)
owner_style = dict(mapped['secrets'], auth_style='Authorization: Bearer {key}')
request({'path': 'orders'}, dict(mapped, secrets=owner_style))
check(
    'an auth_style set by the owner always takes priority',
    latest().headers.get('authorization') == BEARER,
)
saved_map['auth']['apply'] = False
api_map.save(MAP_ID, saved_map)
request({'path': 'orders'}, mapped)
check(
    'an inferred style that is not applied has no effect',
    latest().headers.get('authorization') == BEARER,
)
catalog_entry = mcp_catalog.get('http-api')
check(
    'api_search is declared a read in the catalog',
    mcp_catalog.classify(catalog_entry, 'api_search', {'query': 'x'}) == 'read',
)
check(
    'code mode treats api_search as a plain read',
    tool_result_tools.is_plain_read(
        {'conn': {'connector_id': 'http-api'}, 'tool': 'api_search'}, {'query': 'x'}
    ),
)
check(
    'a read-only connection may search its own map',
    permitted('readonly', 'full', 'api_search', {'query': 'x'}),
)

print()
if failed_names:
    print(f'FAILED {len(failed_names)}: ' + '; '.join(failed_names))
    sys.exit(1)
print('OK - test_http_api_connector: all pass')
