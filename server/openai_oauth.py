"""Sign in to ChatGPT with OAuth so a Plus/Pro plan can stand in for an API key.

Both flows below use Codex CLI's public client id and its token endpoint, so the
tokens they produce are the same kind Codex itself holds.

Device code (the default, works on a VPS with no browser)
    1. Ask /api/accounts/deviceauth/usercode for a short user code and show it.
       The user types it at https://auth.openai.com/codex/device.
    2. Poll /api/accounts/deviceauth/token. 403 or 404 means "not yet"; a 200
       carries an authorization code plus the PKCE verifier.
    3. Trade that code at /oauth/token with the deviceauth/callback redirect.

Browser (for workspaces that disable device codes)
    The same authorize URL `codex login` opens. OpenAI then redirects to
    localhost:1455, which on a VPS nobody is listening on. The user copies the
    address bar (the page itself fails to load, which is fine) and pastes it
    back; we pull the code out and trade it. No port is ever bound.

The ChatGPT account id lives in the id_token claim
"https://api.openai.com/auth" -> "chatgpt_account_id".

This is not an official integration for apps other than Codex and may break
when OpenAI changes things. Tokens are kept in settings.json, which is not
committed.

Sharing ~/.codex/auth.json with Codex CLI
    Codex rotates its refresh token on its own, and OpenAI revokes a refresh
    token the moment it is used. If Naota and Codex both keep a copy, whoever
    rotates second is holding a dead token. An earlier version overwrote the
    file on every chat turn and refreshed from its own copy, so the two sides
    drifted apart until a failed refresh handed back an expired pair and that
    pair was written over Codex's good one: both sides were signed out with
    "your refresh token was already used" (see test_connect_health).

    The rules now: read the file before writing it. A newer pair on disk is
    pulled into settings instead of overwritten. A pair for a different
    account (someone ran `codex login` by hand) is never touched. A failed
    refresh writes nothing. Naota still refreshes on its own when it is the
    only holder, because image generation and voice use this token without
    going through Codex.
"""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

import codex_models
import config as cfgmod
import localefmt

PROVIDER = 'openai-oauth'  # id of this card in the Models list and in plan_accounts
CLIENT_ID = 'app_EMoamEEZ73f0CkXaXp7hrann'
AUTH_BASE = 'https://auth.openai.com'
DEVICE_USERCODE_URL = f'{AUTH_BASE}/api/accounts/deviceauth/usercode'
DEVICE_TOKEN_URL = f'{AUTH_BASE}/api/accounts/deviceauth/token'
OAUTH_TOKEN_URL = f'{AUTH_BASE}/oauth/token'
OAUTH_AUTHORIZE_URL = f'{AUTH_BASE}/oauth/authorize'
REDIRECT_URI = f'{AUTH_BASE}/deviceauth/callback'
VERIFY_URL = f'{AUTH_BASE}/codex/device'

# OpenAI only accepts the loopback redirect Codex CLI registered (port 1455).
# Nothing listens there; it only shapes the URL the user pastes back.
BROWSER_REDIRECT_URI = 'http://localhost:1455/auth/callback'

# Exactly the scopes Codex CLI 0.172.0 requests. Dropping the two
# api.connectors.* entries hides the user's chatgpt.com apps and connectors
# from Codex turns for anyone who signed in through the browser flow.
BROWSER_SCOPE = 'openid profile email offline_access api.connectors.read api.connectors.invoke'

UA = 'naota/0.3 (+device-auth)'

# The claim inside id_token that names the ChatGPT account and plan.
_AUTH_CLAIM = 'https://api.openai.com/auth'

# A pending sign-in (device code or browser) is abandoned after this long.
_SIGN_IN_WINDOW = 15 * 60

# How many times we ask for a device code before giving up.
_USERCODE_TRIES = 3

# Only one admin signs in at a time, so the pending flows can live in memory.
_pending = {}  # device code flow for account 1
_browser_pending = {}  # browser flow: verifier and state between start and paste
_pending_acc: dict = {}  # device code flow per extra account key

# Serialises refreshes of account 1. Two threads spending the same refresh
# token means the second is told "already used"; the waiter instead re-reads
# what the first one saved.
_MAIN_REFRESH_LOCK = threading.Lock()

# Same idea for extra accounts. Their tokens live in the account's own Codex
# login folder, never in model settings, and the bot Responses API reads them
# directly (it does not pick a CODEX_HOME or refresh on its own).
_EXTRA_CREDS_LOCK = threading.Lock()


# ---- small helpers ----


_TEXT_FIELDS = ('access_token', 'refresh_token', 'id_token', 'account_id', 'plan')


def _empty():
    """A signed-out token block, with every field present."""
    blank = dict.fromkeys(_TEXT_FIELDS, '')
    blank['expires_at'] = 0
    return blank


def _rewrite_block(build):
    """Replace account 1's token block in settings.json with build(previous block)."""
    settings = cfgmod.read_settings()
    previous = settings['model'].get('openai_oauth') or {}
    settings['model']['openai_oauth'] = build(previous)
    cfgmod.write_settings(settings)
    return settings['model']['openai_oauth']


def _json_headers():
    return {'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': UA}


def _form_headers():
    return {'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': UA}


def _utc_stamp():
    """The `last_refresh` timestamp format Codex writes."""
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime())


def _decode_jwt_claims(token):
    try:
        body = token.split('.')[1]
        padded = body + '=' * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.encode('utf-8')))
    except Exception:
        return {}


def _auth_claim(id_token):
    return _decode_jwt_claims(id_token).get(_AUTH_CLAIM) or {}


def _stored():
    """Account 1's token block from settings.json (an empty dict when absent)."""
    return cfgmod.read_settings()['model'].get('openai_oauth') or {}


def _stripped(block, key):
    return (block.get(key) or '').strip()


def _creds_if_fresh(block):
    """Credentials from a settings block whose access token has not expired yet."""
    if block.get('access_token') and time.time() < (block.get('expires_at') or 0):
        return {'access_token': block['access_token'], 'account_id': block.get('account_id', '')}
    return None


def _auth_file_payload(id_token, access_token, refresh_token, account_id):
    """The auth.json document in the exact shape Codex CLI reads."""
    tokens = {
        'id_token': id_token,
        'access_token': access_token,
        'refresh_token': refresh_token,
        'account_id': account_id,
    }
    return {'OPENAI_API_KEY': None, 'tokens': tokens, 'last_refresh': _utc_stamp()}


def _post_token_form(form):
    """POST a form to /oauth/token and return the decoded reply (raises on HTTP errors)."""
    reply = httpx.post(OAUTH_TOKEN_URL, data=form, headers=_form_headers(), timeout=30)
    reply.raise_for_status()
    return reply.json()


def _refresh_grant(refresh_token):
    """Spend a refresh token and return the new token reply."""
    return _post_token_form(
        dict(grant_type='refresh_token', client_id=CLIENT_ID, refresh_token=refresh_token)
    )


# ---- the Codex CLI auth file ----


def _codex_auth_path():
    """Where Codex CLI keeps its session; honours CODEX_HOME like Codex does."""
    custom = os.getenv('CODEX_HOME')
    base = Path(custom) if custom else Path.home() / '.codex'
    return base / 'auth.json'


def doc_codex_auth():
    """The token block Codex CLI holds on disk, or {} if missing, unreadable or malformed."""
    try:
        document = json.loads(_codex_auth_path().read_text(encoding='utf-8'))
    except Exception:
        return {}
    tokens = document.get('tokens') if isinstance(document, dict) else None
    return tokens if isinstance(tokens, dict) else {}


def _expiry_from_jwt(access_token):
    """When an access token picked up from disk stops working, from its own `exp`.

    If the claim cannot be read we assume five minutes. Guessing long would
    have Naota call the API with a dead token and think it was signed out;
    guessing short costs at most one extra refresh.
    """
    try:
        claimed = _decode_jwt_claims(access_token or '').get('exp')
        deadline = float(claimed) - 60 if claimed else None
    except Exception:
        deadline = None
    return time.time() + 300 if deadline is None else deadline


def _same_account(disk, ours):
    """Whether the disk pair and Naota's pair belong to the same ChatGPT account.

    The machine may have run `codex login` with another account; that session
    is not ours to pull in or overwrite. If either side has no account id we
    treat it as a match, since files Naota writes always carry one.
    """
    disk_account = _stripped(disk, 'account_id')
    our_account = _stripped(ours, 'account_id')
    if disk_account and our_account:
        return disk_account == our_account
    return True


def _is_naota_pair(disk, ours):
    """Whether the disk file is the pair Naota bridged there.

    At least one non-empty field has to match. When Naota was never connected
    nothing matches, which is right: the file then belongs to the user.
    """
    for field in ('refresh_token', 'access_token', 'account_id'):
        value = _stripped(disk, field)
        if value and value == _stripped(ours, field):
            return True
    return False


def _disk_is_newer(dtok, o):
    """Whether the pair in ~/.codex/auth.json was issued after the one Naota holds.

    A different refresh token on disk once meant "Codex rotated, take it". It
    can just as well mean Naota refreshed (bots, images, voice and the model
    list all go through valid_creds) and saved only to settings, leaving on
    disk the refresh token it had just spent. Copying that dead token back
    over the live one signed both Naota and Codex out ("refresh token was
    already used"). The access tokens settle it: the one expiring later was
    issued later. If the disk token cannot be read, the disk wins as before.
    """
    disk_exp = _decode_jwt_claims((dtok or {}).get('access_token') or '').get('exp')
    if not disk_exp:
        return True
    ours = o or {}
    our_exp = _decode_jwt_claims(ours.get('access_token') or '').get('exp')
    try:
        if our_exp:
            return float(disk_exp) >= float(our_exp)
        return float(disk_exp) - 60 >= float(ours.get('expires_at') or 0)
    except (TypeError, ValueError):
        return True


def _write_codex_file(o, access_token, account_id):
    """Put Naota's pair into ~/.codex/auth.json atomically (temp file, then rename),
    so a Codex process reading it never sees a half-written file."""
    target = _codex_auth_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _auth_file_payload(
        o.get('id_token', ''), access_token, o.get('refresh_token', ''), account_id
    )
    staging = target.with_name(target.name + '.naota-tmp')
    staging.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(staging, target)


def _merged_block(previous, access, refresh, id_token, account, expires_at):
    """A settings block for a new pair. Missing refresh token, id_token, account
    or plan are carried over from the previous block."""
    id_token = id_token or previous.get('id_token', '')
    claim = _auth_claim(id_token)
    return {
        'access_token': access,
        'refresh_token': refresh or previous.get('refresh_token', ''),
        'id_token': id_token,
        'account_id': (
            account or claim.get('chatgpt_account_id', '') or previous.get('account_id', '')
        ),
        'plan': claim.get('chatgpt_plan_type', '') or previous.get('plan', ''),
        'expires_at': expires_at,
    }


def _nhan_token_tu_codex(dtok):
    """Codex CLI rotated its refresh token: adopt its newer pair into settings.json.

    Without this the copy in settings stays dead forever and every later turn
    repeats the same failure.
    """
    access = _stripped(dtok, 'access_token')
    return _rewrite_block(
        lambda previous: _merged_block(
            previous,
            access,
            _stripped(dtok, 'refresh_token'),
            _stripped(dtok, 'id_token'),
            _stripped(dtok, 'account_id'),
            _expiry_from_jwt(access),
        )
    )


def _save_tokens(tok):
    """Store a token reply in settings.json, keeping the old refresh token when
    a refresh did not hand out a new one."""

    def build(previous):
        lifetime = int(tok.get('expires_in') or 3600)
        return _merged_block(
            previous,
            tok.get('access_token', ''),
            tok.get('refresh_token', ''),
            tok.get('id_token', ''),
            '',
            time.time() + lifetime - 60,
        )

    _rewrite_block(build)


def _exchange(code, code_verifier, redirect_uri=REDIRECT_URI):
    grant = dict(
        grant_type='authorization_code',
        code=code,
        redirect_uri=redirect_uri,
        client_id=CLIENT_ID,
        code_verifier=code_verifier,
    )
    return _post_token_form(grant)


# ---- user-facing failures shared by the flows ----


def _fail(message):
    return {'status': 'error', 'error': message}


def _not_started():
    return _fail(localefmt.chu('Chưa bắt đầu đăng nhập.', 'Sign-in has not started.'))


def _code_expired():
    return _fail(
        localefmt.chu('Mã hết hạn (15 phút), thử lại.', 'The code expired (15 minutes), try again.')
    )


def _exchange_failed(exc):
    kind = type(exc).__name__
    return _fail(
        localefmt.chu(f'Đổi token lỗi: {kind}: {exc}', f'Token exchange failed: {kind}: {exc}')
    )


def _connected_main():
    block = _stored()
    return {
        'status': 'connected',
        'account_id': block.get('account_id', ''),
        'plan': block.get('plan', ''),
    }


# ---- flow A: device code ----


def _request_user_code():
    """POST for a device code, retrying slow or failing answers.

    OpenAI's endpoint here is often slow and now and then silent. A single
    20-second try left users watching a spinner and then reading a technical
    error ("quay vòng vòng đợi rất lâu, hên xui lắm mới hiện ra code").
    Retrying is harmless: each call only asks for a fresh code that is tied to
    no account yet, and an abandoned code simply expires.

    The final error names the real cause, because "no answer in time" and
    "OpenAI said no" call for different next steps.
    """
    failure = None
    for attempt in range(_USERCODE_TRIES):
        try:
            reply = httpx.post(
                DEVICE_USERCODE_URL,
                json={'client_id': CLIENT_ID},
                headers=_json_headers(),
                timeout=30,
            )
            if reply.status_code < 500:
                reply.raise_for_status()
                return reply
            failure = RuntimeError(
                localefmt.chu(
                    f'OpenAI đang lỗi phía họ ({reply.status_code}). Thử lại sau ít phút.',
                    f'OpenAI is having an error on their side ({reply.status_code}). '
                    'Try again in a few minutes.',
                )
            )
        except httpx.TimeoutException:
            failure = TimeoutError(
                localefmt.chu(
                    'OpenAI không trả lời kịp. Mạng chậm hoặc phía họ đang quá tải, '
                    'bấm Đăng nhập lần nữa.',
                    'OpenAI did not answer in time. The network is slow or they are overloaded, '
                    'press Sign in again.',
                )
            )
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            prefix = localefmt.chu(
                f'OpenAI từ chối yêu cầu ({status_code}): ',
                f'OpenAI refused the request ({status_code}): ',
            )
            raise RuntimeError(prefix + f'{exc.response.text[:200]}') from exc
        if attempt < _USERCODE_TRIES - 1:
            # back off 1.5 s then 3 s: at most 4.5 s of extra waiting in total
            time.sleep(1.5 * (attempt + 1))
    raise failure or RuntimeError(
        localefmt.chu(
            'Không xin được mã đăng nhập từ OpenAI.', 'Could not get a sign-in code from OpenAI.'
        )
    )


def start_device():
    """Step 1: get a user code and where to type it, for the frontend to show."""
    body = _request_user_code().json()
    device_id = body.get('device_auth_id') or body.get('deviceAuthId')
    user_code = body.get('user_code') or body.get('usercode') or body.get('userCode')
    interval = int(body.get('interval') or 5)
    _pending.clear()
    _pending.update(
        {
            'device_auth_id': device_id,
            'user_code': user_code,
            'interval': interval,
            'ts': time.time(),
        }
    )
    return {
        'user_code': user_code,
        'verification_uri': VERIFY_URL,
        'interval': interval,
        'expires_in': 900,
    }


def _check_device(session):
    """Ask once whether the user finished typing the code.

    Returns (outcome, None) when this poll ends here (still waiting, or an
    error), or (None, reply_body) once OpenAI hands out the authorization code.
    """
    try:
        reply = httpx.post(
            DEVICE_TOKEN_URL,
            json={'device_auth_id': session['device_auth_id'], 'user_code': session['user_code']},
            headers=_json_headers(),
            timeout=20,
        )
    except Exception as exc:
        return {'status': 'pending', 'note': f'{type(exc).__name__}'}, None
    if reply.status_code in (403, 404):
        return {'status': 'pending'}, None
    if reply.status_code != 200:
        return _fail(f'{reply.status_code}: {reply.text[:200]}'), None
    body = reply.json()
    if not body.get('authorization_code') or not body.get('code_verifier'):
        return {'status': 'pending'}, None
    return None, body


def poll():
    """Steps 2 and 3, one poll: pending, connected or error."""
    if not _pending:
        return _not_started()
    if time.time() - _pending['ts'] > _SIGN_IN_WINDOW:
        _pending.clear()
        return _code_expired()
    outcome, body = _check_device(_pending)
    if outcome is not None:
        return outcome
    try:
        _save_tokens(_exchange(body['authorization_code'], body['code_verifier']))
    except Exception as exc:
        return _exchange_failed(exc)
    _pending.clear()
    return _connected_main()


# ---- extra ChatGPT accounts (plan_accounts) ----
# The same device code flow, except the tokens land in that account's own
# auth.json (its CODEX_HOME) and never in settings. Codex refreshes them there,
# and account 1's slot in settings is left alone.


def start_device_for(key: str) -> dict:
    """Get a device code for an extra account without disturbing a pending
    sign-in of account 1."""
    saved = dict(_pending)
    try:
        shown = start_device()
        _pending_acc[key] = dict(_pending)
    finally:
        _pending.clear()
        _pending.update(saved)
    return shown


def poll_for(key: str, folder) -> dict:
    """One poll for an extra account; on success write `<folder>/auth.json` for Codex."""
    session = _pending_acc.get(key)
    if not session:
        return _not_started()
    if time.time() - session['ts'] > _SIGN_IN_WINDOW:
        _pending_acc.pop(key, None)
        return _code_expired()
    outcome, body = _check_device(session)
    if outcome is not None:
        return outcome
    try:
        tok = _exchange(body['authorization_code'], body['code_verifier'])
        id_token = tok.get('id_token', '')
        claims = _decode_jwt_claims(id_token)
        claim = claims.get(_AUTH_CLAIM) or {}
        target = Path(folder) / 'auth.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = _auth_file_payload(
            id_token,
            tok.get('access_token', ''),
            tok.get('refresh_token', ''),
            claim.get('chatgpt_account_id', ''),
        )
        target.write_text(json.dumps(payload), encoding='utf-8')
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except Exception as exc:
        return _exchange_failed(exc)
    _pending_acc.pop(key, None)
    return {
        'status': 'connected',
        'plan': claim.get('chatgpt_plan_type', ''),
        'email': (claims.get('email') or ''),
    }


# ---- flow B: browser, authorization code with PKCE ----


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _gen_pkce():
    """A fresh (code_verifier, code_challenge) pair per RFC 7636 (S256)."""
    verifier = _b64url(secrets.token_bytes(64))
    return verifier, _b64url(hashlib.sha256(verifier.encode('ascii')).digest())


def start_browser():
    """Build the /oauth/authorize URL exactly as Codex CLI does and remember the
    verifier and state. Returns {authorize_url, redirect_uri} for the frontend."""
    verifier, challenge = _gen_pkce()
    state = secrets.token_urlsafe(24)
    query = [
        ('response_type', 'code'),
        ('client_id', CLIENT_ID),
        ('redirect_uri', BROWSER_REDIRECT_URI),
        ('scope', BROWSER_SCOPE),
        ('code_challenge', challenge),
        ('code_challenge_method', 'S256'),
        ('id_token_add_organizations', 'true'),
        ('codex_cli_simplified_flow', 'true'),
        ('state', state),
        ('originator', 'codex_cli_rs'),
    ]
    _browser_pending.clear()
    _browser_pending.update({'verifier': verifier, 'state': state, 'ts': time.time()})
    return {
        'authorize_url': f'{OAUTH_AUTHORIZE_URL}?{urlencode(query)}',
        'redirect_uri': BROWSER_REDIRECT_URI,
    }


def finish_browser(callback):
    """Take the redirect URL the user pasted (or a bare code), check the state
    and trade the code for tokens. Returns connected or error."""
    if not _browser_pending:
        return _fail(
            localefmt.chu(
                'Chưa bắt đầu đăng nhập bằng trình duyệt.', 'Browser sign-in has not started.'
            )
        )
    if time.time() - _browser_pending['ts'] > _SIGN_IN_WINDOW:
        _browser_pending.clear()
        return _fail(
            localefmt.chu(
                'Phiên hết hạn (15 phút), thử lại.', 'The session expired (15 minutes), try again.'
            )
        )
    pasted = (callback or '').strip()
    if not pasted:
        return _fail(localefmt.chu('Chưa dán đường dẫn callback.', 'No callback link was pasted.'))

    returned_state = None
    if pasted.startswith(('http://', 'https://')):
        query = parse_qs(urlparse(pasted).query)

        def first(name):
            return (query.get(name) or [None])[0]

        code, returned_state, denied = first('code'), first('state'), first('error')
        if denied:
            return _fail(
                localefmt.chu(f'OpenAI trả lỗi: {denied}', f'OpenAI returned an error: {denied}')
            )
    else:
        code = pasted  # the user pasted the code on its own

    if not code:
        return _fail(
            localefmt.chu(
                "Không tìm thấy 'code' trong đường dẫn dán vào.",
                "No 'code' found in the pasted link.",
            )
        )
    if returned_state and returned_state != _browser_pending.get('state'):
        return _fail(
            localefmt.chu(
                'State không khớp - đăng nhập lại cho chắc.',
                'State mismatch - sign in again to be safe.',
            )
        )
    try:
        tok = _exchange(code, _browser_pending['verifier'], redirect_uri=BROWSER_REDIRECT_URI)
        _save_tokens(tok)
    except Exception as exc:
        return _exchange_failed(exc)
    _browser_pending.clear()
    return _connected_main()


# ---- valid credentials ----


def valid_creds():
    """A working {access_token, account_id} for account 1, refreshing when expired.
    None when not connected.

    When the refresh fails and the old token is all we have, the result also
    carries ``stale=True``. Callers use it to avoid writing a dead pair over
    ~/.codex/auth.json; without it one failed refresh would break a healthy
    Codex CLI session on the machine.
    """
    block = _stored()
    if not block.get('access_token') and not block.get('refresh_token'):
        return None
    ready = _creds_if_fresh(block)
    if ready:
        return ready
    with _MAIN_REFRESH_LOCK:
        block = _stored()
        ready = _creds_if_fresh(block)
        if ready:
            return ready
        # Expired. First see whether Codex CLI already rotated for us: a newer
        # pair on disk means OpenAI revoked ours when it did, so refreshing
        # with ours is bound to fail and would push us into the stale path for
        # nothing. An older pair on disk is the one Naota itself just spent
        # (_disk_is_newer), and adopting it would kill the session.
        disk = doc_codex_auth()
        disk_refresh = _stripped(disk, 'refresh_token')
        rotated_by_codex = (
            disk_refresh
            and disk_refresh != _stripped(block, 'refresh_token')
            and _same_account(disk, block)
            and _disk_is_newer(disk, block)
        )
        if rotated_by_codex:
            block = _nhan_token_tu_codex(disk)
            ready = _creds_if_fresh(block)
            if ready:
                return ready
        refresh_token = block.get('refresh_token')
        if refresh_token:
            try:
                _save_tokens(_refresh_grant(refresh_token))
                block = cfgmod.read_settings()['model']['openai_oauth']
                _mirror_to_codex(block, disk)
                return {
                    'access_token': block['access_token'],
                    'account_id': block.get('account_id', ''),
                }
            except Exception:
                pass
        if block.get('access_token'):
            return {
                'access_token': block['access_token'],
                'account_id': block.get('account_id', ''),
                'stale': True,
            }
        return None


def _mirror_to_codex(o, dtok):
    """After Naota refreshes, the disk still holds the refresh token it just
    spent. Write the new pair there right away so a Codex turn never refreshes
    with the spent one. Only over Naota's own bridged pair for the same
    account: an empty disk is left to write_codex_auth, and another account's
    `codex login` is never touched."""
    if not (dtok or {}).get('refresh_token') or not _same_account(dtok, o):
        return
    try:
        _write_codex_file(o, o.get('access_token', ''), o.get('account_id', ''))
    except Exception:  # noqa: BLE001 - write_codex_auth retries on the next Codex turn
        pass


def valid_creds_for(account_key: str):
    """Working ChatGPT OAuth credentials for one account of the Models list.

    Extra sign-ins live in STATE_DIR/accounts/<id>/codex/auth.json, so the
    owner can reorder them without touching account 1 in settings.json.
    Refreshes are serialised here and written atomically into that same Codex
    file; a failed refresh never falls back to another account.
    """
    import plan_accounts

    if not account_key or account_key == plan_accounts.MAIN:
        return valid_creds()
    folder = plan_accounts.home('openai-oauth', account_key, create=False)
    if not folder:
        return None
    auth_path = Path(folder) / 'auth.json'
    if auth_path.is_symlink():  # never follow an auth file out of its own login folder
        return None

    def load():
        try:
            document = json.loads(auth_path.read_text(encoding='utf-8'))
            tokens = document.get('tokens')
            if isinstance(document, dict) and isinstance(tokens, dict):
                return document, tokens
        except (OSError, ValueError, AttributeError):
            pass
        return {}, {}

    def usable(tokens):
        access = str(tokens.get('access_token') or '')
        if not access:
            return None
        exp = _decode_jwt_claims(access).get('exp')
        if exp:
            try:
                expiring = float(exp) <= time.time() + 75
            except (TypeError, ValueError):
                return None
            if expiring:
                return None
        return {'access_token': access, 'account_id': str(tokens.get('account_id') or '')}

    def save_atomically(document):
        staging = auth_path.with_name('auth.json.tmp-' + secrets.token_hex(8))
        try:
            handle = os.open(str(staging), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                json.dump(document, out, ensure_ascii=False)
                out.flush()
                os.fsync(out.fileno())
            os.replace(staging, auth_path)
        finally:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass

    with _EXTRA_CREDS_LOCK:
        _, tokens = load()
        ready = usable(tokens)
        if ready:
            return ready
        spent = str(tokens.get('refresh_token') or '')
        if not spent:
            return None
        try:
            granted = _refresh_grant(spent)
            access = str(granted.get('access_token') or '')
            if not access:
                return None

            # Codex CLI may have refreshed this login meanwhile. Its newer
            # session must not be replaced by one derived from a refresh
            # token it has already rotated away.
            document, latest = load()
            if str(latest.get('refresh_token') or '') != spent:
                return usable(latest)
            previous_account = str(tokens.get('account_id') or '')
            claim = _auth_claim(str(granted.get('id_token') or ''))
            account = str(claim.get('chatgpt_account_id') or previous_account)
            if previous_account and account and previous_account != account:
                return None

            latest.update(
                {
                    'access_token': access,
                    'refresh_token': str(granted.get('refresh_token') or spent),
                    'id_token': str(granted.get('id_token') or latest.get('id_token') or ''),
                    'account_id': account,
                }
            )
            document['tokens'] = latest
            document['last_refresh'] = _utc_stamp()
            save_atomically(document)
            return {'access_token': access, 'account_id': account}
        except Exception:
            # Swallow everything: tokens must never reach a log, and account 1 stays untouched.
            return None


def write_codex_auth():
    """Keep the ChatGPT tokens in settings.json and ~/.codex/auth.json in step.
    Called on every chat turn.

    The device flow shares Codex's client id, so its tokens work in Codex and
    nobody has to run `codex login` (awkward on a headless VPS). Bridging no
    longer means blind overwriting, though; see the module docstring.

    Decisions, in order:
      - disk pair is another account     -> leave it, return False
      - disk pair is newer than ours     -> pull it into settings, return True
      - our token is stale (refresh died)-> write nothing, return False
      - otherwise                        -> write our pair
    """
    block = _stored()
    if not (block.get('access_token') or block.get('refresh_token')):
        return False  # Naota is not connected; the disk session belongs to the machine
    disk = doc_codex_auth()
    disk_refresh = _stripped(disk, 'refresh_token')
    if disk_refresh:
        if not _same_account(disk, block):
            return False
        if disk_refresh != _stripped(block, 'refresh_token') and _disk_is_newer(disk, block):
            _nhan_token_tu_codex(disk)
            return True
        # An older disk pair is one Naota already spent; it gets overwritten below.
    creds = valid_creds()
    if not creds or not creds.get('access_token') or creds.get('stale'):
        return False
    block = _stored()
    try:
        _write_codex_file(block, creds['access_token'], creds.get('account_id', ''))
    except Exception:
        return False
    return True


# ---- model list ----

# Only the Codex catalogue: it lists exactly the models Codex accepts. The
# generic /backend-api/models also returns plain ChatGPT models (gpt-5-mini,
# gpt-4o) that a Codex account refuses, which would make the picker lie. If
# this endpoint fails the caller falls back to the curated catalogue.
_CODEX_MODELS_URL = 'https://chatgpt.com/backend-api/codex/models'


def _model_id(entry):
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get('id') or entry.get('slug') or entry.get('model') or entry.get('name')
    return None


def _list_models_backend(creds):
    """Fallback for older Codex CLI builds that lack app-server ``model/list``."""
    if not creds or not creds.get('access_token'):
        return None
    headers = {'Authorization': f'Bearer {creds["access_token"]}'}
    if creds.get('account_id'):
        headers['chatgpt-account-id'] = creds['account_id']
    headers.update({'originator': 'codex_cli_rs', 'User-Agent': UA, 'Accept': 'application/json'})
    try:
        reply = httpx.get(_CODEX_MODELS_URL, headers=headers, timeout=20)
        if reply.status_code != 200:
            return None
        data = reply.json()
    except Exception:
        return None
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        entries = data.get('models')
        if entries is None:
            entries = data.get('data')
    else:
        entries = None
    if not entries:
        return None
    found = []
    for entry in entries:
        model_id = _model_id(entry)
        if model_id and not str(model_id).endswith('-pro'):
            found.append(str(model_id))
    return found or None


def list_models(account_key=None):
    """Live model ids straight from Codex; Naota pins no model versions.

    The main source is ``codex app-server`` ``model/list``, the same catalogue
    and account rights Codex's own picker uses. The direct backend endpoint is
    only kept for older Codex CLI builds.

    ``account_key`` picks the plan account to ask (see ``plan_accounts``).
    None asks whichever account a Codex run would use now
    (``plan_accounts.current``), so the picker shows the models of the account
    that will actually answer.

    This used to always ask account 1: it wrote account 1's tokens into the
    shared ~/.codex and queried the app-server there even with account 1
    (Free) switched off and a Plus account on, so every picker refresh put
    the Free list (3 models) back over the Plus one (10). An extra account is
    now asked in its own login folder and the shared folder is left alone.
    """
    import plan_accounts

    account = account_key
    if not account:
        account = plan_accounts.current(cfgmod.read_settings().get('model') or {}, PROVIDER)

    if account != plan_accounts.MAIN:
        if not plan_accounts.signed_in(PROVIDER, account):
            return None
        home = plan_accounts.home(PROVIDER, account)
        if not home:
            return None
        plan_accounts.prepare(PROVIDER, home)  # same config.toml a chat turn here would get
        catalogue = codex_models.list_models(codex_home=str(home))
        if catalogue and catalogue.get('models'):
            return catalogue['models']
        # Old Codex CLI without model/list: ask the backend with this same
        # account's token, never account 1's.
        return _list_models_backend(valid_creds_for(account))

    main_creds = valid_creds()
    if not (main_creds and main_creds.get('access_token')):
        return None
    # Naota signs in on its own, so bridge the tokens into Codex's store first;
    # the app-server then sees the right account even if `codex login` never ran.
    write_codex_auth()
    catalogue = codex_models.list_models()
    if catalogue and catalogue.get('models'):
        return catalogue['models']
    return _list_models_backend(main_creds)


# ---- disconnect and status ----


def disconnect():
    def forget(previous):
        # Delete the pair bridged into Codex as well, or "Disconnect" would only
        # clear settings while `codex exec` kept using the account the user
        # believes is gone. Only when the file really is Naota's: deleting a
        # machine's own `codex login` would lose a session we cannot rebuild.
        disk = doc_codex_auth()
        if disk and _is_naota_pair(disk, previous):
            try:
                _codex_auth_path().unlink()
            except Exception:
                pass
        return _empty()

    _rewrite_block(forget)
    _pending.clear()
    _browser_pending.clear()


def status():
    block = _stored()
    return {
        'connected': bool(block.get('access_token') or block.get('refresh_token')),
        'account_id': block.get('account_id', ''),
        'plan': block.get('plan', ''),
    }
