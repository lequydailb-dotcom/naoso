"""Long schedule text is saved in full; text past the limit is rejected, never trimmed.

Run alone: python tests/run.py schedule_text_whole

Issues 2058 and 2060. reminders.py used to chop a schedule's text at 2,000 characters, both when
it was created and when it was edited, and said nothing, so the tail steps of a long job vanished
(one result card reported that steps 3 and 4 never ran). Now anything up to TEXT_MAX is saved as
written, and anything longer makes create and edit fail with a message giving the length, so the
caller can shorten or split it. The last part checks that a pushed result's card block records
the time it arrived, which the folded reminder card shows.
"""

from _paths import SERVER  # noqa: E402
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sched-text-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-sched-text-brain-')).resolve()

import main  # noqa: E402
import reminders  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


BRAIN = str(BRAIN_DIR)
store = main.reminders_feature
http = TestClient(main.app, base_url='http://127.0.0.1:8080')
LIMIT = reminders.TEXT_MAX


def all_jobs():
    return store._load(BRAIN)['reminders']


def saved_text(rid):
    return next(job for job in all_jobs() if job['id'] == rid)['text']


def make_task(text):
    return store._create(BRAIN, text, mode='task', allow_no_channel=True, delay_min=30)


plan = ''.join(f'Step {n}: do part {n} of the job and write it down.\n' for n in range(1, 120))
check('the sample job is well past the old 2,000 character cut', len(plan) > 5000, len(plan))

job = make_task(plan)
check(
    'a long job is stored whole, last step included',
    saved_text(job['id']) == plan.strip() and 'Step 119' in saved_text(job['id']),
)

edit = store.update(BRAIN, job['id'], text=plan + 'Step 120: report.')
check(
    'an edit keeps the whole text too',
    edit['ok'] and saved_text(job['id']).endswith('Step 120: report.'),
    edit,
)

oversize = 'x' * (LIMIT + 1)
refused = ''
try:
    make_task(oversize)
except ValueError as exc:
    refused = str(exc)
check(
    'over the limit: create is refused, saying the length and the limit',
    str(LIMIT + 1) in refused and str(LIMIT) in refused,
    refused,
)
leftovers = [j for j in all_jobs() if j['text'] in (oversize[:2000], oversize)]
check('and nothing half-written is stored', not leftovers)

text_before = saved_text(job['id'])
edit = store.update(BRAIN, job['id'], text=oversize)
check(
    'over the limit: an edit is refused and the old text stays',
    not edit['ok'] and saved_text(job['id']) == text_before and str(LIMIT) in edit['error'],
    edit,
)

body = http.post(
    '/reminders',
    json={
        'brain': BRAIN,
        'text': oversize,
        'mode': 'task',
        'delay_min': 30,
        'allow_no_channel': True,
    },
).json()
check(
    'the route the naota_schedule tool uses answers with the reason',
    body.get('ok') is False and str(LIMIT) in body.get('error', ''),
    body,
)
check('exactly at the limit is fine', make_task('y' * LIMIT)['text'] == 'y' * LIMIT)

# Card blocks of pushed results: the run time travels with them for the folded card.
card = main.khoi_viec(
    {'kind': 'reminder', 'status': 'done', 'title': 'example.com', 'at': 1764662400}
)
check('the card block carries the run time', '"at": "1764662400"' in card, card)
check(
    'a block without a time stays as before',
    '"at"' not in main.khoi_viec({'kind': 'task', 'status': 'done'}),
)

if not failures:
    print('\nOK - test_schedule_text_whole: all pass')
else:
    print(f'\nFAIL - test_schedule_text_whole: {len(failures)}')
    raise SystemExit(1)
