"""Connection health: the background check behind the Connections page, and the engine lights.

Every HEALTH_INTERVAL seconds each enabled connection is asked for its tool list through the
session pool. That is cheap: no real tool runs and no service quota is spent. Results live in
memory only. After a restart the first round simply comes early; a stored old status would be
worth less than a fresh one.

Errors are turned into plain words here on the server (`classify_error`), so the page only has
to show them, and so the `auth` group can light the one-tap Reconnect button. A vague error makes
both the agent and the owner look in the wrong place; naming the real cause is the feature.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import mcp_client
import mcp_store

HEALTH_INTERVAL = 600  # seconds between two rounds
_STARTUP_DELAY = 25  # let the server settle before the first round
_CHECK_TIMEOUT = 60  # cap of one ping; a cold stdio start on Windows can be slow

# conn_id -> {ok, kind, message, checked_at, tools}
_state: dict = {}
_task = None
# The loop `start()` ran on. A worker thread hands the owner notice to it (see `_send`).
_main_loop = None

# naota-zalo signs in with the session saved in its folder. When Zalo refuses that session the
# server only says "Not logged in. Run: naota-zalo login", never why. Naota can still tell whether
# any session was saved; either way the cure is the same QR scan from the card's Reconnect, which
# renews the connection in place (zalo_login).
ZALO_SIGNED_OUT = (
    'Zalo đã đăng xuất phiên của tài khoản này (phiên hết hạn, đăng xuất trên điện thoại, hoặc vừa '
    'đăng nhập Zalo Web/PC ở nơi khác). Bấm Kết nối lại rồi quét mã QR bằng đúng nick này: kết nối '
    'và các bot đang gắn được giữ nguyên. Máy chạy Naota vừa mất mạng thì bấm Kiểm tra trước.'
)
ZALO_NO_SESSION = (
    'Kết nối Zalo này chưa có phiên đăng nhập trên máy chạy Naota (thư mục phiên trống). Bấm Kết '
    'nối lại rồi quét mã QR: kết nối và các bot đang gắn được giữ nguyên.'
)

# Fixed sentences. The records in `_state` and `_engines` keep the Vietnamese text (the brain's
# `naota_connections` reads it); only what goes to the screen is translated, via `_EN` below.
_MSG_SIGNED_OUT = 'Hết phiên đăng nhập - bấm Kết nối lại để đăng nhập lại.'
_MSG_CANNOT_START = 'Không khởi động được trình kết nối trên máy chạy Naota.'
_MSG_NO_ANSWER = 'Dịch vụ không phản hồi - có thể do mạng hoặc máy chủ dịch vụ.'
_MSG_UNKNOWN = 'Lỗi không rõ'
_MSG_SIGNIN_UNFINISHED = 'Chưa hoàn tất đăng nhập - bấm Kết nối lại để đăng nhập.'
_MSG_NO_TOOLS = (
    'Nối được nhưng máy chủ không đưa ra công cụ nào - phiên có thể vừa bị '
    'máy chủ xoá. Bấm Kiểm tra để nối lại.'
)
_MSG_BUSY = 'Đang chạy tool nên chưa ping được - không phải lỗi kết nối.'
_MSG_NOT_FOUND = 'Không tìm thấy kết nối'
_MSG_SIGNED_OUT_IN_RUN = 'Hết phiên đăng nhập (phát hiện khi chạy).'
_MSG_CLAUDE_NOT_SIGNED_IN = 'Chưa đăng nhập Claude Code trên máy này.'
_MSG_CLAUDE_UNREADABLE = 'Không đọc được thông tin đăng nhập Claude Code.'
_MSG_CLAUDE_EXPIRED = 'Phiên đăng nhập Claude Code đã hết hạn và không tự làm mới được.'
_MSG_CHATGPT_MISSING = 'Chưa kết nối ChatGPT (OAuth).'
_MSG_CLAUDE_TOKEN_EXPIRED = 'Token dài hạn của Claude đã hết hạn.'
_MSG_STARTING = (
    'Đang khởi động (lần chạy đầu có thể phải tải gói cài đặt) - chưa phải lỗi. '
    'Chờ một lát rồi bấm Kiểm tra.'
)
_MSG_BROKEN_INSTALL = (
    'Gói cài đặt của trình kết nối bị thiếu file (cài dở). '
    'Chờ khoảng hai phút rồi bấm Kiểm tra để Naota dọn bản hỏng và cài lại.'
)
_MSG_STALE_NPM_LIST = (
    'Bộ nhớ đệm npm của trình kết nối còn danh sách phiên bản cũ. '
    'Bấm Kiểm tra để Naota tải lại danh sách mới.'
)
_MSG_COMPOSIO_KEY = (
    'Composio từ chối consumer key mà Naota đang dùng. Vào Composio For You → Connect my agent, '
    'lấy key ck_*, nhập vào thẻ Composio trong Naota rồi bấm Kết nối hoặc Kết nối lại. Kết nối '
    'lại riêng Calendar không thay đổi key này.'
)

# English for every fixed sentence above. A sentence with a variable part (which permissions
# are missing) carries its own `message_en` in the record instead.
_EN = {
    _MSG_SIGNED_OUT: 'Signed out - click Reconnect to sign in again.',
    _MSG_CANNOT_START: 'Could not start the connector on the machine running Naota.',
    _MSG_NO_ANSWER: "The service is not responding - possibly the network or the service's server.",
    _MSG_UNKNOWN: 'Unknown error',
    _MSG_SIGNIN_UNFINISHED: 'Sign-in not completed - click Reconnect to sign in.',
    _MSG_NO_TOOLS: (
        'Connected, but the server offers no tools - the session may have just been dropped by '
        'the server. Click Check to reconnect.'
    ),
    _MSG_BUSY: 'A tool is running so it could not be pinged yet - this is not a connection error.',
    _MSG_NOT_FOUND: 'Connection not found',
    _MSG_SIGNED_OUT_IN_RUN: 'Signed out (detected while running).',
    _MSG_CLAUDE_NOT_SIGNED_IN: 'Claude Code is not signed in on this machine.',
    _MSG_CLAUDE_UNREADABLE: 'Could not read the Claude Code sign-in data.',
    _MSG_CLAUDE_EXPIRED: 'The Claude Code session has expired and could not refresh itself.',
    _MSG_CHATGPT_MISSING: 'ChatGPT (OAuth) is not connected.',
    _MSG_CLAUDE_TOKEN_EXPIRED: 'The long-lived Claude token has expired.',
    _MSG_STARTING: (
        'Still starting (a first run may be downloading its package) - '
        'not an error yet. Wait a moment, then click Check.'
    ),
    _MSG_BROKEN_INSTALL: (
        "The connector's installed package is missing files (an interrupted install). "
        'Wait about two minutes, then click Check and Naota removes the broken copy and '
        'installs it again.'
    ),
    _MSG_STALE_NPM_LIST: (
        "The connector's npm cache holds an old list of package versions. "
        'Click Check and Naota fetches a fresh one.'
    ),
    ZALO_SIGNED_OUT: (
        "Zalo signed this account's session out (it ran out, the phone signed it out, or Zalo "
        'Web/PC was just signed in somewhere else). Click Reconnect and scan the QR code with this '
        'same account: the connection and the bots on it stay as they are. If the machine running '
        'Naota just lost its network, click Check first.'
    ),
    ZALO_NO_SESSION: (
        'This Zalo connection has no saved sign-in on the machine running Naota (its session '
        'folder is empty). Click Reconnect and scan the QR code: the connection and the bots on '
        'it stay as they are.'
    ),
    _MSG_COMPOSIO_KEY: (
        'Composio rejected the consumer key Naota is using. In Composio go to For You → Connect '
        'my agent, get a ck_* key, enter it on the Composio card in Naota, then click Connect or '
        'Reconnect. Reconnecting only Calendar does not change this key.'
    ),
}


def _for_screen(record: dict) -> dict:
    """Copy of a record for display: `message` in the interface language, internal fields gone."""
    shown_rec = dict(record)
    shown_rec.pop('key_failed', None)  # which key a failed key check used; internal only
    english = shown_rec.pop('message_en', '')
    text = shown_rec.get('message') or ''
    if text:
        import localefmt

        shown_rec['message'] = localefmt.chu(text, english or _EN.get(text) or text)
    expires_at = shown_rec.get('expires_at')
    if expires_at:
        import oauth_expiry

        soon = bool(shown_rec.get('expires_soon'))
        shown_rec['expiry_note'] = oauth_expiry.card_note(expires_at, soon)
    return shown_rec


def shown(vi: str) -> str:
    """One of the fixed sentences of this module in the interface language."""
    import localefmt

    return localefmt.chu(vi, _EN.get(vi) or vi)


# --------------------------------------------------------------------------------------------
# Error classification
# --------------------------------------------------------------------------------------------
# The order of the checks in `classify_error` matters: sign-in words first (they are the most
# specific), start failures before network ones (a failed stdio start often also says something
# generic like "connection closed").
_AUTH_WORDS = (
    'unauthorized',
    'invalid_grant',
    'oauth session expired',
    'token expired',
    'invalid token',
    'invalid_token',
    'authentication',
    'hết phiên đăng nhập',
)
_START_FAILURE_WORDS = (
    'filenotfounderror',
    'no such file',
    'not recognized',
    'enoent',
    'spawn',
    'exited with',
    'exit code',
    'notimplementederror',
)
_MISSING_MODULE_WORDS = ('module_not_found', 'cannot find module', 'err_module_not_found')
_NETWORK_WORDS = (
    'timeout',
    'timed out',
    'getaddrinfo',
    'connection refused',
    'connecterror',
    'connectionerror',
    'ssl',
    'network',
    'unreachable',
    'connection closed',
    'server disconnected',
)
_GATEWAY_CODES = ('502', '503', '504')
# What may NOT touch a status code for it to count as one (see `_has_status`).
_CODE_EDGE = r'[\w/\\.\-]'


def _mentions(text: str, words) -> bool:
    return any(word in text for word in words)


def zalo_signed_out(err: str, conn=None) -> str:
    """The sentence for a personal Zalo connection whose naota-zalo stopped signed out, else ""."""
    details = conn or {}
    if details.get('connector_id') != 'zalo':
        return ''
    if 'not logged in' not in (err or '').lower():
        return ''
    import zalo_login

    has_session = zalo_login.account_ids(zalo_login.conn_home(details))
    return ZALO_SIGNED_OUT if has_session else ZALO_NO_SESSION


def _has_status(text: str, *codes: str) -> bool:
    """True when one of `codes` appears in the error as an HTTP status, not as digits elsewhere.

    Plain substring matching once read a pid inside a temp path (`/tmp/jt-24013-x/`) as "401" and
    told the owner to sign in again when the connector simply could not start. A code counts only
    when no letter, digit, slash, backslash, dot, dash or underscore sits right next to it, so
    `HTTP 401`, `(401)`, `status_code=401` and `401 Unauthorized` are all still found.
    """
    for code in codes:
        pattern = f'(?<!{_CODE_EDGE}){code}(?!{_CODE_EDGE})'
        if re.search(pattern, text):
            return True
    return False


def _is_npx(conn) -> bool:
    """The connection is started with `npx ...`; only then can Check repair its install."""
    import npx_cache

    details = conn or {}
    specs = npx_cache.package_specs(details.get('command') or '', details.get('args') or [])
    return specs is not None


def _stale_npm_list(text: str, conn) -> bool:
    """npm trusted an old cached package list and found no version for a range now asked for.

    Only a connection started with `--prefer-offline` gets a fresh fetch on its next start (the
    failed start already arranged it, npx_cache.want_online); anywhere else ETARGET means the
    version is really gone.
    """
    import npx_cache

    if not npx_cache.stale_metadata(text) or not _is_npx(conn):
        return False
    return '--prefer-offline' in ((conn or {}).get('args') or [])


def classify_error(err: str, conn=None) -> tuple[str, str]:
    """Technical error text -> (kind, plain sentence).

    kind is auth | install | spawn | net | unknown (check_one adds `starting` for a server still in
    its first download). `auth` is the only kind the page attaches an action to (Reconnect), so a
    doubtful case is left as unknown rather than sent there.
    """
    lowered = (err or '').lower()
    is_composio = (conn or {}).get('connector_id') == 'composio'
    if is_composio and (_has_status(lowered, '401') or 'bearer token rejected' in lowered):
        return 'auth', _MSG_COMPOSIO_KEY
    zalo_sentence = zalo_signed_out(err, conn)
    if zalo_sentence:
        return 'auth', zalo_sentence
    if _has_status(lowered, '401') or _mentions(lowered, _AUTH_WORDS):
        return 'auth', _MSG_SIGNED_OUT
    # Node cannot load a module of the connector's own package: an install cut short (npx_cache).
    # This goes before the start-failure words, which would only say "could not start".
    # "Wait about two minutes" because npx_cache leaves a folder touched within QUIET_SECONDS
    # alone (it may still be installing), so an immediate Check would repair nothing.
    if _mentions(lowered, _MISSING_MODULE_WORDS) and _is_npx(conn):
        return 'install', _MSG_BROKEN_INSTALL
    if _stale_npm_list(lowered, conn):
        return 'install', _MSG_STALE_NPM_LIST
    if _mentions(lowered, _START_FAILURE_WORDS):
        return 'spawn', _MSG_CANNOT_START
    if _has_status(lowered, *_GATEWAY_CODES) or _mentions(lowered, _NETWORK_WORDS):
        return 'net', _MSG_NO_ANSWER
    return 'unknown', (err or _MSG_UNKNOWN).strip()[:160]


# --------------------------------------------------------------------------------------------
# Checking connections
# --------------------------------------------------------------------------------------------
def _oauth_facts(oauth_mcp, conn_id) -> tuple:
    """(signed in, missing scopes) of an OAuth connection; scopes are only asked when signed in."""
    state = oauth_mcp.status(conn_id)
    if not state.get('connected'):
        return False, []
    scopes = oauth_mcp.scope_report(conn_id)
    return True, list(scopes.get('missing') or [])


def _missing_scope_texts(scopes: str) -> dict:
    return {
        'message': (
            f'Thiếu quyền: {scopes} - bấm Kết nối lại và tick đủ mọi ô quyền. Google không hiện ô '
            'tick nào (quyền cũ đã cấp) thì gỡ Naota tại myaccount.google.com/permissions rồi kết '
            'nối lại.'
        ),
        'message_en': (
            f'Missing permissions: {scopes} - click Reconnect and tick every permission box. If '
            'Google shows no boxes (old permissions already granted), remove '
            'Naota at myaccount.google.com/permissions and reconnect.'
        ),
    }


async def _oauth_verdict(conn, rec: dict) -> bool:
    """Fill `rec` for an OAuth connection that cannot be green; True when the check ends there.

    Runs before the virtual-connector shortcut: the Meta Ads Graph and Facebook Pages connectors
    are virtual OAuth ones, and showing them green while never signed in would be a lie.
    """
    try:
        import oauth_mcp

        # Both calls read the token store, so they go to a worker thread (2026-11-13, see `_loop`).
        signed_in, lacking = await asyncio.to_thread(_oauth_facts, oauth_mcp, conn['id'])
        if not signed_in:
            # Sign-in abandoned halfway: say so instead of dialling for nothing.
            rec.update(kind='auth', message=_MSG_SIGNIN_UNFINISHED)
            return True
        # A sign-in Naota cannot renew (Meta's ~60-day token) shows its end date on the card, and
        # the owner hears about it in the bell before it runs out (oauth_expiry.py).
        import oauth_expiry

        rec.update(await oauth_expiry.review(conn['id'], conn.get('label') or '', oauth_mcp))
        # Signed in but with too few scopes. Google lists its tools without any token, so the
        # ping below would be green while every real call fails (the calendar freebusy case).
        if lacking:
            names = ', '.join(oauth_mcp.short_scopes(lacking))
            rec.update(kind='auth', **_missing_scope_texts(names))
            return True
    except Exception:
        pass
    return False


def _failure_update(exc: BaseException, pool, spec, conn) -> dict:
    """Fields for a ping that raised `exc`."""
    timed_out = isinstance(exc, (asyncio.TimeoutError, TimeoutError))
    if timed_out:
        # A timeout while the session runs a real tool (placing an order, sending a message) only
        # means the ping is queued behind it. Red here would send the owner to fix a working
        # source at the very moment it is busy working.
        if pool.dang_goi_tool(spec):
            return {'ok': True, 'kind': 'ban', 'message': _MSG_BUSY}
        earlier_error = pool.init_error(spec)
        if earlier_error:
            kind, message = classify_error(earlier_error, conn)
            return {'kind': kind, 'message': message}
        if pool.is_starting(spec):
            # Still in its first handshake, often an `npx -y` or `uvx` download. The process keeps
            # going (the handshake is its own task), so a later check finds it ready. A handshake
            # that already failed is not a first download, hence the branch above comes first.
            return {'kind': 'starting', 'message': _MSG_STARTING}
    kind, message = classify_error(f'{type(exc).__name__}: {exc}', conn)
    return {'kind': kind, 'message': message}


def _blank_record() -> dict:
    return dict(ok=False, kind='', message='', checked_at=time.time(), tools=0)


def _store(conn_id, rec: dict) -> dict:
    _state[conn_id] = rec
    return rec


async def check_one(conn, pool=None) -> dict:
    """Ping ONE connection, store the result in `_state` and return it."""
    active = pool or mcp_client.pool
    conn_id = conn['id']
    rec = _blank_record()
    if conn.get('auth') == 'oauth' and await _oauth_verdict(conn, rec):
        return _store(conn_id, rec)
    # A virtual connector (no URL, no command, not internal) is served by a plugin and has no
    # server to dial, so it counts as alive. An `internal` one (Substack, Botcake) has a real
    # Python module behind it and is dialled like any other, or its light would stay green
    # even with every tool dead.
    if not mcp_client.co_server_de_dial(conn):
        rec.update(ok=True)
        return _store(conn_id, rec)
    spec = mcp_client._conn_spec(conn)
    try:
        bearer = await mcp_client._oauth_headers(conn)
        spec['headers'].update(bearer)
        listing = active.list_tools(spec, fresh=True)
        tools = await asyncio.wait_for(listing, timeout=_CHECK_TIMEOUT)
        rec['ok'] = True
        rec['tools'] = len(tools)
        # Connected with an EMPTY toolbox is not green. "Working normally (0 tools)" was the most
        # harmful lie on this page: the owner looked elsewhere for the fault and the brain read
        # "fine" from naota_connections and blamed something unrelated.
        if not tools:
            rec.update(ok=False, kind='empty', message=_MSG_NO_TOOLS)
        # A real call already refused this key (`note_key_check`). Listing tools proves nothing
        # about a key on a server that lists them to anyone (Google Maps), so the red stays until
        # the key changes or a manual Test passes.
        previous = _state.get(conn_id) or {}
        failed_with = previous.get('key_failed')
        if rec.get('ok') and failed_with and failed_with == _key_sig(conn):
            rec = dict(previous, checked_at=rec['checked_at'])
    except Exception as exc:
        rec.update(_failure_update(exc, active, spec, conn))
    return _store(conn_id, rec)


async def _find_connection(conn_id):
    every = await asyncio.to_thread(mcp_store.resolved, False)
    return next((item for item in every if item['id'] == conn_id), None)


async def check_by_id(conn_id, pool=None) -> dict:
    """Check one connection right now by id (the Test button)."""
    conn = await _find_connection(conn_id)
    if conn is None:
        missing = {
            'ok': False,
            'kind': 'unknown',
            'message': _MSG_NOT_FOUND,
            'checked_at': time.time(),
            'tools': 0,
        }
        return _for_screen(missing)
    return _for_screen(await check_one(conn, pool))


async def sweep(pool=None) -> int:
    """Check every enabled connection; returns how many were checked."""
    done = 0
    for conn in await asyncio.to_thread(mcp_store.resolved, True):
        try:
            await check_one(conn, pool)
        except Exception as exc:  # one broken connection must not end the round
            print(
                f'[connect health] {conn.get("label")}: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            continue
        done += 1
    return done


def snapshot() -> dict:
    """Current state for GET /connect/health.

    A connection not checked yet is simply absent; the page reads that as unknown (yellow dot).
    """
    return {conn_id: _for_screen(rec) for conn_id, rec in _state.items()}


def forget(conn_id) -> None:
    """Drop the state of a deleted connection so no ghost card lingers."""
    _state.pop(conn_id, None)


def _key_sig(conn) -> str:
    """Fingerprint of what a key check vouches for: the connection's address and credentials.

    An OAuth bearer is left out (it is renewed hourly). A changed key or address gives a new
    fingerprint, so an old failure never sticks to a new key.
    """
    import hashlib

    def pairs(field):
        return sorted((conn.get(field) or {}).items())

    parts = [
        conn.get('url') or '',
        conn.get('command') or '',
        list(conn.get('args') or []),
        pairs('headers'),
        pairs('env'),
        pairs('secrets'),
    ]
    text = json.dumps(parts, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


async def note_key_check(conn_id, res) -> dict | None:
    """Record what a real call of the connector's `validate` tool said.

    That call (`mcp_hub.validate_connection`, run by Test and by a manual check) exists because
    some servers list their tools to anyone, so the ping alone stays green on a wrong key. A
    failure is stored as the connection's state, tagged with the key it was made with, and
    returned for display; a pass clears an earlier failure. Any other outcome (server not reached
    at all) is left to `check_one`, which can tell a network fault from a sign-in one.
    """
    conn_id = (conn_id or '').strip()
    conn = await _find_connection(conn_id)
    if conn is None:
        return None
    outcome = res or {}
    if outcome.get('ok'):
        if (_state.get(conn_id) or {}).get('key_failed'):
            _state.pop(conn_id, None)
        return None
    if outcome.get('stage') != 'validate':
        return None
    error_text = str(res.get('error') or '')
    rec = {
        'ok': False,
        'kind': 'auth',
        'message': error_text,
        'message_en': error_text,
        'checked_at': time.time(),
        'tools': int(res.get('tools') or 0),
        'key_failed': _key_sig(conn),
    }
    _state[conn_id] = rec
    return _for_screen(rec)


# --------------------------------------------------------------------------------------------
# Engine lights
# --------------------------------------------------------------------------------------------
# A dead engine cannot report itself (every smart notice goes through an engine), so the server
# lights these on its own: (1) a periodic probe of the sign-in state in each round, and (2) a
# flag raised when a turn comes back with a sign-in error (`flag_engine_auth_error`).

# name -> {ok, message, source, ts, notified}
_engines: dict = {}
# Hooks main.py fills in.
# async fn(text): tell the owner once when the engine in use goes down.
on_engine_down = None
# fn(token_info): the long-lived Claude token has TOKEN_REMIND_DAYS or fewer days left. Called on
# every probe inside that window; the receiver keeps it to one notice a day.
on_claude_token_soon = None
TOKEN_REMIND_DAYS = 7
# fn(): extra checks run with every probe (tokens of extra Claude accounts). Never raises.
on_probe = None
# fn() -> provider id a chat turn would run on right now: MAIN, or the first card of the usage
# order that can run when MAIN cannot. Its light is the one that counts (engines_in_use).
chat_route = None
# fn(): run on a worker thread before each round's probe, for checks slow enough to start a CLI.
# on_probe also runs inside request handlers (engine_reconnected) and must stay quick.
on_round = None

# Sign-in failures as they appear in a turn's output. Claude CLI once failed every task with
# "Failed to authenticate: OAuth session expired and could not be refreshed"; Codex CLI says
# "Your access token could not be refreshed because your refresh token was already used. Please
# log out and sign in again." Neither matched the first list, so no light came on and the owner
# only saw a row of puzzling error bubbles. Hence the Codex wordings too.
_ENGINE_AUTH_PATTERNS = (
    'failed to authenticate',
    'oauth session expired',
    'oauth token has expired',
    'please run /login',
    'api key not found',
    'not logged in',
    'invalid api key',
    'could not be refreshed',
    'refresh token was already used',
    'log out and sign in again',
)

# What the owner has to do, as (Vietnamese, English). Every path leads to the Models page, which
# is the only place to connect now (Claude once said to type /login in a terminal, which sent
# people the wrong way).
_ENGINE_FIX_STEPS = {
    'claude': ('Vào trang Models để kết nối lại.', 'Go to the Models page to reconnect.'),
    'codex': (
        'Vào trang Models để kết nối lại ChatGPT.',
        'Go to the Models page to reconnect ChatGPT.',
    ),
}
_ENGINE_FIX_FALLBACK = (
    'Vào trang Models để kết nối và sử dụng Naota.',
    'Go to the Models page to connect and use Naota.',
)

_NOTICE_FILE_NAME = 'engine_down_notified.json'  # in STATE_DIR
_notice_lock = threading.Lock()


def _notice_file() -> Path:
    import config

    return Path(config.STATE_DIR) / _NOTICE_FILE_NAME


def _engine_notified_saved() -> dict:
    """{engine: time} of down notices sent and not yet followed by a recovery.

    Kept on disk so a restart while an engine is still down does not repeat the same
    "Naota is not usable" notice.
    """
    try:
        saved = json.loads(_notice_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _remember_notice(name: str, on: bool) -> None:
    # The periodic probe runs on a worker thread while a chat turn may report an engine on the
    # loop. One of them reading a half-written file would send the notice twice, hence the lock
    # and the whole-file replace (2026-11-13).
    with _notice_lock:
        saved = _engine_notified_saved()
        if bool(saved.get(name)) == on:
            return
        if on:
            saved[name] = time.time()
        else:
            saved.pop(name, None)
        target = _notice_file()
        scratch = target.with_name(target.name + '.tmp')
        try:
            scratch.write_text(json.dumps(saved), encoding='utf-8')
            os.replace(scratch, target)
        except OSError as exc:
            print(f'[engine health] cannot save notice state: {exc}', file=sys.stderr)


def looks_like_error_line(text) -> bool:
    """Short enough to be an error line rather than an answer.

    A real sign-in failure is one short line ("Invalid API key · Please run /login"); an answer
    that merely mentions those words is longer.
    """
    stripped = str(text or '').strip()
    if not stripped or len(stripped) > 300:
        return False
    return stripped.count('\n') <= 2


def _engine_down_text(name: str, message: str) -> str:
    import localefmt

    fix_vi, fix_en = _ENGINE_FIX_STEPS.get(name, _ENGINE_FIX_FALLBACK)
    # Told from the owner's side: one fact (Naota cannot be used yet) and one thing to do. The
    # engine name goes in brackets at the end for whoever wants to look it up.
    vietnamese = (
        f'⚠ Naota chưa dùng được: chưa kết nối được Model AI. {fix_vi} '
        f'(chi tiết: {name} - {message})'
    )
    english = (
        f'⚠ Naota is not usable yet: no AI model is connected. {fix_en} '
        f'(details: {name} - {_EN.get(message) or message})'
    )
    return localefmt.chu(vietnamese, english)


def _set_engine(name, ok, message='', source='probe'):
    previous = _engines.get(name) or {}
    already_told = bool(previous.get('notified')) or bool(_engine_notified_saved().get(name))
    light = {'ok': ok, 'message': message, 'source': source, 'ts': time.time()}
    if ok:
        # Back alive: the next failure may be reported again.
        light['notified'] = False
        _remember_notice(name, False)
    else:
        light['notified'] = already_told
    _engines[name] = light
    if ok or light['notified'] or not on_engine_down:
        return
    # Only the engine in use gets a notice. Another engine's light (say a background turn on
    # Claude losing its sign-in on a machine whose MAIN is Codex) is still recorded, but telling
    # that owner "Naota is not usable" would be false: background work has already moved on to
    # the chat engine (_FallbackChain).
    try:
        if name not in engines_in_use():
            return
    except Exception:
        pass
    light['notified'] = True
    _remember_notice(name, True)
    try:
        coro = on_engine_down(_engine_down_text(name, message))
        if asyncio.iscoroutine(coro):
            _send(coro)
    except Exception as exc:
        print(f'[engine health] notify lỗi: {exc}', file=sys.stderr)


def _on_a_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _send(coro) -> None:
    """Start the owner notice from wherever `_set_engine` happens to run.

    A chat turn calls it on the event loop, the periodic probe (`_loop`) on a worker thread, and
    only a loop can start a coroutine, so from a thread it goes to the loop `start()` saw.
    """
    if _on_a_loop():
        asyncio.ensure_future(coro)
        return
    target = _main_loop
    if target is not None and not target.is_closed():
        asyncio.run_coroutine_threadsafe(coro, target)
        return
    coro.close()
    print('[engine health] notice not sent: no event loop to send it from', file=sys.stderr)


def flag_engine_auth_error(name, raw) -> bool:
    """End-of-turn hook of an engine: a sign-in error lights the red light. True when it did.

    Only a short error line counts (`looks_like_error_line`): every turn's result passes through
    here, and a normal answer that happened to quote "not logged in" once told the owner Naota was
    unusable. The check lives here, not in the engine, because `claude_sdk_engine.py` belongs to
    the pinned improvement profile (`improvement_claude.PROFILE_SOURCES`).
    """
    if not looks_like_error_line(raw):
        return False
    if not _mentions((raw or '').lower(), _ENGINE_AUTH_PATTERNS):
        return False
    if name == 'claude':
        # The machine's login ran this turn with the long-lived token as backup
        # (claude_auth.login_first). The token carries the next turns, so the light stays green.
        try:
            import claude_auth

            if claude_auth.note_login_failed(claim=False):
                print(
                    "[engine health] Claude Code's login is gone: the long-lived token takes over",
                    file=sys.stderr,
                )
                return True
        except Exception as exc:  # noqa: BLE001 - the light below still tells the owner
            print(f'[engine health] login to token: {type(exc).__name__}: {exc}', file=sys.stderr)
    _set_engine(name, False, _MSG_SIGNED_OUT_IN_RUN, 'run')
    return True


def engine_run_ok(name) -> None:
    """A turn succeeded, so the engine is alive. Only writes when the light was red."""
    current = _engines.get(name)
    if current and not current.get('ok'):
        _set_engine(name, True, '', 'run')


def _mac_keychain_creds() -> tuple[dict | None, bool]:
    """macOS keeps Claude Code's OAuth in the Keychain, not in ~/.claude/.credentials.json.

    Read-only, through the `security` CLI. Returns (creds, known). known=False means nothing could
    be concluded (security blocked, hung, bad JSON), and the caller then treats the engine as
    alive: a missed light beats a red banner that never goes away on a Mac that is signed in.
    """
    try:
        import winproc

        done = subprocess.run(
            ['security', 'find-generic-password', '-s', 'Claude Code-credentials', '-w'],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=winproc.no_window(),
        )
    except Exception:
        return None, False
    if done.returncode == 0:
        try:
            return json.loads(done.stdout.strip()), True
        except Exception:
            return None, False
    # errSecItemNotFound: the Keychain is sure there is no item, so truly not signed in. Any other
    # failure (permission refused, something odd) proves nothing.
    certain_absent = 'could not be found' in (done.stderr or '').lower()
    return None, certain_absent


def probe_claude_credentials(path=None) -> tuple[bool, str]:
    """Is the Claude CLI sign-in usable? Reads ~/.claude/.credentials.json (the Keychain on macOS).

    READ ONLY: never refresh here, a refresh from outside signs the user out. A refresh token
    means the CLI renews itself, so that counts as alive even with an expired access token.
    """
    cred_path = Path(path) if path else Path.home() / '.claude' / '.credentials.json'
    try:
        data = json.loads(cred_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if sys.platform != 'darwin':
            return False, _MSG_CLAUDE_NOT_SIGNED_IN
        data, known = _mac_keychain_creds()
        if not known:
            # Nothing to conclude: treat as alive and let a real turn light the lamp if needed.
            return True, ''
        if not data:
            return False, _MSG_CLAUDE_NOT_SIGNED_IN
    except Exception:
        return False, _MSG_CLAUDE_UNREADABLE
    oauth = (data or {}).get('claudeAiOauth') or {}
    if not oauth:
        return False, _MSG_CLAUDE_NOT_SIGNED_IN
    if oauth.get('refreshToken'):
        return True, ''
    expires_ms = oauth.get('expiresAt') or 0
    if expires_ms / 1000 > time.time():
        return True, ''
    return False, _MSG_CLAUDE_EXPIRED


# Providers that have a CLI sign-in to lose. The API providers (openrouter, openai, anthropic-api,
# gemini...) run on a key: a wrong key fails right in the turn and nothing expires silently, so
# they have no engine light.
_PROVIDER_ENGINE = {'anthropic-cli': 'claude', 'openai-oauth': 'codex', 'grok-cli': 'grok-cli'}


def engines_in_use() -> set:
    """Light names of the engine a chat turn runs on: the only thing the banner talks about.

    The background model is not looked at. Background work has _FallbackChain, so a signed-out
    background model does NOT mean Naota is unusable, while the banner says exactly that; it once
    flagged a Codex machine twice in a day just because the background setting still named a
    Claude model. Background health has its own card on the Models page.

    Since 2026-12-03 it is the card a chat turn RUNS on (`chat_route`), not the card saved as
    MAIN: a machine with OpenRouter connected and Claude Code installed but never signed in kept
    the default MAIN of Claude Code, and the owner was told Naota was unusable while every turn
    ran on OpenRouter. The light now means what the bar says: no card can take a chat turn.
    """
    try:
        import config

        model_cfg = config.read_settings().get('model') or {}
    except Exception:
        return {'claude'}
    provider = (model_cfg.get('main') or {}).get('provider') or 'anthropic-cli'
    if chat_route:
        try:
            provider = chat_route() or provider
        except Exception as exc:  # noqa: BLE001 - MAIN decides then, as before
            print(f'[engine health] chat route: {type(exc).__name__}: {exc}', file=sys.stderr)
    engine = _PROVIDER_ENGINE.get(provider)
    return {engine} if engine else set()


def _red_from_a_run(name: str) -> bool:
    """The light is red because a real turn failed; a probe must not paint it green."""
    current = _engines.get(name) or {}
    return current.get('source') == 'run' and not current.get('ok')


def _probe_codex() -> None:
    # Reading the settings only (is there a token?), no network, so a flaky line cannot paint
    # it red. Before this probe existed, disconnecting ChatGPT showed no banner at all.
    try:
        import openai_oauth

        connected = bool(openai_oauth.status().get('connected'))
        if connected and _red_from_a_run('codex'):
            return
        _set_engine('codex', connected, '' if connected else _MSG_CHATGPT_MISSING, 'probe')
    except Exception:
        pass


def _remind_token_end(token_state: dict) -> None:
    """Anthropic ends the long-lived token after a year and only a new sign-in makes another, so
    the owner hears it in the bell a week ahead and the bots never stop over it."""
    if not token_state.get('expires_at'):
        return
    # A days_left that is not a number raises here on purpose: the caller then falls back to the
    # login file, as it always has.
    if int(token_state.get('days_left', 999)) > TOKEN_REMIND_DAYS or not on_claude_token_soon:
        return
    try:
        on_claude_token_soon(token_state)
    except Exception as exc:  # noqa: BLE001 - a missed reminder never touches the light
        print(f'[engine health] token reminder: {type(exc).__name__}: {exc}', file=sys.stderr)


def _claude_state() -> tuple[bool, str]:
    # Claude Code on an API KEY (chosen on the Models page) has no CLI sign-in to lose. Probing the
    # login file then looks in the wrong place; it once kept the banner up on a machine with a
    # perfectly good key. A wrong key is caught by the turn itself, like any API provider.
    try:
        import claude_auth

        auth_mode = claude_auth.che_do()
        if auth_mode == claude_auth.API_KEY and claude_auth.api_key():
            return True, ''
        if auth_mode == claude_auth.TOKEN and claude_auth.oauth_token():
            # A long-lived token has no login file; it holds until its year is up. One Anthropic
            # refuses earlier is caught by the run (flag_engine_auth_error).
            token_state = claude_auth.token_info()
            if token_state.get('expired'):
                return False, _MSG_CLAUDE_TOKEN_EXPIRED
            _remind_token_end(token_state)
            return True, ''
        return probe_claude_credentials()
    except Exception:
        return probe_claude_credentials()


def probe_engines() -> None:
    """Periodic probe (each round): look only at the engine in use, and DROP the other lights.

    Dropping matters: `_engines` lives in memory and nobody else clears it, so a red light from
    when Claude was MAIN would hang forever after a switch to OpenRouter, which is exactly what a
    customer saw on a machine that never had Claude. A light raised by a run (source=run) is not
    turned green by a probe: a failed run is stronger evidence than a token file.
    """
    if on_probe:
        try:
            on_probe()
        except Exception as exc:  # noqa: BLE001 - a side check never touches the lights
            print(f'[engine health] probe hook: {type(exc).__name__}: {exc}', file=sys.stderr)
    in_use = engines_in_use()
    for stale in [name for name in _engines if name not in in_use]:
        _engines.pop(stale, None)
    if 'codex' in in_use:
        _probe_codex()
    if 'claude' not in in_use:
        return
    ok, message = _claude_state()
    if ok and _red_from_a_run('claude'):
        # Red from a real run: engine_run_ok turns it off, the probe does not.
        return
    _set_engine('claude', ok, message, 'probe')


def engine_reconnected(name) -> None:
    """The owner just signed in again or changed this engine on the Models page.

    All earlier evidence is stale, the red light of a run included, so it is dropped and the
    probe runs at once. Without this the banner stayed up to ten minutes after a successful
    connect (the probe only runs each HEALTH_INTERVAL), and a run's red light forever.
    """
    _engines.pop(name, None)
    try:
        probe_engines()
    except Exception as exc:
        print(f'[engine health] probe sau kết nối lỗi: {exc}', file=sys.stderr)


def engines_snapshot() -> dict:
    """Lights of the engine in use at the moment of asking, without waiting for the next round.

    probe_engines cleans up too, but only every ten minutes; a banner that stays red that long
    after switching MAIN makes the switch look broken. read_settings is cached by mtime, so
    filtering here costs next to nothing.
    """
    in_use = engines_in_use()
    return {name: _for_screen(rec) for name, rec in _engines.items() if name in in_use}


async def _loop():
    await asyncio.sleep(_STARTUP_DELAY)
    first_round = True
    while True:
        try:
            # Everything below reads files (sign-in files, notice state, connection and token
            # stores, smoke state), and the first round lands 25 s after a restart when the disk
            # is busiest. On the loop this froze the server (GET /health/loop named this module,
            # 2026-11-13), so it all runs on worker threads now.
            if on_round:
                try:
                    await asyncio.to_thread(on_round)
                except Exception as exc:  # noqa: BLE001 - probe and sweep still run
                    print(
                        f'[engine health] round hook: {type(exc).__name__}: {exc}', file=sys.stderr
                    )
            await asyncio.to_thread(probe_engines)
            # The first round after a restart or update is the smoke test (ping all, retry, report);
            # later rounds are plain sweeps.
            if first_round:
                await startup_smoke(await asyncio.to_thread(_app_version))
            else:
                await sweep()
        except Exception as exc:
            print(f'[connect health] vòng quét lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        first_round = False
        await asyncio.sleep(HEALTH_INTERVAL)


def start() -> None:
    """Called at app startup. Safe to call twice."""
    global _task, _main_loop
    _main_loop = asyncio.get_running_loop()
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop())


# --------------------------------------------------------------------------------------------
# Smoke test after a restart or update
# --------------------------------------------------------------------------------------------
# The sweep only paints the Connections page, and nobody opens it right after an update. A
# connector that died at boot then stayed broken in silence: a Google Search Console connector
# once failed on every start for days.

# Hook main.py fills in: async fn(text) that tells the owner about broken connections. When it
# is not set, `on_engine_down` (already routed to the owner's system notice) is used instead.
on_connections_down = None
# Pause before the sources that failed, or were still starting, are pinged a second time.
_SMOKE_RETRY_AFTER = 30
_SMOKE_FILE_NAME = 'connect_smoke.json'  # in STATE_DIR: what the last notice reported
_smoke: dict = {}


def _smoke_file() -> Path:
    import config

    return Path(config.STATE_DIR) / _SMOKE_FILE_NAME


def _last_notified() -> list:
    try:
        saved = json.loads(_smoke_file().read_text(encoding='utf-8'))
        return list(saved.get('notified') or [])
    except (OSError, ValueError, AttributeError):
        return []


def _save_notified(fingerprint: list) -> None:
    payload = json.dumps({'notified': fingerprint, 'at': time.time()})
    try:
        _smoke_file().write_text(payload, encoding='utf-8')
    except OSError as exc:
        print(f'[connect smoke] cannot save state: {exc}', file=sys.stderr)


def last_smoke() -> dict:
    """What the most recent boot check found; an empty dict until one has run."""
    return dict(_smoke)


def _app_version() -> str:
    version_file = Path(__file__).resolve().parent.parent / 'VERSION'
    try:
        return version_file.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


async def _ping_into(results: dict, conns, pool) -> None:
    for conn in conns:
        try:
            results[conn['id']] = await check_one(conn, pool)
        except Exception as exc:  # noqa: BLE001 - one source must not stop the test
            results[conn['id']] = {
                'ok': False,
                'kind': 'unknown',
                'message': f'{type(exc).__name__}: {exc}',
            }


async def _wait_for_installs(conns, pool, pause: float) -> None:
    """Give sources still in their first download until the end of their handshake budget."""
    active_pool = pool or mcp_client.pool
    budget = mcp_client._env_seconds('NAOTA_MCP_INSTALL_TIMEOUT', mcp_client._INSTALL_TIMEOUT)
    give_up_at = time.time() + budget
    step = min(5.0, max(0.1, pause))

    def any_starting() -> bool:
        return any(active_pool.is_starting(mcp_client._conn_spec(conn)) for conn in conns)

    while time.time() < give_up_at and any_starting():
        await asyncio.sleep(step)


def _smoke_failures(results: dict, conns) -> list:
    labels = {conn['id']: conn.get('label') or conn['id'] for conn in conns}
    failures = []
    for conn_id, rec in results.items():
        # A source still in its first download is not broken (it used to be reported as such).
        if rec.get('ok') or rec.get('kind') == 'starting':
            continue
        failures.append(
            {
                'id': conn_id,
                'label': labels[conn_id],
                'kind': rec.get('kind') or '',
                'message': rec.get('message') or '',
                'message_en': rec.get('message_en') or '',
            }
        )
    return failures


async def _tell_owner(notify, failed: list, version: str) -> bool:
    """Send the smoke notice; True when it went out."""
    import localefmt

    shown_part = failed[:5]
    in_version_vi = f' (bản {version})' if version else ''
    in_version_en = f' (version {version})' if version else ''
    list_vi = '; '.join(f'{item["label"]}: {item["message"]}' for item in shown_part)
    list_en = '; '.join(
        f'{item["label"]}: {item["message_en"] or _EN.get(item["message"]) or item["message"]}'
        for item in shown_part
    )
    count = len(failed)
    text = localefmt.chu(
        f'⚠ Sau khi Naota khởi động lại{in_version_vi}, {count} kết nối chưa chạy: {list_vi}. '
        'Mở trang Kết nối và bấm Kiểm tra.',
        f'⚠ After Naota restarted{in_version_en}, {count} connection(s) are not working: '
        f'{list_en}. Open the Connections page and click Check.',
    )
    try:
        coro = notify(text)
        if asyncio.iscoroutine(coro):
            await coro
    except Exception as exc:  # noqa: BLE001 - a failed notice must not break the boot
        print(f'[connect smoke] notify failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        return False
    return True


async def startup_smoke(version: str = '', pool=None, retry_after: float | None = None) -> dict:
    """After boot: ping each enabled connection, ping the failures again once, report what is left.

    It is the health loop's first round, `_STARTUP_DELAY` after boot, beside the boot warm-up.
    Failed or still-starting sources get a second ping: the first one may have found a
    half-installed npx folder and moved it aside (npx_cache), so only the retry sees the fresh
    install, and a source still downloading gets its whole handshake budget first. Only what
    still fails is reported, and a failure set already reported after an earlier restart is not
    sent again (a source that stays broken would otherwise notify on every restart or crash loop).
    """
    global _smoke
    pause = _SMOKE_RETRY_AFTER if retry_after is None else retry_after
    every = await asyncio.to_thread(mcp_store.resolved, True)
    conns = [conn for conn in every if mcp_client.co_server_de_dial(conn)]
    results: dict = {}
    await _ping_into(results, conns, pool)
    retry = [conn for conn in conns if not results[conn['id']].get('ok')]
    if retry:
        await asyncio.sleep(pause)
        await _wait_for_installs(retry, pool, pause)
        await _ping_into(results, retry, pool)
    failed = _smoke_failures(results, conns)
    fingerprint = sorted(f'{item["id"]}:{item["kind"]}' for item in failed)
    repeated = fingerprint == await asyncio.to_thread(_last_notified)
    _smoke = {
        'version': version,
        'at': time.time(),
        'checked': len(conns),
        'ok': len(conns) - len(failed),
        'failed': failed,
        'notified': False,
    }
    sent = False
    if failed:
        summary = ', '.join(f'{item["label"]} ({item["kind"]})' for item in failed)
        repeat_note = ' (same as the last notice, not sent again)' if repeated else ''
        print(
            f'[connect smoke] {len(failed)}/{len(conns)} connections fail after start: '
            f'{summary}{repeat_note}',
            file=sys.stderr,
        )
        notifier = on_connections_down or on_engine_down
        if notifier and not repeated:
            sent = await _tell_owner(notifier, failed, version)
    # Remember a failure set only once the owner was really told, or when there is nothing to
    # report. Saved with no notifier wired yet, or after a notice that failed, that set would
    # never be reported on a later restart.
    if sent or not failed:
        await asyncio.to_thread(_save_notified, fingerprint)
    _smoke['notified'] = sent
    return last_smoke()
