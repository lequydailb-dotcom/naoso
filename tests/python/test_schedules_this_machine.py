"""A per-machine on/off switch for scheduled work.

    python tests/python/test_schedules_this_machine.py      (no network)

Reminders and loops travel to every machine with the brain repo, so each machine that ran Naota
fired the same job once more. The switch is kept in settings.json, which never syncs: turning it
off on one machine leaves the schedule running on the others.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sched-here-')

import config as cfgmod  # noqa: E402
import main  # noqa: E402

failed_names = []


def check(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        failed_names.append(name)


def flip_switch(value):
    return asyncio.run(main.schedules_this_machine_set(runs=value))


# Behaviour of the switch itself.
check('runs by default', main.schedules_run_here() is True)
reply = flip_switch('0')
check('switch off answers runs=false', reply == {'ok': True, 'runs': False})
check(
    'off is stored in local settings',
    cfgmod.read_settings().get('schedules_off_here') is True,
)
check('off is read back', asyncio.run(main.schedules_this_machine_get())['runs'] is False)
flip_switch('1')
check('switch back on', main.schedules_run_here() is True)

# Both tick loops in main.py must ask the switch before firing.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
gated_ticks = (
    ('reminder tick is gated', 'reminders_feature'),
    ('loop tick is gated', 'loop_feature'),
)
for label, feature in gated_ticks:
    expected = f'if schedules_run_here():\n        await {feature}.tick()'
    check(label, expected in main_source)

if failed_names:
    sys.exit(1)
print('ALL OK')
