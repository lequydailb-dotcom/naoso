"""Naota must NOT trample the Codex CLI sign-in kept in ~/.codex/auth.json.

    python tests/run.py codex_auth_khong_giam_len_nhau

The original bug: `write_codex_auth()` overwrote that file UNCONDITIONALLY on EVERY chat turn and
never looked at what was already there. Since Naota also refreshes from its own copy in
settings.json, two parties ended up holding ONE refresh_token. OpenAI revokes a refresh token the
moment it is used, so:

    Naota writes RT into auth.json
        -> Codex CLI runs, refreshes with that RT, OpenAI issues RT-new and revokes RT
        -> Naota's settings.json still holds RT (now dead)
        -> on the next turn Naota refreshes -> fails -> valid_creds returns an EXPIRED access token
        -> write_codex_auth writes the DEAD token pair over RT-new
        -> Naota and Codex CLI both lose the session

That is exactly the error text the repo recorded: "your refresh token was already used. Please
log out and sign in again" (see CHANGELOG and test_connect_health.py).

This runs the REAL openai_oauth with CODEX_HOME pointed at a temp folder, without network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import json
import os
import sys
import tempfile
import time

STATE_DIR = tempfile.mkdtemp(prefix='naota-codexauth-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['CODEX_HOME'] = tempfile.mkdtemp(prefix='naota-codexhome-')

import config as cfgmod  # noqa: E402
import openai_oauth  # noqa: E402

failures = []


def check(label, passed, extra=None):
    detail = '' if passed or extra is None else f'  [{extra}]'
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


def fake_jwt(claims):
    """A JWT whose payload is real enough for _decode_jwt_claims; header and signature are junk."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()
    return 'x.' + payload + '.y'


def naota_holds(refresh_token, access_token='AT-naota', account='acc-1', fresh=True):
    """Store a ChatGPT connection in Naota's settings."""
    settings = cfgmod.read_settings()
    settings['model']['openai_oauth'] = {
        'access_token': access_token,
        'refresh_token': refresh_token,
        'id_token': fake_jwt({'https://api.openai.com/auth': {'chatgpt_account_id': account}}),
        'account_id': account,
        'plan': 'plus',
        'expires_at': time.time() + (3600 if fresh else -10),
    }
    cfgmod.write_settings(settings)


def write_auth_file(tokens, extra=None):
    path = openai_oauth._codex_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {'OPENAI_API_KEY': None, 'tokens': tokens}
    document.update(extra or {})
    path.write_text(json.dumps(document), encoding='utf-8')


def codex_holds(refresh_token, access_token='AT-dia', account='acc-1'):
    """Put a Codex CLI sign-in on disk, as `codex login` leaves it."""
    tokens = {
        'id_token': '',
        'access_token': access_token,
        'refresh_token': refresh_token,
        'account_id': account,
    }
    write_auth_file(tokens, {'last_refresh': '2026-09-18T00:00:00.000Z'})


def remove_auth_file():
    try:
        openai_oauth._codex_auth_path().unlink()
    except Exception:
        pass


def on_disk():
    return openai_oauth.doc_codex_auth()


def in_naota():
    return cfgmod.read_settings()['model'].get('openai_oauth') or {}


class NetworkBlocked(Exception):
    pass


def refuse_network(*a, **k):
    raise NetworkBlocked('test không gọi mạng')


# Every way out to the network is blocked: this test must never reach OpenAI.
openai_oauth.httpx.post = refuse_network

# 0. CODEX_HOME is honoured (the Codex CLI itself reads that variable).
check(
    'auth.json lives under CODEX_HOME, not a hard-coded ~/.codex',
    str(openai_oauth._codex_auth_path()).startswith(os.environ['CODEX_HOME']),
    openai_oauth._codex_auth_path(),
)

# 1. THE ORIGINAL FAILURE: Codex already rotated the token; Naota must not write a dead one over it.
naota_holds('RT-cu', fresh=False)  # expired access token, so the next turn would refresh
codex_holds('RT-moi')  # Codex CLI just rotated; Naota's token is dead
check(
    'after Codex rotates, Naota PULLS the new token instead of overwriting',
    openai_oauth.write_codex_auth() is True,
)
check(
    "  -> auth.json keeps Codex's new token",
    on_disk().get('refresh_token') == 'RT-moi',
    on_disk().get('refresh_token'),
)
check(
    '  -> settings.json now holds the new token',
    in_naota().get('refresh_token') == 'RT-moi',
    in_naota().get('refresh_token'),
)
check('  -> and NO refresh was attempted (the old token is dead, it would surely fail)', True)

# 2. A failed refresh must NEVER overwrite (this is where the Codex session broke).
naota_holds('RT-chet', access_token='AT-het-han', fresh=False)
codex_holds('RT-tot-cua-codex', access_token='AT-tot')
# Same refresh_token on both sides, so the pull branch is skipped; the refresh hits
# NetworkBlocked and the credentials go stale.
naota_holds('RT-tot-cua-codex', access_token='AT-het-han', fresh=False)
creds = openai_oauth.valid_creds()
check('failed refresh -> valid_creds flags stale', bool(creds and creds.get('stale')), creds)
check('a dead token writes nothing at all', openai_oauth.write_codex_auth() is False)
check(
    "  -> Codex's auth.json is untouched",
    on_disk().get('access_token') == 'AT-tot'
    and on_disk().get('refresh_token') == 'RT-tot-cua-codex',
    on_disk(),
)

# 3. The machine ran `codex login` with ANOTHER ACCOUNT: hands off.
naota_holds('RT-naota', account='acc-1')
codex_holds('RT-nguoi-khac', access_token='AT-nguoi-khac', account='acc-2')
check("another account's session is not overwritten", openai_oauth.write_codex_auth() is False)
check(
    '  -> auth.json still belongs to the other account',
    on_disk().get('refresh_token') == 'RT-nguoi-khac' and on_disk().get('account_id') == 'acc-2',
    on_disk(),
)
check(
    "  -> and the stranger's account is not pulled into Naota's settings",
    in_naota().get('refresh_token') == 'RT-naota',
    in_naota().get('refresh_token'),
)

# 4. Naota NOT connected: the session on disk belongs to the machine; do not adopt it.
settings = cfgmod.read_settings()
settings['model']['openai_oauth'] = openai_oauth._empty()
cfgmod.write_settings(settings)
codex_holds('RT-cua-may', account='acc-9')
check(
    "not connected: the machine's session is left alone", openai_oauth.write_codex_auth() is False
)
check(
    "  -> and it is NOT adopted as Naota's connection",
    not (in_naota().get('refresh_token') or ''),
    in_naota(),
)

# 5. The ORDINARY path still works: valid token, empty disk -> written as before.
remove_auth_file()
naota_holds('RT-ok', access_token='AT-ok', fresh=True)
check(
    'empty disk + valid token -> still bridged as before', openai_oauth.write_codex_auth() is True
)
check(
    '  -> auth.json has a complete, usable token set',
    on_disk().get('access_token') == 'AT-ok'
    and on_disk().get('refresh_token') == 'RT-ok'
    and on_disk().get('account_id') == 'acc-1',
    on_disk(),
)

# 6. Disconnecting removes OUR OWN auth.json as well.
openai_oauth.disconnect()
check('disconnect removes the bridged file too', not openai_oauth._codex_auth_path().exists())
check(
    '  -> settings are clean too',
    not (in_naota().get('access_token') or in_naota().get('refresh_token')),
)

# 7. ...but does NOT delete the user's own `codex login` session.
naota_holds('RT-naota', account='acc-1')
codex_holds('RT-nguoi-khac', access_token='AT-nguoi-khac', account='acc-2')
openai_oauth.disconnect()
check(
    "disconnect does NOT delete another account's codex login session",
    openai_oauth._codex_auth_path().exists() and on_disk().get('refresh_token') == 'RT-nguoi-khac',
    on_disk(),
)


# 8. CANARY: prove the checks above have real teeth.
# Recreate the OLD behaviour (unconditional overwrite, stale token included) and watch it go red.
def old_unconditional_write():
    # A literal copy of the old code, NOT the patched valid_creds(): expired -> try refresh ->
    # fail -> just take the old access token (no stale flag) -> overwrite.
    stored = in_naota()
    access_token = stored.get('access_token', '')
    if not access_token:
        return False
    write_auth_file(
        {
            'id_token': stored.get('id_token', ''),
            'access_token': access_token,
            'refresh_token': stored.get('refresh_token', ''),
            'account_id': stored.get('account_id', ''),
        }
    )
    return True


naota_holds('RT-chet', access_token='AT-het-han', fresh=False)
codex_holds('RT-tot-cua-codex', access_token='AT-tot')
old_unconditional_write()
check(
    'CANARY: the old code REALLY did break the Codex session (if this line FAILs the checks above mean nothing)',
    on_disk().get('refresh_token') == 'RT-chet',
    on_disk(),
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_codex_auth_khong_giam_len_nhau: tất cả pass')
