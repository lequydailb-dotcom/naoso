"""Turn a published API description (OpenAPI 3, Swagger 2, Postman 2.x) into API map rows.

The custom API connector (`http-api`, see http_api_mcp.py) hands every engine a single tool,
`api_request`. With no list of endpoints the model has to guess paths, so this module reads the
description an API already publishes and flattens it into rows that api_map.py stores per
connection and `api_search` looks through. One row:

    {"method": "GET", "path": "/orders/{id}", "operation_id": "getOrder", "summary": "Get one order",
     "tags": ["orders"], "params": [{"name", "in", "required", "type", "description"}],
     "body": {...} or None, "source": "openapi", "verified": False}

Promises checked by tests/python/test_api_map.py (section A):
- `path` is relative to the connection's base URL and never doubled ("/v1/v1/orders"), whatever
  server the description names. A path that falls outside the base path becomes an absolute URL
  on the base host, which api_request accepts.
- An enormous description keeps at most MAX_OPERATIONS rows and reports the cut. A `$ref` that
  loops or nests too deep is cut short instead of recursing until Python gives up. Only local
  refs ("#/...") are followed; nothing is ever downloaded because of a ref.
- An auth hint is only offered when exactly one supported scheme is declared; otherwise there is
  a note and no style.
- `fetch_spec` sends the key and extra headers to the base URL's own origin only, never to a
  separate documentation host.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

import httpx

import fastyaml
import http_api_mcp
import localefmt
import oauth_mcp

# Size limits. YAML aliases let a few kilobytes of text repeat one large node thousands of times,
# so several of these count work done while reading rather than the length of the input.
MAX_SPEC_BYTES = 10_000_000  # larger descriptions are not downloaded at all
MAX_OPERATIONS = 5000  # rows kept from one description
DESC_CHARS = 300  # length of a kept summary or field description
BODY_DEPTH = 3  # levels of a request body schema kept under its root
REF_DEPTH = 12  # $ref hops followed along one chain
BODY_NODES = 300  # schema nodes kept per body, so a single endpoint stays readable
MAX_ENUM = 20
MAX_TAGS = 5
MAX_PARAMS = 100  # parameters kept per operation
LIST_SCANNED = 300  # entries looked at in any one list (parameters, headers, enum values...)
TEXT_SCANNED = 4000  # characters of one string looked at before it is cut
# Serialized size of all operations of one description; the stored map keeps 8 MB of it.
PARSE_BYTES = 16_000_000
PM_VISITS = 50_000  # Postman items and folders walked
PM_BODY_CHARS = 20_000_000  # raw Postman request bodies parsed as JSON, summed
PROBE_PATHS = (
    '/openapi.json',
    '/openapi.yaml',
    '/swagger.json',
    '/v3/api-docs',
    '/api-docs',
    '/swagger/v1/swagger.json',
)
FETCH_TIMEOUT = 30.0
FETCH_BUDGET_S = 90.0  # time for all probes together
MAX_REDIRECTS = 5

_HTTP_METHODS = ('get', 'put', 'post', 'delete', 'options', 'head', 'patch')
_PARAM_IN = ('query', 'path', 'header')
_SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')
_QUERY_NAME = re.compile(r'^[A-Za-z0-9_.\-\[\]]+$')
_TEMPLATE_VAR = re.compile(r'\{([^{}/]+)\}')
_POSTMAN_VAR = re.compile(r'\{\{([^{}]+)\}\}')
NOTE_SEVERAL = 'several auth schemes declared'
NOTE_PACK = 'needs a ready-made pack (token exchange)'
NOTE_UNSUPPORTED = 'unsupported auth scheme'

_JSON_TYPE = 'application/json'
_FORM_TYPE = 'application/x-www-form-urlencoded'
_MULTIPART_TYPE = 'multipart/form-data'
_BEARER_STYLE = 'Authorization: Bearer {key}'
_BASIC_STYLE = 'Authorization: Basic {key}'
_ACCEPT = 'application/json, application/yaml, text/yaml;q=0.9, */*;q=0.5'


class SpecError(ValueError):
    """Raised when the text or document is not an OpenAPI 3, Swagger 2 or Postman 2.x file."""


# --------------------------------------------------------------------------------------------
# Small readers that never trust the document's shape
# --------------------------------------------------------------------------------------------
def _text_of(value) -> str:
    """A scalar rendered as text, "" for anything else.

    str() of a list or map that YAML aliases repeat would spell every repetition out.
    """
    if isinstance(value, str):
        return value
    return str(value) if isinstance(value, (bool, int, float)) else ''


def _first(value, count=LIST_SCANNED) -> list:
    """The leading entries of a list, [] for anything else (an aliased list is re-read each use)."""
    if not isinstance(value, list):
        return []
    return value[:count]


def _short(value, limit=DESC_CHARS) -> str:
    """Whitespace-collapsed text cut to `limit` characters with "..." when longer."""
    if isinstance(value, dict):  # Postman descriptions can be {"content": ...}
        value = value.get('content')
    if not isinstance(value, str):
        return ''
    # The same text may be shared by thousands of operations, so only its head is looked at.
    oversized = len(value) > TEXT_SCANNED
    squeezed = ' '.join(value[:TEXT_SCANNED].split())
    if oversized or len(squeezed) > limit:
        return squeezed[: limit - 3].rstrip() + '...'
    return squeezed


def _scalars(values) -> list:
    kept = []
    for value in _first(values):
        if value is None or isinstance(value, (str, int, float, bool)):
            kept.append(value)
    return kept[:MAX_ENUM]


def _hint(style: str = '', note: str = '') -> dict:
    return {'style': style, 'note': note}


def _param_row(name: str, where: str, required: bool, kind: str = '', about: str = '') -> dict:
    return {
        'name': name[:100],
        'in': where,
        'required': required,
        'type': kind,
        'description': about,
    }


# --------------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------------
def load_text(text: str) -> dict:
    """Parse as JSON, else as YAML. An HTML page or a non-object raises SpecError."""
    body = str(text or '').lstrip('\ufeff').strip()
    if not body or body.startswith('<'):
        raise SpecError('not a JSON or YAML document')
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        try:
            doc = fastyaml.safe_load(body)
        except Exception as exc:  # YAML errors, RecursionError on absurd nesting
            raise SpecError(f'neither JSON nor YAML ({type(exc).__name__})') from None
    if isinstance(doc, dict):
        return doc
    raise SpecError('the document is not an object')


def _detect_kind(doc) -> str:
    if not isinstance(doc, dict):
        return ''
    if _text_of(doc.get('openapi')).startswith('3'):
        return 'openapi3'
    if _text_of(doc.get('swagger')) == '2.0':
        return 'swagger2'
    info = doc.get('info')
    if not isinstance(info, dict):
        return ''
    if 'postman' in _text_of(info.get('schema')).lower() and isinstance(doc.get('item'), list):
        return 'postman'
    return ''


# --------------------------------------------------------------------------------------------
# Paths and servers
# --------------------------------------------------------------------------------------------
def normalize_path(server_url: str, op_path: str, base_url: str) -> str:
    """Path of an operation relative to the connection's base URL.

    The host of the base URL always wins: the owner typed it, and descriptions often name the
    production host while the owner works against a sandbox. Only the server's PATH is used.
    When server path plus operation path lies under the base path, the base path is removed
    ("/v1" + "/orders" under ".../v1" gives "/orders"); otherwise the answer is an absolute URL on
    the base host. With no server declared at all, the operation path is taken as it is.
    """
    base = urlsplit(str(base_url or ''))
    base_prefix = base.path.rstrip('/')
    server = str(server_url or '').strip()
    if _SCHEME_RE.match(server):
        server_prefix = urlsplit(server).path
    else:
        server_prefix = server.split('?', 1)[0]
    operation = '/' + str(op_path or '').strip().lstrip('/')
    combined = server_prefix.rstrip('/') + operation
    if not combined.startswith('/'):
        combined = '/' + combined
    if not base_prefix:
        return combined
    if combined == base_prefix:
        return '/'
    if combined.startswith(base_prefix + '/'):
        return combined[len(base_prefix) :]
    if server:
        return f'{base.scheme}://{base.netloc}{combined}'
    return operation


def _hostname(url) -> str:
    try:
        if not _SCHEME_RE.match(url):
            return ''
        return (urlsplit(url).hostname or '').lower()
    except ValueError:
        return ''


def _apply_server_variables(url: str, variables) -> str:
    """Replace {name} with the variable's default, leaving unknown names alone."""
    if not isinstance(variables, dict):
        return url

    def substitute(match):
        spec = variables.get(match.group(1))
        default = spec.get('default') if isinstance(spec, dict) else None
        if isinstance(default, (str, int, float)):
            return str(default)
        return match.group(0)

    return _TEMPLATE_VAR.sub(substitute, url)


def _pick_server(servers, base_url) -> str:
    """The declared server on the base URL's host, else the first declared one (path only matters)."""
    declared = [
        _apply_server_variables(entry['url'].strip(), entry.get('variables'))
        for entry in _first(servers, 50)
        if isinstance(entry, dict) and isinstance(entry.get('url'), str)
    ]
    if not declared:
        return ''
    wanted = _hostname(str(base_url or ''))
    if wanted:
        for url in declared:
            if _hostname(url) == wanted:
                return url
    return declared[0]


# --------------------------------------------------------------------------------------------
# $ref resolution and schemas
# --------------------------------------------------------------------------------------------
class _RefIndex:
    """Looks up local JSON pointers ("#/components/schemas/Order") inside one document."""

    def __init__(self, doc):
        self.doc = doc

    def get(self, ref):
        if not (isinstance(ref, str) and ref.startswith('#/')):
            return None
        node = self.doc
        for raw_part in ref[2:].split('/'):
            key = unquote(raw_part).replace('~1', '/').replace('~0', '~')
            if isinstance(node, dict) and key in node:
                node = node[key]
            elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
                node = node[int(key)]
            else:
                return None
        return node


def _short_ref(ref) -> str:
    return str(ref).rsplit('/', 1)[-1][:80]


def _resolve(index, node, trail=()):
    """Follow a $ref chain; returns (node, refs walked so far).

    A loop, a dangling ref or an over-long chain is replaced by {"$ref": "<name>"}.
    """
    for hop in itertools.count():
        if not isinstance(node, dict):
            break
        ref = node.get('$ref')
        if not isinstance(ref, str):
            break
        target = None
        if hop < REF_DEPTH and ref not in trail:
            target = index.get(ref)
        if target is None:
            return {'$ref': _short_ref(ref)}, trail
        trail = (*trail, ref)
        node = target
    return node, trail


class _NodeBudget:
    """How many more schema nodes one body may still produce."""

    def __init__(self, left=BODY_NODES):
        self.left = left


class _ParseAllowance:
    """Work one description may cost across all its operations (see the limits at the top)."""

    def __init__(self):
        self.bytes_left = PARSE_BYTES
        self.visits_left = PM_VISITS
        self.body_chars_left = PM_BODY_CHARS
        self.truncated = False


def _compact_schema(index, node, depth, budget, trail=()):
    """A small copy of a JSON schema: type, format, description, enum, properties, required,
    items, oneOf and anyOf."""
    node, trail = _resolve(index, node, trail)
    if not isinstance(node, dict):
        return {}
    if set(node) == {'$ref'}:
        return dict(node)
    budget.left -= 1
    result = {}
    declared_type = node.get('type')
    if isinstance(declared_type, str):
        result['type'] = declared_type
    elif isinstance(declared_type, list):
        result['type'] = [_text_of(entry) for entry in declared_type[:5]]
    if isinstance(node.get('format'), str):
        result['format'] = node['format'][:40]
    about = _short(node.get('description'))
    if about:
        result['description'] = about
    if isinstance(node.get('enum'), list):
        result['enum'] = _scalars(node['enum'])
    if depth >= BODY_DEPTH or budget.left <= 0:
        return result

    # allOf members contribute their properties, required names and type as if inline.
    sources = [node]
    if isinstance(node.get('allOf'), list):
        for member in node['allOf'][:10]:
            resolved, _ = _resolve(index, member, trail)
            if isinstance(resolved, dict):
                sources.append(resolved)
    properties = {}
    required = []
    for source in sources:
        fields = source.get('properties')
        if isinstance(fields, dict):
            for field_name, sub_schema in itertools.islice(fields.items(), BODY_NODES):
                if budget.left <= 0:
                    break
                if str(field_name) in properties:
                    continue
                properties[str(field_name)[:100]] = _compact_schema(
                    index, sub_schema, depth + 1, budget, trail
                )
        if isinstance(source.get('required'), list):
            required.extend(name for name in _first(source['required']) if isinstance(name, str))
        if 'type' not in result and isinstance(source.get('type'), str):
            result['type'] = source['type']
    if properties:
        result['properties'] = properties
    if required:
        result['required'] = list(dict.fromkeys(required))[:50]
    if 'items' in node and budget.left > 0:
        result['items'] = _compact_schema(index, node['items'], depth + 1, budget, trail)
    for combinator in ('oneOf', 'anyOf'):
        choices = node.get(combinator)
        if isinstance(choices, list) and budget.left > 0:
            result[combinator] = [
                _compact_schema(index, choice, depth + 1, budget, trail) for choice in choices[:5]
            ]
    return result


def _guess_schema(value, depth, budget):
    """Schema inferred from an example value (Postman request bodies)."""
    budget.left -= 1
    if isinstance(value, bool):
        return {'type': 'boolean'}
    if isinstance(value, (int, float)):
        return {'type': 'number'}
    if isinstance(value, str):
        return {'type': 'string'}
    if isinstance(value, list):
        guessed = {'type': 'array'}
        if value and depth < BODY_DEPTH and budget.left > 0:
            guessed['items'] = _guess_schema(value[0], depth + 1, budget)
        return guessed
    if not isinstance(value, dict):
        return {}
    guessed = {'type': 'object'}
    if depth >= BODY_DEPTH:
        return guessed
    fields = {}
    for key, item in value.items():
        if budget.left <= 0:
            break
        fields[str(key)[:100]] = _guess_schema(item, depth + 1, budget)
    guessed['properties'] = fields
    return guessed


# --------------------------------------------------------------------------------------------
# Auth hint
# --------------------------------------------------------------------------------------------
def _style_for(scheme) -> dict:
    if not isinstance(scheme, dict):
        return _hint(note=NOTE_UNSUPPORTED)
    scheme_type = _text_of(scheme.get('type')).lower()
    if scheme_type == 'apikey':
        key_name = _text_of(scheme.get('name')).strip()
        location = _text_of(scheme.get('in')).lower()
        if location == 'header' and http_api_mcp._HEADER_NAME.match(key_name):
            return _hint(f'{key_name}: {{key}}')
        if location == 'query' and _QUERY_NAME.match(key_name):
            return _hint(f'?{key_name}={{key}}')
        return _hint(note=NOTE_UNSUPPORTED)
    if scheme_type == 'http':
        http_scheme = _text_of(scheme.get('scheme')).lower()
        known = {'bearer': _BEARER_STYLE, 'basic': _BASIC_STYLE}
        if http_scheme in known:
            return _hint(known[http_scheme])
        return _hint(note=NOTE_UNSUPPORTED)
    if scheme_type == 'basic':  # Swagger 2 spelling
        return _hint(_BASIC_STYLE)
    if scheme_type in ('oauth2', 'openidconnect'):
        return _hint(note=NOTE_PACK)
    return _hint(note=NOTE_UNSUPPORTED)


def _auth_from_schemes(index, schemes) -> dict:
    declared = []
    if isinstance(schemes, dict):
        for entry in itertools.islice(schemes.values(), 20):
            resolved, _ = _resolve(index, entry)
            if isinstance(resolved, dict):
                declared.append(resolved)
    if len(declared) == 1:
        return _style_for(declared[0])
    return _hint(note=NOTE_SEVERAL if declared else '')


def _postman_auth(auth) -> dict:
    if not isinstance(auth, dict):
        return _hint()
    auth_type = _text_of(auth.get('type')).lower()
    if auth_type in ('', 'noauth'):
        return _hint()
    if auth_type == 'bearer':
        return _hint(_BEARER_STYLE)
    if auth_type == 'basic':
        return _hint(_BASIC_STYLE)
    if auth_type == 'apikey':
        settings = {}
        for entry in _first(auth.get('apikey')):
            if isinstance(entry, dict):
                settings[_text_of(entry.get('key'))] = entry.get('value')
        return _style_for(
            {'type': 'apiKey', 'name': settings.get('key'), 'in': settings.get('in') or 'header'}
        )
    if auth_type in ('oauth2', 'oauth1'):
        return _hint(note=NOTE_PACK)
    return _hint(note=NOTE_UNSUPPORTED)


def _auth_params(auth) -> set:
    """(name, location) pairs the server fills in itself, so the model is never asked for them."""
    filled = {('authorization', 'header')}
    style = auth.get('style') or ''
    query_style = re.fullmatch(r'\?([^=]+)=\{key\}', style)
    if query_style:
        filled.add((query_style.group(1).lower(), 'query'))
    elif ':' in style:
        header_name = style.split(':', 1)[0].strip().lower()
        filled.add((header_name, 'header'))
    return filled


# --------------------------------------------------------------------------------------------
# OpenAPI 3 and Swagger 2
# --------------------------------------------------------------------------------------------
def _collect_params(index, entries, kind, skip) -> dict:
    """Parameters keyed by (name, location), at most MAX_PARAMS of them."""
    found = {}
    for raw in _first(entries):
        if len(found) >= MAX_PARAMS:
            break
        param, _ = _resolve(index, raw)
        if not isinstance(param, dict):
            continue
        name = param.get('name')
        where = _text_of(param.get('in')).lower()
        if not isinstance(name, str) or where not in _PARAM_IN:
            continue
        if (name.lower(), where) in skip:
            continue
        if kind == 'swagger2':
            holder = param
        else:
            holder, _ = _resolve(index, param.get('schema'))
            if not isinstance(holder, dict):
                holder = {}
        value_type = holder.get('type')
        choices = holder.get('enum')
        about = _short(param.get('description'))
        if isinstance(choices, list) and choices:
            listed = ', '.join(str(choice) for choice in _scalars(choices))
            prefix = f'{about} ' if about else ''
            about = _short(f'{prefix}One of: {listed}')
        found[(name, where)] = _param_row(
            name,
            where,
            bool(param.get('required')) or where == 'path',
            value_type if isinstance(value_type, str) else '',
            about,
        )
    return found


def _openapi3_body(index, request_body):
    body, trail = _resolve(index, request_body)
    if not isinstance(body, dict):
        return None
    content = body.get('content')
    if not (isinstance(content, dict) and content):
        return None
    media_types = list(itertools.islice(content, 20))
    chosen = media_types[0]
    for media_type in media_types:
        if 'json' in _text_of(media_type).lower():
            chosen = media_type
            break
    media = content.get(chosen)
    schema = media.get('schema') if isinstance(media, dict) else None
    described = {
        'content_type': _text_of(chosen)[:80],
        'schema': _compact_schema(index, schema, 0, _NodeBudget(), trail),
    }
    if body.get('required'):
        described['required'] = True
    return described


def _swagger2_body(index, entries):
    """A Swagger 2 body comes from an `in: body` parameter, or else from formData parameters."""
    json_body = None
    form_fields = {}
    for raw in entries:
        param, _ = _resolve(index, raw)
        if not isinstance(param, dict):
            continue
        where = _text_of(param.get('in')).lower()
        if where == 'body':
            json_body = {
                'content_type': _JSON_TYPE,
                'schema': _compact_schema(index, param.get('schema'), 0, _NodeBudget()),
            }
            continue
        if where != 'formdata' or not isinstance(param.get('name'), str):
            continue
        if len(form_fields) >= MAX_PARAMS:
            continue
        field_type = param.get('type')
        form_fields[param['name'][:100]] = {
            'type': field_type if isinstance(field_type, str) else '',
            'description': _short(param.get('description')),
            'required': bool(param.get('required')),
        }
    if json_body:
        return json_body
    if not form_fields:
        return None
    has_file = any(field['type'] == 'file' for field in form_fields.values())
    return {
        'content_type': _MULTIPART_TYPE if has_file else _FORM_TYPE,
        'schema': {'type': 'object', 'properties': form_fields},
    }


def _swagger2_server(doc) -> str:
    host = _text_of(doc.get('host')).strip()
    base_path = _text_of(doc.get('basePath'))
    if not host:
        return base_path
    scheme = (_first(doc.get('schemes'), 1) or ['https'])[0]
    return f'{_text_of(scheme) or "https"}://{host}{base_path}'


def _operation_tags(op) -> list:
    tags = [
        str(tag)[:60] for tag in _first(op.get('tags'), MAX_TAGS * 4) if isinstance(tag, (str, int))
    ]
    return tags[:MAX_TAGS]


def _openapi_ops(doc, base_url, kind, skip):
    index = _RefIndex(doc)
    if kind == 'swagger2':
        server = _swagger2_server(doc)
    else:
        server = _pick_server(doc.get('servers'), base_url)
    paths = doc.get('paths')
    if not isinstance(paths, dict):
        return
    for raw_path, path_item in paths.items():
        path_item, _ = _resolve(index, path_item)
        if not (isinstance(path_item, dict) and isinstance(raw_path, str)):
            continue
        item_server = server
        item_servers = path_item.get('servers')
        if kind == 'openapi3' and isinstance(item_servers, list) and item_servers:
            item_server = _pick_server(item_servers, base_url)
        common = _collect_params(index, path_item.get('parameters'), kind, skip)
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            params = {**common, **_collect_params(index, op.get('parameters'), kind, skip)}
            if kind == 'swagger2':
                # Path-level parameters first, so the operation's own body parameter wins.
                merged = _first(path_item.get('parameters')) + _first(op.get('parameters'))
                body = _swagger2_body(index, merged)
            else:
                body = _openapi3_body(index, op.get('requestBody'))
            description = _text_of(op.get('description'))[:TEXT_SCANNED].strip()
            opening_line = description.split('\n', 1)[0]
            yield {
                'method': method.upper(),
                'path': normalize_path(item_server, raw_path, base_url),
                'operation_id': _text_of(op.get('operationId'))[:120],
                'summary': _short(op.get('summary')) or _short(opening_line),
                'tags': _operation_tags(op),
                'params': list(params.values())[:MAX_PARAMS],
                'body': body,
                'source': 'openapi',
                'verified': False,
            }


# --------------------------------------------------------------------------------------------
# Postman
# --------------------------------------------------------------------------------------------
def _postman_segment(segment) -> str:
    """One path segment with Postman variables turned into {name} placeholders."""
    if isinstance(segment, dict):
        segment = segment.get('value')
    segment = _text_of(segment)
    if len(segment) > 1 and segment.startswith(':'):
        return '{' + segment[1:] + '}'
    return _POSTMAN_VAR.sub(r'{\1}', segment)


def _joined_path(segments) -> str:
    kept = [piece for piece in (_postman_segment(segment) for segment in segments) if piece]
    return '/' + '/'.join(kept)


def _pm_url(url):
    """(server URL, path, query names) of a Postman url, given as an object or a raw string."""
    if isinstance(url, dict) and isinstance(url.get('path'), (list, str)):
        path = url['path']
        if isinstance(path, list):
            segments = _first(path, 100)
        else:
            segments = path[:TEXT_SCANNED].split('/')
        host = url.get('host')
        if isinstance(host, list):
            host = '.'.join(_text_of(label) for label in _first(host, 20))
        else:
            host = _text_of(host)
        server = ''
        if host and '{{' not in host:
            server = f'{_text_of(url.get("protocol")) or "https"}://{host}'
        query = [
            entry.get('key')
            for entry in _first(url.get('query'))
            if isinstance(entry, dict) and not entry.get('disabled')
        ]
        return server, _joined_path(segments), query
    raw = url.get('raw') if isinstance(url, dict) else url
    raw = _text_of(raw)[:TEXT_SCANNED].strip().split('#', 1)[0]
    address, _, query_string = raw.partition('?')
    query = [pair.split('=', 1)[0] for pair in query_string.split('&') if pair]
    server = ''
    if address.startswith('{{'):
        # "{{baseUrl}}/orders": the variable stands for the server.
        closing = address.find('}}')
        address = address[closing + 2 :] if closing >= 0 else ''
    elif _SCHEME_RE.match(address):
        parts = urlsplit(address)
        server = f'{parts.scheme}://{parts.netloc}'
        address = parts.path
    elif address and not address.startswith('/'):
        host, _, address = address.partition('/')
        server = 'https://' + host
    return server, _joined_path(address.split('/')), query


def _postman_body(body, allowance):
    if not isinstance(body, dict):
        return None
    mode = _text_of(body.get('mode'))
    raw = body.get('raw')
    if mode == 'raw' and isinstance(raw, str) and raw[:TEXT_SCANNED].strip():
        allowance.body_chars_left -= len(raw)
        as_example = {'content_type': 'text/plain', 'example': _short(raw)}
        if allowance.body_chars_left < 0:
            # Enough bodies parsed already: keep only the start as an example.
            return as_example
        try:
            value = json.loads(_POSTMAN_VAR.sub('0', raw))
        except (ValueError, RecursionError):
            return as_example
        return {'content_type': _JSON_TYPE, 'schema': _guess_schema(value, 0, _NodeBudget())}
    if mode not in ('urlencoded', 'formdata') or not isinstance(body.get(mode), list):
        return None
    fields = {}
    for entry in _first(body[mode]):
        if not isinstance(entry, dict) or entry.get('disabled'):
            continue
        key = _text_of(entry.get('key'))
        if not key or len(fields) >= MAX_PARAMS:
            continue
        fields[key[:100]] = {
            'type': 'file' if entry.get('type') == 'file' else 'string',
            'description': _short(entry.get('description')),
        }
    content_type = _MULTIPART_TYPE if mode == 'formdata' else _FORM_TYPE
    return {'content_type': content_type, 'schema': {'type': 'object', 'properties': fields}}


def _postman_requests(entries, folder, depth, allowance):
    """Yield (item, folder name) for every request, walking folders depth first."""
    for entry in _first(entries, PM_VISITS):
        if allowance.visits_left <= 0:
            # A folder repeated through aliases: stop here; the map is marked truncated.
            allowance.truncated = True
            return
        allowance.visits_left -= 1
        if not isinstance(entry, dict):
            continue
        children = entry.get('item')
        if isinstance(children, list):
            if depth < 30:
                sub_folder = (_text_of(entry.get('name')) or folder)[:60]
                yield from _postman_requests(children, sub_folder, depth + 1, allowance)
        elif 'request' in entry:
            yield entry, folder


def _postman_params(path, query_names, headers, skip) -> dict:
    params = {}
    for name in _TEMPLATE_VAR.findall(path):
        params[(name, 'path')] = _param_row(name, 'path', True)
    for raw_name in query_names:
        name = _text_of(raw_name)
        if name and (name.lower(), 'query') not in skip:
            params[(name, 'query')] = _param_row(name, 'query', False)
    for header in _first(headers):
        if not isinstance(header, dict) or header.get('disabled'):
            continue
        key = header.get('key')
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if (lowered, 'header') in skip or lowered == 'content-type':
            continue
        params[(key, 'header')] = _param_row(
            key, 'header', False, about=_short(header.get('description'))
        )
    return params


def _postman_ops(doc, base_url, skip, allowance):
    for item, folder in _postman_requests(doc.get('item'), '', 0, allowance):
        request = item['request']
        if isinstance(request, str):
            request = {'url': request, 'method': 'GET'}
        if not isinstance(request, dict):
            continue
        method = (_text_of(request.get('method')) or 'GET').upper()
        if method.lower() not in _HTTP_METHODS:
            continue
        server, path, query_names = _pm_url(request.get('url'))
        params = _postman_params(path, query_names, request.get('header'), skip)
        yield {
            'method': method,
            'path': normalize_path(server, path, base_url),
            'operation_id': '',
            'summary': _short(item.get('name')) or _short(request.get('description')),
            'tags': [folder] if folder else [],
            'params': list(params.values())[:MAX_PARAMS],
            'body': _postman_body(request.get('body'), allowance),
            'source': 'openapi',
            'verified': False,
        }


# --------------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------------
def parse_document(doc: dict, base_url: str) -> dict:
    """{"kind", "title", "operations", "truncated", "auth": {"style", "note"}}.

    Raises SpecError for anything that is not one of the three supported formats.
    """
    kind = _detect_kind(doc)
    if not kind:
        raise SpecError('not an OpenAPI 3, Swagger 2 or Postman 2 document')
    info = doc.get('info')
    if not isinstance(info, dict):
        info = {}
    allowance = _ParseAllowance()
    if kind == 'postman':
        auth = _postman_auth(doc.get('auth'))
        rows = _postman_ops(doc, base_url, _auth_params(auth), allowance)
    else:
        if kind == 'openapi3':
            components = doc.get('components')
            schemes = components.get('securitySchemes') if isinstance(components, dict) else None
        else:
            schemes = doc.get('securityDefinitions')
        auth = _auth_from_schemes(_RefIndex(doc), schemes)
        rows = _openapi_ops(doc, base_url, kind, _auth_params(auth))
    kept = []
    seen = set()
    truncated = False
    for row in rows:
        identity = f'{row["method"]} {row["path"]}'
        if identity in seen:
            continue
        if len(kept) >= MAX_OPERATIONS:
            truncated = True
            break
        allowance.bytes_left -= len(json.dumps(row))
        if allowance.bytes_left < 0:
            truncated = True
            break
        seen.add(identity)
        kept.append(row)
    title = info.get('title') or info.get('name') or ''
    return {
        'kind': kind,
        'title': _short(title, 200),
        'operations': kept,
        'truncated': truncated or allowance.truncated,
        'auth': auth,
    }


def _candidates(secrets, base):
    """(URLs to try in order, the docs link if it heads that list else "")."""
    docs = str(secrets.get('docs_url') or '').strip()
    urls = []
    try:
        parsed_docs = urlsplit(docs)
        if parsed_docs.scheme in ('http', 'https') and parsed_docs.hostname:
            urls.append(docs)
    except ValueError:
        docs = ''
    base_parts = urlsplit(base)
    urls.extend(urljoin(base, probe.lstrip('/')) for probe in PROBE_PATHS)
    if base_parts.path.strip('/'):
        root = f'{base_parts.scheme}://{base_parts.netloc}'
        urls.extend(root + probe for probe in PROBE_PATHS)
    docs_first = docs if urls and urls[0] == docs else ''
    return list(dict.fromkeys(urls)), docs_first


def _secret_in(text, secret_values) -> bool:
    """True when `text` contains one of the secrets, as is or URL-encoded."""
    haystack = str(text or '')
    for secret in secret_values:
        if not secret or len(secret) < 4:
            continue
        for form in (secret, quote(secret, safe=''), quote_plus(secret)):
            if form in haystack:
                return True
    return False


def _away_from_home(url, auth_query):
    """Strip the key's query parameters from a redirect that leaves the base origin.

    A server redirecting with `$request_uri` copies the whole query string, key included.
    """
    if not auth_query:
        return url
    parts = urlsplit(url)
    dropped = {str(name) for name in auth_query}
    remaining = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name not in dropped
    ]
    return urlunsplit(parts._replace(query=urlencode(remaining)))


async def _read_capped(resp):
    """The response body as text, or (None, 'too_big') past MAX_SPEC_BYTES."""
    pieces = []
    received = 0
    async for piece in resp.aiter_bytes():
        received += len(piece)
        if received > MAX_SPEC_BYTES:
            return None, 'too_big'
        pieces.append(piece)
    payload = b''.join(pieces)
    try:
        return payload.decode(resp.charset_encoding or 'utf-8', errors='replace'), ''
    except LookupError:  # a charset Python does not know ("utf8mb4"): read it as UTF-8
        return payload.decode('utf-8', errors='replace'), ''


async def _download(client, url, origin, auth_headers, auth_query, extra, secret_values=()):
    """(text, reason) for one candidate URL, following redirects by hand.

    The key and extra headers only travel to the base origin, checked again on every hop. A hop
    away from both the base host and the address originally asked for must carry no secret in
    its URL and must be a public https address; otherwise a description server could aim the
    Naota server at loopback, the local network or a cloud metadata endpoint.
    """
    trusted = {origin, http_api_mcp._origin(url)}
    for _hop in range(MAX_REDIRECTS + 1):
        headers = {'Accept': _ACCEPT}
        params = None
        if http_api_mcp._origin(url) == origin:
            headers.update(extra)
            headers.update(auth_headers)
            params = auth_query or None
        request = client.build_request('GET', url, headers=headers, params=params)
        resp = await client.send(request, stream=True)
        try:
            location = resp.headers.get('location') if resp.is_redirect else None
            if location:
                url = urljoin(url, resp.headers['location'])
                if http_api_mcp._origin(url) != origin:
                    url = _away_from_home(url, auth_query)
                    if _secret_in(url, secret_values):
                        return None, 'redirect'
                if http_api_mcp._origin(url) not in trusted:
                    if not await oauth_mcp._public_https_url(url):
                        return None, 'redirect'
                continue
            if resp.status_code < 200 or resp.status_code >= 300:
                return None, f'HTTP {resp.status_code}'
            return await _read_capped(resp)
        finally:
            await resp.aclose()
    return None, 'redirects'


def _docs_reason(reason) -> str:
    if reason == 'web_page':
        return localefmt.chu(
            'Link tài liệu là một trang web, không phải file OpenAPI, Swagger hay Postman.',
            'The docs link is a web page, not an OpenAPI, Swagger or Postman file.',
        )
    if reason == 'too_big':
        return localefmt.chu(
            'File ở link tài liệu lớn hơn 10 MB.',
            'The file at the docs link is larger than 10 MB.',
        )
    return localefmt.chu(
        'Không tải được link tài liệu ({why}).',
        'Could not download the docs link ({why}).',
        why=reason,
    )


def _nothing_found_text() -> str:
    return localefmt.chu(
        'Không tìm thấy file mô tả API (OpenAPI, Swagger hoặc Postman) ở link tài liệu hay các '
        'đường dẫn quen thuộc. Có file đó thì dán link vào ô tài liệu của kết nối.',
        'No OpenAPI, Swagger or Postman description was found at the docs link or the usual '
        "paths. If you have one, paste its link into the connection's docs field.",
    )


async def fetch_spec(secrets: dict) -> tuple:
    """(doc, source_url, error). Tries the docs link, then the usual paths under the base URL,
    then the same paths at the base URL's root."""
    secrets = secrets or {}
    base, origin, problem = http_api_mcp._base(secrets)
    if problem:
        return None, '', problem
    auth_headers, auth_query, secret_values, auth_problem = http_api_mcp._auth(secrets)
    if auth_problem:
        auth_headers, auth_query, secret_values = {}, {}, []
    extra = http_api_mcp._extra_headers(secrets)
    secret_values = [*secret_values, *extra.values()]
    candidates, docs = _candidates(secrets, base)
    give_up_at = time.monotonic() + FETCH_BUDGET_S
    docs_failure = ''
    client = httpx.AsyncClient(
        timeout=FETCH_TIMEOUT, follow_redirects=False, transport=http_api_mcp._transport
    )
    async with client:
        for url in candidates:
            remaining = give_up_at - time.monotonic()
            if remaining <= 0:
                break
            from_docs = bool(docs) and url == docs
            attempt = _download(client, url, origin, auth_headers, auth_query, extra, secret_values)
            try:
                # httpx times out per read; a server dripping one byte at a time never trips it, so
                # the whole download gets the overall budget as well.
                text, reason = await asyncio.wait_for(attempt, remaining)
            except Exception as exc:  # noqa: BLE001 - a stranger's server; skip this candidate
                text, reason = None, type(exc).__name__
            if text is None:
                if from_docs:
                    docs_failure = reason
                continue
            try:
                doc = await asyncio.to_thread(load_text, text)
            except SpecError:
                doc = None
            if doc is not None and _detect_kind(doc):
                return doc, http_api_mcp._scrub(url, secret_values), ''
            if from_docs:
                docs_failure = 'web_page'
    message = _nothing_found_text()
    if docs_failure:
        message = _docs_reason(docs_failure) + ' ' + message
    return None, '', http_api_mcp._scrub(message, secret_values)
