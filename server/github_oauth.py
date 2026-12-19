"""One-button GitHub sign-in through the device flow of the "NAOTA" GitHub App.

Device flow, not a redirect: each Naota lives at its own address (localhost, a VPS IP, a tunnel),
so no single callback URL can be registered, and a public repo cannot hide a client secret. Here
Naota fetches a short code, the person enters it at github.com/login/device and approves, and Naota
keeps asking GitHub until the token arrives. A VPS without a browser works the same way.

A GitHub App rather than an OAuth App, because the person chooses the visible repos by installing
the app on them (github.com/apps/naota/installations/new) and the token is limited to the app's
fine-grained permissions (Contents, Pull requests, Workflows read/write; Checks, Commit statuses,
Actions read).

Expiring user tokens are switched off for the app, so a token normally lives until revoked. Should
GitHub still return `expires_in` with a `refresh_token` (the setting changed later), both are kept
and `refresh()` renews; if renewal fails the connection counts as signed out and the card asks for
a new sign-in.

The sign-in in progress is held in memory only: a code dies after 15 minutes anyway, and after a
restart the person just presses the button again. `NAOTA_GITHUB_WEB` points the calls at a local
fake for tests. Standard library plus httpx; no FastAPI here.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

import httpx

import localefmt

# Public identifiers of the "NAOTA" GitHub App. The device flow exists for clients that cannot keep
# a secret, so the client id is not one. Left empty until the app is registered, in which case the
# card only offers a pasted token; a self-registered app supplies both values through the environment.
CLIENT_ID = ''
APP_SLUG = 'naota'
_DEVICE_GRANT_TYPE = 'urn:ietf:params:oauth:grant-type:device_code'
_USER_AGENT = 'naota'
_DEFAULT_VERIFY_PAGE = 'https://github.com/login/device'
_TOKEN_PATH = '/login/oauth/access_token'

_state_lock = threading.Lock()
# The one sign-in in progress: device_code, interval, expires_at, next_at (tests poke these keys).
_pending: Dict[str, Any] = {}


class OAuthError(Exception):
    """Already translated text that can go straight to the person."""


def _say(vietnamese: str, english: str) -> str:
    return localefmt.chu(vietnamese, english)


def _env_or(name: str, fallback: str) -> str:
    return (os.environ.get(name) or fallback).strip()


def client_id() -> str:
    return _env_or('NAOTA_GITHUB_CLIENT_ID', CLIENT_ID)


def available() -> bool:
    """True when this install has an app client id, which "Sign in with GitHub" needs."""
    return client_id() != ''


def app_slug() -> str:
    return _env_or('NAOTA_GITHUB_APP_SLUG', APP_SLUG)


def _web_base() -> str:
    base = os.environ.get('NAOTA_GITHUB_WEB') or 'https://github.com'
    return base.rstrip('/')


def install_url() -> str:
    """Page where the person installs the app or changes which repos Naota may see."""
    return 'https://github.com/apps/' + app_slug() + '/installations/new'


def _send_form(path: str, form: Dict[str, str]) -> Dict[str, Any]:
    """Post `form` to github.com and give back the JSON body.

    Device-flow refusals come back as HTTP 200 with an `error` field, so only transport problems,
    5xx answers and unreadable bodies raise here.
    """
    headers = {'Accept': 'application/json', 'User-Agent': _USER_AGENT}
    try:
        reply = httpx.post(_web_base() + path, data=form, headers=headers, timeout=20)
    except httpx.HTTPError as exc:
        kind = type(exc).__name__
        raise OAuthError(
            _say(
                f'Không gọi được GitHub ({kind}). Kiểm tra mạng rồi thử lại.',
                f'Could not reach GitHub ({kind}). Check the network and try again.',
            )
        )
    code = reply.status_code
    if code >= 500:
        raise OAuthError(
            _say(
                f'GitHub đang lỗi phía họ ({code}). Thử lại sau ít phút.',
                f'GitHub is having an error on their side ({code}). Try again in a few minutes.',
            )
        )
    try:
        payload = reply.json()
    except ValueError:
        raise OAuthError(
            _say(
                f'GitHub trả về nội dung lạ ({code}).',
                f'GitHub sent an unexpected answer ({code}).',
            )
        )
    if isinstance(payload, dict):
        return payload
    return {}


# GitHub error codes that deserve a friendlier sentence than the raw description.
_KNOWN_ERRORS = (
    (
        'access_denied',
        'Bạn đã bấm từ chối trên GitHub. Bấm Đăng nhập lần nữa nếu muốn kết nối.',
        'You pressed Cancel on GitHub. Press Sign in again to connect.',
    ),
    (
        'expired_token',
        'Mã đã hết hạn. Bấm Đăng nhập lần nữa để lấy mã mới.',
        'The code expired. Press Sign in again for a new one.',
    ),
    (
        'device_flow_disabled',
        'GitHub App của Naota chưa bật Device Flow.',
        'The Naota GitHub App does not have Device Flow enabled.',
    ),
    (
        'incorrect_client_credentials',
        'GitHub không nhận Client ID của Naota.',
        'GitHub does not recognise the Naota client id.',
    ),
)


def _explain(code: str, detail: str = '') -> str:
    for known, vietnamese, english in _KNOWN_ERRORS:
        if known == code:
            return _say(vietnamese, english)
    shown = detail or code
    return _say(f'GitHub từ chối đăng nhập: {shown}', f'GitHub refused the sign-in: {shown}')


def _describe(reply: Dict[str, Any]) -> str:
    return str(reply.get('error_description') or '')


def start() -> Dict[str, Any]:
    """Request a device code; return what the card displays (code, page to type it on, lifetime)."""
    if not available():
        raise OAuthError(
            _say(
                'Bản này chưa bật Đăng nhập bằng GitHub. Kết nối bằng token ở ngay bên dưới.',
                'Sign in with GitHub is not set up on this install. Connect with a token below.',
            )
        )
    grant = _send_form('/login/device/code', {'client_id': client_id()})
    if grant.get('error'):
        raise OAuthError(_explain(str(grant.get('error')), _describe(grant)))
    if not (grant.get('device_code') and grant.get('user_code')):
        raise OAuthError(
            _say(
                'Không xin được mã đăng nhập từ GitHub.',
                'Could not get a sign-in code from GitHub.',
            )
        )
    wait = max(1, int(grant.get('interval') or 5))
    lifetime = int(grant.get('expires_in') or 900)
    issued = time.time()
    fresh = dict(
        device_code=grant['device_code'],
        interval=wait,
        expires_at=issued + lifetime,
        next_at=issued + wait,
    )
    with _state_lock:
        _pending.clear()
        _pending.update(fresh)
    return dict(
        user_code=grant['user_code'],
        verification_uri=grant.get('verification_uri') or _DEFAULT_VERIFY_PAGE,
        interval=wait,
        expires_in=lifetime,
    )


def _push_back(
    device_code: str,
    now: float,
    *,
    gap: Optional[float] = None,
    interval: Optional[int] = None,
) -> None:
    # Delay the next real request, but only if this is still the same sign-in. Without `gap` the
    # wait is the stored interval (after `interval` replaced it, when given).
    with _state_lock:
        if _pending.get('device_code') != device_code:
            return
        if interval is not None:
            _pending['interval'] = interval
        _pending['next_at'] = now + (_pending['interval'] if gap is None else gap)


def _failed(message: str) -> Dict[str, Any]:
    return dict(status='error', error=message)


_WAITING = 'pending'


def _finish(result: Dict[str, Any]) -> Dict[str, Any]:
    # The sign-in is over (token, refusal or expiry): forget it, then report.
    cancel()
    return result


def poll() -> Dict[str, Any]:
    """Check once: {status: pending}, {status: done, token: {...}} or {status: error, error}.

    Calls that come before `next_at` answer pending without contacting GitHub, so a dashboard that
    polls quickly never triggers `slow_down`. The token dict is for the server only: the route saves
    it and never forwards it.
    """
    with _state_lock:
        flow = dict(_pending)
    if not flow:
        return _failed(_say('Chưa bắt đầu đăng nhập.', 'Sign-in has not started.'))
    checked_at = time.time()
    if checked_at > flow['expires_at']:
        return _finish(_failed(_explain('expired_token')))
    if checked_at < flow['next_at']:
        return dict(status=_WAITING)
    form = {
        'client_id': client_id(),
        'device_code': flow['device_code'],
        'grant_type': _DEVICE_GRANT_TYPE,
    }
    try:
        answer = _send_form(_TOKEN_PATH, form)
    except OAuthError:
        # A dropped connection while waiting does not end the sign-in; try again next poll.
        _push_back(flow['device_code'], checked_at, gap=flow['interval'])
        return dict(status=_WAITING)
    problem = str(answer.get('error') or '')
    if problem == 'authorization_pending':
        _push_back(flow['device_code'], checked_at)
        return dict(status=_WAITING)
    if problem == 'slow_down':
        slower = int(answer.get('interval') or flow['interval'] + 5)
        _push_back(flow['device_code'], checked_at, interval=slower)
        return dict(status=_WAITING)
    if problem:
        return _finish(_failed(_explain(problem, _describe(answer))))
    if not answer.get('access_token'):
        return dict(status=_WAITING)
    return _finish(dict(status='done', token=_token_fields(answer, checked_at)))


def _token_fields(answer: Dict[str, Any], now: float) -> Dict[str, Any]:
    lifetime = int(answer.get('expires_in') or 0)
    return dict(
        access_token=str(answer['access_token']),
        refresh_token=str(answer.get('refresh_token') or ''),
        expires_at=now + lifetime if lifetime else 0,
    )


def refresh(refresh_token: str) -> Optional[Dict[str, Any]]:
    """Renew an expiring token; None when GitHub says no and the person must sign in again."""
    if refresh_token:
        form = dict(client_id=client_id(), grant_type='refresh_token', refresh_token=refresh_token)
        try:
            answer = _send_form(_TOKEN_PATH, form)
        except OAuthError:
            answer = {}
        if answer.get('access_token') and not answer.get('error'):
            return _token_fields(answer, time.time())
    return None


def cancel() -> None:
    with _state_lock:
        _pending.clear()


def pending() -> bool:
    with _state_lock:
        return len(_pending) > 0
