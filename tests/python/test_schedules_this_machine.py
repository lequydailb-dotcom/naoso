"""Scheduled work can be turned off on one machine without touching the others.

Run alone (needs no network): python tests/python/test_schedules_this_machine.py

The brain repo carries reminders and loops to every machine that clones it, so with Naota open
on two machines a job fired twice. The on/off flag therefore lives in settings.json, a file that
is never synced: switching it off here keeps the schedule alive on every other machine.
"""

from _paths import SERVER  # noqa: E402
import asyncio
import os
import sys
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-sched-here-')

import config as cfgmod  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failed.append(label)


def set_runs(flag):
    return asyncio.run(main.schedules_this_machine_set(runs=flag))


def runs_here_from_api():
    return asyncio.run(main.schedules_this_machine_get())['runs']


# The flag: default, off, stored locally, read back, on again.
check('runs by default', main.schedules_run_here() is True)
check('switch off answers runs=false', set_runs('0') == {'ok': True, 'runs': False})
check('off is stored in local settings', cfgmod.read_settings().get('schedules_off_here') is True)
check('off is read back', runs_here_from_api() is False)
set_runs('1')
check('switch back on', main.schedules_run_here() is True)

# main.py: the reminder tick and the loop tick each look at the flag before they fire.
source = (SERVER / 'main.py').read_text(encoding='utf-8')
for label, owner in (
    ('reminder tick is gated', 'reminders_feature'),
    ('loop tick is gated', 'loop_feature'),
):
    check(label, f'if schedules_run_here():\n        await {owner}.tick()' in source)

if not failed:
    print('ALL OK')
else:
    sys.exit(1)
