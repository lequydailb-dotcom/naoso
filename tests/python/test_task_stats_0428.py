"""Stats on the Tasks page: Naota's work beside the owner's, for any span of days.

What this pins down:
  - Kanban jobs are counted from their event trail (finished, question for the owner, stopped,
    retried) together with the assistant that ran each one;
  - loop runs come from the markdown run log, and a run whose text opens with "Lỗi:" is a failure;
  - reminders and page watches come from work_log, one line per run; a reminder that fired before
    that log existed is counted from its last run, and nothing is counted twice;
  - the owner's column counts one-off tasks done, ticks on repeating tasks (habits kept apart) and
    appointments already over;
  - also checked: Naota's share, minutes given back (per kind, editable), the previous span of equal
    length, 8 weeks, the 84-day map, 30-day habit rate, tasks moved two times or more, and ideas
    for work Naota could take over;
  - pushing a one-off task to a later day is a move, and "Give to Naota" is a hand-off.

Run:
    python tests/python/test_task_stats_0428.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import my_tasks  # noqa: E402
import task_stats  # noqa: E402
import work_log  # noqa: E402
from task_store import TaskStore  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


VN = timezone(timedelta(hours=7))
WORKER = 'w1'
started = time.time()
this_day = datetime.now(VN).date()
vault = Path(tempfile.mkdtemp(prefix='naota-stats-'))
vault_key = str(vault.resolve())


def day(offset):
    return (this_day + timedelta(days=offset)).isoformat()


def write_file(target, content):
    destination = Path(target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding='utf-8')


owner = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda _b: str(vault), atomic_write_text=write_file, tz=lambda: VN
    )
)
kanban = TaskStore(Path(tempfile.mkdtemp(prefix='naota-stats-kb-')) / 'kanban.sqlite3')


def take(title, brain_key=vault_key):
    """Queue a ready job and let the worker pick it up at once."""
    job = kanban.enqueue(brain_key, title, 'x', status='ready')
    kanban.claim(job, WORKER)
    return job


# Naota, Kanban side: one done by a named assistant, one waiting on the owner, one that retried
# itself and then finished, one that broke for good, and one that belongs to some other brain.
job = take('Tổng hợp đơn hôm qua')
agent_meta = {'slug': 'kho', 'name': 'Trợ lý Kho'}
kanban.complete(job, WORKER, 'xong', metadata={'run_seconds': 120, 'agent': agent_meta})
kanban.ask(take('Viết bài đăng'), WORKER, 'Bài dài bao nhiêu chữ?')
job = take('Đồng bộ kho')
kanban.block(job, WORKER, 'transient', 'mạng chậm', transient=True)
kanban.claim(job, WORKER)
kanban.complete(job, WORKER, 'xong', metadata={'run_seconds': 60})
kanban.block(take('Gửi báo giá'), WORKER, 'error', 'hỏng hẳn')
kanban.complete(take('Việc brain khác', str(Path(tempfile.mkdtemp()).resolve())), WORKER, 'xong')

# Naota, loops: the run log is markdown written in local time.
loop_dir = vault / 'Naota' / 'loop-log'
loop_dir.mkdir(parents=True)
stamp = datetime.now(VN) - timedelta(minutes=5)
heading = f'## [{stamp:%Y-%m-%d %H:%M}] soi-don · loop (custom/full) - scheduled'
log_text = ''.join(f'\n{heading}\n{line}\n' for line in ('Đã soi 12 đơn.', 'Lỗi: hết hạn mức'))
(loop_dir / f'{stamp.date().isoformat()}.md').write_text(log_text, encoding='utf-8')

# Naota, reminders and page watches.
for kind, ident, label, outcome, extra, ago in (
    ('reminder', 'r_1', 'Báo cáo POS', 'ok', {'seconds': 40, 'mode': 'task'}, 60),
    ('reminder', 'r_2', 'Nhắc gọi khách', 'ok', {'mode': 'notify'}, 50),
    ('reminder', 'r_1', 'Báo cáo POS', 'retry', {'mode': 'task'}, 70),
    ('watch', 'w_1', 'Giá đối thủ', 'ok', {}, 30),
):
    work_log.append(str(vault), kind, ident, label, outcome, ts=started - ago, **extra)
stored_reminders = [
    # r_1 is the same run the work log already holds.
    dict(id='r_1', mode='task', fired_at=started - 60, label='Báo cáo POS'),
    # r_old fired before the log existed, so its last run is what counts.
    dict(id='r_old', mode='task', fired_at=started - 3600, label='Bản tin cũ'),
]
reminder_file = vault / 'Naota' / 'reminders.json'
reminder_file.write_text(json.dumps({'reminders': stored_reminders}), encoding='utf-8')

# The owner's own work.
late_call = owner.create('brain', {'title': 'Gọi chị Lan', 'date': day(-1)})['task']['id']
owner.check('brain', late_call, '', 'me', True)  # ticked one day after it was due
shuffled = owner.create('brain', {'title': 'Dọn kho', 'date': day(0)})['task']['id']
for offset in (1, 2, 1):  # two pushes later, then one back that is not a move
    owner.update('brain', {'id': shuffled, 'date': day(offset)})
reading = owner.create(
    'brain',
    dict(title='Đọc sách', date=day(-3), repeat={'unit': 'day', 'n': 1}, habit={'start': day(-3)}),
)['task']['id']
for offset in range(-3, 1):
    owner.check('brain', reading, day(offset), 'me' if offset else 'naota', True)
ledger_spec = dict(title='Chốt sổ quỹ', date=day(-10), repeat={'unit': 'day', 'n': 1})
ledger = owner.create('brain', ledger_spec)['task']['id']
for offset in range(-6, -3):
    owner.check('brain', ledger, day(offset), 'me', True)
meeting = dict(title='Họp', kind='appt', date=day(-1), time='09:00', end='10:00')
owner.create('brain', meeting)
given = owner.create('brain', {'title': 'Viết báo giá đại lý', 'date': day(0)})['task']['id']
owner.delete('brain', given, handoff=True)
moved = [t for t in owner.load('brain')['tasks'] if t['id'] == shuffled][0]
check('moving a one-off task later counts a move, moving it back does not', moved.get('moves') == 2)

stats = task_stats.TaskStats(
    task_stats.TaskStatsDeps(
        brain_root=lambda _b: str(vault),
        my_tasks=lambda: owner,
        task_store=lambda: kanban,
        tz=lambda: VN,
        agent_names=lambda _b: {'kho': 'Trợ lý Kho'},
    )
)
report = stats.compute('brain', day(-6), day(0))
naota, mine = report['ai'], report['me']
kinds_seen, health = naota['by_kind'], naota['rel']

check(
    'Kanban: two jobs done, one question to the owner, one failure, one self-retry',
    health['ask'] == 1 and health['fail'] >= 1 and health['retry'] >= 2,
    health,
)
check("another brain's job is not counted", kinds_seen['kanban']['n'] == 2, kinds_seen)
loop_ok = kinds_seen['loop']['n'] == 1
check('loops: one run done, the run starting with Lỗi counts as failed', loop_ok)
reminders_ok = kinds_seen['reminder']['n'] == 2 and kinds_seen['notify']['n'] == 1
check(
    'reminders: the logged run counts once, the old one by its last run', reminders_ok, kinds_seen
)
check('page watches count their alerts', kinds_seen['watch']['n'] == 1)
finished = sum((2, 1, 2, 1, 1))  # kanban, loop, reminder, notify, watch
check('Naota done = everything that finished well', naota['done'] == finished, naota['done'])
expected_minutes = 20 * 2 + 5 + 10 * 2 + 2 + 3
check(
    'time given back follows the minutes per kind',
    naota['saved'] == expected_minutes,
    naota['saved'],
)
helpers = {entry['key']: entry for entry in naota['agents']}
named = helpers['kho']['name'] == 'Trợ lý Kho' and helpers['kho']['n'] == 1
check(
    'the assistant that ran a job is named, the rest is Naota Core',
    named and helpers['core']['n'] == naota['done'] - 1,
    helpers,
)
average = naota['avg_seconds']
check('average run time from the jobs that report it', average in (40, 73), average)
owner_total = 1 + 4 + 3 + 1  # task, habit ticks, chore ticks, appointment
check(
    'owner: one task, four habit ticks, three chore ticks, one appointment',
    mine['done'] == owner_total,
    mine['done'],
)
check("a tick Naota made on the owner's word is counted apart", mine['naota_ticks'] == 1)
punctual = mine['on_time']
check('on time: the task done a day late is late', punctual is not None and punctual < 100)
share = round(naota['done'] * 100 / (naota['done'] + mine['done']))
check("Naota's share", naota['share'] == share)
check('hand-offs are counted', naota['handoffs'] == 1)
heat = mine['heat']
check('the map covers 84 days ending on the last day', len(heat) == 84 and heat[-1]['d'] == day(0))
weeks = report['weeks']
latest_week = weeks[-1]
check(
    '8 weeks, the last one ending on the last day',
    len(weeks) == 8 and latest_week['to'] == day(0) and latest_week['ai'] == naota['done'],
    latest_week,
)
first_habit = report['me']['habits'][0]
habit_ok = first_habit['title'] == 'Đọc sách' and first_habit['rate'] == 100
check(
    'habit rate over 30 days counts scheduled days only',
    habit_ok and first_habit['sched'] == 4,
    first_habit,
)
check('tasks moved twice or more', [t['title'] for t in mine['delayed']] == ['Dọn kho'])
suggestions = {(idea['kind'], idea['title']) for idea in report['ideas']}
wanted = {('moved', 'Dọn kho'), ('repeat', 'Chốt sổ quỹ')}
check(
    'ideas: the task you keep moving and the chore you do by hand',
    wanted <= suggestions,
    suggestions,
)
before = report['prev']
check(
    'the previous period has the same length',
    before['to'] == day(-7) and before['from'] == day(-13),
)
quiet_before = report['ai']['prev_done'] == 0 and report['me']['prev_done'] == 0
check('nothing from before shows up in the previous period', quiet_before)

site = FastAPI()
site.include_router(stats.router)
http = TestClient(site)
new_minutes = {'kanban': 45, 'loop': 'bad', 'nope': 3}
saved = http.post('/tasks/stats/minutes', json={'brain': 'brain', 'minutes': new_minutes}).json()
table = saved['minutes']
check(
    'minutes per kind can be changed, bad values ignored',
    table['kanban'] == 45 and table['loop'] == 5 and 'nope' not in table,
)
query = {'brain': 'brain', 'from': day(-6), 'to': day(0)}
fresh = http.get('/tasks/stats', params=query).json()
fresh_ai = fresh.get('ai', {})
check(
    'GET /tasks/stats uses the new minutes and adds the running total',
    bool(fresh['ok'])
    and fresh['ai']['saved'] == 45 * 2 + 5 + 10 * 2 + 2 + 3
    and fresh['ai']['saved_total'] >= fresh['ai']['saved'],
    fresh_ai.get('saved'),
)
span = http.get('/tasks/stats', params={'brain': 'brain'}).json()['range']
check('no dates: the last 7 days', span['days'] == 7 and span['to'] == day(0))
check(
    'the tasks store keeps its tasks after saving minutes', len(owner.load('brain')['tasks']) == 5
)

print('\nall passed' if not failures else f'\n{len(failures)} failed')
raise SystemExit(1 if failures else 0)
