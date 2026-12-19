"""CSRF and DNS-rebinding protection for Naota's local web API.

The dashboard listens on localhost:7777. With no password set (one person on their own machine), any
malicious page open in that person's browser could otherwise:

  1. send a POST to http://localhost:7777/...; CORS only hides the RESPONSE, the request itself still
     runs, so its side effect happens anyway (CSRF against localhost);
  2. point a domain it controls at 127.0.0.1 (DNS rebinding) to slip past an Origin check.

The defence lives here, apart from main.py, so it can be tested without loading the app:

  - a WRITE (POST, PUT, DELETE, PATCH) whose Origin is foreign (another host, not allow-listed) gets
    403. Same-origin requests, and clients that send no Origin at all (Claude CLI, curl), are never
    touched, so nothing legitimate is locked out;
  - a malformed Host header ("/", "@", "\\", a space...) gets 400, ALWAYS. Host may only be
    host[:port]; one extra "/" grows a prefix on request.url.path and every guard reading url.path
    sees the wrong route (PYSEC-2026-161, see host_hop_le);
  - with no sign-in gate, Host must be localhost, an IP or a configured domain: an unknown name is the
    mark of DNS rebinding and is refused. With the gate on this step is skipped, so a deployment behind
    a reverse proxy under an undeclared name keeps working; the cookie plus the Origin check suffice.

Allow-list: localhost, 127.0.0.1, ::1, the custom domain (settings.domain.custom) and the
NAOTA_ALLOWED_HOSTS environment variable.
"""

from __future__ import annotations

import ipaddress
import os
import time

import config as cfgmod
import localefmt

_LOOPBACK_NAMES = {'localhost', '127.0.0.1', '::1', '0.0.0.0'}
MUTATING = {'POST', 'PUT', 'DELETE', 'PATCH'}

# GET routes with a REAL side effect: /workflows/run runs a workflow with full rights, and
# /workflows/resume approves a write step and executes it (no undo). Both stream over SSE, so they have
# to be GET: EventSource cannot POST.
# The Origin check of csrf_decision cannot protect them. A top-level GET navigation (location.href)
# sends no Origin, while the SameSite=lax naota_session cookie still rides along, so a foreign page only
# has to push the browser to this URL for the command to run on the victim's machine, password or not.
# Workflow slugs are guessable too (the bundled 'research-and-write'), so /workflows/run is truly open.
# Sec-Fetch-Site closes it: every modern browser sends it and no page can overwrite it, while clients
# that are not browsers (curl, Claude CLI, Codex) never send it, so they are not locked out.
SIDE_EFFECT_GET = frozenset({'/workflows/run', '/workflows/resume'})

# Sec-Fetch-Site values that mean the owner, not another page, started the navigation.
_OWN_NAVIGATION = ('', 'none', 'same-origin')

# Characters that are never valid in a Host header (RFC 9110 allows host[:port] only). Any one of them
# means a hand-built request trying to break in, not a real browser or proxy.
_BAD_HOST_CHARS = ('/', '\\', '@', ' ', '\t', '?', '#')

_DEFAULT_PORTS = {'http': '80', 'https': '443'}

# The allow-list is rebuilt at most every _HOSTS_TTL seconds, so settings are not read per request.
_HOSTS_TTL = 5.0
_hosts_memo = {'hosts': None, 'ts': 0.0}


def _first_value(header) -> str:
    """The first entry of a comma-separated forwarded header, trimmed."""
    return (header or '').split(',')[0].strip()


def external_base(url_scheme, host, xf_proto='', xf_host='') -> str:
    """The base address AS THE OWNER SEES IT, used to build OAuth redirect_uri values.

    Behind a reverse proxy (Traefik or Caddy on a VPS) uvicorn sees internal http while the browser
    is on https, and a redirect built from request.base_url as http://... is refused by Meta and
    Google ("not a secure connection"). The proxy's X-Forwarded-Proto/Host win; without them the
    request's own scheme and host are used.

    SAFE because the value only ever goes into the redirect_uri sent to the OAuth provider: someone
    forging these headers only breaks the sign-in of THEIR OWN request, and the provider also checks
    the app's redirect allow-list. NEVER use it to decide rights or the client's address (the
    _AUTH_LOCAL_EXACT path must keep relying on the real request.client.host)."""
    scheme = _first_value(xf_proto).lower() or (url_scheme or 'http')
    named = _first_value(xf_host) or (host or '')
    return f'{scheme}://{named}'


def _authority(value) -> tuple[str, str]:
    """(scheme, host[:port]) of an Origin, a URL or a bare Host header, lowercased."""
    text = (value or '').strip().lower()
    scheme = ''
    if '://' in text:
        scheme, text = text.split('://', 1)
    return scheme, text.split('/', 1)[0]


def host_only(v) -> str:
    """The host name alone, without scheme, path or port. Bracketed IPv6 is unwrapped: '[::1]:7777' -> '::1'."""
    _scheme, authority = _authority(v)
    if authority.startswith('['):
        return authority[1:].split(']', 1)[0]
    if authority.count(':') == 1:
        return authority.split(':', 1)[0]
    # A bare host, or a bare IPv6 address (rare).
    return authority


def _port(value, drop_default: bool) -> str:
    """Port of an Origin ("http://h:p") or a Host header ("h:p"); "" when absent, or when it is the
    scheme's default and `drop_default` is set."""
    scheme, authority = _authority(value)
    if authority.startswith('['):
        port = authority.split(']', 1)[1].lstrip(':') if ']' in authority else ''
    elif authority.count(':') == 1:
        port = authority.split(':', 1)[1]
    else:
        port = ''
    is_default = port and _DEFAULT_PORTS.get(scheme) == port
    return '' if drop_default and is_default else port


def _loopback_other_port(origin_header, host_header) -> bool:
    """True for a loopback page on a DIFFERENT port than this server (security fix, 2026-11-05 audit).

    The Origin check used to compare host names only and always trusted localhost, so a page on
    localhost:3000 (a dev server, another app) could POST to localhost:7777 or open /ws/terminal. On a
    machine with no password nothing else stood in the way, and with one the Lax cookie still went
    along (another port is the same site). Same host and same port is the dashboard itself; localhost
    against 127.0.0.1 on the same port is still this server and stays allowed."""
    both_loopback = (
        host_only(origin_header) in _LOOPBACK_NAMES and host_only(host_header) in _LOOPBACK_NAMES
    )
    if not both_loopback:
        return False
    return _port(origin_header, True) != _port(host_header, False)


def _as_ip(text: str):
    """The parsed IP address, or None when `text` is a name."""
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _is_ip(h: str) -> bool:
    return _as_ip(h) is not None


def host_kieu_local(h: str) -> bool:
    """Whether the host AS THE OWNER SEES IT looks like a machine near them: loopback, or a private or
    link-local IP (home, LAN). Feeds the warning for connectors that need a browser ON THE MACHINE
    RUNNING NAOTA (for example workspace-mcp with its localhost:8000 callback): on a public domain that
    sign-in surely breaks, while on a LAN the Naota machine is usually a desktop with a screen.

    For warnings and UX ONLY: it is a guess from a header the client sent, never a ground for rights
    (those must follow the real request.client.host, see external_base)."""
    name = host_only(h)
    if name in _LOOPBACK_NAMES or name.endswith('.local'):
        return True
    address = _as_ip(name)
    if address is None:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def _custom_domain() -> str:
    try:
        domain = (cfgmod.read_settings().get('domain') or {}).get('custom') or ''
        return host_only(domain.strip().lower())
    except Exception:
        return ''


def _compute_hosts() -> set:
    extra = [_custom_domain()]
    extra += [host_only(item) for item in (os.getenv('NAOTA_ALLOWED_HOSTS', '') or '').split(',')]
    return set(_LOOPBACK_NAMES) | {name for name in extra if name}


def allowed_web_hosts(_now=None) -> set:
    """The allow-listed host names, cached briefly so settings are not read on every request."""
    now = time.time() if _now is None else _now
    stale = _hosts_memo['hosts'] is None or now - _hosts_memo['ts'] > _HOSTS_TTL
    if stale:
        _hosts_memo.update(hosts=_compute_hosts(), ts=now)
    return _hosts_memo['hosts']


def invalidate():
    _hosts_memo['hosts'] = None


def navigation_decision(path: str, sec_fetch_site):
    """Refuse a side-effect GET that ANOTHER PAGE triggered. Pure, so easy to test.

    Sec-Fetch-Site lets it through when it is:
      - absent: not a browser (curl, Claude CLI, Codex, an in-process plugin);
      - 'none': the owner typed the URL or opened a bookmark, so the owner acted;
      - 'same-origin': the dashboard itself called (studio.js uses relative URLs).
    'cross-site' and 'same-site' are refused: both mean some other page started it.

    Known trade-off: a very old browser that sends no Sec-Fetch-Site gets through. Accepted, because
    requiring the header would also lock out curl and the CLIs that the whole system relies on.
    """
    if path not in SIDE_EFFECT_GET:
        return None
    if (sec_fetch_site or '').strip().lower() in _OWN_NAVIGATION:
        return None
    return 403, localefmt.chu(
        'lệnh có tác dụng phụ chỉ chạy được từ chính dashboard',
        'commands with side effects can only run from the dashboard itself',
    )


def host_hop_le(host_header) -> bool:
    """Whether the Host header has the shape host[:port].

    Starlette builds request.url by placing the Host header between scheme and path, so a "/" in Host
    grows a prefix on url.path (PYSEC-2026-161). Rights decisions already read scope["path"] instead
    (see duong_dan_router in main.py), which closes the hole at its root; this is the SECOND layer,
    refusing the malformed Host outright so it never reaches the logs, an OAuth redirect_uri, or code
    written later that reads url.path again."""
    value = host_header or ''
    return all(char not in value for char in _BAD_HOST_CHARS)


def _rebinding_suspect(host: str, gate_active: bool) -> bool:
    """With no sign-in gate, a host NAME (not an IP) outside the allow-list points to DNS rebinding."""
    if gate_active or not host or _is_ip(host):
        return False
    return host not in allowed_web_hosts()


def ws_decision(host_header: str, origin_header, gate_active: bool):
    """`csrf_decision` for a WebSocket handshake. None lets it through.

    The HTTP middleware never sees WebSockets (Starlette's `@app.middleware("http")` wraps http scopes
    only), and the WebSocket routes check a session only when a password is set. On a default install
    (127.0.0.1, no password) any web page could otherwise open `/ws/terminal` or `/ws` from the owner's
    own browser. A browser always sends Origin on a WebSocket and a page cannot forge it, so a foreign
    Origin is refused in EVERY gate state (unlike HTTP there is no "not mutating" exception: opening
    the socket is the action). No Origin means no browser, hence no page acting through the owner, so
    it passes as for HTTP. The DNS-rebinding Host check is the same as for HTTP."""
    if not host_hop_le(host_header):
        return 400, 'invalid host header'
    host = host_only(host_header)
    if origin_header:
        origin_host = host_only(origin_header)
        if _loopback_other_port(origin_header, host_header):
            return 403, 'cross-origin websocket blocked'
        if not origin_host or (origin_host != host and origin_host not in allowed_web_hosts()):
            return 403, 'cross-origin websocket blocked'
    if _rebinding_suspect(host, gate_active):
        return 403, 'host not allowed'
    return None


class WebSocketGuard:
    """ASGI middleware running `ws_decision` on every WebSocket before any route sees it, routes added
    later included. `gate_active` is a callable, read once per connection."""

    def __init__(self, app, gate_active):
        self.app = app
        self.gate_active = gate_active

    def _gate_on(self) -> bool:
        try:
            return bool(self.gate_active())
        except Exception:  # noqa: BLE001 - unknown state counts as no gate, the stricter case
            return False

    async def __call__(self, scope, receive, send):
        if scope.get('type') == 'websocket':
            headers = {}
            for raw_name, raw_value in scope.get('headers') or []:
                headers[raw_name.decode('latin-1').lower()] = raw_value.decode('latin-1')
            verdict = ws_decision(headers.get('host', ''), headers.get('origin'), self._gate_on())
            if verdict:
                # Refused before accept: the server then answers the handshake with HTTP 403.
                await send({'type': 'websocket.close', 'code': 1008})
                return
        await self.app(scope, receive, send)


def _cross_origin_blocked():
    return 403, localefmt.chu('cross-origin request bị chặn', 'cross-origin request blocked')


def csrf_decision(method: str, host_header: str, origin_header, gate_active: bool):
    """None lets the request through; (status_code, message) refuses it. Pure, so easy to test."""
    if not host_hop_le(host_header):
        return 400, localefmt.chu('host header không hợp lệ', 'invalid host header')
    host = host_only(host_header)
    # CSRF: a write carrying a foreign Origin (another host, outside the allow-list).
    if origin_header and method.upper() in MUTATING:
        if _loopback_other_port(origin_header, host_header):
            return _cross_origin_blocked()
        origin_host = host_only(origin_header)
        if origin_host != host and origin_host not in allowed_web_hosts():
            return _cross_origin_blocked()
    # DNS rebinding: Host is only tightened with no sign-in gate, the case that is really open.
    if _rebinding_suspect(host, gate_active):
        return 403, localefmt.chu('host không được phép', 'host not allowed')
    return None
