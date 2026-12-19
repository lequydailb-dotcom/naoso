"""T3 review round 2, P2-1: a PROACTIVE team message that was told to wait is re-judged exactly
once when the wait lifts, instead of being cancelled.

    python tests/run.py t3_fix_judge_team_wait -v

Before the fix every wait outside a DM went to the team runner. A proactive message (a pulse
`say`, `ask_back` or `revise`) carries no `message_id`, so `_judge_wait_ctx` cancelled it: the
draft was lost and the decision sat at `wait` with no outcome (against 7.4 and GOAL 8.1). Now
lifting the wait re-judges the draft through `judge_proactive` (under the team's `judge_daily`
cap, never the agent's own daily allowance) and sends it through the registered sender. A team
batch wait whose source message is gone ends in a visible `silent/wait_cancelled` decision.
Real stores and a real team runner, stand-in engine only; no real model is called.
"""

import asyncio
import os

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import World, check, finish  # noqa: E402

WAIT_FOR_OWNER = '{"verdict":"wait","score":0.5,"reason":"đợi chủ","wait_for":["owner_message"]}'
SPEAK_NOW = '{"verdict":"speak","score":0.95,"reason":"đúng lúc"}'

world = World('team-proactive-wait', enabled=('lan', 'minh'))
minh = world.k('minh')
engine_script = [WAIT_FOR_OWNER, SPEAK_NOW, WAIT_FOR_OWNER, SPEAK_NOW]
world.jeng.decide = lambda prompt: engine_script.pop(0)
deliveries = []
budget_asks = []


def record_delivery(decision, payload, mode):
    deliveries.append((decision['verdict'], payload.get('draft'), mode, decision['context_ref']))


def allow_spend(key, purpose):
    budget_asks.append(purpose)
    return True, ''


world.judge.register_sender(record_delivery)
world.judge.try_spend = allow_spend


def propose(draft, source_event, payload):
    """Minh proposes `draft` in the team chat, as the pulse would."""
    return asyncio.run(
        world.judge.judge_proactive(
            agent_key=minh,
            context_ref=world.ctx,
            draft=draft,
            source_event=source_event,
            origin='pulse',
            payload=payload,
        )
    )


def owner_speaks():
    """Five seconds pass, the owner writes, and the waits on the team context are released."""
    world.now[0] += 5
    return world.judge.release_waits(world.ctx, {'kind': 'owner_message', 'at': world.now[0]})


# ---- 1. release without a reason (the 5 second loop, process_released) ----
first_draft = 'Nhắc cả nhóm hạn chót chiều nay'
held = propose(first_draft, 'pulse:tw:1', {'judge_daily': None, 'source_ref': 'task:t1'})
check('chuẩn bị: tin chủ động trong nhóm được phán xử chờ', held['verdict'] == 'wait', held)
released = owner_speaks()
wait_id = released[0]['wait']['id']
for item in released:
    item['reason_id'] = None
outcomes = asyncio.run(world.judge.process_released(released))
check(
    'gỡ chờ trong nhóm: bản nháp được xét lại đúng một lần và nói',
    [item['verdict'] for item in outcomes] == ['speak'] and outcomes[0]['kind'] == 'wait',
    outcomes,
)
check(
    'gỡ chờ trong nhóm: người gửi nhận đúng bản nháp, ngữ cảnh nhóm',
    deliveries == [('speak', first_draft, 'send', world.ctx)],
    deliveries,
)
closed_wait = world.js.get_wait(wait_id)
check(
    "gỡ chờ trong nhóm: lần chờ khép 'rejudged' (không 'cancelled')",
    closed_wait['status'] == 'rejudged',
    world.js.get_wait(wait_id),
)
check(
    'trong nhóm không hỏi hạn mức ngày của agent (trần judge_daily của nhóm)',
    'wait_unblocked' not in budget_asks,
    budget_asks,
)

# ---- 2. release through a wait_unblocked reason (the pulse calls serve_reason) ----
deliveries.clear()
second_hold = propose('Bản sửa ngắn hơn', 'wr:tw:2', {'judge_daily': None})
check('chuẩn bị: lần chờ thứ hai', second_hold['verdict'] == 'wait', second_hold)
reason_id = int(owner_speaks()[0]['reason_id'])
served = asyncio.run(world.judge.serve_reason(reason_id))
delivered_draft = deliveries and deliveries[0][1] == 'Bản sửa ngắn hơn'
check(
    'serve_reason trong nhóm: xét lại và gửi (không chuyển bộ chạy nhóm để bị huỷ)',
    served and served['verdict'] == 'speak' and delivered_draft,
    (served, deliveries),
)
check(
    'serve_reason trong nhóm: lý do khép',
    world.wake.get(reason_id)['status'] == 'served',
    world.wake.get(reason_id),
)
served_again = asyncio.run(world.judge.serve_reason(reason_id))
check(
    'gọi lại lần hai: không xét lại lần nữa (đúng một lần)',
    served_again is None and len(deliveries) == 1,
    (served_again, deliveries),
)

# ---- 3. a team batch wait whose source message is gone: silent/wait_cancelled ----
ORPHAN = 'msg:9999'
orphan_decision = world.js.add_decision(
    {
        'agent_key': minh,
        'context_ref': world.ctx,
        'source_event': ORPHAN,
        'root_ref': ORPHAN,
        'kind': 'message',
        'verdict': 'wait',
        'excerpt': 'câu hỏi cũ',
    },
    now=world.now[0],
)
world.js.add_wait(
    decision_id=orphan_decision,
    agent_key=minh,
    context_ref=world.ctx,
    root_ref=ORPHAN,
    source_event=ORPHAN,
    until_kinds=['owner_message'],
    until_ts=world.now[0] + 1800,
    job_refs=[],
    payload={'message_id': 9999, 'kind': 'message'},
    now=world.now[0],
)
orphan_items = owner_speaks()


async def run_team_waits():
    world.runner._bind_loop()
    return await world.runner._judge_team_waits(orphan_items)


asyncio.run(run_team_waits())
cancelled = [
    decision
    for decision in world.decisions('minh')
    if decision.get('silence_code') == 'wait_cancelled'
]
check(
    'lần chờ của lô nhóm mất tin gốc: có quyết định silent/wait_cancelled nhìn thấy được',
    len(cancelled) == 1 and cancelled[0]['verdict'] == 'silent',
    cancelled,
)

finish()
