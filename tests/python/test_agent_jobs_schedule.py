"""Scheduled work that runs under an assistant's name appears in that assistant's Jobs tab.

    python tests/run.py agent_jobs_schedule

The bug: an hourly job ("example.com - Viết và đăng bài ngày", 04:00-16:00) showed on the Tasks
page as the website assistant, badge and "Đang chạy" included, yet the assistant's own "Công việc"
tab only listed finished self-runs, because it never looked at reminders or loops. The tab now has
a "Việc định kỳ" source built from the same entries the Tasks page shows, matched on the same
`agent` slug.

Exercised through main's real route, the real reminder store and real loop files. No model call.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-jobs-sched-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-agent-jobs-sched-brain-')).resolve()
AGENTS = {'khoi': 'Khôi - Quản gia website', 'lan': 'Lan'}
(BRAIN_DIR / 'agents').mkdir()
for agent_slug, display_name in AGENTS.items():
    (BRAIN_DIR / 'agents' / f'{agent_slug}.md').write_text(
        f'---\nname: {display_name}\nrole: Thành viên\n---\nBạn là {display_name}.\n',
        encoding='utf-8',
        newline='\n',
    )

import main  # noqa: E402
import agent_jobs  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:600]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
brain = str(BRAIN_DIR)
reminders = main.reminders_feature


def jobs_tab(slug, **params):
    return client.get(f'/agents/{slug}/jobs', params=dict(params, brain=brain)).json()


def find_job(tab, job_id):
    for job in tab.get('jobs', []):
        if job['id'] == job_id:
            return job
    return None


def job_ids(tab):
    return [job['id'] for job in tab.get('jobs', [])]


def next_run(card):
    return card.get('next') or {}


def card_dots():
    return client.get('/agents/jobs/counts', params={'brain': brain}).json()['counts']


def add_reminder(text, agent, **options):
    """Create a task reminder run as `agent` and return its id."""
    created = reminders._create(
        brain, text, mode='task', allow_no_channel=True, agent=agent, **options
    )
    if isinstance(created, dict) and 'reminder' in created:
        created = created.get('reminder')
    return created['id']


HOURLY_LABEL = 'example.com - Viết và đăng bài ngày'
hourly_id = add_reminder(
    'Viết và đăng một bài lên example.com', 'khoi', cron='0 4-16 * * *', label=HOURLY_LABEL
)
naota_id = add_reminder('Tóm tắt hộp thư', '', cron='30 7 * * *')
lan_once_id = add_reminder('Gọi lại cho chị Hoa', 'lan', delay_min=90)

LOOP_SLUG = 'kiem-tra-sitemap'
LOOP_FILE = (
    '---\nname: Kiểm tra sitemap\nenabled: false\nmode: full\ninterval_min: 120\nagent: khoi\n'
    '---\n\nXem sitemap.\n'
)
loops_dir = BRAIN_DIR / 'Naota' / 'loops'
loops_dir.mkdir(parents=True)
(loops_dir / f'{LOOP_SLUG}.md').write_text(LOOP_FILE, encoding='utf-8', newline='\n')
HOURLY_REF = f'reminder:{hourly_id}'
LOOP_REF = f'loop:{LOOP_SLUG}'

# --- 1. The website assistant's tab: its reminder and its loop, under their own source ---
khoi_tab = jobs_tab('khoi')
check('the route answers', khoi_tab.get('ok') is True, khoi_tab)
hourly_card = find_job(khoi_tab, HOURLY_REF)
check(
    'the recurring job of the website assistant is in its tab',
    hourly_card is not None,
    job_ids(khoi_tab),
)
hourly_card = hourly_card or {}
check(
    'under the Scheduled source, waiting for its time, never Done',
    hourly_card.get('source') == 'schedule'
    and hourly_card.get('bucket') == 'waiting'
    and hourly_card.get('kind') == 'schedule',
    hourly_card,
)
check('titled with its label', hourly_card.get('title') == HOURLY_LABEL, hourly_card)
upcoming = next_run(hourly_card)
check(
    'says when it runs next',
    upcoming.get('code') == 'sched_next' and float(upcoming.get('at') or 0) > 0,
    hourly_card.get('next'),
)
check(
    "says how it repeats, in the Tasks page's words",
    bool((hourly_card.get('repeat') or {}).get('text')),
    hourly_card.get('repeat'),
)
check(
    'Open leads to the Tasks page; no fake cancel or Done button',
    hourly_card.get('open') == {'kind': 'tasks'} and hourly_card.get('cancel') is None,
    hourly_card,
)
loop_card = find_job(khoi_tab, LOOP_REF) or {}
check(
    'a loop running as the assistant is there too, switched off',
    loop_card.get('source') == 'schedule'
    and loop_card.get('bucket') == 'waiting'
    and next_run(loop_card).get('code') == 'loop_off'
    and loop_card.get('repeat') == {'every_min': 120},
    loop_card,
)
check(
    'the source has its own count',
    khoi_tab['source_counts'].get('schedule') == 2,
    khoi_tab['source_counts'],
)
filtered_sources = {job['source'] for job in jobs_tab('khoi', source='schedule')['jobs']}
check('filtering by the source keeps only them', filtered_sources == {'schedule'})

# --- 2. Each assistant sees only its own; Naota's own jobs belong to no tab ---
lan_tab = jobs_tab('lan')
lan_once_ref = f'reminder:{lan_once_id}'
check(
    'another assistant sees only its own reminder',
    job_ids(lan_tab) == [lan_once_ref],
    lan_tab['jobs'],
)
check(
    'a one-off reminder has no repeat line', find_job(lan_tab, lan_once_ref).get('repeat') is None
)
naota_ref = f'reminder:{naota_id}'
check(
    "a reminder running as Naota shows in no assistant's tab",
    not find_job(khoi_tab, naota_ref) and not find_job(lan_tab, naota_ref),
)

# --- 3. A running job is In progress and lights the card's dot; merely waiting does not ---
dots = card_dots()
check('a job waiting for its time puts no dot on the card', 'khoi' not in dots, dots)
reminders._dang_chay.add(hourly_id)
try:
    hourly_card = find_job(jobs_tab('khoi'), HOURLY_REF) or {}
    check(
        'while it runs it is In progress',
        hourly_card.get('bucket') == 'running' and hourly_card.get('next') is None,
        hourly_card,
    )
    dots = card_dots()
    check('and the card shows it working', (dots.get('khoi') or {}).get('running') == 1, dots)
finally:
    reminders._dang_chay.discard(hourly_id)

# --- 4. Paused, and a loop that switched itself off after errors ---
reminders.pause(brain, hourly_id, True)
hourly_card = find_job(jobs_tab('khoi'), HOURLY_REF) or {}
check(
    'a paused reminder says so',
    next_run(hourly_card).get('code') == 'sched_paused',
    hourly_card,
)
reminders.pause(brain, hourly_id, False)
loops = main.loop_feature
loops.toggle(brain, LOOP_SLUG)
loops._update_state(brain, LOOP_SLUG, auto_paused_reason='3 lần lỗi liên tiếp')
loop_card = find_job(jobs_tab('khoi'), LOOP_REF) or {}
check(
    'a loop that stopped itself after errors needs you, with why',
    loop_card.get('bucket') == 'needs_you'
    and next_run(loop_card).get('code') == 'loop_paused'
    and '3 lần lỗi' in loop_card.get('last_error', ''),
    loop_card,
)


# --- 5. agent_jobs.collect directly: a broken store is named, other sources go on ---
def unreadable_schedules():
    raise OSError('reminders.json unreadable')


collected = agent_jobs.collect('', 'khoi', brain, schedules=unreadable_schedules)
schedule_errors = [
    err
    for err in collected['errors']
    if err['source'] == 'schedule' and 'unreadable' in err['error']
]
check(
    'a store that cannot be read is reported under its source',
    schedule_errors,
    collected['errors'],
)
timed_out_reminder = {
    'id': 'r1',
    'agent': 'khoi',
    'status': 'pending',
    'text': 'x',
    'error': 'Timeout',
}
collected = agent_jobs.collect(
    '', 'khoi', brain, schedules={'reminders': [timed_out_reminder], 'loops': []}
)
first_job = collected['jobs'][0]
check(
    'a last run that failed is said on the card, the job still waits for its next run',
    first_job['bucket'] == 'waiting'
    and first_job['last_error'] == 'Timeout'
    and not first_job['failed'],
    collected['jobs'],
)

if fails:
    print(f'\nFAIL - test_agent_jobs_schedule: {len(fails)}')
    raise SystemExit(1)
print('\nOK - test_agent_jobs_schedule: all pass')
