"""A Team's department mandate, and spotting opportunities in the sources it was granted.

    python tests/python/test_team_mandate_0208.py

Exercises team_mandate.py. The engines are fakes and the clock is a fake that can walk forward
several days; the SQLite stores and the folders are real, inside a temporary directory. Sources
that would need the host (Kanban, connections, shell commands) are faked with the same shapes as
main._MandateDeps.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-mandate-')
STATE_DIR = Path(os.environ['NAOTA_STATE_DIR'])

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_mandate as TM  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_minh': ('minh', 'Minh')}
DAY = 86400.0
HOUR = 3600
# 09:00 UTC on a fixed day: far enough from midnight that the local date never flips mid-test.
START = 2_000_000_000.0 - (2_000_000_000 % 86400) + 9 * HOUR

BASE = {
    'outcome': 'Báo cáo tuần luôn đúng và kịp',
    'metrics': ['báo cáo có trước thứ Hai'],
    'sources': ['folder:bao-cao'],
    'scope': 'Chỉ thư mục bao-cao',
    'cadence_min': 60,
    'budget': {'observe_per_day': 100, 'jobs_per_day': 3},
    'autonomy': {'act': ['file_changed']},
}


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeHost:
    """Stands in for main._MandateDeps: Kanban failures, connection state, commands, job opening."""

    def __init__(self, brain, clock, kanban):
        self.brain = brain
        self.clock = clock
        self.store = kanban
        self.failures = []
        self.conns = {}
        self.tests = {}
        self.opened = []
        self.boom = False

    def brain_root(self, team):
        return self.brain

    def kanban_failures(self, brain, since):
        return [failure for failure in self.failures if failure['at'] >= since]

    def mcp_status(self, cid):
        return self.conns.get(cid, {'known': False})

    def run_test(self, cmd, cwd):
        return self.tests.get(cmd, {'ran': False, 'error': 'không chạy được'})

    def open_job(self, team, title, intent, source_ref, blocked_kind=''):
        if self.boom:
            raise RuntimeError('database is locked')
        task_id, created = self.store.enqueue_team(
            team['brain_id'],
            team['team_id'],
            title,
            intent,
            source_ref=source_ref,
            chat_id=f"team:{team['team_id']}",
            created_by='mandate',
            blocked_kind=blocked_kind,
        )
        self.opened.append((task_id, title, intent, source_ref))
        return task_id, created


def fake_engine_for(team, key, role):
    async def reply(request):
        return {'text': f'{key} {role}: đã xử lý xong', 'tokens_in': 1, 'tokens_out': 1}

    return 'fake', 'fake', reply


def member_info(brain, key):
    slug, name = MEMBERS[key]
    return {'slug': slug, 'name': name, 'system': ''}


world_numbers = itertools.count(1)


def new_world(label):
    """A team with Lan as leader and Minh, its brain holding bao-cao/tuan-1.md, and the engine."""
    folder = STATE_DIR / f'{next(world_numbers):02d}-{label}'
    brain = folder / 'brain'
    (brain / 'bao-cao').mkdir(parents=True)
    (brain / 'bao-cao' / 'tuan-1.md').write_text('doanh thu 10', encoding='utf-8')
    clock = FakeClock(START)
    w = SimpleNamespace(
        brain=brain,
        clock=clock,
        chats=sessions.SessionStore(db_path=folder / 's.db'),
        tasks=task_store.TaskStore(folder / 'kanban.sqlite3'),
        teams=team_store.TeamStore(folder / 'team.sqlite3'),
    )
    w.runner = TR.TeamRunner(
        teams=w.teams,
        tasks=w.tasks,
        sessions=w.chats,
        engine_for=fake_engine_for,
        agent_info=member_info,
        clock=clock,
    )
    team_id = team_store.new_team_id()
    session_id = w.chats.create_session(brain=str(brain), channel=f'team:{team_id}')
    w.teams.create_team(str(brain), label, '', session_id, team_id=team_id)
    for key, (slug, _) in MEMBERS.items():
        w.teams.add_member(team_id, key, slug)
    w.teams.set_leader(team_id, 'ag_lan')
    w.host = FakeHost(brain, clock, w.tasks)
    w.mandates = TM.MandateStore(folder / 'team.sqlite3', clock=clock)
    w.engine = TM.MandateEngine(w.mandates, w.runner, w.host)
    w.team = w.teams.get(team_id)
    w.team_id = team_id
    return w


def active_world(label, **changes):
    """A world whose team already holds an active mandate built from BASE plus `changes`."""
    w = new_world(label)
    w.mandates.put(w.team_id, dict(BASE, **changes), status='active')
    return w


def write_at_clock(w, rel, text):
    """Write a file (under bao-cao/ unless `rel` names a folder) stamped with the fake time."""
    path = w.brain / rel if '/' in rel else w.brain / 'bao-cao' / rel
    path.write_text(text, encoding='utf-8')
    os.utime(path, (w.clock(), w.clock()))


def later_change(w, rel, text, wait=HOUR):
    w.clock.advance(wait)
    write_at_clock(w, rel, text)


def opp(w, opp_id):
    return w.mandates.opportunity(opp_id)


def job_status(w, task_id):
    return w.tasks.get_task(task_id)['status']


def dispatch(w):
    asyncio.run(w.runner.dispatch_once())


def refused_put(w, mandate):
    try:
        w.mandates.put(w.team_id, mandate)
        return None
    except TM.MandateError as error:
        return str(error)


# 1. Off by default, owner-only, validated.
w = new_world('off')
check('no mandate: nothing observed', w.engine.tick() == [] and w.mandates.get(w.team_id) is None)
for mandate, expected in (
    ({}, 'outcome'),
    (dict(BASE, sources=[]), 'nguồn'),
    (dict(BASE, sources=['folder:../x']), 'nguồn'),
    (dict(BASE, sources=['http://x']), 'nguồn'),
):
    message = refused_put(w, mandate)
    check(f'invalid mandate refused ({expected})', message and expected in message, message)
saved = w.mandates.put(w.team_id, BASE)
check(
    'a new mandate starts off (an existing team is never switched on by itself)',
    saved['status'] == 'off' and saved['version'] == 1,
)
check(
    'off: still nothing observed',
    w.engine.tick() == [] and w.mandates.observations(w.team_id) == [],
)

# 2. Folder source: the baseline, then change -> opportunity -> traced job; dedupe and cooldown.
w.mandates.set_status(w.team_id, 'active')
check(
    'first observation is the baseline, no opportunity',
    w.engine.tick() == [] and len(w.mandates.observations(w.team_id)) == 1,
)
later_change(w, 'tuan-2.md', 'doanh thu 12')
actions = w.engine.tick()
check(
    'a changed folder becomes one enqueue opportunity',
    len(actions) == 1
    and actions[0]['decision'] == 'enqueue'
    and actions[0]['kind'] == 'file_changed',
    actions,
)
found = opp(w, actions[0]['opp_id'])
check(
    'the opportunity carries source, ref, data version, reason tied to the outcome, benefit, evidence',
    found['source'] == 'folder'
    and found['ref'] == 'bao-cao'
    and found['version_key']
    and 'Báo cáo tuần' in found['reason']
    and found['benefit']
    and any('tuan-2.md' in item for item in found['evidence']),
    found,
)
check(
    'the job was opened with the trace in its source ref and intent',
    w.host.opened
    and w.host.opened[0][3] == f"mandate:{found['opp_id']}"
    and found['opp_id'] in w.host.opened[0][2]
    and 'mục tiêu v1' in w.host.opened[0][2],
    w.host.opened,
)
job = found['task_id']
dispatch(w)
check(
    'the mandate job runs like any team job and finishes',
    job_status(w, job) == 'done',
    job_status(w, job),
)
w.clock.advance(HOUR)
check('same data again: no new opportunity', w.engine.tick() == [])
write_at_clock(w, 'tuan-2.md', 'doanh thu 13')
w.clock.advance(30 * 60)  # the cadence is 60 minutes, so this tick is early
check('cadence: not observed before it is due', w.engine.tick() == [])
w.clock.advance(31 * 60)
actions = w.engine.tick()
check('after the cadence a new data version is a new opportunity', len(actions) == 1, actions)
write_at_clock(w, 'tuan-3.md', 'x')
# The owner shortens the cadence: that is a new version and keeps the status.
w.mandates.put(w.team_id, dict(BASE, cadence_min=5))
w.clock.advance(6 * 60)
check(
    'cooldown: another change of the same source within the cooldown opens nothing',
    w.engine.tick() == [],
)
current = w.mandates.get(w.team_id)
check(
    'an edit is a new version with history',
    current['version'] == 2
    and len(w.mandates.versions(w.team_id)) == 2
    and current['status'] == 'active',
)

# 3. A source that is missing is reported, never made up.
w = active_world('missing', sources=['folder:khong-co', 'mcp:conn_x', 'test:pytest -q', 'kanban'])
actions = w.engine.tick()
by_source = {row['source']: row for row in TM.sources_view(w.mandates, w.mandates.get(w.team_id))}
check(
    'missing folder, unknown connection and a command that cannot run: no opportunity',
    actions == [],
    actions,
)
check(
    'each missing source is shown with what is missing',
    by_source['folder:khong-co']['state'] == 'missing'
    and 'khong-co' in by_source['folder:khong-co']['missing']
    and by_source['mcp:conn_x']['state'] == 'missing'
    and by_source['test:pytest -q']['state'] == 'missing'
    and by_source['kanban']['state'] == 'ok',
    by_source,
)

# 4. The other sources: a failing test, a failed Kanban job, a connection that went down.
w = active_world(
    'sources',
    sources=['test:pytest -q', 'kanban', 'mcp:pos'],
    autonomy={'propose': ['test_failing', 'job_failed', 'connection_down']},
)
w.host.tests['pytest -q'] = {'ran': True, 'exit': 0, 'output': '3 passed'}
w.host.conns['pos'] = {'known': True, 'ok': True, 'label': 'POS'}
check('all green: nothing', w.engine.tick() == [])
w.clock.advance(HOUR)
w.host.tests['pytest -q'] = {'ran': True, 'exit': 1, 'output': '1 failed'}
w.host.failures.append({'ref': 't_77', 'title': 'Đồng bộ đơn', 'error': 'timeout', 'at': w.clock()})
w.host.conns['pos'] = {'known': True, 'ok': False, 'label': 'POS', 'error': '401'}
actions = w.engine.tick()
check(
    'test failing, Kanban failure and connection down each become a proposal',
    sorted(a['kind'] for a in actions) == ['connection_down', 'job_failed', 'test_failing']
    and all(a['decision'] == 'propose' for a in actions),
    actions,
)
chat = w.chats.get_team_messages_page(w.team['session_id'], limit=100)['messages']
cards = [m for m in chat if (m.get('meta') or {}).get('kind') == 'mandate_opportunity']
check('each proposal is a card in the team chat', len(cards) == 3, len(cards))


def action_of_kind(kind):
    return next(a for a in actions if a['kind'] == kind)


# The owner rejects one, so that data version never comes back, and accepts another.
test_card = action_of_kind('test_failing')
connection_card = action_of_kind('connection_down')
outcome = w.engine.decide(w.team_id, test_card['opp_id'], 'reject')
check(
    'reject closes the proposal',
    outcome['ok'] and opp(w, test_card['opp_id'])['status'] == 'rejected',
)
second_try = w.engine.decide(w.team_id, test_card['opp_id'], 'accept')
check(
    'a decided proposal cannot be decided again',
    not second_try['ok'] and second_try['error'] == 'already_decided',
)
w.clock.advance(3 * HOUR)
check(
    'rejected and unchanged: not reopened',
    not [a for a in w.engine.tick() if a['kind'] == 'test_failing'],
)
outcome = w.engine.decide(w.team_id, connection_card['opp_id'], 'accept')
check(
    'accept opens the job (owner-opened)',
    outcome['ok']
    and opp(w, connection_card['opp_id'])['status'] == 'enqueued'
    and opp(w, connection_card['opp_id'])['decided_by'] == 'owner'
    and opp(w, connection_card['opp_id'])['task_id'],
)
w.clock.advance(3 * HOUR)
w.host.tests['pytest -q'] = {'ran': True, 'exit': 2, 'output': '2 failed, new'}
check(
    'a rejected source with NEW data comes back',
    [a for a in w.engine.tick() if a['kind'] == 'test_failing'],
)

# 5. Approve level: the job waits behind the owner's approval card.
w = active_world('approve', autonomy={'approve': ['file_changed']})
w.engine.tick()
later_change(w, 'moi.md', 'y')
actions = w.engine.tick()
found = opp(w, actions[0]['opp_id'])
job = found['task_id']
check(
    'approve level: job opened but stopped waiting for the owner',
    actions[0]['decision'] == 'ask'
    and job_status(w, job) == 'team_blocked'
    and w.tasks.get_task(job)['block_kind'] == 'waiting_user',
)
card = w.runner.approvals.pending_for_task(job)
check(
    'approve level: a plan approval card from the mandate',
    card
    and card['kind'] == 'plan'
    and card['requested_by'].startswith('mandate:')
    and found['approval_id'] == card['approval_id'],
    card,
)
dispatch(w)
check('approve level: nothing runs before the decision', not w.teams.steps(job))
approved = w.runner.decide_approval(w.team_id, card['approval_id'], 'approve', decision_key='m1')
dispatch(w)
check(
    'approve level: after approval the job runs and finishes',
    approved['ok'] and job_status(w, job) == 'done',
    (approved, job_status(w, job)),
)
trace = w.engine.trace(w.team_id, found['opp_id'])
check(
    'trace: mandate version -> observation -> opportunity -> decision -> approval -> job -> steps',
    trace['mandate']['version'] == 1
    and trace['observation']['id'] == found['observation_id']
    and trace['opportunity']['opp_id'] == found['opp_id']
    and trace['decision'] == 'ask'
    and trace['approvals']
    and trace['approvals'][0]['status'] == 'consumed'
    and trace['job']['status'] == 'done'
    and trace['steps'],
    trace,
)

# 6. The daily budget, its reset the next day, and the stop rule.
w = active_world(
    'budget',
    sources=['folder:bao-cao', 'kanban'],
    budget={'observe_per_day': 100, 'jobs_per_day': 1},
    autonomy={'act': ['file_changed', 'job_failed']},
)
w.engine.tick()
later_change(w, 'a.md', '1')
w.host.failures.append({'ref': 't_1', 'title': 'x', 'error': 'e', 'at': w.clock()})
actions = sorted(w.engine.tick(), key=lambda a: a['kind'])
check(
    'budget: the first opens a job, the rest of the day only proposes',
    sorted(a['decision'] for a in actions) == ['enqueue', 'propose'],
    actions,
)
later_change(w, 'b.md', '2', wait=DAY)
actions = w.engine.tick()
check('next day the budget is back', [a['decision'] for a in actions] == ['enqueue'], actions)
w.mandates.put(
    w.team_id,
    dict(
        BASE,
        budget={'observe_per_day': 100, 'jobs_per_day': 9},
        stop={'max_open_jobs': 0},
        autonomy={'act': ['file_changed']},
    ),
)
later_change(w, 'c.md', '3', wait=2 * HOUR)
actions = w.engine.tick()
check(
    'stop rule max_open_jobs: above it nothing new opens, only proposed',
    [a['decision'] for a in actions] == ['propose'],
    actions,
)

w = active_world('observe-budget', cadence_min=5, budget={'observe_per_day': 2, 'jobs_per_day': 3})
for _ in range(5):
    w.engine.tick()
    w.clock.advance(10 * 60)
observed_today = w.mandates.observations_since(w.team_id, START - HOUR)
check('observation budget per day is respected', observed_today == 2, observed_today)

# 7. Pausing, revoking and proposals running out of time.
w = active_world(
    'revoke',
    sources=['folder:bao-cao', 'test:t'],
    autonomy={'act': ['file_changed'], 'propose': ['test_failing']},
)
w.host.tests['t'] = {'ran': True, 'exit': 0, 'output': ''}
w.engine.tick()
w.mandates.set_status(w.team_id, 'paused')
later_change(w, 'p.md', 'x')
check('paused: nothing observed', w.engine.tick() == [])
w.mandates.set_status(w.team_id, 'active')
w.host.tests['t'] = {'ran': True, 'exit': 1, 'output': 'đỏ'}
actions = w.engine.tick()
job = next(opp(w, a['opp_id'])['task_id'] for a in actions if a['decision'] == 'enqueue')
proposal = next(a['opp_id'] for a in actions if a['decision'] == 'propose')
revoked = w.engine.revoke(w.team_id)
check(
    'revoke: the queued mandate job is cancelled',
    job in revoked['cancelled'] and job_status(w, job) == 'cancelled',
)
check('revoke: open proposals close', opp(w, proposal)['status'] == 'dismissed')
later_change(w, 'q.md', 'x')
check('revoked: nothing observed anymore', w.engine.tick() == [])
try:
    w.mandates.set_status(w.team_id, 'active')
    switched_back_on = True
except TM.MandateError:
    switched_back_on = False
check('revoked: cannot be switched back on without rewriting it', not switched_back_on)

w = active_world('expire', autonomy={'propose': ['file_changed']})
w.engine.tick()
later_change(w, 'z.md', 'x')
actions = w.engine.tick()
w.clock.advance(TM.DEFAULT_EXPIRE_H * HOUR + 60)
w.engine.tick()
check(
    'an open proposal expires after its time',
    opp(w, actions[0]['opp_id'])['status'] == 'expired',
)

# 8. Two teams sharing one brain keep their mandates apart.
w = new_world('multi')
other_team = team_store.new_team_id()
other_session = w.chats.create_session(brain=str(w.brain), channel=f'team:{other_team}')
w.teams.create_team(str(w.brain), 'team 2', '', other_session, team_id=other_team)
w.teams.add_member(other_team, 'ag_minh', 'minh')
w.teams.set_leader(other_team, 'ag_minh')
(w.brain / 'kho').mkdir()
w.mandates.put(w.team_id, BASE, status='active')
w.mandates.put(other_team, dict(BASE, sources=['folder:kho']), status='active')
w.engine.tick()
later_change(w, 'kho/k.md', '1')
actions = w.engine.tick()
check(
    "a change in team 2's source opens a job only for team 2",
    len(actions) == 1
    and opp(w, actions[0]['opp_id'])['team_id'] == other_team
    and w.tasks.get_task(opp(w, actions[0]['opp_id'])['task_id'])['team_id'] == other_team,
    actions,
)

# 9. Fixes that came out of the review.
w = active_world(
    'race',
    sources=['folder:bao-cao', 'test:slow'],
    autonomy={'act': ['file_changed', 'test_failing']},
)
w.host.tests['slow'] = {'ran': True, 'exit': 0, 'output': ''}
w.engine.tick()
later_change(w, 'r.md', 'x')
race_world = w


def revoke_while_command_runs(cmd, cwd):
    race_world.engine.revoke(race_world.team_id)  # the owner revokes mid-command
    return {'ran': True, 'exit': 1, 'output': 'đỏ'}


w.host.run_test = revoke_while_command_runs
w.engine.tick()
still_alive = [
    o
    for o in w.mandates.opportunities(w.team_id, limit=50)
    if o.get('task_id') and job_status(w, o['task_id']) not in ('cancelled',)
]
check(
    'revoke during an observation: nothing opened after it stays alive',
    still_alive == [],
    [(o['kind'], o['status']) for o in still_alive],
)

w = active_world('cooldown-keep', cadence_min=5, autonomy={'propose': ['file_changed']})
w.engine.tick()
later_change(w, 'a2.md', '1', wait=600)
first_round = w.engine.tick()
later_change(w, 'b2.md', '2', wait=600)
check('cooldown holds the second change back', w.engine.tick() == [])
w.clock.advance(TM.DEFAULT_COOLDOWN_MIN * 60)
held_back = w.engine.tick()
check(
    'after the cooldown the held-back change comes out (not lost)',
    len(first_round) == 1
    and len(held_back) == 1
    and any('b2.md' in item for item in opp(w, held_back[0]['opp_id'])['evidence']),
    held_back,
)

w = active_world('accepting', autonomy={'propose': ['file_changed']})
w.engine.tick()
later_change(w, 'c.md', '1')
actions = w.engine.tick()
w.host.boom = True
try:
    w.engine.decide(w.team_id, actions[0]['opp_id'], 'accept')
except RuntimeError:
    pass
w.host.boom = False
check(
    "a failed accept goes back to the owner's card, never stuck in accepting",
    opp(w, actions[0]['opp_id'])['status'] == 'proposed',
)

w = active_world('blocked-create', autonomy={'approve': ['file_changed']})
w.engine.tick()
later_change(w, 'd.md', '1')


def approval_card_fails(*args, **kwargs):
    raise RuntimeError('busy')


original_needs_approval = w.runner.mandate_job_needs_approval
w.runner.mandate_job_needs_approval = approval_card_fails
try:
    w.engine.tick()
except RuntimeError:
    pass
w.runner.mandate_job_needs_approval = original_needs_approval
opened_jobs = list(w.host.opened)
check(
    'approve level: a job whose card failed is never runnable (created stopped, then cancelled)',
    opened_jobs and job_status(w, opened_jobs[-1][0]) in ('cancelled', 'team_blocked'),
    opened_jobs,
)
try:
    w.mandates.put(w.team_id, BASE, status='revoked')
    edit_set_revoked = True
except TM.MandateError:
    edit_set_revoked = False
check('an edit cannot set revoked (only the Revoke action with its cleanup)', not edit_set_revoked)
w.engine.revoke(w.team_id)
try:
    w.mandates.set_status(w.team_id, 'off')
    back_to_off = True
except TM.MandateError:
    back_to_off = False
check('revoked cannot go back through off', not back_to_off)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    raise SystemExit(1)
print('ALL OK')
