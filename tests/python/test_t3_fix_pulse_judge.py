"""T3 review, part J, P1: a pulse scan that decides `say` reaches the REAL judge.

    python tests/run.py t3_fix_pulse_judge -v

Before the fix the pulse host passed `engine=lambda: deps.engine_for(...)` (no arguments,
returning a triple) to `judge_proactive`, which expects `async (prompt, purpose, started) -> str`.
`_run_engine` raised TypeError, every `say` became `silent/policy_error`, and the turn was still
charged. Here `PulseHost` (default adapter, no fake judge injected) is wired to the REAL
`agent_judge.Judge` with a real judge store and a real call ledger; only the model question is
FAKE (flagged with `mark_test_fake`). No real model is involved.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-pj-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORKDIR = Path(tempfile.mkdtemp(prefix='naota-fix-pj-w-'))

import agent_judge as AJ  # noqa: E402
import agent_judge_store as AJS  # noqa: E402
import agent_ledger as AL  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_pulse_host as H  # noqa: E402
import resonance_store as RS  # noqa: E402

# Falls back to identity so the file also runs on code from before the fix (no mark_test_fake),
# which proves it goes red for exactly the engine-signature bug.
MARK = getattr(AJ, 'mark_test_fake', lambda f: f)
fails = []
DAY = 86400.0
START = 2_000_000_000.0
SAY_HELLO = '{"action": "say", "source_ref": "goal:g1", "text": "Anh ơi"}'
SPEAK_VERDICT = '{"verdict":"speak","score":0.95,"reason":"đúng lúc"}'
SENT_MESSAGE_ID = 501
_world_numbers = itertools.count(1)


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


class Clock:
    def __init__(self, now):
        self.t = now

    def __call__(self):
        return self.t


class ScanEngine:
    """FAKE scan engine: every turn answers with the same `say` action."""

    def __init__(self, text):
        self.text = text
        self.calls = 0

    def engine_for(self, key, ctx, purpose):
        async def scan_turn(request):
            await request['engine_started']()
            self.calls += 1
            return {'text': self.text, 'tokens_in': 1, 'tokens_out': 1}

        return 'fake-scan', 'fake-model', scan_turn


class JudgeAsk:
    """FAKE model question for the judge, with the real `async (prompt, purpose, started) -> str`."""

    def __init__(self, reply=SPEAK_VERDICT, boom_before_start=None):
        self.reply = reply
        self.calls = []
        self.boom = boom_before_start

    async def __call__(self, prompt, purpose, started):
        if self.boom is not None:
            raise self.boom  # fails BEFORE the engine mark: the model was never reached
        started()
        self.calls.append(purpose)
        return self.reply


@dataclass
class World:
    store: object
    judge_store: object
    agent_key: str
    context: str
    host: object
    sent: list
    scan_engine: ScanEngine


def build_world(context_for, ask, judge_payload=lambda ctx: {}, scan_text=SAY_HELLO):
    """One agent with a due pulse row in `context_for(agent_key)`, a real judge and a fake send."""
    folder = WORKDIR / f'{next(_world_numbers):02d}'
    folder.mkdir()
    store = RS.GoalStore(folder / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(folder))
    agent_key = store.agent_set_enabled(owner, 'a0', True)['agent_key']
    AP.set_state(store, agent_key, '*', 'on', at=START)
    context = context_for(agent_key)
    clock = Clock(START)
    judge_store = AJS.JudgeStore(folder / 'agent_judge.sqlite3')
    judge = AJ.Judge(
        store=judge_store,
        ledger=lambda: AL.CallLedger(store),
        wake=lambda: AL.WakeReasons(store),
        ask=MARK(ask),
        engine_label=lambda: ('fake-aux', 'fake-judge'),
        try_spend=lambda key, purpose: (True, ''),
        clock=clock,
        timeout_s=3.0,
    )
    AJ.wire(judge)
    sent = []
    scan_engine = ScanEngine(scan_text)
    goal_waiting = {
        'source_ref': 'goal:g1',
        'version': '1',
        'kind': 'goal_waiting',
        'summary': 'Mục tiêu đang chờ',
    }

    def contexts(key):
        dm = f'dm:{key}'
        return [dm, context] if context != dm else [context]

    def send(key, ctx, text, meta):
        sent.append((key, ctx, text, meta))
        return {'session_id': 's1', 'message_id': SENT_MESSAGE_ID}

    deps = H.PulseHostDeps(
        store=lambda: store,
        agents=lambda: [{'agent_key': agent_key, 'brain_id': str(folder)}],
        contexts=contexts,
        busy=lambda key: False,
        try_busy=lambda key, token: True,
        release_busy=lambda key, token: None,
        opportunities=lambda key, ctx, interval: [goal_waiting] if ctx == context else [],
        persona=lambda key: 'Bạn là trợ lý.',
        engine_for=scan_engine.engine_for,
        send=send,
        clock=clock,
        spawn=asyncio.ensure_future,
    )
    deps.judge_payload = judge_payload
    # No judge argument: the host uses its default adapter, the path under test.
    host = H.PulseHost(deps, budget=lambda key, purpose, at=None: (True, ''))
    AP.ensure_row(store, agent_key, context, at=START)
    with store._Tx(store) as tx:
        tx.execute(
            'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
            (START + 10, agent_key, context),
        )
    clock.t = START + DAY + 1
    return World(store, judge_store, agent_key, context, host, sent, scan_engine)


def run_pulse(world):
    async def tick_and_drain():
        await world.host.tick()
        await world.host.wait_idle()

    asyncio.run(tick_and_drain())


def judge_ledger_rows(world):
    return [r for r in AL.CallLedger(world.store).rows() if r['purpose'] == 'judge_batch']


def decisions(world):
    return world.judge_store.decisions(world.agent_key, world.context, 5)


def latest_scan_result(world):
    events = AP.events(world.store, world.agent_key, world.context, kinds=('scan',), limit=5)
    if not events:
        return {}
    return (events[0].get('payload') or {}).get('result') or {}


def dm_context(key):
    return f'dm:{key}'


# ---- 1. Private chat: say -> real Judge -> speak -> send ----
ask = JudgeAsk()
dm = build_world(dm_context, ask)
run_pulse(dm)
check('chuẩn bị: lượt quét đã chạy và chọn say', dm.scan_engine.calls == 1, dm.scan_engine.calls)
check(
    'bộ phán xử THẬT được gọi đúng một lần qua đường hỏi của chính nó (purpose agent_judge)',
    ask.calls == ['agent_judge'],
    ask.calls,
)
recorded = decisions(dm)
check(
    "quyết định proactive 'speak' được ghi trong kho phán xử",
    recorded
    and recorded[0]['verdict'] == 'speak'
    and recorded[0]['kind'] == 'proactive'
    and (recorded[0].get('features') or {}).get('origin') == 'pulse',
    recorded,
)
check(
    'tin được gửi đúng một lần kèm decision_id',
    len(dm.sent) == 1
    and dm.sent[0][2] == 'Anh ơi'
    and dm.sent[0][3].get('decision_id') == recorded[0]['id'],
    dm.sent,
)
ledger_rows = judge_ledger_rows(dm)
check(
    'một dòng judge_batch, đã qua mốc engine, chốt ok',
    len(ledger_rows) == 1
    and ledger_rows[0]['status'] == 'ok'
    and ledger_rows[0]['engine'] == 'fake-aux',
    ledger_rows,
)
scan_result = latest_scan_result(dm)
check(
    'kết quả lượt quét: say/speak có message_id',
    scan_result.get('action') == 'say'
    and scan_result.get('verdict') == 'speak'
    and scan_result.get('message_id') == SENT_MESSAGE_ID,
    scan_result,
)

# ---- 2. Team chat: the team's judge_daily reaches the payload ----
capped_ask = JudgeAsk()
payload_requests = []


def zero_daily_for_teams(context):
    payload_requests.append(context)
    return {'judge_daily': 0} if context.startswith('team:') else {}


capped_team = build_world(lambda key: 'team:tA', capped_ask, judge_payload=zero_daily_for_teams)
run_pulse(capped_team)
capped_decisions = decisions(capped_team)
check(
    'nhóm có judge_daily=0: phán xử dừng ở trần của NHÓM (judge_cap), không gọi model, không gửi',
    capped_decisions
    and capped_decisions[0]['silence_code'] == 'judge_cap'
    and capped_ask.calls == []
    and capped_team.sent == [],
    (capped_decisions, capped_ask.calls, capped_team.sent),
)
check(
    'host hỏi payload phán xử cho đúng ngữ cảnh nhóm',
    'team:tA' in payload_requests,
    payload_requests,
)

unlimited_ask = JudgeAsk()
unlimited_team = build_world(
    lambda key: 'team:tB', unlimited_ask, judge_payload=lambda ctx: {'judge_daily': None}
)
run_pulse(unlimited_team)
check(
    'nhóm Không giới hạn (None): phán xử chạy và gửi',
    unlimited_ask.calls == ['agent_judge'] and len(unlimited_team.sent) == 1,
    (unlimited_ask.calls, unlimited_team.sent),
)

# ---- 3. A failure before the engine mark: stay silent and refund the turn ----
broken_ask = JudgeAsk(boom_before_start=TypeError('sai chữ ký'))
broken = build_world(dm_context, broken_ask)
run_pulse(broken)
broken_decisions = decisions(broken)
check(
    'lỗi ném trước started(): im với engine_unavailable (không phải policy_error), không gửi',
    broken_decisions
    and broken_decisions[0]['verdict'] == 'silent'
    and broken_decisions[0]['silence_code'] == 'engine_unavailable'
    and broken.sent == [],
    (broken_decisions, broken.sent),
)
broken_rows = judge_ledger_rows(broken)
check(
    'lỗi ném trước started(): dòng judge_batch được hoàn (không tính trần ngày)',
    len(broken_rows) == 1 and broken_rows[0]['status'] == 'refunded',
    broken_rows,
)

if fails:
    print(f'\n{len(fails)} FAIL')
    raise SystemExit(1)
print('\nOK')
