"""The "custom API" connection (catalog id `http-api`, transport "internal").

Plenty of business software (shop tills, CRMs, couriers, e-invoice services) offers a REST API and a
key yet ships no MCP server. Here the owner types a base URL and a key once, on the Connections page,
and from then on every engine reaches that API through a single tool, `api_request`. The key is
attached server-side as the request leaves. Each API is its own connection; the hub prefixes the
tool names so several can live side by side.

The companion tool `api_search` looks things up in the connection's endpoint map (see api_map.py):
the operations parsed from the vendor's OpenAPI, Swagger or Postman file, each flagged "verified"
once a real call to it came back 2xx.

What `spec["secrets"]` may hold (decrypted by `mcp_store.resolved`):
    base_url       required, for instance https://api.example.com/v1
    api_key        required
    auth_style     optional. Blank means "Authorization: Bearer {key}". Other shapes:
                   "X-API-Key: {key}" (any header name, {key} gets substituted),
                   "X-Token" (just a header name, the key goes in as is),
                   "?api_key={key}" (sent as a query parameter).
                   With "Authorization: Basic {key}" and a "user:secret" key, the key is base64-ed.
    extra_headers  optional, "Name: value" lines added to every request (shop id, second secret...)
    docs_url       optional, a docs link the model may read; the map is imported from here too
    notes          optional, free text from the owner for the model

Guarantees (covered by tests/python/test_http_api_connector.py):
- The model never sees the key: it is left out of the tool text and scrubbed out of every reply.
- The key travels only to the base URL's own origin. Absolute paths elsewhere are refused and a
  redirect to another origin is reported, not followed.
- http:// is accepted only for loopback, private and one-label hosts, never across the internet.
- Permission levels key off `method` through the catalog's `call_rules`: GET/HEAD/OPTIONS count as
  reads, the rest needs Full access. A read therefore may not carry a body nor a header that
  overrides the method.
- Replies are capped at MAX_OUT characters for the model. A naota_code script (audience "raw")
  gets up to its own larger cap, since it filters the data and only prints what matters.
- With `auth_style` blank, the key shape guessed from the API description is used only if api_map
  recorded it for this very connection. Whatever the owner typed always takes precedence.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import re
from urllib.parse import quote, quote_plus, urljoin, urlsplit

import httpx

import localefmt

# Tests swap in an httpx.MockTransport; None means real network.
_transport = None

READ_METHODS = ('GET', 'HEAD', 'OPTIONS')
METHODS = READ_METHODS + ('POST', 'PUT', 'PATCH', 'DELETE')
TIMEOUT = 60.0
MAX_REDIRECTS = 5
MAX_READ = 2_000_000  # wire bytes kept for a normal call
MAX_OUT = 24_000  # characters the model may receive
RAW_READ_MAX = 3_000_000  # wire bytes kept when a script consumes the reply itself
SEARCH_LIMIT = 10
SEARCH_MAX = 30

# Headers a caller could use to sneak a write past a read-only permission.
_METHOD_SWAP_HEADERS = frozenset({'x-http-method-override', 'x-http-method', 'x-method-override'})
# Headers httpx manages itself; a caller's copy is silently dropped.
_TRANSPORT_HEADERS = frozenset({'host', 'content-length', 'transfer-encoding', 'connection'})
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_KEY_SLOT = re.compile(r'\{(?:api_)?key\}')
_QUERY_STYLE = re.compile(r'\??\s*([A-Za-z0-9_.\-\[\]]+)\s*=\s*\{(?:api_)?key\}')
_HAS_SCHEME = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:')
_LAN_SUFFIXES = ('.localhost', '.local', '.lan', '.internal', '.home.arpa')
_TEXT_MARKERS = ('json', 'xml', 'javascript', 'x-www-form-urlencoded')
_DEFAULT_AUTH = 'Authorization: Bearer {key}'


def _fail(vi_text, en_text):
    """An error line for the model, in the interface language."""
    return 'ERROR: ' + localefmt.chu(vi_text, en_text)


def _bad_auth_style():
    return _fail(
        "Cách gửi key phải có dạng 'Tên-header: ... {key}' hoặc '?tham_so={key}'.",
        "The key format must look like 'Header-Name: ... {key}' or '?param={key}'.",
    )


def _schema(tool_name, text, properties, required=None):
    input_schema = {'type': 'object', 'properties': properties, 'required': list(required or [])}
    return {'name': tool_name, 'description': text, 'inputSchema': input_schema}


# Connection settings ---------------------------------------------------------------------------


def _is_local_host(hostname: str) -> bool:
    """True for hosts that stay inside the owner's network, where plain http is tolerable."""
    name = (hostname or '').strip('[]').lower()
    if name == 'localhost' or name.endswith(_LAN_SUFFIXES):
        return True
    if ':' not in name and '.' not in name:
        # A bare LAN name such as "nas" or "printer".
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def _base(secrets):
    """Validate the base URL. Returns (base ending in "/", its origin, error text)."""
    typed = str(secrets.get('base_url') or '').strip()
    pieces = urlsplit(typed)
    if not pieces.hostname or pieces.scheme not in ('http', 'https'):
        problem = _fail(
            'Địa chỉ gốc của API phải bắt đầu bằng https:// (ví dụ https://api.ten-dich-vu.com/v1).',
            'The API base URL must start with https:// (for example https://api.example.com/v1).',
        )
        return '', '', problem
    if pieces.scheme == 'http' and not _is_local_host(pieces.hostname):
        problem = _fail(
            'Địa chỉ http:// sẽ gửi API key qua mạng không mã hoá. Dùng https://, hoặc http chỉ cho '
            'máy trong mạng nội bộ.',
            'An http:// address would send the API key unencrypted. Use https://, or http only for a '
            'machine on your local network.',
        )
        return '', '', problem
    normalized = typed.rstrip('/') + '/'
    return normalized, _origin(normalized), ''


def _origin(url):
    """(scheme, lowercase host, port) with the scheme's default port filled in."""
    pieces = urlsplit(url)
    default_port = 443 if pieces.scheme == 'https' else 80
    return (pieces.scheme, (pieces.hostname or '').lower(), pieces.port or default_port)


def _auth(secrets):
    """Work out where the key goes. Returns (headers, query, values to hide, error text)."""
    api_key = str(secrets.get('api_key') or '').strip()
    if not api_key:
        return {}, {}, [], _fail('Chưa có API key.', 'No API key is set.')
    style = str(secrets.get('auth_style') or '').strip() or _DEFAULT_AUTH
    hidden = [api_key]

    as_query = _QUERY_STYLE.fullmatch(style)
    if as_query:
        return {}, {as_query.group(1): api_key}, hidden, ''

    if ':' not in style:
        # Only a header name: the raw key is its value.
        if _HEADER_NAME.match(style):
            return {style: api_key}, {}, hidden, ''
        return {}, {}, [], _bad_auth_style()

    header, _, template = style.partition(':')
    header, template = header.strip(), template.strip()
    if not (_HEADER_NAME.match(header) and _KEY_SLOT.search(template)):
        return {}, {}, [], _bad_auth_style()
    filled = api_key
    if ':' in api_key and template.lower().startswith('basic '):
        filled = base64.b64encode(api_key.encode()).decode()
        hidden.append(filled)
    return {header: _KEY_SLOT.sub(filled, template)}, {}, hidden, ''


def _read_caps():
    """(wire bytes to keep, characters to return), depending on who consumes this result."""
    # when the audience cannot be read, the ordinary caps apply
    with contextlib.suppress(Exception):
        import code_mode
        import tool_result_shaper

        if tool_result_shaper.audience() == 'raw':
            return RAW_READ_MAX, code_mode.CALL_RESULT_MAX
    return MAX_READ, MAX_OUT


def _mapped_auth_style(connection_id) -> str:
    """Key shape that api_map stored for this connection, else "".

    Imported lazily because api_map pulls in api_spec, and api_spec imports this module.
    """
    if not connection_id:
        return ''
    try:
        import api_map

        return api_map.applied_auth_style(str(connection_id))
    except Exception:
        return ''


def _path_under_base(url, base) -> str:
    """Path of `url` relative to the base path (starting with "/"), or the full URL if outside."""
    target, root = urlsplit(str(url)), urlsplit(base)
    root_path = root.path.rstrip('/')
    target_path = target.path or '/'
    if not root_path:
        return target_path
    if target_path == root_path:
        return '/'
    if not target_path.startswith(root_path + '/'):
        return f'{root.scheme}://{root.netloc}{target_path}'
    return target_path[len(root_path) :]


def _limits():
    """(bytes read from the wire, characters returned) for whoever reads this result."""
    try:
        import code_mode
        import tool_result_shaper
        if tool_result_shaper.audience() == "raw":
            return RAW_READ_MAX, code_mode.CALL_RESULT_MAX
    except Exception:
        pass
    return MAX_READ, MAX_OUT


def _applied_style(conn_id) -> str:
    """The key format api_map applied to this connection, or "" (lazy import: api_map imports api_spec, which
    imports this module)."""
    if not conn_id:
        return ""
    try:
        import api_map
        return api_map.applied_auth_style(str(conn_id))
    except Exception:
        return ""


def _relative(url, base) -> str:
    """The request's path under the base URL's path ("/"-led), or an absolute URL when it is outside it."""
    u, b = urlsplit(str(url)), urlsplit(base)
    base_path, path = b.path.rstrip("/"), u.path or "/"
    if not base_path:
        return path
    if path == base_path:
        return "/"
    if path.startswith(base_path + "/"):
        return path[len(base_path):]
    return f"{b.scheme}://{b.netloc}{path}"


def _extra_headers(secrets):
    """Owner-defined headers, one "Name: value" per line; comments and junk lines are skipped."""
    headers = {}
    for raw_line in str(secrets.get('extra_headers') or '').splitlines():
        entry = raw_line.strip()
        if not entry or entry.startswith('#'):
            continue
        header, sep, value = entry.partition(':')
        if not sep:
            continue
        header = header.strip()
        if _HEADER_NAME.match(header):
            headers[header] = value.strip()
    return headers


# Tool list -------------------------------------------------------------------------------------


def _qualified(spec, tool):
    prefix = str((spec or {}).get('namespace') or '').strip()
    if not prefix:
        return tool
    return f'{prefix}__{tool}'


def _request_description(spec, secrets):
    base_url = str(secrets.get('base_url') or '').strip() or '(not set)'
    docs_link = str(secrets.get('docs_url') or '').strip()
    owner_notes = str(secrets.get('notes') or '').strip()[:1500]
    parts = [
        f'Call this connected REST API. Base URL: {base_url}. ',
        'Authentication is added automatically by the server: never ask the user for the key and '
        'never put it in headers, query or body. `path` is relative to the base URL (an absolute '
        'URL must stay on the same host). GET/HEAD/OPTIONS only read; POST/PUT/PATCH/DELETE change '
        'data on the real service and need Full access on this connection, so use them only when '
        'the user asked for that change. Find the right endpoint and its parameters first with ',
        _qualified(spec, 'api_search'),
        '.',
    ]
    if docs_link:
        parts.append(
            f' API documentation: {docs_link} (read it with a web fetch tool when unsure of an '
            'endpoint).'
        )
    if owner_notes:
        parts.append(" Owner's notes: " + owner_notes)
    return ''.join(parts)


def _hub_name(spec, tool):
    ns = str((spec or {}).get("namespace") or "").strip()
    return f"{ns}__{tool}" if ns else tool


async def list_tools(spec):
    secrets = (spec or {}).get('secrets') or {}
    request_props = {
        'method': {
            'type': 'string',
            'enum': list(METHODS),
            'description': 'HTTP method, default GET',
        },
        'path': {
            'type': 'string',
            'description': 'path under the base URL, e.g. /orders?status=new',
        },
        'query': {'type': 'object', 'description': 'query parameters'},
        'body': {
            'description': 'request body for POST/PUT/PATCH/DELETE: an object/array (JSON) or a '
            'string'
        },
        'body_format': {
            'type': 'string',
            'enum': ['json', 'form', 'raw'],
            'description': 'json (default), form (x-www-form-urlencoded) or raw string',
        },
        'headers': {'type': 'object', 'description': 'extra non-auth headers'},
    }
    search_text = (
        "Search this API's endpoint map (imported from its OpenAPI, Swagger or Postman "
        'description). Returns compact rows: op (METHOD path), summary, required params, source, '
        'verified. Pass detail="METHOD path" for one endpoint\'s full parameters and body. Then '
        'call ' + _qualified(spec, 'api_request') + '.'
    )
    search_props = {
        'query': {
            'type': 'string',
            'description': "words for the endpoint, e.g. 'create order' or 'stock levels'",
        },
        'limit': {
            'type': 'integer',
            'description': f'rows to return, default {SEARCH_LIMIT}, at most {SEARCH_MAX}',
        },
        'detail': {
            'type': 'string',
            'description': '"METHOD path" from a search row, for its full parameters',
        },
    }
    return [
        _schema('api_request', _request_description(spec, secrets), request_props, ['path']),
        _schema('api_search', search_text, search_props),
    ]


# Secrets ---------------------------------------------------------------------------------------


def _scrub(text, secrets_values):
    """Replace each secret with *** in its raw and URL-encoded spellings (query strings encode)."""
    spellings = set()
    for secret in secrets_values:
        if not secret or len(secret) < 4:
            continue
        for variant in (secret, quote(secret, safe=''), quote_plus(secret)):
            if len(variant) >= 4:
                spellings.add(variant)
    # Longest first, so a secret that contains a shorter one is masked whole.
    for variant in sorted(spellings, key=len, reverse=True):
        text = text.replace(variant, '***')
    return text


def _secret_values(secrets) -> list:
    """Everything of a connection that must stay hidden: key, its Basic encoding, extra headers."""
    creds = secrets or {}
    hidden_by_auth = _auth(creds)[2]
    api_key = str(creds.get('api_key') or '').strip()
    ordered = [api_key, *hidden_by_auth, *_extra_headers(creds).values()]
    return list(dict.fromkeys(ordered))


# Building the request --------------------------------------------------------------------------


def _resolve_url(base, origin, path):
    """Join `path` onto the base. Returns (url, error text)."""
    path = str(path or '').strip()
    if path.startswith('//'):
        return '', _fail(
            'Đường dẫn không được đổi sang máy chủ khác.',
            'The path may not switch to another host.',
        )
    if not _HAS_SCHEME.match(path):
        return urljoin(base, path.lstrip('/')), ''
    if _origin(path) == origin:
        return path, ''
    return '', _fail(
        'Chỉ gọi được đúng máy chủ của địa chỉ gốc; API key không được gửi tới máy chủ khác.',
        "Only the base URL's host can be called; the API key is never sent to another host.",
    )


def _caller_headers(given, reserved):
    """Headers the model asked for, minus anything the server owns. Returns (headers, error)."""
    if given is None or given == '':
        return {}, ''
    if not isinstance(given, dict):
        return {}, _fail('headers phải là object.', 'headers must be an object.')
    accepted = {}
    for raw_name, raw_value in given.items():
        header = str(raw_name).strip()
        value = '' if raw_value is None else str(raw_value)
        if '\r' in value or '\n' in value or not _HEADER_NAME.match(header):
            return {}, _fail(
                'Header không hợp lệ: ' + header[:40], 'Invalid header: ' + header[:40]
            )
        lowered = header.lower()
        if lowered in _METHOD_SWAP_HEADERS:
            return {}, _fail(
                'Không được đổi phương thức bằng header; hãy dùng đúng method.',
                'The method may not be changed through a header; use the right method.',
            )
        # Auth and framing headers set by the server always win over the model's.
        if lowered not in reserved and lowered not in _TRANSPORT_HEADERS:
            accepted[header] = value
    return accepted, ''


def _body_arguments(method, args):
    """httpx keyword arguments carrying the body. Returns (kwargs, error)."""
    payload = args.get('body')
    if payload is None or payload == '':
        return {}, ''
    if method in READ_METHODS:
        return {}, _fail(method + ' không được kèm body.', method + ' may not carry a body.')
    shape = str(args.get('body_format') or '').strip().lower()
    if not shape:
        shape = 'raw' if isinstance(payload, str) else 'json'
    if shape == 'raw':
        if isinstance(payload, str):
            return {'content': payload}, ''
        return {'content': json.dumps(payload, ensure_ascii=False)}, ''
    if shape != 'form':
        return {'json': payload}, ''
    if not isinstance(payload, dict):
        return {}, _fail('body dạng form phải là object.', 'A form body must be an object.')
    fields = {str(name): ('' if val is None else str(val)) for name, val in payload.items()}
    return {'data': fields}, ''


# Running it ------------------------------------------------------------------------------------


def _looks_textual(content_type):
    if not content_type or content_type.startswith('text/'):
        return True
    return any(marker in content_type for marker in _TEXT_MARKERS)


def _decode_body(response, raw, content_type):
    text = raw.decode(response.charset_encoding or 'utf-8', errors='replace')
    if 'json' in content_type or text[:1] in ('', '[', '{'):
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if decoded is not None:
            return decoded
    return text


def _summarize(response, raw, was_cut, wire_cap=MAX_READ):
    """Turn a response into the dict handed back (status, where it came from, body)."""
    content_type = (response.headers.get('content-type') or '').lower()
    summary = {
        'status': response.status_code,
        'host': response.request.url.host,
        'url': str(response.request.url),
        'content_type': content_type.split(';')[0],
    }
    if response.is_redirect and response.headers.get('location'):
        summary['location'] = response.headers['location']
    if not raw:
        summary['body'] = ''
    elif _looks_textual(content_type):
        summary['body'] = _decode_body(response, raw, content_type)
    else:
        summary['body'] = f'[binary content, {len(raw):,} bytes, not shown]'
    if was_cut:
        summary['note'] = f'Response was longer than {wire_cap:,} bytes; only the start was read.'
    return summary


async def _fetch(client, method, url, headers, params, body_args, wire_cap=MAX_READ):
    """Send once and read at most `wire_cap` bytes. Returns (response, bytes, was_cut)."""
    outgoing = client.build_request(
        method, url, headers=headers, params=params or None, **body_args
    )
    response = await client.send(outgoing, stream=True)
    pieces, received, was_cut = [], 0, False
    try:
        if method != 'HEAD':
            async for piece in response.aiter_bytes():
                pieces.append(piece)
                received += len(piece)
                if received >= wire_cap:
                    was_cut = True
                    break
        return response, b''.join(pieces)[:wire_cap], was_cut
    finally:
        await response.aclose()


def _trim(text, char_cap):
    if len(text) <= char_cap:
        return text
    overflow = len(text) - char_cap
    return (
        text[:char_cap] + f'\n... [truncated: {overflow:,} more characters. Narrow the request '
        'with query parameters, paging or a more specific path.]'
    )


def _search_rows(api_map, connection, words, detail, how_many):
    """Blocking map lookup, run in a worker thread.

    None if the connection has no map yet; otherwise ("detail", row or None) or ("rows", rows).
    """
    if not connection or not api_map.operation_count(connection):
        return None
    if not detail:
        return 'rows', api_map.search_conn(connection, words, how_many)
    return 'detail', api_map.detail_conn(connection, detail)


def _no_map_text(secrets):
    docs_link = str(secrets.get('docs_url') or '').strip()
    if not docs_link:
        return (
            'No API map for this connection yet. Ask the owner to refresh the map on the '
            'Connections page, or to add a link to the API docs.'
        )
    return (
        f'No API map for this connection yet. Read the documentation at {docs_link} with a web '
        'fetch tool, or ask the owner to refresh the map on the Connections page.'
    )


async def _run_search(args, spec):
    import api_map

    spec = spec or {}
    secrets = spec.get('secrets') or {}
    words = str(args.get('query') or '').strip()
    detail = str(args.get('detail') or '').strip()
    if not (words or detail):
        return (
            'ERROR: pass query (words for the endpoint) or detail ("METHOD path" from a search '
            'row).'
        )
    connection = str(spec.get('key') or '')
    hidden = _secret_values(secrets)
    how_many = SEARCH_LIMIT
    with contextlib.suppress(TypeError, ValueError):
        how_many = min(SEARCH_MAX, max(1, int(args.get('limit') or SEARCH_LIMIT)))
    char_cap = _read_caps()[1]
    # A map with thousands of operations is slow to index the first time: keep the loop free.
    outcome = await asyncio.to_thread(_search_rows, api_map, connection, words, detail, how_many)
    if outcome is None:
        return _scrub(_no_map_text(secrets), hidden)
    kind, found = outcome
    if kind != 'detail':
        reply = {'results': found}
        if not found:
            reply['note'] = (
                'No endpoint matched these words; try other words (path words in English often '
                'work).'
            )
    elif found:
        reply = {'endpoint': found}
    else:
        missing = (
            f"ERROR: no endpoint '{detail[:120]}' in this API's map. Search with "
            f'{_qualified(spec, "api_search")} first.'
        )
        return _scrub(missing, hidden)
    # Maps are scrubbed on import already; this pass covers older or hand-written ones.
    return _trim(_scrub(json.dumps(reply, ensure_ascii=False), hidden), char_cap)


def _requested_method(raw):
    """Upper-cased method name; anything blank or not a string falls back to GET."""
    if not isinstance(raw, str):
        return 'GET'
    return raw.strip().upper() or 'GET'


async def _record_success(connection_id, method, url, base):
    """Flag the endpoint as verified in the map. Never lets a map problem fail the call."""
    with contextlib.suppress(Exception):
        import api_map

        relative = _path_under_base(url, base)
        await asyncio.to_thread(api_map.mark_verified, str(connection_id), method, relative)


def _clip(text, out_max):
    if len(text) > out_max:
        text = (text[:out_max] + f"\n... [truncated: {len(text) - out_max:,} more characters. Narrow the request "
                "with query parameters, paging or a more specific path.]")
    return text


async def _search(args, spec):
    import api_map
    secrets = (spec or {}).get("secrets") or {}
    query = str(args.get("query") or "").strip()
    detail = str(args.get("detail") or "").strip()
    if not query and not detail:
        return "ERROR: pass query (words for the endpoint) or detail (\"METHOD path\" from a search row)."
    conn = str((spec or {}).get("key") or "")
    values = _secret_values(secrets)
    try:
        limit = max(1, min(SEARCH_MAX, int(args.get("limit") or SEARCH_LIMIT)))
    except (TypeError, ValueError):
        limit = SEARCH_LIMIT
    _read, out_max = _limits()
    # Off the event loop: a map of thousands of endpoints takes a while to search the first time.
    found = await asyncio.to_thread(_lookup, api_map, conn, query, detail, limit)
    if found is None:
        docs = str(secrets.get("docs_url") or "").strip()
        text = "No API map for this connection yet."
        if docs:
            text += (" Read the documentation at " + docs + " with a web fetch tool, or ask the owner to refresh "
                     "the map on the Connections page.")
        else:
            text += " Ask the owner to refresh the map on the Connections page, or to add a link to the API docs."
        return _scrub(text, values)
    kind, payload = found
    if kind == "detail":
        if not payload:
            return _scrub(f"ERROR: no endpoint '{detail[:120]}' in this API's map. Search with "
                          f"{_hub_name(spec, 'api_search')} first.", values)
        text = json.dumps({"endpoint": payload}, ensure_ascii=False)
    else:
        out = {"results": payload}
        if not payload:
            out["note"] = "No endpoint matched these words; try other words (path words in English often work)."
        text = json.dumps(out, ensure_ascii=False)
    # A map is scrubbed when it is imported; this also covers one written before that, or by hand.
    return _clip(_scrub(text, values), out_max)


def _lookup(api_map, conn, query, detail, limit):
    """None when the connection has no map, else ("detail", row or None) or ("rows", rows). Runs in a thread."""
    if not conn or not api_map.operation_count(conn):
        return None
    if detail:
        return "detail", api_map.detail_conn(conn, detail)
    return "rows", api_map.search_conn(conn, query, limit)


async def call(tool, arguments, spec):
    if tool == 'api_search':
        return await _run_search(arguments or {}, spec)
    if tool != 'api_request':
        return f"ERROR: tool '{tool}' is not part of the custom API connector"
    request = arguments or {}
    spec = spec or {}
    secrets = spec.get('secrets') or {}
    connection_id = spec.get('key')
    if connection_id and not str(secrets.get('auth_style') or '').strip():
        guessed = await asyncio.to_thread(_mapped_auth_style, connection_id)
        if guessed:
            secrets = {**secrets, 'auth_style': guessed}

    base, origin, problem = _base(secrets)
    if problem:
        return problem
    auth_headers, auth_params, hidden, problem = _auth(secrets)
    if problem:
        return problem
    owner_headers = _extra_headers(secrets)
    hidden += list(owner_headers.values())

    verb = _requested_method(request.get('method', 'GET'))
    if verb not in METHODS:
        prefix = _fail('Phương thức không hỗ trợ: ', 'Unsupported method: ')
        return prefix + str(request.get('method'))[:20]
    url, problem = _resolve_url(base, origin, request.get('path'))
    if problem:
        return problem
    reserved = {name.lower() for name in (*auth_headers, *owner_headers)}
    asked_headers, problem = _caller_headers(request.get('headers'), reserved)
    if problem:
        return problem
    body_args, problem = _body_arguments(verb, request)
    if problem:
        return problem
    given_query = request.get('query') or {}
    if not isinstance(given_query, dict):
        return _fail('query phải là object.', 'query must be an object.')
    params = {str(name): ('' if val is None else val) for name, val in given_query.items()}
    params.update(auth_params)
    headers = {**asked_headers, **owner_headers, **auth_headers}
    wire_cap, char_cap = _read_caps()
    first_method, first_url = verb, url

    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=False, transport=_transport
        ) as client:
            response, raw, was_cut = await _fetch(
                client, verb, url, headers, params, body_args, wire_cap
            )
            for _hop in range(MAX_REDIRECTS):
                if not response.is_redirect:
                    break
                location = response.headers.get('location') or ''
                next_url = urljoin(str(response.request.url), location)
                if _origin(next_url) != origin:
                    # Leaving the base origin: hand the redirect back instead of taking the key along.
                    break
                status = response.status_code
                if status == 303 or (verb == 'POST' and status in (301, 302)):
                    verb, body_args = 'GET', {}
                # Model query parameters are already part of the new URL (or dropped on purpose);
                # only the auth parameters are re-attached.
                response, raw, was_cut = await _fetch(
                    client, verb, next_url, headers, auth_params, body_args, wire_cap
                )
    except httpx.TimeoutException:
        return _fail('API không trả lời sau 60 giây.', 'The API did not answer within 60 seconds.')
    except httpx.HTTPError as exc:
        reason = f'{type(exc).__name__}: {exc}'[:300]
        return _scrub(_fail('Không gọi được API: ', 'Could not reach the API: ') + reason, hidden)

    if connection_id and 200 <= response.status_code < 300:
        await _record_success(connection_id, first_method, first_url, base)
    rendered = json.dumps(_summarize(response, raw, was_cut, wire_cap), ensure_ascii=False)
    return _trim(_scrub(rendered, hidden), char_cap)
