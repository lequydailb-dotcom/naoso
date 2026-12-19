"""The wall-clock ceiling on background forks has to fit REAL background work, and it can be
changed without touching the code.

    python tests/run.py tran_wall_clock

The incident: the 07:05 schedule walked 11 Meta Ads sections, wrote a Google Sheet and sent a
summary to Telegram, and was cut off at second 300 with "Fork vượt trần 300s - đã dừng (cap
wall-clock nền)". The result was empty, the Sheet half written and Telegram got nothing. Three
places each pinned their own number (reminders 300, workflow steps 300, Kanban jobs 600) while
legitimate background work can run 30 to 60 minutes.

The ceiling is a SAFETY NET against a fork that never ends, not a cost control (a stuck fork has
its own idle timeout that fires sooner), so it must allow the longest valid job. All three places
now share aux_engine.bg_max_wall_s(): 0 by default (no limit), overridable with the env var
NAOTA_BG_MAX_WALL_S.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys

ENV_NAME = 'NAOTA_BG_MAX_WALL_S'

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def set_cap(value):
    """Set the env override, or clear it when value is None."""
    if value is None:
        os.environ.pop(ENV_NAME, None)
    else:
        os.environ[ENV_NAME] = value


import aux_engine  # noqa: E402

# Part 1: the helper's default, the env override, and junk values.
set_cap(None)
check('default is 0 = no cap', aux_engine.bg_max_wall_s() == 0)
set_cap('7200')
check(f'{ENV_NAME} changes the ceiling', aux_engine.bg_max_wall_s() == 7200)
for junk in ('abc', '-5', '0', ''):
    set_cap(junk)
    check(f'garbage {junk!r} falls back to the default (no cap)', aux_engine.bg_max_wall_s() == 0)
set_cap(None)

# The Kanban worker timeout follows suit: no engine cap means no worker cap, and a set cap gives
# the worker cap + 60 s (never under 900).
import tasks  # noqa: E402

check(
    'no cap: the Kanban worker waits without a timeout',
    tasks.TasksFeature._tran_giay_viec() is None,
)
set_cap('3600')
check('a set cap: worker cap = cap + 60', tasks.TasksFeature._tran_giay_viec() == 3660.0)
set_cap(None)

# Part 2: all three background runners go through the SAME helper, no fixed number left.
RUNNERS = (
    ('reminders.py', 'reminders and cron'),
    ('tasks.py', 'Kanban jobs'),
    ('main.py', 'workflow steps'),
)
for file_name, role in RUNNERS:
    source = (ROOT / 'server' / file_name).read_text(encoding='utf-8')
    check(
        f'{file_name} ({role}) takes its ceiling from aux_engine.bg_max_wall_s()',
        'aux_engine.bg_max_wall_s()' in source,
    )
    # The old fixed numbers must not creep back. Only the `max_wall_s = <number>` assignment is
    # matched; learn.py and the tests keep numbers of their own, outside these three files.
    pinned = re.findall(r'max_wall_s\s*=\s*\d+', source)
    check(f'{file_name} no longer pins a number for max_wall_s (found: {pinned})', not pinned)

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test tran_wall_clock_nen đã qua.')
