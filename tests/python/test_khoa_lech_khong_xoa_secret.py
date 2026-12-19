"""A wrong or missing .secret_key must never ERASE the secrets kept in settings.json.

    python tests/run.py khoa_lech_khong_xoa_secret      (no network)

Secrets (API keys, the ChatGPT sign-in, the Telegram token and so on) are encrypted
with STATE_DIR/.secret_key. If that key is not the one they were sealed with (a
recreated volume, a lost key file, a key copied from another machine),
read_settings() hands them back as "". Saving that dict with write_settings() used
to put "" over the encrypted values, so bringing the right key back no longer
helped and every connection had to be typed in again.

At first nothing saved settings during startup, so restoring the key was enough.
Later, the admin password from the environment caused one settings write at boot
on most Hostinger installs. That turned a passing key problem into permanent loss
("lost the model connections from the previous version").

The rule: on save, if a secret's OLD value is an encrypted value this machine
cannot open and the new value is empty or absent, the old value stays. With the
correct key, clearing a secret still clears it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-khoalech-')
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as c  # noqa: E402
import secrets_store as ss  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402

failed_checks = []
PACK_HOST = 'git.example.com'


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:300] + ']'
    print(line)
    if not passed:
        failed_checks.append(label)


def stored_on_disk():
    """settings.json exactly as written, secrets still encrypted."""
    return json.loads(c.SETTINGS_PATH.read_text(encoding='utf-8'))


def switch_machine_key(key):
    """Replace the machine key the way a new volume or a copied state folder would."""
    ss._KEY_PATH.write_bytes(key)
    ss._fernet = None
    c._SETTINGS_CACHE['sig'] = None


original_key = Fernet.generate_key()
foreign_key = Fernet.generate_key()

# Seed settings with real secrets under the original key.
switch_machine_key(original_key)
settings = c.read_settings()
model = settings.setdefault('model', {})
model['openrouter_key'] = 'sk-or-REAL'
model['openai_oauth'] = {
    'access_token': 'AT-REAL',
    'refresh_token': 'RT-REAL',
    'id_token': 'ID-REAL',
}
settings.setdefault('telegram', {})['token'] = '123:TG-REAL'
settings.setdefault('packs', {}).setdefault('tokens', {})[PACK_HOST] = 'PACK-REAL'
c.write_settings(settings)
on_disk = stored_on_disk()
check(
    '(setup) secrets are stored encrypted',
    on_disk['model']['openrouter_key'].startswith('enc:')
    and on_disk['telegram']['token'].startswith('enc:')
    and on_disk['packs']['tokens'][PACK_HOST].startswith('enc:'),
)
sealed = json.loads(json.dumps(on_disk, sort_keys=True))

# ---- 1. Wrong key: reads come back empty, and a save must NOT erase anything ----
switch_machine_key(foreign_key)
settings = c.read_settings()
check(
    'with the wrong key the secrets read as empty (the trigger)',
    settings['model']['openrouter_key'] == '' and settings['telegram']['token'] == '',
)
settings.setdefault('ui', {})['theme'] = 'dark'  # an everyday save of something unrelated
c.write_settings(settings)
on_disk = stored_on_disk()
check(
    'an unrelated save with the wrong key keeps every encrypted secret',
    on_disk['model']['openrouter_key'] == sealed['model']['openrouter_key']
    and on_disk['model']['openai_oauth']['refresh_token']
    == sealed['model']['openai_oauth']['refresh_token']
    and on_disk['telegram']['token'] == sealed['telegram']['token'],
    on_disk['model'],
)
check(
    'keys under a wildcard path (packs.tokens.*) are kept too',
    on_disk['packs']['tokens'][PACK_HOST] == sealed['packs']['tokens'][PACK_HOST],
)
check('the unrelated change itself is saved', on_disk['ui']['theme'] == 'dark')

settings = c.read_settings()
settings['model'].pop('openai_oauth', None)  # some code path drops the whole block
c.write_settings(settings)
check(
    'a secret block dropped while the key is wrong is kept too',
    stored_on_disk()['model'].get('openai_oauth', {}).get('access_token', '').startswith('enc:'),
)

# ---- 2. The boot-time write while the key is wrong ----
os.environ['NAOTA_ADMIN_PASSWORD'] = 'env-pass-123'
c.provision_admin_from_env()
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
on_disk = stored_on_disk()
check(
    'the boot-time admin write with a wrong key keeps the secrets',
    on_disk['model']['openrouter_key'].startswith('enc:')
    and on_disk['telegram']['token'].startswith('enc:'),
)

# ---- 3. The right key is back: every secret reads again ----
switch_machine_key(original_key)
settings = c.read_settings()
check(
    'restoring the right key brings every connection back',
    settings['model']['openrouter_key'] == 'sk-or-REAL'
    and settings['model']['openai_oauth']['refresh_token'] == 'RT-REAL'
    and settings['telegram']['token'] == '123:TG-REAL'
    and settings['packs']['tokens'][PACK_HOST] == 'PACK-REAL',
    settings['model'],
)

# ---- 4. With the right key the owner can still clear or change a secret ----
settings['model']['openrouter_key'] = ''
settings['telegram']['token'] = '456:NEW'
c.write_settings(settings)
settings = c.read_settings()
check('with the right key, clearing a secret clears it', settings['model']['openrouter_key'] == '')
check(
    'with the right key, changing a secret changes it', settings['telegram']['token'] == '456:NEW'
)

# ---- 5. With a wrong key, a NEW value the owner types still wins ----
switch_machine_key(foreign_key)
settings = c.read_settings()
settings['model']['groq_api_key'] = 'gsk-NEW'
settings['telegram']['token'] = '789:RETYPED'
c.write_settings(settings)
switch_machine_key(foreign_key)
settings = c.read_settings()
check(
    'a key typed again under the new machine key is saved and readable',
    settings['model']['groq_api_key'] == 'gsk-NEW'
    and settings['telegram']['token'] == '789:RETYPED',
)

EM_DASH = chr(0x2014)
config_source = (SERVER / 'config.py').read_text(encoding='utf-8')
with open(__file__, encoding='utf-8') as this_file:
    own_source = this_file.read()
check(
    'no em dash in config.py or this test',
    EM_DASH not in config_source and EM_DASH not in own_source,
)

print()
if failed_checks:
    print(f'{len(failed_checks)} FAILED: ' + ', '.join(failed_checks))
    sys.exit(1)
print('All khoa_lech_khong_xoa_secret tests passed.')
