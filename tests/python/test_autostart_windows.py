"""Start with Windows: when it is switched on but nothing starts, Naota has to SAY why.

    python tests/run.py autostart      (offline, never touches the real registry)

The report that started this: after booting, `localhost:7777` gave ERR_CONNECTION_REFUSED and the
owner wrote that opening Naota at startup seemed to have stopped working.

The whole feature is one registry value under `HKCU\\...\\Run` that runs
`wscript start-naota.vbs`. The dashboard used to see that value and print "On". But the value
survives in at least three situations where nothing runs at sign-in, none of which logs anything:

  1. **Task Manager switched it off.** The Startup tab leaves the Run value alone and writes a
     12-byte flag under `Explorer\\StartupApproved\\Run`, which Explorer then honours. "PC cleaner"
     and "faster boot" tools use the same flag. This is the quietest of the three.
  2. **The install folder moved** and the command points at the old path. The status already
     carried a `stale` flag, but the Settings page ignored it, so two pages disagreed about one
     broken machine.
  3. **A link of the chain is gone** (`start-naota.vbs` or `.venv\\Scripts\\python.exe`).
     `wscript` says nothing when the .vbs is missing, and `cmd` only writes into `naota.log`,
     which nobody reads.

This file covers the LOGIC (it runs on the Linux CI) and that the dashboard really shows the
reason. Registry access exists only on Windows and is not simulated; instead every decision lives
in the pure helpers exercised below rather than inside the `winreg` branch.
"""

from _paths import ROOT, SERVER
import contextlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-autostart-'))

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def read(path):
    return Path(path).read_text(encoding='utf-8')


# ---- 1. The StartupApproved flag is read bit by bit, not compared as a whole ----
def approval_flag(first_byte):
    return bytes([first_byte]) + bytes(11)


is_blocked = main._autostart_bi_chan
check('flag 3 means Task Manager disabled the entry', is_blocked(approval_flag(3)) is True)
check('flag 2 means enabled', is_blocked(approval_flag(2)) is False)
# Windows also writes 6 for "enabled"; testing for == 2 would misread half the machines.
check(
    'CANARY: flag 6 is enabled as well (an == 2 test gets it wrong)',
    is_blocked(approval_flag(6)) is False,
)
for label, value in (
    ('no flag at all: nobody disabled it', None),
    ('an empty flag: nobody disabled it', b''),
    ('a garbage flag does not crash', 'linh tinh'),
):
    check(label, is_blocked(value) is False)

# ---- 2. Which links of the startup chain are missing ----
VBS = 'start-naota.vbs'
VENV_PYTHON = r'.venv\Scripts\python.exe'
install_dir = Path(tempfile.mkdtemp(prefix='naota-goc-'))
missing = main._autostart_thieu_gi
check('an empty folder lacks both links', set(missing(install_dir)) == {VBS, VENV_PYTHON})

(install_dir / VBS).write_text("' bo mo phong", encoding='utf-8')
check(
    'with the .vbs in place only the venv python is missing', missing(install_dir) == [VENV_PYTHON]
)

scripts_dir = install_dir / '.venv' / 'Scripts'
scripts_dir.mkdir(parents=True)
(scripts_dir / 'python.exe').write_text('x', encoding='utf-8')
check('with both in place nothing is missing', missing(install_dir) == [])

# ---- 3. The reason: one plain sentence, chosen in the RIGHT order ----
reason_for = main._autostart_ly_do
check(
    'nothing to explain while autostart is off',
    reason_for({'enabled': False, 'blocked': True}) == '',
)

reason = reason_for({'enabled': True, 'blocked': True})
check('blocked by Windows: the reason says where', 'Task Manager' in reason)
check('...and how to undo it', 'bật lại' in reason)

reason = reason_for({'enabled': True, 'stale': True})
check(
    'an old path: the reason says the folder moved',
    'đổi chỗ' in reason and 'bật lại' in reason.casefold(),
)

reason = reason_for({'enabled': True, 'missing': [VBS]})
check('a missing file: the reason names that file', VBS in reason)
check('...and how to rebuild it', 'setup.bat' in reason)

healthy = {'enabled': True, 'blocked': False, 'stale': False, 'missing': []}
check('enabled and healthy: silence, nothing to alarm the user', reason_for(healthy) == '')

# Blocking outranks a stale path: fixing the path while Windows still blocks the entry would
# leave it dead no matter how often the button is pressed.
everything_wrong = {'enabled': True, 'blocked': True, 'stale': True, 'missing': [VBS]}
check(
    'several problems at once: the one to fix FIRST is reported',
    'Task Manager' in reason_for(everything_wrong),
)

EM_DASH = '\u2014'
for status in (
    {'enabled': True, 'blocked': True},
    {'enabled': True, 'stale': True},
    {'enabled': True, 'missing': ['x']},
):
    problem = list(status)[-1]
    check(f'the reason has no em dash ({problem})', EM_DASH not in reason_for(status))

# ---- 4. Turning it back on must really clear the block, not just rewrite the Run value ----
# Rewriting the Run value leaves the StartupApproved flag as it was. Without clearing the flag the
# button would do nothing: the card says on, and the next boot still starts nothing.
main_src = read(Path(SERVER) / 'main.py')
check(
    'CANARY: re-enabling clears the Task Manager block flag',
    'StartupApproved' in main_src and '_AUTOSTART_APPROVED_ON' in main_src,
)
check(
    'only an EXISTING flag is flipped; none is created (no flag already means enabled)',
    'if _autostart_bi_chan(flag):' in main_src,
)
check(
    'the status includes the log path so there is somewhere to look',
    '"log": str(PROJECT_ROOT / "server" / "naota.log")' in main_src,
)

# ---- 5. The dashboard SHOWS that reason, on BOTH pages ----
# Overview and Settings read the same endpoint. Settings used to skip the `stale` flag, so the
# same broken machine got two different answers depending on the page.
console_js = read(ROOT / 'dashboard' / 'console.js')
vi_strings = json.loads(read(ROOT / 'dashboard' / 'i18n' / 'vi.json'))
check('CANARY: both pages display `ly_do`', console_js.count('startup.ly_do') >= 2)
# The labels live in the i18n dictionary: console.js uses the key on both pages (Overview and
# System), and both keys still tell the truth, "on but not running".
broken_label_keys = ('cs.ov_auto_broken', 'cs.st_auto_broken')
check(
    'the label is honest when it is on but cannot run',
    all(
        key in console_js and 'bật nhưng không chạy' in vi_strings.get(key, '').casefold()
        for key in broken_label_keys
    ),
)
check(
    'the dashboard does not compose its own reason (the server is the only source)',
    'Task Manager' not in console_js,
)

# ---- 6. When it is "on but not running" the button says TURN ON AGAIN, not Turn off ----
# A reason that says "press turn on again" next to a single "Turn off autostart" button leaves
# people to work out Off-then-On by themselves. One server sat in exactly that state for nearly
# two months (the StartupApproved flag had flipped on its own).
fix_label_uses = re.findall(r"['\"]cs\.ov_auto_btn_fix['\"]", console_js)
check('both cards use the Turn-on-again label when broken', len(fix_label_uses) >= 2)
check(
    'a broken entry sends enabled=1 instead of switching off',
    console_js.count("isOn && !failed ? '0' : '1'") >= 2,
)
check('the Turn-on-again label is in the dictionary', 'cs.ov_auto_btn_fix' in vi_strings)

if failures:
    raise SystemExit(f'\nFAIL - test_autostart_windows: {len(failures)} lỗi')
print('\nOK - test_autostart_windows: tất cả pass')
