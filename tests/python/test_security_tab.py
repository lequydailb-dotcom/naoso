"""The account security work: log, alerts, the Security tab, and guards around secret files.

Run alone: python tests/run.py security_tab   (no network)

What prompted it: on one VPS someone edited settings.json directly and swapped the username,
the password and the 2FA. The owner's browser stayed signed in, no record said when or from
where it happened, and the only way back was a Python one-liner typed in a root shell.
The pieces pinned below:

1. A security log of sign-ins (success, wrong password, wrong code) and account changes, with
   IP and device, and never a secret value.
2. A sign-in from a network not seen before raises an alert for the owner.
3. The Security tab's data at /auth/security: signed-in devices, sign out one or all the
   others; a browser session is required.
4. An edit to the account block of settings.json made outside Naota ends every session and is
   logged and alerted.
5. NAOTA_RESET_2FA switches 2FA off, once for each value it is given.
6. AI engines are refused when a shell command or tool call reaches for a secret file
   (secret_guard.py).
7. The Hostinger compose file binds port 7777 to 127.0.0.1 as soon as DOMAIN_NAME is set.
8. The dashboard side of the Security tab.
"""

from _paths import ROOT  # noqa: E402
import json
import os
import time
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-sec-tab-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
for unset in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_RESET_2FA'):
    os.environ.pop(unset, None)

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import security_log  # noqa: E402
import secret_guard  # noqa: E402
import coding_terminal  # noqa: E402
import totp  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


PASSWORD = 'matkhau123'
CHROME_UA = 'Mozilla/5.0 (Windows NT 10.0) Chrome/130.0'
DENIED = (401, 403)


def set_account(pw=PASSWORD, user='owner'):
    settings = c.read_settings()
    digest, salt = c.hash_password(pw)
    settings['auth'] = {'username': user, 'password_hash': digest, 'salt': salt}
    c.write_settings(settings)


def browser(ip='203.0.113.10', ua=CHROME_UA):
    # The socket peer is 127.0.0.1 and the visitor is in X-Forwarded-For, the way a request
    # arrives through Caddy running on the same machine.
    tc = TestClient(main.app, base_url='http://127.0.0.1:7777', client=('127.0.0.1', 50000))
    tc.headers.update({'x-forwarded-for': ip, 'user-agent': ua})
    return tc


def sign_in(tc, password=PASSWORD):
    return tc.post('/auth/login', data={'username': 'owner', 'password': password})


def logged(kind=None):
    return [row for row in security_log.recent(500) if kind is None or row.get('event') == kind]


def alerted(kind, alerts):
    return any(row.get('event') == kind for row in alerts)


def security_status(tc):
    return tc.get('/auth/security').status_code


set_account()

# 1) Sign-ins land in the security log
laptop = browser()
resp = sign_in(laptop, 'sai-mat-khau')
check('wrong password refused', resp.status_code == 401)
failed_rows = logged('login_fail')
check(
    'wrong password is logged with the visitor IP (behind a local proxy) and device',
    failed_rows
    and failed_rows[0].get('ip') == '203.0.113.10'
    and 'Chrome' in failed_rows[0].get('ua', ''),
    failed_rows[:1],
)
check(
    'the log never holds the typed password',
    'sai-mat-khau' not in json.dumps(security_log.recent(500)),
)
resp = sign_in(laptop)
check('right password signs in', resp.status_code == 200 and resp.json().get('ok'))
ok_rows = logged('login_ok')
check('successful sign-in is logged', ok_rows and ok_rows[0].get('user') == 'owner')
check('first sign-in of the machine is not a new-network alert', not logged('login_new_network'))
check(
    'security log file sits in the state folder (survives updates)',
    (c.STATE_DIR / 'security_log.jsonl').is_file(),
)

# 2) A network never seen before raises an alert
security_log.drain_alerts()
phone_client = browser(
    ip='198.51.100.77', ua='Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1'
)
check('second device signs in', sign_in(phone_client).status_code == 200)
new_net = logged('login_new_network')
check(
    'sign-in from another /24 network is flagged',
    new_net and new_net[0].get('ip') == '198.51.100.77',
)
check(
    'and queued as an alert for the owner',
    alerted('login_new_network', security_log.drain_alerts()),
)
message = main._security_alert_text(new_net[0])
check(
    'alert text says what, where and what to do', '198.51.100.77' in message and 'iPhone' in message
)
neighbour = browser(ip='203.0.113.99')
sign_in(neighbour)
check('same /24 as a known network is not news', len(logged('login_new_network')) == 1)

# 3) /auth/security lists devices and history
tab = laptop.get('/auth/security').json()
devices = tab.get('sessions') or []
check('security tab answers for a browser session', tab.get('ok') is True, tab)
check('lists the devices signed in', len(devices) == 3, len(devices))
mine = [d for d in tab['sessions'] if d.get('current')]
check('marks the device asking as current', len(mine) == 1 and mine[0].get('ip') == '203.0.113.10')
dumped = json.dumps(tab)
check(
    'never exposes a raw session token',
    all(len(d['id']) == 16 for d in tab['sessions']) and not any(t in dumped for t in c.SESSIONS),
)
history_kinds = {row.get('event') for row in tab.get('events') or []}
check(
    'history carries the failed and ok sign-ins',
    history_kinds >= {'login_fail', 'login_ok', 'login_new_network'},
)
check(
    'failed sign-ins of the last 7 days are counted', tab.get('fails_7d') == 1, tab.get('fails_7d')
)

stranger = browser()
check('security tab refused without a session', security_status(stranger) in DENIED)
api_token = c.create_api_token('ci', 'full')['token']
resp = stranger.get('/auth/security', headers={'authorization': f'Bearer {api_token}'})
check(
    'security tab refused to an API token (session only)', resp.status_code == 403, resp.status_code
)

iphone_row = next(d for d in tab['sessions'] if 'iPhone' in d.get('ua', ''))
resp = laptop.post('/auth/sessions/revoke', data={'id': iphone_row['id']})
check('one device can be signed out', resp.json().get('ok') is True)
check('that device is out', security_status(phone_client) in DENIED)
resp = laptop.post('/auth/sessions/revoke', data={'id': mine[0]['id']})
check('the current device is not ended through the list', resp.status_code == 400)
body = laptop.post('/auth/sessions/revoke', data={'others': '1'}).json()
check('sign out all other devices', body.get('ok') is True and body.get('ended') == 1, body)
check('other device signed out', security_status(neighbour) in DENIED)
check('this device still in', security_status(laptop) == 200)
check('sign-out of devices is logged', logged('sessions_revoked'))

# Changing the account is logged and alerted too.
security_log.drain_alerts()
resp = laptop.post('/auth/password', data={'current_password': PASSWORD, 'username': 'owner2'})
check('username change works', resp.json().get('ok') is True)
renamed = logged('username_changed')
check(
    'username change logged with the old name',
    renamed and 'owner' in logged('username_changed')[0].get('detail', ''),
)
check('username change is an alert', alerted('username_changed', security_log.drain_alerts()))

# 4) Someone edits the account block of settings.json behind Naota's back
check('a stamp of the account block exists', (c.STATE_DIR / '.auth_stamp.json').is_file())
check('nothing reported while the file matches', c.auth_guard_check(grace=0) is None)
check('this device is signed in before the outside edit', security_status(laptop) == 200)


def write_raw(doc):
    time.sleep(0.01)
    c.SETTINGS_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')


tampered = json.loads(c.SETTINGS_PATH.read_text(encoding='utf-8'))
tampered['auth']['username'] = 'VRGROUP'
tampered['auth']['password_hash'], tampered['auth']['salt'] = c.hash_password('ke-la-mat')
write_raw(tampered)
security_log.drain_alerts()
finding = c.auth_guard_check(grace=0)
check(
    'outside edit is detected and says what changed',
    finding and set(finding['changed']) == {'username', 'password'},
    finding,
)
check('every session ended', not c.SESSIONS)
check("the owner's browser is signed out", security_status(laptop) in DENIED)
check('logged as auth_changed_outside', logged('auth_changed_outside'))
check('and alerted', alerted('auth_changed_outside', security_log.drain_alerts()))
check('reported once, not on every request', c.auth_guard_check(grace=0) is None)
# With a grace period a single look is not enough: the mismatch has to persist.
tampered['auth']['username'] = 'someone-else'
write_raw(tampered)
check('grace: first sight of a mismatch waits', c.auth_guard_check(grace=0.2) is None)
time.sleep(0.25)
check('grace: still mismatched later -> reported', c.auth_guard_check(grace=0.2) is not None)
# A change made through Naota itself never counts as outside.
set_account(pw='matkhau-moi-1', user='owner')
check('a write through Naota is not an outside edit', c.auth_guard_check(grace=0) is None)


# 5) NAOTA_RESET_2FA
def turn_on_2fa(code):
    c.totp_set(secret=totp.sinh_secret(), enabled=True, recovery=[code], last_step=0)


turn_on_2fa('aaaa-bbbb')
check('2FA on before the reset', c.totp_enabled())
c.new_session()
os.environ['NAOTA_RESET_2FA'] = '1'
check('NAOTA_RESET_2FA turns 2FA off', c.reset_2fa_from_env() == 'reset' and not c.totp_enabled())
check('and ends every session', not c.SESSIONS)
check(
    'account itself is kept',
    c.verify_password('matkhau-moi-1') and c.read_settings()['auth']['username'] == 'owner',
)
turn_on_2fa('cccc-dddd')
check(
    'same value left in the environment does NOT wipe the new 2FA',
    c.reset_2fa_from_env() == '' and c.totp_enabled(),
)
os.environ['NAOTA_RESET_2FA'] = '2026-11-09'
check('a new value applies again', c.reset_2fa_from_env() == 'reset' and not c.totp_enabled())
os.environ['NAOTA_RESET_2FA'] = '0'
check("'0' does nothing", c.reset_2fa_from_env() == '')
os.environ.pop('NAOTA_RESET_2FA', None)
check('the reset never counts as an outside edit', c.auth_guard_check(grace=0) is None)

# 6) AI engines cannot touch secret files
state = str(c.STATE_DIR)
REFUSED = (
    f'cat {state}/settings.json',
    f"cd {state} && sed -i 's/a/b/' settings.json",
    'python3 -c "print(open(\'/data/state/.secret_key\').read())"',
    'cat /data/state/se"tt"ings.json',
    'cat ~/.codex/auth.json',
    'cat ~/.claude/.credentials.json',
    'echo k >> /root/.ssh/authorized_keys',
    'grep token $NAOTA_STATE_DIR/settings.json',
    f'cp {state}/.sessions.json /tmp/x',
)
for command in REFUSED:
    check(f'guard refuses: {command[:50]}', secret_guard.check_text(command) != '')
for command in (
    'cat .vscode/settings.json',
    'npm test',
    'ls /data/state',
    'git status',
    'python -m pytest tests/',
):
    check(f'guard lets through: {command}', secret_guard.check_text(command) == '')
check(
    'Claude Read of settings.json in the state dir refused',
    secret_guard.check_tool('Read', {'file_path': f'{state}/settings.json'}) == 'settings.json',
)
check(
    'Claude Grep with the state dir as path refused',
    secret_guard.check_tool('Grep', {'path': state, 'pattern': 'settings'}) != '',
)
check(
    'Claude Edit of a note in the brain allowed',
    secret_guard.check_tool('Edit', {'file_path': '/brains/x/a.md'}) == '',
)
workdir = mkdtemp(prefix='naota-sec-term-')
shell_out = coding_terminal.chay(f'cat {state}/settings.json', 'sec-test', [workdir])
check(
    'naota_terminal refuses it at every level',
    shell_out.startswith('ERROR') and 'file bí mật' in shell_out,
    shell_out[:120],
)
check('naota_terminal refusal is in the security log', logged('agent_secret_blocked'))
shell_out = coding_terminal.chay('echo hello', 'sec-test', [workdir])
check('naota_terminal still runs ordinary commands', 'hello' in shell_out, shell_out[:120])

import asyncio  # noqa: E402
import claude_cli  # noqa: E402,F401
import claude_secret_hook  # noqa: E402
import claude_sdk_engine  # noqa: E402

claude_secret_hook.install()
options_fn = claude_sdk_engine.ClaudeSDK._options
check(
    'hook installed on ClaudeSDK._options without editing the pinned claude_sdk_engine.py',
    getattr(options_fn, '_naota_secret_hook', False),
)
built = claude_sdk_engine.ClaudeSDK(system_prompt='x', cwd=workdir, tag='chat:t')._options()
pre_tool = (getattr(built, 'hooks', None) or {}).get('PreToolUse') or []
check(
    'every Claude turn carries the secret-guard PreToolUse hook',
    any(claude_secret_hook.secret_guard_hook in (matcher.hooks or []) for matcher in pre_tool),
)
reinstalled = claude_secret_hook.install()
inner = getattr(claude_sdk_engine.ClaudeSDK._options, '__wrapped__', None)
check(
    'installing twice does not stack the wrapper',
    reinstalled and not getattr(inner, '_naota_secret_hook', False),
)


def run_hook(command, call_id):
    payload = {'tool_name': 'Bash', 'tool_input': {'command': command}}
    return asyncio.run(claude_secret_hook.secret_guard_hook(payload, call_id, None))


verdict = run_hook(f'cat {state}/settings.json', 't1')
check(
    'hook denies Bash on settings.json',
    verdict.get('hookSpecificOutput', {}).get('permissionDecision') == 'deny',
)
check('hook lets ordinary calls through', run_hook('ls', 't2') == {})
cli_text = (ROOT / 'server' / 'claude_cli.py').read_text(encoding='utf-8')
check(
    'claude_cli installs the hook where it builds every Claude engine',
    'claude_secret_hook.install()' in cli_text,
)

# 7) Hostinger compose keeps 7777 on 127.0.0.1 once a domain serves HTTPS
compose = (ROOT / 'docker-compose.hostinger.yml').read_text(encoding='utf-8')
check(
    'Hostinger compose binds 7777 to 127.0.0.1 when DOMAIN_NAME is set',
    '"${DOMAIN_NAME:+127.0.0.1:}${NAOTA_HOST_PORT:-7777}:7777"' in compose,
)

# 8) The dashboard's Security tab
dashboard = ROOT / 'dashboard'
console_js = (dashboard / 'console.js').read_text(encoding='utf-8')
console_css = (dashboard / 'console.css').read_text(encoding='utf-8')
check(
    'Account page has a Security tab',
    'data-ac-tab="security"' in console_js and 'renderSecurity' in console_js,
)
check(
    'Account page hides the page header so its tabs sit at the top',
    "view.classList.toggle('cview-tk', key === 'account' || key === 'webhooks')" in console_js
    and '.cview.cview-tk .cview-head { display: none; }' in console_css,
)
check(
    'Security tab reads /auth/security and can sign out other devices',
    "fetch('/auth/security')" in console_js and '/auth/sessions/revoke' in console_js,
)
vi_dict, en_dict = (
    json.loads((dashboard / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    for lang in ('vi', 'en')
)
unlabelled = [
    f'sec.ev.{name}'
    for name in security_log.EVENTS
    if f'sec.ev.{name}' not in vi_dict or f'sec.ev.{name}' not in en_dict
]
check('every security event has a label in vi.json and en.json', not unlabelled, unlabelled)

print()
if not failures:
    print('Tất cả xanh.')
else:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
