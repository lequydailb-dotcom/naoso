"""A mismatched or missing .secret_key must never WIPE the secrets saved in
settings.json.

    python tests/run.py khoa_lech_khong_xoa_secret      (no network)

Secrets (API keys, the ChatGPT login, the Telegram token...) are stored
encrypted with STATE_DIR/.secret_key. When that key does not match
(volume recreated, key file lost or copied from another machine),
read_settings() decrypts them to "". Any write_settings() of that dict
then wrote "" over the encrypted blobs, and putting the right key back
no longer helped: every connection had to be entered again.

Once, nothing wrote settings at startup, so restoring the key was
enough. Then the admin password from the environment rewrote settings
once at boot on most Hostinger installs, which turned a transient key
problem into permanent loss ("lost the model connections from the
previous version") and made the risk concrete.

Contract: when writing, a secret whose OLD value is an encrypted blob
this machine cannot decrypt is kept as it is if the new value is empty
or missing. With the right key, clearing a secret still clears it."""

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

fails = []


def verify(label, predicate, them=''):
    print(
        ('ok   ' if predicate else 'FAIL ')
        + label
        + (('  [' + str(them)[:300] + ']') if them and not predicate else '')
    )
    if not predicate:
        fails.append(label)


def unparsed():
    return json.loads(c.SETTINGS_PATH.read_text(encoding='utf-8'))


def use_key(key: bytes):
    """Swap the machine key, as a recreated volume or a copied state folder
    would."""
    ss._KEY_PATH.write_bytes(key)
    ss._fernet = None
    c._SETTINGS_CACHE['sig'] = None


from cryptography.fernet import Fernet  # noqa: E402

KEY_A, KEY_B = Fernet.generate_key(), Fernet.generate_key()
use_key(KEY_A)
conf = c.read_settings()
conf.setdefault('model', {})
conf['model']['openrouter_key'] = 'sk-or-REAL'
conf['model']['openai_oauth'] = {
    'access_token': 'AT-REAL',
    'refresh_token': 'RT-REAL',
    'id_token': 'ID-REAL',
}
conf.setdefault('telegram', {})['token'] = '123:TG-REAL'
conf.setdefault('packs', {}).setdefault('tokens', {})['git.example.com'] = 'PACK-REAL'
c.write_settings(conf)
r = unparsed()
verify(
    '(setup) secrets are stored encrypted',
    r['model']['openrouter_key'].startswith('enc:')
    and r['telegram']['token'].startswith('enc:')
    and r['packs']['tokens']['git.example.com'].startswith('enc:'),
)
before = json.dumps(r, sort_keys=True)

# == 1. key mismatch: reading gives "", writing must NOT wipe ==
use_key(KEY_B)
conf = c.read_settings()
verify(
    'with the wrong key the secrets read as empty (the trigger)',
    conf['model']['openrouter_key'] == '' and conf['telegram']['token'] == '',
)
conf.setdefault('ui', {})['theme'] = 'dark'  # an ordinary save of some unrelated setting
c.write_settings(conf)
r = unparsed()
verify(
    'an unrelated save with the wrong key keeps every encrypted secret',
    r['model']['openrouter_key'] == json.loads(before)['model']['openrouter_key']
    and r['model']['openai_oauth']['refresh_token']
    == json.loads(before)['model']['openai_oauth']['refresh_token']
    and r['telegram']['token'] == json.loads(before)['telegram']['token'],
    r['model'],
)
verify(
    'keys under a wildcard path (packs.tokens.*) are kept too',
    r['packs']['tokens']['git.example.com']
    == json.loads(before)['packs']['tokens']['git.example.com'],
)
verify('the unrelated change itself is saved', r['ui']['theme'] == 'dark')

conf = c.read_settings()
conf['model'].pop('openai_oauth', None)  # a code path that dropped the block entirely
c.write_settings(conf)
verify(
    'a secret block dropped while the key is wrong is kept too',
    unparsed()['model'].get('openai_oauth', {}).get('access_token', '').startswith('enc:'),
)

# == 2. the startup write under a wrong key ==
os.environ['NAOTA_ADMIN_PASSWORD'] = 'env-pass-123'
c.provision_admin_from_env()
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)
r = unparsed()
verify(
    'the boot-time admin write with a wrong key keeps the secrets',
    r['model']['openrouter_key'].startswith('enc:') and r['telegram']['token'].startswith('enc:'),
)

# == 3. the right key comes back: everything is there ==
use_key(KEY_A)
conf = c.read_settings()
verify(
    'restoring the right key brings every connection back',
    conf['model']['openrouter_key'] == 'sk-or-REAL'
    and conf['model']['openai_oauth']['refresh_token'] == 'RT-REAL'
    and conf['telegram']['token'] == '123:TG-REAL'
    and conf['packs']['tokens']['git.example.com'] == 'PACK-REAL',
    conf['model'],
)

# == 4. with the right key, the owner can still clear or change a secret ==
conf['model']['openrouter_key'] = ''
conf['telegram']['token'] = '456:NEW'
c.write_settings(conf)
conf = c.read_settings()
verify('with the right key, clearing a secret clears it', conf['model']['openrouter_key'] == '')
verify('with the right key, changing a secret changes it', conf['telegram']['token'] == '456:NEW')

# == 5. with a wrong key, a NEW value typed by the owner still wins ==
use_key(KEY_B)
conf = c.read_settings()
conf['model']['groq_api_key'] = 'gsk-NEW'
conf['telegram']['token'] = '789:RETYPED'
c.write_settings(conf)
use_key(KEY_B)
conf = c.read_settings()
verify(
    'a key typed again under the new machine key is saved and readable',
    conf['model']['groq_api_key'] == 'gsk-NEW' and conf['telegram']['token'] == '789:RETYPED',
)

src = (SERVER / 'config.py').read_text(encoding='utf-8')
verify(
    'no em dash in config.py or this test',
    chr(0x2014) not in src and chr(0x2014) not in open(__file__, encoding='utf-8').read(),
)

print()
if fails:
    print(f'{len(fails)} FAILED: ' + ', '.join(fails))
    sys.exit(1)
print('All khoa_lech_khong_xoa_secret tests passed.')
