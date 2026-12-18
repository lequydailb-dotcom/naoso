"""Team chat: the points raised by the independent T1 review (exports/reviews/team-adaptive,
review-t1.md) after head af85ad71.

    python tests/run.py team_t1_review_fixes -v

Real runner and stores on temporary SQLite, FAKE engines (no model is called). The cases:
- F1 losing the right to hold in the middle of a turn: the busy lock moved to another turn, the
  job changed holder, or the store kept failing past the lease. The stale output records no
  lesson and applies neither admin commands nor step results. Control: a store that fails for a
  single beat does NOT lose the right.
- F2 the job lease is renewed while the turn is still waiting on a busy lock; another turn's
  agent lock is left untouched.
- F3 the limits table reads the server's call ceiling with exactly
  `resonance_store.call_ceiling()` (empty, a number, +10, -5, a broken string).
- F4 turning Auto on succeeds but waking the target fails: the team log still records it, the
  wake error is logged, and the whole command is not reported as unapplied.
- F5 `set_caps` refuses NaN, infinity and wrong types BEFORE writing, busy_wait_s and the caps
  inside the authority box included.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import json
import math
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-t1fix-')
WORLDS_DIR = Path(tempfile.mkdtemp(prefix='naota-team-t1fix-w-'))

import resonance_store  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

WAIT = 10.0
CEILING_ENV = 'NAOTA_RESONANCE_CALL_CEILING'

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def team_op(**op):
    """The hidden directive a leader writes to change the team."""
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


async def wait_until(cond, timeout=WAIT, step=0.02):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(step)
    return True


async def pause(seconds):
    """Sleep in small steps, long enough for several lease-renewal beats to happen."""
    await wait_until(lambda: False, timeout=seconds)


def outcome_of(call):
    """Run a set_caps-style call and name the outcome: accepted, rejected or a crash."""
    try:
        call()
        return 'accepted'
    except team_store.TeamError:
        return 'rejected'
    except Exception as ex:  # noqa: BLE001
        return f'crash {type(ex).__name__}'


class FakeHost:
    """The host side of admin commands: three agents, and a switchable wake error."""

    def __init__(self):
        self.agents = {
            slug: {'name': slug.capitalize(), 'prompt': slug} for slug in ('lan', 'minh', 'hoa')
        }
        self.keys = {slug: f'ag_{slug}' for slug in self.agents}
        self.calls = []
        self.wake_error = ''

    def register(self, root, slug):
        self.keys.setdefault(slug, f'ag_{slug}')
        return {'agent_key': self.keys[slug], 'slug': slug}

    def exists(self, root, slug):
        return slug in self.agents

    def edit_prompt(self, root, slug, prompt):
        self.calls.append(('edit', slug))

    def set_resonance(self, root, slug, on, by):
        self.calls.append(('resonance', slug, on, by))
        if self.wake_error:
            return {'enabled': True, 'wake_error': self.wake_error}
        return {'enabled': bool(on)}


class ScriptedEngines:
    """An answer is a string, a dict (text, commit...) or an async function returning either."""

    def __init__(self):
        self.script = {}
        self.calls = []

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def run(req):
            self.calls.append(req)
            pending = self.script.get((agent_key, role)) or []
            answer = pending.pop(0) if pending else f'{agent_key} {role} xong'
            if callable(answer):
                answer = await answer(req)
            return answer if isinstance(answer, dict) else {'text': answer}

        return 'aux', 'fake-model', run


FULL_AUTHORITY = {
    'caps': {},
    'ceilings': {'task_turns': 24, 'daily_turns': 200, 'task_steps': 20, 'help_depth': 3},
    'can_interrupt': False,
    'providers_unlimited': [],
    'billing': 'subscription',
}
ADD_HOA = 'Đã thêm Hoa.' + team_op(op='add_member', slug='hoa')

_world_count = [0]


class World:
    """Fresh stores in their own folder, a runner with short leases, and a first team."""

    def __init__(self, label, members=('lan', 'minh')):
        _world_count[0] += 1
        self.folder = WORLDS_DIR / f'{_world_count[0]:02d}-{label}'
        self.folder.mkdir()
        self.chats = sessions.SessionStore(db_path=self.folder / 'chat.db')
        self.tasks = task_store.TaskStore(self.folder / 'kanban.sqlite3')
        self.teams = team_store.TeamStore(self.folder / 'team.sqlite3')
        self.engines = ScriptedEngines()
        self.host = FakeHost()
        self.runner = TR.TeamRunner(
            teams=self.teams,
            tasks=self.tasks,
            sessions=self.chats,
            engine_for=self.engines.engine_for,
            agent_info=self._agent_info,
            admin=self.host,
        )
        self.runner.busy_lease_s, self.runner.job_lease_s, self.runner.lease_renew_s = (
            0.3,
            0.3,
            0.05,
        )
        self.members = members
        self.team = self.add_team(label)

    def _agent_info(self, root, key):
        slug = next((s for s, k in self.host.keys.items() if k == key), None)
        if not slug or slug not in self.host.agents:
            return None
        agent = self.host.agents[slug]
        return {
            'slug': slug,
            'name': agent['name'],
            'system': agent['prompt'],
            'model': '',
            'model_provider': '',
        }

    def add_team(self, name, members=None, leader='ag_lan'):
        team_id = team_store.new_team_id()
        session_id = self.chats.create_session(brain=str(self.folder), channel=f'team:{team_id}')
        self.teams.create_team(str(self.folder), name, '', session_id, team_id=team_id)
        for slug in members or self.members:
            self.teams.add_member(team_id, self.host.keys[slug], slug)
        if leader:
            self.teams.set_leader(team_id, leader)
        return self.teams.get(team_id)

    def messages(self):
        return self.chats.get_team_messages_page(self.team['session_id'], limit=200)['messages']

    def agent_messages(self, key):
        return [
            m for m in self.messages() if m['author_kind'] == 'agent' and m['author_ref'] == key
        ]

    def last_from(self, key):
        found = self.agent_messages(key)
        return found[-1] if found else None

    def chat(self, text, client_id):
        runner = self.runner
        return asyncio.run(
            runner.run_replies(runner.submit(self.team['team_id'], text, client_msg_id=client_id))
        )

    def submit_job(self, text, client_id):
        submitted = self.runner.submit(
            self.team['team_id'], text, mentions=['ag_minh'], as_job=True, client_msg_id=client_id
        )
        return submitted['task_id']

    def run_jobs(self):
        async def drive():
            await self.runner.dispatch_once(wait=True)
            await self.runner.wait_jobs()

        asyncio.run(drive())

    def hand_job_to_other_worker(self, job_id):
        with self.tasks._lock:
            self.tasks._db.execute(
                "UPDATE tasks SET claimed_by='worker-khac' WHERE id=?", (job_id,)
            )
            self.tasks._db.commit()


# ------------------------------------------------------------------
# F1a: the busy lock moves to another turn during the leader's chat turn
# ------------------------------------------------------------------
def busy_lock_taken():
    w = World('busy-taken')
    other = w.add_team('khac', members=('lan',), leader=None)
    w.runner.grant_authority(w.team['team_id'], FULL_AUTHORITY, by='owner')
    lessons = []

    async def lock_stolen(req):
        # The store lost this turn's lock row (it expired while the store failed) and another
        # turn took the agent; wait for a renewal beat to notice.
        w.teams.release_busy('ag_lan', req['turn_id'])
        w.teams.acquire_busy('ag_lan', other['team_id'], 'tu_other', lease_s=30)
        await pause(0.4)
        return {'text': ADD_HOA, 'commit': lambda: lessons.append('lesson')}

    w.engines.say('ag_lan', 'leader_reply', lock_stolen)
    w.chat('Thêm Hoa vào nhóm', 'f1a')
    posted = w.last_from('ag_lan')
    check(
        "F1a busy lock moved to another turn: the stale output's add_member is NOT applied",
        not w.teams.is_active_member(w.team['team_id'], 'ag_hoa'),
    )
    check('F1a no lesson recorded for a turn that lost its hold', lessons == [], lessons)
    check(
        'F1a the message is still posted as evidence, status lease_lost, reason stated',
        posted is not None
        and posted['meta']['status'] == 'lease_lost'
        and posted['meta']['applied'] is False
        and posted['meta'].get('lease_lost') == 'busy_taken'
        and any('mất quyền giữ' in note for note in posted['meta']['notes']),
        posted and posted['meta'],
    )
    holder = w.teams.busy_turn('ag_lan')
    check(
        "F1a the old turn neither releases nor overwrites the other turn's lock",
        holder == 'tu_other',
        holder,
    )
    w.teams.release_busy('ag_lan', 'tu_other')


# ------------------------------------------------------------------
# F1b: the store fails for one beat: the hold is NOT lost and the output applies
# ------------------------------------------------------------------
def store_fails_once():
    w = World('transient')
    w.runner.grant_authority(w.team['team_id'], FULL_AUTHORITY, by='owner')
    real_renew = w.teams.renew_busy
    renewals = {'n': 0}

    def renew_after_one_failure(*a, **k):
        renewals['n'] += 1
        if renewals['n'] == 1:
            raise RuntimeError('database is locked')
        return real_renew(*a, **k)

    async def slow_but_fine(req):
        await wait_until(lambda: renewals['n'] >= 3, timeout=WAIT)
        return ADD_HOA

    w.teams.renew_busy = renew_after_one_failure
    try:
        w.engines.say('ag_lan', 'leader_reply', slow_but_fine)
        w.chat('Thêm Hoa', 'f1b')
        posted = w.last_from('ag_lan')
        check(
            'F1b one failed beat then renewal works again: the turn keeps its hold, the command applies',
            renewals['n'] >= 3
            and posted['meta']['status'] == 'done'
            and w.teams.is_active_member(w.team['team_id'], 'ag_hoa'),
            (renewals, posted['meta']),
        )
    finally:
        w.teams.renew_busy = real_renew


# ------------------------------------------------------------------
# F1c: the store keeps failing past the lease: treated as lost (the lease ran out and another
# process may have taken it)
# ------------------------------------------------------------------
def store_down_past_lease():
    w = World('store-down')
    w.runner.grant_authority(w.team['team_id'], FULL_AUTHORITY, by='owner')
    real_renew = w.teams.renew_busy
    failed_renewals = {'n': 0}

    def renew_always_fails(*a, **k):
        failed_renewals['n'] += 1
        raise RuntimeError('disk I/O error')

    async def outlast_lease(req):
        await pause(0.6)  # longer than busy_lease_s = 0.3 seconds
        return ADD_HOA

    w.teams.renew_busy = renew_always_fails
    try:
        w.engines.say('ag_lan', 'leader_reply', outlast_lease)
        w.chat('Thêm Hoa', 'f1c')
        posted = w.last_from('ag_lan')
        check(
            'F1c store down for longer than the lock lease: hold lost (store_error), command not applied',
            posted['meta']['status'] == 'lease_lost'
            and posted['meta'].get('lease_lost') == 'store_error'
            and not w.teams.is_active_member(w.team['team_id'], 'ag_hoa'),
            (failed_renewals, posted['meta']),
        )
    finally:
        w.teams.renew_busy = real_renew


# ------------------------------------------------------------------
# F1d: the job changes holder mid-step: no result applied, the step untouched, this process stops
# ------------------------------------------------------------------
def job_taken_mid_step():
    w = World('job-lost')
    lessons = []

    async def job_stolen(req):
        w.hand_job_to_other_worker(req['task_id'])
        await pause(0.3)
        return {'text': 'Xong phần việc.', 'commit': lambda: lessons.append('step-lesson')}

    w.engines.say('ag_minh', 'work', job_stolen)
    job = w.submit_job('Việc bị giành', 'f1d')
    w.run_jobs()
    posted = w.last_from('ag_minh')
    steps = w.teams.steps(job)
    check(
        'F1d job changed holder: the evidence message carries lease_lost=job_lost, not applied',
        posted is not None
        and posted['meta']['status'] == 'lease_lost'
        and posted['meta'].get('lease_lost') == 'job_lost',
        posted and posted['meta'],
    )
    check(
        'F1d no step lesson, no step closed (the process holding the job decides)',
        lessons == [] and all(s['status'] != 'done' for s in steps),
        (lessons, [s['status'] for s in steps]),
    )
    task = w.tasks.get_task(job)
    check(
        'F1d the job still belongs to the other process, its state not moved by the stale result',
        task['claimed_by'] == 'worker-khac' and task['status'] == 'team_running',
        task,
    )


# ------------------------------------------------------------------
# F1e: only the agent lock is lost, the job is still ours: the step reruns and applies once
# ------------------------------------------------------------------
def agent_lock_lost_mid_step():
    w = World('busy-step')
    other = w.add_team('khac2', members=('minh',), leader=None)
    turns_run = []

    async def lock_stolen(req):
        turns_run.append(req['turn_id'])
        w.teams.release_busy('ag_minh', req['turn_id'])
        w.teams.acquire_busy('ag_minh', other['team_id'], 'tu_x', lease_s=0.2)
        await pause(0.35)
        return 'Bản đầu (không dùng).'

    async def rerun_fine(req):
        turns_run.append(req['turn_id'])
        return 'Bản chạy lại.'

    w.engines.say('ag_minh', 'work', lock_stolen, rerun_fine)
    job = w.submit_job('Việc mất khoá', 'f1e')
    w.run_jobs()
    statuses = [m['meta']['status'] for m in w.agent_messages('ag_minh')]
    check(
        'F1e agent lock lost mid-step: the step reruns on a later turn and the job finishes',
        len(turns_run) == 2 and w.tasks.get_task(job)['status'] == 'done',
        (turns_run, w.tasks.get_task(job)['status']),
    )
    check(
        'F1e only the rerun is applied, the first copy is lease_lost evidence',
        statuses == ['lease_lost', 'done'],
        statuses,
    )


# ------------------------------------------------------------------
# F2: the job lease is renewed while waiting on a busy lock, another turn's lock untouched
# ------------------------------------------------------------------
def renew_while_waiting():
    w = World('wait-renew')
    other = w.add_team('khac3', members=('minh',), leader=None)
    w.teams.acquire_busy('ag_minh', other['team_id'], 'tu_holder', lease_s=30)
    holder_until = w.teams.busy_of('ag_minh')['lease_until']
    seen = {}

    async def done_after_wait(req):
        return 'Xong sau khi chờ.'

    w.engines.say('ag_minh', 'work', done_after_wait)
    job = w.submit_job('Việc phải chờ', 'f2')

    async def drive():
        await w.runner.dispatch_once(wait=False)
        started = await wait_until(
            lambda: (w.tasks.get_task(job) or {}).get('status') == 'team_running', timeout=WAIT
        )
        first_expiry = w.tasks.get_task(job)['claim_expires_at']
        # Wait a while past the job's original expiry: without renewal it would have run out.
        await wait_until(lambda: time.time() > first_expiry + 0.3, timeout=WAIT)
        seen['c0'] = first_expiry
        seen['c1'] = w.tasks.get_task(job)['claim_expires_at']
        seen['now'] = time.time()
        seen['holder'] = w.teams.busy_of('ag_minh')
        w.teams.release_busy('ag_minh', 'tu_holder')
        await w.runner.wait_jobs()
        return started

    started = asyncio.run(drive())
    check(
        'F2 a turn waiting on a busy lock: the job lease is still renewed (past the original, new one still valid)',
        started and seen['c1'] > seen['c0'] and seen['c1'] > seen['now'],
        seen,
    )
    holder = seen['holder']
    check(
        "F2 not yet owning the agent lock: the holding turn's lock is neither renewed nor taken",
        holder and holder['turn_id'] == 'tu_holder' and holder['lease_until'] == holder_until,
        seen.get('holder'),
    )
    final_status = w.tasks.get_task(job)['status']
    check(
        'F2 once the lock is released: the step runs and the job finishes',
        final_status == 'done',
        final_status,
    )


# ------------------------------------------------------------------
# F3: the server call ceiling in the limits table equals call_ceiling()
# ------------------------------------------------------------------
CEILING_CASES = [
    ('', None, 'rule'),
    ('7', 7, 'count'),
    ('+10', 10, 'count'),
    ('-5', 0, 'count'),
    ('abc', 0, 'count'),
    (' 12 ', 12, 'count'),
]


def server_ceiling_row():
    w = World('ceiling')
    saved = os.environ.pop(CEILING_ENV, None)
    try:
        for raw, expected, unit in CEILING_CASES:
            if raw == '':
                os.environ.pop(CEILING_ENV, None)
            else:
                os.environ[CEILING_ENV] = raw
            table = w.runner.limits_table(w.team['team_id'])
            row = next(x for x in table if x['key'] == 'server_call_ceiling')
            check(
                f'F3 server ceiling {raw!r}: the table shows {expected} ({unit}), matching call_ceiling()',
                row['value'] == expected
                and row['unit'] == unit
                and row['value'] == resonance_store.call_ceiling(),
                row,
            )
    finally:
        if saved is None:
            os.environ.pop(CEILING_ENV, None)
        else:
            os.environ[CEILING_ENV] = saved


# ------------------------------------------------------------------
# F4: turning Auto on is recorded, waking fails
# ------------------------------------------------------------------
def auto_on_wake_fails():
    w = World('wake-fail')
    team_id = w.team['team_id']
    w.runner.grant_authority(team_id, FULL_AUTHORITY, by='owner')
    w.teams.set_managed(team_id, 'ag_minh', True, by='owner')
    w.host.wake_error = 'RuntimeError: database is locked'
    w.engines.say(
        'ag_lan',
        'leader_reply',
        'Bật Auto cho Minh.' + team_op(op='set_resonance', agent='minh', on=True),
    )
    w.chat('Bật Auto cho Minh', 'f4')
    notes = w.last_from('ag_lan')['meta']['notes']
    kinds = [e['kind'] for e in w.teams.events(team_id)]
    check(
        'F4 the Auto command called the host exactly once',
        [c for c in w.host.calls if c[0] == 'resonance']
        == [('resonance', 'minh', True, 'leader:ag_lan')],
        w.host.calls,
    )
    check(
        'F4 the team log has both the Auto event and the wake failure',
        'agent_set_resonance' in kinds and 'agent_wake_failed' in kinds,
        kinds,
    )
    wake_events = [e for e in w.teams.events(team_id) if e['kind'] == 'agent_wake_failed']
    check(
        'F4 the wake failure event records the assistant and the cause',
        wake_events
        and wake_events[-1]['after']['agent_key'] == 'ag_minh'
        and 'locked' in wake_events[-1]['after']['error'],
        wake_events,
    )
    check(
        'F4 the note says Auto IS on, only not woken right away (the command is not reported failed)',
        any('Auto đã bật' in n for n in notes) and not any('không áp' in n.lower() for n in notes),
        notes,
    )
    system_texts = [m['content'] for m in w.messages() if m['author_kind'] == 'system']
    check(
        'F4 a system message says the leader turned Auto on',
        any('bật Auto cho' in text for text in system_texts),
        system_texts,
    )


# ------------------------------------------------------------------
# F5: set_caps blocks NaN, infinity and wrong types before writing
# ------------------------------------------------------------------
BAD_CAPS = [
    {'busy_wait_s': float('nan')},
    {'busy_wait_s': float('inf')},
    {'task_turns': float('-inf')},
    {'task_steps': float('nan')},
    {'help_depth': '1e400'},
    {'mentions': 'NaN'},
    ['task_turns', 3],
    {'task_turns': [3]},
    {'task_turns': True},
]


def caps_refuse_bad_numbers():
    w = World('caps-nan')
    team_id = w.team['team_id']
    caps_before = w.teams.get(team_id)['caps']
    for bad in BAD_CAPS:
        got = outcome_of(lambda: w.teams.set_caps(team_id, bad))
        check(
            f'F5 set_caps({bad!r}) is refused with TeamError (4xx), no other error',
            got == 'rejected',
            got,
        )
    # 17/11/2026: daily_turns is a retired cap. A save that still names it drops it, whatever the
    # value, instead of failing.
    try:
        w.teams.set_caps(team_id, {'daily_turns': '1e400'})
        got = 'accepted'
    except Exception as ex:  # noqa: BLE001
        got = f'crash {type(ex).__name__}'
    check(
        "F5 set_caps({'daily_turns': '1e400'}): retired cap, ignored (no error, nothing written)",
        got == 'accepted' and w.teams.get(team_id)['caps']['daily_turns'] is None,
        got,
    )
    caps_after = w.teams.get(team_id)['caps']
    check(
        'F5 no broken value was written',
        caps_after == caps_before
        and all(
            v is None or (isinstance(v, (int, float)) and math.isfinite(v))
            for v in caps_after.values()
        ),
        caps_after,
    )
    as_json = json.dumps(caps_after, allow_nan=True)
    check(
        'F5 caps_json is still standard JSON (no NaN/Infinity)',
        'NaN' not in as_json and 'Infinity' not in as_json,
        caps_after,
    )
    for bad in (float('nan'), float('inf')):
        got = outcome_of(lambda: TR.TeamRunner._cap_value(bad))
        check(
            f'F5 a cap inside the authority box {bad!r} is refused with TeamError',
            got == 'rejected',
            got,
        )
    check(
        'F5 control: a valid finite number is still saved',
        w.teams.set_caps(team_id, {'busy_wait_s': 60.5})['caps']['busy_wait_s'] == 60.5,
    )


# ------------------------------------------------------------------
# F6 (review round 2 #1): a second cancel during the final lock check still releases the lock
# ------------------------------------------------------------------
def double_cancel_releases():
    w = World('double-cancel')
    w.runner.busy_lease_s, w.runner.job_lease_s, w.runner.lease_renew_s = 5, 5, 1
    real_busy_turn = w.teams.busy_turn
    final_checks = {'n': 0}

    def slow_busy_turn(key, *rest):
        final_checks['n'] += 1
        time.sleep(0.5)
        return real_busy_turn(key, *rest)

    async def hang(req):
        await asyncio.sleep(30)
        return 'không tới đây'

    w.teams.busy_turn = slow_busy_turn
    w.engines.say('ag_minh', 'work', hang)
    result = {}

    async def drive():
        job = w.submit_job('Việc treo', 'f6')
        await w.runner.dispatch_once(wait=False)
        await wait_until(lambda: len(w.engines.calls) >= 1, timeout=WAIT)
        job_task = w.runner._jobs[job]
        job_task.cancel()
        # Now inside the final check (slow store read).
        await wait_until(lambda: final_checks['n'] >= 1, timeout=WAIT)
        job_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(job_task), WAIT)
        except BaseException:  # noqa: BLE001
            pass
        await wait_until(lambda: w.teams.busy_of('ag_minh') is None, timeout=WAIT)
        in_process_lock = w.runner._locks.get('ag_minh')
        result['locked'] = bool(in_process_lock and in_process_lock.locked())
        result['row'] = w.teams.busy_of('ag_minh')

    try:
        asyncio.run(drive())
    finally:
        w.teams.busy_turn = real_busy_turn
    check(
        'F6 second cancel during the final check: both the in-process lock and the lock row are released',
        final_checks['n'] >= 1 and result.get('locked') is False and result.get('row') is None,
        (final_checks, result),
    )


# ------------------------------------------------------------------
# F7 (review round 2 #3): a job lost while waiting for the lock never calls the engine
# ------------------------------------------------------------------
def job_lost_while_waiting():
    w = World('lost-in-wait')
    other = w.add_team('khac4', members=('minh',), leader=None)
    w.teams.acquire_busy('ag_minh', other['team_id'], 'tu_hold', lease_s=30)
    w.engines.say('ag_minh', 'work', 'Không được gọi.')
    job = w.submit_job('Việc mất khi chờ', 'f7')
    minh_turns = {}

    async def drive():
        await w.runner.dispatch_once(wait=False)
        await wait_until(
            lambda: (w.tasks.get_task(job) or {}).get('status') == 'team_running', timeout=WAIT
        )
        w.hand_job_to_other_worker(job)
        await pause(0.3)  # a few renewal beats see the job has moved on
        w.teams.release_busy('ag_minh', 'tu_hold')
        await w.runner.wait_jobs()
        minh_turns['turns'] = [
            t for t in w.teams.turns(w.team['team_id']) if t['agent_key'] == 'ag_minh'
        ]

    asyncio.run(drive())
    check(
        'F7 job lost while waiting for the lock: engine not called, turn refunded',
        not w.engines.calls
        and all(t['status'] == 'refunded' for t in minh_turns['turns'])
        and minh_turns['turns'],
        (len(w.engines.calls), [t['status'] for t in minh_turns.get('turns', [])]),
    )
    check(
        'F7 the agent lock is released after dropping the turn',
        w.teams.busy_of('ag_minh') is None,
        w.teams.busy_of('ag_minh'),
    )


# ------------------------------------------------------------------
# F8 (review round 2 #4): losing the agent lock again and again blocks the job, no endless reruns
# ------------------------------------------------------------------
def repeated_lock_loss_blocks():
    w = World('requeue-cap')
    other = w.add_team('khac5', members=('minh',), leader=None)
    w.teams.set_caps(w.team['team_id'], {'task_turns': {'unlimited': True}})
    steals = []

    async def always_stolen(req):
        steals.append(req['turn_id'])
        w.teams.release_busy('ag_minh', req['turn_id'])
        w.teams.acquire_busy('ag_minh', other['team_id'], f'tu_s{len(steals)}', lease_s=0.15)
        await pause(0.3)
        return 'Bản bị mất.'

    w.engines.say('ag_minh', 'work', *([always_stolen] * 6))
    job = w.submit_job('Việc mất khoá lặp', 'f8')
    w.run_jobs()
    task = w.tasks.get_task(job)
    check(
        f'F8 repeated lock loss: runs at most {TR.LEASE_REQUEUE_MAX + 1} times then blocks the job '
        '(Unlimited still does not run forever)',
        len(steals) == TR.LEASE_REQUEUE_MAX + 1
        and task['status'] != 'team_running'
        and task['status'] != 'done',
        (len(steals), task['status']),
    )


for case in (
    busy_lock_taken,
    store_fails_once,
    store_down_past_lease,
    job_taken_mid_step,
    agent_lock_lost_mid_step,
    renew_while_waiting,
    server_ceiling_row,
    auto_on_wake_fails,
    caps_refuse_bad_numbers,
    double_cancel_releases,
    job_lost_while_waiting,
    repeated_lock_loss_blocks,
):
    case()

print(f'\n{len(failures)} FAIL' if failures else '\nALL OK')
raise SystemExit(1 if failures else 0)
