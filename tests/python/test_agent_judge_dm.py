"""T3 part J: the judge in the private chat and for proactive messages (design 7.3, 7.4, 9;
GOAL 12 case 20).

    python tests/run.py agent_judge_dm -v

Real temp SQLite stores, a FAKE judge engine.
- A direct question from the owner in the private chat NEVER goes through the judge: the host's
  private chat path only releases waits and calls no model.
- Proactive message: speak / wait / silent from score against threshold. Engine error, timeout,
  bad JSON or an engine that is not ready: nothing is sent, the reason is kept and the ledger row
  closes correctly (refunded when the model was never reached). Nothing is lost: the caller keeps
  its draft and reason.
- A private chat judge turn asks `agent_daily_calls` (part L, through the `try_spend` adapter)
  before reserving a slot; with the quota used up it is `waiting_quota` and the engine is not
  called.
- Waiting: a new owner message releases the wait, records a `wait_unblocked` reason and rejudges
  exactly once; `speak` calls the registered sender. After 30 minutes it goes silent with a
  reason, or asks one follow-up question when a sender exists.
"""

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import TEMP, check, finish  # noqa: E402
import agent_judge as AJ  # noqa: E402
import agent_judge_store as AJS  # noqa: E402
import agent_ledger as AL  # noqa: E402
import resonance_store as RS  # noqa: E402

START_CLOCK = 1_800_000_000.0
DEFAULT_DRAFT = 'Hôm nay doanh thu giảm 20%, anh xem chưa?'


def judge_reply(verdict, score, reason, **extra):
    return json.dumps({'verdict': verdict, 'score': score, 'reason': reason, **extra})


@dataclass(eq=False)
class ScriptedEngine:
    """Judge engine double: replies with `reply`, or misbehaves on request."""

    prompts: list = field(default_factory=list)
    reply: str = judge_reply('silent', 0.1, 'thừa')
    error: object = None
    delay: float = 0.0
    unavailable: bool = False

    async def ask(self, prompt, purpose, started):
        if self.unavailable:
            raise AJ.EngineUnavailable('x')
        started()
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.reply


@dataclass(eq=False)
class Rig:
    """One judge wired to its own fresh stores, plus handles on everything the checks read."""

    judge: object
    engine: ScriptedEngine
    key: str
    clock: list
    spent: list
    ledger: object
    wake: object
    store: object

    @property
    def dm(self):
        return f'dm:{self.key}'

    def proactive(self, draft=DEFAULT_DRAFT, source='scan:1'):
        return asyncio.run(
            self.judge.judge_proactive(
                agent_key=self.key,
                context_ref=self.dm,
                draft=draft,
                source_event=source,
                origin='scan',
            )
        )

    def release_on(self, kind):
        return self.judge.release_waits(self.dm, {'kind': kind})

    def rejudge(self, items):
        return asyncio.run(self.judge.process_released(items))

    def judge_rows(self):
        return [r for r in self.ledger.rows() if r['purpose'] == 'judge_batch']


rigs_built = [0]


def new_rig(spend=None, enabled=True):
    rigs_built[0] += 1
    home = TEMP / f'dm-{rigs_built[0]}'
    home.mkdir()
    goals = RS.GoalStore(home / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(home))
    agent = goals.agent_register(owner, 'viet')
    if enabled:
        agent = goals.agent_set_enabled(owner, 'viet', True)
    engine = ScriptedEngine()
    clock = [START_CLOCK]
    spent = []

    def try_spend(key, purpose):
        spent.append((key, purpose))
        if spend:
            return spend(key, purpose)
        return (True, '')

    store = AJS.JudgeStore(home / 'agent_judge.sqlite3')
    ledger = AL.CallLedger(goals)
    wake = AL.WakeReasons(goals)
    judge = AJ.Judge(
        store=store,
        ledger=lambda: ledger,
        wake=lambda: wake,
        ask=AJ.mark_test_fake(engine.ask),
        clock=lambda: clock[0],
        resonance_on=lambda k: True,
        try_spend=try_spend,
        timeout_s=1.0,
        history=lambda ctx: [{'who': 'Chủ', 'text': f'tin của {ctx}'}],
        agent_meta=lambda k: {'name': 'Việt', 'role_text': 'Trợ lý bán hàng'},
    )
    return Rig(judge, engine, agent['agent_key'], clock, spent, ledger, wake, store)


def is_silent_with(decision, code):
    return decision['verdict'] == 'silent' and decision['silence_code'] == code


def speak_wait_silent():
    rig = new_rig()
    rig.engine.reply = judge_reply('speak', 0.9, 'dữ kiện mới')
    decision = rig.proactive()
    check(
        'speak: điểm >= ngưỡng thì nói',
        (decision['verdict'], decision['score'], decision['threshold']) == ('speak', 0.9, 0.6),
        decision,
    )
    contract = {
        'decision_id',
        'verdict',
        'score',
        'threshold',
        'reason',
        'wait_until',
        'ask_clarify',
    }
    check('khuôn Decision theo hợp đồng', contract <= set(decision))
    first_prompt = rig.engine.prompts[0]
    check(
        'prompt chỉ có lịch sử của đúng ngữ cảnh dm:<agent>',
        f'tin của {rig.dm}' in first_prompt and 'team:' not in first_prompt,
    )
    rows = rig.judge_rows()
    check(
        'chat riêng: một dòng sổ lượt judge_batch có agent_key, obligation 0, ok',
        len(rows) == 1
        and (rows[0]['agent_key'], rows[0]['context_ref']) == (rig.key, rig.dm)
        and rows[0]['obligation'] == 0
        and rows[0]['status'] == 'ok',
        rows,
    )
    check(
        'chat riêng: hỏi agent_daily_calls (try_spend) trước khi giữ chỗ',
        rig.spent == [(rig.key, 'proactive_judge')],
        rig.spent,
    )
    rig.engine.reply = judge_reply('speak', 0.5, 'ít giá trị')
    decision = rig.proactive(source='scan:2')
    check(
        'speak dưới ngưỡng: silent/below_threshold',
        is_silent_with(decision, 'below_threshold'),
        decision,
    )
    rig.engine.reply = judge_reply('silent', 0.2, 'thừa')
    decision = rig.proactive(source='scan:3')
    check('silent: không gửi', is_silent_with(decision, 'model_silent'), decision)


ENGINE_FAILURES = (
    ('timeout', 'delay', 3.0, 'timeout', 'error'),
    ('bad-json', 'reply', 'nên gửi nhé', 'bad_json', 'ok'),
    ('engine-error', 'error', RuntimeError('x'), 'policy_error', 'error'),
    ('unavailable', 'unavailable', True, 'engine_unavailable', 'refunded'),
)


def failures_send_nothing():
    for label, attribute, value, code, status in ENGINE_FAILURES:
        rig = new_rig()
        setattr(rig.engine, attribute, value)
        decision = rig.proactive()
        check(f'{label}: silent/{code}, không gửi', is_silent_with(decision, code), decision)
        rows = rig.judge_rows()
        check(f'{label}: dòng sổ lượt {status}', rows and rows[0]['status'] == status, rows)
        check(
            f'{label}: quyết định im vẫn nằm trong lịch sử (không mất dấu)',
            rig.judge.decisions(rig.key)[0]['decision_id'] == decision['decision_id'],
        )

    rig = new_rig(spend=lambda k, p: (False, 'hết lượt hôm nay'))
    decision = rig.proactive()
    check(
        'hết agent_daily_calls: silent/waiting_quota, không gọi engine, không dòng sổ lượt',
        decision['silence_code'] == 'waiting_quota'
        and rig.engine.prompts == []
        and rig.ledger.rows() == [],
        decision,
    )


def owner_message_releases_and_rejudges_once():
    rig = new_rig()
    delivered = []
    rig.judge.register_sender(
        lambda dec, payload, mode: delivered.append((dec['verdict'], payload.get('draft'), mode))
    )
    rig.engine.reply = judge_reply('wait', 0.7, 'chủ đang bận', wait_for=['owner_message'])
    decision = rig.proactive(draft='Bản nháp A')
    waits = rig.store.waits_of(rig.key)
    check(
        'wait: ghi lần chờ (tối đa 30 phút, điều kiện tin mới của chủ)',
        decision['verdict'] == 'wait'
        and len(waits) == 1
        and waits[0]['until_kinds'] == ['owner_message']
        and abs(waits[0]['until_ts'] - rig.clock[0] - 1800) < 1,
        waits,
    )
    rig.clock[0] += 60
    check('sự kiện khác loại không gỡ chờ', rig.release_on('speaker_done') == [])
    released = rig.release_on('owner_message')
    check(
        'tin mới của chủ gỡ chờ và tạo lý do wait_unblocked',
        len(released) == 1
        and released[0]['reason_id']
        and rig.wake.get(released[0]['reason_id'])['code'] == 'wait_unblocked',
        released,
    )
    check('gỡ lần hai không có gì (CAS một lần)', rig.release_on('owner_message') == [])
    rig.engine.reply = judge_reply('speak', 0.8, 'giờ hợp lý')
    rig.rejudge(released)
    check(
        'xét lại: speak thì gọi người gửi đã đăng ký với đúng bản nháp',
        delivered == [('speak', 'Bản nháp A', 'send')],
        delivered,
    )
    reason_id = released[0]['reason_id']
    check(
        'xét lại dùng đúng dòng sổ của lý do (wr:<id>), lý do served',
        rig.wake.get(reason_id)['status'] == 'served'
        and any(
            r['reason_ref'] == f'wr:{reason_id}' and r['status'] == 'ok' for r in rig.ledger.rows()
        ),
        rig.ledger.rows(),
    )
    check('lần chờ chuyển rejudged', rig.store.get_wait(waits[0]['id'])['status'] == 'rejudged')
    check(
        'xét lại hỏi agent_daily_calls với loại wait_unblocked',
        (rig.key, 'wait_unblocked') in rig.spent,
        rig.spent,
    )


def rejudge_choosing_wait_again_is_capped():
    rig = new_rig()
    rig.engine.reply = judge_reply('wait', 0.7, 'đợi', wait_for=['owner_message'])
    rig.proactive(source='scan:w2')
    rig.clock[0] += 5
    outcome = rig.rejudge(rig.release_on('owner_message'))
    check(
        'xét lại lại chọn wait: im/rejudge_limit (một lần xét lại mỗi tin gốc)',
        outcome and outcome[0]['silence_code'] == 'rejudge_limit',
        outcome,
    )


def expiry_with_follow_up_question():
    question = 'Anh muốn so với tuần trước hay tháng trước?'
    rig = new_rig()
    delivered = []
    rig.judge.register_sender(
        lambda dec, payload, mode: delivered.append((mode, payload.get('ask_clarify')))
    )
    rig.engine.reply = judge_reply(
        'wait', 0.6, 'thiếu số liệu', wait_for=['owner_message'], ask_clarify=question
    )
    rig.proactive(source='scan:w3')
    rig.clock[0] += 1801
    expired = rig.judge.tick()
    check(
        'quá 30 phút: lần chờ hết hạn ở vòng tick',
        len(expired) == 1 and expired[0]['action'] == 'expired',
        expired,
    )
    outcome = rig.rejudge(expired)
    check(
        'hết hạn có ask_clarify và có người gửi: một câu hỏi lại',
        delivered == [('ask_clarify', question)] and outcome[0]['kind'] == 'clarify',
        (delivered, outcome),
    )


def expiry_without_question():
    rig = new_rig()
    rig.engine.reply = judge_reply('wait', 0.6, 'đợi')
    rig.proactive(source='scan:w4')
    rig.clock[0] += 1801
    outcome = rig.rejudge(rig.judge.tick())
    check(
        'hết hạn không câu hỏi lại: im/wait_expired có lý do',
        outcome and outcome[0]['silence_code'] == 'wait_expired',
        outcome,
    )


def speak_without_sender_is_recorded_silent():
    rig = new_rig()
    rig.engine.reply = judge_reply('wait', 0.7, 'đợi', wait_for=['owner_message'])
    rig.proactive(source='scan:w5')
    rig.clock[0] += 5
    released = rig.release_on('owner_message')
    rig.engine.reply = judge_reply('speak', 0.9, 'ok')
    rig.rejudge(released)
    history = rig.judge.decisions(rig.key)
    check(
        'không ai đăng ký người gửi: speak sau xét lại được ghi lại thành im/no_sender (không giả là đã gửi)',
        any(d['silence_code'] == 'no_sender' for d in history),
        history,
    )


def host_private_chat_skips_the_judge():
    """The host's private chat path: a direct question never goes through the judge."""
    source = (Path(__file__).resolve().parents[2] / 'server' / 'main.py').read_text(
        encoding='utf-8'
    )
    hook = source[source.index('def _judge_dm_owner_message') :]
    hook = hook[: hook.index('\n\n\n')]
    check(
        'hook chat riêng của host chỉ GỠ CHỜ (release_waits), không gọi judge_proactive hay model',
        'release_waits' in hook and 'judge_proactive' not in hook and 'ask(' not in hook,
    )
    call_site = source.index('_judge_dm_owner_message(t.brain, t.persona[1], t.sid)')
    around_turn = source[call_site - 400 :][:2000]
    check(
        'lượt chat riêng của chủ vẫn dựng prompt và trả lời như cũ (không có cổng phán xử chen vào)',
        'judge_proactive' not in around_turn
        and re.search(r'await _turn_run_engine\(t\)', around_turn),
    )


speak_wait_silent()
failures_send_nothing()
owner_message_releases_and_rejudges_once()
rejudge_choosing_wait_again_is_capped()
expiry_with_follow_up_question()
expiry_without_question()
speak_without_sender_is_recorded_silent()
host_private_chat_skips_the_judge()
finish()
