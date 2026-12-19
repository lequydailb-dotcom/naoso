"""Approvals, work mode and the department mandate, driven through the real app's Team routes.

    python tests/python/test_team_routes_0207_0208.py

Team turns run on a fake engine wired the same way as in test_team_api.py; the stores are real
and live in a throwaway state folder.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-routes-')
os.environ.setdefault('NAOTA_NO_REAL_TEAM_ENGINE', '1')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-team-routes-brain-'))
(BRAIN / 'agents').mkdir()
for agent_slug, agent_name in (('lan', 'Lan'), ('minh', 'Minh')):
    (BRAIN / 'agents' / f'{agent_slug}.md').write_text(
        f'---\nname: {agent_name}\nrole: Thành viên\n---\nBạn là {agent_name}.\n',
        encoding='utf-8',
        newline='\n',
    )
(BRAIN / 'bao-cao').mkdir()
(BRAIN / 'bao-cao' / 'a.md').write_text('1', encoding='utf-8')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


async def ignore_event(ev):
    pass


background = []
scripted_replies = {}
team_api = main._TEAM_API
main._CHAT_RUNTIME.publish = ignore_event
team_api.deps.spawn = background.append
team_api.deps.notify = lambda sid, text: None


def fake_engine_for(team, agent_key, role):
    async def reply(request):
        pending = scripted_replies.get((agent_key, role)) or []
        text = pending.pop(0) if pending else f'{agent_key} {role} xong'
        return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

    return 'fake', 'fake-model', reply


team_api.deps.engine_for = fake_engine_for


def run_queued_work():
    """One dispatch, then every coroutine it spawned, then wait for the jobs to settle."""

    async def drain():
        await team_api.runner().dispatch_once(wait=True)
        while background:
            spawned = background.pop(0)
            if asyncio.iscoroutine(spawned):
                await spawned
        await team_api.runner().wait_jobs()

    asyncio.run(drain())


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
BRAIN_QUERY = f'?brain={BRAIN}'


def team_url(path=''):
    return f'/teams/{team_id}{path}{BRAIN_QUERY}'


created = client.post(
    f'/teams{BRAIN_QUERY}',
    json={'name': 'Phòng nội dung', 'members': ['lan', 'minh'], 'leader_slug': 'lan'},
)
check('team created', created.status_code == 200, created.text)
team = created.json()['team']
team_id = team['team_id']
check(
    'a new team is gated by default and says so in its view',
    team.get('work_mode') == 'gated',
    team.get('work_mode'),
)

# Approvals through the routes.
lan_key = next(member['agent_key'] for member in team['members'] if member['slug'] == 'lan')
scripted_replies[(lan_key, 'plan')] = [
    '@Chủ nhóm anh duyệt phương án chạy quảng cáo này nhé?',
    'Đã chạy theo phương án được duyệt.',
]
submitted = client.post(
    team_url('/messages'),
    json={'text': 'Lên phương án quảng cáo', 'as_job': True, 'client_msg_id': 'j1'},
)
check('job submitted', submitted.status_code == 200, submitted.text)
run_queued_work()
pending = client.get(team_url('/approvals')).json()['approvals']
check(
    'GET approvals lists the pending request (no internal fingerprints)',
    len(pending) == 1 and pending[0]['status'] == 'pending' and 'fingerprints' not in pending[0],
    pending,
)
approval_id = pending[0]['approval_id']


def decide(body, approval=None):
    return client.post(team_url(f'/approvals/{approval or approval_id}/decide'), json=body)


answer = decide({'decision': 'approve'})
check('decide without a click key is refused', answer.status_code == 400, answer.text)
answer = decide({'decision': 'reject', 'decision_key': 'k0'})
check('reject without a reason is refused', answer.status_code == 400, answer.text)
answer = decide({'decision': 'approve', 'decision_key': 'k1', 'expected_rev': 9})
check('a stale revision is refused (409)', answer.status_code == 409, answer.text)
approve_body = {'decision': 'approve', 'decision_key': 'k2', 'expected_rev': 1}
answer = decide(approve_body)
check(
    'approve with key and revision',
    answer.status_code == 200 and answer.json()['status'] == 'approved',
    answer.text,
)
replayed = decide(approve_body)
check(
    'same click key replays',
    replayed.status_code == 200 and replayed.json()['replay'] is True,
    replayed.text,
)
late = decide({'decision': 'reject', 'note': 'x', 'decision_key': 'k3'})
check(
    'another key after the decision: already decided (409)',
    late.status_code == 409 and late.json().get('error') and 'already_decided' in str(late.json()),
    late.text,
)
run_queued_work()
queue = client.get(team_url('/queue')).json()
check(
    'the approved job finished',
    any('Lên phương án' in (job.get('title') or '') for job in queue.get('finished', [])),
    queue,
)
answer = decide({'decision': 'approve', 'decision_key': 'k9'}, approval='ap_nope')
check('unknown request: 404', answer.status_code == 404, answer.text)

# Work mode.
answer = client.post(team_url('/work_mode'), json={'mode': 'everything'})
check('bad work mode refused', answer.status_code == 400)
answer = client.post(team_url('/work_mode'), json={'mode': 'full'})
check(
    'work mode full saved',
    answer.status_code == 200 and client.get(team_url()).json()['team']['work_mode'] == 'full',
    answer.text,
)
client.post(team_url('/work_mode'), json={'mode': 'gated'})

# The department mandate.
check('no mandate by default', client.get(team_url('/mandate')).json()['mandate'] is None)
answer = client.put(team_url('/mandate'), json={'outcome': '', 'sources': ['folder:bao-cao']})
check(
    'invalid mandate refused with the reason',
    answer.status_code == 400 and 'outcome' in answer.json()['error'],
    answer.text,
)
mandate_body = {
    'outcome': 'Báo cáo đúng hạn',
    'sources': ['folder:bao-cao', 'mcp:khong-co'],
    'cadence_min': 5,
    'autonomy': {'propose': ['file_changed']},
}
answer = client.put(team_url('/mandate'), json=mandate_body)
check(
    'mandate saved off, version 1',
    answer.status_code == 200
    and answer.json()['mandate']['status'] == 'off'
    and answer.json()['mandate']['version'] == 1,
    answer.text,
)


def set_mandate_status(status):
    return client.post(team_url('/mandate/status'), json={'status': status})


answer = set_mandate_status('active')
check(
    'mandate switched on',
    answer.status_code == 200 and answer.json()['mandate']['status'] == 'active',
    answer.text,
)
engine = team_api.mandate_engine()
check('the server observes mandates (host deps wired)', engine is not None)
engine.tick()
by_source = {row['source']: row for row in client.get(team_url('/mandate')).json()['sources']}
check(
    'the missing connection is shown as missing',
    by_source['mcp:khong-co']['state'] == 'missing'
    and by_source['folder:bao-cao']['state'] == 'ok',
    by_source,
)
team_view = client.get(team_url()).json()['team']
check(
    'team view carries the mandate summary',
    team_view['mandate']['outcome'] == 'Báo cáo đúng hạn' and team_view['mandate']['sources_state'],
    team_view.get('mandate'),
)
(BRAIN / 'bao-cao' / 'b.md').write_text('2', encoding='utf-8')
team_api.mandates().mark_observed(team_id, 0)
actions = engine.tick()
check(
    'a folder change becomes a proposal',
    actions and actions[0]['decision'] == 'propose',
    actions,
)
opportunity_id = actions[0]['opp_id']
answer = client.post(
    team_url(f'/mandate/opportunities/{opportunity_id}/decide'), json={'decision': 'accept'}
)
check(
    'owner accepts the proposal: a job opens',
    answer.status_code == 200
    and answer.json()['opportunity']['status'] == 'enqueued'
    and answer.json()['opportunity']['task_id'],
    answer.text,
)
run_queued_work()
trace = client.get(team_url(f'/mandate/trace/{opportunity_id}')).json()['trace']
check(
    'trace through the route: mandate -> observation -> opportunity -> job',
    trace['mandate']['version'] == 1
    and trace['observation']
    and trace['job']
    and trace['job']['status'] == 'done',
    trace,
)
answer = set_mandate_status('revoked')
check(
    'mandate revoked',
    answer.status_code == 200 and answer.json()['mandate']['status'] == 'revoked',
    answer.text,
)
answer = set_mandate_status('active')
check('a revoked mandate cannot be switched back on', answer.status_code == 409, answer.text)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    raise SystemExit(1)
print('ALL OK')
