"""naota-watchdog.ps1 exists because the server once died quietly and Windows never restarted it.

    python tests/run.py watchdog_windows

The source checks run on any OS. On Windows the real `naota-watchdog.ps1 check` is also run
against a throwaway state folder and a port nobody listens on, with the restart replaced by `echo`
through NAOTA_WATCHDOG_KICK_CMD. That way counting, the threshold, the reset and the
stopped-on-purpose path are all exercised in the real script.
"""

from _paths import ROOT  # noqa: E402,F401
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def repo_text(name):
    return (ROOT / name).read_text(encoding='utf-8')


SCRIPTS = {
    name: ROOT / name for name in ('naota-watchdog.ps1', 'naota-watchdog.vbs', 'naota-watchdog.bat')
}
PS1 = SCRIPTS['naota-watchdog.ps1']

check(
    'naota-watchdog.ps1/.vbs/.bat exist at the repo root',
    all(path.exists() for path in SCRIPTS.values()),
)

ps1_text = PS1.read_text(encoding='utf-8')
for name, path in SCRIPTS.items():
    check(
        f'{name} is plain ASCII (PowerShell 5.1 and wscript read the ANSI code page)',
        all(byte < 128 for byte in path.read_bytes()),
    )
check(
    'the install, uninstall, check and default actions are all there',
    all(f'"{action}"' in ps1_text for action in ('install', 'uninstall', 'check'))
    and 'default' in ps1_text,
)
check(
    'a per-user task repeats every minute and comes back at logon, no admin needed',
    'Register-ScheduledTask' in ps1_text
    and '-RepetitionInterval (New-TimeSpan -Minutes 1)' in ps1_text
    and '-AtLogOn' in ps1_text,
)
check(
    'the task goes through the hidden vbs launcher, never a visible PowerShell window',
    'naota-watchdog.vbs' in ps1_text and ', 0, True' in repo_text('naota-watchdog.vbs'),
)
check(
    'a restart goes through start-naota.vbs, which also kills a hung server',
    'start-naota.vbs' in ps1_text,
)
check(
    'NAOTA_PORT and NAOTA_STATE_DIR are respected',
    'NAOTA_PORT' in ps1_text and 'NAOTA_STATE_DIR' in ps1_text,
)
check(
    'a running update is left alone (update_state.json, only while recent)',
    'update_state.json' in ps1_text and 'AddMinutes(-15)' in ps1_text,
)

stop_script = repo_text('stop-naota.ps1')
start_script = repo_text('start-naota.vbs')
check('stop-naota.ps1 writes the stopped-on-purpose marker', 'stopped-on-purpose' in stop_script)
check(
    'start-naota.vbs deletes the marker only after its own stop step',
    'stopped-on-purpose' in start_script
    and start_script.index('stop-naota.bat') < start_script.index('DeleteFile marker'),
)
check(
    'install.ps1 sets the watchdog up to start on its own',
    'naota-watchdog.ps1' in repo_text('install.ps1'),
)


def unused_port():
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def read_miss_count(state_dir):
    return (Path(state_dir) / 'watchdog-fails').read_text(encoding='ascii').strip()


powershell = shutil.which('powershell') if os.name == 'nt' else None
if powershell:
    closed_port = str(unused_port())

    def run_check(state_dir):
        env = dict(
            os.environ,
            NAOTA_PORT=closed_port,
            NAOTA_STATE_DIR=state_dir,
            NAOTA_WATCHDOG_FAILS='3',
            NAOTA_WATCHDOG_KICK_CMD='echo KICKED',
        )
        command = [
            powershell,
            '-NoProfile',
            '-ExecutionPolicy',
            'Bypass',
            '-File',
            str(PS1),
            'check',
        ]
        done = subprocess.run(command, capture_output=True, text=True, env=env, timeout=120)
        return done.stdout + done.stderr

    with tempfile.TemporaryDirectory() as state_dir:
        outputs = [run_check(state_dir) for _ in range(3)]
        check(
            'misses 1 and 2 are only counted', 'KICKED' not in outputs[0] + outputs[1], outputs[1]
        )
        check(
            'miss 3 restarts the server and zeroes the count',
            'KICKED' in outputs[2] and read_miss_count(state_dir) == '0',
            outputs[2],
        )
    with tempfile.TemporaryDirectory() as state_dir:
        (Path(state_dir) / 'stopped-on-purpose').write_text('x', encoding='ascii')
        combined = ''.join(run_check(state_dir) for _ in range(4))
        check(
            'stopped on purpose: no restart ever',
            'KICKED' not in combined and read_miss_count(state_dir) == '0',
            combined,
        )
else:
    print('skip (not Windows): live check runs only where powershell is available')

print()
if failures:
    print(f'{len(failures)} test(s) FAILED: ' + ', '.join(failures))
    sys.exit(1)
print('All Windows watchdog tests passed.')
