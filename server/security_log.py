"""The owner account's security log: every sign-in, where it came from, and every account change.

Why it exists: on one VPS Naota somebody changed the username, password and 2FA by editing
settings.json on the server, and nothing could say when or from where. Container logs vanish on
each update, and the one log Naota had (auth_audit.jsonl) only covered API token probes.

How it works:
- Each event is one JSON line in STATE_DIR/security_log.jsonl. On Docker/Hostinger STATE_DIR is a
  volume, so the log outlives updates and redeploys. Past MAX_BYTES the file moves to
  security_log.1.jsonl; only that one older file is kept.
- Secrets are never written: no password, token, session id or 2FA code.
- "alert" events are also queued for the owner (Telegram, the bell, web push); main.py drains them.
- A sign-in from an unseen network (IPv4 /24, IPv6 /64) is flagged, so a stranger's login shows.

config imports this module, so the state folder is looked up from config only when needed; a
top-level import would be circular."""

import ipaddress
import json
import os
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

MAX_BYTES = 1_000_000
LOG_NAME = 'security_log.jsonl'
OLD_NAME = 'security_log.1.jsonl'
NETWORKS_NAME = '.login_networks.json'
MAX_NETWORKS = 200

# Field name -> longest value kept, in the order fields are written.
_FIELD_LIMITS = (
    ('event', 40),
    ('level', None),
    ('ip', 64),
    ('ua', 200),
    ('user', 80),
    ('detail', 300),
    ('source', 40),
)
_ALERT_BACKLOG = 50

# Level of each event:
#   alert - the owner hears about it at once;
#   warn  - drawn in red in the list;
#   info  - kept as a plain record.
_BY_LEVEL = {
    'alert': (
        'login_new_network',
        'login_recovery_code',
        'setup',
        'username_changed',
        'password_changed',
        '2fa_enabled',
        '2fa_disabled',
        '2fa_recovery_regenerated',
        'token_created',
        'login_disabled',
        'env_account_created',
        'env_account_reset',
        'env_2fa_reset',
        'auth_changed_outside',
        # An account creation attempted after the owner's password disappeared
        # (main.auth_setup), and a save refused because it would have dropped that password
        # (config.write_settings).
        'setup_blocked',
        'account_clear_blocked',
        # Following that takeover the owner found GitHub signed out with no trace of who did
        # it (github_repos._log_conn_change).
        'github_connected',
        'github_changed',
        'github_disconnected',
    ),
    'warn': ('login_fail', 'login_2fa_fail', 'login_locked', 'agent_secret_blocked'),
    'info': ('login_ok', 'logout', 'token_revoked', 'sessions_revoked'),
}
EVENTS: dict[str, str] = {name: level for level, names in _BY_LEVEL.items() for name in names}

_LOCK = threading.Lock()
_ALERTS: list[dict] = []


def state_dir() -> Path:
    try:
        import config

        folder = config.STATE_DIR
    except Exception:  # noqa: BLE001 - a broken config import must not block a security record
        folder = os.getenv('NAOTA_STATE_DIR', str(Path(__file__).parent))
    return Path(folder)


def _log_file() -> Path:
    return state_dir() / LOG_NAME


def _clip(value, limit: int) -> str:
    flat = str(value or '').replace('\n', ' ').replace('\r', ' ')
    return flat[:limit]


def level_of(event: str) -> str:
    return EVENTS.get(event, 'info')


def _rotate_if_big(path: Path) -> None:
    with suppress(FileNotFoundError):
        too_big = path.stat().st_size > MAX_BYTES
        if too_big:
            os.replace(path, path.parent / OLD_NAME)


def _append_line(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_if_big(path)
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    with suppress(OSError):
        os.chmod(path, 0o600)


def record(
    event: str,
    *,
    ip: str = '',
    ua: str = '',
    user: str = '',
    detail: str = '',
    source: str = '',
    alert: bool | None = None,
) -> dict:
    """Add one event to the log. It never raises: a full disk must not turn a sign-in into an
    error page."""
    given = {'event': event, 'ip': ip, 'ua': ua, 'user': user, 'detail': detail, 'source': source}
    entry = {'ts': round(time.time(), 3)}
    for field, limit in _FIELD_LIMITS:
        value = level_of(event) if limit is None else _clip(given[field], limit)
        if value not in ('', None):
            entry[field] = value
    path = _log_file()
    with _LOCK:
        try:
            _append_line(path, entry)
        except Exception as problem:  # noqa: BLE001 - logging must never fail the caller
            kind = type(problem).__name__
            print(f'[security_log] cannot write {event}: {kind}: {problem}', file=sys.stderr)
        tell_owner = entry['level'] == 'alert' if alert is None else alert
        if tell_owner:
            _ALERTS.append(entry)
            del _ALERTS[:-_ALERT_BACKLOG]
    return entry


def _entries_newest_first(file: Path):
    text = ''
    with suppress(OSError):
        text = file.read_text(encoding='utf-8')
    for line in reversed(text.splitlines()):
        with suppress(ValueError):
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                yield parsed


def recent(limit: int = 100, events: set | None = None) -> list[dict]:
    """Newest event first, reading the live file and then the rotated one."""
    found: list[dict] = []
    folder = state_dir()
    for file in (folder / LOG_NAME, folder / OLD_NAME):
        for entry in _entries_newest_first(file):
            if not events or entry.get('event') in events:
                found.append(entry)
                if len(found) >= limit:
                    return found
    return found


def drain_alerts() -> list[dict]:
    with _LOCK:
        taken = _ALERTS[:]
        _ALERTS.clear()
    return taken


# ---- Working out where a request came from ----
# What happened (2026-11-22): on a VPS behind Cloudflare and Traefik a stranger created an
# account, and the log only showed a Cloudflare edge address (172.71.219.14). The old code read
# the LAST X-Forwarded-For entry, which behind Cloudflare is always the edge, never the visitor;
# the sign-in lockout was also counted per edge, so a single stranger locked the owner out.
# Today's rule: begin with the address that actually connected, and walk left through
# X-Forwarded-For only while the current hop is one we trust to have written the entry (a proxy
# on this machine or the private network). The first hop that is neither a local proxy nor
# Cloudflare is the visitor. A Cloudflare hop reports the visitor in CF-Connecting-IP, a header
# only Cloudflare can set; on any other hop that header is just what the visitor claims, and it
# is ignored.

# Cloudflare edge ranges as published at https://www.cloudflare.com/ips/ (checked 2026-11-22).
# They seldom change. An edge missing here gets logged as itself, the old behaviour, and never
# as an address the visitor chose.
_CLOUDFLARE_V4 = (
    '173.245.48.0/20',
    '103.21.244.0/22',
    '103.22.200.0/22',
    '103.31.4.0/22',
    '141.101.64.0/18',
    '108.162.192.0/18',
    '190.93.240.0/20',
    '188.114.96.0/20',
    '197.234.240.0/22',
    '198.41.128.0/17',
    '162.158.0.0/15',
    '104.16.0.0/13',
    '104.24.0.0/14',
    '172.64.0.0/13',
    '131.0.72.0/22',
)
_CLOUDFLARE_V6 = (
    '2400:cb00::/32',
    '2606:4700::/32',
    '2803:f800::/32',
    '2405:b500::/32',
    '2405:8100::/32',
    '2a06:98c0::/29',
    '2c0f:f248::/32',
)
CLOUDFLARE_NETS = tuple(map(ipaddress.ip_network, _CLOUDFLARE_V4 + _CLOUDFLARE_V6))

# Addresses a reverse proxy on this machine connects from: loopback, the private ranges (Docker,
# LAN) and IPv6 ULA. Listed by hand rather than using `is_private`, which also covers the
# documentation ranges and would end up trusting a visitor coming from one of them.
_PROXY_RANGES = (
    '127.0.0.0/8',
    '10.0.0.0/8',
    '172.16.0.0/12',
    '192.168.0.0/16',
    '::1/128',
    'fc00::/7',
)
PROXY_NETS = tuple(map(ipaddress.ip_network, _PROXY_RANGES))


def _parse(value):
    """ipaddress.ip_address of the trimmed text, or None when it is not an address."""
    parsed = None
    with suppress(ValueError):
        parsed = ipaddress.ip_address(str(value or '').strip())
    return parsed


def _addr(value):
    """An ip_address with IPv4-mapped IPv6 unwrapped, or None when `value` is not an address."""
    parsed = _parse(value)
    if parsed is None:
        return parsed
    mapped = parsed.ipv4_mapped if parsed.version == 6 else None
    return parsed if mapped is None else mapped


def _in(address, networks) -> bool:
    return any(address in net for net in networks if net.version == address.version)


def _relay(a) -> bool:
    """True for a hop that only forwards traffic: a local proxy or a Cloudflare edge."""
    return _in(a, PROXY_NETS) or _in(a, CLOUDFLARE_NETS)


def is_cloudflare(value: str) -> bool:
    parsed = _addr(value)
    return False if parsed is None else _in(parsed, CLOUDFLARE_NETS)


def _forwarded_hops(headers) -> list:
    chain = headers.get('x-forwarded-for', '') or ''
    hops = [part.strip() for part in chain.split(',') if part.strip()]
    if hops:
        return hops
    real = headers.get('x-real-ip')
    return [real] if real else []


def client_ip(request) -> str:
    """The visitor's address, as far as trusted hops can vouch for it. A request coming straight
    from a public address cannot choose its own; behind Cloudflare it is CF-Connecting-IP; behind
    a local proxy it is the entry that proxy added."""
    peer = getattr(request, 'client', None)
    host = request.client.host if peer else ''
    current = _addr(host)
    if current is None:
        return host
    if not _relay(current):
        return str(current)
    sent = request.headers
    for entry in reversed(_forwarded_hops(sent)):
        if _in(current, CLOUDFLARE_NETS):
            break
        hop = _addr(entry)
        if hop is None:
            # Not an address at all: nobody vouches past the last good hop.
            break
        current = hop
        if not _relay(hop):
            return str(hop)
    if current.is_loopback or _in(current, CLOUDFLARE_NETS):
        # Either a Cloudflare hop, or cloudflared on this machine that sent no X-Forwarded-For.
        named = _addr(sent.get('cf-connecting-ip', ''))
        if named is not None:
            return str(named)
    return str(current)


def request_meta(request) -> tuple[str, str]:
    """(ip, user agent) of a request, used by the log and by the session list."""
    agent = ''
    with suppress(Exception):
        agent = request.headers.get('user-agent', '') or ''
    return client_ip(request), _clip(agent, 200)


def network_of(ip: str) -> str:
    """The IPv4 /24 or IPv6 /64 around `ip`; a phone hopping between cell towers mostly stays in
    one of those."""
    parsed = _parse(ip)
    if parsed is None:
        return ''
    if parsed.version == 6 and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    prefix = 24 if parsed.version == 4 else 64
    return str(ipaddress.ip_network(f'{parsed}/{prefix}', strict=False))


def _networks_file() -> Path:
    return state_dir() / NETWORKS_NAME


def _load_networks() -> dict[str, float]:
    seen = {}
    with suppress(Exception):
        stored = json.loads(_networks_file().read_text(encoding='utf-8'))
        if isinstance(stored, dict):
            seen = {str(net): float(when) for net, when in stored.items()}
    return seen


def _is_loopback(ip: str) -> bool | None:
    """True or False for a parseable address, None when it does not parse."""
    parsed = _parse(ip)
    return None if parsed is None else parsed.is_loopback


def note_login_network(ip: str) -> bool:
    """Remember the network of a successful sign-in. Returns True only when that network is new
    AND some earlier one was already known, since a machine's very first sign-in is not news.
    Loopback (the owner sitting at the machine) never counts as news."""
    network = network_of(ip)
    if not network or _is_loopback(ip) is not False:
        return False
    with _LOCK:
        seen = _load_networks()
        fresh = bool(seen) and network not in seen
        seen[network] = time.time()
        if len(seen) > MAX_NETWORKS:
            newest = sorted(seen.items(), key=lambda pair: pair[1])[-MAX_NETWORKS:]
            seen = dict(newest)
        with suppress(OSError):
            _networks_file().write_text(json.dumps(seen), encoding='utf-8')
    return fresh


def forget_networks() -> None:
    """After a takeover the attacker's network counts as known; clearing the list makes every
    following sign-in news again."""
    with suppress(OSError):
        _networks_file().unlink()
