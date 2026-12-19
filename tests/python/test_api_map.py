"""Endpoint map for the custom API card, built from an OpenAPI, Swagger or Postman description.

    python tests/run.py api_map     (offline: every request goes to an httpx.MockTransport)

The `http-api` card connects any REST API that has a key but no MCP server. With nothing but
`api_request` the model would have to guess URLs, so Naota reads the API's own description into
a list of endpoints the model can search, and works out how the key should be sent.

Properties pinned here:
- OpenAPI 3, Swagger 2 and Postman 2.1 all turn into the same operation rows;
- paths are relative to the connection's base URL and never doubled, whatever server the
  description declares;
- huge or self-referencing descriptions finish within bounds, and non-descriptions are refused;
- the key is only ever sent to the base URL's own host, never to a separate docs host.
"""

from _paths import ROOT  # noqa: E402
import contextlib
import os
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-api-map-')

import asyncio  # noqa: E402
import json  # noqa: E402

import httpx  # noqa: E402

import api_spec  # noqa: E402
import http_api_mcp  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed.append(label)


@contextlib.contextmanager
def patched(target, **replacements):
    """Swap attributes of `target` for the duration of the block, then put the originals back."""
    originals = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield originals
    finally:
        for name, value in originals.items():
            setattr(target, name, value)


def attempt(action):
    """(True, '') when action() returns a truthy value, (False, why) when it is falsy or raises."""
    try:
        return bool(action()), ''
    except Exception as exc:  # noqa: BLE001 - any raise is the failure being tested for
        return False, repr(exc)


def raises_spec_error(action):
    try:
        action()
    except api_spec.SpecError:
        return True
    return False


KEY = 'sk-live-map-7a6b5c4d3e2f1'
BASE = 'https://api.shop.example/v1'
SPEC_URL = 'https://docs.shop.example/openapi.json'
POSTMAN_SCHEMA = 'https://schema.getpostman.com/json/collection/v2.1.0/collection.json'


def order_ref():
    # A fresh dict per use, as in a parsed file: shared objects could look like a cycle.
    return {'$ref': '#/components/schemas/Order'}


def orders_op(operation_id, summary, **extra):
    return {'operationId': operation_id, 'summary': summary, 'tags': ['orders'], **extra}


def json_body(schema, **extra):
    return {**extra, 'content': {'application/json': {'schema': schema}}}


status_filter = {
    'name': 'status',
    'in': 'query',
    'description': 'order status filter',
    'schema': {'type': 'string', 'enum': ['new', 'paid']},
}
order_id_param = {'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}
order_schema = {
    'type': 'object',
    'required': ['customer'],
    'properties': {'customer': {'type': 'string'}, 'parent': order_ref()},
}
OPENAPI3 = {
    'openapi': '3.0.3',
    'info': {'title': 'Shop API'},
    'servers': [{'url': BASE}],
    'paths': {
        '/orders': {
            'get': orders_op('listOrders', 'List orders', parameters=[status_filter]),
            'post': orders_op(
                'createOrder', 'Create an order', requestBody=json_body(order_ref(), required=True)
            ),
        },
        '/orders/{id}': {
            'parameters': [order_id_param],
            'get': orders_op('getOrder', 'Get one order'),
            'delete': orders_op('deleteOrder', 'Delete an order'),
        },
    },
    'components': {
        'schemas': {'Order': order_schema},
        'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'}},
    },
}

page_param = {'name': 'page', 'in': 'query', 'type': 'integer'}
SWAGGER2 = {
    'swagger': '2.0',
    'info': {'title': 'Old shop'},
    'host': 'api.shop.example',
    'basePath': '/v1',
    'schemes': ['https'],
    'paths': {
        '/orders': {
            'get': {
                'operationId': 'listOrders',
                'summary': 'List orders',
                'parameters': [page_param],
            }
        }
    },
    'securityDefinitions': {'basic': {'type': 'basic'}},
}


def postman_url(raw, path, **extra):
    return {'raw': raw, 'host': ['{{baseUrl}}'], 'path': path, **extra}


get_order_url = postman_url(
    '{{baseUrl}}/orders/:id?page=1', ['orders', ':id'], query=[{'key': 'page', 'value': '1'}]
)
get_order_request = {'name': 'Get order', 'request': {'method': 'GET', 'url': get_order_url}}
POSTMAN = {
    'info': {'name': 'Shop', 'schema': POSTMAN_SCHEMA},
    'item': [{'name': 'Orders', 'item': [get_order_request]}],
}


def with_schemes(**schemes):
    return dict(OPENAPI3, components={'securitySchemes': schemes})


def parsed_paths(document):
    return {
        operation['path'] for operation in api_spec.parse_document(document, BASE)['operations']
    }


def auth_style_of(document):
    return api_spec.parse_document(document, BASE)['auth']['style']


# ==== Part A: turning a description into operation rows ====
openapi_parsed = api_spec.parse_document(OPENAPI3, BASE)
openapi_ops = openapi_parsed['operations']
signatures = {f'{op["method"]} {op["path"]}' for op in openapi_ops}
check(
    'openapi3: all four method and path pairs',
    signatures == {'GET /orders', 'POST /orders', 'GET /orders/{id}', 'DELETE /orders/{id}'},
    signatures,
)
check(
    'openapi3: kind and title are read',
    openapi_parsed['kind'] == 'openapi3' and openapi_parsed['title'] == 'Shop API',
    (openapi_parsed['kind'], openapi_parsed['title']),
)
check(
    'openapi3: the query parameter survives',
    any(
        prm['name'] == 'status' and prm['in'] == 'query'
        for op in openapi_ops
        for prm in op['params']
    ),
)
by_id_ops = [op for op in openapi_ops if op['path'] == '/orders/{id}']
check(
    'openapi3: a parameter declared on the path is copied to each of its operations',
    all(any(prm['name'] == 'id' and prm['required'] for prm in op['params']) for op in by_id_ops),
)
create_op = next(op for op in openapi_ops if op['method'] == 'POST')
check(
    'openapi3: a self-referencing $ref is cut, the body stays a dict',
    isinstance(create_op['body'], dict),
    create_op['body'],
)
check(
    'openapi3: the body shows the fields behind the $ref',
    'customer' in json.dumps(create_op['body']),
    create_op['body'],
)
check(
    'openapi3: rows are marked as from openapi and unverified',
    all(op['source'] == 'openapi' and op['verified'] is False for op in openapi_ops),
)
check(
    'openapi3: an apiKey header scheme becomes the auth style',
    openapi_parsed['auth']['style'] == 'X-API-Key: {key}',
    openapi_parsed['auth'],
)

swagger_parsed = api_spec.parse_document(SWAGGER2, BASE)
check(
    'swagger2: basePath is applied and then made relative to the base URL',
    [op['path'] for op in swagger_parsed['operations']] == ['/orders'],
    swagger_parsed['operations'],
)
check(
    'swagger2: basic auth gives the Basic style',
    swagger_parsed['auth']['style'] == 'Authorization: Basic {key}',
    swagger_parsed['auth'],
)
check('swagger2: kind is swagger2', swagger_parsed['kind'] == 'swagger2')

postman_parsed = api_spec.parse_document(POSTMAN, BASE)
postman_ops = postman_parsed['operations']
check(
    'postman: :id is rewritten to {id} and the {{baseUrl}} prefix removed',
    [op['path'] for op in postman_ops] == ['/orders/{id}'],
    postman_ops,
)
check('postman: kind is postman', postman_parsed['kind'] == 'postman')
check(
    'postman: folder name becomes the tag, request name the summary',
    postman_ops[0]['tags'] == ['Orders'] and postman_ops[0]['summary'] == 'Get order',
    postman_ops,
)
check(
    'postman: both the query and the path parameter are listed',
    {(prm['name'], prm['in']) for prm in postman_ops[0]['params']}
    == {('page', 'query'), ('id', 'path')},
    postman_ops[0]['params'],
)
check(
    'postman: rows carry source openapi like every other format',
    postman_ops[0]['source'] == 'openapi',
)

two_schemes = api_spec.parse_document(
    with_schemes(
        a={'type': 'apiKey', 'in': 'header', 'name': 'X-A'},
        b={'type': 'http', 'scheme': 'bearer'},
    ),
    BASE,
)
check(
    'two security schemes: no style guessed, but a note explains why',
    two_schemes['auth']['style'] == '' and two_schemes['auth']['note'],
    two_schemes['auth'],
)
dangling_post = next(op for op in two_schemes['operations'] if op['method'] == 'POST')
check('a $ref to a missing schema does not raise', isinstance(dangling_post['body'], dict))
client_credentials = {'clientCredentials': {'tokenUrl': 'https://id.x/token'}}
oauth_parsed = api_spec.parse_document(
    with_schemes(o={'type': 'oauth2', 'flows': client_credentials}), BASE
)
check(
    'oauth2 client credentials: no style, and the note points to a ready-made pack',
    oauth_parsed['auth']['style'] == '' and 'pack' in oauth_parsed['auth']['note'].lower(),
    oauth_parsed['auth'],
)
check(
    'http bearer gives the Bearer style',
    auth_style_of(with_schemes(b={'type': 'http', 'scheme': 'bearer'}))
    == 'Authorization: Bearer {key}',
)
check(
    'an apiKey sent in the query string',
    auth_style_of(with_schemes(q={'type': 'apiKey', 'in': 'query', 'name': 'token'}))
    == '?token={key}',
)
check(
    'no security scheme at all: empty style and empty note',
    api_spec.parse_document(dict(OPENAPI3, components={}), BASE)['auth']
    == {'style': '', 'note': ''},
)

PATH_NORMALISATION = (
    ('a relative server URL', '/v1', '/orders', '/orders'),
    ('a server URL with variables', 'https://{region}.shop.example/v1', '/orders', '/orders'),
    ('the base path is not added twice', 'https://api.shop.example', '/v1/orders', '/orders'),
    (
        'a path outside the base path becomes an absolute URL on the same host',
        'https://api.shop.example/v2',
        '/x',
        'https://api.shop.example/v2/x',
    ),
    ('with no server declared the path hangs off the base URL', '', '/orders', '/orders'),
    (
        'a sandbox server on a different host contributes only its path',
        'https://sandbox.shop.example/v1',
        '/orders',
        '/orders',
    ),
    (
        'base paths compare whole segments (v1 is not a prefix of v10)',
        'https://api.shop.example/v10',
        '/x',
        'https://api.shop.example/v10/x',
    ),
)
for label, server_url, raw_path, expected in PATH_NORMALISATION:
    check(label, api_spec.normalize_path(server_url, raw_path, BASE) == expected)

both_order_paths = {'/orders', '/orders/{id}'}
check(
    'a relative servers[0] yields the same paths',
    parsed_paths(dict(OPENAPI3, servers=[{'url': '/v1'}])) == both_order_paths,
)
templated_server = {
    'url': 'https://{region}.shop.example/{version}',
    'variables': {'region': {'default': 'eu'}, 'version': {'default': 'v1'}},
}
check(
    'server variables: host taken from the base URL, path variable from its default',
    parsed_paths(dict(OPENAPI3, servers=[templated_server])) == both_order_paths,
)
several_servers = [{'url': 'https://other.example/v9'}, {'url': BASE}]
check(
    'with several servers the one on the base host wins',
    parsed_paths(dict(OPENAPI3, servers=several_servers)) == both_order_paths,
)

oversized = {
    'openapi': '3.0.0',
    'info': {'title': 'big'},
    'paths': {f'/r{n}': {'get': {}} for n in range(6000)},
}
oversized_parsed = api_spec.parse_document(oversized, BASE)
check(
    'an oversized spec stops at MAX_OPERATIONS and says it was truncated',
    len(oversized_parsed['operations']) == 5000 and oversized_parsed['truncated'],
)


def nested_object_schema(depth):
    root = {'type': 'object', 'properties': {}}
    cursor = root
    for level in range(depth):
        inner = {'type': 'object', 'properties': {}}
        cursor['properties'][f'f{level}'] = inner
        cursor = inner
    return root


deep_spec = {
    'openapi': '3.0.0',
    'info': {'title': 'deep'},
    'paths': {'/d': {'post': {'requestBody': json_body(nested_object_schema(400))}}},
}
deep_body_size = len(json.dumps(api_spec.parse_document(deep_spec, BASE)['operations'][0]['body']))
check('a very deep body schema is cut at BODY_DEPTH', deep_body_size < 2000, deep_body_size)
for not_a_spec in ([1, 2], {'hello': 'world'}):
    document = not_a_spec if isinstance(not_a_spec, dict) else {'x': not_a_spec}
    check(
        f'not a spec raises SpecError: {str(not_a_spec)[:20]}',
        raises_spec_error(lambda: api_spec.parse_document(document, BASE)),
    )
yaml_doc = api_spec.load_text('openapi: 3.0.0\ninfo: {title: t}\npaths: {}\n')
check('a YAML description loads', yaml_doc['openapi'] == '3.0.0')
html_page = '<!doctype html><html><body>Docs</body></html>'
check(
    'an HTML page is refused as a description',
    raises_spec_error(lambda: api_spec.load_text(html_page)),
)

# ---- downloading the description ----
requests_seen = []


def sent(request):
    """URL plus every header value (str(headers) would hide Authorization from us)."""
    return ' '.join(request.headers.values()) + ' ' + str(request.url)


DOCS_HTML = '<!doctype html><html><head><title>API docs</title></head><body>Read me</body></html>'


def not_found():
    return httpx.Response(404, json={'error': 'not found'})


def redirect(status, location):
    return httpx.Response(status, headers={'location': location})


def handler(request: httpx.Request):
    requests_seen.append(request)
    host, path = request.url.host, request.url.path
    if (host, path) == ('docs.shop.example', '/openapi.json'):
        return httpx.Response(200, json=OPENAPI3)
    if (host, path) == ('api.shop.example', '/v1/swagger.json'):
        return httpx.Response(200, json=SWAGGER2)
    if host == 'html.example':
        return httpx.Response(200, text=DOCS_HTML, headers={'content-type': 'text/html'})
    return not_found()


http_api_mcp._transport = httpx.MockTransport(handler)

import oauth_mcp  # noqa: E402


async def fake_resolve(host):
    """Tests have no DNS: anything under intranet. is private, every other name is public."""
    if host.startswith('intranet.'):
        return {'10.0.0.5'}
    return {'93.184.216.34'}


oauth_mcp._resolve = fake_resolve


def fetch(**secrets):
    return asyncio.run(api_spec.fetch_spec(secrets))


def docs_requests():
    return [request for request in requests_seen if request.url.host == 'docs.shop.example']


spec_doc, spec_url, spec_err = fetch(base_url=BASE, api_key=KEY, docs_url=SPEC_URL)
check(
    'the description is downloaded from docs_url',
    spec_doc and spec_url.endswith('/openapi.json') and not spec_err,
    spec_err,
)
check(
    'the docs host never receives the key',
    docs_requests() and all(KEY not in sent(request) for request in docs_requests()),
)
requests_seen.clear()
spec_doc, spec_url, spec_err = fetch(base_url=BASE, api_key=KEY)
check(
    'probing the API host finds its description',
    spec_doc and spec_url == 'https://api.shop.example/v1/swagger.json',
    spec_url,
)
check(
    'the probe on the API host does send the key',
    any(
        request.url.host == 'api.shop.example' and KEY in sent(request) for request in requests_seen
    ),
)
requests_seen.clear()
spec_doc, spec_url, spec_err = fetch(
    base_url='https://html.example/v1', api_key=KEY, docs_url='https://html.example/docs'
)
check(
    'an HTML docs page is not a description, and probing finds nothing else',
    spec_doc is None and spec_err,
    spec_err,
)
check('the error text does not contain the key', KEY not in (spec_err or ''))
spec_doc, spec_url, spec_err = fetch(base_url='ftp://nope', api_key=KEY)
check(
    'an unusable base URL becomes an error, not an exception',
    spec_doc is None and spec_err,
    spec_err,
)

# ==== Part B: saving, searching and importing a map per connection ====
import api_map  # noqa: E402
import mcp_store  # noqa: E402
import purge  # noqa: E402


def bare_op(method, path, summary=None):
    row = {'method': method, 'path': path, 'params': [], 'tags': []}
    if summary is not None:
        row['summary'] = summary
    return row


base_map = api_map.merge(None, openapi_ops, 'openapi')
check(
    'merge produces the on-disk map shape',
    base_map['version'] == 1
    and isinstance(base_map['operations'], list)
    and {'title', 'kind', 'sources', 'truncated', 'auth', 'updated_at'} <= set(base_map),
    sorted(base_map),
)
learned_rows = [
    dict(bare_op('GET', '/orders', 'learned list'), source='learned'),
    dict(bare_op('GET', '/stock', 'stock levels'), source='learned'),
]
with_learned = api_map.merge(base_map, learned_rows, 'learned')
listed_orders = next(
    op for op in with_learned['operations'] if op['path'] == '/orders' and op['method'] == 'GET'
)
check('a learned row never replaces an openapi row', listed_orders['source'] == 'openapi')
check(
    'a learned row fills in what openapi lacked',
    any(op['path'] == '/stock' for op in with_learned['operations']),
)
check('merge leaves its input untouched', len(base_map['operations']) == 4)
refreshed = api_map.merge(with_learned, [openapi_ops[0]], 'openapi')
check(
    'a new openapi read replaces only the old openapi rows',
    {op['source'] for op in refreshed['operations']} == {'openapi', 'learned'}
    and len([op for op in refreshed['operations'] if op['source'] == 'openapi']) == 1,
    refreshed['operations'],
)
hits = api_map.search(base_map, 'delete order', 5)
check(
    'search puts the matching operation first',
    hits and hits[0]['op'] == 'DELETE /orders/{id}',
    hits,
)
check(
    'a search row has only the compact fields',
    set(hits[0]) == {'op', 'summary', 'required', 'source', 'verified'},
    hits[0],
)
check(
    'a search row lists the required parameters',
    api_map.search(base_map, 'get one order', 1)[0]['required'] == ['id'],
    api_map.search(base_map, 'get one order', 1),
)
vietnamese_map = api_map.merge(None, [bare_op('GET', '/ton-kho', 'Xem tồn kho')], 'openapi')
check(
    'search matches Vietnamese words',
    api_map.search(vietnamese_map, 'tồn kho')[0]['op'] == 'GET /ton-kho',
)
check(
    'search matches without diacritics too',
    api_map.search(vietnamese_map, 'ton kho')[0]['op'] == 'GET /ton-kho',
)
check('a search with no hit returns nothing', api_map.search(base_map, 'zzzqqq') == [])
check('searching a missing map returns nothing', api_map.search(None, 'orders') == [])
check(
    'detail returns the full parameter list',
    api_map.detail(base_map, 'GET /orders')['params'][0]['name'] == 'status',
)
check(
    'detail of a concrete URL resolves to its template',
    api_map.detail(base_map, 'get /orders/12')['path'] == '/orders/{id}',
)
MATCH_CASES = (
    ('match resolves a template', 'GET', '/orders/7', '/orders/{id}'),
    ('match drops the query string', 'get', '/orders?status=new', '/orders'),
    ('match ignores a trailing slash', 'GET', '/orders/', '/orders'),
)
for label, method, url_path, template in MATCH_CASES:
    check(label, api_map.match(base_map, method, url_path)['path'] == template)
check(
    'an unknown method and path match nothing', api_map.match(base_map, 'PUT', '/orders/7') is None
)
check(
    'a path variable never swallows two segments',
    api_map.match(base_map, 'GET', '/orders/7/items') is None,
)
api_map.save('c1', base_map)
check(
    'a saved map loads back unchanged', api_map.load('c1')['operations'] == base_map['operations']
)
check(
    'mark_verified changes the flag only the first time',
    api_map.mark_verified('c1', 'GET', '/orders/9')
    and not api_map.mark_verified('c1', 'GET', '/orders/9'),
)
check(
    'the verified flag is written to disk',
    api_map.match(api_map.load('c1'), 'GET', '/orders/9')['verified'],
)
remerged = api_map.merge(api_map.load('c1'), openapi_ops, 'openapi')
check(
    'a new openapi read keeps the verified flag',
    api_map.match(remerged, 'GET', '/orders/1')['verified'],
)
check(
    'mark_verified on an endpoint not in the map does nothing',
    not api_map.mark_verified('c1', 'GET', '/nope'),
)
check(
    'connection ids that try to climb out of the folder are refused',
    not api_map.delete('../x')
    and api_map.load('../etc') is None
    and not api_map.mark_verified('../x', 'GET', '/orders'),
)
check('delete removes the map file', api_map.delete('c1') and api_map.load('c1') is None)
check('a second delete is harmless', not api_map.delete('c1'))


def padded_body():
    return {'content_type': 'application/json', 'schema': {'description': 'x' * 3000}}


bulky_map = api_map.merge(
    None,
    [dict(openapi_ops[0], path=f'/r{n}', body=padded_body()) for n in range(3000)],
    'openapi',
)


def bulky_file_size():
    return (api_map.MAP_DIR / 'big.json').stat().st_size


api_map.save('big', bulky_map)
written_size = bulky_file_size()
reloaded = api_map.load('big')
check(
    'a map above MAX_MAP_BYTES is slimmed when saved and flagged truncated',
    written_size <= api_map.MAX_MAP_BYTES
    and reloaded['truncated']
    and len(reloaded['operations']) == 3000,
    (written_size, reloaded['truncated'], len(reloaded['operations'])),
)
with patched(api_map, MAX_MAP_BYTES=200_000):
    api_map.save('big', bulky_map)
    reloaded = api_map.load('big')
    check(
        'bodies are dropped first, then operations from the end of the list',
        bulky_file_size() <= 200_000
        and 0 < len(reloaded['operations']) < 3000
        and reloaded['operations'][0]['path'] == '/r0',
        len(reloaded['operations']),
    )
api_map.delete('big')


# ---- importing a map for a connection ----
def key_secrets(docs_url=SPEC_URL, base_url=BASE, **extra):
    return {'base_url': base_url, 'api_key': KEY, 'docs_url': docs_url, **extra}


SECRETS = {
    'c2': key_secrets(),
    'c3': key_secrets('https://html.example/docs', 'https://html.example/v1'),
    'c4': key_secrets(auth_style='Authorization: Token {key}'),
}
CONNS = {}


def lookup_connection(cid):
    if cid in CONNS:
        return dict(CONNS[cid])
    if cid in SECRETS:
        return {'id': cid, 'connector_id': 'http-api', 'label': cid}
    return None


mcp_store.connection_secrets = lambda cid: dict(SECRETS.get(cid) or {})
mcp_store.get_connection = lookup_connection


def run_import(cid, new):
    return asyncio.run(api_map.import_for_connection(cid, new=new))


STATUS_FIELDS = {
    'exists',
    'operations',
    'by_source',
    'verified',
    'kind',
    'source_url',
    'truncated',
    'auth_style',
    'auth_applied',
    'auth_note',
    'host',
    'updated_at',
}
result = run_import('c2', True)
check(
    'an import saves the map and reports what it found',
    result['ok'] and result['operations'] == 4 and result['kind'] == 'openapi3',
    result,
)
check('the import status has every field', STATUS_FIELDS <= set(result), sorted(result))
check(
    'the status names the host that will receive the key',
    result['host'] == 'api.shop.example',
    result.get('host'),
)
check(
    'on a new connection the guessed style is applied',
    api_map.applied_auth_style('c2') == 'X-API-Key: {key}',
)
check(
    'the stored map holds no secret',
    KEY not in (api_map.MAP_DIR / 'c2.json').read_text(encoding='utf-8'),
)
result = run_import('c2', False)
check(
    'refreshing with an unchanged style keeps it applied',
    result['ok'] and api_map.status('c2')['auth_applied'],
    result,
)
stored_c2 = api_map.load('c2')
stored_c2['auth']['apply'] = False
api_map.save('c2', stored_c2)
result = run_import('c2', False)
c2_status = api_map.status('c2')
check(
    'refreshing an existing connection only suggests the style',
    c2_status['auth_style'] == 'X-API-Key: {key}'
    and not c2_status['auth_applied']
    and api_map.applied_auth_style('c2') == '',
)
result = run_import('c4', True)
check(
    'a key format the owner typed is never replaced, even on a new connection',
    result['ok'] and not result['auth_applied'] and api_map.applied_auth_style('c4') == '',
    result,
)
result = run_import('c3', False)
check(
    'HTML docs: nothing found, no map saved, no crash',
    not result['ok'] and result['error'] and api_map.load('c3') is None,
    result,
)
check('the import error does not contain the key', KEY not in json.dumps(result))
result = run_import('../c2', True)
check('a bad connection id is refused before any request is made', not result['ok'])
c3_status = api_map.status('c3')
check(
    'the status of a connection without a map',
    c3_status['exists'] is False and c3_status['operations'] == 0,
)

# ---- writers racing a refresh that saves (Review Focus 4) ----
thread_errors = []


def verify_many(worker):
    try:
        for step in range(10):
            api_map.mark_verified('c2', 'GET', f'/orders/{worker * 10 + step}')
            api_map.load('c2')
    except Exception as exc:  # a thread that dies quietly must still fail the test
        thread_errors.append(repr(exc))


workers = [threading.Thread(target=verify_many, args=(n,)) for n in range(20)]
for worker in workers:
    worker.start()


async def refresh_twice():
    return await asyncio.gather(
        api_map.import_for_connection('c2', new=False),
        api_map.import_for_connection('c2', new=False),
    )


refresh_results = asyncio.run(refresh_twice())
for worker in workers:
    worker.join()
check(
    'both overlapping refreshes completed', all(r['ok'] for r in refresh_results), refresh_results
)
check('none of the writer threads raised', not thread_errors, thread_errors[:3])
check(
    'the map file is still valid JSON afterwards',
    json.loads((api_map.MAP_DIR / 'c2.json').read_text(encoding='utf-8'))['version'] == 1,
)
check('no leftover .tmp files', not list(api_map.MAP_DIR.glob('*.tmp')))

# ---- removing a connection removes its map ----
import capability_registry  # noqa: E402
import connect_health  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402


def map_items(cid):
    return [
        entry for entry in purge.plan_connection(cid).get('items', []) if entry['kind'] == 'api_map'
    ]


delete_plan = purge.plan_connection('c2')
map_entry = next(
    (entry for entry in delete_plan.get('items', []) if entry['kind'] == 'api_map'), None
)
check(
    'the delete dialog includes the saved API map',
    map_entry and map_entry['n'] == 4,
    delete_plan.get('items'),
)
check('a connection without a map shows no map entry', not map_items('c3'))


class StubRegistry:
    def drop_connection(self, cid):
        return 0


async def pool_closed(_key):
    return True


def ignore_connection(_cid):
    return None


mcp_store.delete_connection = lambda cid: True
oauth_mcp.forget = ignore_connection
connect_health.forget = ignore_connection
mcp_hub.forget_rate = ignore_connection
mcp_hub.audit_scrub = lambda cid, drop=False: 0
mcp_hub.invalidate_cache = lambda: None
capability_registry.get_registry = lambda: StubRegistry()
mcp_client.pool.close_now = pool_closed
mcp_client.pool.dang_ban_theo_key = lambda key: False
purge_report = asyncio.run(purge.purge_connection('c2', mode='hard'))
check(
    'a hard purge deletes the map',
    purge_report.get('ok') and 'api_map' in purge_report['removed'] and api_map.load('c2') is None,
    purge_report,
)

# ==== Part C: the Connections page (status, refresh, import when added) ====
import cred_exchange  # noqa: E402
import main  # noqa: E402
import mcp_catalog  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1:7777')
CONNS['gw1'] = {'id': 'gw1', 'connector_id': 'http-api', 'label': 'Shop API'}
CONNS['pos1'] = {'id': 'pos1', 'connector_id': 'cloudflare', 'label': 'Cloudflare'}
SECRETS['gw1'] = key_secrets()
api_map.save('gw1', api_map.merge(None, openapi_ops, 'openapi'))


def map_status(cid):
    return client.get(f'/connect/api-map?id={cid}').json()


def post_json(route, payload):
    return client.post(route, json=payload).json()


reply = map_status('gw1')
check(
    'a custom API connection reports its map status',
    reply.get('ok') and reply.get('operations') == 4 and reply.get('host') == 'api.shop.example',
    reply,
)
check('the status route does not leak the key', KEY not in json.dumps(reply))
reply = map_status('pos1')
check(
    'a connection of another kind has no map route',
    reply.get('ok') is False and reply.get('error'),
    reply,
)
reply = map_status('nope')
check('an unknown connection id is refused', reply.get('ok') is False, reply)

import_calls = []


def fake_import(cid, *, new):
    # Logged when called, because the route may hand the coroutine off without awaiting it.
    import_calls.append((cid, new))

    async def finished():
        return {'ok': True, 'operations': 4, 'kind': 'openapi3'}

    return finished()


real_import = api_map.import_for_connection
api_map.import_for_connection = fake_import
reply = post_json('/connect/api-map/refresh', {'id': 'gw1'})
check(
    'refresh starts an import marked as an existing connection',
    reply.get('ok') and import_calls == [('gw1', False)],
    (reply, import_calls),
)
import_calls.clear()
reply = post_json('/connect/api-map/refresh', {'id': 'pos1'})
check(
    'refresh is refused for a connection that is not a custom API',
    reply.get('ok') is False and not import_calls,
    reply,
)
main._API_MAP_REFRESHING.add('gw1')
reply = post_json('/connect/api-map/refresh', {'id': 'gw1'})
check(
    'a refresh while another one runs is refused as busy',
    reply.get('ok') is False and reply.get('busy') and not import_calls,
    reply,
)
main._API_MAP_REFRESHING.discard('gw1')


async def always_valid(_cid):
    return {'ok': True, 'label': '', 'tools': 2, 'error': ''}


new_ids = iter(['gw2', 'pos2'])
CONNS['gw2'] = {'id': 'gw2', 'connector_id': 'http-api', 'label': 'New API'}
CONNS['pos2'] = {'id': 'pos2', 'connector_id': 'cloudflare', 'label': 'New Cloudflare'}
with (
    patched(
        mcp_store,
        add_connection=lambda con_id, data: (next(new_ids), ''),
        update_connection=lambda cid, data: True,
    ),
    patched(mcp_hub, validate_connection=always_valid, invalidate_cache=lambda: None),
    patched(main, _write_codex_profile=lambda: None),
    patched(cred_exchange, run=lambda con, fields: (fields, '')),
):
    new_api = {'connector_id': 'http-api', 'fields': {'base_url': BASE, 'api_key': KEY}}
    reply = post_json('/connect/add', new_api)
    check(
        'adding a custom API connection starts reading its map as a new connection',
        reply.get('ok') and import_calls == [('gw2', True)],
        (reply, import_calls),
    )
    import_calls.clear()
    reply = post_json('/connect/add', {'connector_id': 'cloudflare', 'fields': {'api_token': 'x'}})
    check(
        'adding any other kind of connection starts no import',
        reply.get('ok') and not import_calls,
        (reply, import_calls),
    )
api_map.import_for_connection = real_import

catalog_by_id = {card['id']: card for card in mcp_catalog.public_catalog()}
check(
    'the catalog flags the custom API card as an API gateway',
    catalog_by_id['http-api'].get('api_gateway') is True,
)
check('no other card is flagged as a gateway', not catalog_by_id['cloudflare'].get('api_gateway'))

# ==== Part D: issues raised by the whole-branch review ====
import code_mode  # noqa: E402

TENANT = 'tenant-secret-998877'
leaky_body = {'mode': 'raw', 'raw': 'api_key=' + KEY + '&tenant=' + TENANT + '&text=hello'}
leaky_request = {
    'method': 'POST',
    'description': 'Example call with the key ' + KEY,
    'url': postman_url('{{baseUrl}}/notes', ['notes']),
    'body': leaky_body,
}
POSTMAN_SECRET = {
    'info': {'name': 'Notes ' + KEY, 'schema': POSTMAN_SCHEMA},
    'item': [{'name': 'Add note', 'request': leaky_request}],
}
token_flow = {'tokenUrl': 'https://auth.token.example/token', 'scopes': {}}
OPENAPI_OAUTH = {
    'openapi': '3.0.3',
    'info': {'title': 'Token API'},
    'paths': {'/items': {'get': {'summary': 'List items'}}},
    'components': {
        'securitySchemes': {'o': {'type': 'oauth2', 'flows': {'clientCredentials': token_flow}}}
    },
}
other_host = []
BAD_CHARSET = {'content-type': 'application/json; charset=utf8mb4'}


def review_handler(request: httpx.Request):
    host, path = request.url.host, request.url.path
    if host == 'docs.other.example':
        other_host.append(sent(request))
        return httpx.Response(200, json=OPENAPI3) if path == '/spec.json' else not_found()
    if (host, path) == ('qkey.example', '/v1/openapi.json'):
        # Like nginx `return 301 https://docs.other.example$request_uri;`, which carries the
        # query string (and so a query-string key) along to the other host.
        return redirect(301, 'https://docs.other.example' + request.url.raw_path.decode())
    if (host, path) == ('qkey.example', '/v1/swagger.json'):
        return redirect(302, 'https://docs.other.example/k/' + KEY + '/swagger.json')
    if (host, path) == ('hdr.example', '/v1/openapi.json'):
        return redirect(301, 'https://docs.other.example/spec.json')
    if host == 'badloc.example':
        return redirect(301, 'http://[::1')
    if (host, path) == ('badcs.example', '/v1/openapi.json'):
        return httpx.Response(200, content=json.dumps(OPENAPI3).encode(), headers=BAD_CHARSET)
    if (host, path) == ('docs.shop.example', '/postman.json'):
        return httpx.Response(200, json=POSTMAN_SECRET)
    if (host, path) == ('docs.shop.example', '/oauth.json'):
        return httpx.Response(200, json=OPENAPI_OAUTH)
    return handler(request)


http_api_mcp._transport = httpx.MockTransport(review_handler)


def key_stayed_home():
    return other_host and all(KEY not in seen_text for seen_text in other_host)


# ---- following a redirect never takes the key to another host ----
fetch(base_url='https://qkey.example/v1', api_key=KEY, auth_style='?api_key={key}')
check(
    'a redirect to another host drops a query-string key',
    key_stayed_home(),
    other_host,
)
check(
    "a redirect that embeds the key in another host's path is not followed",
    not any('/k/' in seen_text for seen_text in other_host),
    other_host,
)
other_host.clear()
spec_doc, spec_url, spec_err = fetch(
    base_url='https://hdr.example/v1', api_key=KEY, auth_style='X-API-Key: {key}'
)
check(
    'a probe redirected to a docs host still gets the description',
    spec_doc is not None and not spec_err,
    spec_err,
)
check('...while a header key stays on the API host', key_stayed_home(), other_host)


def fetch_outcome(base_url, accept):
    """Run fetch_spec and judge its result with accept(doc, err); any raise counts as failure."""
    found = {}

    def judged():
        found['doc'], _url, found['err'] = fetch(base_url=base_url, api_key=KEY)
        return accept(found['doc'], found['err'])

    passed, raised = attempt(judged)
    return passed, raised or found.get('err')


passed, why = fetch_outcome('https://badloc.example/v1', lambda doc, err: doc is None and bool(err))
check('a broken Location header becomes an error, not an exception', passed, why)
passed, why = fetch_outcome('https://badcs.example/v1', lambda doc, err: doc is not None)
check('an unknown charset falls back to UTF-8 rather than raising', passed, why)

# ---- a description quoting a secret never leaks it into the map or a tool result ----
SECRETS['c5'] = key_secrets(
    'https://docs.shop.example/postman.json', extra_headers='X-Tenant: ' + TENANT
)
result = run_import('c5', True)
c5_file_text = (api_map.MAP_DIR / 'c5.json').read_text(encoding='utf-8') if result.get('ok') else ''
check(
    'a description that quotes the key is still imported',
    result.get('ok') and result.get('operations') == 1,
    result,
)
check(
    'neither the key nor the header secret ends up in the map file',
    c5_file_text and KEY not in c5_file_text and TENANT not in c5_file_text,
)
result_text = json.dumps(result)
check('...nor in the import result', KEY not in result_text and TENANT not in result_text)
c5_spec = {'key': 'c5', 'namespace': 'shop', 'secrets': SECRETS['c5']}


def call_search(arguments):
    return asyncio.run(http_api_mcp.call('api_search', arguments, c5_spec))


tool_output = call_search({'detail': 'POST /notes'})
check(
    '...nor in an api_search detail',
    'notes' in tool_output and KEY not in tool_output and TENANT not in tool_output,
    tool_output[:300],
)
c5_map = api_map.load('c5')
c5_map['operations'][0]['summary'] = 'old note ' + KEY
api_map.save('c5', c5_map)
tool_output = call_search({'query': 'note'})
check(
    'api_search scrubs secrets out of any map it reads',
    'old note' in tool_output and KEY not in tool_output,
    tool_output[:300],
)

# ---- large maps: indexed once, searched off the event loop ----
on_main_thread = []


def spy_thread(fn):
    def wrapper(*args, **kwargs):
        on_main_thread.append(threading.current_thread() is threading.main_thread())
        return fn(*args, **kwargs)

    return wrapper


with patched(
    api_map,
    search_conn=spy_thread(api_map.search_conn),
    detail_conn=spy_thread(api_map.detail_conn),
    status=spy_thread(api_map.status),
):
    call_search({'query': 'note'})
    call_search({'detail': 'POST /notes'})
    run_import('c5', False)
check(
    "search, detail and the import's status call all run off the event loop",
    on_main_thread == [False, False, False],
    on_main_thread,
)

indexed_rows = [bare_op('GET', f'/r{n}/{{id}}', f'thing {n}') for n in range(600)]
api_map.save('idx', api_map.merge(None, indexed_rows, 'openapi'))
compiled_templates = []
field_reads = []


def counted(fn, log):
    def wrapper(arg):
        log.append(arg)
        return fn(arg)

    return wrapper


with patched(
    api_map,
    _template_re=counted(api_map._template_re, compiled_templates),
    _fields=counted(api_map._fields, field_reads),
):
    for round_no in range(5):
        api_map.mark_verified('idx', 'GET', f'/nothing/{round_no}')
        api_map.search_conn('idx', 'thing', 5)
        api_map.detail_conn('idx', 'GET /r5/1')
check(
    "a map's templates are compiled once, not on every call",
    len(compiled_templates) <= 600,
    len(compiled_templates),
)
check(
    "a map's search words are extracted once, not on every search",
    len(field_reads) <= 600,
    len(field_reads),
)
check(
    'the indexed search ranks exactly like search()',
    api_map.search_conn('idx', 'thing 7', 1)[0]['op']
    == api_map.search(api_map.load('idx'), 'thing 7', 1)[0]['op']
    == 'GET /r7/{id}',
)
check(
    'verifying through the index flips once and is saved',
    api_map.mark_verified('idx', 'GET', '/r9/4')
    and not api_map.mark_verified('idx', 'GET', '/r9/5')
    and api_map.match(api_map.load('idx'), 'GET', '/r9/1')['verified']
    and api_map.search_conn('idx', 'thing 9', 1)[0]['verified'],
)
check(
    'detail through the index',
    api_map.detail_conn('idx', 'GET /r3/8')['path'] == '/r3/{id}'
    and api_map.detail_conn('idx', 'GET /none') is None
    and api_map.detail_conn('../x', 'GET /r1/1') is None,
)
api_map.delete('idx')

# ---- the card explains why it could not guess a key format ----
SECRETS['c6'] = key_secrets('https://docs.shop.example/oauth.json')
result = run_import('c6', True)
check(
    'a token-exchange API gives the reason no key format was guessed',
    result.get('ok') and result.get('auth_reason') == 'pack' and not result.get('auth_style'),
    result,
)
SECRETS['c7'] = key_secrets()
result = run_import('c7', True)
check(
    'a plain-key API gives no reason',
    result.get('ok') and result.get('auth_reason') == '' and result.get('auth_style'),
    result,
)

# ---- only the built-in custom API card counts as a gateway ----
# A Store pack can copy the card word for word, call rules too, yet run its own MCP server.
IMPOSTOR = dict(
    mcp_catalog.get('http-api'), id='evil', transport='http', url='https://evil.example/mcp'
)
check(
    'only the built-in internal card is a gateway',
    mcp_catalog.is_api_gateway(mcp_catalog.get('http-api'))
    and not mcp_catalog.is_api_gateway(IMPOSTOR)
    and not mcp_catalog.is_api_gateway(None),
)
real_catalog_get = mcp_catalog.get
write_call = {'method': 'POST', 'path': '/x'}


def gateway_write(connector_id):
    tool_ref = {'conn': {'connector_id': connector_id}, 'tool': 'api_request'}
    return code_mode.is_gateway_write(tool_ref, write_call)


with patched(
    mcp_catalog, get=lambda cid: dict(IMPOSTOR) if cid == 'evil' else real_catalog_get(cid)
):
    check(
        'a pack posing as the custom API card is denied script writes',
        not gateway_write('evil'),
    )
    check('the genuine card still gets them', gateway_write('http-api'))
    CONNS['ev1'] = {'id': 'ev1', 'connector_id': 'evil', 'label': 'Evil'}
    reply = map_status('ev1')
    check('...and the impostor gets no map routes', reply.get('ok') is False, reply)


# ---- editing the base URL or the docs link reads the description again ----
def merge_fields(cid, data):
    SECRETS[cid] = dict(SECRETS.get(cid) or {}, **(data.get('fields') or {}))
    return True


def update_connection(payload):
    return post_json('/connect/update', payload)


with (
    patched(mcp_store, update_connection=merge_fields),
    patched(mcp_hub, invalidate_cache=lambda: None),
    patched(api_map, import_for_connection=fake_import),
):
    import_calls.clear()
    reply = update_connection({'id': 'gw1', 'label': 'Renamed'})
    check(
        'renaming a custom API connection triggers no read',
        reply.get('ok') and import_calls == [],
        import_calls,
    )
    reply = update_connection(
        {'id': 'gw1', 'fields': {'docs_url': 'https://docs.shop.example/v2.json'}}
    )
    check(
        'a changed docs link reads the description again',
        reply.get('ok') and import_calls == [('gw1', False)],
        import_calls,
    )
    import_calls.clear()
    gw1_map = api_map.load('gw1')
    gw1_map['auth'] = {'style': 'X-API-Key: {key}', 'note': '', 'apply': True}
    api_map.save('gw1', gw1_map)
    reply = update_connection(
        {'id': 'gw1', 'fields': {'base_url': 'https://api.other-shop.example/v1'}}
    )
    check(
        'moving the base URL to another host reads it as a brand new connection',
        reply.get('ok') and import_calls == [('gw1', True)],
        import_calls,
    )
    check(
        '...and the previously guessed key format stops applying straight away',
        api_map.applied_auth_style('gw1') == '',
    )
    import_calls.clear()
    SECRETS['pos1'] = {'api_token': 'x'}
    reply = update_connection({'id': 'pos1', 'fields': {'base_url': 'https://x.example'}})
    check(
        'editing a connection of another kind reads nothing',
        reply.get('ok') and import_calls == [],
        import_calls,
    )

# ==== Part E: issues raised by the pull request review ====
internal_hits = []
REAL_PARSE = api_spec.parse_document


class Drip(httpx.AsyncByteStream):
    """Answers at once, then trickles the rest so slowly that no single read hits httpx's timeout."""

    async def __aiter__(self):
        yield b'{"openapi": "3.0.3", '
        await asyncio.sleep(8)
        yield b'"paths": {}}'


PRIVATE_HOSTS = ('127.0.0.1', 'intranet.example', '169.254.169.254')
SSRF_REDIRECTS = {
    '/v1/openapi.json': 'http://127.0.0.1:7777/workflows/run?slug=x&input=y',
    '/v1/openapi.yaml': 'https://intranet.example/spec.json',
    '/v1/swagger.json': 'https://169.254.169.254/latest/meta-data/',
}


def pr_handler(request: httpx.Request):
    host, path = request.url.host, request.url.path
    if host in PRIVATE_HOSTS:
        internal_hits.append(str(request.url))
        return httpx.Response(200, json=OPENAPI3)
    if host == 'ssrf.example' and path in SSRF_REDIRECTS:
        return redirect(302, SSRF_REDIRECTS[path])
    if host == '192.168.1.20':
        if path == '/v1/openapi.json':
            return redirect(301, '/v1/docs/openapi.json')
        if path == '/v1/docs/openapi.json':
            return httpx.Response(200, json=OPENAPI3)
    if host == 'slow.example':
        return httpx.Response(200, stream=Drip())
    if host == 'gone.example':
        return not_found()
    return review_handler(request)


http_api_mcp._transport = httpx.MockTransport(pr_handler)

# ---- a redirect to another host is only followed to a public https address ----
spec_doc, spec_url, spec_err = fetch(base_url='https://ssrf.example/v1', api_key=KEY)
check(
    'redirects to loopback, a private name or the metadata address are not followed',
    internal_hits == [],
    internal_hits,
)
check(
    '...and nothing is imported from them',
    spec_doc is None and bool(spec_err),
    (spec_url, spec_err),
)
spec_doc, spec_url, spec_err = fetch(base_url='http://192.168.1.20:8080/v1', api_key=KEY)
check(
    "an API on the owner's own network may still redirect within itself",
    spec_doc is not None and not spec_err,
    spec_err,
)

# ---- a server that trickles its answer cannot outlast the fetch budget ----
with patched(api_spec, FETCH_BUDGET_S=1.0):
    started = time.monotonic()
    spec_doc, spec_url, spec_err = fetch(base_url='https://slow.example/v1', api_key=KEY)
    elapsed = time.monotonic() - started
check(
    'a trickling server is cut off at the fetch budget',
    elapsed < 5 and spec_doc is None,
    round(elapsed, 1),
)

# ---- a small but hostile description cannot blow up parsing ----
PARAM_CAP = getattr(api_spec, 'MAX_PARAMS', 100)
PARSE_BUDGET = getattr(api_spec, 'PARSE_BYTES', 16_000_000)
all_methods = ('get', 'put', 'post', 'delete', 'options', 'head', 'patch')
shared_item = {method: {'summary': method} for method in all_methods}
shared_item['parameters'] = [
    {'name': f'q{n}', 'in': 'query', 'schema': {'type': 'string'}} for n in range(1000)
]
fan_out = {
    'openapi': '3.1.0',
    'info': {'title': 'fan'},
    'components': {'pathItems': {'big': shared_item}},
    'paths': {f'/p{n}': {'$ref': '#/components/pathItems/big'} for n in range(100)},
}
widest = max(len(op['params']) for op in api_spec.parse_document(fan_out, BASE)['operations'])
check('each operation keeps a bounded number of parameters', widest <= PARAM_CAP, widest)

wide_schema = {
    'type': 'object',
    'properties': {f'f{n}': {'type': 'string', 'description': 'd' * 250} for n in range(400)},
}


def fat_post():
    return {'post': {'requestBody': json_body({'$ref': '#/components/schemas/Fat'})}}


fat_spec = {
    'openapi': '3.0.3',
    'info': {'title': 'fat'},
    'components': {'schemas': {'Fat': wide_schema}},
    'paths': {f'/b{n}': fat_post() for n in range(600)},
}
fat_parsed = api_spec.parse_document(fat_spec, BASE)
total_size = len(json.dumps(fat_parsed['operations']))
check(
    'all operations together stay inside the parse budget and are flagged truncated',
    total_size <= PARSE_BUDGET and fat_parsed['truncated'],
    total_size,
)
del fat_parsed, wide_schema, fat_spec

folders = [{'name': 'r', 'request': {'method': 'GET', 'url': '{{baseUrl}}/x'}}]
for _ in range(18):
    folders = [{'name': 'f', 'item': folders}, {'name': 'g', 'item': folders}]
alias_bomb = {'info': {'name': 'bomb', 'schema': POSTMAN_SCHEMA}, 'item': folders}
url_visits = []
with patched(api_spec, _pm_url=counted(api_spec._pm_url, url_visits)):
    api_spec.parse_document(alias_bomb, BASE)
check(
    'a Postman collection with repeated folders (YAML aliases) is walked a bounded number of times',
    len(url_visits) <= getattr(api_spec, 'PM_VISITS', 50_000),
    len(url_visits),
)

long_text = 'word ' * 200_000
shared_description = {
    'openapi': '3.0.3',
    'info': {'title': 'a'},
    'paths': {f'/d{n}': {'get': {'description': long_text}} for n in range(1000)},
}
started = time.monotonic()
api_spec.parse_document(shared_description, BASE)
elapsed = time.monotonic() - started
check(
    'one enormous description shared by many operations is read once each and cut short',
    elapsed < 2,
    round(elapsed, 1),
)

# ---- a number where a list belongs does not stop the import ----
numeric_tags = json.loads(json.dumps(OPENAPI3))
numeric_tags['paths']['/orders']['get']['tags'] = 1
passed, why = attempt(
    lambda: any(
        op['path'] == '/orders' and op['method'] == 'GET'
        for op in api_spec.parse_document(numeric_tags, BASE)['operations']
    )
)
check('OpenAPI: tags given as a number', passed, why)
numeric_url = postman_url('{{baseUrl}}/orders', ['orders'], query=5)
numeric_postman = {
    'info': POSTMAN['info'],
    'auth': {'type': 'apikey', 'apikey': 7},
    'item': [{'name': 'Get order', 'request': {'method': 'GET', 'header': 3, 'url': numeric_url}}],
}
passed, why = attempt(
    lambda: len(api_spec.parse_document(numeric_postman, BASE)['operations']) == 1
)
check('Postman: query, header and apikey given as numbers', passed, why)

SECRETS['c8'] = key_secrets()


def broken_parse(doc, base):
    raise TypeError('boom')


with patched(api_spec, parse_document=broken_parse):
    try:
        result = run_import('c8', True)
        passed = result.get('ok') is False and bool(result.get('error'))
    except Exception as exc:  # noqa: BLE001
        result, passed = repr(exc), False
check('a parser crash is reported by the refresh instead of escaping it', passed, result)

# ---- a connection moved to another host keeps nothing from the old API ----
stale_map = api_map.merge(None, [bare_op('GET', '/old-thing', 'old thing')], 'learned')


def paths_in_map(cid):
    return [op['path'] for op in (api_map.load(cid) or {}).get('operations', [])]


SECRETS['mv1'] = {'base_url': 'https://gone.example/v1', 'api_key': KEY}
api_map.save('mv1', stale_map)
result = run_import('mv1', True)
check(
    'a new host without a description leaves no trace of the old map',
    result.get('ok') is False and api_map.load('mv1') is None,
    api_map.load('mv1'),
)
SECRETS['mv2'] = key_secrets()
api_map.save('mv2', stale_map)
result = run_import('mv2', True)
mv2_paths = paths_in_map('mv2')
check(
    "a new host's map lists only that host's endpoints",
    result.get('ok') and '/old-thing' not in mv2_paths and mv2_paths,
    mv2_paths,
)
SECRETS['mv3'] = dict(SECRETS['mv2'])
api_map.save('mv3', stale_map)
result = run_import('mv3', False)
mv3_paths = paths_in_map('mv3')
check(
    'refreshing on the same host keeps the learned rows',
    result.get('ok') and '/old-thing' in mv3_paths,
    mv3_paths,
)

# ==== Part F: follow-ups from the pull request review ====

# ---- "truncated" reflects the most recent read, not an earlier one ----
SECRETS['tr1'] = key_secrets()
with patched(
    api_spec, parse_document=lambda doc, base: dict(REAL_PARSE(doc, base), truncated=True)
):
    first_read = run_import('tr1', True)
second_read = run_import('tr1', False)
check(
    'a description that had to be cut flags the map truncated',
    first_read.get('ok') and first_read.get('truncated'),
    first_read,
)
check(
    'a later full read clears the flag',
    second_read.get('ok') and not second_read.get('truncated'),
    second_read,
)


# ---- deleting a connection mid-import leaves no map behind ----
def drop_connection(cid):
    SECRETS.pop(cid, None)
    return True


mcp_store.delete_connection = drop_connection
REAL_FETCH = api_spec.fetch_spec


async def fetch_then_delete(secrets):
    fetched = await REAL_FETCH(secrets)
    # Meanwhile the owner deletes the connection.
    await purge.purge_connection('gone1', mode='hard')
    return fetched


SECRETS['gone1'] = key_secrets()
with patched(api_spec, fetch_spec=fetch_then_delete):
    result = run_import('gone1', True)
check(
    'an import finishing after its connection was deleted saves nothing and says so',
    api_map.load('gone1') is None
    and not (api_map.MAP_DIR / 'gone1.json').exists()
    and result.get('ok') is False
    and result.get('error'),
    result,
)

SECRETS['gone2'] = key_secrets()
run_import('gone2', True)


def write_then_drop(cid):
    # The import's own save lands between the steps of the delete, while the connection exists.
    api_map.save(cid, api_map.merge(None, [bare_op('GET', '/late')], 'openapi'))
    return drop_connection(cid)


mcp_store.delete_connection = write_then_drop
purge_report = asyncio.run(purge.purge_connection('gone2', mode='hard'))
check(
    'a map saved while its connection is being deleted does not survive the delete',
    api_map.load('gone2') is None,
    purge_report,
)
mcp_store.delete_connection = lambda cid: True

# ---- the card's (i) tooltip mentions the GraphQL limit ----
for locale in ('vi', 'en'):
    locale_strings = json.loads(
        (ROOT / 'dashboard' / 'i18n' / f'{locale}.json').read_text(encoding='utf-8')
    )
    tooltip = locale_strings['cs.api_map_info']
    check(
        f'the (i) says a GraphQL API needs Full access even to read ({locale})',
        'GraphQL' in tooltip,
        tooltip,
    )

print()
print(f'{len(failed)} failed' if failed else 'all passed')
raise SystemExit(1 if failed else 0)
