"""The header countdown to an appointment that is about to start.

The owner asked "giữ đếm ngược". From the appointment's reminder (N minutes before, 15 when unset)
until it starts, the status line in the header counts down to it. `my_tasks.countdown` picks those
appointments; GET /my-tasks/next lists them across every brain the reminders visit, with the epoch
each one starts at and the brain picker value of its brain.

Run:
    python tests/python/test_my_tasks_countdown.py
"""

import _paths  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import my_tasks  # noqa: E402

failed = []


def check(label, passed):
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


DAY = '2026-11-29'
VN = timezone(timedelta(hours=7))


def appointment(task_id, title, time, remind, date=DAY, **extra):
    return {
        'id': task_id,
        'kind': 'appt',
        'title': title,
        'date': date,
        'time': time,
        'remind': remind,
        **extra,
    }


team_call = appointment('m_a', 'K9 team call', '19:30', '')
supplier = appointment('m_b', 'Supplier', '19:20', '30')
silent = appointment('m_c', 'No reminder', '19:25', '0')
timed_task = {'id': 'm_d', 'kind': 'task', 'title': 'A timed task', 'date': DAY, 'time': '19:28'}
weekly = appointment(
    'm_e', 'Weekly', '19:40', '20', date='2026-11-22', repeat={'unit': 'week', 'n': 1}
)
skipped_today = {**weekly, 'id': 'm_f', 'title': 'Skipped today', 'skip_dates': {DAY: 1}}
tomorrow = {**team_call, 'id': 'm_g', 'date': '2026-11-30'}
ALL = [team_call, supplier, silent, timed_task, weekly, skipped_today, tomorrow]


def counting(clock):
    """Ids the header would count down to at this time of day."""
    return [task['id'] for task in my_tasks.countdown(ALL, DAY, clock)]


check('nothing before any reminder window', counting('18:40') == [])
check(
    '30 minutes ahead opens the window of an appointment reminded 30 minutes before',
    counting('18:50') == ['m_b'],
)
check(
    'the default 15 minutes applies when the reminder is unset',
    'm_a' not in counting('19:14') and 'm_a' in counting('19:15'),
)
check('a repeating appointment counts on its day', 'm_e' in counting('19:21'))
check('a time skipped on purpose does not count', 'm_f' not in counting('19:21'))
check('an appointment with no reminder never counts down', 'm_c' not in counting('19:24'))
check('a timed task is not an appointment', 'm_d' not in counting('19:27'))
check("another day's appointment does not count", 'm_g' not in counting('19:20'))
check('soonest first', counting('19:16') == ['m_b', 'm_a'])
check(
    'the countdown ends when the appointment starts',
    'm_a' not in counting('19:30') and 'm_b' not in counting('19:20'),
)

# GET /my-tasks/next across two brains.
BRAINS = {
    'brain': Path(tempfile.mkdtemp(prefix='naota-cd-a-')),
    'work': Path(tempfile.mkdtemp(prefix='naota-cd-b-')),
}


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def picker_value(brain):
    return 'brain' if brain == 'brain' else f'path:{brain}'


store = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda name: str(BRAINS.get(name, BRAINS['brain'])),
        atomic_write_text=write_file,
        scheduler_brains=lambda: ['work'],
        tz=lambda: VN,
        brain_ui=picker_value,
    )
)
store.create('brain', {'title': 'Call with Lan', 'kind': 'appt', 'date': DAY, 'time': '19:30'})
store.create(
    'work',
    {'title': 'Wholesale review', 'kind': 'appt', 'date': DAY, 'time': '19:20', 'remind': '30'},
)
store.create('work', {'title': 'Plain task', 'date': DAY, 'time': '19:22'})

coming = asyncio.run(store.upcoming(datetime(2026, 11, 29, 19, 18, tzinfo=VN)))
check(
    'both brains are visited',
    [item['title'] for item in coming] == ['Wholesale review', 'Call with Lan'],
)
starts_at = datetime(2026, 11, 29, 19, 20, tzinfo=VN).timestamp()
check('each item carries the epoch it starts at', coming[0]['start_ts'] == starts_at)
check(
    'each item names its brain the way the brain picker does',
    [item['brain_ui'] for item in coming[:2]] == ['path:work', 'brain'],
)
check(
    "ids are the store's own, for #task=m:<id>",
    all(str(item['id']).startswith('m_') for item in coming),
)

app = FastAPI()
app.include_router(store.router)
answer = TestClient(app).get('/my-tasks/next').json()
check(
    'GET /my-tasks/next answers ok with a list',
    answer.get('ok') is True and isinstance(answer.get('items'), list),
)

print(f'\n{len(failed)} failed' if failed else '\nall passed')
raise SystemExit(1 if failed else 0)
