"""T3 review, part J, P2-4: a failed volunteer turn keeps its "volunteer" identity for Retry.

    python tests/run.py t3_fix_judge_retry -v

Before the fix `demote()` set `volunteer=False`, so Retry: (a) on an owner message became a
direct `member_reply` call that skipped the judge; (b) on an agent message (related review,
waiting) raised "no owner message found"; (c) left a successful retry at `silent/turn_blocked`;
(d) lost the text of a `clarify` question. Real stores and team runner; the team-turn engine
and the judge engine are FAKES.
"""

import asyncio
import os

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import World, batch, check, finish, keys_in  # noqa: E402
import agent_judge as AJ  # noqa: E402

QUESTION = 'Cả nhóm ơi, ai biết cách xử lý doanh thu tháng này không?'
MEMBERS = ('lan', 'minh', 'hoa')


def failing_engine(w, fail):
    """Wrap the world's fake team-turn engine so it raises while `fail['on']` is set (the turn
    could not post its message) and otherwise behaves as before."""
    wrapped = w.eng.engine_for

    def engine_for(team, key, role):
        prov, model, inner = wrapped(team, key, role)

        async def guarded(req):
            if not fail['on']:
                return await inner(req)
            w.eng.calls.append(
                {'agent': key, 'role': role, 'prompt': req['prompt'], 'failed': True}
            )
            raise RuntimeError('engine down')

        return prov, model, guarded

    w.runner.engine_for = engine_for


def broken_world(name, **kw):
    """A World whose engine starts out failing; returns it with the switch to fix it."""
    world = World(name, enabled=MEMBERS, **kw)
    switch = {'on': True}
    failing_engine(world, switch)
    return world, switch


def retry_run(w, mid, key):
    out = []

    async def go():
        w.runner._bind_loop()
        sub = await asyncio.to_thread(w.runner.retry_reply, w.team_id, mid, key)
        out.append(sub)
        if sub:
            await w.runner.run_replies(sub)
        await w.runner.wait_background()

    asyncio.run(go())
    return out[0]


def calls_since(w, start, slug):
    return [c for c in w.eng.calls[start:] if c['agent'] == w.k(slug)]


async def run_vol(w_, mid_, decs, kind):
    w_.runner._bind_loop()
    await w_.runner._run_volunteers(w_.team_id, mid_, decs, kind=kind, via_key=w_.k('minh'))
    await w_.runner.wait_background()


def run_volunteer_once(w, mid, decision_id, kind):
    public = AJ.public_decision(w.js.get_decision(decision_id))
    asyncio.run(run_vol(w, mid, [public], kind))


# ---- 1. Owner message: Retry is still a volunteer turn, and success puts it back to speak ----
w, fail = broken_world('retry-owner', roles={'minh': 'doanh thu', 'hoa': 'kho'})
minh = w.k('minh')
w.jeng.decide = lambda p: batch(
    **{k: ('speak', 0.95) if k == minh else ('silent', 0.1) for k in keys_in(p)}
)
mid = int(w.send(QUESTION)['message_id'])
picked = [
    d for d in w.decisions('minh') if (d['source_event'], d['kind']) == (f'msg:{mid}', 'message')
]
check(
    'chuẩn bị: minh được chọn tự lên tiếng nhưng lượt lỗi nên bị hạ (silent/turn_blocked)',
    picked and (picked[0]['verdict'], picked[0]['silence_code']) == ('silent', 'turn_blocked'),
    picked,
)
fail['on'] = False
start = len(w.eng.calls)
result = retry_run(w, mid, minh)
roles = [c['role'] for c in calls_since(w, start, 'minh')]
check(
    'Thử lại tin của chủ: giữ vai tự lên tiếng (volunteers), không thành lời gọi trực tiếp',
    result and result.get('volunteers') == [minh],
    result,
)
check(
    'Thử lại tin của chủ: lượt chạy là member_volunteer, KHÔNG phải member_reply',
    roles == ['member_volunteer'],
    roles,
)
after = w.js.get_decision(picked[0]['id'])
check(
    'Thử lại thành công: quyết định về lại speak, tự lên tiếng, gắn tin',
    after['verdict'] == 'speak'
    and after['volunteer']
    and after['message_ref'].startswith('msg:')
    and not after['silence_code'],
    after,
)

# ---- 2. Agent message (related review): Retry works ----
w2, fail2 = broken_world('retry-agent')
agent_mid = int(
    w2.ss.append_team_message(
        w2.team['session_id'],
        'assistant',
        'Minh: doanh thu giảm 10%',
        author_kind='agent',
        author_ref=w2.k('minh'),
    )[0]
)
related = {
    'agent_key': w2.k('hoa'),
    'context_ref': w2.ctx,
    'source_event': f'related:{agent_mid}',
    'root_ref': 'msg:1',
    'kind': 'related',
    'verdict': 'speak',
    'address': 'none',
    'score': 0.9,
    'threshold': 0.6,
    'reason': 'liên quan kho',
    'volunteer': True,
    'features': {'reply_to': agent_mid, 'relation': 'job'},
}
rel_id = w2.js.add_decision(related)
run_volunteer_once(w2, agent_mid, rel_id, 'related')
state = w2.js.get_decision(rel_id)
check(
    'chuẩn bị: lượt xem xét liên quan của hoa lỗi, quyết định bị hạ',
    state['verdict'] == 'silent',
    state,
)
fail2['on'] = False
result2 = error2 = None
try:
    result2 = retry_run(w2, agent_mid, w2.k('hoa'))
except Exception as exc:  # noqa: BLE001
    error2 = exc
check(
    "Thử lại trên tin của agent: không ném 'không tìm thấy tin của chủ nhóm', giữ vai tự lên tiếng",
    error2 is None and result2 and result2.get('volunteers') == [w2.k('hoa')],
    (result2, error2),
)
state = w2.js.get_decision(rel_id)
check(
    'Thử lại trên tin của agent thành công: quyết định về lại speak',
    state['verdict'] == 'speak',
    state,
)

# ---- 3. A clarify question: Retry keeps the question's text ----
w3, fail3 = broken_world('retry-clarify')
owner_mid = int(
    w3.ss.append_team_message(
        w3.team['session_id'],
        'user',
        'Chuẩn bị báo cáo quý nhé',
        author_kind='owner',
        author_ref='owner',
    )[0]
)
ASK = 'Báo cáo quý mấy, năm nào?'
clarify_id = w3.js.add_decision(
    {
        'agent_key': w3.k('minh'),
        'context_ref': w3.ctx,
        'source_event': f'msg:{owner_mid}',
        'root_ref': f'msg:{owner_mid}',
        'kind': 'clarify',
        'verdict': 'speak',
        'address': 'none',
        'ask_clarify': ASK,
        'volunteer': True,
        'features': {'reply_to': owner_mid, 'expired_wait': 1},
    }
)
run_volunteer_once(w3, owner_mid, clarify_id, 'clarify')
fail3['on'] = False
start = len(w3.eng.calls)
result3 = retry_run(w3, owner_mid, w3.k('minh'))
fresh = calls_since(w3, start, 'minh')
check(
    'Thử lại câu hỏi lại: lượt member_volunteer giữ đúng nội dung clarify',
    result3 and [c['role'] for c in fresh] == ['member_volunteer'] and ASK in fresh[0]['prompt'],
    [(c['role'], c['prompt'][-300:]) for c in fresh],
)

finish()
