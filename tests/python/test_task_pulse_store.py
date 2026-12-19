"""Clean days, starred tasks and skipped repeats in the owner's own task store ("Nhịp hôm nay").

What must hold:
  - `star` is saved as a bool; `skip_dates` keeps only real dates, and an already skipped date
    keeps its original time;
  - a past day is clean when nothing due was left open at its end and something got done, empty
    when nothing was due or done, unclean otherwise; the first unclean day freezes ("i") and the
    next unclean one in a row breaks the chain ("x");
  - finishing a task or skipping a repeat AFTER the day ended does not make that day clean;
  - a day once judged stays as judged, later edits do not rewrite it;
  - habits and appointments count neither for the clean day nor for the finished total;
  - GET /my-tasks returns `clean` and `done_total`; POST /my-tasks/mark counts each clearing of
    the overdue list.

Run:
    python tests/python/test_task_pulse_store.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import tempfile
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import my_tasks  # noqa: E402

failures = []
brain_dir = Path(tempfile.mkdtemp(prefix='naota-pulse-'))


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def stamp(day: str, hour: int = 12) -> float:
    """Local timestamp of `hour` o'clock on the ISO date `day`."""
    midnight = datetime.combine(date.fromisoformat(day), datetime.min.time())
    return midnight.timestamp() + hour * 3600


tasks = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(brain_root=lambda brain: str(brain_dir), atomic_write_text=write_file)
)


def create(fields):
    return tasks.create('brain', fields)['task']


def update(fields):
    return tasks.update('brain', fields)['task']


# ---- stored fields ----
quote = create({'title': 'Send the quote', 'date': '2026-11-04', 'star': 1})
check('star is stored as a bool', quote['star'] is True)
check('star can be removed', update({'id': quote['id'], 'star': False})['star'] is False)
weekly = create(
    {'title': 'Weekly review', 'date': '2026-10-06', 'repeat': {'unit': 'week', 'days': [2]}}
)
skips = update({'id': weekly['id'], 'skip_dates': {'2026-11-03': 1, '03/11': 1, '2026-11-10': 0}})[
    'skip_dates'
]
check(
    'skip_dates keeps only real, set dates',
    list(skips) == ['2026-11-03'] and skips['2026-11-03'] > 1,
)
first_skip_time = skips['2026-11-03']
skips = update({'id': weekly['id'], 'skip_dates': {'2026-11-03': 1, '2026-11-10': 1}})['skip_dates']
check(
    'a date already skipped keeps its time',
    skips['2026-11-03'] == first_skip_time and '2026-11-10' in skips,
)

# ---- judging a single day ----
DAY = '2026-10-20'
STORE_START = stamp('2026-10-01')


def judge(*items):
    return my_tasks.judge_day(list(items), DAY)


finished = {
    'id': 'a',
    'title': 'a',
    'date': DAY,
    'status': 'done',
    'done_at': stamp(DAY),
    'created_at': STORE_START,
}
still_open = dict(finished, status='open', done_at=0)
check('a day with its task done is clean', judge(finished) == 'c')
check('nothing due and nothing done is empty', judge(dict(still_open, date='2026-10-25')) == 'e')
check('a task due and still open is unclean', judge(still_open) == 'u')
check(
    'a task done only the next day leaves the day unclean',
    judge(dict(finished, done_at=stamp('2026-10-21'))) == 'u',
)
check(
    'a task created after the day does not count',
    judge(dict(still_open, created_at=stamp('2026-10-22'))) == 'e',
)
daily = {
    'id': 'r',
    'title': 'r',
    'date': '2026-10-06',
    'repeat': {'unit': 'day', 'n': 1},
    'done_dates': {},
    'created_at': STORE_START,
}
check('a repeat not done on its day is unclean', judge(daily) == 'u')
check(
    'a repeat skipped that day is handled (not done, so empty)',
    judge(dict(daily, skip_dates={DAY: stamp(DAY)})) == 'e',
)
check(
    'a repeat skipped only the next day is still unclean',
    judge(dict(daily, skip_dates={DAY: stamp('2026-10-21')})) == 'u',
)
check(
    'a repeat done on its day counts as done',
    judge(dict(daily, done_dates={DAY: {'at': stamp(DAY), 'by': 'me'}})) == 'c',
)
habit = dict(daily, habit={'start': '2026-10-06', 'remind': 'auto'})
appointment = {
    'id': 'p',
    'kind': 'appt',
    'title': 'p',
    'date': DAY,
    'time': '10:00',
    'created_at': STORE_START,
}
check('habits and appointments are not tasks for the clean day', judge(habit, appointment) == 'e')


# ---- judging a stretch of days ----
def one_off(task_id, title, due, status, done_at):
    return {
        'id': task_id,
        'title': title,
        'date': due,
        'status': status,
        'done_at': done_at,
        'created_at': stamp('2026-10-27'),
    }


store = {
    'tasks': [
        one_off('1', 'x', '2026-10-28', 'done', stamp('2026-10-28')),
        one_off('2', 'y', '2026-10-30', 'open', 0),
    ]
}
TODAY = '2026-11-01'
check('the judge adds the days up to yesterday', my_tasks.judge_clean_days(store, TODAY))
judged = store['clean']['days']
check('the first day after the store began is empty', judged.get('2026-10-27') == 'e')
check('a day with its task done is clean', judged.get('2026-10-28') == 'c')
check(
    'the first unclean day freezes, the next one loses the chain',
    judged.get('2026-10-30') == 'i' and judged.get('2026-10-31') == 'x',
)
check('today is never judged', TODAY not in judged)
late_task = store['tasks'][1]
late_task['status'] = 'done'
late_task['done_at'] = stamp(TODAY)
check('nothing new to judge on the same day', not my_tasks.judge_clean_days(store, TODAY))
check('a judged day is kept', store['clean']['days']['2026-10-30'] == 'i')

counted = [
    finished,
    dict(daily, done_dates={DAY: {'at': 1}, '2026-10-21': {'at': 1}}),
    dict(habit, done_dates={DAY: {'at': 1}}),
    appointment,
]
check('finished count: one-offs and repeat times, not habits', my_tasks.done_total(counted) == 3)

# ---- HTTP ----
app = FastAPI()
app.include_router(tasks.router)
client = TestClient(app)


def listing():
    return client.get('/my-tasks', params={'brain': 'brain'}).json()


def mark(kind):
    return client.post('/my-tasks/mark', json={'brain': 'brain', 'kind': kind}).json()


board = listing()
check(
    'GET /my-tasks carries clean days and the finished count',
    'days' in board['clean'] and isinstance(board['done_total'], int),
)
first_mark = mark('over_clear')
second_mark = mark('over_clear')
check(
    'POST /my-tasks/mark counts each clearing',
    first_mark['ok'] and second_mark['over_clears'] == first_mark['over_clears'] + 1,
)
check('an unknown mark is refused', not mark('x')['ok'])
check(
    'the count comes back on the list',
    listing()['clean']['over_clears'] == second_mark['over_clears'],
)

print(f'\n{len(failures)} failed' if failures else '\nall passed')
raise SystemExit(1 if failures else 0)
