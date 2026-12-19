"""Habit rules mirrored on the server, plus the reminder pass that runs every tick.

What must hold:
  - a habit only owes a session on its scheduled days; off days are rest, never a freeze or a break;
  - missing one session freezes the streak, the next session done thaws it, two misses in a row reset it;
  - a habit set on the 31st lands on the last day of a shorter month, like the page shows;
  - at most one nudge per habit per day, only when today is scheduled and still open, at the chosen time
    or 30 minutes past the usual time (30 minutes before while frozen); switched-off habits and
    "No reminder" habits stay silent.

Run:
    python tests/python/test_habits_0424.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - adds server/ to sys.path (tests/python/_paths.py)
import asyncio
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import my_tasks  # noqa: E402

failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


FRIDAY = date(2026, 10, 30)
DAILY = {'unit': 'day', 'n': 1}
TUE_THU_SAT = {'unit': 'week', 'n': 1, 'days': [2, 4, 6]}


def day_offset(n):
    """ISO date n days away from the reference Friday."""
    return (FRIDAY + timedelta(days=n)).isoformat()


def ticks_for(*iso_days):
    """done_dates entries as the page stores them: a 21:30 UTC stamp and who ticked it."""
    entries = {}
    for iso in iso_days:
        evening = datetime.fromisoformat(f'{iso}T21:30:00').replace(tzinfo=timezone.utc)
        entries[iso] = {'at': evening.timestamp(), 'by': 'me'}
    return entries


def days_back(first, last):
    """Offsets -first .. -last (both inclusive, oldest first) as ISO dates."""
    return [day_offset(-k) for k in range(first, last - 1, -1)]


# Which calendar days a repeat rule lands on.
expect('T3/T5/T7 falls on Thursday', my_tasks.occurs_on(TUE_THU_SAT, '2026-09-01', '2026-10-29'))
expect('and not on Friday', not my_tasks.occurs_on(TUE_THU_SAT, '2026-09-01', '2026-10-30'))
fortnightly_monday = {'unit': 'week', 'n': 2, 'days': [1]}
expect(
    'every 2 weeks skips the week in between',
    my_tasks.occurs_on(fortnightly_monday, '2026-10-05', '2026-10-19')
    and not my_tasks.occurs_on(fortnightly_monday, '2026-10-05', '2026-10-12'),
)
expect(
    'monthly 31st falls on Sep 30',
    my_tasks.occurs_on({'unit': 'month', 'n': 1}, '2026-08-31', '2026-09-30'),
)
expect(
    'nothing before the anchor',
    not my_tasks.occurs_on(DAILY, '2026-11-01', '2026-10-30'),
)


# Streak bookkeeping, all evaluated on the reference Friday.
def state_with(done_days, **overrides):
    task = {
        'date': day_offset(-10),
        'repeat': DAILY,
        'habit': {'start': day_offset(-10), 'remind': 'auto'},
        'done_dates': ticks_for(*done_days),
    }
    task.update(overrides)
    return my_tasks.habit_state(task, FRIDAY.isoformat())


streak = state_with(days_back(10, 1))
expect(
    'ten days done, today open: streak 10, not frozen',
    streak['cur'] == 10 and not streak['frozen'] and not streak['done_today'],
)
streak = state_with(days_back(10, 2))
expect('yesterday missed: frozen, streak kept', streak['frozen'] and streak['cur'] == 9)
streak = state_with(days_back(10, 2) + [day_offset(0)])
expect(
    'done today after a frozen day: thawed and counted',
    not streak['frozen'] and streak['done_today'] and streak['cur'] == 10,
)
streak = state_with(days_back(10, 3))
expect('two sessions missed in a row: streak lost', streak['cur'] == 0 and not streak['frozen'])

september_first = date(2026, 9, 1)
swim_days = []
for k in range(59):
    day = september_first + timedelta(days=k)
    # Python counts Monday as 0; the page counts Sunday as 0.
    if day < FRIDAY and (day.weekday() + 1) % 7 in (2, 4, 6):
        swim_days.append(day.isoformat())
streak = state_with(
    swim_days,
    date='2026-09-01',
    repeat=TUE_THU_SAT,
    habit={'start': '2026-09-01'},
)
expect(
    'a weekday habit rests on Friday, streak intact',
    streak['rest'] and not streak['frozen'] and streak['cur'] > 20,
)

# The reminder pass, run against a throwaway brain folder.
scratch_brain = Path(tempfile.mkdtemp(prefix='naota-habits-'))
outbox = []


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def capture_message(chat_id, text, brain='', dedup='', source='habit', ngan=''):
    outbox.append((text, dedup))
    return True, ''


tasks_feature = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda b: str(scratch_brain),
        atomic_write_text=write_file,
        scheduler_brains=lambda: [],
        notify=capture_message,
        tz=lambda: timezone.utc,
    )
)
now = datetime.now(timezone.utc)
today = now.date().isoformat()
MIDNIGHT = '00:00'


def habit_task(task_id, title, habit, done_dates=None):
    return {
        'id': task_id,
        'title': title,
        'date': today,
        'repeat': DAILY,
        'habit': habit,
        'done_dates': done_dates or {},
    }


fixture = {
    'rev': 0,
    'projects': [],
    # Mark today's morning agenda as already sent. Otherwise, while the UTC clock sits between
    # AGENDA_AT and AGENDA_UNTIL, tick() sends it too and the message counts below drift.
    'agenda_sent': today,
    'tasks': [
        habit_task('m_due', 'Read 30 minutes', {'start': today, 'remind': 'time', 'at': MIDNIGHT}),
        habit_task(
            'm_done',
            'Exercise',
            {'start': today, 'remind': 'time', 'at': MIDNIGHT},
            ticks_for(today),
        ),
        habit_task('m_off', 'Stretch', {'start': today, 'remind': 'off'}),
        habit_task(
            'm_paused',
            'Walk',
            {'start': today, 'remind': 'time', 'at': MIDNIGHT, 'off': True},
        ),
        habit_task('m_late', 'Journal', {'start': today, 'remind': 'time', 'at': '23:59'}),
        habit_task('m_plain', 'Pay bills', None),
    ],
}
tasks_feature.save('brain', fixture)


def habit_nudges():
    """Messages keyed habit:*, leaving out the daytime agenda (my_tasks.AGENDA_AT) the same
    tick may also send; counting that one made this check depend on the hour."""
    return [msg for msg in outbox if msg[1].startswith('habit:')]


asyncio.run(tasks_feature.tick())
late_note = '' if now.strftime('%H:%M') < '23:59' else ' (skipped at 23:59)'
expect(
    'only the due, undone, switched-on habit is reminded' + late_note,
    len(habit_nudges()) == 1
    and habit_nudges()[0][1] == 'habit:m_due:' + today
    and 'Read 30 minutes' in habit_nudges()[0][0],
)
sent_so_far = len(outbox)
asyncio.run(tasks_feature.tick())
expect('never twice in a day', len(outbox) == sent_so_far and len(habit_nudges()) == 1)
stored_due = next(t for t in tasks_feature.load('brain')['tasks'] if t['id'] == 'm_due')
expect('the day it was reminded is stored', stored_due['habit'].get('nudged') == today)
auto_habit = {'habit': {'remind': 'auto'}, 'time': '21:00'}
expect(
    'Naota reminds: half an hour after the usual time, earlier while frozen',
    my_tasks.nudge_time(auto_habit, {'frozen': False}) == '21:30'
    and my_tasks.nudge_time(auto_habit, {'frozen': True}) == '20:30',
)

# Appointment reminders: only checked when "ten minutes from now" stays inside today.
outbox.clear()
in_ten_minutes = (now + timedelta(minutes=10)).strftime('%H:%M')
if MIDNIGHT < in_ten_minutes < '23:50' and in_ten_minutes > now.strftime('%H:%M'):
    stored = tasks_feature.load('brain')
    appointment = {'kind': 'appt', 'date': today, 'end': '23:59', 'done_dates': {}}
    stored['tasks'] += [
        dict(
            appointment,
            id='a_soon',
            title='Supplier meeting',
            time=in_ten_minutes,
            remind='15',
            location='Warehouse',
        ),
        dict(appointment, id='a_late', title='Evening call', time='23:58', remind='5'),
    ]
    tasks_feature.save('brain', stored)
    asyncio.run(tasks_feature.tick())
    expect(
        'an appointment within its reminder window is announced once, with its place',
        [key for _, key in outbox] == ['appt:a_soon:' + today] and 'Warehouse' in outbox[0][0],
    )
    asyncio.run(tasks_feature.tick())
    expect('not twice', len(outbox) == 1)

print(f'\n{len(failures)} failed' if failures else '\nall passed')
raise SystemExit(1 if failures else 0)
