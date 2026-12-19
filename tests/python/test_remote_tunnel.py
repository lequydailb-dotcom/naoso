"""Reaching Naota from outside the house: server/remote_tunnel.py and routes/remote_access.py.

    python tests/run.py remote_tunnel      (offline: small fake cloudflared / tailscale scripts)

The owner pastes something into Settings and expects to open Naota from anywhere. What we hold
the feature to:

1. Parsing: the token is dug out of a bare paste or of Cloudflare's install command, the
   download name matches the OS and CPU, and the log lines carrying the public link are read.
2. Secrecy: the token sits encrypted in settings, GET /settings never echoes it, and cloudflared
   receives it through an environment variable instead of its argument list.
3. Password rule: no password means no tunnel; losing the password stops a running tunnel; and
   login stays mandatory while the tunnel is up.
4. Lifecycle: the dashboard switch really starts and stops the child process, and a leftover
   process from an earlier run gets killed.
5. Tailscale: refused unless installed and signed in, shows the "enable HTTPS" link and retries,
   turns `tailscale serve` off on disable, mode switch and password loss, and survives a restart.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-remote-tunnel-test-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '0'
for leftover in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_HOST', 'NAOTA_PORT'):
    os.environ.pop(leftover, None)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import remote_tunnel as rt  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  ({detail})' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{note}")
    if not passed:
        failures.append(label)


def wait_for(condition, seconds=10.0):
    """Poll `condition` every 100 ms until it holds or the time runs out."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # kill(0) still succeeds on a zombie, which for this test counts as gone.
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().split()
    except Exception:
        return True
    return fields[2] != 'Z'


def tunnel_status():
    return rt.MANAGER.status()


def state_is(expected):
    return lambda: tunnel_status()['state'] == expected


def quick_link_up():
    status = tunnel_status()
    return status['state'] == 'running' and status['url'].endswith('.trycloudflare.com')


def pid_file():
    return Path(c.STATE_DIR) / 'remote-tunnel.pid'


def give_owner_password(password):
    settings = c.read_settings()
    hashed, salt = c.hash_password(password)
    settings['auth'] = {'username': 'admin', 'password_hash': hashed, 'salt': salt}
    c.write_settings(settings)
    main._LOGIN_FAILS.clear()


def take_owner_password():
    settings = c.read_settings()
    settings['auth'] = {'username': 'admin'}
    # A plain write keeps the old password; clear_account is what actually drops it.
    c.write_settings(settings, clear_account=True)


def last_line(path):
    return path.read_text().splitlines()[-1]


secret_blob = {
    'a': 'acc0123456789',
    't': '1234abcd-0000-4000-8000-feedfacecafe',
    's': base64.b64encode(b'x' * 32).decode(),
}
TOKEN = base64.b64encode(json.dumps(secret_blob).encode()).decode()

# ---- 1. parsing helpers ---------------------------------------------------------------------

check('a bare token is taken as is', rt.extract_token(TOKEN) == TOKEN)
pasted_forms = [
    ('found in the Windows service command', f'cloudflared.exe service install {TOKEN}'),
    (
        'found in the macOS brew + sudo command',
        f'brew install cloudflared && \nsudo cloudflared service install {TOKEN}',
    ),
    (
        'found in a docker run line',
        f'docker run cloudflare/cloudflared:latest tunnel --no-autoupdate run --token {TOKEN}',
    ),
]
for label, pasted in pasted_forms:
    check(label, rt.extract_token(pasted) == TOKEN)
check(
    'nonsense yields an empty token',
    rt.extract_token('cloudflared service install hello eyJhbGciOiJIUzI1NiJ9.abc.def') == '',
)
check(
    'token_info exposes the tunnel id',
    (rt.token_info(TOKEN) or {}).get('tunnel_id', '').startswith('1234abcd'),
)

release_files = [
    ('Windows', 'AMD64', 'cloudflared-windows-amd64.exe'),
    ('Windows', 'ARM64', 'cloudflared-windows-arm64.exe'),
    ('Darwin', 'arm64', 'cloudflared-darwin-arm64.tgz'),
    ('Darwin', 'x86_64', 'cloudflared-darwin-amd64.tgz'),
    ('Linux', 'x86_64', 'cloudflared-linux-amd64'),
    ('Plan9', 'mips', ''),
]
for os_name, cpu, wanted in release_files:
    check(f'release file for {os_name}/{cpu} is {wanted!r}', rt.asset_name(os_name, cpu) == wanted)

banner = '2026-10-20T03:47:15Z INF |  https://brave-tiny-otter.trycloudflare.com                          |'
check(
    'the quick link is read out of the printed box',
    rt.parse_quick_url(banner) == 'https://brave-tiny-otter.trycloudflare.com',
)
check(
    'the api.trycloudflare.com request is not mistaken for the link',
    rt.parse_quick_url(
        'failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel"'
    )
    == '',
)
cfg_line = (
    '2026-10-20T03:47:15Z INF Updated to new configuration config="{\\"ingress\\":[{\\"hostname\\":'
    '\\"Naota.Example.com\\", \\"service\\":\\"http://localhost:7777\\"}, {\\"service\\":\\"http_status:404\\"}],'
    ' \\"warp-routing\\":{\\"enabled\\":false}}" version=3'
)
check(
    'hostname and service come out of the token-tunnel config line',
    rt.parse_ingress(cfg_line) == [('naota.example.com', 'http://localhost:7777')],
)
check('other log lines are not config lines', rt.parse_ingress('INF Starting tunnel') is None)
for service, points_here in [
    ('http://localhost:7777', True),
    ('http://127.0.0.1:7777', True),
    ('http://localhost:8080', False),
    ('http://192.168.1.5:7777', False),
]:
    check(
        f'{service} {"is" if points_here else "is not"} this Naota',
        bool(rt.service_points_here(service)) == points_here,
    )
check('the default target is loopback on our port', rt.local_target() == 'http://127.0.0.1:7777')

# ---- 2. settings storage ----------------------------------------------------------------------

check('with the tunnel off, NAOTA_REQUIRE_LOGIN=0 wins', c.require_login() is False)
c.update_settings({'remote_tunnel': {'enabled': False, 'mode': 'token', 'token': TOKEN}})
on_disk = json.loads(c.SETTINGS_PATH.read_text(encoding='utf-8'))
check(
    'the saved token is encrypted',
    str(on_disk.get('remote_tunnel', {}).get('token', '')).startswith('enc:'),
)
check('reading settings decrypts it again', c.read_settings()['remote_tunnel']['token'] == TOKEN)
check('the token is absent from GET /settings', TOKEN not in json.dumps(main.settings_get()))
c.update_settings({'remote_tunnel': {'enabled': True}})
check('with the tunnel on, login is forced regardless', c.require_login() is True)
c.update_settings({'remote_tunnel': {'enabled': False, 'token': ''}})

# ---- 3. cloudflared through the routes --------------------------------------------------------

scratch = Path(tempfile.mkdtemp(prefix='naota-fake-cf-'))
calls = scratch / 'calls.log'
fake = scratch / 'cloudflared'
fake.write_text(f"""#!{sys.executable}
import os
import sys
import time

argv = sys.argv[1:]
with open({str(calls)!r}, "a") as log:
    log.write(" ".join(argv) + "|" + os.environ.get("TUNNEL_TOKEN", "") + "\\n")
first_line = "INF |  https://brave-tiny-otter.trycloudflare.com   |" if "--url" in argv else {cfg_line!r}
print(first_line, flush=True)
print("INF Registered tunnel connection connIndex=0 location=sin01", flush=True)
time.sleep(120)
""")
fake.chmod(0o755)


def refuse_download():
    raise AssertionError('must not download in this test')


rt.MANAGER._find = lambda: str(fake)
rt.MANAGER._install = refuse_download
rt.PASSWORD_CHECK_EVERY = 1

browser = TestClient(main.app, client=('127.0.0.1', 50000), base_url='http://localhost:7777')
PW = 'matkhau123'


def enable(**form):
    return browser.post('/remote-access/enable', data=form)


def sign_in():
    return browser.post('/auth/login', data={'username': 'admin', 'password': PW})


resp = enable(mode='quick')
check(
    'without a password: 409 need_password and no process',
    resp.status_code == 409 and resp.json().get('need_password') and rt.MANAGER._proc is None,
)

give_owner_password(PW)
check('owner signs in', sign_in().json().get('ok') is True)

api_token = c.create_api_token('t', 'full')['token']
session_cookies = dict(browser.cookies)
browser.cookies.clear()
resp = browser.post(
    '/remote-access/enable',
    data={'mode': 'quick'},
    headers={'Authorization': f'Bearer {api_token}'},
)
check('a bearer API token gets 403: only a browser session may do this', resp.status_code == 403)
for cookie_name, cookie_value in session_cookies.items():
    browser.cookies.set(cookie_name, cookie_value)

resp = enable(mode='quick')
check('quick mode is accepted', resp.status_code == 200 and resp.json().get('ok'), resp.text)
check('quick mode comes up with a trycloudflare link', wait_for(quick_link_up))
quick_call = last_line(calls)
check(
    'cloudflared is aimed at this server',
    '--url http://127.0.0.1:7777' in quick_call and '--no-autoupdate' in quick_call,
    quick_call,
)
quick_pid = rt.MANAGER._proc.pid
check('the pid file holds the child pid', pid_file().read_text().strip() == str(quick_pid))

resp = browser.post('/auth/disable', data={'password': PW})
check(
    'login cannot be switched off while the tunnel runs',
    resp.status_code == 403 and c.auth_enabled(),
)

check(
    'a paste with no token in it is a 400',
    enable(mode='token', token='not a token at all').status_code == 400,
)
resp = enable(mode='token', token=f'cloudflared.exe service install {TOKEN}')
check(
    'token mode accepts the pasted install command',
    resp.status_code == 200 and resp.json().get('ok'),
    resp.text,
)
check(
    'the quick tunnel is gone before the named one starts',
    wait_for(lambda: not process_alive(quick_pid), 5),
)


def named_link_up():
    status = tunnel_status()
    return status['url'] == 'https://naota.example.com' and status['state'] == 'running'


check("token mode comes up on the owner's hostname", wait_for(named_link_up))
cli_args, token_from_env = last_line(calls).split('|', 1)
check('the token travels in TUNNEL_TOKEN', token_from_env == TOKEN)
check(
    'the token is not in argv',
    TOKEN not in cli_args and cli_args.startswith('tunnel --no-autoupdate run'),
    cli_args,
)
status = tunnel_status()
check(
    'status reports the tunnel id but never the token',
    status['has_token'] and status['tunnel_id'] == '1234abcd' and TOKEN not in json.dumps(status),
)
check('the ingress points here, so no mismatch warning', status['service_mismatch'] == [])

resp = enable(mode='token')
check(
    'enabling again with an empty box reuses the stored token',
    resp.status_code == 200 and c.read_settings()['remote_tunnel']['token'] == TOKEN,
)
check('... and the tunnel runs again', wait_for(state_is('running')))

# Simulate reset-auth while the tunnel is up: the watchdog has to pull the plug.
named_pid = rt.MANAGER._proc.pid
take_owner_password()
check(
    'once the password is gone cloudflared stops within seconds',
    wait_for(lambda: not process_alive(named_pid), 8),
)
reason = tunnel_status()['error'].lower() if wait_for(state_is('error')) else ''
check('... and the status explains why', 'mật khẩu' in reason or 'password' in reason, reason)

# Password back, tunnel on, then switched off from the dashboard.
give_owner_password(PW)
browser.cookies.clear()
sign_in()
resp = enable(mode='quick')
check('back on', resp.status_code == 200 and wait_for(state_is('running')))
final_pid = rt.MANAGER._proc.pid
resp = browser.post('/remote-access/disable')
check(
    'switching off: state off and the process exits',
    resp.status_code == 200
    and resp.json().get('state') == 'off'
    and wait_for(lambda: not process_alive(final_pid), 5),
)
check('switching off removes the pid file', not pid_file().exists())
check('switching off restores the normal login rule', c.require_login() is False)

# ---- 4. tailscale mode ------------------------------------------------------------------------

ts_state = scratch / 'ts_state.json'
ts_calls = scratch / 'ts_calls.log'
fake_ts = scratch / 'tailscale'
fake_ts.write_text(f"""#!{sys.executable}
import json
import sys
import time

argv = sys.argv[1:]
with open({str(ts_state)!r}) as handle:
    state = json.load(handle)
with open({str(ts_calls)!r}, "a") as log:
    log.write(" ".join(argv) + "\\n")
if argv[:2] == ["status", "--json"]:
    me = {{"DNSName": "May-Cua-Lan.tail1234.ts.net.", "TailscaleIPs": ["100.101.102.103"]}}
    print(json.dumps({{"BackendState": state["backend"], "Self": me}}))
elif argv and argv[0] == "serve":
    if argv[-1] == "off":
        sys.exit(0)
    if not state["https"]:
        print("Serve is not enabled on your tailnet.\\nTo enable, visit:\\n\\n    https://login.tailscale.com/f/serve?node=n123abc\\n", flush=True)
        time.sleep(60)
    print("Available within your tailnet:\\n\\nhttps://may-cua-lan.tail1234.ts.net/\\n|-- proxy " + argv[-1])
""")
fake_ts.chmod(0o755)


def ts_set(backend='Running', https=True):
    ts_state.write_text(json.dumps({'backend': backend, 'https': https}))
    rt.MANAGER._ts_cache = (0.0, None)


def ts_lines():
    if not ts_calls.exists():
        return []
    return ts_calls.read_text().splitlines()


def serve_offs():
    return ts_lines().count('serve --https=443 off')


rt.TS_SERVE_TIMEOUT = 2
rt.TS_RETRY_EVERY = 1
ts_set()
info = rt.tailscale_info(str(fake_ts))
expected_info = {
    'installed': True,
    'backend': 'Running',
    'dns_name': 'may-cua-lan.tail1234.ts.net',
    'ip': '100.101.102.103',
}
check('tailscale_info reports state, name and address', info == expected_info, info)
check('no binary means installed is False', rt.tailscale_info('')['installed'] is False)

rt.MANAGER._ts_find = lambda: ''
rt.MANAGER._ts_cache = (0.0, None)
resp = enable(mode='tailscale')
check(
    'tailscale missing: 409 need_tailscale',
    resp.status_code == 409 and resp.json().get('need_tailscale'),
)
check('status says tailscale is not installed', tunnel_status()['tailscale']['installed'] is False)

rt.MANAGER._ts_find = lambda: str(fake_ts)
ts_set(backend='NeedsLogin')
resp = enable(mode='tailscale')
check(
    'tailscale signed out: 409 need_tailscale_login',
    resp.status_code == 409 and resp.json().get('need_tailscale_login'),
)

ts_set(backend='Running', https=False)
resp = enable(mode='tailscale')
check('tailscale mode is accepted', resp.status_code == 200 and resp.json().get('ok'), resp.text)


def waiting_for_https():
    status = tunnel_status()
    return (
        status['enable_url'] == 'https://login.tailscale.com/f/serve?node=n123abc'
        and status['state'] == 'waiting'
    )


def tailnet_link_up():
    status = tunnel_status()
    return status['state'] == 'running' and status['url'] == 'https://may-cua-lan.tail1234.ts.net'


check('HTTPS still off: waiting, with the link to enable it', wait_for(waiting_for_https, 10))
ts_set(backend='Running', https=True)
check(
    'after the owner turns HTTPS on, Naota retries alone and runs on ts.net',
    wait_for(tailnet_link_up, 15),
)
check(
    'serve forwards :443 to this server',
    'serve --bg --https=443 http://127.0.0.1:7777' in ts_lines(),
    ts_lines()[-3:],
)
check(
    'tailscale mode starts no cloudflared',
    rt.MANAGER._proc is None or rt.MANAGER._proc.poll() is not None,
)

offs_before = serve_offs()
take_owner_password()
check(
    'password gone: tailscale serve is switched off',
    wait_for(lambda: serve_offs() > offs_before, 8),
)
check('... and the state is error', wait_for(state_is('error')))

give_owner_password(PW)
browser.cookies.clear()
sign_in()
resp = enable(mode='tailscale')
check('tailscale back on', resp.status_code == 200 and wait_for(state_is('running')))
offs_before = serve_offs()
resp = enable(mode='quick')
check(
    'moving to the quick link turns serve off once',
    resp.status_code == 200 and serve_offs() == offs_before + 1,
)
check('... and the quick tunnel comes up', wait_for(quick_link_up))


def tailscale_running():
    status = tunnel_status()
    return status['mode'] == 'tailscale' and status['state'] == 'running'


resp = enable(mode='tailscale')
check('and back to tailscale', resp.status_code == 200 and wait_for(tailscale_running))
offs_before = serve_offs()
rt.MANAGER.stop(wait=3, keep_serve=True)
check(
    'a server shutdown leaves the serve entry alone (tailscaled owns it)',
    serve_offs() == offs_before,
)
rt.MANAGER.start()
check('starting again puts it back', wait_for(state_is('running')))
resp = browser.post('/remote-access/disable')
check(
    'switching off turns serve off',
    resp.status_code == 200
    and serve_offs() == offs_before + 1
    and resp.json().get('state') == 'off',
)

# ---- 5. leftovers from a previous run ---------------------------------------------------------

leftover_cf = subprocess.Popen(
    [str(fake), 'tunnel', '--url', 'http://127.0.0.1:7777'], stdout=subprocess.DEVNULL
)
pid_file().write_text(str(leftover_cf.pid))
time.sleep(0.3)
check(
    'a leftover cloudflared gets killed',
    rt.kill_stray() is True and wait_for(lambda: leftover_cf.poll() is not None, 5),
)
unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
pid_file().write_text(str(unrelated.pid))
check(
    'a pid belonging to something else is not touched',
    rt.kill_stray() is False and unrelated.poll() is None,
)
unrelated.kill()

rt.MANAGER.stop()
if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nOK - test_remote_tunnel: all pass')
