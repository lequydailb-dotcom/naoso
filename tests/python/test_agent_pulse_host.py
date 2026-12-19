"""T3: the adaptive pulse host (design sections 3.2-3.4, 5.1, 5.5, 9.1; GOAL 12 cases 7, 15, 23, 24).

    python tests/run.py agent_pulse_host -v

Uses real stores (resonance.sqlite3, team.sqlite3, kanban, a throwaway chat session) with a FAKE
clock and a FAKE engine that only counts its calls, so no model is ever reached. Covered here:
- schedules are claimed by compare-and-swap, a restart never runs a turn twice, and a busy agent
  is pushed back 60 seconds without spending an attempt;
- the busy lock is tried before the ledger reservation, which itself happens before the engine; an
  exhausted quota parks the row in "waiting for quota" with no model call;
- pause, off and hibernation stop only the proactive side: direct calls and team jobs still run
  (checked with the real team runner);
- one agent can be active in team A and asleep in team B, and A's content never reaches B's scan;
- a scan enqueues when allowed and proposes otherwise, each opportunity is consumed once, and the
  open-ended scan fires every third wake at most once a day;
- `say` always goes through the judge; without a judge it becomes `silent` (`judge_unavailable`);
- layer-3 wake reasons are routed to registered handlers, and waiting-owner nags exactly once
  after 24 hours.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pulse-host-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-pulse-host-w-'))

import agent_ledger as AL  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_pulse_host as H  # noqa: E402
import resonance_store as RS  # noqa: E402

DAY = 86400.0
START = 2_000_000_000.0
NO_ACTION = '{"action": "none"}'

fails = []


def check(name, cond, extra=''):
    verdict = 'ok   ' if cond else 'FAIL '
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(verdict + name + detail)
    if not cond:
        fails.append(name)


def run(coro):
    return asyncio.run(coro)


def count_rows(store, sql):
    with closing(store._conn()) as conn:
        return conn.execute(sql).fetchone()[0]


def due_now(store, agent_key, context_ref, due_at):
    with store._Tx(store) as conn:
        conn.execute(
            'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
            (due_at, agent_key, context_ref),
        )


def opp(src, ver='1', kind='stale_job', summary='Việc cũ chưa cập nhật'):
    return {'source_ref': src, 'version': ver, 'kind': kind, 'summary': summary}


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


class ScanEngine:
    """Stand-in scan engine: snapshots the ledger row for the turn when called and replies with a
    fixed text. `order` interleaves busy-lock attempts with engine calls."""

    def __init__(self, store, reply):
        self.store = store
        self.reply = reply
        self.calls = []
        self.order = []

    def engine_for(self, key, ctx, purpose):
        async def answer(request):
            with closing(self.store._conn()) as conn:
                ledger_rows = conn.execute(
                    'SELECT status, obligation, purpose FROM agent_calls WHERE reason_ref=?',
                    (request['turn_id'],),
                ).fetchall()
            self.order.append(('engine', [dict(entry) for entry in ledger_rows]))
            await request['engine_started']()
            self.calls.append(request)
            return {'text': self.reply, 'tokens_in': 3, 'tokens_out': 4}

        return 'fake', 'fake-model', answer


class HostSideEffects:
    """Everything the host hands back to its environment, plus the knobs a test flips."""

    def __init__(self):
        self.busy = set()
        self.opportunities = {}
        self.can_enqueue = False
        self.contexts = {}
        self.enqueued = []
        self.proposed = []
        self.sent = []
        self.notified = []
        self.busy_attempts = []


class Rig:
    """One isolated brain: store, agents, fake clock and engine, and a host wired to them."""

    def __init__(self, store, keys, clock, engine, effects, host):
        self.store = store
        self.keys = keys
        self.clock = clock
        self.engine = engine
        self.effects = effects
        self.host = host

    @property
    def key(self):
        return self.keys[0]

    @property
    def dm(self):
        return f'dm:{self.key}'

    def arm(self, context_ref, *offers):
        """Create the pulse row at START and make `offers` the context's opportunities."""
        AP.ensure_row(self.store, self.key, context_ref, at=START)
        self.effects.opportunities[(self.key, context_ref)] = list(offers)

    def tick(self):
        run(tick_all(self.host))

    def tick_next_day(self):
        self.clock.now = START + DAY + 1
        self.tick()

    def rescan_later(self, context_ref):
        self.clock.now += DAY + 1
        due_now(self.store, self.key, context_ref, self.clock.now - 1)
        self.tick()

    def wake_first_due(self):
        claimed, _ = self.host._code_pass(self.clock.now)
        return run(self.host.wake_step(claimed[0]))

    def scan_result(self, context_ref):
        return AP.events(self.store, self.key, context_ref, kinds=('scan',))[0]['payload']['result']


_rig_count = [0]


def allow_everything(key, purpose, at=None):
    return True, ''


def world(n_agents=1, judge=None, budget=None, text=NO_ACTION):
    _rig_count[0] += 1
    brain = WORK_DIR / f'{_rig_count[0]:02d}'
    brain.mkdir()
    store = RS.GoalStore(brain / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(brain))
    keys = []
    for index in range(n_agents):
        agent_key = store.agent_set_enabled(owner, f'a{index}', True)['agent_key']
        AP.set_state(store, agent_key, '*', 'on', at=START)
        keys.append(agent_key)
    clock = FakeClock(START)
    engine = ScanEngine(store, text)
    effects = HostSideEffects()

    def try_busy(key, token):
        effects.busy_attempts.append(key)
        engine.order.append(('try_busy', key))
        return key not in effects.busy

    def enqueue(key, ctx, item, source):
        effects.enqueued.append((key, ctx, item, source))
        return 't_1'

    def propose(key, ctx, item, source):
        effects.proposed.append((key, ctx, item, source))
        return 'msg:9'

    def send(key, ctx, text, meta):
        effects.sent.append((key, ctx, text, meta))
        return {'session_id': 's1', 'message_id': 77}

    deps = H.PulseHostDeps(
        store=lambda: store,
        agents=lambda: [{'agent_key': agent_key, 'brain_id': str(brain)} for agent_key in keys],
        contexts=lambda key: effects.contexts.get(key, [f'dm:{key}']),
        busy=lambda key: key in effects.busy,
        try_busy=try_busy,
        release_busy=lambda key, token: None,
        opportunities=lambda key, ctx, iv: list(effects.opportunities.get((key, ctx), [])),
        persona=lambda key: 'Bạn là trợ lý.',
        engine_for=engine.engine_for,
        can_enqueue=lambda key, ctx: effects.can_enqueue,
        enqueue=enqueue,
        propose=propose,
        send=send,
        notify=lambda key, ctx, text: effects.notified.append((key, ctx, text)),
        interacted=lambda p: False,
        clock=clock,
        spawn=asyncio.ensure_future,
    )
    host = H.PulseHost(deps, judge=judge, budget=budget or allow_everything)
    return Rig(store, keys, clock, engine, effects, host)


async def tick_all(host):
    await host.tick()
    await host.wait_idle()


def schedules_are_claimed_once_and_survive_restart():
    # Two hosts over one store, one due schedule: only one claims it, and after a crash the turn
    # that already reached the model is not repeated.
    rig = world()
    key, ctx, store = rig.key, rig.dm, rig.store
    rig.arm(ctx, opp('task:t1'))
    second_host = H.PulseHost(rig.host.deps, budget=rig.host.budget)
    rig.clock.now = START + DAY + 1
    due_now(store, key, ctx, START + DAY)
    first_claims, _ = rig.host._code_pass(rig.clock.now)
    second_claims, _ = second_host._code_pass(rig.clock.now)
    check(
        'CAS: hai host cùng kho, cùng lịch: chỉ một host nhận',
        len(first_claims) == 1 and second_claims == [],
        (first_claims, second_claims),
    )
    # The first host dies right after its turn reached the model: the ledger row stays running
    # and the claim on the schedule is still held.
    turn_ref = rig.host._due_ref(first_claims[0])
    ledger = AL.CallLedger(store)
    call_id = ledger.reserve(
        purpose='scan', reason_ref=turn_ref, agent_key=key, context_ref=ctx, now=rig.clock.now
    )
    ledger.mark_engine(call_id, 'fake', 'm')
    rig.clock.now += AP.CLAIM_S + 5
    reclaimed, _ = second_host._code_pass(rig.clock.now)
    check(
        'khởi động lại: lịch hết hạn giữ thì host khác nhận lại đúng lịch đó',
        len(reclaimed) == 1 and second_host._due_ref(reclaimed[0]) == turn_ref,
        reclaimed,
    )
    outcome = run(second_host.wake_step(reclaimed[0]))
    check(
        'khởi động lại: lượt của lịch đã tới model thì không gọi engine lần hai',
        outcome['outcome'] == 'already_ran' and rig.engine.calls == [],
        outcome,
    )
    pulse = AP.row(store, key, ctx)
    check(
        'khởi động lại: lịch tính lại từ bây giờ, nhả quyền giữ',
        pulse['next_due_at'] > rig.clock.now and not pulse['claim_token'],
        pulse,
    )


def busy_lock_and_reservation_come_before_the_engine():
    rig = world()
    key, ctx = rig.key, rig.dm
    rig.arm(ctx, opp('task:t1'))
    rig.tick_next_day()
    engine = rig.engine
    check('lượt quét gọi engine đúng một lần', len(engine.calls) == 1, engine.calls)
    check('thử khoá bận TRƯỚC khi engine chạy', engine.order[0] == ('try_busy', key), engine.order)
    seen_by_engine = engine.order[1][1]
    check(
        'dòng sổ lượt đã giữ chỗ TRƯỚC engine: reserved, obligation 0, purpose scan',
        seen_by_engine
        and seen_by_engine[0]['status'] == 'reserved'
        and seen_by_engine[0]['obligation'] == 0
        and seen_by_engine[0]['purpose'] == 'scan',
        seen_by_engine,
    )
    turn_ref = rig.host._due_ref({'agent_key': key, 'context_ref': ctx, 'due_at': START + DAY})
    settled = AL.CallLedger(rig.store).rows(reason_ref=turn_ref)
    check(
        'sổ lượt chốt ok kèm token',
        len(settled) == 1 and settled[0]['status'] == 'ok' and settled[0]['tokens_out'] == 4,
        settled,
    )
    first_call = engine.calls[0]
    check(
        'lời nhắc quét có danh sách cơ hội và luật trả JSON',
        'task:t1' in first_call['prompt'] and '"action"' in first_call['system'],
        first_call,
    )


def busy_agent_is_postponed_sixty_seconds():
    rig = world()
    key, ctx, store = rig.key, rig.dm, rig.store
    rig.arm(ctx, opp('task:t1'))
    rig.effects.busy.add(key)
    rig.tick_next_day()
    pulse = AP.row(store, key, ctx)
    check(
        'effective_due: agent đang có lượt nhóm/A2 thì không nhận lịch, dời đúng 60 giây',
        pulse['next_due_at'] == rig.clock.now + 60
        and rig.engine.calls == []
        and not pulse['claim_token'],
        pulse,
    )
    check(
        'bận: không có dòng sổ lượt nào', count_rows(store, 'SELECT COUNT(*) FROM agent_calls') == 0
    )
    # Now the agent turns busy between claiming the schedule and trying the lock: no attempt is
    # spent and the opportunity stays unconsumed.
    rig.effects.busy.clear()
    rig.clock.now += 61
    claimed, _ = rig.host._code_pass(rig.clock.now)
    rig.effects.busy.add(key)
    outcome = run(rig.host.wake_step(claimed[0]))
    ledger_rows = count_rows(store, 'SELECT COUNT(*) FROM agent_calls')
    consumed = count_rows(
        store, 'SELECT COUNT(*) FROM pulse_opportunities WHERE consumed_at IS NOT NULL'
    )
    check(
        'bận lúc thử khoá: dời 60 giây, không giữ chỗ, cơ hội chưa tiêu thụ',
        outcome['outcome'] == 'busy'
        and ledger_rows == 0
        and consumed == 0
        and AP.row(store, key, ctx)['next_due_at'] == rig.clock.now + 60,
        outcome,
    )


def exhausted_quota_waits_without_a_model_call():
    def daily_limit_hit(key, purpose, at=None):
        return False, 'agent_daily_calls'

    rig = world(budget=daily_limit_hit)
    rig.arm(rig.dm, opp('task:t1'))
    rig.tick_next_day()
    pulse = AP.row(rig.store, rig.key, rig.dm)
    check(
        'hết hạn mức ngày: Chờ hạn mức, không gọi engine, không giữ chỗ',
        pulse['quota_wait'] == 1
        and rig.engine.calls == []
        and AL.CallLedger(rig.store).rows() == [],
        pulse,
    )
    os.environ['NAOTA_RESONANCE_CALL_CEILING'] = '1'
    rig = world()
    rig.arm(rig.dm, opp('task:t1'))
    rig.tick_next_day()
    check(
        'trần chung: lượt tự phát chỉ tới floor(trần x 0.8) = 0, Chờ hạn mức, không gọi engine',
        AP.row(rig.store, rig.key, rig.dm)['quota_wait'] == 1 and rig.engine.calls == [],
        AP.events(rig.store, rig.key, rig.dm, kinds=('quota',)),
    )
    os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)


def scan_downgrades_without_permission_and_consumes_once():
    rig = world(
        text='{"action": "enqueue", "source_ref": "task:t1", "title": "Cập nhật việc", '
        '"brief": "Hỏi tiến độ"}'
    )
    key, store, effects = rig.key, rig.store, rig.effects
    ctx = 'team:tA'
    effects.contexts[key] = [ctx]
    rig.arm(ctx, opp('task:t1'))
    rig.tick_next_day()
    check(
        'không có quyền: enqueue đổi thành propose (thẻ đề xuất có nguồn)',
        effects.enqueued == []
        and len(effects.proposed) == 1
        and effects.proposed[0][3] == 'task:t1',
        effects.proposed,
    )
    scan_event = AP.events(store, key, ctx, kinds=('scan',))[0]
    outcome = scan_event['payload']['result']
    check(
        'sự kiện quét ghi hành động và nguồn',
        outcome['action'] == 'propose'
        and outcome['downgraded'] == 'no_permission'
        and scan_event['payload']['opportunities'] == ['task:t1'],
        scan_event,
    )
    rig.rescan_later(ctx)
    check(
        'cơ hội đã tiêu thụ không mở lượt quét lần hai (cùng phiên bản)',
        len(rig.engine.calls) == 1,
        len(rig.engine.calls),
    )
    pending = AP.proposals(store, key)
    check(
        'đề xuất của lượt quét vào sổ đề xuất: nguồn, phiên bản, chờ chủ',
        len(pending) == 1
        and pending[0]['source_ref'] == 'task:t1'
        and pending[0]['version'] == '1'
        and pending[0]['status'] == 'pending',
        pending,
    )
    # Pretend the same version shows up again (say the opportunity log was lost): the proposal
    # must still not be reopened.
    with store._Tx(store) as conn:
        conn.execute('DELETE FROM pulse_opportunities')
    rig.rescan_later(ctx)
    outcome = rig.scan_result(ctx)
    check(
        'không mở lại đề xuất khi không có dữ kiện mới (cùng nguồn, cùng phiên bản)',
        outcome.get('reason') == 'already_proposed' and len(effects.proposed) == 1,
        outcome,
    )
    effects.opportunities[(key, ctx)] = [opp('task:t1', ver='2')]
    effects.can_enqueue = True
    rig.rescan_later(ctx)
    check(
        'nguồn có phiên bản mới: quét lại; có quyền thì enqueue qua hàng đợi chung, có nguồn',
        len(rig.engine.calls) == 3
        and len(effects.enqueued) == 1
        and effects.enqueued[0][3] == 'task:t1',
        effects.enqueued,
    )

    rig = world(text=NO_ACTION)
    rig.arm(rig.dm, opp('goal:g1', kind='goal_waiting'))
    rig.tick_next_day()
    with closing(rig.store._conn()) as conn:
        first = conn.execute('SELECT consumed_at FROM pulse_opportunities').fetchone()
    check('lượt quét trả none vẫn tiêu thụ cơ hội', first['consumed_at'] is not None)


def open_ended_scan_runs_every_third_wake_once_a_day():
    rig = world(text='{"action": "propose", "title": "Tự nghĩ việc", "brief": "x"}')
    key, ctx, store = rig.key, rig.dm, rig.store
    AP.ensure_row(store, key, ctx, at=START)
    outcomes = []
    for day in range(1, 4):
        # A fresh reaction each day keeps the pulse from slowing down for lack of demand.
        AP.record_reaction(
            store,
            source_ref=f'rx:dm:{day}',
            agent_key=key,
            context_ref=ctx,
            value='like',
            at=START + day * DAY - 10,
        )
        rig.clock.now = START + day * DAY + 1
        due_now(store, key, ctx, rig.clock.now - 1)
        outcomes.append(rig.wake_first_due()['outcome'])
    check(
        'quét giới hạn: lần thức 1, 2 không gọi model; lần 3 quét',
        outcomes == ['no_action', 'no_action', 'scanned'],
        outcomes,
    )
    check(
        'quét giới hạn không có nguồn: không tạo việc (none, no_source)',
        rig.effects.proposed == [] and rig.scan_result(ctx)['reason'] == 'no_source',
    )
    AP.record_reaction(
        store,
        source_ref='rx:dm:9',
        agent_key=key,
        context_ref=ctx,
        value='like',
        at=rig.clock.now + 10,
    )
    for _hour in range(3):
        rig.clock.now += 3600
        due_now(store, key, ctx, rig.clock.now - 1)
        with store._Tx(store) as conn:
            conn.execute('UPDATE agent_pulse SET scan_counter=5 WHERE agent_key=?', (key,))
        rig.wake_first_due()
    check(
        'quét giới hạn tối đa một lần mỗi ngày mỗi ngữ cảnh',
        len(rig.engine.calls) == 1,
        len(rig.engine.calls),
    )


def say_from_goal(
    judge=None, text='{"action": "say", "source_ref": "goal:g1", "text": "Anh xem giúp mục tiêu"}'
):
    rig = world(judge=judge, text=text)
    rig.arm(rig.dm, opp('goal:g1', kind='goal_waiting'))
    rig.tick_next_day()
    return rig


def say_always_goes_through_the_judge():
    # With the judge module missing entirely (part P shipped alone), simulated by blocking import.
    saved_module = sys.modules.get('agent_judge')
    sys.modules['agent_judge'] = None
    rig = say_from_goal()
    if saved_module is not None:
        sys.modules['agent_judge'] = saved_module
    else:
        sys.modules.pop('agent_judge', None)
    outcome = rig.scan_result(rig.dm)
    check(
        'chưa có agent_judge: say thành silent (judge_unavailable), không gửi gì',
        outcome
        == {
            'action': 'say',
            'verdict': 'silent',
            'reason': 'judge_unavailable',
            'decision_id': None,
        }
        and rig.effects.sent == [],
        outcome,
    )
    # The module exists (part J merged) but main.py has not wired it: the judge error still ends in
    # a silent verdict with a reason, and nothing is sent.
    rig = say_from_goal()
    outcome = rig.scan_result(rig.dm)
    check(
        'có agent_judge mà chưa nối (lỗi phán xử): say thành silent có lý do, không gửi gì',
        outcome.get('verdict') == 'silent'
        and str(outcome.get('reason', '')).startswith(('judge_error', 'judge_unavailable'))
        and rig.effects.sent == [],
        outcome,
    )

    judge_inputs = []

    async def judge_speak(**kw):
        judge_inputs.append(kw)
        return {
            'decision_id': 'd1',
            'verdict': 'speak',
            'score': 0.9,
            'threshold': 0.5,
            'reason': 'ok',
        }

    rig = say_from_goal(
        judge=judge_speak, text='{"action": "say", "source_ref": "goal:g1", "text": "Anh xem giúp"}'
    )
    sent = rig.effects.sent
    asked = judge_inputs[0] if judge_inputs else {}
    check(
        'bộ phán xử chọn nói: gửi đúng một tin, nhận nháp, ngữ cảnh, nguồn; KHÔNG truyền engine (bộ phán xử dùng đường hỏi '
        'của chính nó, review T3 J P1)',
        len(sent) == 1
        and judge_inputs
        and asked['draft'] == 'Anh xem giúp'
        and asked['context_ref'] == rig.dm
        and asked['source_event'].startswith('pulse:')
        and 'engine' not in asked
        and asked.get('origin') == 'pulse'
        and (asked.get('payload') or {}).get('source_ref') == 'goal:g1',
        (sent, judge_inputs),
    )
    with closing(rig.store._conn()) as conn:
        proactive = [
            dict(entry) for entry in conn.execute('SELECT * FROM pulse_proactive').fetchall()
        ]
    check(
        "tin chủ động được ghi để đo 'đã xem nhưng bỏ qua'",
        len(proactive) == 1 and proactive[0]['message_id'] == 77,
        proactive,
    )

    async def judge_wait(**kw):
        return {'decision_id': 'd2', 'verdict': 'wait', 'reason': 'người khác đang nói'}

    rig = world(judge=judge_wait, text='{"action": "say", "text": "x"}')
    rig.arm(rig.dm, opp('goal:g1'))
    rig.tick_next_day()
    check('bộ phán xử chọn chờ: không gửi', rig.effects.sent == [])

    verdict = run(
        H._judge_proactive(
            agent_key='a', context_ref='dm:a', draft='x', source_event='s', engine=None
        )
    )['verdict']
    check('bộ chuyển phán xử: thiếu module thì silent', verdict == 'silent')


def pause_off_and_hibernation_only_stop_proactive_work():
    rig = world()
    key, store = rig.key, rig.store
    for ctx in ('team:tP', 'team:tH', rig.dm):
        rig.arm(ctx, opp(f'task:{ctx}'))
    AP.set_state(store, key, 'team:tP', 'paused', at=START)
    with store._Tx(store) as conn:
        conn.execute(
            "UPDATE agent_pulse SET tier=8, state='hibernating', next_due_at=NULL WHERE context_ref='team:tH'"
        )
        conn.execute('UPDATE agent_pulse SET next_due_at=? WHERE agent_key=?', (START + 10, key))
    rig.clock.now = START + DAY + 1
    claimed, _ = rig.host._code_pass(rig.clock.now)
    check(
        'tạm dừng và ngủ đông: không nhận lịch chủ động; ngữ cảnh khác vẫn chạy',
        [claim['context_ref'] for claim in claimed] == [rig.dm],
        claimed,
    )
    AP.set_state(store, key, '*', 'off', at=rig.clock.now)
    rig.clock.now += DAY
    due_now(store, key, rig.dm, rig.clock.now - 1)
    claimed, _ = rig.host._code_pass(rig.clock.now)
    check('tắt Cộng hưởng: không ngữ cảnh nào nhận lịch', claimed == [])
    check(
        'tắt Cộng hưởng: lời gọi trực tiếp không tự bật lại nhịp',
        AP.wake(store, key, 'team:tH', 'direct_call', at=rig.clock.now) is False
        and AP.row(store, key, 'team:tH')['state'] == 'off',
    )


class TeamEngine:
    """Fake engine for the real team runner: records which role it answered for."""

    def __init__(self):
        self.roles = []

    def engine_for(self, team, key, role):
        async def answer(request):
            await request['engine_started']()
            self.roles.append(role)
            return {'text': 'Xong phần việc.'}

        return 'fake', 'fake', answer


def obligations_are_not_slowed_by_the_pulse():
    # Layer 3 must not delay obligations: the real team runner with a fake engine, while the
    # agent's pulse is paused, hibernating or switched off.
    import sessions  # noqa: PLC0415
    import task_store  # noqa: PLC0415
    import team_runner as TR  # noqa: PLC0415
    import team_store  # noqa: PLC0415

    for state in ('paused', 'hibernating', 'off'):
        brain = WORK_DIR / f'oblig-{state}'
        brain.mkdir()
        goals = RS.GoalStore(brain / 'resonance.sqlite3')
        owner = RS.Principal('owner', 'owner', str(brain))
        key = goals.agent_set_enabled(owner, 'viet', True)['agent_key']
        chats = sessions.SessionStore(db_path=brain / 'chat.db')
        kanban = task_store.TaskStore(brain / 'kanban.sqlite3')
        teams = team_store.TeamStore(brain / 'team.sqlite3')
        engine = TeamEngine()
        runner = TR.TeamRunner(
            teams=teams,
            tasks=kanban,
            sessions=chats,
            engine_for=engine.engine_for,
            publish=lambda event: None,
            agent_info=lambda root, agent: {'slug': 'viet', 'name': 'Viết', 'system': ''},
        )
        team_id = team_store.new_team_id()
        team_session = chats.create_session(brain=str(brain), channel=f'team:{team_id}')
        teams.create_team(str(brain), 'Đội', '', team_session, team_id=team_id)
        teams.add_member(team_id, key, 'viet')
        teams.set_leader(team_id, key)
        ctx = f'team:{team_id}'
        AP.ensure_row(goals, key, ctx)
        if state == 'hibernating':
            with goals._Tx(goals) as conn:
                conn.execute(
                    "UPDATE agent_pulse SET tier=8, state='hibernating', next_due_at=NULL WHERE context_ref=?",
                    (ctx,),
                )
        else:
            AP.set_state(goals, key, ctx if state == 'paused' else '*', state)
        mention = runner.submit(team_id, 'Viết ơi, xem giúp', mentions=[key], client_msg_id='m1')
        asyncio.run(runner.run_replies(mention))
        job = runner.submit(team_id, 'Soạn kế hoạch', as_job=True, client_msg_id='j1')['task_id']
        asyncio.run(runner.dispatch_once(wait=True))
        job_status = kanban.get_task(job)['status']
        check(
            f"nhịp '{state}': lời gọi trực tiếp vẫn được trả lời và việc nhóm vẫn chạy (nghĩa vụ không chậm)",
            engine.roles[:1] == ['leader_reply']
            and len(engine.roles) >= 2
            and job_status == 'done',
            (engine.roles, job_status),
        )
        check(
            f"nhịp '{state}': trạng thái nhịp giữ nguyên sau nghĩa vụ",
            AP.row(goals, key, ctx)['state'] == state,
        )


def one_agent_active_in_one_team_and_asleep_in_another():
    rig = world(text=NO_ACTION)
    key, store = rig.key, rig.store
    team_a, team_b = 'team:tA', 'team:tB'
    rig.effects.contexts[key] = [team_a, team_b]
    rig.host._code_pass(START)
    check(
        'ngữ cảnh được tạo theo phạm vi đã giao (mỗi nhóm một dòng)',
        {pulse['context_ref'] for pulse in AP.rows(store, key)} >= {team_a, team_b},
    )
    # Thirty days of hourly ticks; every eighth hour team A gets a reaction and a secret task.
    month_end = START + 30 * DAY
    reactions = 0
    for hour in range(1, 30 * 24 + 1):
        rig.clock.now = START + hour * 3600
        if rig.clock.now < month_end and hour % 8 == 0:
            reactions += 1
            AP.record_reaction(
                store,
                source_ref=f'rx:team:{reactions}',
                agent_key=key,
                context_ref=team_a,
                value='love',
                at=rig.clock.now - 60,
            )
            rig.effects.opportunities[(key, team_a)] = [
                opp(f'task:a{reactions}', summary='BÍ MẬT CỦA NHÓM A')
            ]
        claimed, _ = rig.host._code_pass(rig.clock.now)
        for claim in claimed:
            run(rig.host.wake_step(claim))
    tier_a = AP.row(store, key, team_a)['tier']
    tier_b = AP.row(store, key, team_b)['tier']
    check(
        'cùng agent sau 30 ngày: hoạt động ở nhóm A (nhanh hơn B3), ngủ/chậm ở nhóm B (chậm hơn B3)',
        tier_a <= 2 and tier_b >= 5,
        (tier_a, tier_b),
    )
    check(
        'lượt quét của B không chứa nội dung của A',
        all(
            'BÍ MẬT' not in request['prompt']
            for request in rig.engine.calls
            if request['context_ref'] == team_b
        ),
    )
    check(
        'tín hiệu của A không vào ngữ cảnh B',
        all(
            signal['context_ref'] == team_a
            for signal in AP.signals(store, key)
            if signal['kind'] != 'context_init'
        ),
    )


def layer_three_reasons_reach_registered_handlers():
    rig = world(n_agents=2)
    first, second = rig.keys
    store = rig.store
    reasons = AL.WakeReasons(store)
    served = []

    async def fake_review(host, reason):
        try_lock, release_lock = host.busy_pair(reason['agent_key'])
        claim = AL.WakeReasons(store).claim(
            reason['id'], try_busy=try_lock, release_busy=release_lock, purpose='reaction_review'
        )
        served.append((reason['code'], claim['outcome']))
        if claim['outcome'] == 'claimed':
            AL.WakeReasons(store).settle(reason['id'], 'ok', consumed=claim['sources'])
            release_lock()

    H.register_reason_handler('reaction_review', fake_review)
    reasons.add_source(first, f'dm:{first}', 'reaction_review', 'rx:dm:1')
    reasons.add_source(second, f'dm:{second}', 'reaction_review', 'rx:dm:2')
    reasons.add_source(first, f'dm:{first}', 'related_review', 'rel:1')
    AP.ensure_row(store, second, f'dm:{second}', at=START)
    AP.set_state(store, second, f'dm:{second}', 'paused', at=START)
    rig.clock.now = START + 10
    rig.tick()
    check(
        'lý do có phần đăng ký được điều phối và phục vụ (claim qua khoá bận của host)',
        served == [('reaction_review', 'claimed')],
        served,
    )
    check(
        'lý do của agent tạm dừng không được điều phối; loại chưa ai đăng ký nằm pending',
        reasons.reasons(agent_key=second)[0]['status'] == 'pending'
        and reasons.reasons(agent_key=first, code='related_review')[0]['status'] == 'pending',
    )
    del H._REASON_HANDLERS['reaction_review']


def waiting_owner_nags_exactly_once():
    rig = world()
    AP.ensure_row(rig.store, rig.key, rig.dm, at=START)
    AP.set_state(rig.store, rig.key, rig.dm, 'waiting_owner', at=START)
    for moment in (START + DAY - 10, START + DAY + 10, START + 3 * DAY):
        rig.clock.now = moment
        rig.tick()
    check(
        'chờ chủ: nhắc đúng một lần sau 24 giờ, trạng thái giữ nguyên',
        len(rig.effects.notified) == 1
        and AP.row(rig.store, rig.key, rig.dm)['state'] == 'waiting_owner',
        rig.effects.notified,
    )
    return rig


def view_collects_registered_parts(rig):
    H.register_view_part('judge', lambda store, key: {'decisions': [], 'agent': key})
    H.register_view_part('broken', lambda store, key: 1 / 0)
    page = H.view(rig.store, rig.key)
    check(
        'view: mục của phần đăng ký có mặt; mục lỗi không làm hỏng trang',
        page['parts']['judge'] == {'decisions': [], 'agent': rig.key}
        and 'error' in page['parts']['broken']
        and page['contexts'][0]['context_ref'] == rig.dm,
        page['parts'],
    )
    del H._VIEW_PARTS['judge'], H._VIEW_PARTS['broken']


def routes_through_main_never_build_a_real_engine():
    brain_dir = (WORK_DIR / 'brain-main').resolve()
    (brain_dir / 'agents').mkdir(parents=True)
    (brain_dir / 'agents' / 'viet.md').write_text(
        '---\nname: Viết\nrole: Viết bài\n---\nBạn là Viết.\n', encoding='utf-8', newline='\n'
    )
    import main  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415

    engine_builds = []

    def refuse_engine(*args, **kwargs):
        engine_builds.append(args)
        raise AssertionError('test không được dựng engine thật')

    main._pulse_engine_for = refuse_engine
    main._team_engine_for = refuse_engine
    main._resonance_engine = refuse_engine
    main._TEAM_API.deps.spawn = lambda coro: coro.close()
    client = TestClient(main.app, base_url='http://127.0.0.1:8080')
    brain = {'brain': str(brain_dir)}

    def post(path, body=None, with_brain=True):
        return client.post(path, params=brain if with_brain else None, json=body)

    def pulse_post(action, body):
        return post(f'/agents/viet/pulse/{action}', body)

    before = client.get('/agents/viet/pulse', params=brain)
    check(
        'GET pulse: trợ lý chưa có mã thì khung rỗng, không tạo kho',
        before.status_code == 200 and before.json()['agent_key'] is None,
        before.text,
    )
    check(
        'GET pulse: trợ lý không có thì 404',
        client.get('/agents/khong-co/pulse', params=brain).status_code == 404,
    )
    toggled = post('/resonance/agents/toggle', {'slug': 'viet', 'enabled': True})
    key = toggled.json()['agent']['agent_key']
    store = main._resonance_store()
    ctx = f'dm:{key}'
    main._pulse_opportunities = lambda agent, context, iv: (
        [opp('goal:gx', kind='goal_waiting')] if context == ctx else []
    )
    main._PULSE_HOST[0] = None
    AP.ensure_row(store, key, ctx)
    due_now(store, key, ctx, 1.0)

    async def one_main_tick():
        await main._pulse_tick()
        await main._pulse_host().wait_idle()

    run(one_main_tick())
    ledger_rows = AL.CallLedger(store).rows()
    check(
        'main.py: lượt quét tới chỗ dựng engine thì engine thật bị chặn ngay (fail fast), không lời gọi model nào',
        len(engine_builds) == 1
        and all(entry['status'] == 'refunded' for entry in ledger_rows)
        and len(ledger_rows) == 1,
        ledger_rows,
    )
    check(
        'main.py: lỗi dựng engine ghi scan_error, lịch tính lại',
        AP.events(store, key, ctx, kinds=('scan_error',))
        and AP.row(store, key, ctx)['next_due_at'] > 1.0,
    )
    page = client.get('/agents/viet/pulse', params=brain).json()
    check(
        'GET pulse: trạng thái và bậc theo từng ngữ cảnh, Cộng hưởng bật',
        page['ok']
        and page['resonance'] is True
        and any(row['context_ref'] == ctx and row['tier'] == 3 for row in page['contexts'])
        and 'parts' in page,
        page,
    )
    paused = pulse_post('pause', {'context_ref': ctx})
    check(
        'POST pause: 200 sau khi kho đã ghi, khung mới trả kèm',
        paused.status_code == 200
        and next(row for row in paused.json()['view']['contexts'] if row['context_ref'] == ctx)[
            'state'
        ]
        == 'paused',
        paused.text,
    )
    check(
        'POST wake khi tạm dừng: 409 (không có gì để đổi), không báo thành công giả',
        pulse_post('wake', {'context_ref': ctx}).status_code == 409,
    )
    resumed = pulse_post('resume', {'context_ref': ctx})
    check(
        'POST resume: về trạng thái theo bậc',
        resumed.status_code == 200 and AP.row(store, key, ctx)['state'] == 'awake',
    )
    check('POST reset thiếu ngữ cảnh: 400', pulse_post('reset', {}).status_code == 400)
    check('POST reset: 200', pulse_post('reset', {'context_ref': ctx}).status_code == 200)
    check(
        'POST max_tier B0 từ route của chủ: 200',
        pulse_post('max_tier', {'tier': 0}).status_code == 200
        and AP.row(store, key, ctx)['max_tier'] == 0,
    )

    chats = main.get_store()
    session_id = chats.create_session(brain=str(brain_dir), channel='agent:viet')
    agent_message = chats.append_message(session_id, 'assistant', 'Tin của Viết')
    owner_message = chats.append_message(session_id, 'user', 'Tin của chủ')
    session_ref = f'session:{session_id}'
    first_seen = post(
        '/seen', {'context_ref': session_ref, 'message_ids': [agent_message, owner_message]}, False
    )
    check(
        'POST /seen: chỉ tin của agent được ghi, lần đầu',
        first_seen.status_code == 200
        and first_seen.json()['recorded'] == 1
        and AP.seen_at(store, ctx, agent_message) is not None
        and AP.seen_at(store, ctx, owner_message) is None,
        first_seen.text,
    )
    repeat = post('/seen', {'context_ref': session_ref, 'message_ids': [agent_message]}, False)
    check('POST /seen lần hai: không ghi lại', repeat.json()['recorded'] == 0)
    check(
        'POST /seen thân sai: 400',
        post('/seen', {'context_ref': '', 'message_ids': []}, False).status_code == 400,
    )
    foreign = post(
        '/seen',
        {'context_ref': 'dm:ag_khac', 'message_ids': [agent_message], 'session_id': session_id},
        False,
    )
    check(
        'POST /seen ngữ cảnh chat riêng của agent khác: không ghi', foreign.json()['recorded'] == 0
    )

    def signal_values(prefix, proposal_id):
        wanted = f'{prefix}:pp:{proposal_id}'
        return [
            signal['value'] for signal in AP.signals(store, key) if signal['source_ref'] == wanted
        ]

    accepted_id = AP.record_proposal(
        store,
        agent_key=key,
        context_ref=ctx,
        source_ref='goal:gx',
        version='1',
        title='Hỏi lại mục tiêu',
        brief='Mục tiêu chờ bạn đã hai ngày',
        session_id=session_id,
    )
    accepted = pulse_post(f'proposals/{accepted_id}/accept', None)
    queued = [
        task
        for task in main.tasks_feature.store.list_tasks(str(brain_dir))
        if f'pp{accepted_id}' in str(task.get('idempotency_key') or '')
    ]
    check(
        'POST proposals/<id>/accept (chat riêng): 200 sau khi việc đã xếp qua hàng đợi chung, việc gắn trợ lý, báo về chat riêng',
        accepted.status_code == 200
        and accepted.json()['result']['task_id']
        and len(queued) == 1
        and queued[0]['chat_id'] == f'web:{session_id}'
        and AP.proposal(store, accepted_id)['status'] == 'accepted',
        (accepted.text, queued),
    )
    check('chấp nhận đề xuất: +0.6 cho trợ lý', signal_values('accept', accepted_id) == [0.6])
    check(
        'quyết lại đề xuất đã quyết: 409, không xếp thêm việc',
        pulse_post(f'proposals/{accepted_id}/reject', None).status_code == 409,
    )
    rejected_id = AP.record_proposal(
        store,
        agent_key=key,
        context_ref=ctx,
        source_ref='goal:gy',
        version='1',
        title='Đề xuất khác',
    )
    rejected = pulse_post(f'proposals/{rejected_id}/reject', None)
    check(
        'POST proposals/<id>/reject: 200, -0.4, khung mới có trạng thái Đã bác',
        rejected.status_code == 200
        and signal_values('reject', rejected_id) == [-0.4]
        and any(
            item['id'] == rejected_id and item['status'] == 'rejected'
            for item in rejected.json()['view']['proposals']
        ),
        rejected.text,
    )
    check(
        'không engine thật nào được dựng trong cả phần main.py',
        len(engine_builds) == 1,
        engine_builds,
    )


schedules_are_claimed_once_and_survive_restart()
busy_lock_and_reservation_come_before_the_engine()
busy_agent_is_postponed_sixty_seconds()
exhausted_quota_waits_without_a_model_call()
scan_downgrades_without_permission_and_consumes_once()
open_ended_scan_runs_every_third_wake_once_a_day()
say_always_goes_through_the_judge()
pause_off_and_hibernation_only_stop_proactive_work()
obligations_are_not_slowed_by_the_pulse()
one_agent_active_in_one_team_and_asleep_in_another()
layer_three_reasons_reach_registered_handlers()
view_collects_registered_parts(waiting_owner_nags_exactly_once())
routes_through_main_never_build_a_real_engine()

print(f'\n{len(fails)} FAIL' if fails else '\nALL OK')
raise SystemExit(1 if fails else 0)
