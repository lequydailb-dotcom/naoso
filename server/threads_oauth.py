"""Threads sign-in for the Meta connection card.

Threads authenticates on threads.net with its own app id and secret (App Dashboard > Use cases >
Access the Threads API > Settings: "Threads app ID" and "Threads app secret"), not the Meta app's.
It works like `messenger_oauth`:

1. `start(app_id, app_secret, redirect_uri)` validates the input and opens a pending login. The
   card opens the returned threads.net address in a new tab and polls `result(state)`.
2. Threads sends the browser to `/threads/oauth/callback`. `callback` swaps the code for a
   short-lived token, trades that for a 60-day one (`th_exchange_token`), reads the account and
   records the outcome under `state`.
3. The callback route in main.py saves the account at once (one login is one account, there is
   nothing to choose), and the bot keeps the token fresh after that.

No token ever goes back to the dashboard from here."""

from __future__ import annotations

import secrets
import threading
import time
from urllib.parse import urlencode

import httpx

import localefmt
from threads_bot import GRAPH, GRAPH_HOST, _err, whoami

CALLBACK_PATH = '/threads/oauth/callback'
UNINSTALL_PATH = '/threads/uninstall'
DELETE_PATH = '/threads/delete'
AUTHORIZE_URL = 'https://threads.net/oauth/authorize'
TTL = 15 * 60  # seconds a login may stay pending
# Read the profile, read and answer replies under its posts, and publish when asked.
SCOPES = (
    'threads_basic',
    'threads_read_replies',
    'threads_manage_replies',
    'threads_content_publish',
)

_guard = threading.Lock()
_logins: dict[str, dict] = {}


def _text(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _drop_expired(now: float = 0.0) -> None:
    cutoff = (now or time.time()) - TTL
    with _guard:
        stale = [key for key, login in _logins.items() if login.get('created', 0) < cutoff]
        for key in stale:
            _logins.pop(key, None)


def _lookup(state) -> dict | None:
    """The pending login stored under `state` (caller holds the lock)."""
    return _logins.get(str(state or ''))


def check_input(app_id: str, app_secret: str) -> str:
    """'' when the app id and secret look right, otherwise the message to show."""
    if not str(app_id or '').strip().isdigit():
        return _text('Threads App ID phải là dãy số.', 'The Threads App ID must be digits.')
    if len(str(app_secret or '').strip()) == 32:
        return ''
    return _text(
        'Threads App secret phải đủ 32 ký tự.', 'The Threads App secret must be 32 characters.'
    )


def login_url(app_id: str, redirect_uri: str, state: str) -> str:
    """The threads.net address that asks the user to approve NAOTA."""
    query = urlencode(
        {
            'client_id': app_id,
            'redirect_uri': redirect_uri,
            'scope': ','.join(SCOPES),
            'response_type': 'code',
            'state': state,
        }
    )
    return f'{AUTHORIZE_URL}?{query}'


def start(
    app_id: str, app_secret: str, redirect_uri: str, brain: str = '', comments: str = ''
) -> dict:
    """Open a pending login: {"ok", "url", "state"}, or {"ok": False, "error"}."""
    app_id = str(app_id or '').strip()
    app_secret = str(app_secret or '').strip()
    problem = check_input(app_id, app_secret)
    if not problem and not str(redirect_uri or '').startswith('https://'):
        problem = _text(
            'Naota cần địa chỉ HTTPS (Cài đặt, Truy cập từ xa) và bạn phải mở Naota bằng địa chỉ đó.',
            'Naota needs an HTTPS address (Settings, Remote access) and you must open Naota through it.',
        )
    if problem:
        return {'ok': False, 'error': problem}
    _drop_expired()
    state = secrets.token_urlsafe(24)
    login = {
        'created': time.time(),
        'status': 'pending',
        'app_id': app_id,
        'app_secret': app_secret,
        'redirect_uri': redirect_uri,
        'brain': str(brain or ''),
        'comments': str(comments or ''),
        'error': '',
        'account': {},
    }
    with _guard:
        _logins[state] = login
    return {'ok': True, 'state': state, 'url': login_url(app_id, redirect_uri, state)}


def _set(state: str, **fields) -> None:
    """Update a pending login in place; a login that already expired is ignored."""
    with _guard:
        login = _logins.get(state)
        if login is not None:
            login.update(fields)


def _fail(state: str, message: str) -> dict:
    _set(state, status='error', error=message)
    return {'ok': False, 'error': message}


def _refusal_message(error: str, error_description: str) -> str:
    if error == 'access_denied':
        return _text('Bạn đã bấm Huỷ trên Threads.', 'You cancelled on Threads.')
    fallback = _text('Threads không trả mã đăng nhập.', 'Threads returned no sign-in code.')
    return error_description or error or fallback


async def _long_lived_token(client, login: dict, code: str):
    """Exchange the code, then the short token. Returns (token, expires_in, error message)."""
    swapped = await client.post(
        f'{GRAPH_HOST}/oauth/access_token',
        data={
            'client_id': login['app_id'],
            'client_secret': login['app_secret'],
            'grant_type': 'authorization_code',
            'redirect_uri': login['redirect_uri'],
            'code': str(code).split('#')[0],
        },
    )
    first = swapped.json() or {}
    short = str(first.get('access_token') or '')
    if not short:
        reason = _err(first, 'exchange failed')
        prefix = _text('Không đổi được mã đăng nhập: ', 'Could not exchange the sign-in code: ')
        return '', 0, prefix + reason
    extended = await client.get(
        f'{GRAPH_HOST}/access_token',
        params={
            'grant_type': 'th_exchange_token',
            'client_secret': login['app_secret'],
            'access_token': short,
        },
    )
    second = extended.json() or {}
    token = str(second.get('access_token') or '') or short
    return token, int(second.get('expires_in') or 0), ''


async def callback(
    state: str, code: str, error: str = '', error_description: str = '', client=None
) -> dict:
    """Handle the browser coming back from Threads: {"ok", "account"} or {"ok": False, "error"}.

    The card reads the same outcome through `result(state)`.
    """
    _drop_expired()
    with _guard:
        login = dict(_lookup(state) or {})
    if not login:
        return {
            'ok': False,
            'error': _text(
                'Phiên đăng nhập đã hết hạn. Quay lại Naota bấm Đăng nhập Threads lần nữa.',
                'This sign-in expired. Go back to Naota and click Log in to Threads again.',
            ),
        }
    if error or not code:
        return _fail(state, _refusal_message(error, error_description))

    http = client or httpx.AsyncClient(timeout=25)
    try:
        token, lifetime, problem = await _long_lived_token(http, login, code)
        if problem:
            return _fail(state, problem)
        profile = await whoami(http, token)
    except Exception as exc:
        return _fail(
            state, _text(f'Không nối được Threads: {exc}', f'Could not reach Threads: {exc}')
        )
    finally:
        if client is None:
            await http.aclose()

    if not profile.get('ok'):
        return _fail(state, profile.get('error', ''))
    account = {
        'id': profile['id'],
        'username': profile.get('username', ''),
        'name': profile.get('name', ''),
    }
    _set(state, status='ready', account=account, token=token, expires_in=lifetime)
    return {'ok': True, 'account': account}


def result(state: str) -> dict:
    """What the card polls: pending, ready or error plus the account, never the token."""
    _drop_expired()
    with _guard:
        login = _lookup(state)
        if login:
            return {
                'ok': True,
                'status': login['status'],
                'error': login.get('error', ''),
                'account': dict(login.get('account') or {}),
            }
    return {
        'ok': False,
        'status': 'expired',
        'error': _text(
            'Phiên đăng nhập đã hết hạn, bấm Đăng nhập Threads lần nữa.',
            'This sign-in expired, click Log in to Threads again.',
        ),
    }


def take(state: str) -> dict:
    """A copy of a ready login (credentials included) for the route that saves it, else {}."""
    _drop_expired()
    with _guard:
        login = _lookup(state)
        ready = bool(login) and login.get('status') == 'ready'
        return dict(login) if ready else {}


def forget(state: str) -> None:
    with _guard:
        _logins.pop(str(state or ''), None)


__all__ = ['GRAPH', 'SCOPES', 'start', 'callback', 'result', 'take', 'forget', 'login_url']
