"""The Windows watchdog task tracks the autostart switch, so older installs pick it up as well.

    python tests/run.py windows_watchdog_sync      (Windows not required: the task and script calls are fakes)

Covered: with autostart on and no task, one is registered; an existing task or a manual opt-out
is not touched; a task whose action is not today's runner (made before `//B`, or for a folder
that moved) is registered again, while an unreadable one is not; turning autostart off removes the
task without counting as an opt-out; nothing runs off Windows; the script handles `remove` and the
opt-out marker and gives the task the arguments the server expects; the uninstaller deletes the
task; the server hooks up the switch and a catch-up one minute after start.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wd-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import windows_watchdog as ww  # noqa: E402

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


class FakeScheduler:
    """Stands in for schtasks: records each script action and what the task would hold."""

    def __init__(self):
        self.actions = []
        self.present = False
        self.arguments = None

    def run(self, action):
        self.actions.append(action)
        self.present = action == 'install'
        self.arguments = ww.expected_arguments() if self.present else None
        return True


class WindowsOs:
    """The real os module, except that it reports being Windows."""

    name = 'nt'

    def __getattr__(self, attribute):
        return getattr(os, attribute)


scheduler = FakeScheduler()
real_task_arguments = ww.task_arguments
ww._run = scheduler.run
ww.installed = lambda: scheduler.present
ww.task_arguments = lambda: scheduler.arguments
ww.os = WindowsOs()


def sync_gives(autostart, outcome, actions):
    """sync() returned `outcome` and the scheduler saw exactly `actions` since the last reset."""
    return ww.sync(autostart) == outcome and scheduler.actions == actions


expect(
    'no task yet and autostart on: the task is registered',
    sync_gives(True, 'installed', ['install']),
    scheduler.actions,
)
scheduler.actions.clear()
expect('a task already in place is kept as it is', sync_gives(True, 'kept', []))

runner_path = str(ROOT / 'naota-watchdog.vbs')
scheduler.arguments = f'//nologo "{runner_path}"'
expect(
    'a task from before //B existed is registered afresh',
    sync_gives(True, 'repaired', ['install']),
    scheduler.actions,
)
scheduler.actions.clear()
scheduler.arguments = '//B //nologo "C:\\Users\\someone\\OldNaota\\naota-watchdog.vbs"'
expect(
    'a task aimed at some other folder is registered afresh',
    sync_gives(True, 'repaired', ['install']),
    scheduler.actions,
)
scheduler.actions.clear()
scheduler.arguments = ww.expected_arguments().upper().replace(' ', '  ')
expect('the same action with other casing or spaces is kept', sync_gives(True, 'kept', []))
scheduler.arguments = None
expect(
    'unreadable task arguments are kept, not re-registered at every start',
    sync_gives(True, 'kept', []),
)
scheduler.arguments = ww.expected_arguments()
wanted = ww.expected_arguments()
expect(
    'the runner is started in batch mode (no error dialog if it has gone missing)',
    wanted.startswith('//B //nologo ') and wanted.endswith('naota-watchdog.vbs"'),
)
task_xml = '<Arguments>//B &quot;x&quot;</Arguments>'.encode('utf-16')
expect(
    'task XML is decoded from UTF-16 with entities unescaped',
    ww._decode(task_xml).find('&quot;x&quot;') > 0,
)
expect(
    'autostart off removes the task and does not record an opt-out',
    sync_gives(False, 'removed', ['remove']) and not ww.opted_out(),
)
scheduler.actions.clear()
(Path(os.environ['NAOTA_STATE_DIR']) / ww.OFF_MARKER).write_text('x')
expect(
    'once the user removed the task by hand it is never brought back',
    ww.opted_out() and sync_gives(True, 'kept', []),
)

ww.os = os
expect(
    'on other systems nothing is run',
    ww.sync(True) == 'skipped' and ww.sync(False) == 'skipped' and scheduler.actions == [],
)
ww.task_arguments = real_task_arguments
expect(
    'on other systems the task is not even queried', os.name == 'nt' or ww.task_arguments() is None
)

script_path = ROOT / 'naota-watchdog.ps1'
script = script_path.read_text(encoding='utf-8')
expect(
    'the script: uninstall writes the opt-out marker, install deletes it, remove leaves it',
    '$OffMarker = Join-Path $StateDir "watchdog-off"' in script
    and '"remove" {' in script
    and 'Set-Content -Path $OffMarker' in script
    and 'Remove-Item $OffMarker' in script,
)
expect('the script is pure ASCII', all(byte < 128 for byte in script_path.read_bytes()))
expect(
    'the script hands the task the arguments the server checks for',
    '-Argument "//B //nologo `"$RunnerVbs`""' in script,
)

setup_script = (ROOT / 'packaging' / 'windows' / 'naota-setup.iss').read_text(encoding='utf-8')
uninstall_part = setup_script[setup_script.index('procedure CurUninstallStepChanged') :]
expect(
    'uninstalling Naota deletes the watchdog task',
    f'/Delete /TN "{ww.TASK_NAME}" /F' in uninstall_part,
)
server_main = (SERVER / 'main.py').read_text(encoding='utf-8')
expect(
    'flipping autostart syncs the watchdog',
    'target=windows_watchdog.sync, args=(enabled,)' in server_main,
)
expect(
    'one minute after start the server catches up, only when autostart is on',
    'async def _windows_watchdog_catch_up' in server_main
    and 'await asyncio.sleep(60)' in server_main
    and 'windows_watchdog.sync, True' in server_main,
)
expect(
    'the marker file is listed in .gitignore',
    'server/watchdog-off' in (ROOT / '.gitignore').read_text(encoding='utf-8'),
)
expect('this test file has no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL')
    sys.exit(1)
print('\nPASS')
