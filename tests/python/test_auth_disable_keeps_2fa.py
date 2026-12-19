"""Turning off login must not cost the owner their 2FA, nor leave the machine open (security report
C2).

    python tests/run.py auth_disable      (no network)

Before, POST /auth/disable took no password, accepted an API token and replaced the whole `auth`
block, 2FA included. One click on a borrowed session turned 2FA off for good, and on a machine
behind a tunnel it left the dashboard (and its Terminal) open to the Internet. This file pins the
new contract:

1. browser session only, the current password, and a 2FA code when 2FA is on;
2. refused on a public bind and on a request that arrives through a tunnel or proxy;
3. the 2FA config survives, and is back in force once a password is set again."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-auth-disable-test-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)

from fastapi.testclient import TestClient  # noqa: E402
import config as cfg_mod  # noqa: E402
import main  # noqa: E402
import totp  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


# The browser on the machine itself: loopback address, no forwarding header.
client = TestClient(main.app, client=('127.0.0.1', 50000), base_url='http://localhost:7777')
PASSWORD = 'matkhau123'
TOTP_SECRET = totp.sinh_secret()
RECOVERY = totp.sinh_ma_khoi_phuc()


# A code the server accepts right now: the used-step mark is rewound and the current step returned.
# Codes are single use, so a test that signs in more than once within 30 seconds needs this.
def fresh_code():
    step = totp.buoc_hien_tai()
    cfg_mod.totp_set(secret=None, last_step=step - 2)
    return totp.ma_cua_buoc(TOTP_SECRET, step)


def set_account_with_2fa():
    settings_now = cfg_mod.read_settings()
    settings_now['auth'] = {
        'username': 'admin',
        **dict(zip(('password_hash', 'salt'), cfg_mod.hash_password(PASSWORD))),
    }
    cfg_mod.write_settings(settings_now)
    cfg_mod.totp_set(secret=TOTP_SECRET, enabled=True, recovery=RECOVERY, last_step=0)
    main._LOGIN_FAILS.clear()
    client.cookies.clear()
    resp = client.post(
        '/auth/login', data={'username': 'admin', 'password': PASSWORD, 'code': fresh_code()}
    )
    assert resp.json().get('ok'), resp.text


def post_disable(**data):
    return client.post('/auth/disable', data=data, headers=data.pop('_headers', None) or {})


# Part 1: what the disable call asks for (password, plus the code when 2FA is on).
set_account_with_2fa()
resp = post_disable()
record('no password -> 401', resp.status_code == 401)
resp = post_disable(password='sai')
record(
    'wrong password -> 401, and does not reveal needs_2fa',
    resp.status_code == 401 and resp.json().get('needs_2fa') is None,
)
resp = post_disable(password=PASSWORD)
record(
    'right password, no code -> 401 needs_2fa (the dashboard then asks for the code)',
    resp.status_code == 401 and resp.json().get('needs_2fa') is True,
)
resp = post_disable(password=PASSWORD, code='000000')
record('wrong code -> 401', resp.status_code == 401)
record(
    'login is still on after the refused attempts',
    cfg_mod.auth_enabled() and cfg_mod.totp_enabled(),
)


# An API token never turns login off, not even a full one: only a browser session may.
tok = cfg_mod.create_api_token('t', 'full')['token']
_cookie_jar = dict(client.cookies)
client.cookies.clear()
# Part 2: never from a machine reachable from outside (proxy or tunnel headers, a public server, a
# LAN device).
resp = client.post(
    '/auth/disable',
    data={'password': PASSWORD, 'code': fresh_code()},
    headers={'Authorization': f'Bearer {tok}'},
)
record(
    'API token -> 403 (browser session only)', resp.status_code == 403 and cfg_mod.auth_enabled()
)
for cookie_name, cookie_val in _cookie_jar.items():
    client.cookies.set(cookie_name, cookie_val)


resp = client.post(
    '/auth/disable',
    data={'password': PASSWORD, 'code': fresh_code()},
    headers={'X-Forwarded-For': '203.0.113.9'},
)
record(
    'through a proxy/tunnel (forwarding header) -> 403',
    resp.status_code == 403 and cfg_mod.auth_enabled(),
)
resp = client.post(
    '/auth/disable',
    data={'password': PASSWORD, 'code': fresh_code()},
    headers={'CF-Connecting-IP': '203.0.113.9'},
)
record('through a cloudflared tunnel -> 403', resp.status_code == 403 and cfg_mod.auth_enabled())
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
resp = post_disable(password=PASSWORD, code=fresh_code())
record('public server (require_login) -> 403', resp.status_code == 403 and cfg_mod.auth_enabled())
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
lan_client = TestClient(main.app, client=('192.168.1.20', 50000), base_url='http://localhost:7777')
for cookie_name, cookie_val in dict(client.cookies).items():
    lan_client.cookies.set(cookie_name, cookie_val)
resp = lan_client.post('/auth/disable', data={'password': PASSWORD, 'code': fresh_code()})
record('from another device on the LAN -> 403', resp.status_code == 403 and cfg_mod.auth_enabled())


# Part 3: the real thing, and 2FA survives it.
resp = post_disable(password=PASSWORD, code=fresh_code())
record('password + code on the machine itself -> ok', resp.json().get('ok') is True)
settings_now = cfg_mod.read_settings()
record('login is off (no password left)', not cfg_mod.auth_enabled(settings_now))
record(
    'CANARY: 2FA config is KEPT (enabled + same secret)',
    cfg_mod.totp_enabled(settings_now) and cfg_mod.totp_secret(settings_now) == TOTP_SECRET,
)
record(
    'old sessions are dropped',
    not cfg_mod.valid_session(dict(client.cookies).get('naota_session', '')),
)


# Setting a password again brings 2FA back into force.
resp = client.post('/auth/setup', data={'username': 'admin', 'password': PASSWORD})
record('setup again -> ok', resp.json().get('ok') is True)
record(
    'CANARY: 2FA is still on after setup',
    cfg_mod.totp_enabled() and cfg_mod.totp_secret() == TOTP_SECRET,
)
client.cookies.clear()
resp = client.post('/auth/login', data={'username': 'admin', 'password': PASSWORD})
record(
    'and the login page asks for the code again',
    resp.status_code == 401 and resp.json().get('needs_2fa') is True,
)


resp = client.post(
    '/auth/login', data={'username': 'admin', 'password': PASSWORD, 'code': fresh_code()}
)
record('sign in again with a code', resp.json().get('ok') is True)
# A recovery code also works, and is spent.
resp = post_disable(password=PASSWORD, code=RECOVERY[0])
record('recovery code accepted to turn login off', resp.json().get('ok') is True)
record('and that recovery code is spent', cfg_mod.totp_recovery_left() == len(RECOVERY) - 1)


# NAOTA_ADMIN_PASSWORD creating the account at boot must not drop the kept 2FA either.
os.environ['NAOTA_ADMIN_PASSWORD'] = 'envpass123'
record('env admin is created', cfg_mod.provision_admin_from_env() == 'created')
record(
    'CANARY: 2FA kept when the env creates the account',
    cfg_mod.totp_enabled() and cfg_mod.totp_secret() == TOTP_SECRET,
)
os.environ.pop('NAOTA_ADMIN_PASSWORD', None)


# Turning 2FA off for real still works and still wipes it.
cfg_mod.totp_tat()
record('totp_tat still turns 2FA off', not cfg_mod.totp_enabled() and cfg_mod.kept_totp() == {})


# Part 4: source canaries on the disable route.
_main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
_route_src = _main_src[_main_src.index('@app.post("/auth/disable")') :]
_route_src = _route_src[: _route_src.index('\n@app.')]
record('CANARY: /auth/disable asks for a browser session', '_doi_phien_that(request)' in _route_src)
record(
    'CANARY: /auth/disable no longer builds a fresh auth object',
    'cfg["auth"] = {"username": ""' not in _route_src,
)
record(
    'CANARY: /auth/disable is not public',
    '"/auth/disable"'
    not in _main_src[
        _main_src.index('_AUTH_PUBLIC_EXACT = ') : _main_src.index('_AUTH_PUBLIC_EXACT = ') + 400
    ],
)

print()
if _failures:
    print(f'{len(_failures)} test FAILED: ' + ', '.join(_failures))
    sys.exit(1)
print('All auth_disable tests passed.')
