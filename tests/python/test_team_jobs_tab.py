"""What the team queue endpoint returns for the redesigned Jobs tab (owner request, 16/11/2026).

    python tests/python/test_team_jobs_tab.py

The owner asked: "anh cần biết các agent đang có những nhiệm vụ gì", "có cả phân trang những
việc đã hoàn thành nếu nhiều quá", "kể cả lưu trữ về sau rất nhiều việc lưu trữ thì cũng có phân
trang". So a job that is running or waiting on the owner lists its steps (member, kind, status,
short brief), a finished job's steps carry their brief as well, the archive is a light list no
longer capped at 30, and a job's full report is fetched only when it is opened. Runs against the
real host; no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-jobs-tab-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-team-jobs-tab-brain-')).resolve()
(BRAIN / 'agents').mkdir()
for agent_slug, agent_name in (('lan', 'Lan'), ('minh', 'Minh')):
    (BRAIN / 'agents' / f'{agent_slug}.md').write_text(
        f'---\nname: {agent_name}\nrole: Thành viên\n---\nBạn là {agent_name}.\n',
        encoding='utf-8',
        newline='\n',
    )

import main  # noqa: E402
import team_api  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


main._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}
BRAIN_PARAM = {'brain': str(BRAIN)}
kanban = main.tasks_feature.store
team_db = main._TEAM_API.teams()

created = client.post(
    '/teams',
    params=BRAIN_PARAM,
    headers=SAME_ORIGIN,
    json={'name': 'Web', 'members': ['lan', 'minh'], 'leader_slug': 'lan'},
).json()['team']
team_id = created['team_id']
key_of = {member['slug']: member['agent_key'] for member in created['members']}


def post_job(text, number):
    """Hand Minh a job through the chat endpoint and return its task id."""
    body = {
        'text': text,
        'mentions': [key_of['minh']],
        'as_job': True,
        'client_msg_id': f'job-{number}',
    }
    reply = client.post(
        f'/teams/{team_id}/messages', params=BRAIN_PARAM, headers=SAME_ORIGIN, json=body
    )
    return reply.json()['task_id']


def add_step(task, kind, member, brief):
    team_db.add_step(task, team_id, kind, key_of[member], 1, brief, [])


def fetch_queue():
    return client.get(f'/teams/{team_id}/queue', params=BRAIN_PARAM).json()


# A running job shows its steps.
main_job = post_job('Làm trang bán hàng', 0)
claimed = kanban.claim_team_next(team_id, 'w1')
check('the job is running', claimed and claimed['id'] == main_job, claimed)
add_step(main_job, 'plan', 'lan', 'Chia việc cho Minh')
add_step(main_job, 'work', 'minh', 'Viết   phần mở đầu\ncho trang bán hàng. ' + 'Rất dài. ' * 60)
running = [job for job in fetch_queue()['running'] if job['id'] == main_job]
steps = running[0].get('steps') if running else None
check(
    'a running job lists its steps in order: who, kind, status, brief',
    steps is not None
    and [(s['agent_key'], s['kind']) for s in steps]
    == [(key_of['lan'], 'plan'), (key_of['minh'], 'work')]
    and all(set(s) == {'agent_key', 'kind', 'status', 'brief'} for s in steps)
    and steps[0]['brief'] == 'Chia việc cho Minh',
    steps,
)
check(
    'a long brief is cut to a couple of lines and its whitespace is folded',
    steps
    and len(steps[1]['brief']) == team_api.STEP_BRIEF_MAX
    and steps[1]['brief'].startswith('Viết phần mở đầu cho trang'),
    steps and steps[1]['brief'][:80],
)

# A finished job keeps its report, and each step its brief.
kanban.team_finish(main_job, 'Đã làm xong trang, link: https://example.test')
finished = [job for job in fetch_queue()['finished'] if job['task_id'] == main_job]
check(
    'a finished job keeps its result and its steps now say what each member was asked to do',
    finished
    and 'example.test' in finished[0]['result']
    and [s['brief'] for s in finished[0]['steps']][0] == 'Chia việc cho Minh'
    and finished[0].get('created_at')
    and finished[0].get('updated_at'),
    finished,
)

# The archive: past the old 30, light rows, the report loaded on demand.
all_jobs = [main_job]
for number in range(1, 36):
    job = post_job(f'Việc số {number}', number)
    kanban.claim_team_next(team_id, 'w1')
    if number == 1:
        add_step(job, 'work', 'minh', 'Làm việc số 1')
        add_step(job, 'synthesize', 'lan', 'Gom kết quả')
        add_step(job, 'work', 'minh', 'Làm thêm')
        job_with_steps = job
    kanban.team_finish(job, f'Kết quả {number}')
    all_jobs.append(job)
shown = fetch_queue()['finished']
check(
    'the Finished list still shows the newest jobs only',
    len(shown) == team_api.FINISHED_SHOWN,
    len(shown),
)
marked = client.post(
    '/jobs/marks',
    headers=SAME_ORIGIN,
    json={'brain': str(BRAIN), 'ids': [f'team:{job}' for job in all_jobs], 'state': 'archived'},
)
listing = fetch_queue()
archived = listing['archived']
check(
    'every archived job is listed, past the old ceiling of 30',
    marked.status_code == 200 and len(archived) == 36 and not listing['finished'],
    (marked.status_code, len(archived), len(listing['finished'])),
)
check(
    'an archived row is light: no result, no steps, but who worked on it',
    all(
        'result' not in row and 'steps' not in row and isinstance(row.get('agents'), list)
        for row in archived
    )
    and [row['agents'] for row in archived if row['task_id'] == job_with_steps]
    == [[key_of['minh'], key_of['lan']]],
    [row for row in archived if row['task_id'] == job_with_steps],
)
report = client.get(f'/teams/{team_id}/tasks/{job_with_steps}', params=BRAIN_PARAM).json()
check(
    'opening an archived job reads its report: the result and every step with its brief',
    report.get('ok')
    and report['task']['result'] == 'Kết quả 1'
    and [s['brief'] for s in report['steps']] == ['Làm việc số 1', 'Gom kết quả', 'Làm thêm'],
    report,
)
check('step_agents of no jobs is empty', team_db.step_agents([]) == {})

if failures:
    print('\nFAILED ' + str(len(failures)))
    raise SystemExit(1)
print('\nALL OK')
