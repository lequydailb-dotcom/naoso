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
_device_session = {}  # account 1's device code sign-in in progress
_browser_pending = {}  # browser sign-in: verifier and state kept between start and paste
_extra_device_sessions: dict = {}  # extra account key -> its device code sign-in

# Only one thread may spend account 1's refresh token at a time: OpenAI answers
# the second spender "already used". Whoever waited re-reads the saved result.
_account_one_refresh = threading.Lock()

# The same guard for extra accounts, whose tokens sit in their own Codex login
# folder (never in model settings). The bot Responses API reads that file as is,
# without choosing a CODEX_HOME or refreshing by itself.
_extra_account_refresh = threading.Lock()


# ---- small helpers ----


_TEXT_FIELDS = ('access_token', 'refresh_token', 'id_token', 'account_id', 'plan')


def _empty() -> dict:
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


def _decode_jwt_claims(jwt: str) -> dict:
    """The payload of a JWT, unverified; {} for anything that is not one."""
    try:
        segment = jwt.split('.')[1]
        segment += '=' * (-len(segment) % 4)
        return json.loads(base64.urlsafe_b64decode(segment.encode('utf-8')))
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


def _codex_auth_path() -> Path:
    """The auth.json Codex CLI uses, under CODEX_HOME when set (as Codex resolves it)."""
    home = os.getenv('CODEX_HOME')
    return (Path(home) if home else Path.home() / '.codex') / 'auth.json'


def doc_codex_auth() -> dict:
    """Codex CLI's token block from disk; {} when the file is absent, unreadable or odd."""
    try:
        on_disk = json.loads(_codex_auth_path().read_text(encoding='utf-8'))
    except Exception:
        return {}
    if not isinstance(on_disk, dict):
        return {}
    tokens = on_disk.get('tokens')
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


def _disk_pair_is_newer(disk, ours):
    """Whether the pair in ~/.codex/auth.json was issued after the one Naota holds.

    A different refresh token on disk once meant "Codex rotated, take it". It
    can just as well mean Naota refreshed (bots, images, voice and the model
    list all go through valid_creds) and saved only to settings, leaving on
    disk the refresh token it had just spent. Copying that dead token back
    over the live one signed both Naota and Codex out ("refresh token was
    already used"). The access tokens settle it: the one expiring later was
    issued later. If the disk token cannot be read, the disk wins as before.
    """
    disk_expiry = _decode_jwt_claims((disk or {}).get('access_token') or '').get('exp')
    if not disk_expiry:
        return True
    held = ours or {}
    held_expiry = _decode_jwt_claims(held.get('access_token') or '').get('exp')
    try:
        disk_deadline = float(disk_expiry)
        if held_expiry:
            return disk_deadline >= float(held_expiry)
        # No readable exp on our side: compare with the stored deadline (exp minus 60 s).
        return disk_deadline - 60 >= float(held.get('expires_at') or 0)
    except (TypeError, ValueError):
        return True


def _bridge_to_codex_file(block, access_token, account_id):
    """Write Naota's pair to ~/.codex/auth.json through a temp file and a rename, so a
    Codex process never reads it half written."""
    destination = _codex_auth_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    document = _auth_file_payload(
        block.get('id_token', ''), access_token, block.get('refresh_token', ''), account_id
    )
    temporary = destination.with_name(destination.name + '.naota-tmp')
    temporary.write_text(json.dumps(document), encoding='utf-8')
    os.replace(temporary, destination)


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


def _nhan_token_tu_codex(disk):
    """Take Codex CLI's newer pair (it rotated the refresh token) into settings.json;
    otherwise the settings copy stays dead and every later turn fails the same way."""
    fields = {name: _stripped(disk, name) for name in ('access_token', 'refresh_token')}
    fields.update(id_token=_stripped(disk, 'id_token'), account=_stripped(disk, 'account_id'))
    deadline = _expiry_from_jwt(fields['access_token'])

    def adopt(previous):
        return _merged_block(
            previous,
            fields['access_token'],
            fields['refresh_token'],
            fields['id_token'],
            fields['account'],
            deadline,
        )

    return _rewrite_block(adopt)


def _save_tokens(reply):
    """Save an /oauth/token reply into settings.json. A refresh that hands out no new
    refresh token keeps the previous one."""

    def build(previous):
        seconds = int(reply.get('expires_in') or 3600)
        get = reply.get
        new_pair = (get('access_token', ''), get('refresh_token', ''), get('id_token', ''))
        return _merged_block(previous, *new_pair, '', time.time() + seconds - 60)

    _rewrite_block(build)


def _exchange(code, verifier, redirect_uri=REDIRECT_URI):
    """Trade an authorization code (plus its PKCE verifier) for tokens."""
    return _post_token_form(
        {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri,
            'client_id': CLIENT_ID,
            'code_verifier': verifier,
        }
    )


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


def _first_of(body, *names):
    """The first truthy value among several spellings of one field."""
    for name in names:
        if body.get(name):
            return body[name]
    return body.get(names[-1])


def start_device() -> dict:
    """Step 1: fetch a user code and the page where it is typed, for the frontend."""
    answer = _request_user_code().json()
    code = _first_of(answer, 'user_code', 'usercode', 'userCode')
    every = int(answer.get('interval') or 5)
    session = {
        'device_auth_id': _first_of(answer, 'device_auth_id', 'deviceAuthId'),
        'user_code': code,
        'interval': every,
        'ts': time.time(),
    }
    _device_session.clear()
    _device_session.update(session)
    return {'user_code': code, 'verification_uri': VERIFY_URL, 'interval': every, 'expires_in': 900}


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


def _expired(session) -> bool:
    return time.time() - session['ts'] > _SIGN_IN_WINDOW


def poll() -> dict:
    """Steps 2 and 3 for account 1, one poll at a time: pending, connected or error."""
    session = _device_session
    if not session:
        return _not_started()
    if _expired(session):
        session.clear()
        return _code_expired()
    outcome, granted = _check_device(session)
    if outcome is not None:
        return outcome
    try:
        _save_tokens(_exchange(granted['authorization_code'], granted['code_verifier']))
    except Exception as exc:
        return _exchange_failed(exc)
    session.clear()
    return _connected_main()


# ---- extra ChatGPT accounts (plan_accounts) ----
# The same device code flow, except the tokens land in that account's own
# auth.json (its CODEX_HOME) and never in settings. Codex refreshes them there,
# and account 1's slot in settings is left alone.


def start_device_for(account_key: str) -> dict:
    """A device code for an extra account; account 1's own pending sign-in, if any, is
    put back untouched afterwards."""
    account_one = dict(_device_session)
    try:
        shown = start_device()
        _extra_device_sessions[account_key] = dict(_device_session)
    finally:
        _device_session.clear()
        _device_session.update(account_one)
    return shown


def _write_extra_login(folder, reply):
    """Store a token reply as `<folder>/auth.json` for Codex; returns the id_token claims."""
    id_token = reply.get('id_token', '')
    identity = _decode_jwt_claims(id_token)
    auth = identity.get(_AUTH_CLAIM) or {}
    login_file = Path(folder) / 'auth.json'
    login_file.parent.mkdir(parents=True, exist_ok=True)
    document = _auth_file_payload(
        id_token,
        reply.get('access_token', ''),
        reply.get('refresh_token', ''),
        auth.get('chatgpt_account_id', ''),
    )
    login_file.write_text(json.dumps(document), encoding='utf-8')
    try:
        os.chmod(login_file, 0o600)
    except OSError:
        pass  # Windows and some mounts do not do POSIX modes
    return identity


def poll_for(account_key: str, folder) -> dict:
    """One poll for an extra account; once signed in, Codex finds `<folder>/auth.json`."""
    session = _extra_device_sessions.get(account_key)
    if not session:
        return _not_started()
    if _expired(session):
        _extra_device_sessions.pop(account_key, None)
        return _code_expired()
    outcome, granted = _check_device(session)
    if outcome is not None:
        return outcome
    try:
        reply = _exchange(granted['authorization_code'], granted['code_verifier'])
        identity = _write_extra_login(folder, reply)
    except Exception as exc:
        return _exchange_failed(exc)
    _extra_device_sessions.pop(account_key, None)
    plan = (identity.get(_AUTH_CLAIM) or {}).get('chatgpt_plan_type', '')
    return {'status': 'connected', 'plan': plan, 'email': identity.get('email') or ''}


# ---- flow B: browser, authorization code with PKCE ----


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _gen_pkce() -> tuple[str, str]:
    """New PKCE material, RFC 7636 S256: (code_verifier, code_challenge)."""
    secret = _b64url(secrets.token_bytes(64))
    digest = hashlib.sha256(secret.encode('ascii')).digest()
    return secret, _b64url(digest)


def start_browser() -> dict:
    """The /oauth/authorize URL, built the way Codex CLI builds it, with the verifier and
    state kept for the paste step. Returns {authorize_url, redirect_uri}."""
    code_verifier, code_challenge = _gen_pkce()
    expected_state = secrets.token_urlsafe(24)
    query = [
        ('response_type', 'code'),
        ('client_id', CLIENT_ID),
        ('redirect_uri', BROWSER_REDIRECT_URI),
        ('scope', BROWSER_SCOPE),
        ('code_challenge', code_challenge),
        ('code_challenge_method', 'S256'),
        ('id_token_add_organizations', 'true'),
        ('codex_cli_simplified_flow', 'true'),
        ('state', expected_state),
        ('originator', 'codex_cli_rs'),
    ]
    remembered = {'verifier': code_verifier, 'state': expected_state, 'ts': time.time()}
    _browser_pending.clear()
    _browser_pending.update(remembered)
    return {
        'authorize_url': f'{OAUTH_AUTHORIZE_URL}?{urlencode(query)}',
        'redirect_uri': BROWSER_REDIRECT_URI,
    }


def finish_browser(callback) -> dict:
    """Read the pasted redirect URL (or a bare code), verify the state, trade the code for
    tokens. Returns connected or error."""
    session = _browser_pending
    if not session:
        return _fail(
            localefmt.chu(
                'Chưa bắt đầu đăng nhập bằng trình duyệt.', 'Browser sign-in has not started.'
            )
        )
    if _expired(session):
        session.clear()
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

        auth_code, returned_state, denied = first('code'), first('state'), first('error')
        if denied:
            return _fail(
                localefmt.chu(f'OpenAI trả lỗi: {denied}', f'OpenAI returned an error: {denied}')
            )
    else:
        auth_code = pasted  # the user pasted the code on its own

    if not auth_code:
        return _fail(
            localefmt.chu(
                "Không tìm thấy 'code' trong đường dẫn dán vào.",
                "No 'code' found in the pasted link.",
            )
        )
    if returned_state and returned_state != session.get('state'):
        return _fail(
            localefmt.chu(
                'State không khớp - đăng nhập lại cho chắc.',
                'State mismatch - sign in again to be safe.',
            )
        )
    try:
        _save_tokens(_exchange(auth_code, session['verifier'], redirect_uri=BROWSER_REDIRECT_URI))
    except Exception as exc:
        return _exchange_failed(exc)
    session.clear()
    return _connected_main()


# ---- valid credentials ----


def valid_creds() -> dict | None:
    """A working {access_token, account_id} for account 1, refreshing when expired.
    None when not connected.

    When the refresh fails and the old token is all we have, the result also
    carries ``stale=True``. Callers use it to avoid writing a dead pair over
    ~/.codex/auth.json; without it one failed refresh would break a healthy
    Codex CLI session on the machine.
    """
    current = _stored()
    if not (current.get('access_token') or current.get('refresh_token')):
        return None
    return _creds_if_fresh(current) or _refresh_account_one()


def _codex_rotated(disk, block) -> bool:
    """Codex CLI holds a different, newer pair for this same account."""
    on_disk = _stripped(disk, 'refresh_token')
    if not on_disk or on_disk == _stripped(block, 'refresh_token'):
        return False
    return _same_account(disk, block) and _disk_pair_is_newer(disk, block)


def _refresh_account_one():
    """The slow half of valid_creds, run under the lock."""
    with _account_one_refresh:
        # Another thread may have refreshed while this one waited.
        block = _stored()
        fresh = _creds_if_fresh(block)
        if fresh:
            return fresh
        # A newer pair on disk means Codex rotated and OpenAI revoked ours, so
        # refreshing ours would only fail into the stale branch. An older disk
        # pair is the one Naota just spent; adopting it would end the session.
        disk = doc_codex_auth()
        if _codex_rotated(disk, block):
            block = _nhan_token_tu_codex(disk)
            fresh = _creds_if_fresh(block)
            if fresh:
                return fresh
        spendable = block.get('refresh_token')
        if spendable:
            try:
                _save_tokens(_refresh_grant(spendable))
                renewed = cfgmod.read_settings()['model']['openai_oauth']
                _mirror_refresh_to_codex(renewed, disk)
                return {
                    'access_token': renewed['access_token'],
                    'account_id': renewed.get('account_id', ''),
                }
            except Exception:
                pass  # the stale pair below is still better than nothing
        if not block.get('access_token'):
            return None
        stale = {'access_token': block['access_token'], 'account_id': block.get('account_id', '')}
        stale['stale'] = True
        return stale


def _mirror_refresh_to_codex(block, disk):
    """After Naota refreshes, the disk still holds the refresh token it just
    spent. Write the new pair there right away so a Codex turn never refreshes
    with the spent one. Only over Naota's own bridged pair for the same
    account: an empty disk is left to write_codex_auth, and another account's
    `codex login` is never touched."""
    if not (disk or {}).get('refresh_token'):
        return
    if not _same_account(disk, block):
        return
    try:
        _bridge_to_codex_file(block, block.get('access_token', ''), block.get('account_id', ''))
    except Exception:  # noqa: BLE001 - write_codex_auth tries again on the next Codex turn
        pass


def valid_creds_for(account_key: str) -> dict | None:
    """Working ChatGPT OAuth credentials for one account of the Models list.

    Extra sign-ins live in STATE_DIR/accounts/<id>/codex/auth.json, so the
    owner can reorder them without touching account 1 in settings.json.
    Refreshes are serialised here and written atomically into that same Codex
    file; a failed refresh never falls back to another account.
    """
    import plan_accounts

    if account_key == plan_accounts.MAIN or not account_key:
        return valid_creds()
    login_folder = plan_accounts.home('openai-oauth', account_key, create=False)
    if not login_folder:
        return None
    auth_path = Path(login_folder) / 'auth.json'
    if auth_path.is_symlink():  # an auth file must never lead out of its own login folder
        return None

    with _extra_account_refresh:
        _, tokens = _read_login(auth_path)
        if still := _still_valid(tokens):
            return still
        spent = str(tokens.get('refresh_token') or '')
        if not spent:
            return None
        try:
            granted = _refresh_grant(spent)
            access = str(granted.get('access_token') or '')
            if access == '':
                return None

            # Codex CLI may have refreshed this login meanwhile. Its newer
            # session must not be replaced by one derived from a refresh
            # token it has already rotated away.
            document, latest = _read_login(auth_path)
            if str(latest.get('refresh_token') or '') != spent:
                return _still_valid(latest)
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
            _save_login_atomically(auth_path, document)
            return {'access_token': access, 'account_id': account}
        except Exception:
            # Swallow everything: tokens must never reach a log, and account 1 stays untouched.
            return None


def _read_login(auth_path):
    """(document, tokens) of an extra account's auth.json, or ({}, {}) when unusable."""
    try:
        document = json.loads(auth_path.read_text(encoding='utf-8'))
        tokens = document.get('tokens')
    except (OSError, ValueError, AttributeError):
        return {}, {}
    if isinstance(document, dict) and isinstance(tokens, dict):
        return document, tokens
    return {}, {}


def _still_valid(tokens):
    """Credentials from an extra login whose access token lives 75 s more, else None."""
    access_token = str(tokens.get('access_token') or '')
    if access_token == '':
        return None
    expiry = _decode_jwt_claims(access_token).get('exp')
    if expiry:
        try:
            ending = float(expiry) <= time.time() + 75
        except (TypeError, ValueError):
            return None
        if ending:
            return None
    return {'access_token': access_token, 'account_id': str(tokens.get('account_id') or '')}


def _save_login_atomically(auth_path, document):
    """Replace auth.json through an owner-only temp file that is fsynced first."""
    temporary = auth_path.with_name('auth.json.tmp-' + secrets.token_hex(8))
    try:
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(document, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, auth_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def write_codex_auth() -> bool:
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
        if disk_refresh != _stripped(block, 'refresh_token') and _disk_pair_is_newer(disk, block):
            _nhan_token_tu_codex(disk)
            return True
        # An older disk pair is one Naota already spent; it gets overwritten below.
    usable = valid_creds() or {}
    if not usable.get('access_token') or usable.get('stale'):
        return False
    block = _stored()
    try:
        _bridge_to_codex_file(block, usable['access_token'], usable.get('account_id', ''))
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


def _list_models_backend(credentials):
    """Fallback for older Codex CLI builds that lack app-server ``model/list``."""
    token = (credentials or {}).get('access_token')
    if not token:
        return None
    headers = {'Authorization': f'Bearer {token}'}
    if credentials.get('account_id'):
        headers['chatgpt-account-id'] = credentials['account_id']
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


def list_models(account_key: str | None = None) -> list | None:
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


def disconnect() -> None:
    def forget(previous):
        # Delete the pair bridged into Codex as well, or "Disconnect" would only
        # clear settings while `codex exec` kept using the account the user
        # believes is gone. Only when the file really is Naota's: deleting a
        # machine's own `codex login` would lose a session we cannot rebuild.
        disk = doc_codex_auth()
        if disk and _is_naota_pair(disk, previous):
            try:
                bridged = _codex_auth_path()
                bridged.unlink()
            except Exception:
                pass
        return _empty()

    _rewrite_block(forget)
    for session in (_device_session, _browser_pending):
        session.clear()


def status() -> dict:
    block = _stored()
    return {
        'connected': bool(block.get('access_token') or block.get('refresh_token')),
        'account_id': block.get('account_id', ''),
        'plan': block.get('plan', ''),
    }
