"""Background jobs stuck at a dead end: the card names the fix, Retry truly retries, and a job left
stuck long enough closes on its own.

    python tests/run.py resonance_stuck_jobs -v

An engine block points at its remedy with a Change engine button and a working Retry. Dead-end
blocks close after 3 days and tell the owner. Real SQLite store, no model calls.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-resonance-stuck-')

import agent_jobs  # noqa: E402
import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


fixture_path = Path(ROOT) / 'tests' / 'fixtures' / 'resonance' / 'mvp_cases.json'
FIXTURE = json.loads(fixture_path.read_text(encoding='utf-8'))
brain = str(Path(tempfile.mkdtemp(prefix='brain-stuck-')).resolve())
(Path(brain) / 'Naota').mkdir(parents=True)
AS_AGENT = RS.Principal('agent', 'naota', brain)
OWNER = RS.Principal('owner', 'owner', brain)
store = RS.GoalStore()
RA.preapprove()
RA.enable(store, brain)
assistant = store.agent(brain, RA.SLUG)
message_counter = {'mid': 0}


def no_model(s, t):
    return None, {'blocked': 'no call'}


def make_goal():
    message_counter['mid'] += 1
    mid = message_counter['mid']
    request = {
        'principal': AS_AGENT,
        'brain_root': brain,
        'session_id': 's1',
        'message_id': mid,
        'user_text': FIXTURE['goal']['user_text'],
        'constraints': [],
        'budget_calls': 12,
        'proposal': dict(FIXTURE['goal']['proposal']),
        **RA.ctx(assistant),
    }
    forming = R.GoalDeps(engine_factory=no_model, budget=R.CallBudget(0), store=store)
    return asyncio.run(R.form_goal(R.message_ref('s1', mid), request, forming))


def blocked_goal(reason):
    goal = make_goal()
    store.set_run_state(AS_AGENT, goal.id, 'blocked', reason)
    return goal


def card(goal_id):
    """The job card the Jobs page shows for this goal, or None."""
    wanted = f'goal:{goal_id}'
    for row in agent_jobs._auto_jobs(assistant['agent_key'], store, OWNER):
        if row['id'] == wanted:
            return row
    return None


def backdate(goal_id, days):
    with store._conn() as conn:
        conn.execute(
            'UPDATE goals SET updated_at=? WHERE id=?', (time.time() - days * 86400, goal_id)
        )


def pending_codes(goal_id):
    query = "SELECT code FROM wake_reasons WHERE goal_id=? AND state='pending'"
    with store._conn() as conn:
        return [row[0] for row in conn.execute(query, (goal_id,))]


def status(goal):
    return store.get(OWNER, goal.id).status


# agent_jobs keeps copies of these values; they must match the place they come from.
check(
    'agent_jobs constants match the store and resonance',
    agent_jobs.ENGINE_BLOCKS == R.ENGINE_BLOCKS
    and agent_jobs.STUCK_REASONS == RS.GoalStore.STUCK_REASONS
    and agent_jobs.STUCK_CLOSE_DAYS * 86400 == RS.GoalStore.STUCK_CLOSE_S,
)
check(
    'Retry counts as new input from the owner: it opens a work turn',
    HB.classify('user_retry') == HB.NEW,
)

# Section: the card of a goal stuck on the background engine.
engine_stuck = blocked_goal('engine_blocked')
job = card(engine_stuck.id)
check(
    'stuck on the engine: needs you, names the fix rather than the raw reason',
    job and job['bucket'] == 'needs_you' and job['next'] == {'code': 'engine'},
    job,
)
check(
    'the card offers Change engine (Models page) and Retry',
    job['fix'] == 'models'
    and job['resume']
    == {'goal_id': engine_stuck.id, 'revision': engine_stuck.revision, 'label': 'retry'},
    job,
)
check('the card says it closes on its own', job['auto_close_days'] == 3, job)


# Section: Retry.
def press_retry(engine_problem):
    reply = R.apply_command(
        store, OWNER, engine_stuck.id, 'resume', {}, brain, lambda: engine_problem
    )
    return reply, store.run_state(OWNER, engine_stuck.id) or {}


reply, run = press_retry('engine openai-oauth has native tools')
check(
    'Retry while the engine is still unfit: refused in plain words, still blocked',
    reply['ok'] is False
    and reply['error']
    and 'Mô hình' in reply['error'] + R._t('Mô hình', 'Models')
    and run.get('block_reason') == 'engine_blocked',
    (reply, run),
)
check(
    'a refused Retry queues no work turn',
    'user_retry' not in pending_codes(engine_stuck.id),
    pending_codes(engine_stuck.id),
)
reply, run = press_retry('')
check(
    'Retry once the engine is fixed: unblocked',
    reply == {'ok': True, 'status': 'retried'}
    and run.get('block_reason') == ''
    and run.get('run_state') == 'ready',
    (reply, run),
)
check(
    'Retry queues a real work turn (user_retry), not just a re-check',
    'user_retry' in pending_codes(engine_stuck.id),
    pending_codes(engine_stuck.id),
)
check(
    'the unblocked goal no longer waits on the owner',
    card(engine_stuck.id)['bucket'] != 'needs_you',
    card(engine_stuck.id),
)

# Section: closing on its own.
old_stuck = blocked_goal('engine_blocked')
young_stuck = blocked_goal('engine_blocked')
owner_paused = blocked_goal('budget')
store.set_paused(OWNER, owner_paused.id, True)
awaiting_review = blocked_goal('human_confirmation')
for goal in (old_stuck, owner_paused, awaiting_review):
    backdate(goal.id, 4)
backdate(young_stuck.id, 1)

closed = store.close_stuck()
check('only the dead end older than 3 days closes', closed == [old_stuck.id], closed)
check('the closed goal is cancelled', status(old_stuck) == 'cancelled')
check(
    "a goal the owner paused and one awaiting the owner's review stay open",
    status(owner_paused) == 'active' and status(awaiting_review) == 'active',
)
check('a younger stuck goal stays open', status(young_stuck) == 'active')
check('a second sweep closes nothing more', store.close_stuck() == [])

with store._conn() as conn:
    sent_kinds = [
        row['kind']
        for row in conn.execute('SELECT kind FROM outbox WHERE goal_id=?', (old_stuck.id,))
    ]
check(
    'closing sends the owner exactly one notice', sent_kinds.count('goal.expired') == 1, sent_kinds
)
check('goal.expired is a kind the outbox delivers', 'goal.expired' in R.NOTIFY_KINDS)
expired_text = R.notice_text(store.get(OWNER, old_stuck.id), 'goal.expired', {'days': 3})
check(
    'the notice says Naota closed it and how to try again',
    '3' in expired_text and ('chat' in expired_text),
    expired_text,
)
closed_card = card(old_stuck.id)
check(
    'the closed card explains why, in the Done bucket',
    closed_card['bucket'] == 'done' and closed_card['reason_code'] == 'stuck_closed',
    closed_card,
)

# The engine notice now names the fix, not the mechanism behind it.
blocked_text = R.notice_text(
    store.get(OWNER, young_stuck.id), 'goal.blocked', {'code': 'engine_blocked', 'detail': 'x'}
)
check(
    'the engine notice tells the owner what to do',
    ('Mô hình' in blocked_text or 'Models' in blocked_text) and 'provider' not in blocked_text,
    blocked_text,
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: {failures}')
print('all ok')
