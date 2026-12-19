"""Lost password recovery: reset-auth wipes it and the Account page shows the right way back in.

    python tests/run.py reset_auth      (offline, launches nothing)

Asked for by the owner on 2026-11-20: a "Forgot your current password?" link under "Change
password" on the Account page. On a Windows or Mac install opened from that same computer it
reveals the reset file in its folder; on a VPS it lists the steps instead. The reset drops the
password for good ("coi như mất mật khẩu kia luôn") and the owner picks a new one.

What this file holds in place:
1. tools/reset_auth.py empties `auth` (password and 2FA) yet keeps setup_done and every other
   setting, so the first-run wizard, which would ask for the AI brain again, stays away.
2. It strips NAOTA_ADMIN_PASSWORD / NAOTA_ADMIN_USER out of .env. install.sh puts them there on
   macOS, and provision_admin_from_env would restore the old password on the next start.
3. A settings.json it cannot parse is never overwritten.
4. GET /auth/reset-help offers the button only to a browser on this machine; POST
   /auth/reset-help/open only REVEALS the script, never runs it, and turns away tunnels and
   other machines.
5. Both launchers call the tool, and the .command file carries the executable bit.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-resetauth-')
for admin_var in ('NAOTA_ADMIN_PASSWORD', 'NAOTA_ADMIN_USER'):
    os.environ.pop(admin_var, None)

sys.path.insert(0, str(ROOT / 'tools'))
import reset_auth  # noqa: E402

failed = []


def check(label, passed, detail=''):
    tail = f'  {detail}' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


# ---- 1-3. the command-line tool --------------------------------------------------------------

state_dir = Path(tempfile.mkdtemp(prefix='naota-reset-state-'))
settings_file = state_dir / 'settings.json'
env_file = state_dir / '.env'
original_settings = {
    'setup_done': True,
    'workspace_name': 'Shop',
    'model': {'engine': 'codex'},
    'auth': {
        'username': 'quy',
        'password_hash': 'ab' * 32,
        'salt': 'cd' * 16,
        'totp': {'enabled': True, 'secret': 'enc:xyz'},
        'env_applied': {'hash': 'x'},
    },
}
env_lines = [
    'ANTHROPIC_API_KEY="k"',
    'NAOTA_ADMIN_USER="admin"',
    'export NAOTA_ADMIN_PASSWORD="old pass"',
    'NAOTA_ADMIN_PASSWORD_HINT=keep',
]
settings_file.write_text(json.dumps(original_settings), encoding='utf-8')
env_file.write_text('\n'.join(env_lines) + '\n', encoding='utf-8')


def run_tool(*extra):
    return reset_auth.main(['--state-dir', str(state_dir), *extra])


exit_code = run_tool('--env-file', str(env_file))
reset_settings = json.loads(settings_file.read_text(encoding='utf-8'))
check('the tool exits with 0', exit_code == 0, exit_code)
check(
    'auth is now empty: no password, username or 2FA',
    reset_settings.get('auth') == {},
    reset_settings.get('auth'),
)
check(
    'setup_done and the other settings survive',
    reset_settings.get('setup_done') is True
    and reset_settings.get('workspace_name') == 'Shop'
    and reset_settings.get('model') == {'engine': 'codex'},
)
env_now = env_file.read_text(encoding='utf-8')
env_without_hint = env_now.replace('NAOTA_ADMIN_PASSWORD_HINT=', '')
check(
    'the admin lines are gone from .env, the export form too',
    'NAOTA_ADMIN_PASSWORD=' not in env_without_hint and 'NAOTA_ADMIN_USER' not in env_now,
    env_now,
)
check(
    'every other .env line stays',
    'ANTHROPIC_API_KEY="k"' in env_now and 'NAOTA_ADMIN_PASSWORD_HINT=keep' in env_now,
)
leftovers = [entry for entry in state_dir.iterdir() if entry.name.endswith('.tmp')]
check('no .tmp file is left over', not leftovers)

settings_file.write_text('{not json', encoding='utf-8')
exit_code = run_tool('--env-file', str(env_file))
check(
    'broken settings.json: exit 1 and the file is untouched',
    exit_code == 1 and settings_file.read_text(encoding='utf-8') == '{not json',
)
check(
    'no settings.json at all: exit 1',
    reset_auth.main(['--state-dir', str(state_dir / 'nope')]) == 1,
)

# Cross-check with Naota's own loader: an emptied account means no login and nothing to restore.
import config as c  # noqa: E402

cleared = reset_auth.clear_auth(original_settings)
c.SETTINGS_PATH.write_text(json.dumps(cleared), encoding='utf-8')
check(
    "Naota treats the cleared file as 'no password set yet'", not c.auth_enabled(c.read_settings())
)
check('yet still as an installed machine (no first-run wizard)', c._da_cai_dat(cleared))
check('with no env vars nothing is re-created at boot', c.provision_admin_from_env() == '')

# ---- 4. the HTTP endpoints -------------------------------------------------------------------

import local_open  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

launch_log = []
local_open.launch = lambda action, target: launch_log.append((action, target))
local_open.can_launch = lambda: True
main.cfgmod.gate_active = lambda: False
check(
    'a state dir outside <repo>/server is out of the script reach, so no button',
    main._reset_script('windows') is None and main._reset_script('linux') is None,
)
reset_script = ROOT / 'reset-auth.bat'
main._reset_kind = lambda: 'windows'
main._reset_script = lambda kind: reset_script if kind == 'windows' else None

APP_URL = 'http://127.0.0.1:7777'
same_machine = TestClient(main.app, base_url=APP_URL, client=('127.0.0.1', 50000))
elsewhere = TestClient(main.app, base_url=APP_URL, client=('203.0.113.9', 50000))


def help_info(client, **headers):
    return client.get('/auth/reset-help', headers=headers)


resp = help_info(same_machine)
check(
    'on this computer the button is offered',
    resp.status_code == 200
    and resp.json().get('can_open') is True
    and resp.json().get('file') == 'reset-auth.bat',
    resp.text,
)
resp = help_info(elsewhere)
check(
    'from another machine only the steps are shown',
    resp.status_code == 200 and resp.json().get('can_open') is False,
    resp.text,
)
resp = help_info(same_machine, **{'cf-connecting-ip': '198.51.100.7'})
check('through a tunnel only the steps are shown', resp.json().get('can_open') is False, resp.text)

resp = same_machine.post('/auth/reset-help/open')
check(
    'open reveals the script and does not run it',
    resp.status_code == 200 and launch_log[-1] == ('reveal', reset_script),
    resp.text,
)
launches_so_far = len(launch_log)
check(
    'open from another machine: 403',
    elsewhere.post('/auth/reset-help/open').status_code == 403
    and len(launch_log) == launches_so_far,
)
tunnelled = same_machine.post('/auth/reset-help/open', headers={'x-forwarded-for': '198.51.100.7'})
check(
    'open through a tunnel: 403',
    tunnelled.status_code == 403 and len(launch_log) == launches_so_far,
)
main._reset_kind = lambda: 'docker'
resp = help_info(same_machine)
check(
    'docker: the kind is reported, no button',
    resp.json().get('kind') == 'docker' and resp.json().get('can_open') is False,
    resp.text,
)
check(
    'docker: open is refused',
    same_machine.post('/auth/reset-help/open').status_code == 404
    and len(launch_log) == launches_so_far,
)

# ---- 5. the two launchers --------------------------------------------------------------------

bat_bytes = (ROOT / 'reset-auth.bat').read_bytes()
check('reset-auth.bat calls tools\\reset_auth.py', b'tools\\reset_auth.py' in bat_bytes)
lone_newlines = bat_bytes.replace(b'\r\n', b'')
check('reset-auth.bat still uses CRLF', b'\r\n' in bat_bytes and b'\n' not in lone_newlines)
mac_launcher = ROOT / 'reset-auth.command'
check(
    'reset-auth.command calls tools/reset_auth.py',
    'tools/reset_auth.py' in mac_launcher.read_text(encoding='utf-8'),
)
index_entry = subprocess.run(
    ['git', 'ls-files', '-s', 'reset-auth.command'], cwd=ROOT, capture_output=True, text=True
).stdout
check(
    'reset-auth.command is marked executable in git (Finder runs it on double click)',
    index_entry.startswith('100755'),
    index_entry,
)

if failed:
    print(f'\nFAIL {len(failed)}: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_reset_auth: all pass')
