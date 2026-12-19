"""OAuth 2.1 sign-in for remote MCP servers (the MCP Authorization spec).

NAOSO keeps the tokens itself, so every engine shares one sign-in and nobody has to open a terminal and
type /mcp any more. The flow: discovery (RFC 9728 and the .well-known documents), dynamic client
registration (RFC 7591) when the server offers it, an authorize step with PKCE S256, the callback, the
token exchange, then automatic refresh.

Saved state lives in STATE_DIR/.oauth_mcp.json, tokens encrypted through secrets_store. This module must
not import mcp_client or mcp_hub: they import it, and the reverse would be a cycle.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets as _secrets
import sys
import time
import urllib.parse

import httpx

import ip_safety
import mcp_store
import localefmt
import secrets_store
from config import STATE_DIR

_STORE_PATH = STATE_DIR / '.oauth_mcp.json'
# state -> what the callback needs to finish that sign-in (connection, verifier, endpoints, client, ...)
_sign_ins_in_flight: dict = {}
_IN_FLIGHT_SECONDS = 600


def _load():
    """Every saved sign-in keyed by connection id; {} when the file is missing or unreadable."""
    try:
        text = _STORE_PATH.read_text(encoding='utf-8') if _STORE_PATH.exists() else ''
        return json.loads(text) if text else {}
    except Exception:
        return {}


def _save(d):
    _STORE_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')


def _keep_entry(conn_id, ent):
    """Write one connection's entry back into a freshly read store."""
    saved = _load()
    saved[conn_id] = ent
    _save(saved)


def _conn(conn_id):
    for candidate in mcp_store.resolved(enabled_only=False):
        if candidate['id'] == conn_id:
            return candidate
    return None


# ---- scopes actually granted (so "green but missing a permission" can be told apart) -------------
# Google grants a token scope by scope, and each tool of an MCP server accepts only certain scopes. A
# token missing one still signs in green, tools/list still works and even the connection test can pass
# (listing calendars needs only the calendar-list scope), yet the one tool that needs the missing scope
# gets ACCESS_TOKEN_SCOPE_INSUFFICIENT. Without the real granted list, "not signed in" and "signed in
# without that permission" looked the same, and owners deleted and re-added the connection in vain
# when the scope list NAOSO asked for was the actual mistake.
# Short names NAOSO asks with, and the full URL form Google reports back.
_SCOPE_ALIAS = {
    'email': 'https://www.googleapis.com/auth/userinfo.email',
    'profile': 'https://www.googleapis.com/auth/userinfo.profile',
}
_IDENTITY_SCOPES = {
    'openid',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
}


def _full_scope_name(scope):
    trimmed = (scope or '').strip()
    return _SCOPE_ALIAS.get(trimmed, trimmed)


def required_scopes(conn_id):
    """The catalog scopes this connection asks for, with names normalised."""
    auth = ((_conn(conn_id) or {}).get('connector') or {}).get('auth') or {}
    return [_full_scope_name(s) for s in (auth.get('scopes') or []) if str(s).strip()]


def granted_scopes(conn_id):
    """The scopes the provider REALLY granted, read from the token reply.

    [] means UNKNOWN: a token saved before this was recorded, or a provider that sends no scope field
    (Meta, for one).
    """
    granted = str((_load().get(conn_id) or {}).get('scopes') or '')
    return [_full_scope_name(s) for s in granted.split() if s.strip()]


def scope_report(conn_id):
    """{known, granted, required, missing}; missing = catalog scopes the token lacks.

    With known=False, missing stays EMPTY: when we cannot tell, we do not guess a gap (better to miss one
    than to send the owner through a pointless new sign-in). Identity scopes (openid, email) never count
    as missing, since they only fetch the account name and no tool fails without them.
    """
    granted = granted_scopes(conn_id)
    required = required_scopes(conn_id)
    if not granted:
        return {'known': False, 'granted': [], 'required': required, 'missing': []}
    held = set(granted)
    lacking = [s for s in required if s not in held and s not in _IDENTITY_SCOPES]
    return {'known': True, 'granted': granted, 'required': required, 'missing': lacking}


def short_scopes(scopes):
    """Scopes shortened for a message to a person: the long googleapis prefix is dropped."""
    prefix = 'https://www.googleapis.com/auth/'
    return [str(scope).replace(prefix, '') for scope in (scopes or [])]


# ---- Facebook / Meta (the owner's own app, Graph API) -------------------------------------------
# Meta does not follow standard OAuth: the code is exchanged with a GET and no grant_type, the client
# secret is REQUIRED and the classic flow has no PKCE; there is no refresh token, a long-lived token
# (about 60 days) comes from grant_type=fb_exchange_token instead; and plain HTTP is allowed only for the
# host name 'localhost', never 127.0.0.1.
def _meta_redirect(uri):
    """Point the callback at 'localhost', the only host Meta lets use plain HTTP."""
    return (uri or '').replace('://127.0.0.1', '://localhost')


def _meta_refusal(tk, redirect_uri=''):
    problem = (tk or {}).get('error') or {}
    if problem.get('message'):
        msg = problem.get('message')
    elif tk:
        msg = json.dumps(tk, ensure_ascii=False)[:200]
    else:
        msg = localefmt.chu('không rõ', 'unknown')
    rd = redirect_uri or 'http://localhost:7777/connect/oauth/callback'
    return localefmt.chu(
        f"Facebook từ chối: {msg}. Kiểm tra: (1) 'Valid OAuth Redirect URIs' trong app khớp CHÍNH XÁC "
        f"{rd} (dùng 'localhost' KHÔNG phải 127.0.0.1); (2) App đang ở Development Mode và bạn là "
        f'Admin/Developer/Tester của app; (3) App ID + App Secret dán đúng.',
        f"Facebook refused: {msg}. Check: (1) 'Valid OAuth Redirect URIs' in the app matches EXACTLY "
        f"{rd} (use 'localhost', NOT 127.0.0.1); (2) the app is in Development Mode and you are an "
        f'Admin/Developer/Tester of the app; (3) the App ID + App Secret are pasted correctly.',
    )


async def _meta_long_lived(token_endpoint, client_id, client_secret, token):
    """Swap a short-lived token (1 to 2 hours) for a long-lived one (about 60 days) via fb_exchange_token.

    Returns (token dict, '') or (None, Meta's reason), so a failed swap can be shown instead of hidden.
    """
    if not (token_endpoint and client_id and client_secret and token):
        missing = localefmt.chu(
            'thiếu App ID, App secret hoặc mã', 'App ID, App secret or token missing'
        )
        return None, missing
    exchange = {
        'grant_type': 'fb_exchange_token',
        'client_id': client_id,
        'client_secret': client_secret,
        'fb_exchange_token': token,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(token_endpoint, params=exchange)
        reply = r.json()
        if isinstance(reply, dict) and reply.get('access_token'):
            return reply, ''
        problem = (reply or {}).get('error') if isinstance(reply, dict) else None
        reason = problem.get('message') if isinstance(problem, dict) else ''
        return None, str(reason or json.dumps(reply, ensure_ascii=False)[:200])
    except Exception as e:
        print(f'[oauth meta longlive] {e}', file=sys.stderr)
        return None, f'{type(e).__name__}: {e}'


async def _meta_longlive(token_endpoint, client_id, client_secret, token):
    """The same swap returning only the token dict or None (used by the silent renewal in `_refresh`)."""
    reply, _reason = await _meta_long_lived(token_endpoint, client_id, client_secret, token)
    return reply


# ---- discovery ----------------------------------------------------------------------------------

_RESOURCE_WELL_KNOWN = '/.well-known/oauth-protected-resource'
_AS_WELL_KNOWN = '/.well-known/oauth-authorization-server'
_OIDC_WELL_KNOWN = '/.well-known/openid-configuration'


def _resource_metadata_urls(url):
    """RFC 9728 well-known addresses of a protected resource: the path-inserted one first, then the root."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        return []
    origin = f'{parts.scheme}://{parts.netloc}'
    path = parts.path.rstrip('/')
    tried = [origin + _RESOURCE_WELL_KNOWN + path] if path else []
    return tried + [origin + _RESOURCE_WELL_KNOWN]


async def _read_resource_metadata(client, metadata_url, **get_kw):
    """(issuer, scopes_supported, resource) from protected resource metadata, or None when there is none.

    The issuer is '' when the document names no authorization server. `get_kw` is passed to the request
    (the cross-host hint passes follow_redirects=False).
    """
    r = await client.get(metadata_url, **get_kw)
    if r.status_code != 200:
        return None
    doc = r.json()
    if not isinstance(doc, dict):
        return None
    servers = doc.get('authorization_servers') or []
    scopes = [str(s) for s in (doc.get('scopes_supported') or []) if str(s).strip()]
    # The canonical resource id (RFC 9728) can differ from the transport URL (Spacemail serves
    # https://mcp.spacemail.com/mcp but names https://mcp.spacemail.com/ as the resource).
    issuer = str(servers[0]) if servers else ''
    return issuer, scopes, str(doc.get('resource') or '').strip()


_RESOLVE_TIMEOUT = 10  # seconds allowed to look up the addresses of a cross-host hint
_DEFAULT_PORTS = {'https': 443, 'http': 80}


async def _resolve(host):
    """Addresses `host` resolves to (kept separate so tests can replace it)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443)
    return {str(info[4][0]) for info in infos}


def _is_public_address(addr):
    """True for a global unicast address; a NAT64 address is judged by the IPv4 address inside it."""
    # ip_safety also looks through 6to4, IPv4-compatible and local-use NAT64 forms.
    return ip_safety.is_public_ip(addr)


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _public_https_url(url):
    """True when `url` is https on the default port, names an ASCII DNS host (no IP literal, no user info)
    and every address that host resolves to is public.

    This guards fetching a `resource_metadata` hint that lives on another host (#1343). Requiring https
    rules out the plain-http metadata and loopback services an SSRF aims at, and the certificate is
    checked against the hinted name; the address check covers an internal host holding a real
    certificate. The issuer metadata `_discover` fetches afterwards is not checked here (that request is
    older than this guard).
    """
    try:
        parts = urllib.parse.urlsplit(str(url or ''))
        host = parts.hostname or ''
        if parts.scheme != 'https' or not host or not host.isascii():
            return False
        if parts.username is not None or parts.password is not None:
            return False
        if parts.port not in (None, 443) or _is_ip_literal(host):
            return False
        addresses = await asyncio.wait_for(_resolve(host), _RESOLVE_TIMEOUT)
        return bool(addresses) and all(_is_public_address(a) for a in addresses)
    except Exception:
        return False


def _origins_match(a, b):
    """Scheme, host and port of two URLs are equal, with default ports filled in."""
    try:
        left = urllib.parse.urlsplit(str(a or ''))
        right = urllib.parse.urlsplit(str(b or ''))
        if not left.scheme or left.scheme != right.scheme:
            return False
        if not left.hostname or left.hostname != right.hostname:
            return False
        left_port = left.port or _DEFAULT_PORTS.get(left.scheme)
        return left_port == (right.port or _DEFAULT_PORTS.get(right.scheme))
    except ValueError:
        return False


def _names_resource(a, b):
    """RFC 9728 section 3.3: metadata reached through a `resource_metadata` hint counts only when its
    `resource` is the URL the client called.

    Scheme and host compare without case, one trailing slash is ignored, path parameters and query must
    be equal, the fragment does not matter.
    """
    try:
        left = urllib.parse.urlsplit(str(a or '').strip())
        right = urllib.parse.urlsplit(str(b or '').strip())
    except ValueError:
        return False
    if not (left.scheme and left.netloc and right.scheme and right.netloc):
        return False

    def comparable(parts):
        path = parts.path[:-1] if parts.path.endswith('/') else parts.path
        return parts.scheme.lower(), parts.netloc.lower(), path, parts.query

    return comparable(left) == comparable(right)


def _initialize_request():
    return {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'initialize',
        'params': {
            'protocolVersion': '2025-06-18',
            'capabilities': {},
            'clientInfo': {'name': 'naota', 'version': '1.0'},
        },
    }


def _metadata_hint(challenge):
    """The `resource_metadata` value in a WWW-Authenticate header (the last one wins), or ''."""
    hint = ''
    for piece in challenge.split(','):
        if 'resource_metadata' in piece:
            hint = piece.split('=', 1)[-1].strip().strip('"')
    return hint


async def _metadata_from_hint(client, reply, url, hint):
    """Resource metadata named by the server's hint, under the SSRF rules (#1343); None when unusable.

    A hint on the MCP url's own host is fetched as is. A hint on another host is fetched only under the
    guards of the second branch.
    """
    hinted = urllib.parse.urlparse(hint)
    called = urllib.parse.urlparse(url)
    if hinted.scheme in ('http', 'https') and hinted.netloc == called.netloc:
        return await _read_resource_metadata(client, hint)
    if called.scheme != 'https' or not _origins_match(getattr(reply, 'url', ''), url):
        return None
    if not await _public_https_url(hint):
        return None
    # impact.com serves MCP on mcp.impact.com and its metadata on app.impact.com, so every candidate on
    # the MCP host is a 404 and the card claimed there was no OAuth. RFC 9728 allows another host and
    # makes the `resource` value the check: the metadata counts only when it names the URL called. The
    # 401 must come from the URL the owner typed (a redirect elsewhere does not get to choose the sign-in
    # server), and the hint is fetched without redirects so it cannot bounce to an unchecked host.
    found = await _read_resource_metadata(client, hint, follow_redirects=False)
    if found and _names_resource(found[2], url):
        return found
    return None


def _authorization_metadata_urls(base):
    """.well-known candidates for one issuer or URL.

    For an issuer WITH a path (Meta: https://mcp.facebook.com/ads) RFC 8414 puts the document between
    host and path (/.well-known/oauth-authorization-server/ads), so that form goes first; the form with
    the suffix after the path stays as a fallback because some servers publish it that way.
    """
    parts = urllib.parse.urlparse(base)
    origin = f'{parts.scheme}://{parts.netloc}'
    path = parts.path.rstrip('/')
    if not path:
        return [origin + _AS_WELL_KNOWN, origin + _OIDC_WELL_KNOWN]
    inserted = [origin + _AS_WELL_KNOWN + path, origin + _OIDC_WELL_KNOWN + path]
    return inserted + [origin + path + _AS_WELL_KNOWN, origin + path + _OIDC_WELL_KNOWN]


async def _discover(url):
    """Authorization server metadata for one MCP url, as a dict, or None."""
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        issuer = None
        www_scope, prm_scopes, prm_resource = '', [], ''
        try:
            reply = await client.post(
                url,
                json=_initialize_request(),
                headers={'Accept': 'application/json, text/event-stream'},
            )
            challenge = reply.headers.get('www-authenticate') or ''
            hint = _metadata_hint(challenge)
            # scope="..." in WWW-Authenticate is what the MCP server says it NEEDS (MCP spec: first choice).
            asked = re.search(r'scope="([^"]*)"', challenge)
            if asked:
                www_scope = asked.group(1).strip()
            if hint:
                found = await _metadata_from_hint(client, reply, url, hint)
                if found:
                    issuer, prm_scopes, prm_resource = found
                    issuer = issuer or None
        except Exception:
            pass
        if not issuer:
            # No hint (CapCut answers `initialize` with 200 and no WWW-Authenticate) or a hint that failed:
            # probe the RFC 9728 well-known addresses, as the MCP auth spec (2025-06-18) asks of clients.
            # They are built from the MCP url itself, so the request stays on the origin the owner typed.
            for candidate in _resource_metadata_urls(url):
                try:
                    found = await _read_resource_metadata(client, candidate)
                except Exception:
                    continue
                if found and found[0]:
                    issuer, prm_scopes, prm_resource = found
                    break
        parts = urllib.parse.urlparse(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        candidates = _authorization_metadata_urls(issuer) if issuer else []
        # Then metadata hanging off the MCP url's own path (no issuer), then the bare origin.
        candidates += _authorization_metadata_urls(url)
        candidates += [origin + _AS_WELL_KNOWN, origin + _OIDC_WELL_KNOWN]
        for candidate in dict.fromkeys(candidates):
            try:
                r = await client.get(candidate)
                if r.status_code != 200:
                    continue
                md = r.json()
                if md.get('authorization_endpoint') and md.get('token_endpoint'):
                    md['_www_scope'], md['_prm_scopes'] = www_scope, prm_scopes
                    md['_prm_resource'] = prm_resource
                    return md
            except Exception:
                continue
    return None


# ---- which scopes to ask for on the discovery path ----------------------------------------------
# NAOSO used to ask for the sign-in server's whole `scopes_supported`, which lists every scope that
# server KNOWS, not the scopes an app may request. Higgsfield signs in through Clerk, whose list holds
# `private_metadata`; a self-registered (DCR) app may not ask for it, Clerk answered invalid_scope and the
# connection never worked. The MCP spec order is: the scope in the MCP server's WWW-Authenticate, then
# `scopes_supported` of the protected resource metadata (RFC 9728), and only then the sign-in server's
# list. A scope the provider refused once (`blocked_scopes`, recorded on invalid_scope) is dropped from
# every source; `scope_omit` means send no scope at all.
# #1343: a connection set to read-only (`perm` "readonly") does not ask for the write scope the menu
# offers (impact.com: `mcp:read`, `mcp:write`), so the provider itself refuses writes; the hub's check on
# tool names stays the main guard. At read-only two rules drop a scope, and only while a scope other than
# a sign-in one (openid, profile, email, offline_access) remains, so a server whose only working scope is
# a write one can still sign in:
#   1. its last segment is a write verb (write, trade, manage, admin, delete, send, publish, transfer,
#      withdraw). Telegram Wallet's MCP offers `perps.trade` next to `perps.readonly`; matching only
#      "write" let the trading scope through on a read-only connection.
#   2. it shares a prefix with a read-marked scope (`perps.readonly` beside `perps.execute`): the
#      provider named the read flavour of that family, so the others are its write side.
# Scopes outside both rules (`repo`, `Mail.ReadWrite`, `rewrite_rules`) stay: a wrong guess would break
# a tool. Raising the connection above read-only later needs a new sign-in for the write scope, which
# nothing points out yet.
_WRITE_SCOPE = re.compile(
    r'(?:^|[:._/])(?:write|trade|trading|manage|admin|delete|send|publish|transfer|withdraw)$',
    re.IGNORECASE,
)
_READ_SCOPE = re.compile(r'(?:^|[:._/])(?:read|readonly|read_only|read-only)$', re.IGNORECASE)
_SCOPE_TAIL = re.compile(r'[:._/][^:._/]*$')
# Sign-in only: no tool works with these alone.
_SIGN_IN_SCOPES = {'openid', 'profile', 'email', 'offline_access'}




def _read_side(picked):
    """The scopes kept for a read-only connection (rules in the comment above)."""
    read_families = {_scope_family(s) for s in picked if _READ_SCOPE.search(s)} - {''}
    kept = []
    for scope in picked:
        if _WRITE_SCOPE.search(scope):
            continue
        reads = bool(_READ_SCOPE.search(scope)) or scope.lower() in _SIGN_IN_SCOPES
        if reads or _scope_family(scope) not in read_families:
            kept.append(scope)
    return kept


def _scope_family(scope):
    """`perps.readonly` -> `perps`; a scope with no separator has no family."""
    return _SCOPE_TAIL.sub("", scope) if _SCOPE_TAIL.search(scope) else ""


def _pick_scopes(md, ent, perm=None):
    ent = ent or {}
    if ent.get('scope_omit'):
        return []
    blocked = {str(s) for s in (ent.get('blocked_scopes') or [])}
    sources = (
        str(md.get('_www_scope') or '').split(),
        md.get('_prm_scopes') or [],
        md.get('scopes_supported') or [],
    )
    for source in sources:
        if not source:
            continue
        picked = [str(s) for s in source if str(s).strip() and str(s) not in blocked]
        if perm == 'readonly':
            narrowed = _read_side(picked)
            if any(s.lower() not in _SIGN_IN_SCOPES for s in narrowed):
                return narrowed
        return picked
    return []


def _with_slash(path):
    return path if path.endswith('/') else (path or '') + '/'


def canonical_resource(url, prm_resource=''):
    """RFC 8707 `resource` for an MCP server.

    The official MCP SDK sends the `resource` its protected-resource metadata (RFC 9728) declares, not
    the transport URL. Spacemail serves https://mcp.spacemail.com/mcp but declares
    https://mcp.spacemail.com/, and its authorization server answers invalid_target to the transport URL.
    The declared value is used only when it covers the MCP URL the owner entered, the same check the SDK
    makes (same scheme and host, the URL's path under the declared path); anything else falls back to
    the URL itself, so a server cannot aim the grant at another site.
    """
    url = str(url or '')
    declared = str(prm_resource or '').strip()
    if not declared:
        return url
    try:
        called, named = urllib.parse.urlparse(url), urllib.parse.urlparse(declared)
    except Exception:
        return url
    if named.scheme not in ('http', 'https') or named.scheme != called.scheme:
        return url
    if named.netloc.lower() != called.netloc.lower():
        return url
    if not _with_slash(called.path).startswith(_with_slash(named.path)):
        return url
    return urllib.parse.urlunparse(named._replace(fragment=''))


# ---- client registration and callback addresses -------------------------------------------------


def _callback_not_listed(reg, redirect_uri):
    """True when a registration reply lists its callbacks and NAOSO's is not one of them.

    Some providers answer DCR with a shared, pre-registered client (Spacemail: client_id
    "starlight.mcp") whose allowlist lacks the callback NAOSO asked for. Their sign-in page then fails with
    a vague error and never comes back to NAOSO, so this is the only honest place to say so, before the
    owner is sent there.
    """
    listed = (reg or {}).get('redirect_uris')
    if not isinstance(listed, list) or not listed:
        return False
    return str(redirect_uri) not in {str(u) for u in listed}




def _reaches_loopback(redirect_uri, loop) -> bool:
    """A browser whose own callback is `redirect_uri` also reaches the loopback callback `loop`, because it
    runs on the NAOSO machine at the same port.

    A dashboard reached through a tunnel on another port (ssh -L 8080:localhost:7777) is loopback too,
    but nothing answers on 127.0.0.1:7777 there, so it still needs the paste box.
    """
    if not is_loopback(redirect_uri) or not is_loopback(loop):
        return False
    try:
        mine = urllib.parse.urlsplit(str(redirect_uri)).port or 80
        theirs = urllib.parse.urlsplit(str(loop)).port or 80
    except ValueError:
        return False
    return mine == theirs




def _refusal_is_about_callback(error: str, detail: str) -> bool:
    """A DCR refusal aimed at the callback address itself, not at NAOSO registering at all."""
    if str(error or '').lower() == 'invalid_redirect_uri':
        return True
    return 'redirect' in str(detail or '').lower()


async def _register_client(endpoint, redirect_uri):
    """Register NAOSO once as a client (RFC 7591 dynamic registration) with `redirect_uri` as callback.

    Returns (client_id, error, error_description, mismatch); client_id is '' when refused.
    """
    request = {
        'client_name': 'NAOSO',
        'redirect_uris': [redirect_uri],
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'none',
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(endpoint, json=request)
    except Exception as e:
        print(f'[oauth dcr] {e}', file=sys.stderr)
        return '', '', '', False
    try:
        answer = r.json()
    except Exception:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if r.status_code not in (200, 201):
        refusal = str(answer.get('error') or '')
        return '', refusal, str(answer.get('error_description') or ''), False
    if _callback_not_listed(answer, redirect_uri):
        return '', '', '', True
    return str(answer.get('client_id') or ''), '', '', False


def _keyed_alternatives(conn) -> list:
    """Names of the other cards of the same service that sign in without a browser (a key or JWT pasted
    in), found through the catalog `group` both cards share (the two Webcake Landing cards: "webcake")."""
    connector = (conn or {}).get('connector') or {}
    group = str(connector.get('group') or '').strip()
    if not group:
        return []
    try:
        import mcp_catalog

        cards = mcp_catalog.load().values()
    except Exception:
        return []
    names = []
    for card in cards:
        if card.get('group') != group or card.get('id') == connector.get('id'):
            continue
        if str((card.get('auth') or {}).get('type') or '').lower() == 'oauth':
            continue
        names.append(str(card.get('name') or card.get('id')))
    return names




_QUOTED_NAME = re.compile(r'[\'"`]([A-Za-z0-9_.:/-]+)[\'"`]')


def is_loopback(uri) -> bool:
    """The redirect address points at the machine the browser runs on (http://localhost, 127.0.0.1 or [::1])."""
    try:
        host = (urllib.parse.urlsplit(str(uri or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def _lands_here(redirect_uri, loop) -> bool:
    """A browser whose own callback is `redirect_uri` also reaches the loopback callback `loop`: it runs on the NAOSO
    machine at the same port. A dashboard reached through a tunnel on another port (ssh -L 8080:localhost:7777) is
    loopback too, but nothing answers on 127.0.0.1:7777 there, so it still needs the paste box."""
    if not (is_loopback(redirect_uri) and is_loopback(loop)):
        return False
    try:
        a, b = urllib.parse.urlsplit(str(redirect_uri)), urllib.parse.urlsplit(str(loop))
        return (a.port or 80) == (b.port or 80)
    except ValueError:
        return False


def loopback_redirect() -> str:
    """The callback on this machine's own loopback address, for a server that refuses NAOSO's public one.

    The Webcake Landing web sign-in (a third-party MCP server) answers DCR with invalid_redirect_uri for
    https://<the VPS domain>/connect/oauth/callback: "redirect_uris must be a known MCP client callback (claude.ai,
    chatgpt.com, gemini.google.com, ...) or an http loopback URI". Every OAuth server for native apps has to take a
    loopback address (RFC 8252 section 7.3), so NAOSO registers that one instead. In a browser on the machine running
    NAOSO the provider sends it straight back here; anywhere else the page fails to load and the owner pastes its
    address into NAOSO (`finish_from_url`)."""
    port = str(os.getenv("NAOTA_PORT", "7777") or "7777").strip()
    return f"http://127.0.0.1:{port}/connect/oauth/callback"


def _redirect_refused(error: str, detail: str) -> bool:
    """A DCR refusal about the callback address itself, not about NAOSO registering at all."""
    return str(error or "").lower() == "invalid_redirect_uri" or "redirect" in str(detail or "").lower()


def _dcr_redirect_mismatch(reg, redirect_uri):
    """True when a registration answer lists its callbacks and NAOSO's is not among them.

    Some providers answer DCR with a shared, pre-registered client (Spacemail: client_id "starlight.mcp") whose
    allowlist does not hold the callback NAOSO asked for. Their sign-in page then fails with a generic error and never
    returns to NAOSO, so the only honest place to say so is here, before sending the owner there."""
    uris = (reg or {}).get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        return False
    return str(redirect_uri) not in {str(u) for u in uris}


async def _register(endpoint, redirect_uri):
    """One dynamic client registration (RFC 7591) for `redirect_uri`.
    Returns (client_id, error, error_description, mismatch); client_id is "" when refused."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(endpoint, json={
                "client_name": "NAOSO", "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none",
            })
    except Exception as e:
        print(f"[oauth dcr] {e}", file=sys.stderr)
        return "", "", "", False
    try:
        body = r.json()
    except Exception:
        body = None
    body = body if isinstance(body, dict) else {}
    if r.status_code in (200, 201):
        if _dcr_redirect_mismatch(body, redirect_uri):
            return "", "", "", True
        return str(body.get("client_id") or ""), "", "", False
    return "", str(body.get("error") or ""), str(body.get("error_description") or ""), False


def _other_ways(conn) -> list:
    """Names of the other cards of the same service that sign in without a browser (a key or JWT pasted in), from
    the catalog `group` both cards share (the two Webcake Landing cards: "webcake")."""
    con = (conn or {}).get("connector") or {}
    group = str(con.get("group") or "").strip()
    if not group:
        return []
    try:
        import mcp_catalog
        cards = mcp_catalog.load().values()
    except Exception:
        return []
    return [str(c.get("name") or c.get("id")) for c in cards
            if c.get("group") == group and c.get("id") != con.get("id")
            and str((c.get("auth") or {}).get("type") or "").lower() != "oauth"]


def _sign_in_refused(conn, redirect_uri, redirect_refused, detail):
    """What to tell the owner when the server registers no client for NAOSO Meta Ads is named only for Meta Ads:
    before #2289 every connector was told Meta was rolling out its beta, Webcake included."""
    if redirect_refused:
        msg = localefmt.chu(
            "Máy chủ đăng nhập này không nhận địa chỉ quay về của NAOSO (" + redirect_uri + "), kể cả địa chỉ trên "
            "chính máy: nó chỉ nhận ứng dụng của một số hãng đã được duyệt. Đây là giới hạn phía nhà cung cấp, không "
            "phải lỗi máy bạn.",
            "This sign-in server does not accept NAOSO's return address (" + redirect_uri + "), not even one on the "
            "machine itself: it only accepts the apps of a few approved vendors. This is a provider-side limit, not a "
            "problem with your machine.")
    else:
        msg = localefmt.chu(
            "Máy chủ này chưa cho phép kết nối tự phục vụ: nó chỉ chấp nhận các ứng dụng được nhà cung cấp cấp phép "
            "sẵn và đã TẮT tự đăng ký ứng dụng (DCR). Đây là giới hạn phía nhà cung cấp, không phải lỗi máy bạn.",
            "This server does not allow self-service connections yet: it only accepts apps pre-approved by the "
            "provider and has TURNED OFF dynamic client registration (DCR). This is a provider-side limit, not a "
            "problem with your machine.")
        if "meta" in str((conn or {}).get("connector_id") or "").lower():
            msg += localefmt.chu(" Meta Ads đang mở beta dần theo tài khoản: thử lại sau khi tài khoản được mở.",
                                 " Meta Ads is rolling out its beta account by account: try again once your account "
                                 "is enabled.")
    ways = _other_ways(conn)
    if ways:
        names = ", ".join(ways)
        msg += localefmt.chu(f" Dùng thẻ {names} thay thế: cách đó chạy trên máy và dán key, không cần bước này.",
                             f" Use the {names} card instead: it runs on the machine with a pasted key and does not "
                             "need this step.")
    if detail:
        msg += localefmt.chu(f" (máy chủ báo: {detail})", f" (server says: {detail})")
    return msg


def _scope_bi_tu_choi(desc):
    """Scope names quoted in an invalid_scope message, e.g. Clerk's "... not allowed to request scope
    'private_metadata'"."""
    return [name for name in _QUOTED_NAME.findall(str(desc or '')) if name.lower() != 'scope']


# How many times a refused scope is dropped and the sign-in page reopened, so this cannot loop.
_SCOPE_RETRIES = 2


# ---- starting a sign-in -------------------------------------------------------------------------


def _error(vi, en):
    return {'ok': False, 'error': localefmt.chu(vi, en)}


def _declared_plan(conn_id, auth, redirect_uri):
    """Plan for a connector whose catalog entry declares authorize_url and token_url (Google, Slack...),
    using the client the owner created at the provider. Returns (plan, None) or (None, error reply)."""
    creds = mcp_store.connection_secrets(conn_id)
    client_id = (creds.get('client_id') or '').strip()
    client_secret = creds.get('client_secret') or ''
    if not client_id:
        return None, _error(
            'Chưa có Client ID. Dán Client ID + Client Secret bạn tạo '
            'ở nhà cung cấp (Google Cloud / Slack app) rồi bấm Kết nối lại.',
            'No Client ID yet. Paste the Client ID + Client Secret you created '
            'at the provider (Google Cloud / Slack app), then press Connect again.',
        )
    # `auth.resource` (RFC 8707): some providers with a pre-registered client still bind the token to a
    # fixed resource that is NOT the transport URL (Asana V2: server /v2/mcp, resource /v2). It cannot be
    # discovered, so the catalog declares it; authorize, code exchange and refresh all send that value.
    resource = str(auth.get('resource') or '').strip()
    plan = {
        'authorize_endpoint': auth['authorize_url'],
        'token_endpoint': auth['token_url'],
        'client_id': client_id,
        'client_secret': client_secret,
        'scopes': auth.get('scopes') or [],
        # The parameter carrying scopes and its separator differ by vendor: Google uses `scope` with
        # spaces (the default), Slack uses `user_scope` with commas (a user token).
        'scope_param': auth.get('scope_param') or 'scope',
        'scope_sep': auth.get('scope_sep') or ' ',
        'extra_params': dict(auth.get('authorize_params') or {}),
        'resource': resource,
        'add_resource': bool(resource),
        'provider': (auth.get('provider') or '').strip().lower(),
        'redirect_uri': redirect_uri,
        'paste': False,
    }
    return plan, None


async def _discovered_plan(conn, ent, redirect_uri):
    """Plan from discovery plus dynamic registration, the standard MCP way (Meta, for one). Updates `ent`
    when a loopback client is registered. Returns (plan, None) or (None, error reply)."""
    if not conn.get('url'):
        return None, _error('Kết nối không có URL', 'The connection has no URL')
    md = await _discover(conn['url'])
    if not md:
        return None, _error(
            'Server này không khai OAuth chuẩn MCP (không tìm thấy '
            '.well-known metadata). Dùng API key nếu nhà cung cấp có.',
            'This server does not declare standard MCP OAuth (no '
            '.well-known metadata found). Use an API key if the provider offers one.',
        )
    authorize_endpoint = md['authorization_endpoint']
    token_endpoint = md['token_endpoint']
    client_id = ent.get('client_id', '')
    # The provider sends the browser to a loopback address NAOSO does not serve here, so the owner
    # pastes that page's address into NAOSO to finish (see loopback_redirect).
    paste = False
    refusal_detail = ''  # the server's error_description when DCR is refused, quoted to the owner
    not_listed = False
    callback_refused = False
    if client_id and ent.get('loopback_redirect'):
        # A client registered for the loopback callback only ever receives its code there.
        paste = not _reaches_loopback(redirect_uri, ent['loopback_redirect'])
        redirect_uri = ent['loopback_redirect']
    registration = md.get('registration_endpoint')
    if not client_id and registration:
        client_id, refusal, refusal_detail, not_listed = await _register_client(
            registration, redirect_uri
        )
        ent.pop('loopback_redirect', None)
        refused = not client_id and not not_listed
        callback_refused = refused and _refusal_is_about_callback(refusal, refusal_detail)
        if callback_refused and not is_loopback(redirect_uri):
            loop = loopback_redirect()
            loop_id, _, loop_detail, _ = await _register_client(registration, loop)
            if loop_id:
                client_id, redirect_uri, paste, callback_refused = loop_id, loop, True, False
                ent['loopback_redirect'] = loop
            else:
                refusal_detail = loop_detail or refusal_detail
    if not_listed:
        return None, _error(
            'Nhà cung cấp trả về một ứng dụng đăng nhập dùng chung không chấp nhận địa chỉ quay về của NAOSO ('
            + redirect_uri
            + '). Trang đăng nhập của họ sẽ báo lỗi dù bạn nhập đúng mật khẩu, nên đừng thử lại '
            'mật khẩu. Đây là giới hạn phía nhà cung cấp: cần họ cho tự đăng ký đúng địa chỉ này. Trong lúc chờ, '
            'dùng API key hoặc cách kết nối khác nếu nhà cung cấp có.',
            "The provider answered with a shared sign-in app that does not accept NAOSO's return address ("
            + redirect_uri
            + '). Their sign-in page will fail even with the right password, so retrying the '
            'password will not help. This is a provider-side limit: they need to allow registering this address. '
            'Meanwhile, use an API key or another way to connect if the provider offers one.',
        )
    if not client_id:
        # The MCP server accepts only pre-approved apps and has registration (DCR) turned off. For Meta
        # Ads this is a limited beta (an allowlist of clients such as ChatGPT, Claude, Perplexity): not a
        # fault on the owner's machine, and a hand-typed client_id would not pass the resource server
        # either. Say so plainly.
        refused_text = _sign_in_refused(conn, redirect_uri, callback_refused, refusal_detail)
        return None, {'ok': False, 'error': refused_text}
    plan = {
        'authorize_endpoint': authorize_endpoint,
        'token_endpoint': token_endpoint,
        'client_id': client_id,
        'client_secret': '',
        'scopes': _pick_scopes(md, ent, conn.get('perm')),
        'scope_param': 'scope',
        'scope_sep': ' ',
        'extra_params': {},
        'resource': canonical_resource(conn['url'], md.get('_prm_resource')),
        'add_resource': True,
        'provider': '',
        'redirect_uri': redirect_uri,
        'paste': paste,
    }
    return plan, None


def _forget_stale_sign_ins(now):
    stale = [
        s for s, entry in _sign_ins_in_flight.items() if now - entry['ts'] > _IN_FLIGHT_SECONDS
    ]
    for state in stale:
        _sign_ins_in_flight.pop(state, None)


async def start_auth(conn_id, redirect_uri, _retry=0, after=None):
    """Start the OAuth sign-in of one connection. Returns {ok, url?} or {ok: False, error}.

    Two paths:
    - DECLARED (connector.auth names authorize_url and token_url, e.g. Google): the declared settings plus
      a client_id and secret the owner created (bring your own). For providers without DCR, like Google.
    - DISCOVERY (everything else, e.g. Meta): find the metadata and register a client (DCR) the MCP way.

    `after` says what the callback does once the token is in: `{"enable": bool, "chat": "web:<sid>",
    "brain": str}`. A sign-in link sent in chat carries it, so the connection switches itself on and the
    chat that asked hears back.
    """
    conn = _conn(conn_id)
    if not conn:
        return _error('Kết nối không tồn tại', 'Connection does not exist')
    auth = (conn.get('connector') or {}).get('auth') or {}
    saved = _load()
    ent = saved.get(conn_id) or {}
    declared = bool(auth.get('authorize_url') and auth.get('token_url'))
    if declared:
        plan, refusal = _declared_plan(conn_id, auth, redirect_uri)
    else:
        plan, refusal = await _discovered_plan(conn, ent, redirect_uri)
    if refusal:
        return refusal

    provider = plan['provider']
    is_meta = provider == 'meta'
    redirect_uri = _meta_redirect(plan['redirect_uri']) if is_meta else plan['redirect_uri']
    verifier = _secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode()
    state = _secrets.token_urlsafe(24)
    now = time.time()
    _forget_stale_sign_ins(now)
    _sign_ins_in_flight[state] = {
        'conn_id': conn_id,
        'verifier': verifier,
        'token_endpoint': plan['token_endpoint'],
        'client_id': plan['client_id'],
        'client_secret': plan['client_secret'],
        'redirect_uri': redirect_uri,
        'provider': provider,
        'ts': now,
        'discovery': not declared,
        'retry': _retry,
        'resource': plan['resource'],
        'after': dict(after or {}),
    }
    query = {
        'response_type': 'code',
        'client_id': plan['client_id'],
        'redirect_uri': redirect_uri,
        'state': state,
    }
    if is_meta:
        # Once permission was granted, Facebook takes the "Continue as X" shortcut and does NOT show the
        # "choose what you allow" screen again, so new Pages or accounts cannot be ticked. auth_type=
        # rerequest is Meta's documented way to force the full permission dialog back.
        # https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow/
        query['auth_type'] = 'rerequest'
    else:
        # Meta's classic flow uses no PKCE (the client secret is enough); everyone else gets S256.
        query['code_challenge'] = challenge
        query['code_challenge_method'] = 'S256'
    if plan['scopes']:
        query[plan['scope_param']] = plan['scope_sep'].join(plan['scopes'])
    if plan['add_resource']:
        # RFC 8707; a server that does not use it ignores it. The value comes from canonical_resource.
        query['resource'] = plan['resource']
    # e.g. Google: access_type=offline and prompt=consent, so a refresh token comes back.
    query.update(plan['extra_params'])
    ent.update(
        client_id=plan['client_id'], token_endpoint=plan['token_endpoint'], provider=provider
    )
    if plan['resource']:
        # The token and refresh requests name the same resource (MCP authorization spec).
        ent['resource'] = plan['resource']
    else:
        ent.pop('resource', None)
    saved[conn_id] = ent
    _save(saved)
    reply = {'ok': True, 'url': plan['authorize_endpoint'] + '?' + urllib.parse.urlencode(query)}
    if plan['paste']:
        reply['paste'] = True
    return reply


# A self-added (custom) connection answering 401 is usually an OAuth server, yet the form and the chat
# tool both used to stop at "check your key". These two pieces let both offer the sign-in instead.
async def offers_sign_in(url):
    """True when the MCP `url` publishes OAuth metadata NAOSO can sign in with (mcp_probe)."""
    try:
        return bool(await _discover(url))
    except Exception:
        return False


_UNAUTHORIZED = re.compile(r'\b401\b|unauthori[sz]ed', re.IGNORECASE)


def looks_unauthorized(error):
    """Did a connection test fail because the server asks for credentials (an HTTP 401)?"""
    return _UNAUTHORIZED.search(str(error or '')) is not None


async def begin_custom_sign_in(conn_id, redirect_uri, after=None):
    """Switch a self-added connection to OAuth and return start_auth's answer ({ok, url} or {ok: False,
    error}).

    On failure the connection returns to header auth unless it already holds a token, so the owner's URL
    and headers stay as typed and the edit form opens again (same rule as /connect/oauth/start).
    """
    conn = mcp_store.get_connection(conn_id) or {}
    if not conn:
        return _error('Kết nối không tồn tại', 'Connection does not exist')
    earlier = conn.get('auth') or 'header'
    mcp_store.update_connection(conn_id, {'auth': 'oauth'})
    answer = await start_auth(conn_id, redirect_uri, after=after)
    if not answer.get('ok') and not status(conn_id).get('connected'):
        mcp_store.update_connection(conn_id, {'auth': 'header' if earlier == 'oauth' else earlier})
    return answer


# ---- finishing a sign-in ------------------------------------------------------------------------


def _email_in_id_token(idt):
    """The email inside the id_token (a JWT) Google returns when the scopes include openid and email, used
    to name the account. Only the visible payload is read; the signature needs no check because the token
    came straight over TLS."""
    try:
        payload = (idt or '').split('.')[1]
        payload += '=' * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return claims.get('email') or ''
    except Exception:
        return ''


def parse_return_address(text):
    """(state, code, error, error_description) from the address the owner pasted after a loopback sign-in:
    the whole URL from the address bar, or only its query string."""
    pasted = str(text or '').strip()
    if '://' in pasted or pasted.startswith('/'):
        pasted = urllib.parse.urlsplit(pasted).query
    params = urllib.parse.parse_qs(pasted.lstrip('?'))
    values = []
    for name in ('state', 'code', 'error', 'error_description'):
        values.append(str((params.get(name) or [''])[0]).strip())
    return tuple(values)


def awaits_paste(state) -> bool:
    """A sign-in started here whose provider returns to the loopback address (`loopback_redirect`) and
    which has not finished. Only such a sign-in can be completed from a pasted address."""
    pending = _sign_ins_in_flight.get(str(state or ''))
    return bool(pending and is_loopback(pending.get('redirect_uri')))


async def _retry_without_refused_scope(pending, error_description):
    """invalid_scope on the discovery path: remember what was refused and start again. Returns the reply
    to give, or None when no retry happened."""
    conn_id = pending['conn_id']
    saved = _load()
    ent = saved.get(conn_id) or {}
    refused = _scope_bi_tu_choi(error_description)
    if refused:
        earlier = list(ent.get('blocked_scopes') or [])
        ent['blocked_scopes'] = earlier + [s for s in refused if s not in earlier]
    else:
        # Which scope was wrong is unknown: retry asking for no scope at all.
        ent['scope_omit'] = True
    saved[conn_id] = ent
    _save(saved)
    again = await start_auth(
        conn_id,
        pending['redirect_uri'],
        _retry=pending.get('retry', 0) + 1,
        after=pending.get('after'),
    )
    if again.get('ok'):
        return {'ok': False, 'retry_url': again['url'], 'conn_id': conn_id}
    return None


async def _exchange_with_meta(pending, code):
    """(token, None) or (None, error reply). Facebook swaps the code with a GET, no grant_type and no
    PKCE, and needs the client secret."""
    secret = pending.get('client_secret', '')
    swap = {
        'client_id': pending['client_id'],
        'client_secret': secret,
        'redirect_uri': pending['redirect_uri'],
        'code': code,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(pending['token_endpoint'], params=swap)
    short = r.json()
    if not (isinstance(short, dict) and short.get('access_token')):
        return None, {'ok': False, 'error': _meta_refusal(short, pending['redirect_uri'])}
    # Move to the ~60-day token at once. A short-lived one lasts 1 to 2 hours and the Page tokens read with
    # it die with it, so quietly keeping it made Page tools fail hours later with "Session has expired".
    # Refuse the sign-in with Meta's own reason instead.
    long_lived, why = await _meta_long_lived(
        pending['token_endpoint'], pending['client_id'], secret, short['access_token']
    )
    if not long_lived:
        return None, _error(
            f'Facebook không cấp mã dài hạn ({why}). Mã ngắn hạn chỉ dùng được 1-2 giờ nên NAOSO không '
            f'lưu nó. Kiểm tra App secret khớp đúng app, rồi bấm Kết nối lại.',
            f'Facebook did not issue a long-lived token ({why}). A short-lived one lasts only 1-2 hours, so '
            f'NAOSO does not keep it. Check the App secret belongs to this app, then press Connect again.',
        )
    return long_lived, None


async def _exchange_code(pending, code):
    """(token, None) or (None, error reply) for a standard authorization_code exchange with PKCE."""
    form = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': pending['redirect_uri'],
        'client_id': pending['client_id'],
        'code_verifier': pending['verifier'],
    }
    if pending.get('client_secret'):
        # A confidential client (a Google Web app, say) needs its secret to swap the code.
        form['client_secret'] = pending['client_secret']
    if pending.get('resource'):
        form['resource'] = pending['resource']
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            pending['token_endpoint'], data=form, headers={'Accept': 'application/json'}
        )
    token = r.json()
    if 'access_token' not in token:
        failed = localefmt.chu('Đổi code thất bại: ', 'Code exchange failed: ')
        return None, {'ok': False, 'error': failed + json.dumps(token, ensure_ascii=False)[:200]}
    return token, None


async def handle_callback(state, code, error='', error_description=''):
    pending = _sign_ins_in_flight.pop(state or '', None)
    if not pending:
        return _error(
            'Phiên OAuth không hợp lệ hoặc đã hết hạn - thử lại từ đầu',
            'The OAuth session is invalid or has expired - start again',
        )
    conn_id = pending['conn_id']
    if error:
        # The provider failed the consent step itself, so there is NO code to swap. NAOSO used to swap an
        # empty string anyway and show only "invalid_grant", hiding the real error.
        retryable = error == 'invalid_scope' and pending.get('discovery')
        if retryable and pending.get('retry', 0) < _SCOPE_RETRIES:
            retried = await _retry_without_refused_scope(pending, error_description)
            if retried:
                return retried
        detail = f'{error}: {error_description}' if error_description else error
        refused = _error(
            'Nhà cung cấp từ chối đăng nhập (' + detail[:300] + '). Bấm Kết nối lại để thử từ đầu.',
            'The provider refused the sign-in ('
            + detail[:300]
            + '). Press Connect again to start over.',
        )
        return {'ok': False, 'conn_id': conn_id, 'error': refused['error']}
    is_meta = pending.get('provider') == 'meta'
    try:
        if is_meta:
            token, failure = await _exchange_with_meta(pending, code)
        else:
            token, failure = await _exchange_code(pending, code)
    except Exception as e:
        return _error(
            f'Đổi code thất bại: {type(e).__name__}: {e}',
            f'Code exchange failed: {type(e).__name__}: {e}',
        )
    if failure:
        return failure
    saved = _load()
    ent = saved.get(conn_id) or {}
    # Only the FIRST sign-in (no token ever saved) names the account automatically.
    first_auth = not ent.get('access_token')
    # Facebook sends no refresh token; its ~60-day token is renewed with fb_exchange_token (see _refresh).
    lifetime = token.get('expires_in') or (5184000 if is_meta else 3600)
    ent.update(
        access_token=secrets_store.encrypt(token['access_token']),
        refresh_token=secrets_store.encrypt(token.get('refresh_token', '')),
        provider=pending.get('provider', ''),
        # The scopes REALLY granted (not the ones asked for), so "green but missing a permission" shows
        # without waiting for a tool to fail. Only a list of names, not a secret, so stored as is.
        scopes=str(token.get('scope') or ''),
        expires_at=time.time() + float(lifetime),
    )
    saved[conn_id] = ent
    _save(saved)
    return {
        'ok': True,
        'conn_id': conn_id,
        'first_auth': first_auth,
        'email': _email_in_id_token(token.get('id_token', '')),
        'after': pending.get('after') or {},
    }


# ---- keeping the token fresh --------------------------------------------------------------------


async def _refresh(conn_id, ent):
    if ent.get('provider') == 'meta':
        # Facebook has NO refresh token: the current access token itself is exchanged again through
        # fb_exchange_token. Once it expired (about 60 days) or was revoked, a new sign-in is needed.
        current = secrets_store.decrypt(ent.get('access_token', ''))
        secret = mcp_store.connection_secrets(conn_id).get('client_secret')
        renewed = await _meta_longlive(
            ent.get('token_endpoint'), ent.get('client_id'), secret, current
        )
        if not renewed:
            return None
        ent.update(
            access_token=secrets_store.encrypt(renewed['access_token']),
            expires_at=time.time() + float(renewed.get('expires_in') or 5184000),
        )
        _keep_entry(conn_id, ent)
        return ent
    refresh_token = secrets_store.decrypt(ent.get('refresh_token', ''))
    if not (refresh_token and ent.get('token_endpoint') and ent.get('client_id')):
        return None
    try:
        form = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_token,
            'client_id': ent['client_id'],
        }
        secret = mcp_store.connection_secrets(conn_id).get('client_secret')
        if secret:
            # A confidential client the owner brought (Google) needs its secret to refresh too.
            form['client_secret'] = secret
        if ent.get('resource'):
            form['resource'] = ent['resource']
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                ent['token_endpoint'], data=form, headers={'Accept': 'application/json'}
            )
        token = r.json()
        if 'access_token' not in token:
            return None
    except Exception as e:
        print(f'[oauth refresh] {e}', file=sys.stderr)
        return None
    ent.update(
        access_token=secrets_store.encrypt(token['access_token']),
        expires_at=time.time() + float(token.get('expires_in') or 3600),
    )
    if token.get('scope'):
        # Google repeats the scopes on every refresh: keep the newest list.
        ent['scopes'] = str(token['scope'])
    if token.get('refresh_token'):
        ent['refresh_token'] = secrets_store.encrypt(token['refresh_token'])
    _keep_entry(conn_id, ent)
    return ent


# One refresh at a time per connection. Discovery, the health sweep and parallel tool calls all ask for
# headers, and near expiry each of them used to refresh on its own with the SAME refresh token.
# Providers that rotate refresh tokens (Canva: single use) reject the second use, and OAuth 2.1 lets them
# revoke the whole grant on reuse: the "Canva lost its connection mid-session" symptom. Whoever queues
# behind a refresh reads the token it saved instead of refreshing again.
_refresh_gates: dict = {}


def _gate(conn_id):
    return _refresh_gates.setdefault(conn_id, asyncio.Lock())


def _bearer_header(ent) -> dict:
    token = secrets_store.decrypt((ent or {}).get('access_token', ''))
    if not token:
        return {}
    return {'Authorization': f'Bearer {token}'}


def _expiring(ent):
    return time.time() > float(ent.get('expires_at') or 0) - 60


async def auth_headers(conn_id, force=False, rejected=''):
    """{"Authorization": "Bearer ..."} for an OAuth connection, refreshed when close to expiry.

    `force`: the server just answered 401 to the header `rejected` (the full "Bearer ..." value). Refresh
    even though `expires_at` says the token is fresh, unless another caller already replaced that token.
    """
    ent = _load().get(conn_id)
    if not ent or not ent.get('access_token'):
        return {}
    if not force and not _expiring(ent):
        return _bearer_header(ent)
    async with _gate(conn_id):
        # Someone may have refreshed while this caller waited for the lock.
        ent = _load().get(conn_id) or ent
        replaced = force and _bearer_header(ent).get('Authorization', '') != rejected
        if _expiring(ent) or (force and not replaced):
            ent = await _refresh(conn_id, ent) or ent
    return _bearer_header(ent)


# ---- handing a sign-in to a local (stdio) connector ---------------------------------------------


def _client_pair(conn_id, ent):
    """(client_id, client_secret) for a connection: the owner's saved values first, then the stored id."""
    secrets_saved = mcp_store.connection_secrets(conn_id) or {}
    client_id = secrets_saved.get('client_id') or ent.get('client_id') or ''
    return client_id, secrets_saved.get('client_secret') or ''


def credentials_file(conn_id, fmt):
    """Contents of a credentials file for a STDIO connector signed in with OAuth, as JSON text, or '' when
    not signed in, when something is missing or when the format is unknown.

    auth_headers() above serves transport=http connectors (a Bearer header). A stdio connector (e.g.
    google-ads) runs a child process that only takes credentials through a FILE plus environment
    variables, and this bridges the two.

    SYNCHRONOUS, no network: the ADC file holds the refresh token and the child process trades it for an
    access token itself, so nothing is refreshed here.
    """
    if fmt != 'google_adc':
        return ''
    ent = _load().get(conn_id) or {}
    refresh_token = secrets_store.decrypt(ent.get('refresh_token', ''))
    if not refresh_token:
        return ''
    client_id, client_secret = _client_pair(conn_id, ent)
    if not (client_id and client_secret):
        return ''
    # Same layout as the file gcloud writes at ~/.config/gcloud/application_default_credentials.json.
    adc = {
        'type': 'authorized_user',
        'client_id': client_id,
        'client_secret': client_secret,
        'refresh_token': refresh_token,
    }
    return json.dumps(adc, ensure_ascii=False, indent=2)


# What a connector's `oauth_env` may hand its process. A closed list that leaves the access token out on
# purpose: it dies within the hour, and a process given only that would fail an hour after each start.
OAUTH_ENV_PARTS = ('client_id', 'client_secret', 'refresh_token')


def credentials_env(conn_id, mapping):
    """{ENV_NAME: value} for a STDIO connector that reads its Google sign-in from variables, not a file.

    `mapping` is the connector's `oauth_env`, e.g. {"refresh_token": "GOOGLE_REFRESH_TOKEN",
    "client_id": "GOOGLE_CLIENT_ID", "client_secret": "GOOGLE_CLIENT_SECRET"}. `credentials_file` serves
    servers that read an ADC file (Google Ads, Analytics); some servers (Stape's Tag Manager MCP) take the
    same three values as variables and never look at a file.

    All or nothing: with no refresh token (not signed in yet) or no client pair it returns {}, so the
    process starts unconfigured and says so instead of being half signed in. No network: the process
    refreshes its access token itself.
    """
    if not isinstance(mapping, dict) or not mapping:
        return {}
    ent = _load().get(conn_id) or {}
    refresh_token = secrets_store.decrypt(ent.get('refresh_token', ''))
    if not refresh_token:
        return {}
    client_id, client_secret = _client_pair(conn_id, ent)
    if not (client_id and client_secret):
        return {}
    values = {
        'client_id': client_id,
        'client_secret': client_secret,
        'refresh_token': refresh_token,
    }
    env = {}
    for part, env_name in mapping.items():
        if part not in OAUTH_ENV_PARTS or not isinstance(env_name, str) or not env_name.strip():
            continue
        env[env_name.strip()] = values[part]
    return env


# ---- expiry, status, removal --------------------------------------------------------------------


def renewable(ent) -> bool:
    """Whether this sign-in's end date is left alone (True) or shown and reminded (False).

    Only Meta is reminded: its ~60-day token can only be exchanged again while still valid, often keeping
    the same end date. Other providers either hold a refresh token or store a guessed one-hour
    `expires_at` (their reply had no `expires_in`) that says nothing about when the sign-in really stops,
    so reminding them raised false alarms.
    """
    return (ent or {}).get('provider') != 'meta'


def expiry_info(conn_id) -> dict:
    """{"expires_at": seconds, "renewable": bool} of a signed-in OAuth connection, {} when not signed in.

    Never contains a token. A renewable sign-in's `expires_at` is only its short access token (often one
    hour), not a date to show.
    """
    ent = _load().get(conn_id) or {}
    if not ent.get('access_token'):
        return {}
    return {'expires_at': float(ent.get('expires_at') or 0), 'renewable': renewable(ent)}


async def _push_back_meta_expiry(conn_id, ent, old_end):
    current = secrets_store.decrypt(ent.get('access_token', ''))
    secret = mcp_store.connection_secrets(conn_id).get('client_secret')
    renewed = await _meta_longlive(ent.get('token_endpoint'), ent.get('client_id'), secret, current)
    # The end date moves only when Meta names a real date at least a day later. Guessing 60 days when
    # `expires_in` was absent hushed the reminder while the token still expired on schedule, and taking
    # the same remaining time again every day nudged the date by seconds and rang the bell each morning.
    new_end = 0
    if renewed and renewed.get('expires_in'):
        new_end = time.time() + float(renewed['expires_in'])
    if renewed and renewed.get('access_token') and new_end > old_end + 86400:
        ent.update(access_token=secrets_store.encrypt(renewed['access_token']), expires_at=new_end)
        _keep_entry(conn_id, ent)


async def try_extend(conn_id) -> dict:
    """Try once to push back a non-renewable expiry (Meta: fb_exchange_token while the token still works).

    Returns expiry_info afterwards. Shares the per-connection lock with auth_headers, so it never races a
    refresh.
    """
    ent = _load().get(conn_id)
    if not ent or not ent.get('access_token'):
        return {}
    async with _gate(conn_id):
        ent = _load().get(conn_id) or ent
        old_end = float(ent.get('expires_at') or 0)
        if ent.get('provider') == 'meta' and time.time() < old_end:
            try:
                await _push_back_meta_expiry(conn_id, ent, old_end)
            except Exception as e:  # noqa: BLE001
                print(f'[oauth extend] {type(e).__name__}', file=sys.stderr)
    return expiry_info(conn_id)


def status(conn_id):
    ent = _load().get(conn_id) or {}
    report = scope_report(conn_id)
    return {
        'connected': bool(ent.get('access_token')),
        'expires_at': float(ent.get('expires_at') or 0),
        'scopes_known': report['known'],
        'scopes_missing': short_scopes(report['missing']),
    }


def forget(conn_id):
    saved = _load()
    if conn_id in saved:
        del saved[conn_id]
        _save(saved)
    return {'ok': True}
