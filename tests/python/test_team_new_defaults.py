"""Teams created from 2026-11-12 on put no limit on the replies or steps of a single job.

    python tests/run.py team_new_defaults

Why: a customer wrote "tốn token xíu cũng ok, mục tiêu đã ghép team là phải giải quyết được
việc". Jobs used to halt at 12 replies or 8 steps until the owner pressed "Cho thêm lượt". The
owner chose to drop both limits for new teams while older teams keep theirs. Since 17/11/2026 no
team has a daily reply limit at all.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-team-new-defaults-'))

from fastapi.testclient import TestClient  # noqa: E402
import main as M  # noqa: E402
import team_api  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  [{str(extra)[:500]}]' if not cond and extra != '' else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


brain = Path(tempfile.mkdtemp(prefix='naota-brain-team-new-defaults-')).resolve()
(brain / 'agents').mkdir()
(brain / 'agents' / 'lan.md').write_text(
    '---\nname: Lan\nrole: Thành viên\n---\nBạn là Lan.\n', encoding='utf-8'
)
M._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
client = TestClient(M.app, base_url='http://127.0.0.1:8080')
BRAIN_QUERY = f'?brain={brain}'
team_db = M._TEAM_API.teams()
CREATE_BODY = {'name': 'Team mới', 'members': ['lan'], 'leader_slug': 'lan', 'client_req_id': 'n1'}


def create_team():
    return client.post(f'/teams{BRAIN_QUERY}', json=CREATE_BODY)


def caps_events(team_id):
    return [event for event in team_db.events(team_id) if event['kind'] == 'caps_set']


# A team created through the route.
response = create_team()
new_team = response.json()['team']
team_id = new_team['team_id']
caps = new_team['caps']
check(
    'a team made through the route has no cap on replies and steps of one job',
    response.status_code == 200 and caps['task_turns'] is None and caps['task_steps'] is None,
    caps,
)
check(
    'no daily cap, and the other limits are the defaults',
    caps['daily_turns'] is None
    and team_store.DEFAULT_CAPS['daily_turns'] is None
    and caps['help_depth'] == 2
    and caps['no_progress'] == 2,
    caps,
)
check(
    'the answer of the create call already carries them',
    team_api.NEW_TEAM_UNCAPPED == ('task_turns', 'task_steps'),
)
events = caps_events(team_id)
check(
    "it is written as the host's doing, not as a choice the owner made",
    len(events) == 1 and events[0]['by'] == 'host',
    events,
)
owner_set = team_db.owner_caps_after(team_id, 0)
check('so it does not count as an owner-set limit', owner_set == set(), owner_set)

repeat = create_team()
check(
    'the same create request again changes nothing',
    repeat.json().get('duplicate') is True and len(caps_events(team_id)) == 1,
)

changed = client.post(f'/teams/{team_id}/caps{BRAIN_QUERY}', json={'caps': {'task_turns': 20}})
check(
    'the owner can still put a number back',
    changed.status_code == 200
    and changed.json()['team']['caps']['task_turns'] == 20
    and changed.json()['team']['caps']['task_steps'] is None,
    changed.text[:300],
)

# A team that already existed (older, or written straight to the store) keeps the old numbers.
old_session = M.get_store().create_session(brain=str(brain), channel='team:tm_old', title='Cũ')
old_caps = team_db.create_team(str(brain), 'Team cũ', '', old_session, team_id='tm_old')['caps']
check(
    'a team made before keeps 12 replies and 8 steps per job',
    old_caps['task_turns'] == 12 and old_caps['task_steps'] == 8,
    old_caps,
)
check('a team made before has no daily cap either', old_caps['daily_turns'] is None, old_caps)

print('')
if failures:
    print(f'RED: {len(failures)}')
    sys.exit(1)
print('All green.')
