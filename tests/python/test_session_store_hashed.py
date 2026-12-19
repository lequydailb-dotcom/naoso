"""Sign-in sessions are stored under a hash of the token; the token itself is never written.

Run alone: python tests/run.py session_store_hashed   (no network)

Older builds saved `.sessions.json` as {token: timestamp}. Whoever could read that file (an
engine allowed to read files, a backup, a copy of the state folder) could paste a token into a
cookie and be the owner. Every session is now keyed by the SHA-256 of its token.

What must hold:
1. Files left by an older build (raw tokens in both of them) are converted at startup. The
   device stays signed in, keeps its device details and its "keep me signed in" choice, and the
   raw tokens are gone from disk at once rather than at the next sign-in.
2. After a sign-in, the token is in neither file.
3. Nothing stored in the file works as a way to sign in.
4. The session id shown on the dashboard is the same value as before the change.
5. Ending a session by token, by id, and "all except this one" still work.
6. main.py no longer looks into the store with a token.
"""

from _paths import SERVER  # noqa: E402
import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp
from time import time as now

STATE_DIR = Path(mkdtemp(prefix='naota-session-hash-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
SESSIONS_FILE = STATE_DIR / '.sessions.json'
META_FILE = STATE_DIR / '.sessions_meta.json'

# Leave the state folder the way an older build did: raw tokens as the keys of both files.
OLD = 'old-device-token-AbC_123-xyz'
OLD_SHORT = 'old-short-session-token-456'
started = now()
SESSIONS_FILE.write_text(
    json.dumps({OLD: started - 3600, OLD_SHORT: started - 60}), encoding='utf-8'
)
legacy_meta = {
    OLD: {
        'ip': '203.0.113.5',
        'ua': 'Mozilla/5.0 (old)',
        'last': started - 120,
        'last_ip': '203.0.113.5',
    },
    OLD_SHORT: {
        'ip': '198.51.100.9',
        'ua': 'Mozilla/5.0 (short)',
        'last': started - 30,
        'remember': False,
    },
}
META_FILE.write_text(json.dumps(legacy_meta), encoding='utf-8')

import config as c  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  {detail}' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


def digest(token):
    return sha256(token.encode('utf-8')).hexdigest()


def disk_text():
    return SESSIONS_FILE.read_text(encoding='utf-8') + META_FILE.read_text(encoding='utf-8')


# Part 1: upgrading files written by an older build
check('an older session is still signed in after the upgrade', c.valid_session(OLD))
carried = [
    row
    for row in c.list_sessions()
    if (row['id'], row['ip'], row['ua']) == (digest(OLD)[:16], '203.0.113.5', 'Mozilla/5.0 (old)')
]
check('its device details came along', bool(carried))
check(
    'an unticked sign-in stays a short session',
    c.valid_session(OLD_SHORT) and not c.session_remembered(OLD_SHORT),
)
check(
    'the raw tokens left the disk at startup',
    not any(tok in disk_text() for tok in (OLD, OLD_SHORT)),
)
keys_on_disk = json.loads(SESSIONS_FILE.read_text(encoding='utf-8'))
check(
    'the file now holds the hashes',
    set(keys_on_disk) == {digest(OLD), digest(OLD_SHORT)},
    sorted(keys_on_disk),
)
check('a second load changes nothing', c._load_sessions() == c.SESSIONS)

# Even older: the file was just a list of tokens.
SESSIONS_FILE.write_text(json.dumps(['list-token-1']), encoding='utf-8')
check('the bare-list format is converted too', list(c._load_sessions()) == [digest('list-token-1')])
c._save_sessions()

# Part 2: a fresh sign-in
token = c.new_session('192.0.2.1', 'Mozilla/5.0 (new)', remember=False)
key = digest(token)
check('a new session is valid', c.valid_session(token))
check('the token of a new sign-in is in neither file', token not in disk_text())
check('the store is keyed by the hash of the token', key in c.SESSIONS and token not in c.SESSIONS)
check(
    'the device details are keyed the same way',
    key in c.SESSION_META and token not in c.SESSION_META,
)

# Part 3: what is stored is not a credential
check('the stored key does not sign anyone in', not c.valid_session(key))
check('nor does the id the dashboard shows', not c.valid_session(c.session_id(token)))
renewed = c.renew_session(key)
if not renewed:
    c.touch_session(key)
    c.drop_session(key)
check('a key cannot renew, touch or end a session', not renewed and c.valid_session(token))
check('an empty token is never valid', not c.valid_session('') and c._session_key('') == '')

# Part 4: the public id did not change
check(
    'session_id is the first 16 characters of the SHA-256, as before',
    c.session_id(token) == key[:16],
)
current = [row for row in c.list_sessions(token) if row['current']]
check(
    'the device list marks the current session by token',
    len(current) == 1
    and current[0]['id'] == c.session_id(token)
    and current[0]['remember'] is False,
)

# Part 5: ending sessions
first, second = c.new_session(), c.new_session()
check(
    'other_session_count leaves out the asking device',
    c.other_session_count(first) == len(c.SESSIONS) - 1,
)
check(
    'other_session_count of an unknown token counts every session',
    c.other_session_count('nope') == len(c.SESSIONS),
)
check(
    'live_session_keys lists every valid session by key',
    set(c.live_session_keys()) >= {digest(first), digest(second), key},
)
c.SESSIONS[digest(second)] = now() - c._SESSION_TTL - 10
check('and leaves out an expired one', digest(second) not in c.live_session_keys())
check(
    'a session ends by its public id',
    c.drop_session_by_id(c.session_id(first)) and not c.valid_session(first),
)
c.clear_sessions(keep=token)
check(
    "'sign out my other devices' keeps only the asking device",
    list(c.SESSIONS) == [key] and c.valid_session(token),
)
c.drop_session(token)
check('a session ends by its token', not c.valid_session(token) and not c.SESSIONS)

# Part 6: main.py asks config, and never indexes the store with a token itself
with open(os.path.join(SERVER, 'main.py'), encoding='utf-8') as handle:
    main_text = handle.read()
check(
    'main.py does not index the session store itself',
    'cfgmod.SESSIONS' not in main_text and 'cfgmod.SESSION_META' not in main_text,
)
check('the push filter matches sessions by key prefix', 'cfgmod.live_session_keys()' in main_text)
push_block = main_text[
    main_text.index('def _phien_bam(') : main_text.index('def _phien_con_hieu_luc(')
]
check(
    'and that prefix is the hash a push subscription keeps',
    'hashlib.sha256(str(token).encode()).hexdigest()' in push_block
    and 'digest[:_PUSH_SESSION_HASH_LEN]' in push_block,
)

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed')
print('all ok')
