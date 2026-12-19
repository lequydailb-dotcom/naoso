"""The admin password set in the environment (NAOTA_ADMIN_PASSWORD) must actually work.

    python tests/run.py admin_env_password      (no network)

Real report from a Hostinger customer: they typed exactly the username and password from the
Hostinger Environment box and still got "Wrong username or password". Cause: the environment
password was only used while NO admin existed. Once an admin was there (created on the setup
screen, or from an older environment value), changing the environment and redeploying silently did
nothing. On a VPS that was also the only realistic way to reset a forgotten password."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-envpw-')
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
os.environ.pop('NAOTA_ADMIN_USER', None)

import config as cfg_mod  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


def apply_env(pw=None, user=None):
    for env_key, env_val in (('NAOTA_ADMIN_PASSWORD', pw), ('NAOTA_ADMIN_USER', user)):
        if env_val is None:
            os.environ.pop(env_key, None)
        else:
            os.environ[env_key] = env_val


def login_ok(user, pw):
    settings_now = cfg_mod.read_settings()
    return settings_now.get('auth', {}).get('username') == user and cfg_mod.verify_password(
        pw, settings_now
    )


# Baseline: with no environment value set, boot must change nothing.
apply_env()
record('no env: does nothing', not cfg_mod.provision_admin_from_env())
record('no env: still no admin', not cfg_mod.auth_enabled())


# First boot with an environment password and no admin yet: the admin is created from it.
apply_env('first-pass-123', 'admin')
record('no admin + env: reports created', cfg_mod.provision_admin_from_env() == 'created')
record('no admin + env: can sign in with the env password', login_ok('admin', 'first-pass-123'))


# The same environment on the next boot is a no-op.
record('same env next boot: no change', not cfg_mod.provision_admin_from_env())


# The owner later changes the password in the dashboard while the environment stays the same:
# the dashboard password must win, so boot must not reset it.
settings_now = cfg_mod.read_settings()
auth_cfg = dict(settings_now['auth'])
auth_cfg['password_hash'], auth_cfg['salt'] = cfg_mod.hash_password('changed-in-ui-1')
settings_now['auth'] = auth_cfg
cfg_mod.write_settings(settings_now)
record('env unchanged after a dashboard change: no reset', not cfg_mod.provision_admin_from_env())
record('env unchanged: the dashboard password still works', login_ok('admin', 'changed-in-ui-1'))


settings_now = cfg_mod.read_settings()
# The customer's case: the environment value CHANGED (Hostinger) and the app was redeployed. The new
# password has to take effect, while 2FA is kept and old sessions are dropped.
settings_now['auth']['totp'] = {'enabled': True, 'secret': 'KEEP-ME'}
cfg_mod.write_settings(settings_now)
session = cfg_mod.new_session()
apply_env('new-hostinger-pw', 'admin')
record('env changed: reports reset', cfg_mod.provision_admin_from_env() == 'reset')
record('env changed: the new env password works', login_ok('admin', 'new-hostinger-pw'))
record('env changed: the old password no longer works', not login_ok('admin', 'changed-in-ui-1'))
record(
    'env changed: 2FA is kept',
    cfg_mod.read_settings()['auth'].get('totp', {}).get('secret') == 'KEEP-ME',
)
record('env changed: old sessions are dropped', not cfg_mod.valid_session(session))


# A changed environment username is applied too.
apply_env('new-hostinger-pw', 'storm')
record('env username changed: reports reset', cfg_mod.provision_admin_from_env() == 'reset')
record('env username changed: new username signs in', login_ok('storm', 'new-hostinger-pw'))


settings_now = cfg_mod.read_settings()
# Upgrade from an older version: an admin exists but nothing records which environment value was
# applied. If the environment matches the current password nothing resets (and sessions survive),
# and repeating the boot stays quiet.
pw_hash, pw_salt = cfg_mod.hash_password('legacy-pass-99')
settings_now['auth'] = {'username': 'admin', 'password_hash': pw_hash, 'salt': pw_salt}
cfg_mod.write_settings(settings_now)
session = cfg_mod.new_session()
apply_env('legacy-pass-99', 'admin')
record('upgrade, env equals current password: no reset', not cfg_mod.provision_admin_from_env())
record('upgrade, env equals current password: sessions kept', cfg_mod.valid_session(session))
apply_env('legacy-pass-99', 'admin')
record('upgrade, then same env again: still no reset', not cfg_mod.provision_admin_from_env())

settings_now = cfg_mod.read_settings()
# Upgrade case 2: the admin came from the setup screen and the environment holds a different
# password, so the environment is the newer intent and wins.
pw_hash, pw_salt = cfg_mod.hash_password('set-on-setup-screen')
settings_now['auth'] = {'username': 'admin', 'password_hash': pw_hash, 'salt': pw_salt}
cfg_mod.write_settings(settings_now)
apply_env('typed-on-hostinger', 'admin')
record(
    'upgrade, env differs from the setup-screen password: reset',
    cfg_mod.provision_admin_from_env() == 'reset',
)
record('upgrade, env differs: the env password works', login_ok('admin', 'typed-on-hostinger'))


# Only a marker of what was applied may be stored, never the environment password itself.
settings_raw = (cfg_mod.STATE_DIR / 'settings.json').read_text(encoding='utf-8')
record('the env password is not stored in plain text', 'typed-on-hostinger' not in settings_raw)
record(
    'an applied-env marker is stored',
    'env_applied' in json.dumps(cfg_mod.read_settings().get('auth', {})),
)


# The login screen offers a show/hide password button.
index_html = (ROOT / 'dashboard' / 'index.html').read_text(encoding='utf-8')
record('login screen has a show-password toggle', 'id="authPassEye"' in index_html)

print()
if _failures:
    print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
    sys.exit(1)
print('All admin_env_password tests passed.')
