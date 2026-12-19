"""When the owner's password is lost, the public account form stays shut to strangers, and the
security log records the real visitor's address.

Run alone: python tests/run.py setup_after_account_lost   (no network)

The incident of 2026-11-22, a repeat of 2026-11-12: on a VPS behind Cloudflare the owner's
password disappeared from settings.json. With no password set, POST /auth/setup accepts anyone,
and an unknown iPhone created an account named "newowner" from the login page. The security log
held only a Cloudflare edge address (172.71.219.14), not the visitor. In both cases tests had just
been run inside the live container, and the test runner had handed every test the container's
own NAOTA_STATE_DIR (the real settings) along with NAOTA_ADMIN_*.

What this file holds in place:
1. Tests never pick up the live state folder or the deploy variables (tests/python/_live_env.py,
   _paths, run.py).
2. write_settings will not drop the owner's password unless the caller asks for it, which only
   POST /auth/disable does.
3. Once an owner account has existed, the account form opens only on the machine itself or after
   the reset tool. With NAOTA_ADMIN_PASSWORD set, the account is simply restored from it, 2FA
   included.
4. The security log and the sign-in lockout both use the visitor's address, read correctly
   through Cloudflare and local proxies, and an address typed into a header by the visitor is
   never trusted.
"""

from _paths import ROOT, TEST_TMP  # noqa: E402
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

STATE = Path(mkdtemp(prefix='naota-setup-lost-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'  # like a VPS, the dashboard faces the Internet
for name in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_ADMIN_USER'):
    os.environ.pop(name, None)

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import security_log  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  ' + str(detail)[:300] if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


def logged(kind):
    return [row for row in security_log.recent(500) if row.get('event') == kind]


# How a visitor arrives through Cloudflare and the VPS reverse proxy (Traefik in Docker): the
# proxy connects from the Docker network and appends the Cloudflare edge that handed it the request.
EDGE = '172.71.219.14'
OWNER_IP = '198.51.100.7'
STRANGER_IP = '203.0.113.66'


def via_cloudflare(visitor, edge=EDGE):
    return {'X-Forwarded-For': f'{visitor}, {edge}', 'CF-Connecting-IP': visitor, 'X-Real-IP': edge}


remote = TestClient(main.app, client=('172.18.0.5', 41000), base_url='https://naota.example.com')
here = TestClient(main.app, client=('127.0.0.1', 50000), base_url='http://localhost:7777')
PW = 'chu-may-123'


def wipe_from_outside():
    """Recreate what the incident left behind: username, password and salt blanked in the file, 2FA intact."""
    doc = json.loads(c.SETTINGS_PATH.read_text(encoding='utf-8'))
    auth = doc.get('auth') or {}
    auth.update(username='', password_hash='', salt='')
    auth.pop('env_applied', None)
    doc['auth'] = auth
    c.SETTINGS_PATH.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
    # A hand edit is picked up after about a second; drop the cached signature instead of waiting.
    c._SETTINGS_SIG.drop()


def status():
    return remote.get('/auth/status').json()


def setup(client, user, password, headers=None):
    return client.post(
        '/auth/setup', data={'username': user, 'password': password}, headers=headers
    )


def login(user, password, visitor):
    return remote.post(
        '/auth/login',
        data={'username': user, 'password': password},
        headers=via_cloudflare(visitor),
    )


# Section 1: tests do not inherit anything from the live machine
sys.path.insert(0, str(ROOT / 'tests' / 'python'))
import _live_env  # noqa: E402

LIVE = {
    'NAOTA_STATE_DIR': '/data/state',
    'BRAINS_DIR': '/brains',
    'BRAIN_PATH': '/data/brain',
    'OBSIDIAN_VAULT_PATH': '/data/vault',
    'NAOTA_ADMIN_PASSWORD': 'not-a-real-one',
    'NAOTA_ADMIN_USER': 'owner',
    'NAOTA_HOST': '0.0.0.0',
    'NAOTA_PORT': '7777',
    'NAOTA_DEPLOY_TARGET': 'hostinger',
    'DOMAIN_NAME': 'naota.example.com',
    'WATCHTOWER_TOKEN': 'not-a-real-one',
    'PATH': os.environ['PATH'],
}
STATE_VARS = ('NAOTA_STATE_DIR', 'BRAINS_DIR', 'BRAIN_PATH', 'OBSIDIAN_VAULT_PATH')
DEPLOY_VARS = (
    'NAOTA_ADMIN_PASSWORD',
    'NAOTA_ADMIN_USER',
    'NAOTA_HOST',
    'NAOTA_PORT',
    'NAOTA_DEPLOY_TARGET',
    'DOMAIN_NAME',
    'WATCHTOWER_TOKEN',
)
scrubbed = _live_env.scrub(dict(LIVE))
check(
    'the live state folder and brains are dropped', scrubbed.keys().isdisjoint(STATE_VARS), scrubbed
)
check(
    'the deploy variables are dropped (admin password, bind, deploy target, domain, update token)',
    scrubbed.keys().isdisjoint(DEPLOY_VARS),
    scrubbed,
)
check('PATH is untouched', scrubbed.get('PATH') == os.environ['PATH'])
own_state = mkdtemp(prefix='naota-kept-')
check(
    'a state folder a test made in the temp folder is kept',
    _live_env.scrub({'NAOTA_STATE_DIR': own_state}).get('NAOTA_STATE_DIR') == own_state,
)
check(
    'a folder whose name merely starts like the temp folder is not',
    'NAOTA_STATE_DIR' not in _live_env.scrub({'NAOTA_STATE_DIR': str(TEST_TMP) + '-evil'}),
)

# Every test imports _paths first, and that import scrubs the process. Start a child with the
# container's variables, the way they would reach a test, and see what it can read.
inherited = {k: v for k, v in os.environ.items() if k != 'NAOTA_TEST_ENV_SCRUBBED'}
inherited.update({k: v for k, v in LIVE.items() if k != 'PATH'})
probe = (
    'import sys; sys.path.insert(0, sys.argv[1]); import _paths, os, json; '
    'print(json.dumps({k: os.environ.get(k) for k in sys.argv[2:]}))'
)
proc = subprocess.run(
    [sys.executable, '-c', probe, str(ROOT / 'tests' / 'python'), *sorted(LIVE)],
    env=inherited,
    capture_output=True,
    text=True,
    timeout=60,
)
visible = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
check(
    'a test process started inside the live container does not see its state, brains or admin password',
    visible and all(visible.get(k) is None for k in LIVE if k != 'PATH'),
    proc.stdout + proc.stderr,
)

# tests/run.py gives each test the same cleaned environment.
sys.path.insert(0, str(ROOT / 'tests'))
import run as test_runner  # noqa: E402

runner_env = test_runner.child_env(dict(LIVE))
check(
    'tests/run.py gives tests no live state folder and no admin password',
    'NAOTA_STATE_DIR' not in runner_env
    and 'NAOTA_ADMIN_PASSWORD' not in runner_env
    and runner_env.get('PYTHONIOENCODING') == 'utf-8',
    sorted(runner_env),
)

# Section 2: a brand-new install still opens the account form from anywhere
state = status()
check(
    'fresh install: needs setup, not locked',
    state.get('needs_setup') is True and state.get('setup_locked') is False,
    state,
)
resp = setup(remote, 'chu', PW, via_cloudflare(OWNER_IP))
check(
    'fresh install: the first account is created from a browser through Cloudflare',
    resp.json().get('ok') is True,
    resp.text,
)
setup_rows = logged('setup')
check(
    "the setup is logged with the visitor's address, not Cloudflare's",
    setup_rows and setup_rows[0].get('ip') == OWNER_IP,
    setup_rows,
)


# Section 3: an ordinary save never drops the owner's password
def save_with(change):
    settings = c.read_settings()
    change(settings)
    c.write_settings(settings)


save_with(lambda s: s['auth'].update(password_hash='', salt='', username=''))
check(
    "a save without the password keeps the owner's account",
    c.auth_enabled() and c.read_settings()['auth']['username'] == 'chu',
)
check(
    'and is logged as an alert',
    logged('account_clear_blocked') and security_log.level_of('account_clear_blocked') == 'alert',
)
save_with(lambda s: s.pop('auth'))
check('a save with the whole account block missing keeps it too', c.auth_enabled())
save_with(lambda s: s['auth'].update(password_hash='ab' * 32, salt='cd' * 16))
check(
    'a real password change still goes through',
    c.read_settings()['auth']['password_hash'] == 'ab' * 32,
)
real_hash, real_salt = c.hash_password(PW)
save_with(lambda s: s['auth'].update(password_hash=real_hash, salt=real_salt))

# Section 4: the password is wiped from the file and the form stays shut to strangers
wipe_from_outside()
c.auth_guard_check(grace=0)  # the running Naota notices and takes the new block on board
state = status()
check(
    'after the wipe: needs setup AND locked',
    state.get('needs_setup') is True and state.get('setup_locked') is True,
    state,
)
resp = setup(remote, 'newowner', 'stranger-123', via_cloudflare(STRANGER_IP))
check(
    'a stranger through Cloudflare cannot create an account (403)',
    resp.status_code == 403 and not c.auth_enabled(),
    resp.text,
)
check(
    'the refusal says how the owner gets back in',
    'NAOTA_ADMIN_PASSWORD' in resp.json().get('error', ''),
    resp.text,
)
blocked = logged('setup_blocked')
check(
    "the attempt is logged as an alert with the stranger's real address",
    blocked
    and (blocked[0].get('ip'), blocked[0].get('user')) == (STRANGER_IP, 'newowner')
    and security_log.level_of('setup_blocked') == 'alert',
    blocked,
)
resp = setup(here, 'x', 'stranger-123', {'X-Forwarded-For': STRANGER_IP})
check(
    "a tunnel on the machine (loopback with a forwarding header) is not 'the machine itself'",
    resp.status_code == 403 and not c.auth_enabled(),
    resp.text,
)
rebinding = TestClient(main.app, client=('127.0.0.1', 50001), base_url='http://evil.example')
resp = setup(rebinding, 'x', 'stranger-123')
check(
    "a page that rebinds its own name to 127.0.0.1 is not 'the machine itself' either",
    resp.status_code == 403 and not c.auth_enabled(),
    resp.text,
)
lan_device = TestClient(
    main.app, client=('192.168.1.20', 50000), base_url='http://192.168.1.10:7777'
)
resp = setup(lan_device, 'x', 'stranger-123')
check(
    'another device on the LAN cannot either',
    resp.status_code == 403 and not c.auth_enabled(),
    resp.text,
)

# The "an owner existed" mark outlives a stamp written after the wipe, and a stamp from an older
# version that has no mark at all.
check('owner_known after the guard re-stamped the empty block', c.owner_known())
stamp_file = STATE / '.auth_stamp.json'
stamp = json.loads(stamp_file.read_text(encoding='utf-8'))
stamp.pop('owner', None)
stamp_file.write_text(json.dumps(stamp), encoding='utf-8')
check('owner_known from the security log when the stamp has no mark', c.owner_known())

# Section 5: NAOTA_ADMIN_PASSWORD restores the account on its own and keeps 2FA
save_with(
    lambda s: s['auth'].__setitem__(
        'totp', {'enabled': True, 'secret': 'JBSWY3DPEHPK3PXP', 'recovery': [], 'last_step': 0}
    )
)
os.environ['NAOTA_ADMIN_PASSWORD'] = 'env-pass-123'
os.environ['NAOTA_ADMIN_USER'] = 'chu'
state = status()
check(
    'with the env password set, the status call restores the account',
    state.get('needs_setup') is False and c.auth_enabled(),
    state,
)
check('the restored account keeps 2FA', c.totp_enabled())
check(
    'and the restore is logged',
    any('restored' in (row.get('detail') or '') for row in logged('env_account_created')),
)
resp = login('chu', 'env-pass-123', OWNER_IP)
check(
    'the owner signs in with the env password (and is asked for the 2FA code)',
    resp.status_code == 401 and resp.json().get('needs_2fa') is True,
    resp.text,
)
for name in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_ADMIN_USER'):
    os.environ.pop(name, None)

# Section 6: from the machine itself, or after the reset tool, the owner can set a new password
wipe_from_outside()
resp = setup(here, 'chu', PW)
check(
    'the browser on the machine itself can set the account again',
    resp.json().get('ok') is True,
    resp.text,
)
check('and 2FA kept from before is back in force', c.totp_enabled())

sys.path.insert(0, str(ROOT / 'tools'))
import reset_auth  # noqa: E402

REOPEN = STATE / '.setup_reopen'
exit_code = reset_auth.main(['--state-dir', str(STATE), '--env-file', str(STATE / '.env-none')])
# The tool edits the file directly; a running Naota would see that a second later.
c._SETTINGS_SIG.drop()
check('reset tool runs', exit_code == 0)
check('reset tool leaves a reopen mark', REOPEN.is_file())
state = status()
check(
    'after the reset tool: needs setup and NOT locked',
    state.get('needs_setup') is True and state.get('setup_locked') is False,
    state,
)
resp = setup(remote, 'chu', PW, via_cloudflare(OWNER_IP))
check(
    'after the reset tool the owner can set a new password from their phone',
    resp.json().get('ok') is True,
    resp.text,
)
check('the reopen mark is used up', not REOPEN.exists())
wipe_from_outside()
check('a later wipe locks the form again', status().get('setup_locked') is True)
REOPEN.write_text(json.dumps({'ts': 1}), encoding='utf-8')
check('an old reopen mark (over a day) does not open it', status().get('setup_locked') is True)
REOPEN.unlink()

# POST /auth/disable is the single deliberate way to clear the account, and it still works from
# the machine itself.
resp = setup(here, 'chu', PW)
assert resp.json().get('ok'), resp.text
c.totp_tat()
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
resp = here.post('/auth/disable', data={'password': PW})
check(
    'turning login off on the machine itself still clears the password',
    resp.json().get('ok') is True and not c.auth_enabled(),
    resp.text,
)
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
check(
    'and that does not count as a blocked clear',
    not any(
        row.get('ts', 0) > 0 and 'disable' in (row.get('detail') or '')
        for row in logged('account_clear_blocked')
    ),
)
os.environ['NAOTA_ADMIN_PASSWORD'] = 'env-pass-123'
state = status()
check(
    'login turned off on purpose: the form is a first one again, and the env password waits for the next boot',
    state.get('needs_setup') is True
    and state.get('setup_locked') is False
    and not c.auth_enabled(),
    state,
)
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)


# Section 7: finding the real visitor's address
class FakeRequest:
    def __init__(self, peer, headers):
        self.client = type('Peer', (), {'host': peer})()
        self.headers = {key.lower(): value for key, value in headers.items()}


def visitor(peer, headers):
    return security_log.client_ip(FakeRequest(peer, headers))


PROXY = '172.18.0.5'
check(
    'Cloudflare -> proxy on the Docker network: the visitor',
    visitor(PROXY, via_cloudflare(OWNER_IP)) == OWNER_IP,
)
check(
    'Cloudflare -> proxy, IPv6 edge: the visitor',
    visitor(PROXY, via_cloudflare('2001:db8::7', edge='2400:cb00:2049:1::a29f:1')) == '2001:db8::7',
)
check(
    'Cloudflare edge straight to Naota: the visitor',
    visitor(EDGE, {'CF-Connecting-IP': OWNER_IP}) == OWNER_IP,
)
check(
    'cloudflared on the machine: the visitor',
    visitor('127.0.0.1', {'CF-Connecting-IP': OWNER_IP, 'X-Forwarded-For': OWNER_IP}) == OWNER_IP,
)
check(
    "a visitor's own X-Forwarded-For is ignored behind a proxy (the proxy's entry wins)",
    visitor(PROXY, {'X-Forwarded-For': f'1.2.3.4, {STRANGER_IP}'}) == STRANGER_IP,
)
check(
    "a visitor's CF-Connecting-IP is ignored when the hop is not Cloudflare",
    visitor(PROXY, {'X-Forwarded-For': STRANGER_IP, 'CF-Connecting-IP': '1.2.3.4'}) == STRANGER_IP,
)
check(
    'a visitor straight from the Internet cannot pick an address',
    visitor(STRANGER_IP, {'X-Forwarded-For': '1.2.3.4', 'CF-Connecting-IP': '1.2.3.4'})
    == STRANGER_IP,
)
forged = {'X-Forwarded-For': f'1.2.3.4, {OWNER_IP}, {EDGE}', 'CF-Connecting-IP': OWNER_IP}
check(
    'through Cloudflare a forged X-Forwarded-For before the edge is ignored',
    visitor(PROXY, forged) == OWNER_IP,
)
check(
    'a broken CF-Connecting-IP falls back to the edge address',
    visitor(PROXY, {'X-Forwarded-For': EDGE, 'CF-Connecting-IP': 'not-an-ip'}) == EDGE,
)
check('the browser on the machine itself: loopback', visitor('127.0.0.1', {}) == '127.0.0.1')

# The sign-in lockout counts per visitor, not per Cloudflare edge. Before, one stranger guessing
# passwords through an edge locked out the owner arriving through the same edge (the log of
# 2026-11-22 shows login_locked against an edge address).
resp = setup(here, 'chu', PW)  # login was switched off a moment ago
assert resp.json().get('ok'), resp.text
main._LOGIN_FAILS.clear()
saved_max = main._LOGIN_MAX_FAILS
main._LOGIN_MAX_FAILS = 2
for _attempt in range(2):
    login('chu', 'wrong-pass', STRANGER_IP)
resp = login('chu', 'wrong-pass', STRANGER_IP)
check('the stranger is locked out', resp.status_code == 429, resp.text)
resp = login('chu', PW, OWNER_IP)
check(
    'the owner coming through the same Cloudflare edge is not', resp.status_code != 429, resp.text
)
main._LOGIN_MAX_FAILS = saved_max
main._LOGIN_FAILS.clear()

# Section 8: the dashboard turns the locked form into a sign-in page with an explanation
app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
check('the dashboard knows setup_locked', 'setup_locked' in app_js and 'app.setup_locked' in app_js)
for lang in ('vi', 'en'):
    strings = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(f'{lang}.json has the locked-setup text', bool(strings.get('app.setup_locked')))
    check(
        f'{lang}.json labels the new security events',
        all(bool(strings.get(k)) for k in ('sec.ev.setup_blocked', 'sec.ev.account_clear_blocked')),
    )

print()
if not failures:
    print('All setup_after_account_lost tests passed.')
else:
    print(f'{len(failures)} test FAILED: ' + ', '.join(failures))
    sys.exit(1)
