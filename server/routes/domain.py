"""Custom domain and automatic HTTPS (Caddy On-Demand TLS), plus the Hostinger free-name helpers.

The only thing this module still needs from main.py is `_deploy_mode`, handed in through
`DomainDeps`.

About `/tls-check`: the auth middleware in main.py lists it as a PUBLIC path (`_AUTH_PUBLIC_EXACT`),
matched by the path string, so that list stays in main.py. Never rename the path. Caddy calls it
BEFORE requesting a certificate; if it lost public access it would get 401 instead of 200/403 and
certificate issuing on production would break.
"""

import asyncio
import os
import re
import secrets
import socket
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse

import config as cfgmod
import localefmt


@dataclass
class DomainDeps:
    """What main.py injects. `deploy_mode` stays there because the update code uses it too."""

    deploy_mode: Callable[[], str]


_DEPS: DomainDeps = None

_DOMAIN_RE = re.compile(r'^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')

# The public IP lookup remembers misses as well as hits. When only hits were kept, a server that
# could not reach any of the IP services asked all three again on every dashboard load (three DNS
# lookups plus a 4 second timeout each).
_PUBLIC_IP_CACHE = {'ip': None, 'ts': 0.0, 'miss_ts': 0.0}
PUBLIC_IP_TTL, PUBLIC_IP_MISS_TTL = 600.0, 120.0
_PUBLIC_IP_LOCK = threading.Lock()
_IP_SERVICES = ('https://api.ipify.org', 'https://ifconfig.me/ip', 'https://icanhazip.com')

_HOSTINGER_SUFFIX = '.hstgr.cloud'
_DEPLOY_TARGETS = ('hostinger', 'vps', 'native', 'windows')
_TRUTHY = ('1', 'true', 'yes', 'on')


def _norm_domain(d):
    """A bare lowercase hostname: no scheme, path, port or surrounding dots."""
    text = (d or '').strip().lower()
    for scheme in ('https://', 'http://'):
        text = text.replace(scheme, '')
    host = text.split('/')[0].split(':')[0]
    return host.strip().strip('.')


def _request_host(request: Request) -> str:
    return (request.headers.get('host', '') or '').split(':')[0].strip().lower()


def _saved_domain() -> str:
    return _norm_domain((cfgmod.read_settings().get('domain') or {}).get('custom') or '')


def _domain_deploy_target(request: Request = None):
    """Tell Hostinger (Traefik run by hPanel) apart from a Docker/Caddy VPS and the native installs.

    On Hostinger a container cannot change the running Traefik labels, so the UI can only save
    the domain, check DNS and point to the Environment/Redeploy steps. Newer compose files set
    NAOTA_DEPLOY_TARGET; a `.hstgr.cloud` host header keeps older ones recognised.
    """
    explicit = (os.getenv('NAOTA_DEPLOY_TARGET', '') or '').strip().lower()
    if explicit in _DEPLOY_TARGETS:
        return explicit
    if request is not None and _request_host(request).endswith(_HOSTINGER_SUFFIX):
        return 'hostinger'
    mode = _DEPS.deploy_mode()
    return 'vps' if mode == 'docker' else mode


def _cached_public_ip(now: float):
    """(known, ip) from the cache; known is False when the cache has nothing fresh to say."""
    cache = _PUBLIC_IP_CACHE
    if cache['ip'] and now - cache['ts'] < PUBLIC_IP_TTL:
        return True, cache['ip']
    if now - cache['miss_ts'] < PUBLIC_IP_MISS_TTL:
        return True, None
    return False, None


def _detect_public_ip():
    """This server's public address, or None.

    BLOCKING (DNS plus up to three HTTPS requests), so call it from a thread and never on the
    event loop. Every page that opened NAOSO asks /domain/status; when this ran on the loop, a
    server with slow DNS or outbound HTTPS froze for 12 to 24 seconds and every other live socket
    missed its pong ("Mất kết nối" as soon as someone else opened NAOSO).
    """
    known, ip = _cached_public_ip(time.time())
    if known:
        return ip
    # Pages opened together share one lookup instead of each tying up a worker thread.
    with _PUBLIC_IP_LOCK:
        now = time.time()
        known, ip = _cached_public_ip(now)
        if known:
            return ip
        ip = _lookup_public_ip()
        if ip:
            _PUBLIC_IP_CACHE.update(ip=ip, ts=now)
        else:
            _PUBLIC_IP_CACHE['miss_ts'] = now
        return ip


def _lookup_public_ip():
    address = None
    for service in _IP_SERVICES:
        try:
            with urllib.request.urlopen(service, timeout=4) as reply:
                address = (reply.read().decode() or '').strip()
        except Exception:
            address = None
            continue
        if address:
            break
    return address


def _instance_label() -> str:
    """The sub-name this instance uses under the VPS hostname: NAOTA_NAME, or "naota" when unset."""
    raw = (os.getenv('NAOTA_NAME', '') or 'naota').strip().lower()
    return re.sub(r'[^a-z0-9-]+', '-', raw).strip('-') or 'naota'


def hostinger_names(base: str, label: str) -> list:
    """Names under the Hostinger VPS hostname `base` (srv123.hstgr.cloud) the gateway serves, best first.

    `label.base`, and for the default instance the bare `base` as well. There is no DNS guessing:
    an earlier version picked ONE name by comparing addresses, but the gateway's lookup read the
    VPS's /etc/hosts first (Ubuntu maps its own hostname to 127.0.1.1), so Caddy certified
    srv123.hstgr.cloud while NAOSO checked naota.srv123... and nobody moved to https (seen on
    Ubuntu 26). The gateway now serves both; whichever one DNS sends here gets a certificate, and
    NAOSO tries them in this order.
    """
    if not base:
        return []
    names = [f'{label}.{base}']
    if label == 'naota':
        names.append(base)
    return [name for name in names if _DOMAIN_RE.match(name)]


def _reverse_dns(address):
    return socket.gethostbyaddr(address)[0]


def _hostinger_base(ip, ptr_lookup=None) -> str:
    """srv123.hstgr.cloud from Hostinger's reverse DNS of the VPS IP, or "" for anything else."""
    if not ip:
        return ''
    lookup = ptr_lookup or _reverse_dns
    try:
        name = str(lookup(ip) or '').strip().lower().rstrip('.')
    except Exception:
        return ''
    return name if name.endswith(_HOSTINGER_SUFFIX) else ''


def hostinger_suggestion(ip, ptr_lookup=None) -> str:
    """The free Hostinger name for this VPS, ready for DOMAIN_NAME ("naota.srv123456.hstgr.cloud"), or "".

    hPanel's Open button led to localhost: Hostinger does not tell a pasted compose its VPS
    hostname (TRAEFIK_HOST and HOSTNAME are unset for Compose-from-URL), so owners had to dig the
    srv<id>.hstgr.cloud name out of hPanel. The reverse DNS of the VPS IP carries that name, so
    NAOSO can offer the exact line to paste.
    """
    names = hostinger_names(_hostinger_base(ip, ptr_lookup), _instance_label())
    return names[0] if names else ''


# The gateway service writes its state into a volume NAOSO mounts read-only
# (docker-compose.hostinger.yml): "state=idle|busy|serving" and "names=<names Caddy serves>".
# NAOSO then checks exactly the names that hold a certificate, and Settings can say which step is
# stuck. No file means an older compose, or no gateway at all.
GATEWAY_STATUS_FILE = '/gateway/gateway.txt'
_GATEWAY_STATES = ('idle', 'busy', 'serving')


def read_gateway_status(path=None) -> dict:
    where = path or os.getenv('NAOTA_GATEWAY_STATUS', '') or GATEWAY_STATUS_FILE
    try:
        text = Path(where).read_text(encoding='utf-8')
    except Exception:
        return {}
    fields = {}
    for line in text.splitlines():
        key, _, value = line.partition('=')
        fields[key.strip()] = value.strip()
    state = fields.get('state', '')
    if state not in _GATEWAY_STATES:
        return {}
    served = fields.get('names', '').lower().split()
    return {'state': state, 'names': [name for name in served if _DOMAIN_RE.match(name)]}


def auto_candidates(ip, gateway=None) -> list:
    """The https names /domain/auto tries, in order.

    DOMAIN_NAME when set; otherwise the names the gateway says it serves; nothing while Traefik
    holds the ports (it only serves DOMAIN_NAME); and with no gateway status at all, the PTR names.
    """
    configured = _norm_domain(os.getenv('DOMAIN_NAME', ''))
    if configured and configured != 'localhost':
        return [configured]
    status = read_gateway_status() if gateway is None else gateway
    if status:
        return status['names'] if status['state'] == 'serving' else []
    return hostinger_names(_hostinger_base(ip), _instance_label())


# Who answers on a candidate link: a random id per server process. /domain/auto only sends the
# browser to an https link that answers with THIS id, so nobody is moved to another site or to
# another NAOSO on the same VPS.
_WHOAMI = secrets.token_hex(12)
_AUTO = {'url': '', 'ts': 0.0}
AUTO_TTL_OK, AUTO_TTL_MISS = 300.0, 90.0


async def _answers_as_me(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
            reply = await client.get(url.rstrip('/') + '/domain/whoami')
        return reply.status_code == 200 and (reply.json() or {}).get('id') == _WHOAMI
    except Exception:
        return False


async def _auto_link() -> str:
    """The first candidate link that answers as THIS NAOSO over valid https, or "" (cached a while)."""
    now = time.time()
    lifetime = AUTO_TTL_OK if _AUTO['url'] else AUTO_TTL_MISS
    if _AUTO['ts'] and now - _AUTO['ts'] < lifetime:
        return _AUTO['url']
    names = await asyncio.to_thread(lambda: auto_candidates(_detect_public_ip()))
    found = ''
    for name in names:
        link = f'https://{name}'
        if await _answers_as_me(link):
            found = link
            break
    _AUTO.update(url=found, ts=now)
    return found




def public_base_url() -> str:
    """This NAOSO's public https address with no request at hand, or "" when unknown. Order: the domain set in
    Settings, DOMAIN_NAME, the link `_auto_link` last found answering as this NAOSO (cached, never fetched here).
    Used where a link must leave the dashboard: the NAOSO Sync install command, an OAuth sign-in link sent in chat."""
    d = _norm_domain((cfgmod.read_settings().get("domain") or {}).get("custom") or "") \
        or _norm_domain(os.getenv("DOMAIN_NAME", ""))
    return f"https://{d}" if d else str(_AUTO.get("url") or "")


def _req_is_secure(request: Request) -> bool:
    """Whether this request came over HTTPS, trusting a proxy's X-Forwarded-Proto first."""
    forwarded = (request.headers.get('x-forwarded-proto', '') or '').split(',')[0]
    forwarded = forwarded.strip().lower()
    if forwarded:
        return forwarded == 'https'
    return request.url.scheme == 'https'


# What https://<domain>/tls-check?domain=<domain> answered, reduced to one code:
#   ok            this very server answered over a valid certificate
#   no_route      the proxy in front (Traefik on Hostinger) has no route for the hostname: its own 404
#   cert_pending  the route reaches this server but the certificate is not issued yet
#   bad_gateway   the proxy has a route but cannot reach the app (502/503/504)
#   other_naota   another NAOSO answered (a second stack on the VPS, or the domain saved differently)
#   other_site    some other website answered: DNS or the route points elsewhere
#   cert_invalid  the certificate is wrong and the page behind it is not ours either
#   unreachable   nothing answers on port 443
# /tls-check is used because it is public and answers 200 only for the domain saved on THIS
# server, which tells this NAOSO apart from any other site or NAOSO behind the same address.
PROBE_CODES = (
    'ok',
    'no_route',
    'cert_pending',
    'bad_gateway',
    'other_naota',
    'other_site',
    'cert_invalid',
    'unreachable',
)


def _classify_answer(status: int, body: str, verified: bool) -> str:
    """Code for one HTTP answer to /tls-check. Pure, so tests can feed it real answers."""
    text = (body or '').strip()
    from_naota = text.startswith('{') and '"ok"' in text
    if status == 200 and from_naota and '"ok": true' in text.replace('":true', '": true'):
        return 'ok' if verified else 'cert_pending'
    if status == 403 and from_naota:
        return 'other_naota'
    if status == 404 and text.lower().startswith('404 page not found'):
        return 'no_route'  # what Traefik itself says when no router matches the Host
    if status in (502, 503, 504):
        return 'bad_gateway'
    return 'other_site' if verified else 'cert_invalid'


# (Vietnamese, English) explanation per probe code, kept as pairs so the language is picked at
# call time for whoever is looking. Two codes read differently on a Hostinger stack.
_REASONS = {
    'ok': ('HTTPS đang hoạt động', 'HTTPS is working'),
    'no_route': (
        'DNS đã tới máy chủ nhưng proxy phía trước chưa có đường cho tên miền này.',
        'DNS reaches the server but the proxy in front has no route for this domain.',
    ),
    'cert_pending': (
        'Đường đã thông tới NAOSO nhưng chứng chỉ chưa cấp xong. Đợi vài phút rồi Kiểm tra '
        "lại; lâu hơn 10 phút thì xem cổng 80 có mở cho Let's Encrypt không.",
        'The route reaches NAOSO but the certificate is not issued yet. Wait a few minutes '
        "and check again; after 10 minutes, check that port 80 is open for Let's Encrypt.",
    ),
    'bad_gateway': (
        'Proxy đã nhận tên miền nhưng không gọi được NAOSO (502). Kiểm tra container NAOSO '
        'đang chạy và nhãn loadbalancer.server.port=7777.',
        'The proxy knows the domain but cannot reach NAOSO (502). Check that the NAOSO '
        'container is running and loadbalancer.server.port=7777.',
    ),
    'other_naota': (
        'Tên miền này đang mở một bản NAOSO KHÁC (ví dụ stack thứ hai trên cùng VPS). '
        'Kiểm tra DOMAIN_NAME của từng stack.',
        'This domain opens a DIFFERENT NAOSO (for example a second stack on the same VPS). '
        "Check each stack's DOMAIN_NAME.",
    ),
    'other_site': (
        'Tên miền đang mở một trang khác, không phải NAOSO này. Kiểm tra bản ghi DNS và cấu '
        'hình proxy.',
        'The domain opens another site, not this NAOSO Check the DNS record and the proxy '
        'setup.',
    ),
}
_REASONS['cert_invalid'] = _REASONS['other_site']
_UNREACHABLE = (
    'Không kết nối được cổng 443 - Caddy/HTTPS chưa chạy, hoặc cổng 80/443 bị proxy khác chiếm',
    'Cannot connect to port 443 - Caddy/HTTPS is not running, or ports 80/443 are taken by '
    'another proxy',
)
_HOSTINGER_REASONS = {
    'no_route': (
        'DNS đã tới VPS nhưng Traefik của Hostinger chưa nhận tên miền này: dòng '
        'traefik...rule=Host(...) của dự án vẫn là tên cũ. Đặt DOMAIN_NAME đúng tên miền '
        'này trong Docker Manager (hoặc sửa thẳng dòng Host trong YAML) rồi bấm Redeploy.',
        "DNS reaches the VPS but Hostinger's Traefik has no route for this domain: the "
        "project's traefik...rule=Host(...) still holds the old name. Set DOMAIN_NAME to "
        'this domain in Docker Manager (or edit the Host line in the YAML), then Redeploy.',
    ),
    'unreachable': (
        'Không kết nối được cổng 443 của VPS.',
        'Cannot connect to the VPS on port 443.',
    ),
}


def _probe_reason(code: str, hostinger: bool) -> str:
    if hostinger and code == 'no_route':
        pair = _HOSTINGER_REASONS['no_route']
    elif code in _REASONS:
        pair = _REASONS[code]
    else:
        # 'unreachable', and any code this table does not know
        pair = _HOSTINGER_REASONS['unreachable'] if hostinger else _UNREACHABLE
    return localefmt.chu(*pair)


def _no_domain_text() -> str:
    return localefmt.chu('Chưa đặt tên miền', 'No domain set')


def _looks_like_tls_failure(err: Exception) -> bool:
    words = (str(err) + ' ' + type(err).__name__).lower()
    return any(word in words for word in ('ssl', 'certificate', 'verify'))


async def _fetch_tls_check(url: str, verify: bool) -> str:
    """Fetch the probe URL once and classify the answer; network errors propagate."""
    extra = {} if verify else {'verify': False}
    async with httpx.AsyncClient(timeout=12, follow_redirects=True, **extra) as client:
        reply = await client.get(url)
    return _classify_answer(reply.status_code, reply.text[:300], verify)


async def _probe_https(domain: str, hostinger: bool = False):
    """Open https://<domain>/tls-check FROM this server and report what answered: (active, reason, code).

    On a Caddy VPS the first request is also what makes On-Demand TLS issue the certificate. This
    used to say only "certificate not valid yet", even with DNS already right, which left a
    Hostinger owner whose Traefik route still held the old name with nothing to act on.
    """
    if not domain:
        return False, _no_domain_text(), ''
    url = f'https://{domain}/tls-check?domain={domain}'
    try:
        code = await _fetch_tls_check(url, verify=True)
    except Exception as err:
        if not _looks_like_tls_failure(err):
            code = 'unreachable'
        else:
            # Look behind the bad certificate: Traefik serves its default one both for "no
            # route" and for "route exists, certificate not issued yet", and only the page
            # behind it tells the two apart.
            try:
                code = await _fetch_tls_check(url, verify=False)
            except Exception:
                code = 'cert_invalid'
    return code == 'ok', _probe_reason(code, hostinger), code


def _bad_request(vi: str, en: str) -> JSONResponse:
    return JSONResponse({'ok': False, 'error': localefmt.chu(vi, en)}, status_code=400)


async def _resolve(domain: str):
    try:
        return await asyncio.to_thread(socket.gethostbyname, domain)
    except Exception:
        return None


def _make_router() -> APIRouter:
    router = APIRouter()

    @router.get('/tls-check')
    async def tls_check(domain: str = ''):
        """The gate for Caddy On-Demand TLS: 200 only when the hostname is the domain the admin
        saved, so someone pointing random DNS at this IP cannot make the server request
        certificates without end (and burn the Let's Encrypt rate limit)."""
        expected = _norm_domain((cfgmod.read_settings().get('domain', {}) or {}).get('custom', ''))
        asked = _norm_domain(domain)
        if expected and asked == expected:
            return JSONResponse({'ok': True})
        return JSONResponse({'ok': False}, status_code=403)

    @router.get('/domain/whoami')
    async def domain_whoami():
        """Public: lets /domain/auto tell this NAOSO apart from anything else on a candidate link."""
        return JSONResponse({'id': _WHOAMI})

    @router.get('/domain/auto')
    async def domain_auto(request: Request):
        """Public: the https link a browser that opened NAOSO by IP should move to, or "".

        On install a Hostinger VPS link is prepared so the customer can open it right away.
        hPanel's Open reaches http://<ip>:7777; the page asks here and moves to
        https://naota.srv<id>.hstgr.cloud (served by the gateway, or by Traefik with DOMAIN_NAME)
        once that link answers as THIS NAOSO over a valid certificate. Hostinger stacks only,
        cached a few minutes.
        """
        if _domain_deploy_target(request) != 'hostinger':
            return {'url': ''}
        return {'url': await _auto_link()}

    @router.post('/domain')
    async def domain_set(domain: str = Form('')):
        cleaned = _norm_domain(domain)
        if cleaned and not _DOMAIN_RE.match(cleaned):
            return _bad_request(
                'Tên miền không hợp lệ (vd: naota.tencuaban.com)',
                'Invalid domain (e.g. naota.yourdomain.com)',
            )
        settings = cfgmod.read_settings()
        settings.setdefault('domain', {})['custom'] = cleaned
        cfgmod.write_settings(settings)
        return {'ok': True, 'domain': cleaned}

    @router.get('/domain/status')
    async def domain_status(request: Request):
        saved = cfgmod.read_settings().get('domain', {}) or {}
        custom = _norm_domain(saved.get('custom', ''))
        ssl_enabled = bool(saved.get('ssl_enabled', False))
        # Both lookups block (DNS, HTTPS), and every dashboard load asks this route: use threads.
        server_ip = await asyncio.to_thread(_detect_public_ip)
        dns_ip = await _resolve(custom) if custom else None
        dns_ok = bool(server_ip) and dns_ip == server_ip
        on_domain = bool(custom) and _request_host(request) == custom
        secure_now = _req_is_secure(request)
        target = _domain_deploy_target(request)
        hostinger = target == 'hostinger'

        # Opening the domain itself over HTTPS proves it works; otherwise probe it.
        ssl_active, ssl_reason, ssl_code = False, _no_domain_text(), ''
        if custom and on_domain and secure_now:
            ssl_active, ssl_code = True, 'ok'
            ssl_reason = localefmt.chu('Bạn đang mở qua HTTPS', 'You are browsing over HTTPS')
        elif custom:
            ssl_active, ssl_reason, ssl_code = await _probe_https(custom, hostinger=hostinger)

        route_domain = _norm_domain(os.getenv('DOMAIN_NAME', ''))
        # With no domain yet, offer the free Hostinger name for this VPS (reverse DNS can be slow).
        suggested, gateway, auto_url = '', {}, ''
        if not custom and route_domain in ('', 'localhost'):
            suggested = await asyncio.to_thread(hostinger_suggestion, server_ip)
            if hostinger:
                # What the gateway is doing and whether its link works yet, so Settings can
                # name the step that is stuck.
                gateway = read_gateway_status()
                auto_url = await _auto_link()

        # Working HTTPS beats the env: owners without an Environment box edit the Host(...) line
        # in the YAML directly (as the compose comment says), so DOMAIN_NAME stays "localhost".
        needs_redeploy = hostinger and bool(custom) and custom != route_domain and not ssl_active
        return {
            'domain': custom,
            'server_ip': server_ip,
            'dns_ip': dns_ip,
            'suggested_domain': suggested,
            'gateway': gateway,
            'auto_url': auto_url,
            'dns_ok': dns_ok,
            'on_domain': on_domain,
            'secure_now': secure_now,
            'deploy_mode': _DEPS.deploy_mode(),
            'ssl_enabled': ssl_enabled,
            'ssl_active': ssl_active,
            'ssl_reason': ssl_reason,
            'ssl_code': ssl_code,
            'deployment_target': target,
            'route_domain': route_domain,
            'ui_can_enable_ssl': not hostinger,
            'requires_redeploy': needs_redeploy,
        }

    @router.post('/domain/ssl')
    async def domain_ssl(request: Request, enabled: str = Form('1')):
        """Turn SSL for the domain on or off.

        Turning it on saves the intent and probes HTTPS right away (which makes Caddy issue the
        certificate), then returns the real state, plus the command to run when the Docker
        install still lacks the HTTPS compose file.
        """
        turn_on = str(enabled).strip().lower() in _TRUTHY
        settings = cfgmod.read_settings()
        section = settings.setdefault('domain', {})
        custom = _norm_domain(section.get('custom', ''))
        if turn_on and not custom:
            return _bad_request(
                'Hãy nhập và lưu tên miền trước khi bật SSL.',
                'Enter and save a domain before turning on SSL.',
            )
        if turn_on and _domain_deploy_target(request) == 'hostinger':
            message = localefmt.chu(
                'Hostinger quản lý HTTPS bằng Traefik. Hãy đặt DOMAIN_NAME trong Docker Manager '
                'rồi Redeploy; NAOSO không thể sửa route của hPanel từ bên trong container.',
                'Hostinger manages HTTPS with Traefik. Set DOMAIN_NAME in Docker Manager and '
                'Redeploy; NAOSO cannot change hPanel routes from inside the container.',
            )
            refusal = {
                'ok': False,
                'error': message,
                'hostinger': True,
                'domain': custom,
                'docs': 'https://github.com/vuongtex/naota/blob/main/docs/15-thuong-hieu-ten-mien.md',
            }
            return JSONResponse(refusal, status_code=409)
        section['ssl_enabled'] = turn_on
        cfgmod.write_settings(settings)
        if not turn_on:
            reason = localefmt.chu('Đã tắt SSL', 'SSL turned off')
            return {'ok': True, 'enabled': False, 'ssl_active': False, 'ssl_reason': reason}
        active, reason, code = await _probe_https(custom)
        result = {
            'ok': True,
            'enabled': True,
            'ssl_active': active,
            'ssl_reason': reason,
            'ssl_code': code,
        }
        if not active and _DEPS.deploy_mode() == 'docker':
            result['hint_cmd'] = (
                'docker compose -f docker-compose.yml -f docker-compose.https.yml up -d'
            )
        return result

    return router


def register(app, deps: DomainDeps):
    """Attach the router. main.py calls this exactly where the old inline routes stood."""
    global _DEPS
    _DEPS = deps
    router = _make_router()
    app.include_router(router)
    return router
