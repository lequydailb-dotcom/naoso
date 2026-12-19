"""An update must never overwrite a password the owner changed in the dashboard.

    python tests/run.py login_env_upgrade      (NO network)

Reported as "I cannot sign in after the update" on servers that create the admin from the
environment (Docker, Hostinger); the screen said "Wrong username or password ... the username
is NAOTA_ADMIN_USER".

Reproduced by booting an older build and then the current one on the same state. Newer code
trims whitespace off NAOTA_ADMIN_PASSWORD, while the `env_applied` marker left by older builds
hashes the value WITH that whitespace. On the first boot after updating, comparing only the
trimmed value looked like "the env changed", so the account was reset to the env value: the
owner lost their own password and their username turned into "admin". Pinned here:
  1. env unchanged (still with its space) and the password changed in the dashboard: nothing
     is touched, not the password, the username, 2FA or the open sessions;
  2. env unchanged and the password never changed: it is re-stored trimmed, so the owner can
     sign in without the invisible space;
  3. a REAL change of the env value still resets, as it always did.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-login-upg-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as c  # noqa: E402

failures = []


def check(label, passed, detail=''):
    """One printed result; failing labels are collected for the summary."""
    tail = '' if passed else f'  [{str(detail)[:300]}]'
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


# Record session wipes instead of touching the real session store.
sessions_cleared = []
c.clear_sessions = lambda: sessions_cleared.append(1)

PASTED_ENV_PASSWORD = 'Hostinger-Pass-9 '  # pasted by the owner, trailing space and all
TRIMMED_ENV_PASSWORD = 'Hostinger-Pass-9'
OWNER_PASSWORD = 'Mat-khau-rieng-1'
NEW_HOSTINGER_PASSWORD = 'Mat-khau-moi-tren-Hostinger'
TWO_FACTOR = {'enabled': True, 'secret': 'enc:blob'}


def seed_pre_update_account(username, current_password):
    """Write settings.json the way an older build left it.

    The env password was applied WITH its whitespace (that is what the marker hashes), and the
    live password may since have been changed in the dashboard to `current_password`.
    """
    marker_salt = 'm-salt'
    live_hash, live_salt = c.hash_password(current_password)
    settings = c.read_settings()
    settings['auth'] = {
        'username': username,
        'password_hash': live_hash,
        'salt': live_salt,
        'totp': dict(TWO_FACTOR),
        'env_applied': {
            'hash': c.hash_password(PASTED_ENV_PASSWORD, marker_salt)[0],
            'salt': marker_salt,
            'username': 'admin',
        },
    }
    c.write_settings(settings)


def boot():
    """Run the env provisioning step with a fresh session log; return (result, settings)."""
    sessions_cleared.clear()
    outcome = c.provision_admin_from_env()
    return outcome, c.read_settings()


def two_factor_on(settings):
    return (settings['auth'].get('totp') or {}).get('enabled') is True


os.environ['NAOTA_ADMIN_USER'] = 'admin'
os.environ['NAOTA_ADMIN_PASSWORD'] = PASTED_ENV_PASSWORD

# --- 1. Owner renamed the account and changed its password; env still has its space -------
seed_pre_update_account('long', OWNER_PASSWORD)
outcome, settings = boot()
check('first boot after the update does NOT reset', outcome == '', outcome)
check("the owner's own password still signs in", c.verify_password(OWNER_PASSWORD, settings))
check(
    'the env password does NOT replace it',
    not c.verify_password(TRIMMED_ENV_PASSWORD, settings),
)
check(
    "the owner's username is kept (not turned into admin)",
    settings['auth']['username'] == 'long',
    settings['auth']['username'],
)
check('2FA stays on', two_factor_on(settings), settings['auth'].get('totp'))
check('nobody is signed out', sessions_cleared == [])
check(
    'the next boot does nothing either',
    c.provision_admin_from_env() == '' and c.verify_password(OWNER_PASSWORD, c.read_settings()),
)

# --- 2. Password never changed: re-stored trimmed, both spellings still work -------------
seed_pre_update_account('admin', PASTED_ENV_PASSWORD)
outcome, settings = boot()
check(
    'unchanged password: no reset reported, nobody signed out',
    outcome == '' and sessions_cleared == [],
    (outcome, sessions_cleared),
)
check(
    'unchanged password: the clean value now signs in',
    c.verify_password(TRIMMED_ENV_PASSWORD, settings),
)
check(
    'unchanged password: typed with the space still signs in',
    c.verify_password(PASTED_ENV_PASSWORD, settings),
)
stored_hash = c.hash_password(TRIMMED_ENV_PASSWORD, settings['auth']['salt'])[0]
check('unchanged password: stored clean', stored_hash == settings['auth']['password_hash'])

# --- 3. The env password really changed: reset as before ----------------------------------
seed_pre_update_account('long', OWNER_PASSWORD)
os.environ['NAOTA_ADMIN_PASSWORD'] = NEW_HOSTINGER_PASSWORD
outcome, settings = boot()
check(
    'env really changed: reset, as before',
    outcome == 'reset' and c.verify_password(NEW_HOSTINGER_PASSWORD, settings),
    outcome,
)
check(
    'env really changed: 2FA stays on and other sessions are dropped',
    two_factor_on(settings) and sessions_cleared == [1],
    (settings['auth'].get('totp'), sessions_cleared),
)
check(
    'env really changed: the same new value next boot is a no-op',
    c.provision_admin_from_env() == '',
)

# --- 4. Same password but a new env user name also counts as a change ---------------------
seed_pre_update_account('admin', PASTED_ENV_PASSWORD)
os.environ['NAOTA_ADMIN_PASSWORD'] = PASTED_ENV_PASSWORD
os.environ['NAOTA_ADMIN_USER'] = 'quan-tri'
renamed = c.provision_admin_from_env() == 'reset'
check(
    'env user name changed: reset to the new name',
    renamed and c.read_settings()['auth']['username'] == 'quan-tri',
)

for env_name in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_ADMIN_USER'):
    os.environ.pop(env_name, None)

this_file = __import__('pathlib').Path(__file__)
for source in (SERVER / 'config.py', this_file):
    check(f'no em dash in {source.name}', chr(0x2014) not in source.read_text(encoding='utf-8'))

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
