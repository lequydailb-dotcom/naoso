"""Connect a Zalo Official Account through Zalo OAuth v4 (authorization code with PKCE).

Owners used to paste a refresh token taken from API Explorer on developers.zalo.me. Zalo now hands
out an OA's first token pair only through the regular redirect flow with a PKCE challenge, so this
module runs that flow against the owner's OWN Zalo app:

  1. `start()` receives the App ID, App secret key and OA secret key (missing ones are filled from
     the account being reconnected), creates a `code_verifier` with its S256 `code_challenge`, and
     returns the link to Zalo's permission page. The owner registers this Naota's callback address
     on the app once (Official Account, Callback URL); the form offers it ready to copy.
  2. An OA admin chooses the OA and approves. Zalo redirects the browser to
     `/zalo-oa/oauth/callback?code=...&oa_id=...&state=...`, and `callback()` swaps code plus
     verifier for an access/refresh token pair and asks Zalo which OA it belongs to.
  3. The dashboard polls `result()`. When it reports ready, `/zalo-oa/oauth/finish` stores the
     account with the new pair, or swaps the pair of the account being reconnected.

The app has to be the owner's: each Naota lives at its own address, Zalo requires the callback to be
registered on the app, and a public repository cannot ship an app secret.

Grants in progress are held in memory for 15 minutes under a random `state`; the code verifier is
never sent to the browser. Tokens stay here until `/finish` saves them encrypted, and `result()`
only ever reveals the OA id and name. A fresh refresh token is single use, like every Zalo OA
refresh token, so it goes directly to the account store.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx

import localefmt
import zalo_oa_bot

CALLBACK_PATH = '/zalo-oa/oauth/callback'
PERMISSION_URL = os.getenv('NAOTA_ZALO_OA_PERMISSION', 'https://oauth.zaloapp.com/v4/oa/permission')
TTL = 900  # seconds a started grant stays usable

_DEFAULT_LIFETIME_S = 90000.0
_STATE_BYTES = 24
_VERIFIER_CHARS = 64
_APP_KEYS = ('app_id', 'app_secret', 'oa_secret')

_grants_lock = threading.Lock()
_grants: dict[str, dict[str, Any]] = {}


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _expired_message() -> str:
    return _say(
        'Phiên cấp quyền đã hết hạn. Quay lại Naota bấm Cấp quyền bằng Zalo lần nữa.',
        'This grant expired. Go back to Naota and click Grant access with Zalo again.',
    )


def _drop_stale(now: float = 0.0) -> None:
    """Forget grants older than TTL."""
    cutoff = (now or time.time()) - TTL
    with _grants_lock:
        stale = [key for key, grant in _grants.items() if grant.get('created', 0) < cutoff]
        for key in stale:
            del _grants[key]


def _update(state: str, **fields) -> None:
    with _grants_lock:
        grant = _grants.get(state)
        if grant is not None:
            grant.update(fields)


def _fail(state: str, message: str) -> dict:
    """Record the grant as failed and return the matching answer."""
    _update(state, status='error', error=message)
    return {'ok': False, 'error': message}


def pkce_pair() -> tuple:
    """Return (code_verifier, code_challenge) for the S256 method Zalo v4 uses.

    The verifier is 64 unreserved characters (RFC 7636 allows 43 to 128); the challenge is the
    unpadded base64url form of its SHA-256 digest.
    """
    verifier = secrets.token_urlsafe(48)[:_VERIFIER_CHARS]
    hashed = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(hashed).rstrip(b'=').decode('ascii')
    return verifier, challenge


def permission_url(app_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    query = urlencode(
        [
            ('app_id', app_id),
            ('redirect_uri', redirect_uri),
            ('code_challenge', challenge),
            ('state', state),
        ]
    )
    return f'{PERMISSION_URL}?{query}'


def check_input(cr: dict) -> str:
    """Return the message to show when one of the three app keys is wrong, else ''."""
    problems = (
        (
            not str(cr.get('app_id') or '').isdigit(),
            'App ID phải là dãy số (trang Thông tin ứng dụng trên developers.zalo.me).',
            "The App ID must be digits (the app's info page on developers.zalo.me).",
        ),
        (
            not cr.get('app_secret'),
            'Còn thiếu App secret key.',
            'The App secret key is missing.',
        ),
        (
            not cr.get('oa_secret'),
            'Còn thiếu OA secret key (mục Webhook của app). Thiếu nó Naota không kiểm được chữ ký '
            'tin Zalo gửi tới, nên bot không chạy.',
            "The OA secret key is missing (the app's Webhook section). Without it Naota cannot "
            'check the signature of what Zalo sends, so the bot will not run.',
        ),
    )
    for failed, vi, en in problems:
        if failed:
            return _say(vi, en)
    return ''


def start(
    credentials,
    redirect_uri: str,
    brain: str = '',
    label: str = '',
    account_id: str = '',
    stored: str = '',
) -> dict:
    """Begin a grant: {"ok", "url", "state", "redirect_uri"}, or {"ok": False, "error"}.

    `credentials` is the owner's input ("<App ID> <App secret key> <OA secret key>" in any layout
    `zalo_oa_bot.split_credentials` understands). `stored` is the saved secret of an account being
    reconnected and supplies any key the owner did not retype.
    """
    keys = zalo_oa_bot.split_credentials(credentials)
    saved = zalo_oa_bot.split_credentials(stored) if stored else {}
    for name in _APP_KEYS:
        if not keys.get(name):
            keys[name] = saved.get(name, '')
    problem = check_input(keys)
    if problem:
        return {'ok': False, 'error': problem}
    if not str(redirect_uri or '').startswith('https://'):
        message = _say(
            'Zalo chỉ trả về địa chỉ HTTPS. Mở Naota bằng tên miền HTTPS rồi bấm lại.',
            'Zalo only sends you back to an HTTPS address. Open Naota through its HTTPS domain and '
            'click again.',
        )
        return {'ok': False, 'error': message}

    _drop_stale()
    state = secrets.token_urlsafe(_STATE_BYTES)
    verifier, challenge = pkce_pair()
    grant: dict[str, Any] = {name: keys[name] for name in _APP_KEYS}
    grant.update(
        created=time.time(),
        status='pending',
        verifier=verifier,
        redirect_uri=redirect_uri,
        brain=str(brain or ''),
        label=str(label or ''),
        account_id=str(account_id or ''),
        error='',
        oa_id='',
        oa_name='',
        credentials={},
    )
    with _grants_lock:
        _grants[state] = grant
    return {
        'ok': True,
        'state': state,
        'url': permission_url(keys['app_id'], redirect_uri, challenge, state),
        'redirect_uri': redirect_uri,
    }


def _zalo_reason(body: dict, status_code: int) -> str:
    for field in ('error_description', 'message', 'error_reason', 'error'):
        if body.get(field):
            return str(body[field])
    return f'HTTP {status_code}'


async def exchange_code(client, app_id: str, app_secret: str, code: str, verifier: str) -> dict:
    """Swap an authorization code for the first token pair.

    The answer has the same shape as `zalo_oa_bot.refresh_tokens`. Codes are single use and short
    lived, so a failure is not retried.
    """
    form = {
        'code': str(code or ''),
        'app_id': str(app_id or ''),
        'grant_type': 'authorization_code',
        'code_verifier': str(verifier or ''),
    }
    try:
        reply = await client.post(
            zalo_oa_bot.OAUTH_URL, headers={'secret_key': str(app_secret or '')}, data=form
        )
        try:
            body = reply.json() or {}
        except Exception:
            body = {}
    except Exception as exc:
        return {
            'ok': False,
            'error': _say(f'Không nối được Zalo: {exc}', f'Could not reach Zalo: {exc}'),
        }

    access, refresh = body.get('access_token'), body.get('refresh_token')
    if not (access and refresh):
        reason = _zalo_reason(body, reply.status_code)
        vi = (
            f'Zalo không đổi được mã cấp quyền ({reason}). Thường do App secret key không khớp '
            'App ID, hoặc mã đã quá hạn vài phút. Bấm Cấp quyền bằng Zalo lần nữa.'
        )
        en = (
            f'Zalo could not exchange the grant code ({reason}). Usually the App secret key does '
            'not match the App ID, or the code is a few minutes old. Click Grant access with Zalo '
            'again.'
        )
        return {'ok': False, 'error': _say(vi, en)}

    try:
        lifetime = float(body.get('expires_in') or _DEFAULT_LIFETIME_S)
    except Exception:
        lifetime = _DEFAULT_LIFETIME_S
    return {
        'ok': True,
        'access_token': str(access),
        'refresh_token': str(refresh),
        'expires_at': time.time() + lifetime,
    }


def _settled_answer(grant: dict) -> dict:
    """Answer for a callback that arrives after the grant already finished (page reloaded)."""
    return {
        'ok': grant.get('status') == 'ready',
        'oa_id': grant.get('oa_id', ''),
        'oa_name': grant.get('oa_name', ''),
        'error': grant.get('error', ''),
    }


def _full_credentials(grant: dict, tokens: dict, oa_id: str) -> dict:
    creds = dict.fromkeys(zalo_oa_bot._FIELDS, '')
    for name in _APP_KEYS:
        creds[name] = grant[name]
    creds['access_token'] = tokens['access_token']
    creds['refresh_token'] = tokens['refresh_token']
    creds['expires_at'] = tokens['expires_at']
    creds['oa_id'] = str(oa_id or '')
    return creds


async def callback(
    state: str,
    code: str,
    oa_id: str = '',
    error: str = '',
    error_description: str = '',
    client=None,
) -> dict:
    """Handle Zalo's redirect: {"ok", "oa_id", "oa_name"} or {"ok": False, "error"}.

    The dashboard sees the same outcome by polling `result(state)`.
    """
    _drop_stale()
    state = str(state or '')
    with _grants_lock:
        grant = dict(_grants.get(state) or {})
    if not grant:
        return {'ok': False, 'error': _expired_message()}
    if grant.get('status') != 'pending':
        return _settled_answer(grant)
    if not code or error:
        denied = _say(
            'Zalo không trả mã cấp quyền. Có thể bạn đã bấm Huỷ.',
            'Zalo returned no grant code. You may have cancelled.',
        )
        return _fail(state, error_description or error or denied)

    # Claim the grant before the network call so a reloaded callback cannot spend the code twice.
    _update(state, status='exchanging')
    owns_client = client is None
    http = httpx.AsyncClient(timeout=httpx.Timeout(20.0)) if owns_client else client
    try:
        tokens = await exchange_code(
            http, grant['app_id'], grant['app_secret'], code, grant['verifier']
        )
        if not tokens.get('ok'):
            return _fail(state, tokens.get('error', ''))
        creds = _full_credentials(grant, tokens, oa_id)
        # The probe has no account id, so it uses the new access token as is and refreshes nothing.
        probe = zalo_oa_bot.ZaloOABot(
            zalo_oa_bot.dump_credentials(creds), '', None, giau_trang_thai=True
        )
        identity = await zalo_oa_bot.whoami(http, probe)
    finally:
        if owns_client:
            await http.aclose()

    if identity.get('ok'):
        creds['oa_id'] = identity['username']
    if not creds['oa_id']:
        unknown = _say(
            'Zalo không cho biết OA nào vừa cấp quyền.', 'Zalo did not say which OA was granted.'
        )
        return _fail(state, identity.get('error') or unknown)

    oa_name = str(identity.get('bot_name') or '')
    _update(
        state,
        status='ready',
        oa_id=creds['oa_id'],
        oa_name=oa_name,
        credentials=creds,
        account_type=str(identity.get('account_type') or ''),
    )
    return {'ok': True, 'oa_id': creds['oa_id'], 'oa_name': oa_name}


def result(state: str) -> dict:
    """Polled by the dashboard: pending, ready or error, plus the OA. Tokens are never included."""
    _drop_stale()
    with _grants_lock:
        grant = _grants.get(str(state or ''))
        if not grant:
            expired = _say(
                'Phiên cấp quyền đã hết hạn, bấm Cấp quyền bằng Zalo lần nữa.',
                'This grant expired, click Grant access with Zalo again.',
            )
            return {'ok': False, 'status': 'expired', 'error': expired}
        # An exchange in flight still looks pending from the outside.
        shown = grant['status'] if grant['status'] != 'exchanging' else 'pending'
        return {
            'ok': True,
            'status': shown,
            'error': grant.get('error', ''),
            'app_id': grant['app_id'],
            'oa_id': grant.get('oa_id', ''),
            'oa_name': grant.get('oa_name', ''),
        }


def take(state: str) -> dict:
    """A copy of the grant for `/zalo-oa/oauth/finish` once it is ready, else {}."""
    _drop_stale()
    with _grants_lock:
        grant = _grants.get(str(state or ''))
        ready = bool(grant) and grant.get('status') == 'ready'
        return dict(grant) if ready else {}


def forget(state: str) -> None:
    with _grants_lock:
        _grants.pop(str(state or ''), None)
