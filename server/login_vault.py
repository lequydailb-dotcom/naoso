"""Sign-in store ("Kho đăng nhập"): website cookies of the owner, encrypted, reusable by Naota.

How a sign-in gets here: the owner logs into a site in their own browser, exports that site's
cookies and pastes the export on the page. Accepted formats are a Cookie-Editor JSON export, a
Playwright storage state (cookies plus localStorage), a Netscape cookies.txt file, and a plain
`Cookie:` request header. The Browser page can also save the cookies it holds directly.

What Naota does with a sign-in:
- fetches pages behind it for any engine (`naota_login` op=fetch);
- re-checks a page behind it on a schedule (web_watch with `login_id`);
- since 2026-11-21, loads it into the browser driven by the Playwright connection so Naota can
  click and fill forms while signed in (`naota_login` op=browser, browser_login.py). Only
  sign-ins whose "act" switch is on are loaded there.

Guarantees:
- Cookie values never leave this module towards a model. Tools hand back page text and the
  sign-in's name only. (Once placed in the browser, a session is as visible to the model driving
  that browser as to a person sitting in front of it; the Cookies page warns about that.)
- At rest everything is encrypted with `secrets_store.encrypt_required`. If encryption is not
  available, saving is refused rather than writing cookies in plain text.
- A cookie is only attached to hosts it belongs to: domain, path, secure flag and expiry are
  checked again on every redirect hop, so a redirect to another site never carries it along.
- The page and its routes require a real dashboard session; API tokens are turned away.

A store of pasted cookies was preferred to a built-in browser; a built-in browser for signing in
from a VPS could come later and would save into this same store.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

import localefmt

MAX_INPUT = 400_000  # longest paste accepted, in characters
MAX_COOKIES = 600
MAX_NAME = 80

_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')
_DOMAIN_CHARS = re.compile(r'[a-z0-9.-]+')
_HEADER_PREFIX = re.compile(r'^\s*cookie\s*:\s*', re.I)
_HTTPONLY_PREFIX = '#HttpOnly_'

# Export formats spell SameSite in several ways; map each to what a browser understands.
_SAME_SITE_NAMES = {
    '': 'Lax',
    'lax': 'Lax',
    'unspecified': 'Lax',
    'strict': 'Strict',
    'none': 'None',
    'no_restriction': 'None',
}

# When one whole path segment (extension removed) is one of these, the site bounced us to its
# login screen. Whole segments only, so an article slug that merely contains "login" is fine.
_LOGIN_PATH_PARTS = frozenset(
    (
        'login log-in log_in signin sign-in sign_in dang-nhap dangnhap checkpoint '
        'servicelogin authenticate'
    ).split()
)
_LOGIN_TITLE = re.compile(r'\b(log ?in|sign ?in)\b|đăng nhập|dang nhap', re.I)


class VaultError(Exception):
    """An error whose text is already written for the owner to read."""


def _bilingual(vietnamese: str, english: str) -> str:
    return localefmt.chu(vietnamese, english)


# ---------------------------------------------------------------------------------------------
# Reading pasted cookies (no server needed, unit tested directly)
# ---------------------------------------------------------------------------------------------


def _hostname(site_hint: str) -> str:
    """Host part of what the owner typed as the website ("shopee.vn", "https://x.y/z")."""
    hint = str(site_hint or '').strip()
    url = hint if '://' in hint else f'https://{hint}'
    return (urlparse(url).hostname or '').lower() if hint else ''


def _normalise_domain(raw_domain: str, host_only: bool | None) -> str:
    """Lowercase domain with the leading dot set as the cookie needs it; '' when unusable.

    host_only None keeps whatever the export said; True drops the dot (exact host only), False
    adds it (host and all its subdomains)."""
    written = str(raw_domain or '').strip().lower()
    bare = written.lstrip('.')
    # An empty or dotless name is no cookie domain; neither is one with stray characters.
    if '.' not in bare or not _DOMAIN_CHARS.fullmatch(bare):
        return ''
    wants_dot = written.startswith('.') if host_only is None else not host_only
    return '.' + bare if wants_dot else bare


def _expiry_seconds(expires) -> float:
    """Epoch seconds from an export's expiry field; -1.0 for a session cookie or junk."""
    if expires in (None, '', 0, '0'):
        return -1.0
    try:
        stamp = float(expires)
    except (TypeError, ValueError):
        return -1.0
    # Some exports count in milliseconds.
    return stamp / 1000.0 if stamp > 1e11 else stamp


def _cookie(
    name,
    value,
    domain,
    path='/',
    expires=-1,
    http_only=False,
    secure=False,
    same_site='Lax',
    host_only=None,
) -> dict | None:
    """One cookie in the Playwright shape the store keeps, or None when it must be rejected.

    Rejected: an empty name, control characters (header injection), ';' or '=' in the name, and
    a domain that is not a plain dotted hostname."""
    cookie_name = str(name or '')
    cookie_value = '' if value is None else str(value)
    if not cookie_name or ';' in cookie_name or '=' in cookie_name:
        return None
    if _CONTROL_CHARS.search(cookie_name) or _CONTROL_CHARS.search(cookie_value):
        return None
    cookie_domain = _normalise_domain(domain, host_only)
    if not cookie_domain:
        return None
    cookie_path = str(path or '/')
    if cookie_path[:1] != '/':
        cookie_path = '/'
    expiry = _expiry_seconds(expires)
    same_site_key = str(same_site or '').strip().lower()
    return {
        'name': cookie_name,
        'value': cookie_value,
        'domain': cookie_domain,
        'path': cookie_path,
        'expires': expiry if expiry > 0 else -1,
        'httpOnly': bool(http_only),
        'secure': bool(secure),
        'sameSite': _SAME_SITE_NAMES.get(same_site_key, 'Lax'),
    }


def _cookies_from_json(entries: list) -> list:
    """Cookie-Editor export rows, or the `cookies` array of a Playwright storage state."""
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        expiry = entry.get('expirationDate', entry.get('expires', entry.get('expiry')))
        if entry.get('session') is True:
            expiry = -1
        host_only = entry.get('hostOnly')
        cookie = _cookie(
            entry.get('name'),
            entry.get('value'),
            entry.get('domain'),
            entry.get('path') or '/',
            expiry,
            entry.get('httpOnly'),
            entry.get('secure'),
            entry.get('sameSite'),
            host_only if isinstance(host_only, bool) else None,
        )
        if cookie:
            found.append(cookie)
    return found


def _cookies_from_netscape(text: str) -> list:
    """cookies.txt: seven tab separated columns; '#HttpOnly_' marks an httpOnly row."""
    found = []
    for raw_line in text.splitlines():
        line = raw_line.strip('\r\n')
        http_only = line.startswith(_HTTPONLY_PREFIX)
        if http_only:
            line = line[len(_HTTPONLY_PREFIX) :]
        if not line or line.startswith('#'):
            continue
        columns = line.split('\t')
        if len(columns) < 7:
            continue
        domain, include_subdomains, path, secure_flag, expiry, name, value = columns[:7]
        cookie = _cookie(
            name,
            value,
            domain,
            path,
            expiry,
            http_only,
            secure_flag.upper() == 'TRUE',
            'Lax',
            host_only=include_subdomains.upper() != 'TRUE',
        )
        if cookie:
            found.append(cookie)
    return found


def _cookies_from_header(text: str, host: str) -> list:
    """A bare `name=value; name2=value2` header, scoped to the given site and its subdomains."""
    pairs = _HEADER_PREFIX.sub('', text.strip())
    site_domain = '.' + (host[4:] if host.startswith('www.') else host)
    found = []
    for chunk in pairs.split(';'):
        name, sep, value = chunk.partition('=')
        if not sep:
            continue
        cookie = _cookie(name.strip(), value.strip(), site_domain, '/', -1, False, True, 'Lax')
        if cookie:
            found.append(cookie)
    return found


def _local_storage_origins(origins: list) -> list:
    """The `origins` part of a Playwright storage state: localStorage per http(s) origin."""
    kept = []
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        if not str(origin.get('origin', '')).startswith(('https://', 'http://')):
            continue
        items = []
        for item in origin.get('localStorage') or []:
            if isinstance(item, dict) and item.get('name'):
                items.append(
                    {'name': str(item.get('name', '')), 'value': str(item.get('value', ''))}
                )
        if items:
            kept.append({'origin': str(origin['origin']), 'localStorage': items[:500]})
    return kept


def _read_json_paste(text: str) -> tuple[list, list]:
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise VaultError(
            _bilingual(
                'Đoạn JSON bị lỗi, hãy xuất lại cookie rồi dán nguyên văn',
                'The JSON is broken; export the cookies again and paste them as is',
            )
        ) from exc
    if isinstance(parsed, list):
        return _cookies_from_json(parsed), []
    if not isinstance(parsed, dict):
        return [], []
    jar = _cookies_from_json(parsed.get('cookies') or [])
    return jar, _local_storage_origins(parsed.get('origins') or [])


def _last_one_wins(cookies) -> list:
    """Drop repeats of the same (name, domain, path); like a browser, the later copy is kept,
    in the position where that cookie first appeared."""
    by_key = {}
    for cookie in cookies:
        by_key[(cookie['name'], cookie['domain'], cookie['path'])] = cookie
    return list(by_key.values())


def parse_cookies(text: str, site: str = '') -> tuple[list, list]:
    """Read a paste into (cookies shaped for Playwright, localStorage origins).

    Raises VaultError with a message for the owner when nothing usable is in it."""
    pasted = str(text or '').strip()
    if not pasted:
        raise VaultError(_bilingual('Chưa dán cookie nào', 'Nothing pasted yet'))
    if len(pasted) > MAX_INPUT:
        raise VaultError(_bilingual('Đoạn dán quá dài', 'The pasted text is too long'))
    origins = []
    if pasted[0] in '[{':
        cookies, origins = _read_json_paste(pasted)
    elif '\t' in pasted:
        cookies = _cookies_from_netscape(pasted)
    else:
        host = _hostname(site)
        if not host:
            raise VaultError(
                _bilingual(
                    "Dán dạng 'tên=giá trị; ...' thì cần ghi thêm trang web (ví dụ shopee.vn)",
                    "For a 'name=value; ...' header, also fill in the website (e.g. shopee.vn)",
                )
            )
        cookies = _cookies_from_header(pasted, host)
    if not cookies:
        raise VaultError(
            _bilingual(
                'Không đọc được cookie nào. Hãy xuất bằng Cookie-Editor (Export, JSON) rồi dán vào.',
                'No cookie could be read. Export with Cookie-Editor (Export, JSON) and paste it.',
            )
        )
    total = len(cookies)
    if total > MAX_COOKIES:
        raise VaultError(
            _bilingual(
                f'Quá nhiều cookie ({total}). Chỉ xuất cookie của một trang.',
                f'Too many cookies ({total}). Export the cookies of one site only.',
            )
        )
    return _last_one_wins(cookies), origins


def domains_of(cookies: list[dict]) -> list[str]:
    return sorted({cookie['domain'].lstrip('.') for cookie in cookies})


def last_expiry(cookies: list[dict]) -> float:
    """Expiry of the longest lived cookie (0 when all are session cookies). After that moment the
    sign-in cannot still be valid."""
    expiries = [cookie['expires'] for cookie in cookies if cookie.get('expires', -1) > 0]
    return max(expiries, default=0.0)


def _domain_fits(cookie_domain: str, host: str) -> bool:
    if not cookie_domain.startswith('.'):
        return host == cookie_domain
    parent = cookie_domain[1:]
    return host == parent or host.endswith('.' + parent)


def _path_fits(cookie_path: str, request_path: str) -> bool:
    if cookie_path == '/' or request_path == cookie_path:
        return True
    return request_path.startswith(cookie_path.rstrip('/') + '/')


def cookie_header(cookies: list[dict], url: str, now: float | None = None) -> str:
    """Cookie header a browser would send to `url` under RFC 6265 domain, path, secure and
    expiry rules; '' when nothing applies."""
    parsed = urlparse(str(url or ''))
    host = (parsed.hostname or '').lower()
    if host == '':
        return ''
    request_path = parsed.path or '/'
    over_https = parsed.scheme == 'https'
    clock = time.time() if now is None else now

    def applies(cookie):
        if not _domain_fits(cookie['domain'], host):
            return False
        if not _path_fits(cookie.get('path') or '/', request_path):
            return False
        if cookie.get('secure') and not over_https:
            return False
        expiry = cookie.get('expires', -1)
        return not (expiry > 0 and cookie['expires'] <= clock)

    chosen = [cookie for cookie in cookies if applies(cookie)]
    # Longer (more specific) paths first, as browsers order them.
    chosen.sort(key=lambda cookie: len(cookie.get('path') or '/'), reverse=True)
    return '; '.join(f'{cookie["name"]}={cookie["value"]}' for cookie in chosen)


def matches(cookies: list[dict], url: str) -> bool:
    return cookie_header(cookies, url) != ''


# Labels that form a public suffix together with a two letter country code (shop.com.vn,
# bbc.co.uk, x.or.jp). Good enough for site_of() without shipping the public suffix list.
_SECOND_LEVEL = frozenset(
    'com net org edu gov co ac or ne go info biz mil int name pro health'.split()
)


def site_of(host: str) -> str:
    """Registrable site of a host, the unit a sign-in belongs to: banhang.shopee.vn -> shopee.vn,
    abc.com.vn stays, x.y.co.uk -> y.co.uk. localhost and IP addresses are returned unchanged."""
    name = str(host or '').strip().lower().strip('.')
    if name.startswith('[') or ':' in name:
        return name
    if not name or name == 'localhost' or re.fullmatch(r'[\d.]+', name):
        return name
    labels = name.split('.')
    if len(labels) <= 2:
        return name
    keep = 3 if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 2
    return '.'.join(labels[-keep:])


def sites_of(cookies: list[dict]) -> list[str]:
    return sorted({site_of(cookie['domain']) for cookie in cookies if cookie.get('domain')})


def from_browser(cookies: list[dict], now: float | None = None) -> list[dict]:
    """Chromium cookies (CDP Storage.getCookies) -> the shape stored here.

    Extra CDP fields (size, priority, sourceScheme, sourcePort) are not kept. Partitioned (CHIPS)
    cookies are skipped: without their partition they would turn into ordinary cookies of the
    embedded site and could mask the real sign-in cookie of the same name. Expired ones are
    skipped too."""
    clock = time.time() if now is None else now
    converted = []
    for raw in cookies or ():
        if not isinstance(raw, dict) or raw.get('partitionKey'):
            continue
        expiry = -1 if raw.get('session') else raw.get('expires', -1)
        try:
            if 0 < float(expiry) <= clock:
                continue
        except (TypeError, ValueError):
            expiry = -1
        cookie = _cookie(
            raw.get('name'),
            raw.get('value'),
            raw.get('domain'),
            raw.get('path') or '/',
            expiry,
            raw.get('httpOnly'),
            raw.get('secure'),
            raw.get('sameSite') or 'Lax',
        )
        if cookie:
            converted.append(cookie)
    return _last_one_wins(converted)


def to_browser(cookies: list[dict]) -> list[dict]:
    """Stored cookies -> CDP Network.CookieParam list for Storage.setCookies.

    A host-only cookie (domain without a leading dot) is given by `url`, because passing
    `domain` would make Chromium widen it to every subdomain."""
    params = []
    for cookie in cookies or ():
        domain = str(cookie.get('domain') or '')
        if not (domain and cookie.get('name')):
            continue
        secure = bool(cookie.get('secure'))
        same_site = cookie.get('sameSite') or 'Lax'
        if same_site == 'None' and not secure:
            # Chromium refuses SameSite=None on a cookie that is not Secure.
            same_site = 'Lax'
        path = cookie.get('path') or '/'
        param = {
            'name': cookie['name'],
            'value': cookie.get('value', ''),
            'path': path,
            'secure': secure,
            'httpOnly': bool(cookie.get('httpOnly')),
            'sameSite': same_site,
        }
        if domain.startswith('.'):
            param['domain'] = domain
        else:
            param['url'] = f'https://{domain}{path}'
        if (cookie.get('expires') or -1) > 0:
            param['expires'] = float(cookie['expires'])
        params.append(param)
    return params


def looks_signed_out(final_url: str, title: str = '', status: int = 0) -> bool:
    """Outside guess that the session is gone: HTTP 401/403, a login address, or a short page
    title saying "log in" (short, so an article about logging in does not count)."""
    if status in (401, 403):
        return True
    path = (urlparse(str(final_url or '')).path or '').lower()
    if any(part.rsplit('.', 1)[0] in _LOGIN_PATH_PARTS for part in path.split('/')):
        return True
    heading = str(title or '').strip()
    if not heading or len(heading) > 40:
        return False
    return _LOGIN_TITLE.search(heading) is not None


# ---------------------------------------------------------------------------------------------
# SQLite store
# ---------------------------------------------------------------------------------------------
# (column, declaration, added after the first release). Columns added later are appended with
# ALTER TABLE so databases created by earlier versions gain them in place.
#  - allow_act: Naota may click and fill forms with this sign-in. Rows saved back when the page
#    promised "read only" stay 0 until the owner turns it on.
#  - browser_at: when this sign-in was last loaded into the browser; 0 means it is not there,
#    its cookies changed since, or another account of the same site replaced it.
_SCHEMA = (
    ('id', 'TEXT PRIMARY KEY', False),
    ('name', 'TEXT NOT NULL', False),
    ('domains', "TEXT NOT NULL DEFAULT '[]'", False),
    ('cookies_enc', 'TEXT NOT NULL', False),
    ('origins_enc', "TEXT NOT NULL DEFAULT ''", False),
    ('count', 'INTEGER NOT NULL DEFAULT 0', False),
    ('allow_ai', 'INTEGER NOT NULL DEFAULT 1', False),
    ('test_url', "TEXT NOT NULL DEFAULT ''", False),
    ('status', "TEXT NOT NULL DEFAULT 'unknown'", False),
    ('status_note', "TEXT NOT NULL DEFAULT ''", False),
    ('checked_at', 'REAL NOT NULL DEFAULT 0', False),
    ('used_at', 'REAL NOT NULL DEFAULT 0', False),
    ('uses', 'INTEGER NOT NULL DEFAULT 0', False),
    ('expires_at', 'REAL NOT NULL DEFAULT 0', False),
    ('created_at', 'REAL NOT NULL', False),
    ('updated_at', 'REAL NOT NULL', False),
    ('allow_act', 'INTEGER NOT NULL DEFAULT 0', True),
    ('browser_at', 'REAL NOT NULL DEFAULT 0', True),
)
_COLUMN_NAMES = tuple(column for column, _decl, _later in _SCHEMA)
# Meta key written the first time the browser holds a sign-in (mcp_hub then keeps bots away).
META_BROWSER = 'browser_signed_in'
STATUSES = ('unknown', 'ok', 'signed_out', 'error')


def _create_sql() -> str:
    original = ', '.join(f'{column} {decl}' for column, decl, later in _SCHEMA if not later)
    return (
        f'CREATE TABLE IF NOT EXISTS logins ({original});'
        'CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);'
    )


def _as_dict(row) -> dict | None:
    return dict(row) if row else None


def _open_database(db_file: Path) -> sqlite3.Connection:
    """Connection shared across threads (every use holds the Store lock), WAL journal, schema
    created or brought up to date."""
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=5000')
    conn.executescript(_create_sql())
    present = {info['name'] for info in conn.execute('PRAGMA table_info(logins)')}
    for column, decl, later in _SCHEMA:
        if later and column not in present:
            conn.execute(f'ALTER TABLE logins ADD COLUMN {column} {decl}')
    conn.commit()
    return conn


class Store:
    """Thin, lock guarded access to the logins and meta tables."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._db = _open_database(self.path)
        # The file holds sign-ins: readable by the owner only, where the OS allows it.
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _one(self, sql: str, args: tuple):
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _write(self, sql: str, args) -> int:
        with self._lock:
            changed = self._db.execute(sql, args).rowcount
            self._db.commit()
        return changed

    def close(self):
        with self._lock:
            self._db.close()

    def add(self, row: dict) -> dict:
        given = [column for column in _COLUMN_NAMES if column in row]
        holes = ','.join('?' for _ in given)
        self._write(
            f'INSERT INTO logins({",".join(given)}) VALUES ({holes})',
            [row[column] for column in given],
        )
        return self.get(row['id'])

    def get(self, login_id: str) -> dict | None:
        return _as_dict(self._one('SELECT * FROM logins WHERE id=?', (str(login_id or ''),)))

    def update(self, login_id: str, **cols) -> dict | None:
        changes = {key: val for key, val in cols.items() if key != 'id' and key in _COLUMN_NAMES}
        if changes:
            assignments = ', '.join(f'{key}=?' for key in changes)
            self._write(
                f'UPDATE logins SET {assignments} WHERE id=?', [*changes.values(), login_id]
            )
        return self.get(login_id)

    def delete(self, login_id: str) -> bool:
        return bool(self._write('DELETE FROM logins WHERE id=?', (login_id,)))

    def list(self) -> list[dict]:
        with self._lock:
            found = self._db.execute('SELECT * FROM logins ORDER BY name COLLATE NOCASE').fetchall()
        return [dict(item) for item in found]

    def find_name(self, name: str) -> dict | None:
        wanted = str(name or '').strip()
        return _as_dict(self._one('SELECT * FROM logins WHERE lower(name)=lower(?)', (wanted,)))

    def meta(self, key: str) -> str:
        found = self._one('SELECT v FROM meta WHERE k=?', (key,))
        return found['v'] if found else ''

    def set_meta(self, key: str, value: str) -> None:
        self._write(
            'INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
            (key, str(value)),
        )


# ---------------------------------------------------------------------------------------------
# The feature object
# ---------------------------------------------------------------------------------------------


@dataclass
class LoginVaultDeps:
    state_dir: Callable[[], Path]
    # True only for a genuine dashboard session; API tokens get False.
    has_session: Callable[[Request], bool]
    # async (url, cookies) -> (final_url, title, text); raises web_watch.FetchError.
    fetch: Callable | None = None
    # async (domains) -> '' when the browser no longer holds those sites' cookies, else the reason.
    forget_browser: Callable | None = None


def _encrypt(payload) -> str:
    import secrets_store

    plain = json.dumps(payload, ensure_ascii=False)
    try:
        return secrets_store.encrypt_required(plain)
    except RuntimeError as exc:
        raise VaultError(
            _bilingual(
                'Máy này chưa mã hoá được dữ liệu (thiếu thư viện cryptography), nên Naota '
                'không lưu đăng nhập. Cài lại Naota hoặc chạy: pip install cryptography',
                'This machine cannot encrypt data (the cryptography library is missing), so '
                'Naota will not store sign-ins. Reinstall Naota or run: pip install cryptography',
            )
        ) from exc


def _decrypt(blob: str):
    import secrets_store

    plain = secrets_store.decrypt(blob or '')
    if not plain:
        return []
    try:
        return json.loads(plain)
    except ValueError:
        return []


def _domain_list(row: dict) -> list:
    return json.loads(row.get('domains') or '[]')


def _not_found() -> VaultError:
    return VaultError(_bilingual('Không thấy đăng nhập này', 'Sign-in not found'))


def _encrypted_cookie_columns(cookies: list) -> dict:
    """Columns that describe a sign-in's cookie set; written together whenever it changes."""
    return {
        'cookies_enc': _encrypt(cookies),
        'count': len(cookies),
        'domains': json.dumps(domains_of(cookies)),
        'expires_at': last_expiry(cookies),
    }


class LoginVault:
    def __init__(self, deps: LoginVaultDeps):
        self.deps = deps
        self.store = Store(Path(deps.state_dir()) / 'login_vault.sqlite3')
        # Cached: mcp_hub asks for every bot tool list it builds and must not hit the disk.
        self._browser_ever_used = bool(self.store.meta(META_BROWSER))
        self.router = self._build_routes()

    # ---- reading ----

    @staticmethod
    def view(row: dict) -> dict:
        """The public face of a row, for the page and the tools. Cookies are never included."""
        expires_at = float(row.get('expires_at') or 0)
        try:
            domains = json.loads(row.get('domains') or '[]')
        except ValueError:
            domains = []
        shown = {'id': row['id'], 'name': row['name'], 'domains': domains}
        shown['count'] = row.get('count') or 0
        for flag, column in (
            ('allow_ai', 'allow_ai'),
            ('allow_act', 'allow_act'),
            ('in_browser', 'browser_at'),
        ):
            shown[flag] = bool(row.get(column))
        shown['test_url'] = row.get('test_url') or ''
        shown['status'] = row.get('status') or 'unknown'
        shown['status_note'] = row.get('status_note') or ''
        for column in ('checked_at', 'used_at', 'uses'):
            shown[column] = row.get(column) or 0
        shown['expires_at'] = expires_at
        shown['expired'] = bool(expires_at and expires_at <= time.time())
        shown['created_at'] = row.get('created_at') or 0
        shown['updated_at'] = row.get('updated_at') or 0
        return shown

    def cookies(self, login_id: str) -> list[dict]:
        stored = self.store.get(login_id)
        if stored is None:
            return []
        return _decrypt(stored['cookies_enc'])

    def pick(
        self, url: str, login: str = '', only_allowed: bool = True, act: bool = False
    ) -> tuple[dict | None, list, str]:
        """(row, cookies, error) to open `url` with. `login` is an id or a name; left empty, the
        best fitting sign-in is chosen. With `act` the caller will click and fill forms, so the
        sign-in's own "act" switch has to be on as well."""
        if login:
            return self._pick_named(url, login, only_allowed, act)
        winner, winner_rank, skipped_for_act = None, None, None
        for row in self.store.list():
            if only_allowed and not row.get('allow_ai'):
                continue
            jar = _decrypt(row['cookies_enc'])
            if not matches(jar, url):
                continue
            if act and not row.get('allow_act'):
                skipped_for_act = skipped_for_act or row
                continue
            # Favour a sign-in whose last check passed, then the most recently used one.
            rank = (row.get('status') == 'ok', row.get('used_at') or 0)
            if winner is None or rank > winner_rank:
                winner, winner_rank = (row, jar), rank
        if winner:
            return winner[0], winner[1], ''
        if skipped_for_act:
            return None, [], self._read_only_text(skipped_for_act)
        host = (urlparse(str(url or '')).hostname or '').lower()
        return (
            None,
            [],
            _bilingual(
                f"Trang Cookies chưa có đăng nhập nào cho {host or 'địa chỉ này'}.",
                f"The Cookies page has no sign-in for {host or 'this address'}.",
            ),
        )

    def _pick_named(self, url: str, login: str, only_allowed: bool, act: bool):
        row = self.store.get(login) or self.store.find_name(login)
        if not row:
            return (
                None,
                [],
                _bilingual(
                    f"Không có đăng nhập nào tên '{login}' trong trang Cookies.",
                    f"No sign-in named '{login}' on the Cookies page.",
                ),
            )
        label = row['name']
        if only_allowed and not row.get('allow_ai'):
            return (
                None,
                [],
                _bilingual(
                    f"Đăng nhập '{label}' đang tắt quyền cho Naota dùng.",
                    f"The sign-in '{label}' is not allowed for Naota.",
                ),
            )
        if act and not row.get('allow_act'):
            return None, [], self._read_only_text(row)
        jar = _decrypt(row['cookies_enc'])
        if matches(jar, url):
            return row, jar, ''
        return (
            None,
            [],
            _bilingual(
                f"Đăng nhập '{label}' không dùng cho địa chỉ này.",
                f"The sign-in '{label}' does not cover this address.",
            ),
        )

    @staticmethod
    def _read_only_text(row: dict) -> str:
        label = row['name']
        return _bilingual(
            f"Đăng nhập '{label}' đang ở mức chỉ đọc. Chủ bật 'Cho bấm và điền form' ở thẻ đó "
            'trong trang Cookies thì Naota mới thao tác được.',
            f"The sign-in '{label}' is read-only. The owner turns on 'Let Naota click and fill "
            "forms' on its card on the Cookies page before Naota can act with it.",
        )

    def pick_per_site(self) -> dict:
        """{site: (row, cookies)}, one sign-in per site for the Browser page to preload
        (browser_panel.py), ranked like pick() with the update time as a last tie breaker. The
        "Let Naota use" switch does not apply: it governs the AI, while the Browser page is the
        owner browsing for themselves."""
        leaders: dict = {}
        for row in self.store.list():
            jar = _decrypt(row['cookies_enc'])
            if not jar:
                continue
            rank = (
                row.get('status') == 'ok',
                row.get('used_at') or 0,
                row.get('updated_at') or 0,
            )
            for site in sites_of(jar):
                current_leader = leaders.get(site)
                if current_leader is None or rank > current_leader[0]:
                    leaders[site] = (rank, row, jar)
        return {site: (row, jar) for site, (_rank, row, jar) in leaders.items()}

    # ---- writing ----

    @staticmethod
    def _validated_browser_jar(jar: list) -> list:
        """Same limits parse_cookies() enforces on a paste, for cookies taken from the Browser page."""
        if not jar:
            raise VaultError(
                _bilingual(
                    'Trình duyệt chưa có cookie nào của trang này. Đăng nhập trước rồi lưu.',
                    'The browser holds no cookie for this site yet. Sign in first, then save.',
                )
            )
        total = len(jar)
        if total > MAX_COOKIES:
            raise VaultError(
                _bilingual(
                    f'Quá nhiều cookie ({total}). Bỏ chọn bớt các trang khác.',
                    f'Too many cookies ({total}). Untick some of the other sites.',
                )
            )
        return jar

    def create(self, name: str, text: str, site: str = '', test_url: str = '') -> dict:
        jar, storage = parse_cookies(text, site)
        return self._insert_new(name, jar, storage, test_url)

    def create_from_cookies(self, name: str, cookies: list, test_url: str = '') -> dict:
        """Store what the owner logged into on the Browser page as a new sign-in."""
        return self._insert_new(name, self._validated_browser_jar(cookies), [], test_url)

    def _insert_new(self, wanted_name, jar: list, storage: list, check_page) -> dict:
        label = str(wanted_name or '').strip() or domains_of(jar)[0]
        label = label[:MAX_NAME]
        if self.store.find_name(label):
            raise VaultError(
                _bilingual(
                    f"Đã có đăng nhập tên '{label}'. Đặt tên khác, hoặc bấm Cập nhật ở thẻ đó.",
                    f"A sign-in named '{label}' exists. Pick another name or press Update on it.",
                )
            )
        stamp = time.time()
        jar_columns = _encrypted_cookie_columns(jar)
        row = {
            'id': 'lg_' + secrets.token_hex(5),
            'name': label,
            'domains': jar_columns['domains'],
            'cookies_enc': jar_columns['cookies_enc'],
            'origins_enc': _encrypt(storage) if storage else '',
            'count': jar_columns['count'],
            'allow_ai': 1,
            # Acting is on from the start: the add form explains the risk before saving.
            'allow_act': 1,
            'test_url': self._check_page_for(check_page, jar),
            'status': 'unknown',
            'expires_at': jar_columns['expires_at'],
            'created_at': stamp,
            'updated_at': stamp,
        }
        return self.view(self.store.add(row))

    def replace(self, login_id: str, text: str, site: str = '') -> dict:
        if self.store.get(login_id) is None:
            raise _not_found()
        jar, storage = parse_cookies(text, site)
        return self._store_new_jar(login_id, jar, storage)

    def replace_from_cookies(
        self, login_id: str, cookies: list[dict], sites: set[str] | None = None
    ) -> dict:
        """Refresh a sign-in from the Browser page ("Update <name>"). Given `sites`, only those
        sites' cookies are swapped; the sign-in keeps what it holds for its other sites."""
        row = self.store.get(login_id)
        if not row:
            raise _not_found()
        # Validate first, before other sites are merged in: a choice with no cookies is refused
        # instead of wiping those sites.
        fresh = self._validated_browser_jar(cookies)
        combined = self._merge_other_sites(row, fresh, sites)
        if len(combined) > MAX_COOKIES:
            # Cookies of the other sites are not the owner's to untick here, so refuse instead
            # of silently dropping some of them.
            raise VaultError(
                _bilingual(
                    f'Gộp với các trang khác của đăng nhập này thì quá {MAX_COOKIES} cookie. '
                    'Lưu thành đăng nhập mới.',
                    f"With this sign-in's other sites that is over {MAX_COOKIES} cookies. "
                    'Save it as a new sign-in.',
                )
            )
        return self._store_new_jar(login_id, combined, [])

    @staticmethod
    def _merge_other_sites(row: dict, browser_jar: list, sites: set | None) -> list:
        """`browser_jar` (the browser's copy for `sites`) followed by the row's stored cookies of
        every site outside `sites`. With sites=None the browser copy stands alone."""
        merged = list(browser_jar)
        if sites is None:
            return merged
        stored = _decrypt(row.get('cookies_enc') or '') or []
        merged.extend(cookie for cookie in stored if site_of(cookie.get('domain', '')) not in sites)
        return merged

    def _store_new_jar(self, login_id: str, jar: list, storage: list) -> dict:
        changes = _encrypted_cookie_columns(jar)
        changes['origins_enc'] = _encrypt(storage) if storage else ''
        changes.update(status='unknown', status_note='')
        # Whatever the browser holds is now the old copy.
        changes['browser_at'] = 0
        changes['updated_at'] = time.time()
        return self.view(self.store.update(login_id, **changes))

    # ---- the browser's copy (browser_login.py) ----

    def browser_in_use(self) -> bool:
        """True once any sign-in has ever been loaded into the browser. It never resets on its
        own: the browser profile outlives a deleted row, so customer bots stay away for good."""
        return self._browser_ever_used

    def claim_browser(self, login_id: str) -> bool:
        """Note that the browser now holds this sign-in for its sites. Another account sharing a
        site is no longer there (a site has one cookie jar). True the very first time any
        sign-in is loaded."""
        row = self.store.get(login_id)
        if not row:
            return False
        own_domains = set(_domain_list(row))
        for other in self.store.list():
            if other['id'] == login_id or not other.get('browser_at'):
                continue
            if own_domains & set(_domain_list(other)):
                self.store.update(other['id'], browser_at=0)
        self.store.update(login_id, browser_at=time.time())
        if self._browser_ever_used:
            return False
        self.store.set_meta(META_BROWSER, str(int(time.time())))
        self._browser_ever_used = True
        return True

    def release_browser(self, login_id: str) -> None:
        self.store.update(login_id, browser_at=0)

    def save_browser_cookies(
        self, login_id: str, cookies: list[dict], sites: set[str] | None = None
    ) -> bool:
        """Keep the browser's copy after a signed-in page load. Sites renew session cookies as
        they are used, so the stored copy would otherwise expire before the browser's.

        With `sites` (the Browser page) only those sites are replaced and the others kept; if
        that would exceed MAX_COOKIES nothing is written, because the stored copy still works and
        trimming would lose another site's cookies. Returns True when something was written."""
        row = self.store.get(login_id)
        if not row or not cookies:
            return False
        if sites is None:
            jar = list(cookies)[:MAX_COOKIES]
        else:
            jar = self._merge_other_sites(row, cookies, sites)
            if len(jar) > MAX_COOKIES:
                return False
        self.store.update(login_id, **_encrypted_cookie_columns(jar))
        return True

    @staticmethod
    def _check_page_for(wanted, jar: list) -> str:
        """The page used to check a sign-in: what the owner gave, or the first cookie domain."""
        given = str(wanted or '').strip()
        if not given:
            domains = domains_of(jar)
            return f'https://{domains[0]}/' if domains else ''
        if '://' not in given:
            given = 'https://' + given
        parsed = urlparse(given)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise VaultError(
                _bilingual(
                    'Trang kiểm tra phải là địa chỉ web', 'The test page must be a web address'
                )
            )
        return given[:500]

    def control(self, login_id: str, action: str, payload: dict | None = None) -> dict:
        options = payload or {}
        if not self.store.get(login_id):
            raise _not_found()
        verb = str(action or '').strip().lower()
        switches = {
            'allow': ('allow_ai', 1),
            'deny': ('allow_ai', 0),
            'allow_act': ('allow_act', 1),
            'deny_act': ('allow_act', 0),
        }
        if verb in switches:
            column, value = switches[verb]
            changes = {column: value, 'updated_at': time.time()}
            return self.view(self.store.update(login_id, **changes))
        if verb == 'rename':
            return self._rename(login_id, options.get('name'))
        if verb == 'test_url':
            page = self._check_page_for(options.get('test_url'), self.cookies(login_id))
            updated = self.store.update(
                login_id, test_url=page, status='unknown', status_note='', updated_at=time.time()
            )
            return self.view(updated)
        if verb == 'replace':
            return self.replace(login_id, options.get('text', ''), options.get('site', ''))
        if verb == 'delete':
            self.store.delete(login_id)
            return {'id': login_id, 'deleted': True}
        raise VaultError(
            _bilingual(
                'Thao tác chỉ nhận: allow, deny, allow_act, deny_act, rename, test_url, replace, '
                'delete, check',
                'Action must be allow, deny, allow_act, deny_act, rename, test_url, replace, '
                'delete or check',
            )
        )

    def _rename(self, login_id: str, new_name) -> dict:
        label = str(new_name or '').strip()[:MAX_NAME]
        if not label:
            raise VaultError(_bilingual('Tên không được trống', 'The name cannot be empty'))
        holder = self.store.find_name(label)
        if holder and holder['id'] != login_id:
            raise VaultError(
                _bilingual(f"Đã có đăng nhập tên '{label}'", f"A sign-in named '{label}' exists")
            )
        return self.view(self.store.update(login_id, name=label, updated_at=time.time()))

    async def leave_browser(self, row: dict | None) -> str:
        """Also pull a sign-in the owner just switched off or deleted out of the browser.

        '' when the browser no longer holds it. Otherwise a sentence for the owner: the switch
        is saved regardless, but they need to know the session is still live in the browser."""
        if not (row and row.get('browser_at') and self.deps.forget_browser):
            return ''
        try:
            reason = await self.deps.forget_browser(_domain_list(row))
        except Exception as exc:  # noqa: BLE001 - shown to the owner as a sentence
            reason = f'{type(exc).__name__}: {exc}'
        if reason:
            label = row['name']
            return _bilingual(
                f"Đã lưu, nhưng chưa gỡ được phiên '{label}' khỏi trình duyệt của Naota "
                f'({reason}). Muốn chắc chắn, hãy đăng xuất phiên đó ngay trên trang web.',
                f"Saved, but the session '{label}' could not be removed from Naota's browser "
                f'({reason}). To be sure, sign that session out on the website itself.',
            )
        await asyncio.to_thread(self.release_browser, row['id'])
        return ''

    # ---- using ----

    def mark(self, login_id: str, status: str, note: str = '', used: bool = False) -> None:
        row = self.store.get(login_id)
        if not row:
            return
        stamp = time.time()
        changes = {
            'status': status if status in STATUSES else 'unknown',
            'status_note': str(note or '')[:300],
            'checked_at': stamp,
        }
        if used:
            changes['used_at'] = time.time()
            changes['uses'] = (row.get('uses') or 0) + 1
        self.store.update(login_id, **changes)

    async def open(
        self, url: str, login: str = '', only_allowed: bool = True, check_only: bool = False
    ) -> dict:
        """Fetch `url` with a stored sign-in -> {ok, signed_out, login, final_url, title, text, error}."""
        row, jar, problem = self.pick(url, login, only_allowed)
        if problem:
            return {'ok': False, 'error': problem}
        if not self.deps.fetch:
            return {'ok': False, 'error': _bilingual('Chưa sẵn sàng', 'Not ready')}
        import web_watch

        counts_as_use = not check_only
        label = row['name']
        try:
            final_url, title, text = await self.deps.fetch(url, jar)
        except web_watch.FetchError as exc:
            http_status = getattr(exc, 'status', 0)
            if not looks_signed_out('', '', http_status):
                self.mark(row['id'], 'error', str(exc), used=counts_as_use)
                return {'ok': False, 'login': label, 'error': str(exc)}
            note = _bilingual(
                f'Trang trả lỗi {http_status}: có vẻ đã đăng xuất',
                f'The page returned {http_status}: looks signed out',
            )
            self.mark(row['id'], 'signed_out', note, used=counts_as_use)
            return {'ok': False, 'signed_out': True, 'login': label, 'error': note}
        if looks_signed_out(final_url, title):
            note = _bilingual(
                'Trang chuyển về màn đăng nhập', 'The site sent us to its sign-in page'
            )
            self.mark(row['id'], 'signed_out', note, used=counts_as_use)
            outcome = {'ok': False, 'signed_out': True, 'login': label}
            outcome.update(final_url=final_url, title=title, error=note)
            return outcome
        self.mark(row['id'], 'ok', title[:120] if title else '', used=counts_as_use)
        outcome = {'ok': True, 'login': label, 'login_id': row['id']}
        outcome.update(final_url=final_url, title=title, text=text)
        return outcome

    async def check(self, login_id: str) -> dict:
        row = await asyncio.to_thread(self.store.get, login_id)
        if not row:
            raise _not_found()
        if not row.get('test_url'):
            raise VaultError(_bilingual('Chưa có trang kiểm tra', 'No test page set'))
        await self.open(row['test_url'], login_id, only_allowed=False, check_only=True)
        return self.view(await asyncio.to_thread(self.store.get, login_id))

    # ---- HTTP routes ----

    def _build_routes(self) -> APIRouter:
        router = APIRouter()
        session_required = _bilingual('cần đăng nhập dashboard', 'dashboard sign-in required')

        def unauthorised():
            return JSONResponse({'ok': False, 'error': session_required}, status_code=401)

        def rejected(exc: Exception):
            return JSONResponse({'ok': False, 'error': str(exc)}, status_code=400)

        @router.get('/logins')
        async def logins_list(request: Request):
            if not self.deps.has_session(request):
                return unauthorised()
            import secrets_store

            rows = await asyncio.to_thread(self.store.list)
            return {
                'ok': True,
                'logins': [self.view(row) for row in rows],
                'encryption': secrets_store.encryption_available(),
            }

        @router.post('/logins')
        async def logins_create(request: Request, payload: dict = Body(None)):
            if not self.deps.has_session(request):
                return unauthorised()
            form = payload or {}
            fields = [form.get(key, '') for key in ('name', 'text', 'site', 'test_url')]
            try:
                created = self.create(*fields)
            except VaultError as exc:
                return rejected(exc)
            return {'ok': True, 'login': created}

        @router.post('/logins/action')
        async def logins_action(request: Request, payload: dict = Body(None)):
            if not self.deps.has_session(request):
                return unauthorised()
            form = payload or {}
            verb = str(form.get('action') or '').strip().lower()
            login_id = str(form.get('id') or '')
            try:
                if verb == 'check':
                    return {'ok': True, 'login': await self.check(login_id)}

                def apply_change():
                    # Read the row before the change: leave_browser needs its old state.
                    return self.store.get(login_id), self.control(login_id, verb, form)

                previous, login = await asyncio.to_thread(apply_change)
                answer = {'ok': True, 'login': login}
                if verb not in ('deny', 'deny_act', 'delete'):
                    return answer
                warning = await self.leave_browser(previous)
                if warning:
                    answer['warning'] = warning
                elif verb != 'delete':
                    refreshed = await asyncio.to_thread(self.store.get, login_id)
                    answer['login'] = self.view(refreshed)
                return answer
            except VaultError as exc:
                return rejected(exc)

        return router


_CURRENT: LoginVault | None = None


def current() -> LoginVault | None:
    return _CURRENT


def register(app, deps: LoginVaultDeps) -> LoginVault:
    global _CURRENT
    feature = LoginVault(deps)
    app.include_router(feature.router)
    _CURRENT = feature
    return feature
