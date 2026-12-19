"""T3 review, part L: the reaction review turn and the agent's self review.

    python tests/run.py t3_fix_review_learn -v

- L P2-1: an ask_back/revise in a DM is not lost to the judge's budget: the judge turn spends at
  reaction_review priority, two free calls are needed before the reason is claimed, and a judge
  stopped by budget leaves the "Chờ hạn mức" status with the sources back on a waiting reason
  (nothing consumed).
- L P2-2: a new DM message carries the source session id so it lands in the SAME session as the
  message that got the reaction (the main.py half is in test_t3_fix_pulse_main).
- L P2-3: self review neither counts nor consumes sources still held by an unfinished
  reaction_review reason, nor labels that came from a reaction.
- L P2-4: reverting an offset_set removes only its own shift; what the owner taught through
  labels inside the window stays.
- L P2-5: a self-review lesson_add needs at least one piece of evidence from the TARGET context.
- L P3: an owner revert through the P route is recorded as `owner`, not `policy_revert`.

Real stores, the real T2 projector, the real budget (`agent_budget`) and the REAL
`agent_judge.Judge` with a marked stand-in ask function; the review engine is a stand-in too.
No real model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fix-learn-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-fix-learn-w-'))

import agent_budget  # noqa: E402
import agent_judge  # noqa: E402
import agent_judge_store  # noqa: E402
import agent_ledger  # noqa: E402
import agent_review  # noqa: E402
import feedback_projector  # noqa: E402
import resonance_store  # noqa: E402
import sessions  # noqa: E402
import team_store  # noqa: E402

mark_fake = getattr(agent_judge, 'mark_test_fake', lambda fn: fn)
failures = []


def check(label, passed, detail=''):
    tail = f'  {str(detail)[:500]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


def review_reply(outcome, consumed, message='', reason='lý do'):
    """The JSON a review engine answers with."""
    body = {'outcome': outcome, 'message': message, 'consumed': consumed, 'reason': reason}
    return json.dumps(body, ensure_ascii=False)


class ReviewEngine:
    """Stand-in review engine: answers with `text` and records each request."""

    def __init__(self):
        self.text = None
        self.calls = []

    def engine_for(self, key, ctx, purpose):
        async def answer(request):
            await request['engine_started']()
            self.calls.append(request)
            return {'text': self.text, 'tokens_in': 1, 'tokens_out': 1}

        answer.marks_engine = True
        return 'fake', 'fake-model', answer


SPEAK_REPLY = '{"verdict":"speak","score":0.95,"reason":"đúng lúc"}'
world_count = 0


def build_world(judge=None, ask_reply=SPEAK_REPLY, resonance=False):
    """Fresh stores and a ReviewHost for agent `viet`.

    With `judge=None` the review uses the REAL Judge class (real judge store, real budget via
    agent_budget.wire) whose model ask is a marked stand-in.
    """
    global world_count
    world_count += 1
    folder = WORK_DIR / f'{world_count:02d}'
    folder.mkdir()
    goals = resonance_store.GoalStore(folder / 'resonance.sqlite3')
    chats = sessions.SessionStore(db_path=folder / 'chat.db')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    owner = resonance_store.Principal('owner', 'owner', str(folder))
    agent = goals.agent_set_enabled(owner, 'viet', True)['agent_key']
    agent_budget.wire(lambda: goals)
    judge_purposes = []

    async def ask_model(prompt, purpose, started):
        started()
        judge_purposes.append(purpose)
        return ask_reply

    judge_store = agent_judge_store.JudgeStore(folder / 'agent_judge.sqlite3')
    real_judge = agent_judge.Judge(
        store=judge_store,
        ledger=lambda: agent_ledger.CallLedger(goals),
        wake=lambda: agent_ledger.WakeReasons(goals),
        ask=mark_fake(ask_model),
        engine_label=lambda: ('fake-aux', 'j'),
        resonance_on=lambda key: resonance,
        policy_change=lambda *args: None,
    )
    agent_judge.wire(real_judge)
    projector = feedback_projector.FeedbackProjector(
        resonance=lambda: goals,
        sessions=lambda: chats,
        teams=lambda: teams,
        team_view=lambda team, session, message: None,
    )
    dm_session = chats.create_session(brain=str(folder), channel='agent:viet')
    # A second session of the same agent, so a reply landing in the wrong one would show.
    other_session = chats.create_session(brain=str(folder), channel='agent:viet')
    engine = ReviewEngine()
    sent = []
    events = []

    def deliver(key, ctx, text, meta):
        sent.append((key, ctx, text, dict(meta)))
        return {'session_id': meta.get('session_id') or other_session, 'message_id': 1}

    deps = agent_review.ReviewDeps(
        store=lambda: goals,
        reactions=projector,
        engine_for=engine.engine_for,
        persona=lambda key: '',
        try_busy=lambda key, token: True,
        release_busy=lambda key, token: None,
        send=deliver,
        publish=events.append,
        contexts=lambda key: [f'dm:{key}'],
    )
    if judge is not None:
        deps.judge = judge
    return SimpleNamespace(
        goals=goals,
        chats=chats,
        projector=projector,
        agent=agent,
        dm=f'dm:{agent}',
        dm_session=dm_session,
        engine=engine,
        host=agent_review.ReviewHost(deps),
        wake=agent_ledger.WakeReasons(goals),
        sent=sent,
        events=events,
        judge_purposes=judge_purposes,
        judge_store=judge_store,
        judge=real_judge,
    )


def react_in_dm(world, text, value='sad', reasons=('too_long',)):
    """Post an assistant message in the DM and react to it; returns (message id, source ref)."""
    message_id = world.chats.append_message(world.dm_session, 'assistant', text)
    logged = world.chats.set_dm_reaction(
        world.dm_session,
        message_id,
        value=value,
        reasons=list(reasons),
        comment='',
        nonce=f'n{message_id}-{text}',
        agent_key=world.agent,
    )
    world.projector.project('dm', logged['log_id'])
    return message_id, f"rx:dm:{logged['log_id']}"


def spend_scans(world, count):
    ledger = agent_ledger.CallLedger(world.goals)
    for index in range(count):
        call = ledger.reserve(
            purpose='scan',
            reason_ref=f'scan:fill:{world.agent}:{index}',
            agent_key=world.agent,
            context_ref=world.dm,
            obligation=False,
        )
        ledger.settle(call, 'ok')


def waiting_reviews(world):
    return world.wake.reasons(agent_key=world.agent, status='pending', code='reaction_review')


def serve(world, reason):
    return run(world.host.serve_reaction_review(reason))


def reaction_status(world, message_id):
    return world.chats.dm_reaction_of(world.dm_session, message_id)


def proactive_decision(world, event, excerpt):
    return world.judge_store.add_decision(
        {
            'agent_key': world.agent,
            'context_ref': world.dm,
            'source_event': event,
            'kind': 'proactive',
            'verdict': 'silent',
            'excerpt': excerpt,
        }
    )


# ---- L P2-1a: cap 6 with 4 used: the review (5) and the judge turn (6) both run and send ----
roomy = build_world()
spend_scans(roomy, 4)
roomy_message, roomy_source = react_in_dm(roomy, 'Báo cáo dài dòng')
roomy_reasons = waiting_reviews(roomy)
roomy.engine.text = review_reply('revise', [roomy_source], message='Bản ngắn gọn hơn')
roomy_result = serve(roomy, roomy_reasons[0])
check(
    'cap 6 đã dùng 4: lượt phán xử tin mới không bị hạn mức chặn, tin revise được gửi',
    len(roomy.sent) == 1 and roomy.judge_purposes == ['agent_judge'],
    (roomy_result, roomy.sent, roomy.judge_purposes),
)
adjusted = reaction_status(roomy, roomy_message)
check(
    "trạng thái 'Đã điều chỉnh' (không phải 'Phán xử chọn im')",
    adjusted['status'] == 'adjusted',
    adjusted,
)

# ---- L P2-2: the new message carries the source session ----
reply_meta = roomy.sent[0][3] if roomy.sent else {}
check(
    'tin mới ở chat riêng mang session_id của phiên có tin bị phản hồi, reply_to đúng tin',
    roomy.sent
    and reply_meta.get('session_id') == roomy.dm_session
    and reply_meta.get('reply_to') == roomy_message,
    roomy.sent,
)

# ---- L P2-1b: only one call left: the reason is not claimed and nothing is consumed ----
tight = build_world()
spend_scans(tight, 5)
tight_message, tight_source = react_in_dm(tight, 'Tin thứ hai')
tight_reason = waiting_reviews(tight)[0]
tight.engine.text = review_reply('revise', [tight_source], message='Bản sửa')
tight_result = serve(tight, tight_reason)
check(
    'chỉ còn 1 lượt ở chat riêng: lượt xem xét KHÔNG chạy (cần 2: xem xét + phán xử)',
    tight_result.get('outcome') == 'quota' and tight.engine.calls == [],
    tight_result,
)
untouched_sources = all(
    source['consumed_at'] is None for source in tight.wake.sources(tight_reason['id'])
)
check(
    'chỉ còn 1 lượt: lý do giữ pending, nguồn chưa tiêu thụ',
    tight.wake.get(tight_reason['id'])['status'] == 'pending' and untouched_sources,
    tight.wake.get(tight_reason['id']),
)
check(
    "chỉ còn 1 lượt: trạng thái 'Chờ hạn mức'",
    reaction_status(tight, tight_message)['status'] == 'waiting_quota',
    reaction_status(tight, tight_message),
)
import agent_pulse  # noqa: E402


def quota_events(world):
    return agent_pulse.events(world.goals, world.agent, kinds=('quota',))


quota_rows_before = len(quota_events(tight))
pushes_before = len(tight.events)
for _ in range(3):
    serve(tight, tight_reason)
quota_rows_after = len(quota_events(tight))
check(
    "hết hạn mức phục vụ lại nhiều nhịp: không ghi thêm dòng sự kiện 'quota' hay gói WS (khử lặp, L P3)",
    quota_rows_after == quota_rows_before == 1 and len(tight.events) == pushes_before,
    (quota_rows_before, quota_rows_after, pushes_before, len(tight.events)),
)


# ---- L P2-1c: the judge stops on budget: sources go back to a waiting reason ----
class BudgetStoppedJudge:
    """Judge double that always reports it ran out of the agent's daily calls."""

    def __init__(self):
        self.calls = 0

    async def proactive(self, **kwargs):
        self.calls += 1
        return {
            'verdict': 'silent',
            'silence_code': 'waiting_quota',
            'decision_id': 7,
            'reason': 'agent_daily_calls',
        }

    def profile(self, key):
        return {'offsets': {}}


stopped = build_world(judge=BudgetStoppedJudge())
stopped_message, stopped_source = react_in_dm(stopped, 'Tin thứ ba')
stopped_reason = waiting_reviews(stopped)[0]
stopped.engine.text = review_reply('ask_back', [stopped_source], message='Anh muốn ngắn cỡ nào?')
stopped_result = serve(stopped, stopped_reason)
stopped_status = reaction_status(stopped, stopped_message)
check(
    "phán xử báo waiting_quota: trạng thái 'Chờ hạn mức', KHÔNG phải 'Phán xử chọn im'",
    stopped_status['status'] == 'waiting_quota',
    (stopped_status, stopped_result),
)
requeued = waiting_reviews(stopped)
live_sources = []
if requeued:
    live_sources = [
        source['source_ref'] for source in stopped.wake.sources(requeued[0]['id'], live_only=True)
    ]
check(
    'phán xử báo waiting_quota: nguồn về một lý do chờ mới, chưa tiêu thụ (không mất phản hồi)',
    len(requeued) == 1 and live_sources == [stopped_source],
    (requeued, stopped_result),
)
check('không gửi tin nào', stopped.sent == [])
retried = serve(stopped, requeued[0])
check(
    'lùi lại: lý do vừa trả về không bị phục vụ lại ngay ở nhịp kế (backoff)',
    retried.get('outcome') == 'backoff',
    retried,
)

import time  # noqa: E402

# ---- L P2-3: self review does not relearn feedback an open reaction review still holds ----
learner = build_world()
love_message, love_source = react_in_dm(learner, 'Tin A', value='love', reasons=())
sad_message, sad_source = react_in_dm(learner, 'Tin B', value='sad', reasons=('too_long',))
open_reviews = waiting_reviews(learner)
held_sources = set()
if len(open_reviews) == 1:
    held_sources = {
        source['source_ref'] for source in learner.wake.sources(open_reviews[0]['id'], True)
    }
check(
    'chuẩn bị: hai reaction nằm trong một lý do reaction_review đang chờ',
    len(waiting_reviews(learner)) == 1 and held_sources == {love_source, sad_source},
)
history_decision = proactive_decision(learner, 'pulse:1', 'nháp 1')
reaction_decision = proactive_decision(learner, 'pulse:2', 'nháp 2')
learner.judge.label(history_decision, 'should_speak', 'owner', source='history')
learner.judge.label(reaction_decision, 'should_speak', 'owner', source='reaction')
evidence = learner.host.evidence(learner.goals, learner.agent, time.time() + 1)
counted_signals = {signal['source_ref'] for signal in evidence['signals']}
counted_labels = {label['id'] for label in evidence['labels']}
check(
    'tự rà soát: không đếm tín hiệu của reaction còn trong lý do reaction_review chưa xong',
    love_source not in counted_signals and sad_source not in counted_signals,
    counted_signals,
)
check(
    'tự rà soát: không đếm nhãn sinh từ trục nói/im của reaction; nhãn chủ sửa trong lịch sử vẫn đếm',
    reaction_decision not in counted_labels and history_decision in counted_labels,
    counted_labels,
)

# ---- L P2-5: lesson_add needs evidence from the target context itself ----
lesson_time = time.time()
CONTEXTS = ['team:A', 'team:B', learner.dm]


def add_lesson(evidence_ids, evidence_contexts, run_ref):
    change = {
        'kind': 'lesson_add',
        'context_ref': 'team:B',
        'text': 'Luôn báo số liệu',
        'lesson_kind': 'method',
        'evidence': evidence_ids,
        'why': 'x',
    }
    return learner.host.apply_change(
        learner.goals,
        learner.agent,
        change,
        evidence_contexts,
        {},
        CONTEXTS,
        run_ref,
        lesson_time,
    )


foreign_only = add_lesson(['decision:1'], {'decision:1': 'team:A'}, 'selfreview:t5')
check(
    'lesson_add cho team:B chỉ có bằng chứng của team:A: bị từ chối (evidence_context)',
    foreign_only['status'] == 'rejected' and foreign_only['reason'] == 'evidence_context',
    foreign_only,
)
with_own = add_lesson(
    ['decision:1', 'decision:2'],
    {'decision:1': 'team:A', 'decision:2': 'team:B'},
    'selfreview:t5b',
)
check(
    'lesson_add có ít nhất một bằng chứng của team:B: được áp',
    with_own['status'] == 'applied',
    with_own,
)

# ---- L P2-4: reverting an offset_set keeps what the owner taught by label ----
reverting = build_world(resonance=True)
agent_review.ensure(reverting.goals)
revert_time = time.time()


def offset_now():
    return reverting.judge_store.get_offset(reverting.agent, reverting.dm)


offset_change = reverting.host.apply_change(
    reverting.goals,
    reverting.agent,
    {
        'kind': 'offset_set',
        'context_ref': reverting.dm,
        'value': 0.2,
        'evidence': ['decision:1'],
        'why': 'kín tiếng hơn',
    },
    {'decision:1': reverting.dm},
    {},
    [reverting.dm],
    'selfreview:t6',
    revert_time,
)
check(
    'chuẩn bị: tự rà soát đặt độ lệch 0.2',
    offset_change['status'] == 'applied' and abs(offset_now() - 0.2) < 1e-3,
    (offset_change, offset_now()),
)
taught = proactive_decision(reverting, 'pulse:6', 'nháp 6')
owner_label = reverting.judge.label(taught, 'should_speak', 'owner', source='history')
taught_offset = offset_now()
check(
    "chuẩn bị: chủ dạy 'Đáng lẽ nên nói' trong cửa sổ quan sát dịch độ lệch xuống",
    owner_label['effect'] == 'applied' and taught_offset < 0.2 - 0.05,
    (owner_label, taught_offset),
)
reverting.host.revert_policy(
    {
        'source': f"self_review:{offset_change['change_id']}",
        'revert_by': 'owner',
        'revert_reason': 'owner',
    }
)
reverted_offset = offset_now()
check(
    'quay lại offset_set: chỉ bỏ phần +0.2 của chính nó, phần chủ dạy được giữ (không về 0.0)',
    abs(reverted_offset - (taught_offset - 0.2)) < 2e-3,
    (taught_offset, reverted_offset),
)
with closing(reverting.goals._conn()) as connection:
    change_row = connection.execute(
        'SELECT status, revert_reason FROM agent_review_changes WHERE id=?',
        (offset_change['change_id'],),
    ).fetchone()
check(
    "chủ quay lại qua route của P: lý do ghi 'owner' (L P3)",
    change_row['status'] == 'reverted' and change_row['revert_reason'] == 'owner',
    dict(change_row),
)

# ---- L P3: an empty string is not "no limit"; a change stuck at applying shows up ----
blank_rejected = False
try:
    agent_budget.set_cap(reverting.goals, reverting.agent, '', by='owner')
except ValueError:
    blank_rejected = True
check(
    "set_cap(''): lỗi nhập (route trả 400), không âm thầm bỏ trần",
    blank_rejected and agent_budget.get_cap(reverting.goals, reverting.agent) == 6,
    agent_budget.get_cap(reverting.goals, reverting.agent),
)
stuck_change = reverting.host._record_change(
    reverting.goals,
    'selfreview:crash',
    reverting.agent,
    reverting.dm,
    'lesson_add',
    'lesson_add|x|y',
    ['decision:1'],
    'x',
    'applying',
    now=revert_time - 3600,
)
reverting.host.refresh_policy_labels(revert_time)
lessons_part = reverting.host.view_part(reverting.goals, reverting.agent)
stuck_row = next((row for row in lessons_part['changes'] if row['id'] == stuck_change), None)
check(
    'tiến trình chết giữa applying và applied: thay đổi hiện trong mục Bài học với trạng thái interrupted',
    stuck_row is not None and stuck_row['status'] == 'interrupted' and not stuck_row['can_revert'],
    stuck_row,
)

# ---- round 2 P2-2: the team judge cap must not make the review call the model again ----
# Pin the clock at 10:00 today (machine time) so four retries an hour apart stay inside one day
# whenever the test runs. Using the real time made the fourth retry cross midnight after 20:00,
# reset judge_daily, and turn the test falsely red.
clock = [agent_budget.day_start(time.time()) + 10 * 3600]
TEAM_CTX = 'team:tcap'


class CappedJudge(BudgetStoppedJudge):
    """Judge double that reports the team's judge_daily cap is reached."""

    async def proactive(self, **kwargs):
        self.calls += 1
        return {'verdict': 'silent', 'silence_code': 'judge_cap', 'decision_id': 8, 'reason': ''}


# (a) The cap is used up BEFORE the reason is claimed: no model call, however many retries.
capped = build_world()
capped.host.deps.clock = lambda: clock[0]
capped.host.deps.judge_payload = lambda ctx: {'judge_daily': 1} if ctx.startswith('team:') else {}
team_ledger = agent_ledger.CallLedger(capped.goals)
used_call = team_ledger.reserve(
    purpose='judge_batch',
    reason_ref='judge:tcap:used',
    agent_key='',
    context_ref=TEAM_CTX,
    obligation=False,
)
team_ledger.settle(used_call, 'ok')
capped_reason = capped.wake.add_source(
    capped.agent, TEAM_CTX, 'reaction_review', 'rx:team:881', now=clock[0]
)
capped.engine.text = review_reply('revise', ['rx:team:881'], message='Bản sửa')
retry_outcomes = []
for _ in range(4):
    clock[0] += 3600
    retry_outcomes.append(serve(capped, capped.wake.get(capped_reason))['outcome'])
check(
    'trần phán xử của nhóm đã hết: 4 lần thử lại, KHÔNG lời gọi model nào của lượt xem xét',
    capped.engine.calls == [] and all(item in ('quota', 'backoff') for item in retry_outcomes),
    (len(capped.engine.calls), retry_outcomes),
)
check(
    'trần phán xử của nhóm đã hết: lý do giữ pending, nguồn chưa tiêu thụ',
    capped.wake.get(capped_reason)['status'] == 'pending',
    capped.wake.get(capped_reason),
)

# (b) The judge reports judge_cap AFTER a review: back off to the next day, no new call today.
late_cap = build_world(judge=CappedJudge())
clock[0] = agent_budget.day_start(time.time()) + 10 * 3600  # 10:00
late_cap.host.deps.clock = lambda: clock[0]
late_reason = late_cap.wake.add_source(
    late_cap.agent, TEAM_CTX, 'reaction_review', 'rx:team:991', now=clock[0]
)
late_cap.engine.text = review_reply('revise', ['rx:team:991'], message='Bản sửa')
serve(late_cap, late_cap.wake.get(late_reason))
check(
    'chuẩn bị: một lượt xem xét chạy, phán xử báo judge_cap, nguồn về lý do chờ',
    len(late_cap.engine.calls) == 1 and len(waiting_reviews(late_cap)) == 1,
    (len(late_cap.engine.calls), waiting_reviews(late_cap)),
)


def serve_all_waiting(world):
    for reason in waiting_reviews(world):
        serve(world, reason)


for _ in range(5):
    clock[0] += 3600
    serve_all_waiting(late_cap)
check(
    'judge_cap: thử lại trong cùng ngày (5 giờ) không thêm lời gọi model nào',
    len(late_cap.engine.calls) == 1,
    len(late_cap.engine.calls),
)
clock[0] = agent_budget.day_start(clock[0]) + 86400 + 3600 * 2  # 02:00 the next day
serve_all_waiting(late_cap)
check(
    'judge_cap: sang ngày mới thì xem lại đúng một lần',
    len(late_cap.engine.calls) == 2,
    len(late_cap.engine.calls),
)

if failures:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
print('\nOK')
