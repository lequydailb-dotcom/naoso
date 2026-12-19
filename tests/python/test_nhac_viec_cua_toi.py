"""The owner's own list ("Mine") must reach the notification bell, all of it.

Run alone, offline:  python tests/run.py nhac_viec_cua_toi

Why this exists: the owner asked that everything in "Mine" be announced ("hãy thông báo tất
cả những gì có ở trong phần của tôi"). Until then only habits and appointments with an explicit
reminder rang. A task with a clock time stayed silent, and so did an appointment Naota created
from chat with the reminder field blank even though the page displays "15 minutes before".

What is pinned here:
- a timed task rings at its time (or N minutes early when a reminder is set);
- a blank appointment reminder counts as 15 minutes, while "0" still means never;
- a morning list names today's items and counts the overdue one-off tasks;
- the scheduler tick sends each of these once, under the Reminders group, and the per-brain
  agenda switch only silences the morning list.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import my_tasks  # noqa: E402
import notify_policy  # noqa: E402

failures = []


def check(label, passed, detail=''):
    marker = 'ok   ' if passed else 'FAIL '
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(marker + label + suffix)
    if not passed:
        failures.append(label)


def item(item_id, title, day, at='', kind='task', **extra):
    """One entry of the "Mine" store, open unless `extra` says otherwise."""
    entry = {'id': item_id, 'kind': kind, 'title': title, 'date': day, 'time': at, 'status': 'open'}
    entry.update(extra)
    return entry


DAY = '2026-11-06'
call_task = item('t1', 'Gọi nhà cung cấp', DAY, '10:00')
meeting = item('a1', 'Họp', DAY, '14:00', kind='appt', remind='')


def due(entry, clock, day=DAY):
    return my_tasks.timed_due(entry, day, clock)


# Section 1: deciding whether a timed entry should ring right now.
check('a task with a time is reminded at its time', due(call_task, '10:00'))
check('not before its time', not due(call_task, '09:59'))
check('a little late still goes out (server was down)', due(call_task, '10:45'))
check('long past: no reminder', not due(call_task, '11:00'))
check('once a day', not due(dict(call_task, reminded=DAY), '10:00'))
check('a task already done: none', not due(dict(call_task, status='done'), '10:00'))
check('another day: none', not due(call_task, '10:00', day='2026-11-07'))
check(
    'a task with minutes set is reminded that much earlier',
    due(dict(call_task, remind='30'), '09:30'),
)
check(
    'an appointment with the reminder left empty: 15 minutes before, like the page shows',
    my_tasks.remind_minutes(meeting) == 15 and due(meeting, '13:45') and not due(meeting, '13:44'),
)
check(
    "'No reminder' (0) means none, for appointments and tasks",
    not due(dict(meeting, remind='0'), '13:50') and not due(dict(call_task, remind='0'), '10:00'),
)

every_day = dict(
    call_task, date='2026-11-01', repeat={'unit': 'day', 'n': 1}, done_dates={}, skip_dates={}
)
check('a repeating task is reminded on each of its days', due(every_day, '10:00'))
check(
    'but not on a day it is done or skipped',
    not due(dict(every_day, done_dates={DAY: {'at': 1}}), '10:00')
    and not due(dict(every_day, skip_dates={DAY: 1}), '10:00'),
)
# A habit has its own nudge elsewhere, so the timed reminder must leave it alone.
habit = dict(every_day, habit={'start': '2026-11-01', 'remind': 'time', 'at': '10:00'})
check('a habit keeps its own nudge, not this one', not due(habit, '10:00'))

early_text = my_tasks.timed_text(dict(call_task, remind='30'), '09:30')
check(
    'text before the time says it is coming, at the time says it is time',
    'Sắp tới' in early_text or 'Coming up' in early_text,
)
check(
    'an appointment keeps its own text (with the place)',
    'Kho' in my_tasks.timed_text(dict(meeting, location='Kho'), '13:45'),
)

# Section 2: the morning list built from the whole store.
blog_post = item('t2', 'Viết bài blog', DAY)
late_tax = item('t3', 'Nộp thuế', '2026-11-01')
finished = item('t4', 'Đã xong', DAY, status='done')
listed, overdue_count = my_tasks.agenda(
    [blog_post, meeting, call_task, late_tax, finished, habit], DAY
)
check(
    "the morning list: today's open items, timed ones first in time order, habits and done ones left out",
    [entry['id'] for entry in listed] == ['t1', 'a1', 't2'],
    [entry['id'] for entry in listed],
)
check('overdue one-off tasks are counted', overdue_count == 1, overdue_count)
list_text = my_tasks.agenda_text(listed, overdue_count)
check(
    'the list names each item with its time',
    '10:00 Gọi nhà cung cấp' in list_text
    and '14:00 Họp' in list_text
    and '- Viết bài blog' in list_text,
    list_text,
)
check('and says how many are overdue', '1' in list_text.splitlines()[-1], list_text)
check('nothing on and nothing overdue: no message', my_tasks.agenda_text([], 0) == '')
crowded = [dict(blog_post, id=f'x{n}', title=f'Việc {n}') for n in range(20)]
check(
    'a long list is cut and counted',
    len(my_tasks.agenda_text(crowded, 0).splitlines()) == my_tasks.AGENDA_MAX + 2,
)
long_dashes = (chr(0x2014), chr(0x2013))
check(
    'no long dash in the messages',
    all(
        dash not in message
        for message in (list_text, my_tasks.timed_text(call_task, '10:00'))
        for dash in long_dashes
    ),
)

# Section 3: the real scheduler tick against a throwaway brain folder.
store_dir = Path(tempfile.mkdtemp(prefix='naota-nhacviec-'))
outbox = []


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def fake_notify(_chat_id, text, brain='', dedup='', source='habit', ngan=''):
    outbox.append({'text': text, 'key': dedup, 'source': source})
    return True, ''


# Pick a UTC offset that makes the local clock read 08:00 right now: the morning list window is
# open and a task timed 08:00 is exactly due.
utc_now = datetime.now(timezone.utc)
minutes_past_midnight = utc_now.hour * 60 + utc_now.minute
zone = timezone(timedelta(hours=8) - timedelta(minutes=minutes_past_midnight))
today = datetime.now(zone).date().isoformat()

feature = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda _brain: str(store_dir),
        atomic_write_text=write_file,
        scheduler_brains=lambda: [],
        notify=fake_notify,
        tz=lambda: zone,
    )
)


def store(tasks, **flags):
    feature.save('brain', {'rev': 0, 'projects': [], **flags, 'tasks': tasks})


def sent_keys():
    return [message['key'] for message in outbox]


def tick_and_collect():
    """Empty the outbox, run one tick, and hand back the dedup keys that went out."""
    outbox.clear()
    asyncio.run(feature.tick())
    return sent_keys()


store(
    [
        item('k1', 'Uống thuốc', today, '08:00'),
        item('k2', 'Dọn kho', today),
        item('k3', 'Gặp khách', today, '18:00', kind='appt', remind=''),
    ]
)
first_keys = tick_and_collect()
check(
    'the tick sends the morning list and the 08:00 task',
    first_keys == [f'agenda:{today}', f'task:k1:{today}'],
    first_keys,
)
check(
    "both go as 'mytask', which is the Reminders group",
    all(message['source'] == 'mytask' for message in outbox)
    and notify_policy.group_of(source='mytask', kind='report') == 'reminder',
)
morning_text = outbox[0]['text']
check(
    'the list carries all three items',
    all(title in morning_text for title in ('Uống thuốc', 'Dọn kho', 'Gặp khách')),
    morning_text,
)
# Tick again without emptying the outbox: the total must stay at the first two messages.
asyncio.run(feature.tick())
check('nothing is sent twice', len(outbox) == 2, sent_keys())
check('the day is remembered in the store', feature.load('brain').get('agenda_sent') == today)

# Section 4: the agenda switch. A brain with its own morning briefing turns off only the 07:30
# list; timed task reminders keep ringing.
store(
    [item('opt1', 'Việc có giờ', today, '08:00'), item('opt2', 'Việc không có giờ', today)],
    agenda_enabled=False,
    agenda_sent='',
)
quiet_keys = tick_and_collect()
check(
    'disabled morning agenda does not ring or set agenda_sent',
    quiet_keys == [f'task:opt1:{today}'] and feature.load('brain').get('agenda_sent') != today,
    quiet_keys,
)
check(
    'timed task reminder still rings with agenda disabled',
    outbox and outbox[0]['source'] == 'mytask' and 'Việc có giờ' in outbox[0]['text'],
    outbox,
)
tick_and_collect()
check("opted-out task's due reminder is not duplicated", not outbox, outbox)

store([item('re1', 'Bật lại', today)], agenda_enabled=True, agenda_sent='')
check(
    'enabling agenda restores one morning notice',
    tick_and_collect() == [f'agenda:{today}'],
    outbox,
)
check(
    'agenda opt-out survives regular store saves',
    feature.load('brain').get('agenda_enabled') is True,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
