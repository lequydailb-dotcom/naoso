"""Sign-in must not fail over things the owner cannot see: username letter case and stray
whitespace around the password.

    python tests/run.py login_forgiving      (no network)

Reported on Hostinger as "the password is right and I still cannot get in", after two password
resets. The code had two invisible ways to cause it:

1. Usernames were compared case-sensitively, so an account made as "Phong" on the setup screen
   refused "phong", and phone keyboards capitalise the first letter by themselves. A username is
   not a secret, so case should not count.
2. Passwords were hashed exactly as typed. Autocomplete leaves a trailing space after a word,
   and a value pasted into Hostinger's Environment box can carry one as well. The owner never
   sees that space, so it must not decide whether they get in.

What is pinned:
- usernames match regardless of case and surrounding spaces;
- every place that SAVES a password (setup screen, password change, NAOTA_ADMIN_PASSWORD) saves
  it trimmed;
- sign-in accepts the password as typed or trimmed, so an older hash saved with a space keeps
  working when typed exactly;
- a wrong password stays wrong, and a password made only of spaces never matches.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-login-')
# Run as a public server like a customer's VPS; this also lets TestClient's host past the
# DNS-rebinding guard.
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
os.environ.pop('NAOTA_ADMIN_USER', None)

import config as c  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def store(username, password, raw=False):
    """Put an account straight into settings.

    With raw=True the password is hashed untouched, which mimics a hash an older build wrote.
    """
    to_hash = password if raw else c.clean_password(password)
    password_hash, salt = c.hash_password(to_hash)
    settings = c.read_settings()
    settings['auth'] = {'username': username, 'password_hash': password_hash, 'salt': salt}
    c.write_settings(settings)


def drop_account():
    """Forget the account; ordinary saves never remove it, so this needs clear_account=True."""
    settings = c.read_settings()
    settings.pop('auth', None)
    c.write_settings(settings, clear_account=True)


def stored_as(password):
    """True when the saved hash is exactly the hash of `password`."""
    auth = c.read_settings()['auth']
    return c.hash_password(password, auth['salt'])[0] == auth['password_hash']


def set_admin_env(username, password):
    os.environ['NAOTA_ADMIN_PASSWORD'] = password
    os.environ['NAOTA_ADMIN_USER'] = username


def clear_admin_env():
    os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
    os.environ.pop('NAOTA_ADMIN_USER', None)


# --- 1. Usernames ignore case and surrounding spaces --------------------------------------
store('Phong', 'dung-mat-khau-1')
settings = c.read_settings()
USERNAME_CASES = [
    ('username: exact match', 'Phong', True),
    ('username: lower case typed on a phone', 'phong', True),
    ('username: auto-capitalised / upper case', 'PHONG', True),
    ('username: surrounding spaces', '  phong ', True),
    ('username: a different name still fails', 'phong2', False),
    ('username: empty never matches', '', False),
]
for label, typed, expected in USERNAME_CASES:
    check(label, bool(c.username_matches(typed, settings)) is expected)

# --- 2. Passwords ignore whitespace the keyboard added around them ------------------------
PASSWORD_CASES = [
    ('password: exact', 'dung-mat-khau-1', True),
    ('password: trailing space from autocomplete', 'dung-mat-khau-1 ', True),
    ('password: leading space', ' dung-mat-khau-1', True),
    ('password: wrong is still wrong', 'sai-mat-khau-1', False),
    ('password: inner characters still matter', 'dung-mat-khau-2', False),
    ('password: all spaces never match', '     ', False),
    ('password: empty never matches', '', False),
]
for label, typed, expected in PASSWORD_CASES:
    check(label, bool(c.verify_password(typed, settings)) is expected)

# --- 3. A legacy hash saved WITH a trailing space still works when typed exactly ----------
store('admin', 'co-dau-cach-cu ', raw=True)
check(
    'legacy hash with a trailing space: typed exactly still works',
    c.verify_password('co-dau-cach-cu ', c.read_settings()),
)

# --- 4. NAOTA_ADMIN_PASSWORD pasted with stray whitespace (Hostinger) ---------------------
drop_account()
set_admin_env(' admin ', '  mat-khau-hostinger \n')
check('env with whitespace: admin created', c.provision_admin_from_env() == 'created')
settings = c.read_settings()
check(
    'env with whitespace: signs in with the clean password',
    c.username_matches('Admin', settings) and c.verify_password('mat-khau-hostinger', settings),
)
check('env with whitespace: same env next boot is a no-op', not c.provision_admin_from_env())

# An older build applied the env value together with its whitespace. After this update the
# trimmed value has to be applied once so the owner can sign in without the hidden space.
LEGACY_ENV_PASSWORD = 'mat-khau-cu-co-cach '
marker_salt = 'abc'
legacy_hash, legacy_salt = c.hash_password(LEGACY_ENV_PASSWORD)
settings = c.read_settings()
settings['auth'] = {
    'env_applied': {
        'hash': c.hash_password(LEGACY_ENV_PASSWORD, marker_salt)[0],
        'salt': marker_salt,
        'username': 'admin',
    },
    'password_hash': legacy_hash,
    'salt': legacy_salt,
    'username': 'admin',
}
c.write_settings(settings)
set_admin_env('admin', LEGACY_ENV_PASSWORD)
c.provision_admin_from_env()
check(
    'old env applied with a trailing space: clean value now signs in',
    c.verify_password('mat-khau-cu-co-cach', c.read_settings()),
)
check('and the next boot does not reset again', not c.provision_admin_from_env())
clear_admin_env()

# --- 5. Through the real HTTP endpoints ---------------------------------------------------
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def response_ok(response):
    return response.status_code == 200 and response.json().get('ok')


def login_error(response):
    return response.json().get('error') or ''


def wrong_password_attempt():
    return TestClient(main.app).post(
        '/auth/login', data={'username': 'Phong', 'password': 'mat-khau-sai-1'}
    )


# Fresh install: no account and no owner, so the setup form accepts this non-local client.
drop_account()
c.release_owner()
response = TestClient(main.app).post(
    '/auth/setup', data={'username': 'Phong', 'password': 'mat-khau-moi-1 '}
)
check(f'setup screen: account created ({response.status_code})', response_ok(response))
check('setup screen: password stored without the trailing space', stored_as('mat-khau-moi-1'))

browser = TestClient(main.app)
response = browser.post('/auth/login', data={'username': 'phong', 'password': 'mat-khau-moi-1'})
check(
    f'login: lower-case username + clean password ({response.status_code})',
    response_ok(response),
)
check(
    'login: session cookie set',
    bool(response.cookies.get('naota_session') or browser.cookies.get('naota_session')),
)
check(
    'login: /auth/status then says signed in',
    browser.get('/auth/status').json().get('authed') is True,
)

main._LOGIN_FAILS.clear()
response = wrong_password_attempt()
check(f'login: wrong password still 401 ({response.status_code})', response.status_code == 401)
check(
    'login: an account made on the setup screen gets no env hint (noise on a home PC)',
    'NAOTA_ADMIN_USER' not in login_error(response),
)

# Mark the account as env-provisioned: now the error should point at NAOTA_ADMIN_USER.
main._LOGIN_FAILS.clear()
settings = c.read_settings()
settings['auth']['env_applied'] = {'username': 'admin', 'salt': 's', 'hash': 'h'}
c.write_settings(settings)
response = wrong_password_attempt()
check(
    "login: an env-provisioned account's error names NAOTA_ADMIN_USER (reset renames to admin)",
    response.status_code == 401 and 'NAOTA_ADMIN_USER' in login_error(response),
)
settings['auth'].pop('env_applied')
c.write_settings(settings)
main._LOGIN_FAILS.clear()

response = browser.post(
    '/auth/password',
    data={'current_password': 'mat-khau-moi-1 ', 'password': '  doi-lan-hai-2  '},
)
check(f'password change: accepted ({response.status_code})', response_ok(response))
check('password change: stored without surrounding spaces', stored_as('doi-lan-hai-2'))

drop_account()
c.release_owner()
response = TestClient(main.app).post('/auth/setup', data={'username': 'x', 'password': '        '})
check(
    f'setup: an all-space password is refused ({response.status_code})', response.status_code == 400
)
check('setup: and nothing was stored', not c.auth_enabled())

if failures:
    raise SystemExit(f'\nFAIL - test_login_forgiving: {len(failures)}')
print('\nOK - test_login_forgiving')
