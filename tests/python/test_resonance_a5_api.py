"""Resonance A5: the owner-facing API for the maker/reviewer team (design sections 4.2, 11, 12).

    python tests/run.py resonance_a5_api -v

Uses the REAL routes (`resonance_api.register`, `register_agents`, `register_a5`) mounted on a
private FastAPI app, with a real SQLite store and a fake engine; no real model call. Covered:
picking and clearing a reviewer by slug (stored by durable key), refusing an assistant that is
off or is itself, the `reviewer` field in the assistant list, the `team` block of the goal view,
and the owner's `team_detach` command.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-a5api-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import resonance_api as RAPI  # noqa: E402
import resonance_store as RS  # noqa: E402,F401
import _resonance_agent as RA  # noqa: E402
import _resonance_team as T  # noqa: E402

failed = []


def check(label, passed, detail=''):
    tail = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


# The default store name matters: the routes open RS.GoalStore() when they check "_store_exists".
team = T.Team(_STATE, 'resonance', pair=False)
RA.enable(team.store, team.brain, 'tat')
RA.disable(team.store, team.brain, 'tat')


def _metas(root):
    agent_files = sorted((Path(root) / 'agents').glob('*.md'))
    return [
        {'slug': path.stem, 'name': path.stem, 'provider': 'anthropic-cli'} for path in agent_files
    ]


def _file(root, slug):
    path = Path(root) / 'agents' / f'{slug}.md'
    return path if path.is_file() else None


deps = RAPI.ResonanceApiDeps(
    store=lambda: team.store,
    brain_key=lambda brain: team.brain,
    engine_factory=lambda spec, tag: (None, {}),
    session_store=lambda: None,
    agents_meta=_metas,
    agent_file=_file,
)
app = FastAPI()
for register in (RAPI.register, RAPI.register_agents, RAPI.register_a5):
    register(app, deps)
client = TestClient(app)
QUERY = {'brain': 'x'}


def row(slug):
    listing = client.get('/resonance/agents', params=QUERY).json()['agents']
    return next(entry for entry in listing if entry['slug'] == slug)


def pick_reviewer(reviewer_slug):
    return client.post(
        '/resonance/agents/reviewer',
        params=QUERY,
        json={'slug': T.MAKER, 'reviewer_slug': reviewer_slug},
    )


check('nothing picked yet: the assistant reviewer is None', row(T.MAKER)['reviewer'] is None)
# The fixed reviewer was removed. The route stays so an old dashboard gets a clear answer:
# picking someone is 410 and nothing is stored.
resp = pick_reviewer(T.REVIEWER)
check(
    'picking a reviewer is refused with 410 and no pair is created',
    resp.status_code == 410
    and resp.json().get('removed')
    and row(T.MAKER)['reviewer'] is None
    and team.store.team_pair(team.brain, team.maker['agent_key']) is None,
    resp.text,
)
resp = pick_reviewer('')
check(
    'clearing the pick succeeds and does nothing',
    resp.status_code == 200 and resp.json().get('removed'),
    resp.text,
)

# An OLD goal that already has a team (built straight in the store the old way): the card still
# shows the team, the call counts and the rounds so the review history is kept.
team.store.team_pair_set(team.owner, team.maker['agent_key'], team.reviewer['agent_key'])
goal = team.create()
team.wake(goal)
view = client.get(f'/goals/{goal.id}', params=QUERY).json()['goal']
team_block = view.get('team') or {}
check(
    'the goal view has a team block: both roles by current slug, calls per role, rounds, review pending',
    team_block.get('maker', {}).get('slug') == T.MAKER
    and team_block.get('reviewer', {}).get('slug') == T.REVIEWER
    and team_block.get('calls')
    == {'maker': {'cap': 4, 'used': 1}, 'reviewer': {'cap': 4, 'used': 0}}
    and team_block.get('max_rounds') == 2
    and view.get('block_reason') == 'review_pending',
    team_block,
)
check(
    'the goal view carries no tags',
    'tags' not in team_block and 'tag' not in str(team_block.get('reviewer')),
)


def detach():
    return client.post(f'/goals/{goal.id}/commands', params=QUERY, json={'command': 'team_detach'})


resp = detach()
check(
    "the owner's team_detach splits the team and the goal view says detached",
    resp.status_code == 200
    and resp.json().get('status') == 'team_detached'
    and resp.json()['goal']['team']['status'] == 'detached',
    resp.text,
)
resp = detach()
check(
    'detaching again does nothing and answers no_team',
    resp.status_code == 200 and resp.json().get('status') == 'no_team',
    resp.text,
)

if failed:
    print(f'\n{len(failed)} FAIL:', failed)
    raise SystemExit(1)
print('\nOK')
