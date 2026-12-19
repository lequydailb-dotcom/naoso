"""Reaction review turns end to end (T3 part L; design 3.2-3.4, 4.4, 9; GOAL 6.2, 12 cases 4, 5, 13).

Run with `python tests/run.py agent_review -v`.

Everything is real except the agent engine and the judge, which are injected fakes: the
resonance store, chat sessions, team store, a throwaway kanban, the T2 projector, the team runner
and P's pulse host. The checks cover:
- every outcome (keep, ask_back, revise, lesson) and the reaction status the real host leaves;
- malformed replies (no JSON, extra keys, empty or foreign `consumed`, missing lesson) end the
  turn as `error` and put the reason back to `pending`;
- `consumed` may be a subset: leftovers, and sources that arrive mid turn, move to one new
  pending reason and are seen exactly once by the next turn;
- the judge choosing silence or wait, a failed send, and a released wait that does send;
- a lesson reaches the next prompt only in its own context (DM or team), with its source id;
- busy keeps the reason pending without spending an attempt; no quota means "Chờ hạn mức" and
  no ledger row;
- decisions land in `agent_pulse_events`, and P's pulse host hands reasons to the registered
  handler.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-review-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_ROOT = Path(tempfile.mkdtemp(prefix='naota-review-w-'))

import agent_budget as AB  # noqa: E402
import agent_ledger as ALG  # noqa: E402
import agent_lessons as ALS  # noqa: E402
import agent_pulse as AP  # noqa: E402
import agent_pulse_host as PH  # noqa: E402
import agent_review as AR  # noqa: E402
import feedback_projector as FP  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failed_labels = []


def check(label, passed, detail=''):
    """Print one ok/FAIL line; the detail is only shown when the check fails."""
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  {str(detail)[:500]}'
    print(line)
    if not passed:
        failed_labels.append(label)


def always_allowed(key, purpose, at=None, reason_ref=None):
    return True, ''


class FakeAgentEngine:
    """Stands in for the agent's model.

    Each call records the request, snapshots the ledger rows of its turn (so a test can see the
    seat taken before the engine ran) and answers with `reply`, which is either fixed text or a
    function of the request. `on_call` lets a test inject an event in the middle of a turn.
    """

    def __init__(self, store):
        self.store = store
        self.reply = None
        self.requests = []
        self.on_call = None

    def _ledger_rows(self, turn_ref):
        sql = 'SELECT purpose, status, obligation, counted FROM agent_calls WHERE reason_ref=?'
        with closing(self.store._conn()) as conn:
            return [dict(row) for row in conn.execute(sql, (turn_ref,)).fetchall()]

    def engine_for(self, key, ctx, purpose):
        async def answer(req):
            await req['engine_started']()
            req['ledger_seen'] = self._ledger_rows(req['turn_id'])
            self.requests.append(req)
            if self.on_call:
                self.on_call(req)
            text = self.reply(req) if callable(self.reply) else self.reply
            return {'text': text, 'tokens_in': 5, 'tokens_out': 7}

        answer.marks_engine = True
        return 'fake', 'fake-model', answer


class FakeJudge:
    """Same surface as `JudgeAdapter`: always returns the verdict it was built with."""

    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = []

    async def proactive(self, **kwargs):
        self.calls.append(kwargs)
        return {'verdict': self.verdict, 'decision_id': 900 + len(self.calls), 'reason': 'giả'}


class ReviewWorld:
    """One brain folder with an enabled agent `viet`, a team it leads and a DM session."""

    created = 0

    def __init__(self, budget='fake', verdict='speak', send_ok=True):
        ReviewWorld.created += 1
        folder = WORK_ROOT / f'{ReviewWorld.created:02d}'
        folder.mkdir()
        self.folder = folder
        self.send_ok = send_ok
        self.goals = RS.GoalStore(folder / 'resonance.sqlite3')
        self.chats = sessions.SessionStore(db_path=folder / 'chat.db')
        self.tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
        self.teams = team_store.TeamStore(folder / 'team.sqlite3')
        self.owner = RS.Principal('owner', 'owner', str(folder))
        self.key = self.goals.agent_set_enabled(self.owner, 'viet', True)['agent_key']
        self.sent = []
        self.busy = set()
        self.events = []
        self.team_requests = []

        self.projector = FP.FeedbackProjector(
            resonance=lambda: self.goals,
            sessions=lambda: self.chats,
            teams=lambda: self.teams,
            team_view=lambda t, s, m: self.runner.team_message_view(t, s, m),
        )
        self.learning = ALS.TeamLearning(lambda: self.goals)
        self.runner = TR.TeamRunner(
            teams=self.teams,
            tasks=self.tasks,
            sessions=self.chats,
            engine_for=self._team_engine_for,
            publish=lambda event: None,
            agent_info=lambda root, k: {'slug': 'viet', 'name': 'Viết', 'system': ''},
            projector=self.projector,
            learning=self.learning,
        )

        self.tid = team_store.new_team_id()
        self.tsid = self.chats.create_session(brain=str(folder), channel=f'team:{self.tid}')
        self.teams.create_team(str(folder), 'Đội', '', self.tsid, team_id=self.tid)
        self.teams.add_member(self.tid, self.key, 'viet')
        self.teams.set_leader(self.tid, self.key)
        self.dsid = self.chats.create_session(brain=str(folder), channel='agent:viet')

        self.engine = FakeAgentEngine(self.goals)
        self.judge = FakeJudge(verdict)
        if budget == 'fake':
            budget = always_allowed
        deps = AR.ReviewDeps(
            store=lambda: self.goals,
            reactions=self.projector,
            engine_for=self.engine.engine_for,
            persona=lambda k: 'Bạn là Viết.',
            try_busy=lambda k, token: k not in self.busy,
            release_busy=lambda k, token: None,
            send=self._send,
            judge=self.judge,
            budget=budget,
            publish=self.events.append,
            contexts=lambda k: [f'team:{self.tid}', f'dm:{k}'],
        )
        self.host = AR.ReviewHost(deps)
        self.wake = ALG.WakeReasons(self.goals)

    @property
    def dm_ctx(self):
        return f'dm:{self.key}'

    @property
    def team_ctx(self):
        return f'team:{self.tid}'

    def _team_engine_for(self, team, key, role):
        async def answer(req):
            self.team_requests.append(req)
            return {'text': 'Trả lời nhóm'}

        return 'fake', 'fake', answer

    def _send(self, key, ctx, text, meta):
        self.sent.append((key, ctx, text, meta))
        if not self.send_ok:
            return None
        if not ctx.startswith('team:'):
            message_id = self.chats.append_message(self.dsid, 'assistant', text)
            return {'session_id': self.dsid, 'message_id': message_id}
        message_id, _ = self.chats.append_team_message(
            self.tsid,
            'assistant',
            text,
            author_kind='agent',
            author_ref=key,
            reply_to=meta.get('reply_to'),
        )
        return {'session_id': self.tsid, 'message_id': message_id}

    def react_dm(self, text, value='sad', reasons=None, comment='', nonce=None):
        """Post an assistant DM, react to it and project the reaction; return (msg id, source)."""
        message_id = self.chats.append_message(self.dsid, 'assistant', text)
        logged = self.chats.set_dm_reaction(
            self.dsid,
            message_id,
            value=value,
            reasons=reasons or [],
            comment=comment,
            nonce=nonce or f'n{message_id}',
            agent_key=self.key,
        )
        self.projector.project('dm', logged['log_id'])
        return message_id, f'rx:dm:{logged["log_id"]}'

    def post_team(self, text):
        return self.chats.append_team_message(
            self.tsid, 'assistant', text, author_kind='agent', author_ref=self.key
        )[0]

    def pending(self, ctx=None):
        rows = self.wake.reasons(agent_key=self.key, status='pending', code='reaction_review')
        return [row for row in rows if ctx is None or row['context_ref'] == ctx]

    def first_source(self, reason):
        return self.wake.sources(reason['id'])[0]['source_ref']

    def dm_status(self, message_id):
        return self.chats.dm_reaction_of(self.dsid, message_id)

    def team_status(self, message_id):
        return self.teams.reaction_of(self.tsid, message_id)

    def ledger_rows(self, **filters):
        return ALG.CallLedger(self.goals).rows(**filters)

    def serve(self, reason):
        return asyncio.run(self.host.serve_reaction_review(reason))


def review_reply(outcome, consumed, message='', lesson=None, reason='lý do'):
    """The JSON a review turn is expected to return."""
    reply = {'outcome': outcome, 'message': message, 'consumed': consumed, 'reason': reason}
    if lesson is not None:
        reply['lesson'] = lesson
    return json.dumps(reply, ensure_ascii=False)


def section_keep_lesson_ask_back():
    world = ReviewWorld()

    # keep
    msg_id, source = world.react_dm('Báo cáo tuần', value='haha')
    reason = world.pending()[0]
    world.engine.reply = review_reply('keep', [source], reason='Chủ chỉ vui, không cần đổi')
    result = world.serve(reason)
    check(
        'keep: lượt chạy, lý do served',
        result.get('outcome') == 'served' and world.wake.get(reason['id'])['status'] == 'served',
        result,
    )
    check('keep: không gửi gì, không qua phán xử', world.sent == [] and world.judge.calls == [])
    status = world.dm_status(msg_id)
    check(
        "keep: trạng thái 'Không cần đổi' kèm lý do ngắn",
        status['status'] == 'no_change' and 'không cần đổi' in status['status_reason'].lower(),
        status,
    )
    first_request = world.engine.requests[0]
    seat = first_request['ledger_seen']
    expected_seat = {
        'purpose': 'reaction_review',
        'status': 'running',
        'obligation': 0,
        'counted': 1,
    }
    check(
        'sổ lượt giữ chỗ TRƯỚC engine: purpose reaction_review, obligation 0, counted 1, đã qua mốc engine',
        seat == [expected_seat],
        seat,
    )
    settled = world.ledger_rows(reason_ref=f'wr:{reason["id"]}')
    check(
        'sổ lượt chốt ok kèm token',
        len(settled) == 1 and settled[0]['status'] == 'ok' and settled[0]['tokens_out'] == 7,
        settled,
    )
    prompt = first_request['prompt']
    prompt_ok = all(part in prompt for part in ('Báo cáo tuần', source, 'haha'))
    check(
        'lời nhắc có tin bị phản hồi, mã nguồn, cảm xúc; system có luật xem xét',
        prompt_ok and 'LƯỢT XEM XÉT PHẢN HỒI' in first_request['system'],
        prompt,
    )
    decisions = AP.events(world.goals, world.key, kinds=('reaction_review',))
    check(
        'quyết định ghi vào agent_pulse_events kèm mã nguồn',
        decisions
        and decisions[0]['reason'] == 'keep'
        and decisions[0]['payload']['consumed'] == [source]
        and decisions[0]['payload']['reason_id'] == reason['id'],
        decisions,
    )
    check(
        'đẩy gói WS chat_reaction cho trạng thái',
        any(event.get('type') == 'chat_reaction' for event in world.events),
    )

    # lesson in a DM: stored under the DM scope and loaded by the next DM prompt only
    msg_id, source = world.react_dm('Bản tin dài', value='sad', reasons=['too_long'])
    lesson = {'text': 'Bản tin cho chủ giữ dưới năm dòng.', 'kind': 'presentation'}
    world.engine.reply = review_reply('lesson', [source], lesson=lesson)
    world.serve(world.pending()[0])
    stored = ALS.lessons(world.goals, world.key, scope=world.dm_ctx)
    check(
        'lesson: bài học phạm vi dm:<agent_key>, nguồn review, dẫn mã reaction',
        len(stored) == 1
        and stored[0]['source'] == 'review'
        and source in stored[0]['source_refs']
        and stored[0]['kind'] == 'presentation',
        stored,
    )
    check("lesson: 'Đã điều chỉnh'", world.dm_status(msg_id)['status'] == 'adjusted')
    check('lesson: không gửi tin', world.sent == [])
    block = ALS.prompt_block(world.goals, world.key, world.dm_ctx)
    check(
        'lượt chat riêng kế tiếp nạp bài học kèm mã nguồn',
        'Bản tin cho chủ giữ dưới năm dòng.' in block and source in block,
        block,
    )
    team_lines = world.learning.lesson_lines(world.tid, world.key)
    check(
        'lượt nhóm KHÔNG nạp bài học chat riêng',
        not any('năm dòng' in line for line in team_lines),
    )

    # ask_back: the judge says speak, so a NEW message goes out
    msg_id, source = world.react_dm('Kế hoạch quý', value='wow', comment='ý em là quý mấy?')
    reason = world.pending()[0]
    world.engine.reply = review_reply(
        'ask_back', [source], message='Anh muốn kế hoạch cho quý 3 hay quý 4 ạ?'
    )
    count_before = len(world.chats.get_messages(world.dsid))
    result = world.serve(reason)
    judged = world.judge.calls
    check(
        'ask_back: qua bộ phán xử của agent với đúng ngữ cảnh và nguồn',
        len(judged) == 1
        and judged[0]['context_ref'] == world.dm_ctx
        and judged[0]['source_event'] == f'wr:{reason["id"]}'
        and judged[0]['origin'] == 'reaction_review',
        judged,
    )
    check(
        'ask_back: gửi MỘT tin mới (không sửa đè tin cũ), trả lời tin bị phản hồi',
        len(world.sent) == 1
        and world.sent[0][3]['reply_to'] == msg_id
        and len(world.chats.get_messages(world.dsid)) == count_before + 1
        and world.chats.message_row(world.dsid, msg_id)['content'] == 'Kế hoạch quý',
    )
    check(
        "ask_back gửi thật: 'Đã điều chỉnh'",
        world.dm_status(msg_id)['status'] == 'adjusted'
        and result.get('message_id') is not None
        and result.get('decision_id') == 901,
        result,
    )


def section_judge_and_send():
    # revise while the judge picks silence
    silent = ReviewWorld(verdict='silent')
    msg_id, source = silent.react_dm('Số liệu tháng', value='angry', reasons=['wrong_facts'])
    silent.engine.reply = review_reply(
        'revise', [source], message='Bản sửa: doanh thu tháng là 120 triệu.'
    )
    silent.serve(silent.pending()[0])
    status = silent.dm_status(msg_id)
    check(
        "revise + phán xử im: không gửi, 'Không cần đổi' kèm 'phán xử chọn im'",
        silent.sent == [] and status['status'] == 'no_change' and 'im' in status['status_reason'],
        status,
    )

    # the judge says wait; later the wait is released and the message may go out
    waiting = ReviewWorld(verdict='wait')
    msg_id, source = waiting.react_dm('Lịch họp', value='sad', comment='sai giờ')
    waiting.engine.reply = review_reply('revise', [source], message='Bản sửa: họp lúc 9 giờ.')
    waiting.serve(waiting.pending()[0])
    status = waiting.dm_status(msg_id)
    check(
        "phán xử chờ: chưa gửi, 'Không cần đổi' kèm lý do chờ",
        waiting.sent == [] and status['status'] == 'no_change' and 'chờ' in status['status_reason'],
        status,
    )
    held_payload = waiting.judge.calls[0]['payload']
    asyncio.run(waiting.host.on_judge_send({'decision_id': 5}, {'origin': 'other'}, 'send'))
    check('bộ gửi bỏ qua tin không do lượt xem xét tạo', waiting.sent == [])
    asyncio.run(waiting.host.on_judge_send({'decision_id': 5}, held_payload, 'send'))
    check(
        "gỡ chờ rồi được nói: gửi tin mới, trạng thái 'Đã điều chỉnh'",
        len(waiting.sent) == 1
        and waiting.sent[0][2] == 'Bản sửa: họp lúc 9 giờ.'
        and waiting.dm_status(msg_id)['status'] == 'adjusted',
    )

    # the judge says speak but delivery fails
    broken = ReviewWorld(send_ok=False)
    msg_id, source = broken.react_dm('Tóm tắt', value='sad', reasons=['missing'])
    broken.engine.reply = review_reply('revise', [source], message='Bổ sung: ...')
    broken.serve(broken.pending()[0])
    status = broken.dm_status(msg_id)
    check(
        "phán xử nói nhưng gửi không được: 'Không cần đổi' (không báo đã điều chỉnh)",
        status['status'] == 'no_change' and 'gửi' in status['status_reason'],
        status,
    )


def section_malformed_replies():
    world = ReviewWorld()
    msg_id, source = world.react_dm('Bài viết', value='sad')
    extra_key = {'outcome': 'keep', 'message': '', 'consumed': [source], 'reason': '', 'extra': 1}
    # Each malformed reply paired with the error code the host must report for it.
    cases = [
        ('không có json nào', 'no_json'),
        (review_reply('keep', []), 'bad_consumed'),
        (review_reply('keep', ['rx:dm:99999']), 'consumed_not_subset'),
        (json.dumps(extra_key), 'unknown_keys'),
        (review_reply('lesson', [source]), 'bad_lesson'),
        (review_reply('ask_back', [source], message=''), 'empty_message'),
        (review_reply('maybe', [source]), 'bad_outcome'),
        (review_reply('lesson', [source], lesson={'text': 'x', 'kind': 'speak'}), 'bad_lesson'),
    ]
    reported = []
    for reply, _ in cases:
        reason_id = world.pending()[0]['id']
        # Every case reuses the same reason, so reset its attempt counter to stay below `failed`.
        with world.goals._Tx(world.goals) as conn:
            conn.execute('UPDATE agent_wake_reasons SET attempt=0 WHERE id=?', (reason_id,))
        world.engine.reply = reply
        reported.append(world.serve({'id': reason_id}).get('error'))
    check('mọi khuôn sai bị bắt đúng mã', reported == [code for _, code in cases], reported)

    still_pending = world.pending()
    check(
        'sai khuôn: lý do về pending (cùng lý do), nguồn chưa tiêu thụ',
        len(still_pending) == 1
        and world.wake.sources(still_pending[0]['id'], live_only=True)[0]['source_ref'] == source,
    )
    ledger = world.ledger_rows()
    check(
        'sai khuôn: lượt sổ chốt `error` (đã tới model nên vẫn tính)',
        ledger and all(row['status'] == 'error' for row in ledger),
    )
    check(
        "sai khuôn: không gửi, không bài học, trạng thái về 'Chờ xem xét'",
        world.sent == []
        and ALS.lessons(world.goals, world.key) == []
        and world.dm_status(msg_id)['status'] == 'pending_review',
    )
    for _ in range(3):
        waiting = world.pending()
        if not waiting:
            break
        world.engine.reply = 'sai'
        world.serve({'id': waiting[0]['id']})
    check(
        'sai khuôn quá 3 lần: lý do `failed` (chủ bấm thử lại)',
        any(row['status'] == 'failed' for row in world.wake.reasons(agent_key=world.key)),
    )


def section_partial_consumption():
    world = ReviewWorld()
    msg_a, source_a = world.react_dm('Tin A', value='sad')
    msg_b, source_b = world.react_dm('Tin B', value='angry', reasons=['off_topic'])
    first = world.pending()[0]
    late = []

    def react_mid_turn(req):
        if not late:
            late.append(world.react_dm('Tin C', value='sad', comment='tới giữa lượt'))

    world.engine.on_call = react_mid_turn
    world.engine.reply = review_reply('keep', [source_a])
    world.serve(first)
    world.engine.on_call = None
    late_source = late[0][1]

    follow_up = world.pending()
    live_sources = (
        sorted(s['source_ref'] for s in world.wake.sources(follow_up[0]['id'], live_only=True))
        if follow_up
        else []
    )
    check(
        'consumed ⊆ nguồn: nguồn chưa tiêu thụ (B) và nguồn đến giữa lượt (C) sang MỘT lý do chờ mới',
        len(follow_up) == 1
        and follow_up[0]['id'] != first['id']
        and live_sources == sorted([source_b, late_source]),
        [follow_up, world.wake.sources(follow_up[0]['id'])],
    )
    check(
        "nguồn đã tiêu thụ 'Không cần đổi', nguồn chưa tiêu thụ 'Chờ xem xét'",
        world.dm_status(msg_a)['status'] == 'no_change'
        and world.dm_status(msg_b)['status'] == 'pending_review',
    )
    check(
        'lượt đầu không thấy nguồn đến giữa lượt',
        late_source not in world.engine.requests[0]['prompt'],
    )

    def consume_what_was_shown(req):
        shown = [src for src in (source_b, late_source) if src in req['prompt']]
        return review_reply('keep', sorted(shown))

    world.engine.reply = consume_what_was_shown
    world.serve(follow_up[0])
    prompts = [req['prompt'] for req in world.engine.requests]
    check(
        'lượt sau xem nguồn đến giữa lượt ĐÚNG một lần rồi hết lý do chờ',
        late_source in prompts[1]
        and world.pending() == []
        and sum(late_source in prompt for prompt in prompts) == 1,
    )


def section_busy_quota_engine():
    busy = ReviewWorld()
    busy.react_dm('Tin', value='sad')
    reason_id = busy.pending()[0]['id']
    busy.busy.add(busy.key)
    result = busy.serve({'id': reason_id})
    busy.busy.clear()
    reason = busy.wake.get(reason_id)
    check(
        'bận: không nhận, lý do pending, attempt không tăng, không sổ lượt',
        result['outcome'] == 'busy'
        and reason['status'] == 'pending'
        and reason['attempt'] == 0
        and busy.ledger_rows() == [],
    )

    def daily_cap_hit(key, purpose, at=None, reason_ref=None):
        return False, 'agent_daily_calls'

    capped = ReviewWorld(budget=daily_cap_hit)
    msg_id, _ = capped.react_dm('Tin', value='sad')
    reason_id = capped.pending()[0]['id']
    result = capped.serve({'id': reason_id})
    status = capped.dm_status(msg_id)
    check(
        "hết hạn mức: lý do pending, 'Chờ hạn mức', không sổ lượt, không engine",
        result['outcome'] == 'quota'
        and capped.wake.get(reason_id)['status'] == 'pending'
        and status['status'] == 'waiting_quota'
        and capped.ledger_rows() == []
        and capped.engine.requests == [],
        status,
    )
    check('hết hạn mức: ghi sự kiện quota', AP.events(capped.goals, capped.key, kinds=('quota',)))

    # The real agent_budget gate, with the cap set to zero and then lifted.
    real_budget = ReviewWorld(budget=None)
    AB.set_cap(real_budget.goals, real_budget.key, 0)
    msg_id, source = real_budget.react_dm('Tin', value='sad')
    result = real_budget.serve(real_budget.pending()[0])
    check(
        "hạn mức thật (trần 0): 'Chờ hạn mức'",
        result['outcome'] == 'quota' and real_budget.dm_status(msg_id)['status'] == 'waiting_quota',
        result,
    )
    AB.set_cap(real_budget.goals, real_budget.key, None)
    real_budget.engine.reply = review_reply('keep', [source])
    result = real_budget.serve(real_budget.pending()[0])
    check('chủ chọn Không giới hạn: lượt chạy', result.get('outcome') == 'served', result)

    no_engine = ReviewWorld()
    no_engine.react_dm('Tin', value='sad')
    reason_id = no_engine.pending()[0]['id']

    def engine_unavailable(key, ctx, purpose):
        raise RuntimeError('engine chưa sẵn sàng')

    no_engine.host.deps.engine_for = engine_unavailable
    result = no_engine.serve({'id': reason_id})
    reason = no_engine.wake.get(reason_id)
    check(
        'engine không dựng được (trước mốc): hoàn lượt, lý do pending, attempt không tăng',
        result['outcome'] == 'engine_error'
        and reason['status'] == 'pending'
        and reason['attempt'] == 0
        and no_engine.ledger_rows()[0]['status'] == 'refunded',
        [result, reason],
    )


def section_team_context():
    world = ReviewWorld()
    plan_id = world.post_team('Kế hoạch nhóm')
    world.runner.react(world.tid, plan_id, 'sad', reasons=['unclear'], nonce='t1')
    team_reasons = world.pending(world.team_ctx)
    check('reaction nhóm tạo lý do reaction_review ngữ cảnh team:<id>', len(team_reasons) == 1)
    source = world.first_source(team_reasons[0])
    lesson = {'text': 'Trong nhóm này, nêu rõ ai làm gì.', 'kind': 'method'}
    world.engine.reply = review_reply('lesson', [source], lesson=lesson)
    world.serve(team_reasons[0])
    scopes = [row['scope'] for row in ALS.lessons(world.goals, world.key)]
    check('nhóm: bài học phạm vi team:<id>', scopes == [world.team_ctx])
    check(
        "nhóm: trạng thái reaction nhóm 'Đã điều chỉnh'",
        world.team_status(plan_id)['status'] == 'adjusted',
    )
    check(
        'nhóm: gói WS team_message',
        any(event.get('type') == 'team_message' for event in world.events),
    )

    submitted = world.runner.submit(
        world.tid, 'Mọi người tiếp nhé', mentions=[world.key], client_msg_id='c1'
    )
    asyncio.run(world.runner.run_replies(submitted))
    last_prompt = world.team_requests[-1]['prompt'] if world.team_requests else ''
    check(
        'lượt nhóm kế tiếp nạp bài học kèm mã nguồn',
        world.team_requests
        and 'Trong nhóm này, nêu rõ ai làm gì.' in last_prompt
        and source in last_prompt,
        last_prompt[-1500:],
    )
    check(
        'chat riêng KHÔNG nạp bài học nhóm',
        'ai làm gì' not in ALS.prompt_block(world.goals, world.key, world.dm_ctx),
    )

    draft_id = world.post_team('Bản nháp')
    world.runner.react(world.tid, draft_id, 'wow', comment='là bản nào?', nonce='t2')
    team_reasons = world.pending(world.team_ctx)
    source = world.first_source(team_reasons[0])
    world.engine.reply = review_reply('ask_back', [source], message='Anh hỏi bản nháp số mấy ạ?')
    world.serve(team_reasons[0])
    _, sent_ctx, _, sent_meta = world.sent[-1]
    check(
        'nhóm: ask_back qua phán xử ngữ cảnh nhóm rồi gửi tin mới trả lời tin bị phản hồi',
        world.judge.calls[-1]['context_ref'] == world.team_ctx
        and sent_ctx == world.team_ctx
        and sent_meta['reply_to'] == draft_id
        and world.team_status(draft_id)['status'] == 'adjusted',
    )


def section_resonance_off():
    world = ReviewWorld()
    world.goals.agent_set_enabled(world.owner, 'viet', False)
    msg_id, _ = world.react_dm('Tin', value='sad')
    check(
        'Cộng hưởng tắt: không lý do reaction_review nào',
        world.pending() == [] and world.dm_status(msg_id)['status'] == 'stored_only',
    )


def section_stale_claim():
    # A worker that died mid turn leaves the reason `claimed`; recovery must not leave it stuck.
    world = ReviewWorld()
    msg_id, source = world.react_dm('Tin bị kẹt', value='sad')
    reason_id = world.pending()[0]['id']
    claim = world.wake.claim(reason_id, purpose='reaction_review', obligation=False)
    world.wake.ledger.mark_engine(claim['call_id'])
    check(
        'giả tiến trình chết: lý do claimed, dòng sổ running',
        world.wake.get(reason_id)['status'] == 'claimed',
    )
    check('chưa quá một lượt: không gỡ', world.host.recover_stale_claims() == [])
    released = world.host.recover_stale_claims(now=time.time() + AR.REVIEW_TIMEOUT_S + 120)
    reason = world.wake.get(reason_id)
    call_row = ALG.CallLedger(world.goals).get(claim['call_id'])
    check(
        "quá một lượt: lý do về pending (attempt giữ), dòng sổ interrupted (vẫn tính), reaction 'Chờ xem xét'",
        released == [reason_id]
        and reason['status'] == 'pending'
        and reason['attempt'] == 1
        and call_row['status'] == 'interrupted'
        and world.dm_status(msg_id)['status'] == 'pending_review',
        [released, reason, call_row],
    )
    world.engine.reply = review_reply('keep', [source])
    check(
        'sau khi gỡ: lượt sau phục vụ bình thường',
        world.serve({'id': reason_id})['outcome'] == 'served',
    )


def section_pulse_dispatch():
    world = ReviewWorld()
    msg_id, source = world.react_dm('Tin qua nhịp', value='sad')
    world.engine.reply = review_reply('keep', [source])
    AR.wire(world.host)
    check(
        'đăng ký vào sổ của P: bộ xử lý reaction_review, mục lessons, hàm quay lại',
        AR.register_with_pulse()
        and 'reaction_review' in PH._REASON_HANDLERS
        and 'lessons' in PH.view_parts(),
    )
    pulse = PH.PulseHost(
        PH.PulseHostDeps(
            store=lambda: world.goals,
            agents=lambda: [{'agent_key': world.key, 'brain_id': ''}],
            contexts=lambda k: [f'dm:{k}'],
            spawn=asyncio.ensure_future,
        ),
        budget=lambda k, p, at=None: (True, ''),
    )

    async def one_beat():
        await pulse.tick()
        await pulse.wait_idle()

    asyncio.run(one_beat())
    check(
        "nhịp P spawn lượt xem xét cho lý do pending: served, 'Không cần đổi'",
        world.pending() == []
        and world.dm_status(msg_id)['status'] == 'no_change'
        and len(world.engine.requests) == 1,
    )
    parts = PH.view(world.goals, world.key)['parts']
    check(
        'khung nhịp có mục lessons (sổ đăng ký của P)',
        parts.get('lessons', {}).get('name') == 'lessons',
        parts,
    )


def main():
    section_keep_lesson_ask_back()
    section_judge_and_send()
    section_malformed_replies()
    section_partial_consumption()
    section_busy_quota_engine()
    section_team_context()
    section_resonance_off()
    section_stale_claim()
    section_pulse_dispatch()
    verdict = 'ĐỎ' if failed_labels else 'XANH'
    print(f'\n{verdict}: {len(failed_labels)} lỗi')
    sys.exit(1 if failed_labels else 0)


if __name__ == '__main__':
    main()
