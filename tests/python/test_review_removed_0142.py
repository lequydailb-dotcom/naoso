"""The fixed reviewer (A5) is gone; this checks the migration of goals made before that.

    python tests/run.py review_removed_0142

Builds a store the A5 way (a team attached at creation), with one goal WAITING FOR REVIEW and one
being worked. The migration marker table is dropped so the store looks like an older one, it is
reopened with the current code, and then:
- no goal is marked met on its own (not even when woken), review history and call counts stay;
- teams are detached with a recorded reason, open goals pause for the owner, review-role wake
  reasons are settled;
- a copy of the store is taken before upgrading; a second open changes nothing;
- new goals get no team; the Jobs tab files detached goals under Needs you with a plain reason.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sqlite3
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-review-removed-')

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import agent_jobs  # noqa: E402
import _resonance_team as T  # noqa: E402

fails = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


HOST = 'host:review_removed'
state_root = Path(tempfile.mkdtemp(prefix='state-review-removed-'))
# An A5-era store: a maker/reviewer pair, the team attached when the goal is created.
team = T.Team(state_root, 'rr')
awaiting_review = team.create()
# The maker hands in a draft, so this goal now waits for review.
team.wake(awaiting_review)
staffed_idle = team.create()
state = team.st(awaiting_review)
check(
    'setup: one goal waiting for review, both goals have an active team',
    state.get('block_reason') == 'review_pending'
    and team.team(awaiting_review)['status'] == 'active'
    and team.team(staffed_idle)['status'] == 'active',
    state,
)
reviews_before = len(team.reviews(awaiting_review))
calls_before = team.calls(awaiting_review)
db_path = Path(team.store.path)

# The remaining states a staffed goal can be in, written straight into the stored row the way a
# real store would have left them at upgrade time: waiting for changes after a review, mid-run,
# blocked for a reason that has nothing to do with the team, not started, and finished.
needs_changes = team.create()
mid_run = team.create()
blocked_elsewhere = team.create()
already_failed = team.create()
not_started = team.create(approve=False)
STATE_ROWS = (
    ("run_state='waiting', block_reason='review_changes'", needs_changes),
    ("run_state='running', block_reason=''", mid_run),
    ("run_state='blocked', block_reason='guard_deadline'", blocked_elsewhere),
    ("status='failed', run_state='done'", already_failed),
)
with sqlite3.connect(str(db_path)) as conn:
    for assignment, goal in STATE_ROWS:
        conn.execute(f'UPDATE goals SET {assignment} WHERE id=?', (goal.id,))
EXTRA = {
    'đang chờ sửa theo review': needs_changes,
    'đang chạy dở': mid_run,
    'bị chặn ngoài đội': blocked_elsewhere,
    'chưa bắt đầu': not_started,
    'đã kết thúc (không đạt)': already_failed,
}
ALL = {**EXTRA, 'đang chờ review': awaiting_review, 'có đội chưa chạy': staffed_idle}
check(
    'setup: every added goal has an active team',
    all(team.team(goal)['status'] == 'active' for goal in EXTRA.values()),
    {label: team.team(goal)['status'] for label, goal in EXTRA.items()},
)


def event_keys(st, goal):
    return [(event['id'], event['kind']) for event in st.events(team.owner, goal.id)]


events_before = {goal.id: event_keys(team.store, goal) for goal in ALL.values()}

# Pretend the store predates the migration: drop its marker table.
with sqlite3.connect(str(db_path)) as conn:
    conn.execute('DROP TABLE review_migrations')
store = RS.GoalStore(db_path)
owner = team.owner
backup = db_path.with_name(db_path.name + RS.REVIEW_REMOVED_BACKUP_SUFFIX)
with sqlite3.connect(str(backup)) as conn:
    backup_team = conn.execute(
        'SELECT status FROM goal_team WHERE goal_id=?', (awaiting_review.id,)
    ).fetchone()
    backup_changes = conn.execute(
        'SELECT run_state, block_reason, paused FROM goals WHERE id=?', (needs_changes.id,)
    ).fetchone()
check(
    'a copy of the store exists from before the upgrade and its team is still active',
    backup.is_file() and backup_team == ('active',),
)
check(
    'the copy keeps the original state of the goal waiting for changes',
    backup_changes == ('waiting', 'review_changes', 0),
    backup_changes,
)


def detached_by_host(team_row):
    return team_row['status'] == 'detached' and team_row['detached_by'] == HOST


for goal, label in ((awaiting_review, 'đang chờ review'), (staffed_idle, 'đang làm')):
    current = store.get(owner, goal.id)
    team_row = store.goal_team(owner, goal.id)
    run = store.run_state(owner, goal.id)
    check(
        f'goal {label}: still active (not met on its own), paused, team detached by the host',
        current.status == 'active' and current.paused and detached_by_host(team_row),
        (current.status, current.paused, team_row),
    )
    check(
        f'goal {label}: no team block left',
        run.get('block_reason') not in RS.TEAM_BLOCKS,
        run,
    )

detach_events = [e for e in store.events(owner, awaiting_review.id) if e['kind'] == 'team_detached']
check(
    'the team_detached event records the reason and the previous state',
    len(detach_events) == 1
    and detach_events[0]['payload'].get('reason') == 'review_removed'
    and detach_events[0]['payload'].get('prev_block') == 'review_pending',
    detach_events,
)
calls_after = store.goal_team(owner, awaiting_review.id)['calls']
check(
    'review history and call counts are untouched',
    len(store.reviews(owner, awaiting_review.id, limit=50)) == reviews_before
    and (
        calls_after.get('maker', {}).get('used'),
        calls_after.get('reviewer', {}).get('used'),
    )
    == calls_before[:2],
)
review_wakes = [
    reason
    for reason in store.reasons(owner, awaiting_review.id, state='pending')
    if reason['code'].startswith('review_')
]
check('wake reasons of the review role are settled', review_wakes == [], review_wakes)
with sqlite3.connect(str(db_path)) as conn:
    pair_row = conn.execute(
        'SELECT enabled, by FROM team_pairs WHERE maker_agent_key=?', (team.maker['agent_key'],)
    ).fetchone()
check('the old maker/reviewer pair is off and its row kept', pair_row == (0, HOST), pair_row)

# Every other state: no goal marked met, and history only grows (no row lost).
for label, goal in EXTRA.items():
    current = store.get(owner, goal.id)
    team_row = store.goal_team(owner, goal.id)
    check(
        f'goal {label}: not met on its own, team detached by the host',
        current.status != 'succeeded' and detached_by_host(team_row),
        (current.status, team_row),
    )
for label, goal in ALL.items():
    now_events = event_keys(store, goal)
    check(
        f'goal {label}: event history kept, only added to',
        set(events_before[goal.id]) <= set(now_events),
        (len(events_before[goal.id]), len(now_events)),
    )
current = store.get(owner, needs_changes.id)
run = store.run_state(owner, needs_changes.id)
check(
    'waiting for review changes (review_changes): paused, team block cleared back to ready',
    current.status == 'active'
    and current.paused
    and run.get('block_reason') == ''
    and run.get('run_state') == 'ready',
    run,
)
current = store.get(owner, mid_run.id)
check(
    'mid-run: still active, paused, not finished on its own',
    current.status == 'active' and current.paused,
)
current = store.get(owner, blocked_elsewhere.id)
run = store.run_state(owner, blocked_elsewhere.id)
check(
    'blocked for a non-team reason: its own block is KEPT (not cleared), paused',
    current.status == 'active'
    and current.paused
    and run.get('block_reason') == 'guard_deadline'
    and run.get('run_state') == 'blocked',
    run,
)
current = store.get(owner, not_started.id)
check(
    'not started: still active and unrun, paused for the owner',
    current.status == 'active'
    and current.paused
    and store.run_state(owner, not_started.id).get('run_state') == 'ready',
)
current = store.get(owner, already_failed.id)
check(
    'finished: keeps its final state, not paused, not turned into met',
    current.status == 'failed' and not current.paused,
)
host_events = [e for e in store.events(owner, already_failed.id) if e['by'] == HOST]
check(
    'finished: only the team detach is recorded, no pause',
    [e['kind'] for e in host_events] == ['team_detached'],
    host_events,
)

# Waking again: a paused goal does not finish on its own and calls no model.
team.store = store
queries_before = team.work.queries + team.rev.queries
team.wake(awaiting_review)
check(
    'woken after the migration: not met on its own, no model call',
    store.get(owner, awaiting_review.id).status == 'active'
    and team.work.queries + team.rev.queries == queries_before,
)

# A second open changes nothing.
event_count = len(store.events(owner, awaiting_review.id))
counts_before = {goal.id: len(store.events(owner, goal.id)) for goal in ALL.values()}
reopened = RS.GoalStore(db_path)
check(
    'second open: the migration does not run again',
    len(reopened.events(owner, awaiting_review.id)) == event_count
    and sorted(reopened.review_removed_goals()) == sorted(goal.id for goal in ALL.values()),
)
check(
    'second open: no goal gains an event and states stay',
    {goal.id: len(reopened.events(owner, goal.id)) for goal in ALL.values()} == counts_before
    and reopened.get(owner, blocked_elsewhere.id).paused
    and reopened.run_state(owner, blocked_elsewhere.id)['block_reason'] == 'guard_deadline',
)
migration_kinds = [e['kind'] for e in reopened.events(owner, awaiting_review.id) if e['by'] == HOST]
check(
    'the migration wrote exactly two events: team detached and paused',
    sorted(migration_kinds) == ['paused', 'team_detached'],
    migration_kinds,
)

# Jobs tab: detached goals sit under Needs you with a reason in words.
maker_key = team.maker['agent_key']
rows = reopened.agent_goal_rows(owner, maker_key)
cards = {job['id']: job for job in agent_jobs._auto_jobs(maker_key, reopened, owner)}
waiting_card = cards[f'goal:{awaiting_review.id}']
check(
    'Jobs tab: the goal that lost its reviewer is under Needs you with reason code review_removed',
    waiting_card['bucket'] == 'needs_you' and waiting_card['reason_code'] == 'review_removed',
    rows,
)
blocked_card = cards[f'goal:{blocked_elsewhere.id}']
check(
    'Jobs tab: the non-team blocked goal is under Needs you, with Resume and Cancel carrying the revision',
    blocked_card['bucket'] == 'needs_you'
    and blocked_card['resume']
    == {'goal_id': blocked_elsewhere.id, 'revision': blocked_card['revision'], 'label': 'resume'}
    and blocked_card['cancel']['revision'] == blocked_card['revision']
    and blocked_card['next'] == {'code': 'resume'}
    and blocked_card['roles'] == ['worker'],
    blocked_card,
)
check(
    'the light read returns a revision for every goal',
    all(isinstance(row.get('revision'), int) for row in rows),
    rows,
)
check(
    'a finished goal still shows under Done', cards[f'goal:{already_failed.id}']['bucket'] == 'done'
)
check(
    'the read cap only applies to finished goals: open goals are always all there',
    {row['id'] for row in reopened.agent_goal_rows(owner, maker_key, 0)}
    == {goal.id for goal in ALL.values() if goal is not already_failed},
)
check(
    'the former reviewer no longer sees the goals in a reviewer role (team detached)',
    all(
        row['role'] != 'reviewer'
        for row in reopened.agent_goal_rows(owner, team.reviewer['agent_key'])
    ),
)

# New goals: no team (the test flag is off, as on a real machine).
team.store = reopened
reopened.attach_reviewer_teams = False
fresh = team.create()
check('a new goal has no fixed reviewer', reopened.goal_team(owner, fresh.id) is None)

# The owner presses Resume: the goal runs again under normal rules (the owner's call, not the migration's).
reopened.set_paused(owner, awaiting_review.id, False)
check('the owner can resume', not reopened.get(owner, awaiting_review.id).paused)

print(('FAIL' if fails else 'PASS') + f' - test_review_removed_0142: {len(fails)} lỗi')
raise SystemExit(1 if fails else 0)
