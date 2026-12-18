"""Listing reminders resolves the timezone once per request instead of once per reminder.

On a real brain holding 500 reminders, GET /reminders took 200 ms (p95 242 ms) and a profile
counted 536 timezone lookups for that single request. Each lookup reads settings, which
decodes the whole settings file again, so the cost scaled with the reminder count. The Tasks
page blocks on exactly this call (the slowest of the ten it fires together), and /viec/all
pays the same price through `live_views`.

The test counts calls rather than timing them, so a loaded CI machine cannot change the
verdict.

Expected:
  - GET /reminders and live_views resolve the timezone a small, fixed number of times no
    matter how many reminders exist;
  - the response is unchanged: same fields, same human-readable times, upcoming runs of a
    cron schedule, at most 30 history entries;
  - history entries that are not returned are never rendered.

Run:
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

failures = []
BRAIN = str(Path(tempfile.mkdtemp(prefix='naota-reminders-tz-brain-')))


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def silent_send(chat_id, text, viec=None, web='', brain='', dedup=''):
    return True, ''


feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: BRAIN,
        atomic_write_text=write_file,
        send_telegram=silent_send,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)

PENDING, PAUSED, DONE = 24, 3, 80
HISTORY_SHOWN = 30
now = reminders._now()


def pending_reminder(n):
    return {
        'id': f'p{n}',
        'mode': 'notify',
        'text': f'pending {n}',
        'label': '',
        'chat_id': '',
        'status': 'pending',
        'due_at': now + 600 + n,
        'cron': '0 7 * * *' if n % 2 == 0 else '',
    }


def paused_reminder(n):
    return {
        'id': f'z{n}',
        'mode': 'notify',
        'text': f'paused {n}',
        'status': 'paused',
        'due_at': now + 50 + n,
        'cron': '30 8 * * 1',
    }


def done_reminder(n):
    fired = now - 10_000 + n
    return {
        'id': f'd{n}',
        'mode': 'notify',
        'text': f'done {n}',
        'status': 'done',
        'due_at': fired,
        'fired_at': fired,
    }


stored = (
    [pending_reminder(n) for n in range(PENDING)]
    + [paused_reminder(n) for n in range(PAUSED)]
    + [done_reminder(n) for n in range(DONE)]
)
feature._save(BRAIN, {'reminders': stored})

# Spies: count timezone lookups and which reminders get rendered.
tz_lookups = []
real_tz = localefmt.tz
rendered_ids = []
real_view = feature._view


def counting_tz():
    tz_lookups.append(1)
    return real_tz()


def counting_view(reminder, *args, **kwargs):
    rendered_ids.append(reminder.get('id'))
    return real_view(reminder, *args, **kwargs)


app = FastAPI()
app.include_router(feature.router)
client = TestClient(app)

localefmt.tz = counting_tz
feature._view = counting_view
try:
    response = client.get('/reminders', params={'brain': BRAIN})
    body = response.json()
    list_lookups = len(tz_lookups)
    returned_count = PENDING + PAUSED + HISTORY_SHOWN
    expect('GET /reminders answers 200', response.status_code == 200)
    expect(
        f'the timezone is looked up a fixed few times for {len(stored)} reminders '
        f'({list_lookups} lookups)',
        1 <= list_lookups <= 3,
    )
    expect(f'all {PENDING} pending reminders are listed', len(body['pending']) == PENDING)
    expect(f'all {PAUSED} paused reminders are listed', len(body['paused']) == PAUSED)
    expect(
        'the history is cut to the 30 most recent',
        [entry['id'] for entry in body['history']]
        == [f'd{n}' for n in range(DONE - HISTORY_SHOWN, DONE)],
    )
    expect(
        f'only what is returned gets rendered ({len(rendered_ids)} rendered, '
        f'{returned_count} returned)',
        len(rendered_ids) == returned_count,
    )

    owner_zone = real_tz()
    first_pending = body['pending'][0]
    expect(
        "a pending reminder keeps its human due time in the owner's timezone",
        first_pending['due_human']
        == datetime.fromtimestamp(first_pending['due_at'], owner_zone).strftime('%H:%M %d/%m/%Y'),
    )
    cron_entry = next(entry for entry in body['pending'] if entry['cron'])
    upcoming = cron_entry['next_runs']
    expect(
        'a cron reminder still lists its next runs',
        len(upcoming) == reminders.NEXT_RUNS_SHOWN,
    )
    expect(
        "each next run is at 07:00 in the owner's timezone",
        all(run['human'].startswith('07:00 ') for run in upcoming),
    )
    expect(
        'next runs agree with next_runs() called on its own',
        [run['human'] for run in upcoming]
        == [run['human'] for run in reminders.next_runs(cron_entry['cron'])],
    )
    expect('a paused reminder lists no next runs, as before', body['paused'][0]['next_runs'] == [])
    expect('the counts block is unchanged', body['counts'] == {'pending': PENDING})

    tz_lookups.clear()
    live = feature.live_views(BRAIN)
    expect(f'live_views returns pending and paused ({len(live)})', len(live) == PENDING + PAUSED)
    expect(
        f'live_views looks the timezone up a fixed few times ({len(tz_lookups)} lookups)',
        1 <= len(tz_lookups) <= 3,
    )

    # A single view (after an edit or a pause) must still render without a timezone passed in.
    lone_view = real_view(stored[0])
    expect(
        'a single view without a timezone argument still renders',
        lone_view['due_human'] == first_pending['due_human'] or bool(lone_view['due_human']),
    )
finally:
    localefmt.tz = real_tz
    feature._view = real_view

print()
if failures:
    print(f'FAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
