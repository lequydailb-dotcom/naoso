"""Signing in must not fail on things the owner cannot see: letter case in
the username and stray spaces around the password.

    python tests/run.py login_forgiving      (no network)

Past bug (on Hostinger): "I type the right password and still cannot get
in", after resetting the password twice. Two invisible causes were
possible in the code:

1. The username was compared case-sensitively. An account created as
   "Phong" on the setup screen could not sign in as "phong", and a phone
   keyboard capitalises the first letter on its own. Usernames are not
   secrets, so case must not matter.
2. Passwords were hashed exactly as typed. Phone keyboards add a
   trailing space after an autocompleted word, and a value pasted into
   the Hostinger Environment box can carry one too. The owner never sees
   that space, so it must not decide whether they get in.

Contract:
- usernames match ignoring case and surrounding spaces;
- every place that STORES a password (setup screen, password
  change, NAOTA_ADMIN_PASSWORD)
  stores it without surrounding whitespace;
- signing in accepts the password as typed, or without its
  surrounding whitespace, so an
  older hash stored with a space still works when typed exactly;
- a wrong password is still wrong, and an all-space password
  never matches."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-login-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
os.environ.pop('NAOTA_ADMIN_USER', None)

import config as c  # noqa: E402

_fails = []


def verify(label, predicate):
    print(('ok   ' if predicate else 'FAIL ') + label)
    if not predicate:
        _fails.append(label)


def store(username, password, unparsed=False):
    """Write an account straight into settings. raw=True keeps the password
    exactly as given, to stand for a hash written by an older version."""
    conf = c.read_settings()
    pw = password if unparsed else c.clean_password(password)
    h, salt = c.hash_password(pw)
    conf['auth'] = {'username': username, 'password_hash': h, 'salt': salt}
    c.write_settings(conf)


# == 1. Username: case and surrounding spaces do not matter ==
store('Phong', 'dung-mat-khau-1')
conf = c.read_settings()
verify('username: exact match', c.username_matches('Phong', conf))
verify('username: lower case typed on a phone', c.username_matches('phong', conf))
verify('username: auto-capitalised / upper case', c.username_matches('PHONG', conf))
verify('username: surrounding spaces', c.username_matches('  phong ', conf))
verify('username: a different name still fails', not c.username_matches('phong2', conf))
verify('username: empty never matches', not c.username_matches('', conf))

# == 2. Password: surrounding whitespace typed by the keyboard does not matter ==
verify('password: exact', c.verify_password('dung-mat-khau-1', conf))
verify('password: trailing space from autocomplete', c.verify_password('dung-mat-khau-1 ', conf))
verify('password: leading space', c.verify_password(' dung-mat-khau-1', conf))
verify('password: wrong is still wrong', not c.verify_password('sai-mat-khau-1', conf))
verify('password: inner characters still matter', not c.verify_password('dung-mat-khau-2', conf))
verify('password: all spaces never match', not c.verify_password('     ', conf))
verify('password: empty never matches', not c.verify_password('', conf))

# == 3. An older hash stored WITH a space still works when typed exactly ==
store('admin', 'co-dau-cach-cu ', unparsed=True)
conf = c.read_settings()
verify(
    'legacy hash with a trailing space: typed exactly still works',
    c.verify_password('co-dau-cach-cu ', conf),
)

# == 4. NAOTA_ADMIN_PASSWORD with stray whitespace (pasted into Hostinger) ==
# Clearing the account takes clear_account=True: an ordinary save never drops the owner's password.
conf = c.read_settings()
conf.pop('auth', None)
c.write_settings(conf, clear_account=True)
os.environ['NAOTA_ADMIN_PASSWORD'] = '  mat-khau-hostinger \n'
os.environ['NAOTA_ADMIN_USER'] = ' admin '
verify('env with whitespace: admin created', c.provision_admin_from_env() == 'created')
conf = c.read_settings()
verify(
    'env with whitespace: signs in with the clean password',
    c.username_matches('Admin', conf) and c.verify_password('mat-khau-hostinger', conf),
)
verify('env with whitespace: same env next boot is a no-op', not c.provision_admin_from_env())

# An older version applied the env value WITH its whitespace. After this
# update the clean value must be applied once, so the owner can sign in
# without typing the invisible space.
h, salt = c.hash_password('mat-khau-cu-co-cach ')
m_salt = 'abc'
conf = c.read_settings()
conf['auth'] = {
    'username': 'admin',
    'password_hash': h,
    'salt': salt,
    'env_applied': {
        'username': 'admin',
        'salt': m_salt,
        'hash': c.hash_password('mat-khau-cu-co-cach ', m_salt)[0],
    },
}
c.write_settings(conf)
os.environ['NAOTA_ADMIN_PASSWORD'] = 'mat-khau-cu-co-cach '
os.environ['NAOTA_ADMIN_USER'] = 'admin'
c.provision_admin_from_env()
conf = c.read_settings()
verify(
    'old env applied with a trailing space: clean value now signs in',
    c.verify_password('mat-khau-cu-co-cach', conf),
)
verify('and the next boot does not reset again', not c.provision_admin_from_env())
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
os.environ.pop('NAOTA_ADMIN_USER', None)

# == 5. The real endpoints ==
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

conf = c.read_settings()
conf.pop('auth', None)
c.write_settings(conf, clear_account=True)
c.release_owner()
cl = TestClient(main.app)
r = cl.post('/auth/setup', data={'username': 'Phong', 'password': 'mat-khau-moi-1 '})
verify(
    f'setup screen: account created ({r.status_code})', r.status_code == 200 and r.json().get('ok')
)
conf = c.read_settings()
verify(
    'setup screen: password stored without the trailing space',
    c.hash_password('mat-khau-moi-1', conf['auth']['salt'])[0] == conf['auth']['password_hash'],
)

cl2 = TestClient(main.app)
r = cl2.post('/auth/login', data={'username': 'phong', 'password': 'mat-khau-moi-1'})
verify(
    f'login: lower-case username + clean password ({r.status_code})',
    r.status_code == 200 and r.json().get('ok'),
)
verify(
    'login: session cookie set',
    bool(r.cookies.get('naota_session') or cl2.cookies.get('naota_session')),
)
verify(
    'login: /auth/status then says signed in', cl2.get('/auth/status').json().get('authed') is True
)

main._LOGIN_FAILS.clear()
r = TestClient(main.app).post(
    '/auth/login', data={'username': 'Phong', 'password': 'mat-khau-sai-1'}
)
verify(f'login: wrong password still 401 ({r.status_code})', r.status_code == 401)
verify(
    'login: an account made on the setup screen gets no env hint (noise on a home PC)',
    'NAOTA_ADMIN_USER' not in (r.json().get('error') or ''),
)
main._LOGIN_FAILS.clear()
conf = c.read_settings()
conf['auth']['env_applied'] = {'username': 'admin', 'salt': 's', 'hash': 'h'}
c.write_settings(conf)
r = TestClient(main.app).post(
    '/auth/login', data={'username': 'Phong', 'password': 'mat-khau-sai-1'}
)
verify(
    "login: an env-provisioned account's error names NAOTA_ADMIN_USER (reset renames to admin)",
    r.status_code == 401 and 'NAOTA_ADMIN_USER' in (r.json().get('error') or ''),
)
conf['auth'].pop('env_applied')
c.write_settings(conf)
main._LOGIN_FAILS.clear()

r = cl2.post(
    '/auth/password', data={'current_password': 'mat-khau-moi-1 ', 'password': '  doi-lan-hai-2  '}
)
verify(f'password change: accepted ({r.status_code})', r.status_code == 200 and r.json().get('ok'))
conf = c.read_settings()
verify(
    'password change: stored without surrounding spaces',
    c.hash_password('doi-lan-hai-2', conf['auth']['salt'])[0] == conf['auth']['password_hash'],
)

conf = c.read_settings()
conf.pop('auth', None)
c.write_settings(conf, clear_account=True)
c.release_owner()
r = TestClient(main.app).post('/auth/setup', data={'username': 'x', 'password': '        '})
verify(f'setup: an all-space password is refused ({r.status_code})', r.status_code == 400)
verify('setup: and nothing was stored', not c.auth_enabled())

if _fails:
    raise SystemExit(f'\nFAIL - test_login_forgiving: {len(_fails)}')
print('\nOK - test_login_forgiving')
