"""The reminder list looks up the owner's timezone once per request, not once per reminder.

Measured on a real brain with 500 reminders: GET /reminders took 200 ms (p95 242 ms) and a
profiler saw 536 timezone lookups inside that one request. Every lookup reads the settings,
which parses the whole settings file again, so the time grew with the number of reminders. The
Tasks page waits on precisely this call (the slowest of the ten it sends at once), and
/viec/all paid the same through `live_views`.

Calls are counted instead of timed, so a busy CI runner cannot flip the result.

Pinned here:
  - GET /reminders and live_views look the timezone up a small fixed number of times however
    many reminders exist;
  - the answer itself is unchanged: same fields, same readable times, the upcoming runs of a
    cron schedule, no more than 30 history entries;
  - history entries that are not sent back are never rendered at all.

    python tests/run.py reminders_list_timezone_once
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reminders-tz-state-')

from fastapi import FastAPI  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import localefmt  # noqa: E402
import reminders  # noqa: E402

failed_labels = []
brain_dir = str(Path(tempfile.mkdtemp(prefix='naota-reminders-tz-brain-')))


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def save_text(path, text):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


async def quiet_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    return True, ''


def no_prompt(_brain):
    return ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: brain_dir,
        atomic_write_text=save_text,
        send_telegram=quiet_send,
        build_system_prompt=no_prompt,
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)

PENDING_COUNT, PAUSED_COUNT, DONE_COUNT = 24, 3, 80
HISTORY_LIMIT = 30
started = reminders._now()


def notify_job(job_id, text, status, due_at, **extra):
    job = {'id': job_id, 'mode': 'notify', 'text': text, 'status': status, 'due_at': due_at}
    job.update(extra)
    return job


jobs = []
for n in range(PENDING_COUNT):
    cron = '0 7 * * *' if n % 2 == 0 else ''
    jobs.append(
        notify_job(
            f'p{n}', f'pending {n}', 'pending', started + 600 + n, label='', chat_id='', cron=cron
        )
    )
for n in range(PAUSED_COUNT):
    jobs.append(notify_job(f'z{n}', f'paused {n}', 'paused', started + 50 + n, cron='30 8 * * 1'))
for n in range(DONE_COUNT):
    fired_at = started - 10_000 + n
    jobs.append(notify_job(f'd{n}', f'done {n}', 'done', fired_at, fired_at=fired_at))
feature._save(brain_dir, {'reminders': jobs})

# Spies that count timezone lookups and record which reminders are rendered.
timezone_calls = []
original_tz = localefmt.tz
rendered = []
original_view = feature._view


def counted_tz():
    timezone_calls.append(1)
    return original_tz()


def recorded_view(job, *args, **kwargs):
    rendered.append(job.get('id'))
    return original_view(job, *args, **kwargs)


app = FastAPI()
app.include_router(feature.router)
client = TestClient(app)

localefmt.tz = counted_tz
feature._view = recorded_view
try:
    reply = client.get('/reminders', params={'brain': brain_dir})
    listing = reply.json()
    lookups = len(timezone_calls)
    sent_back = PENDING_COUNT + PAUSED_COUNT + HISTORY_LIMIT
    check('GET /reminders replies 200', reply.status_code == 200)
    check(
        f'{len(jobs)} reminders cost only a few timezone lookups ({lookups} lookups)',
        1 <= lookups <= 3,
    )
    check(
        f'every one of the {PENDING_COUNT} pending reminders is listed',
        len(listing['pending']) == PENDING_COUNT,
    )
    check(
        f'every one of the {PAUSED_COUNT} paused reminders is listed',
        len(listing['paused']) == PAUSED_COUNT,
    )
    newest_ids = [f'd{n}' for n in range(DONE_COUNT - HISTORY_LIMIT, DONE_COUNT)]
    check(
        'history is trimmed to the latest 30',
        [row['id'] for row in listing['history']] == newest_ids,
    )
    check(
        f'nothing beyond the reply is rendered ({len(rendered)} rendered, {sent_back} returned)',
        len(rendered) == sent_back,
    )

    owner_zone = original_tz()
    first = listing['pending'][0]
    expected_due = datetime.fromtimestamp(first['due_at'], owner_zone).strftime('%H:%M %d/%m/%Y')
    check(
        "a pending reminder shows its due time in the owner's timezone",
        first['due_human'] == expected_due,
    )
    cron_job = next(row for row in listing['pending'] if row['cron'])
    upcoming = cron_job['next_runs']
    check(
        'a cron reminder still lists its upcoming runs', len(upcoming) == reminders.NEXT_RUNS_SHOWN
    )
    check(
        "every upcoming run is 07:00 in the owner's timezone",
        all(run['human'].startswith('07:00 ') for run in upcoming),
    )
    standalone = [run['human'] for run in reminders.next_runs(cron_job['cron'])]
    check(
        'the upcoming runs match a direct next_runs() call',
        [run['human'] for run in upcoming] == standalone,
    )
    check(
        'a paused reminder has no upcoming runs, as before', listing['paused'][0]['next_runs'] == []
    )
    check('the counts block is the same as before', listing['counts'] == {'pending': PENDING_COUNT})

    timezone_calls.clear()
    live = feature.live_views(brain_dir)
    check(
        f'live_views returns the pending and paused ones ({len(live)})',
        len(live) == PENDING_COUNT + PAUSED_COUNT,
    )
    check(
        f'live_views also needs only a few timezone lookups ({len(timezone_calls)} lookups)',
        1 <= len(timezone_calls) <= 3,
    )

    # One view on its own (after an edit or a pause) must render without a timezone handed in.
    single = original_view(jobs[0])
    check(
        'a lone view without a timezone argument still renders',
        single['due_human'] == first['due_human'] or bool(single['due_human']),
    )
finally:
    localefmt.tz = original_tz
    feature._view = original_view

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)}: ' + ', '.join(failed_labels))
    sys.exit(1)
print('ALL PASS')
