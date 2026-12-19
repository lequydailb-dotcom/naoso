"""Team chat GOAL T1 (exports/reviews/GOAL-TEAM-CHAT-T1-T4-COMPLETE.md, sections 4.2, 9, 12.11, 12.12).

Run with `python tests/run.py team_t1_goal -v`.

The real runner and stores on throwaway SQLite files, with a scripted engine (no model is called).
Concurrency is proven with Events that have a deadline, never with a short fixed sleep. Cases:
- G1 authority is pinned per turn: a turn never benefits from a grant made after it began
  (revoke then re-grant mid-turn, a grant while the turn started under limited authority, both for
  a chat reply and for a plan step). Control: unchanged authority applies the commands, and
  set_cap does not swap the authority row.
- G2 Priority through the host path: A is inside the engine, B and C wait, C gets the star, so the
  engine order is A, C, B; A runs once and is not interrupted; a second kick while A runs opens
  nothing beyond the pool.
- G3 the busy lock and the job claim are renewed throughout a long turn, and renewal stops when the
  turn ends or is cancelled.
- G4 `running_jobs` is a fixed server limit, no longer an owner cap that was accepted but ignored.
- G5 the limits table, and "Không giới hạn" (unlimited) for the owner's caps.
- G6 the leader's `set_resonance` rule (only assistants this team manages, only under full
  authority).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-goal-')
TEMP = Path(tempfile.mkdtemp(prefix='naota-team-goal-w-'))

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

fails = []
# Deadline for every Event wait: roomy enough for a slow machine, and a stuck case fails instead
# of hanging the suite.
WAIT = 10.0
# Full authority as the owner's grant dialog sends it.
FULL = {
    'caps': {'task_turns': {'unlimited': True}},
    'ceilings': {
        'task_turns': {'unlimited': True},
        'daily_turns': 200,
        'task_steps': 20,
        'help_depth': 3,
    },
    'can_interrupt': False,
    'providers_unlimited': ['aux'],
    'billing': 'subscription',
}
# The note a command gets when the authority changed after its turn began.
PIN_NOTE = 'đã đổi sau khi lượt này bắt đầu'
_world_numbers = itertools.count(1)


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


def directive(**op):
    return f'\n<!-- NAOTA_TEAM: {json.dumps(op, ensure_ascii=False)} -->'


def run(coro):
    return asyncio.run(coro)


async def wait_until(cond, timeout=WAIT, step=0.02):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(step)
    return True


class FakeAdmin:
    """Host side of the leader's admin commands; this stand-in only remembers what was asked."""

    def __init__(self):
        self.agents = {
            slug: {'name': slug.capitalize(), 'prompt': slug}
            for slug in ('lan', 'minh', 'hoa', 'tu')
        }
        self.keys = {slug: f'ag_{slug}' for slug in self.agents}
        self.calls = []
        self.resonance = {}

    def register(self, root, slug):
        self.keys.setdefault(slug, f'ag_{slug}')
        return {'agent_key': self.keys[slug], 'slug': slug}

    def exists(self, root, slug):
        return slug in self.agents

    def create_agent(self, root, name, role, prompt):
        slug = name.lower()
        self.agents[slug] = {'name': name, 'prompt': prompt}
        return slug

    def edit_prompt(self, root, slug, prompt):
        self.agents[slug]['prompt'] = prompt
        self.calls.append(('edit', slug))

    def set_resonance(self, root, slug, on, by):
        self.resonance[slug] = (on, by)
        self.calls.append(('resonance', slug, on, by))

    def slug_of(self, key):
        return next((slug for slug, known in self.keys.items() if known == key), None)


class ScriptedEngine:
    """Answers queue per (agent, role); an async callable answer is awaited with the request."""

    def __init__(self):
        self.answers = {}
        self.calls = []

    def say(self, agent, role, *answers):
        self.answers.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def answer(req):
            self.calls.append(req)
            pending = self.answers.get((agent_key, role)) or []
            text = pending.pop(0) if pending else f'{agent_key} {role} xong'
            if callable(text):
                text = await text(req)
            return {'text': text}

        return 'aux', 'fake-model', answer


class World:
    """Numbered folder with its own stores, a runner with the fake admin, and a first team."""

    def __init__(self, label, members=('lan', 'minh')):
        self.folder = TEMP / f'{next(_world_numbers):02d}-{label}'
        self.folder.mkdir()
        self.ss = sessions.SessionStore(db_path=self.folder / 'chat.db')
        self.ts = task_store.TaskStore(self.folder / 'kanban.sqlite3')
        self.tm = team_store.TeamStore(self.folder / 'team.sqlite3')
        self.fake = ScriptedEngine()
        self.admin = FakeAdmin()
        self.members = members
        self.runner = TR.TeamRunner(
            teams=self.tm,
            tasks=self.ts,
            sessions=self.ss,
            engine_for=self.fake.engine_for,
            agent_info=self._agent_info,
            admin=self.admin,
        )
        self.team = self.new_team(label)
        self.tid = self.team['team_id']

    def _agent_info(self, root, key):
        slug = self.admin.slug_of(key)
        if not slug or slug not in self.admin.agents:
            return None
        known = self.admin.agents[slug]
        return {
            'slug': slug,
            'name': known['name'],
            'system': known['prompt'],
            'model': '',
            'model_provider': '',
        }

    def new_team(self, name, members=None, leader='ag_lan'):
        team_id = team_store.new_team_id()
        brain = str(self.folder)
        session_id = self.ss.create_session(brain=brain, channel=f'team:{team_id}')
        self.tm.create_team(brain, name, '', session_id, team_id=team_id)
        for slug in members or self.members:
            self.tm.add_member(team_id, self.admin.keys[slug], slug)
        if leader:
            self.tm.set_leader(team_id, leader)
        return self.tm.get(team_id)

    def messages(self, team=None):
        session_id = (team or self.team)['session_id']
        return self.ss.get_team_messages_page(session_id, limit=200)['messages']

    def last_from(self, key='ag_lan'):
        return [
            m for m in self.messages() if m['author_kind'] == 'agent' and m['author_ref'] == key
        ][-1]

    def chat(self, text, key):
        return run(self.runner.run_replies(self.runner.submit(self.tid, text, client_msg_id=key)))

    def job(self, team_id, text, key, mentions=None):
        return self.runner.submit(team_id, text, mentions=mentions, as_job=True, client_msg_id=key)[
            'task_id'
        ]

    def grant(self):
        return self.runner.grant_authority(self.tid, FULL, by='owner')

    def limits(self):
        return self.runner.authority_view(self.tid).get('limits') or []

    def lease_tasks(self):
        # A head without the renewal heartbeat has no such attribute: treat it as empty so the
        # behaviour checks still run and fail where they should.
        return getattr(self.runner, '_lease_tasks', set())


def has_pin_note(message):
    return any(PIN_NOTE in n for n in message['meta']['notes'])


def g1_regrant_mid_turn():
    """G1a: full authority at the start; the owner revokes and re-grants during the turn."""
    w = World('regrant')
    first_grant = w.grant()

    async def flip_authority(req):
        w.runner.revoke_authority(w.tid, by='owner', reason='thử')
        w.grant()
        return 'Được.' + directive(op='add_member', slug='hoa')

    w.fake.say('ag_lan', 'leader_reply', flip_authority)
    w.chat('Thêm người', 'a1')
    answer = w.last_from()
    turn = w.tm.turn(answer['meta']['turn_id'])
    check(
        'G1a thu hồi rồi cấp lại giữa lượt: lệnh add_member của lượt cũ KHÔNG áp',
        not w.tm.is_active_member(w.tid, 'ag_hoa'),
    )
    check(
        'G1a ghi chú trên tin nói rõ quyền đã đổi sau khi lượt bắt đầu',
        has_pin_note(answer),
        answer['meta']['notes'],
    )
    check(
        'G1a lượt ghim đúng dòng Toàn quyền lúc giữ chỗ (dòng cũ, khác dòng mới)',
        turn.get('authority_id') == first_grant['id']
        and w.tm.active_authority(w.tid)['id'] != first_grant['id'],
        turn,
    )
    leader_adds = [
        e
        for e in w.tm.events(w.tid)
        if e['kind'] == 'member_added' and e['by'].startswith('leader:')
    ]
    check('G1a không có sự kiện member_added nào của trưởng nhóm', not leader_adds)

    # The NEXT turn, reserved after the re-grant, does get the new authority.
    w.fake.say('ag_lan', 'leader_reply', 'Thêm lại.' + directive(op='add_member', slug='hoa'))
    w.chat('Thêm người lần nữa', 'a2')
    check(
        'G1a lượt mới sau khi cấp lại thì dùng được quyền mới',
        w.tm.is_active_member(w.tid, 'ag_hoa'),
    )


def g1_grant_mid_turn():
    """G1b: the turn starts under limited authority and the owner grants during it."""
    w = World('grantmid')
    seen = {}

    async def grant_during_turn(req):
        seen['block'] = '## Toàn quyền' in req['prompt']
        w.grant()
        return 'Được.' + directive(op='add_member', slug='hoa')

    w.fake.say('ag_lan', 'leader_reply', grant_during_turn)
    w.chat('Thêm người', 'b1')
    answer = w.last_from()
    check(
        'G1b lượt bắt đầu ở Quyền giới hạn: lời nhắc không có khối Toàn quyền',
        seen.get('block') is False,
        seen,
    )
    check(
        'G1b chủ cấp giữa lượt: lệnh của lượt đó KHÔNG áp',
        not w.tm.is_active_member(w.tid, 'ag_hoa'),
    )
    check(
        'G1b ghi chú nói rõ lượt cũ không dùng quyền mới',
        has_pin_note(answer),
        answer['meta']['notes'],
    )
    turn = w.tm.turn(answer['meta']['turn_id'])
    check(
        'G1b lượt ghim None (Quyền giới hạn)',
        'authority_id' in turn and turn['authority_id'] is None,
    )


def g1_stable_authority():
    """G1c control: authority never changes, so set_cap and add_member both apply."""
    w = World('stable')
    w.grant()
    commands = directive(op='set_cap', cap='task_steps', value=15) + directive(
        op='add_member', slug='hoa'
    )
    w.fake.say('ag_lan', 'leader_reply', 'Được.' + commands)
    w.chat('Thêm người', 'c1')
    answer = w.last_from()
    check(
        'G1c đối chứng: Toàn quyền không đổi thì set_cap và add_member cùng áp',
        w.tm.is_active_member(w.tid, 'ag_hoa')
        and w.runner.effective_caps(w.tid)['task_steps'] == 15
        and not has_pin_note(answer),
        answer['meta']['notes'],
    )
    check(
        'G1c lượt của thành viên không phải trưởng nhóm không mang ghim quyền',
        all(t.get('authority_id') is None for t in w.tm.turns(w.tid) if t['agent_key'] != 'ag_lan'),
    )
    # While the pin is still current the prompt keeps its full authority block.
    check(
        'G1c lời nhắc của lượt có ghim còn hiệu lực có khối Toàn quyền',
        '## Toàn quyền' in w.fake.calls[-1]['prompt'],
    )


def g1_plan_step():
    """G1d: the plan step of a team job (_job_tick/_apply_step) follows the same pin rule."""
    w = World('planpin')
    w.grant()

    async def flip_during_plan(req):
        w.runner.revoke_authority(w.tid, by='owner')
        w.grant()
        return 'Tôi tự làm: xong.' + directive(op='add_member', slug='hoa')

    w.fake.say('ag_lan', 'plan', flip_during_plan)
    job = w.job(w.tid, 'Lên kế hoạch tuần', 'd1')
    run(w.runner.dispatch_once(wait=True))
    plan_message = [
        m for m in w.messages() if m['author_kind'] == 'agent' and m.get('task_id') == job
    ][-1]
    check(
        'G1d bước plan: cấp lại giữa bước thì lệnh quản trị bị từ chối, việc vẫn xong bằng kết quả chữ',
        not w.tm.is_active_member(w.tid, 'ag_hoa')
        and w.ts.get_task(job)['status'] == 'done'
        and has_pin_note(plan_message),
        (w.ts.get_task(job)['status'], plan_message['meta']['notes']),
    )


def g2_priority():
    """G2: the priority star reorders the line while A is still inside the engine."""
    w = World('prio')
    other_team = w.new_team('prio-khac', members=('tu',), leader='ag_tu')
    w.runner.max_parallel_teams = 1
    # Since 17/11/2026 jobs only queue when the machine sets a cap (NAOTA_TEAM_JOBS), and only then
    # does the star order the line, so this case runs one job at a time.
    w.runner.team_jobs = 1
    engine_order = []
    signals = {}

    def titled_engine(team, key, role):
        async def answer(req):
            current = req['prompt'].split('## Việc hiện tại', 1)[-1][:200]
            title = next((t for t in ('JOBA', 'JOBB', 'JOBC', 'JOBD') if t in current), '?')
            engine_order.append(title)
            if title == 'JOBA':
                signals['a_started'].set()
                await asyncio.wait_for(signals['release_a'].wait(), WAIT)
            return {'text': f'{title} xong'}

        return 'aux', 'fake', answer

    w.runner.engine_for = titled_engine

    async def star_while_a_runs():
        signals['release_a'], signals['a_started'] = asyncio.Event(), asyncio.Event()
        ids = {
            title: w.job(w.tid, title, title, mentions=['ag_minh'])
            for title in ('JOBA', 'JOBB', 'JOBC')
        }
        first_kick = await w.runner.dispatch_once(wait=False)
        await asyncio.wait_for(signals['a_started'].wait(), WAIT)
        # Another team's job arrives AFTER A started; the one-slot pool is busy, so the second kick
        # must not open it.
        ids['JOBD'] = w.job(other_team['team_id'], 'JOBD', 'JOBD', mentions=['ag_tu'])
        version = w.ts.team_queue(w.tid)['version']
        w.ts.team_priority(ids['JOBC'], True, version)
        waiting = [t['title'] for t in w.ts.team_queue(w.tid)['waiting']]
        second_kick = await w.runner.dispatch_once(wait=False)  # A is still running here
        running_during = sorted(t['id'] for t in w.ts.team_running_tasks())
        pool_during = dict(w.runner._pool)
        signals['release_a'].set()
        for _ in range(6):
            await w.runner.wait_jobs()
            await w.runner.dispatch_once(wait=True)
        return ids, first_kick, waiting, second_kick, running_during, pool_during

    ids, first_kick, waiting, second_kick, running_during, pool_during = run(star_while_a_runs())
    own_team_order = [title for title in engine_order if title in ('JOBA', 'JOBB', 'JOBC')]
    check('G2 ưu tiên C lúc A đang chạy: hàng chờ C trước B', waiting == ['JOBC', 'JOBB'], waiting)
    check(
        'G2 thứ tự engine của nhóm: A, C, B',
        own_team_order == ['JOBA', 'JOBC', 'JOBB'],
        engine_order,
    )
    a_turns = [t['status'] for t in w.tm.turns(w.tid) if t['task_id'] == ids['JOBA']]
    check(
        'G2 A chạy đúng một lần, không bị ngắt hay chạy lại',
        engine_order.count('JOBA') == 1
        and w.ts.get_task(ids['JOBA'])['status'] == 'done'
        and a_turns == ['ok']
        and not [
            s
            for s in w.tm.steps(ids['JOBA'])
            if s['status'] in ('interrupted', 'cancelled', 'failed')
        ],
        a_turns,
    )
    check(
        'G2 kick thứ hai lúc A chạy không mở thêm việc (pool 1: không C, không việc của nhóm khác)',
        first_kick == [ids['JOBA']]
        and second_kick == []
        and running_during == [ids['JOBA']]
        and pool_during == {ids['JOBA']: w.tid},
        (first_kick, second_kick, running_during, pool_during),
    )
    check(
        'G2 mọi việc xong, mỗi việc một lượt engine',
        all(w.ts.get_task(job)['status'] == 'done' for job in ids.values())
        and sorted(engine_order) == ['JOBA', 'JOBB', 'JOBC', 'JOBD'],
        engine_order,
    )


def g3_lease_renewal():
    """G3: busy lock and job claim are renewed during a long turn (heartbeat, layer 1)."""
    # Short leases so expiry shows within tenths of a second. Both the module constant (an older
    # build read it at call time) and the runner attributes are set.
    TR.BUSY_LEASE_S = 0.3
    w = World('lease')
    outsider = w.new_team('lease-khac', members=('minh',), leader=None)
    w.runner.busy_lease_s, w.runner.job_lease_s, w.runner.lease_renew_s = 0.3, 0.3, 0.05
    lease = {}

    def busy_row(key):
        with w.tm._conn() as conn:
            # A team turn holds the per-thread row `<agent>#<team>`, not the bare agent row.
            row = conn.execute(
                'SELECT * FROM agent_busy WHERE agent_key=? OR agent_key LIKE ?', (key, key + '#%')
            ).fetchone()
            return dict(row) if row else None

    async def outlive_both_leases(req):
        busy_at_start = busy_row('ag_minh')
        claim_at_start = w.ts.get_task(req['task_id'])['claim_expires_at']
        lease['b0'], lease['c0'] = busy_at_start, claim_at_start
        # Wait (on a condition, with a deadline) until both ORIGINAL expiries are well behind us.
        original_end = max(busy_at_start['lease_until'], claim_at_start) + 0.25
        lease['waited'] = await wait_until(lambda: time.time() > original_end)
        now = time.time()
        lease['busy_now'] = w.tm.busy_of('ag_minh', now)
        lease['intruder'] = w.tm.acquire_busy(
            'ag_minh', outsider['team_id'], 'tu_intruder', lease_s=10, now=now
        )
        lease['c1'] = w.ts.get_task(req['task_id'])['claim_expires_at']
        lease['now'] = now
        return 'Xong phần việc.'

    w.fake.say('ag_minh', 'work', outlive_both_leases)
    long_job = w.job(w.tid, 'Việc dài', 'l1', mentions=['ag_minh'])

    async def finish_long_job():
        await w.runner.dispatch_once(wait=True)
        return await wait_until(lambda: not w.lease_tasks(), timeout=WAIT)

    drained = run(finish_long_job())
    check(
        'G3 bước dài: đã quá hạn gốc của khoá bận và hạn giữ việc',
        lease.get('waited') is True,
        lease,
    )
    check(
        'G3 khoá bận được gia hạn: vẫn thuộc đúng lượt, tiến trình khác không giành được agent',
        lease.get('busy_now') is not None
        and lease['busy_now']['turn_id'] == lease['b0']['turn_id']
        and lease.get('intruder') is False,
        lease,
    )
    check(
        'G3 hạn giữ việc được gia hạn trong lúc bước chạy (không chỉ ở điểm điều phối)',
        lease.get('c1', 0) > lease.get('c0', 0) and lease['c1'] > lease['now'],
        lease,
    )
    check(
        'G3 lượt xong: dừng gia hạn, khoá bận đã nhả, việc xong',
        drained and busy_row('ag_minh') is None and w.ts.get_task(long_job)['status'] == 'done',
        (drained, busy_row('ag_minh')),
    )

    # Cancelling mid-turn stops the renewal and frees the lock. An older head let the intruder above
    # keep the lock, so drop it first for this case to run at all.
    w.tm.release_busy('ag_minh', 'tu_intruder')
    started = {}

    async def hang_until_cancelled(req):
        started['event'].set()
        await asyncio.wait_for(asyncio.Event().wait(), WAIT)
        return 'không tới đây'

    w.fake.say('ag_minh', 'work', hang_until_cancelled)
    doomed = w.job(w.tid, 'Việc bị huỷ', 'l2', mentions=['ag_minh'])

    async def cancel_mid_turn():
        started['event'] = asyncio.Event()
        await w.runner.dispatch_once(wait=False)
        await asyncio.wait_for(started['event'].wait(), WAIT)
        renewing = len(w.lease_tasks())
        w.runner.cancel_job(doomed, 'chủ huỷ')
        await w.runner.wait_jobs()
        stopped = await wait_until(lambda: not w.lease_tasks(), timeout=WAIT)
        return renewing, stopped

    renewing, stopped = run(cancel_mid_turn())
    check(
        'G3 huỷ giữa lượt: có nhịp gia hạn lúc chạy, dừng sau khi huỷ, khoá bận đã nhả',
        renewing == 1
        and stopped
        and busy_row('ag_minh') is None
        and w.ts.get_task(doomed)['status'] == 'cancelled',
        (renewing, stopped, busy_row('ag_minh'), w.ts.get_task(doomed)['status']),
    )
    TR.BUSY_LEASE_S = 900.0


def g4_running_jobs():
    """G4: running_jobs is a fixed server limit."""
    w = World('runjobs')
    try:
        w.tm.set_caps(w.tid, {'running_jobs': 3})
        refused = False
    except team_store.TeamError:
        refused = True
    check(
        'G4 chủ không đặt được running_jobs (giới hạn máy chủ, trước đây nhận mà không có tác dụng)',
        refused,
    )
    # A row written before this build stored running_jobs=9.
    with w.tm._Tx(w.tm) as conn:
        conn.execute(
            'UPDATE teams SET caps_json=? WHERE team_id=?',
            (json.dumps({'running_jobs': 9, 'no_progress': 5}), w.tid),
        )
    # 2026-11-12 raised it to 3 jobs per team (from 1), 17/11/2026 removed the cap. Whatever an old
    # row stored is still not what applies.
    stored_caps = w.tm.get(w.tid)['caps']
    check(
        'G4 dòng cũ vẫn hiện giá trị đang áp (không giới hạn việc, 2 lần không tiến triển)',
        stored_caps['running_jobs'] is None and stored_caps['no_progress'] == 2,
    )
    w.runner.max_parallel_teams = 3
    for title in ('R1', 'R2'):
        w.job(w.tid, title, title, mentions=['ag_minh'])

    async def kick_twice():
        claimed = await w.runner.dispatch_once(wait=False)
        running = len(w.ts.team_queue(w.tid)['running'])
        again = await w.runner.dispatch_once(wait=False)
        await w.runner.wait_jobs()
        return claimed, running, again

    claimed, running, again = run(kick_twice())
    # 17/11/2026, the owner wants jobs in parallel, waiting on each other only for a result they
    # need: both of Minh's jobs start and Minh takes their turns one at a time
    # (test_team_parallel_jobs.py).
    check(
        'G4 nhóm có hai việc chờ: cả hai chạy ngay, kick lại không mở thêm gì',
        len(claimed) == 2 and running == 2 and again == [],
        (claimed, running, again),
    )
    table = {(row['category'], row['key']): row for row in w.limits()}
    check(
        'G4 bảng giới hạn: running_jobs và no_progress thuộc máy chủ, không thuộc trần của chủ',
        ('server', 'running_jobs') in table
        and table[('server', 'running_jobs')]['value'] is None
        and table[('server', 'no_progress')]['value'] == 2
        and ('owner', 'running_jobs') not in table
        and ('owner', 'no_progress') not in table,
        sorted(table),
    )


def g5_limits_table():
    """G5: the limits table and "Không giới hạn" for the owner's caps."""
    w = World('limits')
    rows = w.limits()
    categories = {row['category'] for row in rows}
    owner_rows = {row['key']: row for row in rows if row['category'] == 'owner'}
    check(
        'G5 bảng có đủ bốn nhóm: chủ, trưởng nhóm (Toàn quyền), máy chủ, nhà cung cấp',
        categories == {'owner', 'leader', 'server', 'provider'},
        categories,
    )
    can_be_unlimited = {key for key, row in owner_rows.items() if row['unlimited_ok']}
    check(
        'G5 trần của chủ: ba trần có Không giới hạn, @ mỗi tin và thời gian chờ thì không',
        # T3 added judge_daily (part J) and agent_daily_calls (part L), both allowed unlimited too.
        bool(owner_rows)
        and {'task_turns', 'task_steps', 'help_depth'}
        <= can_be_unlimited
        <= {'task_turns', 'task_steps', 'help_depth', 'judge_daily', 'agent_daily_calls'}
        and not owner_rows['mentions']['unlimited_ok']
        and not owner_rows['busy_wait_s']['unlimited_ok'],
        owner_rows,
    )
    check(
        'G5 không còn trần lượt mỗi ngày trong bảng của chủ (17/11/2026)',
        'daily_turns' not in owner_rows,
        sorted(owner_rows),
    )
    check(
        'G5 không dòng máy chủ hay nhà cung cấp nào có Không giới hạn (không quảng cáo bỏ mọi giới hạn)',
        rows
        and not [
            row for row in rows if row['category'] in ('server', 'provider') and row['unlimited_ok']
        ],
    )
    check(
        'G5 dòng trưởng nhóm: Quyền giới hạn thì chưa chỉnh được',
        rows
        and all(
            not row['granted'] and not row['editable']
            for row in rows
            if row['category'] == 'leader'
        ),
    )
    w.grant()
    leader_rows = {row['key']: row for row in w.limits() if row['category'] == 'leader'}
    check(
        'G5 Toàn quyền: dòng trưởng nhóm theo trần tối đa của chủ (Không giới hạn là null)',
        bool(leader_rows)
        and leader_rows['task_turns']['value'] is None
        and leader_rows['task_steps']['value'] == 20
        and leader_rows['task_turns']['editable']
        and leader_rows['task_turns']['model_turns']
        and not leader_rows['help_depth']['model_turns'],
        leader_rows,
    )
    check(
        'G5 Toàn quyền: trần tối đa daily_turns của hộp cấp quyền không thành dòng trưởng nhóm',
        'daily_turns' not in leader_rows,
        sorted(leader_rows),
    )
    w.runner.revoke_authority(w.tid)
    try:
        w.tm.set_caps(w.tid, {'help_depth': {'unlimited': True}, 'task_steps': None})
    except team_store.TeamError as ex:  # an older head had no unlimited owner caps yet
        print(f'  (set_caps Không giới hạn bị từ chối: {ex})')
    caps = w.tm.get(w.tid)['caps']
    check(
        'G5 chủ đặt Không giới hạn: lưu null, không thay bằng số lớn',
        caps['help_depth'] is None and caps['task_steps'] is None,
        caps,
    )
    applied = w.runner.effective_caps(w.tid)
    check(
        'G5 Không giới hạn của chủ có hiệu lực ở trần đang áp; dòng Hôm nay đã dùng không có giới hạn',
        applied['help_depth'] is None
        and applied['daily_turns'] is None
        and w.runner.usage(w.tid)['cap'] is None,
    )
    w.chat('Chào', 'g5')
    check('G5 lượt chạy được, không có trần ngày', w.last_from()['meta']['applied'])
    for malformed in (
        {'mentions': None},
        {'busy_wait_s': {'unlimited': True}},
        {'task_turns': True},
        {'task_turns': -1},
    ):
        try:
            w.tm.set_caps(w.tid, malformed)
            rejected = False
        except team_store.TeamError:
            rejected = True
        check(f'G5 trần sai khuôn bị từ chối: {malformed}', rejected)
    w.tm.set_caps(w.tid, {'help_depth': 3})
    check('G5 đặt lại số sau Không giới hạn', w.tm.get(w.tid)['caps']['help_depth'] == 3)
    w.tm.set_caps(w.tid, {'daily_turns': 5})
    check(
        'G5 gửi trần ngày (đã bỏ) vẫn lưu được, trần ngày vẫn không giới hạn',
        w.tm.get(w.tid)['caps']['daily_turns'] is None,
    )


def g6_set_resonance():
    """G6: when a leader may switch an assistant's Auto (resonance) on (GOAL 4.3, 9)."""
    w = World('resonance', members=('lan', 'minh', 'hoa'))
    # The owner has switched Auto off for both Minh and Hoa.
    w.admin.resonance['minh'] = (False, 'owner')
    w.admin.resonance['hoa'] = (False, 'owner')
    w.grant()

    def leader_asks_auto_on(agent, text, key):
        w.fake.say(
            'ag_lan',
            'leader_reply',
            'Bật Auto.' + directive(op='set_resonance', agent=agent, on=True),
        )
        w.chat(text, key)

    leader_asks_auto_on('minh', 'Bật Auto cho Minh', 'r1')
    answer = w.last_from()
    check(
        'G6 trợ lý chỉ tham gia (nhóm không quản lý), chủ đã tắt: trưởng nhóm Toàn quyền KHÔNG bật lại được',
        w.admin.resonance['minh'] == (False, 'owner')
        and not [call for call in w.admin.calls if call[0] == 'resonance']
        and any('do nhóm này quản lý' in n for n in answer['meta']['notes']),
        (w.admin.resonance, answer['meta']['notes']),
    )
    manager = w.new_team('resonance-khac', members=('hoa', 'tu'), leader='ag_tu')
    w.tm.set_managed(manager['team_id'], 'ag_hoa', True)
    leader_asks_auto_on('hoa', 'Bật Auto cho Hoa', 'r2')
    check(
        'G6 trợ lý do NHÓM KHÁC quản lý: trưởng nhóm này không bật được',
        w.admin.resonance['hoa'] == (False, 'owner'),
    )
    w.tm.set_managed(w.tid, 'ag_minh', True)
    w.runner.revoke_authority(w.tid)
    leader_asks_auto_on('minh', 'Bật Auto cho Minh', 'r3')
    check(
        'G6 nhóm quản lý nhưng Quyền giới hạn: không bật được',
        w.admin.resonance['minh'] == (False, 'owner'),
    )
    w.grant()
    leader_asks_auto_on('minh', 'Bật Auto cho Minh', 'r4')
    logged = [e for e in w.tm.events(w.tid) if e['kind'] == 'agent_set_resonance']
    check(
        'G6 nhóm quản lý và Toàn quyền: bật được, ghi by=leader và có nhật ký team_events',
        w.admin.resonance['minh'] == (True, 'leader:ag_lan')
        and len(logged) == 1
        and logged[0]['by'] == 'leader:ag_lan',
        (w.admin.resonance, logged),
    )


g1_regrant_mid_turn()
g1_grant_mid_turn()
g1_stable_authority()
g1_plan_step()
g2_priority()
g3_lease_renewal()
g4_running_jobs()
g5_limits_table()
g6_set_resonance()

print(f'\n{len(fails)} FAIL' if fails else '\nALL OK')
raise SystemExit(1 if fails else 0)
