"""Check an MCP URL before saving it: free to use, needs an OAuth sign-in, or needs an API key?

Both ways of adding a connection, the "Add MCP" form (`/mcp/probe`) and `naota_add_mcp` in chat,
call this one function so they cannot disagree. Other platforms take a URL and handle the sign-in
on their own; Naota used to save first, show a red "saved but could not connect", and only then
offer the sign-in button.

Possible `kind` values:
  open     `initialize` succeeded: saving it is enough.
  oauth    401/403 and the server advertises OAuth metadata: send the owner to sign in.
  key      401/403 without OAuth: ask for an API key, sent as `Authorization: Bearer <key>`.
  unknown  anything else (SSE endpoint that rejects POST, 404, timeout): save, then test as before."""

import json
import urllib.parse

import httpx

import localefmt
import oauth_mcp

_TIMEOUT_S = 15
_NAME_MAX = 80
_BEARER = 'bearer '
_SSE_DATA = 'data:'
_INITIALIZE = dict(
    jsonrpc='2.0',
    id=1,
    method='initialize',
    params=dict(
        protocolVersion='2025-06-18',
        capabilities={},
        clientInfo=dict(name='naota', version='1.0'),
    ),
)
_REQUEST_HEADERS = {
    'Accept': 'application/json, text/event-stream',
    'Content-Type': 'application/json',
}
_STRIPPED_HOST_PREFIXES = ('www.', 'mcp.', 'api.')


def bearer_value(key: str | None) -> str:
    """Header value `Bearer <key>`, whether the owner pasted the bare key or `Bearer xxx`; "" if empty."""
    token = str(key or '').strip()
    if token[: len(_BEARER)].lower() == _BEARER:
        token = token[len(_BEARER) :].strip()
    return f'Bearer {token}' if token else ''


def name_from_url(url: str | None) -> str:
    """A friendly default name from the host, e.g. `https://mcp.context7.com/mcp` -> `context7.com`."""
    try:
        parts = urllib.parse.urlsplit(str(url or '').strip())
        host = (parts.hostname or '').lower()
    except ValueError:
        return ''
    prefix = ''
    if host.count('.') > 1:
        prefix = next((p for p in _STRIPPED_HOST_PREFIXES if host.startswith(p)), '')
    return host[len(prefix) :]


def _payloads(response) -> list[str]:
    """JSON texts in an answer: the whole body, or each SSE `data:` line for an event stream."""
    body = response.text or ''
    if 'text/event-stream' not in (response.headers.get('content-type') or ''):
        return [body]
    width = len(_SSE_DATA)
    return [row[width:].strip() for row in body.splitlines() if row.startswith(_SSE_DATA)]


def _server_info(payload: str) -> dict:
    """`result.serverInfo` of one JSON-RPC answer text, {} when it cannot be read."""
    try:
        result = (json.loads(payload) or {}).get('result') or {}
        return result.get('serverInfo') or {}
    except (ValueError, AttributeError):
        return {}


def _server_name(response) -> str:
    """serverInfo.title, else serverInfo.name, from an `initialize` answer ("" when absent)."""
    for payload in _payloads(response):
        info = _server_info(payload)
        title = str(info.get('title') or info.get('name') or '').strip()
        if title:
            return title[:_NAME_MAX]
    return ''


async def probe_mcp(url, key='') -> dict:
    """Returns {ok, kind, name, status, error}; ok is False only for a non-http(s) URL. Never raises."""
    target = str(url or '').strip()
    split = urllib.parse.urlsplit(target)
    if split.scheme not in ('http', 'https') or not split.hostname:
        message = localefmt.chu(
            'Link MCP phải bắt đầu bằng http:// hoặc https://',
            'An MCP link must start with http:// or https://',
        )
        return dict(ok=False, kind='unknown', name='', status=0, error=message)
    verdict = dict(ok=True, kind='unknown', name=name_from_url(target), status=0, error='')
    headers = dict(_REQUEST_HEADERS)
    authorization = bearer_value(key)
    if authorization:
        headers['Authorization'] = authorization
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S, follow_redirects=True) as client:
            reply = await client.post(target, json=_INITIALIZE, headers=headers)
    except Exception as exc:
        verdict['error'] = f'{type(exc).__name__}: {exc}'
        return verdict
    code = reply.status_code
    verdict['status'] = code
    if 200 <= code < 300:
        verdict.update(kind='open', name=_server_name(reply) or verdict['name'])
    elif code not in (401, 403):
        verdict['error'] = f'HTTP {code}'
    elif key:
        # The server turned down the key we sent: report that instead of offering a sign-in page.
        verdict.update(
            kind='key',
            error=localefmt.chu('Máy chủ từ chối API key này.', 'The server refused this API key.'),
        )
    else:
        signs_in = await oauth_mcp.offers_sign_in(target)
        verdict['kind'] = 'oauth' if signs_in else 'key'
    return verdict
