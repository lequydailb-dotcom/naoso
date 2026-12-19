"""Changing the admin account's password or login name.

Run offline with `python tests/run.py doi_mat_khau`.

The reported bug: on the Account page you typed a new login name and password, pressed Save, and
nothing happened. The dashboard was calling `/auth/setup` to CHANGE the password, but that route
is the PUBLIC first run path that creates the admin, so it must answer 400 "Đã có tài khoản" once
an account exists, exactly as designed. There was simply no route for changing it.

This file guards the new route (`/auth/password`) and four easy mistakes around it:

1. **Losing 2FA.** `cfg["auth"]` also carries the TOTP setup. Overwriting the whole block on a
   password change quietly turns two factor login off right when the owner thinks they tightened
   security.
2. **Old sessions live on.** Without revoking old sessions, the session the owner wanted to kick
   out (an office PC, someone else's browser) keeps working for another 30 days.
3. **Locking yourself out.** Revoking every session but forgetting to issue a new one for the
   machine doing the change throws the owner to the login screen right after Save.
4. **A back door through /settings.** The old `section=password` branch did not ask for the
   current password and accepted `full` scope API tokens, so one leaked token could take over the
   owner's account.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pwtest-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import totp  # noqa: E402

OLD_PW = 'matkhau123'
NEW_PW = 'matkhaumoi456'
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


client = TestClient(main.app)


def post_form(path, **fields):
    return client.post(path, data=fields)


def change(**fields):
    return post_form('/auth/password', **fields)


def fresh_account(user='admin', password=OLD_PW):
    """Reset the admin to a known login, drop every session and sign this client back in."""
    settings = c.read_settings()
    digest, salt = c.hash_password(password)
    settings['auth'] = {'username': user, 'password_hash': digest, 'salt': salt}
    c.write_settings(settings)
    c.clear_sessions()
    client.cookies.clear()
    post_form('/auth/login', username=user, password=password)


def between(text, start, end):
    """The slice of `text` from marker `start` up to marker `end`."""
    return text[text.index(start) : text.index(end)]


def read_dashboard(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


# -- 1. The reported bug itself: a change must take effect --
fresh_account()
reply = change(current_password=OLD_PW, username='quanly', password=NEW_PW)
check(
    'password and login name change returns ok',
    reply.status_code == 200 and reply.json().get('ok') is True,
)
check('the NEW password works', c.verify_password(NEW_PW) is True)
check('the OLD password no longer works', c.verify_password(OLD_PW) is False)
check('the login name was changed', c.read_settings()['auth']['username'] == 'quanly')

# Canary for the old bug: /auth/setup is the first run path and MUST refuse once an account
# exists. That refusal is correct; the bug was the dashboard calling it to change things.
setup_reply = post_form('/auth/setup', username='ke_la', password='chiemquyen123')
check(
    'CANARY: /auth/setup still refuses when an account exists (first run only)',
    setup_reply.status_code == 400,
)
check('and nothing was changed through it', c.verify_password('chiemquyen123') is False)

# -- 2. The current password is required --
fresh_account()
check(
    'wrong current password gives 401',
    change(current_password='sai', password=NEW_PW).status_code == 401,
)
check('and the password did NOT change', c.verify_password(OLD_PW) is True)
check('missing current password gives 401', change(password=NEW_PW).status_code == 401)
check(
    'a new password under 8 characters gives 400 (same bar as /auth/setup)',
    change(current_password=OLD_PW, password='ngan12').status_code == 400,
)
check('nothing to change gives 400', change(current_password=OLD_PW).status_code == 400)
check('after all the failed tries the password is untouched', c.verify_password(OLD_PW) is True)

# Changing only the login name (new password left blank) still needs the current password.
reply = change(current_password=OLD_PW, username='  sepca  ')
check('changing only the login name returns ok', reply.json().get('ok') is True)
check('the name is stripped of spaces', c.read_settings()['auth']['username'] == 'sepca')
check('the password stays when only the name changes', c.verify_password(OLD_PW) is True)

# -- 3. A password change must NOT drop 2FA --
fresh_account()
c.totp_set(secret=totp.sinh_secret(), enabled=True, recovery=totp.sinh_ma_khoi_phuc())
check('2FA is switched on for the test', c.totp_enabled() is True)
secret_before = c.totp_secret()
change(current_password=OLD_PW, password=NEW_PW)
check('CANARY: changing the password does NOT switch 2FA off', c.totp_enabled() is True)
check(
    'the TOTP secret is unchanged (no new scan in the Authenticator app)',
    c.totp_secret() == secret_before,
)
check('the recovery codes are unchanged', c.totp_recovery_left() == 10)
c.totp_tat()

# -- 4. Sessions: other machines are logged out, this one is kept --
fresh_account()
other_machine = c.new_session()
check('a session for another machine is set up', c.valid_session(other_machine) is True)
reply = change(current_password=OLD_PW, password=NEW_PW)
check(
    "CANARY: the OTHER machine's session is revoked (else a change evicts nobody)",
    c.valid_session(other_machine) is False,
)
check(
    'the machine doing the change gets a NEW session at once (no self lockout)',
    'naota_session' in reply.cookies,
)
check(
    'and it works straight away, no bounce to the login screen',
    client.get('/auth/status').json().get('authed') is True,
)

# A login name change alone keeps sessions: the credential that let them in is the same.
kept_session = c.new_session()
change(current_password=NEW_PW, username='admin')
check("a name only change keeps the other machine's session", c.valid_session(kept_session) is True)

# -- 5. No back door: /settings section=password --
fresh_account()
back_door = {'section': 'password', 'data': json.dumps({'new_password': 'cuasau123456'})}
check(
    'CANARY: /settings section=password can no longer change the password',
    client.post('/settings', data=back_door).status_code == 400,
)
check(
    'the password is still the old one',
    c.verify_password(OLD_PW) is True and c.verify_password('cuasau123456') is False,
)

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
refuse_block = between(main_source, 'def _refuse_password_settings(', '_SETTINGS_WRITERS = {')
check('CANARY: that branch no longer hashes any password', 'hash_password' not in refuse_block)

# The change route has to require a browser SESSION and turn API tokens away, for the same reason
# as /auth/tokens and /auth/2fa/*: a leaked token must not become an account takeover.
password_route = between(main_source, '@app.post("/auth/password")', '@app.get("/auth/tokens")')
check(
    'CANARY: /auth/password requires a browser session',
    '_doi_phien_that(request)' in password_route,
)
public_start = main_source.index('_AUTH_PUBLIC_EXACT = ')
public_list = main_source[public_start : public_start + 400]
check(
    'CANARY: /auth/password is NOT on the no login list',
    '/auth/password' not in public_list,
)

# -- 6. Both account screens in the dashboard call the right route --
console_js = read_dashboard('console.js')
app_js = read_dashboard('app.js')
index_html = read_dashboard('index.html')

check(
    'the Account page calls /auth/password',
    '"/auth/password"' in console_js or "'/auth/password'" in console_js,
)
check('and has a current password field', 'id="acCur"' in console_js)
check('the account block in Settings also calls /auth/password', "'/auth/password'" in app_js)
check('index.html has the current password field for that block', 'id="setAuthCur"' in index_html)

# The #quickSet block is EMBEDDED into the console Settings page without openSettings(), so
# _settingsCache is empty there. Trusting the cache picks the "first setup" branch: a silent 400.
check(
    'CANARY: Save reads FRESH state, not _settingsCache',
    '_settingsCache && _settingsCache.auth' not in app_js
    and 'settingsSnapshot && settingsSnapshot.auth' not in app_js,
)
check(
    'console.js refreshes the account row when Settings opens',
    '__naotaRefreshAuthRow' in console_js and '__naotaRefreshAuthRow' in app_js,
)

# The 8 character minimum must match between UI and server, or a user types 5 characters and
# gets a server error with no explanation.
check("CANARY: the UI no longer says 'tối thiểu 4 ký tự'", 'tối thiểu 4 ký tự' not in console_js)

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test doi_mat_khau đã qua.')
