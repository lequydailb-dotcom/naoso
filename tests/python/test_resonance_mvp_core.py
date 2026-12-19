"""Resonance M2: phân luồng bốn nhánh, tự hình thành mục tiêu, kho SQLite có revision.

    python tests/run.py resonance_mvp_core -v

Không gọi model thật: đường framer dùng engine giả. Việc tạo hay nối mục tiêu do bộ não tự quyết bằng tool `naota_goal`
ngay trong lượt chat; route_request chỉ ĐỌC những gì lượt đó đã thật sự làm (sự kiện trong kho mục tiêu, việc Kanban đã
giao), không gọi thêm model, không dò từ khoá.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-m2-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def raises(exc, fn):
    """Đúng khi `fn()` ném `exc`; ném loại khác thì in ra để dễ dò rồi trả False."""
    try:
        fn()
    except exc:
        return True
    except Exception as other:  # noqa: BLE001
        print(f'     (ném sai loại: {type(other).__name__}: {other})')
        return False
    return False


def temp_brain(prefix):
    return str(Path(tempfile.mkdtemp(prefix=prefix)).resolve())


BRAIN = temp_brain('brain-a-')
OTHER = temp_brain('brain-b-')
OWNER = RS.Principal(kind='owner', id='owner', brain_id=BRAIN)
NAOTA = RS.Principal(kind='agent', id='naota', brain_id=BRAIN)
STRANGER = RS.Principal(kind='owner', id='owner', brain_id=OTHER)

USER_TEXT = (
    'Mỗi sáng gom giúp anh các việc đang dở thành một ghi chú trong Dashboard, '
    'làm tới hết tuần này rồi báo anh.'
)
KEEP_OLD_NOTES = 'không xoá ghi chú cũ'


def proposal(**overrides):
    """Đề xuất mục tiêu mẫu, đủ SMART; `overrides` thay từng trường."""
    base = {
        'understanding': 'Một ghi chú tổng hợp việc đang dở, cập nhật mỗi sáng',
        'criteria': [
            {
                'description': 'Ghi chú tổng hợp tồn tại và có danh sách việc',
                'evaluator': 'artifact_contract',
                'params': {'path': '00 - Dashboard/viec-dang-do.md', 'min_chars': 50},
            },
            {
                'description': 'Anh xác nhận ghi chú dùng được',
                'evaluator': 'human_confirmation',
                'params': {},
            },
        ],
        'relevant_quote': 'gom giúp anh các việc đang dở thành một ghi chú',
        'horizon': {
            'kind': 'deadline',
            'at_iso': '2026-10-11T23:00:00+07:00',
            'from_user': True,
            'quote': 'hết tuần này',
        },
        'stage': 'delivery',
        'mode': 'maintain',
        'assumptions': ['Dashboard là thư mục 00 - Dashboard'],
        'constraints': [],
        'targets': [],
        'open_questions': [],
    }
    return {**base, **overrides}


def validated(**overrides):
    return R.validate_proposal(proposal(**overrides), USER_TEXT)


def rejected(**overrides):
    return raises(R.GoalRejected, lambda: validated(**overrides))


store = RS.GoalStore(Path(_STATE) / 'resonance.sqlite3')


# ───────────────────────────── luật SMART của host ─────────────────────────────
def check_smart_rules():
    # test_ambiguous_goal_smart
    frame = validated()
    check(
        'SMART: đề xuất đủ M và T được nhận',
        frame['stage'] == 'delivery' and len(frame['criteria']) == 2,
    )
    check('SMART: tiêu chí có id ổn định', [c['id'] for c in frame['criteria']] == ['c1', 'c2'])
    check(
        'test_ambiguous_goal_smart: chưa rõ kết quả (thiếu S) thì về stage discovery',
        validated(understanding='', stage='delivery')['stage'] == 'discovery',
    )
    check('SMART: thiếu M (không tiêu chí kiểm được) bị từ chối', rejected(criteria=[]))
    mixed = [
        {'description': 'chấm bằng model', 'evaluator': 'rubric', 'params': {}},
        {'description': 'anh xác nhận', 'evaluator': 'human_confirmation', 'params': {}},
    ]
    kept = [c['evaluator'] for c in validated(criteria=mixed)['criteria']]
    check('SMART: evaluator lạ bị loại, còn lại vẫn giữ', kept == ['human_confirmation'])
    check('SMART: thiếu T bị từ chối', rejected(horizon={}))

    # R: câu căn cứ phải nằm trong lời người dùng (chặn mục tiêu do agent tự nghĩ ra).
    check(
        'test_proposed_plan_does_not_schedule: câu căn cứ không có trong lời người dùng thì từ chối',
        rejected(relevant_quote='em đề xuất tuần sau mình dọn wiki'),
    )
    loose_quote = validated(relevant_quote='  GOM giúp anh   các việc đang dở ')
    check('R: so khớp bỏ qua hoa thường và khoảng trắng thừa', loose_quote['stage'] == 'delivery')


def check_no_invented_targets():
    # test_no_invented_target_or_deadline
    horizon = validated()['horizon']
    check(
        'hạn người dùng nêu (có trích dẫn) được giữ là deadline',
        horizon['kind'] == 'deadline' and horizon['from_user'] is True,
    )
    unquoted_deadline = {
        'kind': 'deadline',
        'at_iso': '2026-10-20T09:00:00+07:00',
        'from_user': True,
        'quote': 'trước thứ Hai tuần sau',
    }
    horizon = validated(horizon=unquoted_deadline)['horizon']
    check(
        'test_no_invented_target_or_deadline: hạn không trích được từ lời người dùng thành mốc xem lại',
        horizon['kind'] == 'review' and horizon['from_user'] is False,
    )
    frame = validated(targets=[{'text': 'giảm 30% việc tồn', 'quote': 'giảm 30%'}])
    check(
        'chỉ tiêu không có căn cứ trong lời người dùng không thành chỉ tiêu',
        frame['targets'] == [] and any('giảm 30% việc tồn' in a for a in frame['assumptions']),
    )
    frame = validated(targets=[{'text': 'hết tuần này', 'quote': 'hết tuần này'}])
    check('chỉ tiêu có căn cứ thì giữ', [t['text'] for t in frame['targets']] == ['hết tuần này'])


def check_user_unsure():
    # test_user_unsure_discovers
    frame = R.validate_proposal(
        proposal(understanding='', open_questions=['Anh muốn gom từ những nguồn nào?']),
        USER_TEXT,
        user_unsure=True,
    )
    check(
        'test_user_unsure_discovers: người dùng chưa rõ thì vẫn lập mục tiêu khám phá',
        frame['stage'] == 'discovery',
    )
    check(
        'test_user_unsure_discovers: không hỏi lại câu người dùng đã nói chưa biết',
        frame['open_questions'] == [],
    )
    check(
        'test_user_unsure_discovers: ghi lại giả định thay cho câu hỏi',
        any('chưa rõ' in a for a in frame['assumptions']),
    )


check_smart_rules()
check_no_invented_targets()
check_user_unsure()


# ───────────────────────────── kho mục tiêu ─────────────────────────────
def create_first_goal():
    intent = store.add_intent(
        OWNER, session_id='s1', message_id=11, text=USER_TEXT, constraints=(KEEP_OLD_NOTES,)
    )
    check(
        'intent giữ nguyên lời người dùng',
        intent['text'] == USER_TEXT and intent['constraints'] == [KEEP_OLD_NOTES],
    )
    frame = validated(constraints=[KEEP_OLD_NOTES])
    goal, created = store.create(
        NAOTA,
        intent['id'],
        frame,
        idempotency_key='msg:s1:11',
        session_id='s1',
        output_root=str(Path(BRAIN) / 'Naota' / 'resonance' / 'x'),
        budget_calls=6,
    )
    check(
        'tạo mục tiêu: revision 1, active, không cần duyệt',
        created and goal.revision == 1 and goal.status == 'active',
    )
    check(
        'tạo mục tiêu: GoalRecord mang khung SMART',
        goal.understanding.startswith('Một ghi chú')
        and len(goal.criteria) == 2
        and goal.horizon['kind'] == 'deadline',
    )

    # test_persistent_request_creates_once
    again, created_again = store.create(
        NAOTA,
        intent['id'],
        frame,
        idempotency_key='msg:s1:11',
        session_id='s1',
        output_root='khac',
        budget_calls=99,
    )
    check(
        'test_persistent_request_creates_once: cùng tin nhắn không tạo mục tiêu thứ hai',
        not created_again and again.id == goal.id and again.budget_calls == 6,
    )
    kinds = [event['kind'] for event in store.events(OWNER, goal.id)]
    check(
        'test_persistent_request_creates_once: chỉ một sự kiện created', kinds.count('created') == 1
    )
    return intent, frame, goal


def check_other_brain(goal, frame):
    check('brain khác không đọc được mục tiêu', store.get(STRANGER, goal.id) is None)
    check(
        'brain khác không sửa được mục tiêu',
        raises(RS.ScopeError, lambda: store.revise(STRANGER, goal.id, 1, frame, reason='x')),
    )
    check('brain khác không liệt kê được', store.list_open(STRANGER) == [])
    check(
        'liệt kê mục tiêu mở theo phiên',
        [x.id for x in store.list_open(OWNER, session_id='s1')] == [goal.id],
    )


def check_revise(goal, intent):
    """revise theo expected_revision, giữ quyền, ngân sách, pause và ràng buộc."""
    store.set_paused(OWNER, goal.id, True)
    store.add_calls_used(OWNER, goal.id, 2)
    frame2 = validated(
        understanding='Ghi chú tổng hợp có cả lịch tuần', constraints=[KEEP_OLD_NOTES]
    )
    revised = store.revise(
        NAOTA, goal.id, 1, frame2, reason='anh nói thêm lịch tuần', intent_id=intent['id']
    )
    check(
        'revise: lên revision 2 với cách hiểu mới',
        revised.revision == 2 and 'lịch tuần' in revised.understanding,
    )
    check(
        'revise: giữ pause, ngân sách, số lượt đã dùng',
        revised.paused is True and revised.budget_calls == 6 and revised.calls_used == 2,
    )
    check(
        'revise: revision cũ còn nguyên',
        store.get_revision(OWNER, goal.id, 1)['understanding'].startswith('Một ghi chú'),
    )
    check(
        'revise: expected_revision cũ thì xung đột, không đổi gì',
        raises(RS.ConflictError, lambda: store.revise(NAOTA, goal.id, 1, frame2, reason='x'))
        and store.get(OWNER, goal.id).revision == 2,
    )
    check(
        'revise: agent không được bỏ ràng buộc người dùng đã nêu',
        raises(
            R.GoalRejected,
            lambda: store.revise(NAOTA, goal.id, 2, validated(), reason='bỏ ràng buộc'),
        ),
    )
    check(
        'revise: sự kiện reframe ghi diff',
        any(
            event['kind'] == 'reframe' and 'understanding' in event['payload'].get('diff', {})
            for event in store.events(OWNER, goal.id)
        ),
    )


def check_events_and_outbox(goal, frame):
    first = store.append_event(OWNER, goal.id, 'note', {'x': 1}, idempotency_key='k1')
    second = store.append_event(OWNER, goal.id, 'note', {'x': 1}, idempotency_key='k1')
    check('sự kiện cùng khoá chỉ ghi một lần', first == second)

    # outbox được ghi cùng giao dịch với lúc tạo và lúc sửa
    kinds = [o['kind'] for o in store.outbox_pending() if o['goal_id'] == goal.id]
    check('outbox có goal.created và goal.revised', kinds == ['goal.created', 'goal.revised'])

    # giao dịch lỗi giữa chừng không để lại mục tiêu nửa vời
    open_before = len(store.list_open(OWNER))
    check(
        'tạo với intent không tồn tại bị từ chối',
        raises(
            RS.ScopeError,
            lambda: store.create(
                NAOTA,
                'in_khong_co',
                frame,
                idempotency_key='msg:s1:99',
                session_id='s1',
                output_root='x',
            ),
        ),
    )
    check('không để lại mục tiêu nửa vời', len(store.list_open(OWNER)) == open_before)


INTENT, FRAME, GOAL = create_first_goal()
check_other_brain(GOAL, FRAME)
check_revise(GOAL, INTENT)
check_events_and_outbox(GOAL, FRAME)


# ───────────────────────────── route_request ─────────────────────────────
def turn(goal_events=(), tasks=0, reminders=0, **extra):
    return {
        'goal_events': list(goal_events),
        'tasks_created': tasks,
        'reminders_created': reminders,
        **extra,
    }


def goal_event(kind, message_ref):
    return {'goal_id': GOAL.id, 'kind': kind, 'message_ref': message_ref}


def check_route_request():
    # test_chat_does_not_create_goal
    decision = R.route_request('msg:s1:50', turn(open_goal_ids=[GOAL.id]))
    check(
        'test_chat_does_not_create_goal: lượt không gọi tool mục tiêu là answer_now',
        decision.kind == 'answer_now',
    )
    check(
        'test_chat_does_not_create_goal: có mục tiêu mở cũng KHÔNG tự nối vào',
        decision.goal_id is None,
    )

    # test_inline_job_stays_inline
    decision = R.route_request('msg:s1:51', turn(files_written=2))
    check(
        'test_inline_job_stays_inline: làm xong trong lượt (có ghi file) vẫn là answer_now',
        decision.kind == 'answer_now' and decision.reason == 'inline',
    )

    check(
        'giao một việc Kanban là task_now',
        R.route_request('msg:s1:52', turn(tasks=1)).kind == 'task_now',
    )
    decision = R.route_request('msg:s1:53', turn(reminders=1))
    check(
        'hẹn giờ đơn giản đi đường reminder, là task_now',
        decision.kind == 'task_now' and decision.reason == 'reminder',
    )

    created_ref = 'msg:s1:11'
    decision = R.route_request(created_ref, {'goal_events': [goal_event('created', created_ref)]})
    check(
        'lượt tạo mục tiêu là create_goal',
        decision.kind == 'create_goal' and decision.goal_id == GOAL.id,
    )
    reframe = {'goal_events': [goal_event('reframe', 'msg:s1:60')]}
    decision = R.route_request('msg:s1:60', reframe)
    check(
        'test_followup_reuses_goal: lượt sửa mục tiêu đang mở là continue_goal',
        decision.kind == 'continue_goal' and decision.goal_id == GOAL.id,
    )
    check(
        'sự kiện của tin khác không được tính cho tin này',
        R.route_request('msg:s1:61', reframe).kind == 'answer_now',
    )


check_route_request()


# ───────────────────────────── form_goal ─────────────────────────────
class FakeEngine:
    """Engine giả: phát lần lượt `events`, đếm số lần gọi và nhớ prompt cuối."""

    def __init__(self, events, available=True):
        self.events = events
        self.available = available
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return self.available

    async def query(self, prompt):
        self.queries += 1
        self.last_prompt = prompt
        for event in self.events:
            yield event


def deps_with(engine, calls=3, info=None):
    return R.GoalDeps(
        engine_factory=lambda s, t: (engine, dict(info or {'provider': 'fake'})),
        budget=R.CallBudget(calls),
        store=store,
    )


def ctx(msg_id, text, **extra):
    return {
        'principal': NAOTA,
        'brain_root': BRAIN,
        'session_id': 's2',
        'message_id': msg_id,
        'user_text': text,
        'constraints': [],
        'budget_calls': 4,
        **extra,
    }


def form(ref, context, deps):
    return asyncio.run(R.form_goal(ref, context, deps))


def check_form_goal():
    # Đề xuất đến từ chính bộ não (tool naota_goal): KHÔNG gọi thêm model.
    idle = FakeEngine([])
    idle_deps = deps_with(idle)
    from_brain = form('msg:s2:1', ctx(1, USER_TEXT, proposal=proposal()), idle_deps)
    check(
        'form_goal với đề xuất của bộ não: tạo mục tiêu',
        from_brain.revision == 1 and from_brain.status == 'active',
    )
    check(
        'form_goal với đề xuất: không gọi model, không tốn lượt',
        idle.queries == 0 and idle_deps.budget.used == 0,
    )
    check(
        'form_goal: vùng đầu ra nằm trong brain, theo id mục tiêu',
        Path(from_brain.output_root).resolve().is_relative_to(Path(BRAIN))
        and from_brain.id in from_brain.output_root,
    )
    repeat = form('msg:s2:1', ctx(1, USER_TEXT, proposal=proposal()), idle_deps)
    check('form_goal cùng tin nhắn hai lần: một mục tiêu', repeat.id == from_brain.id)

    # Không có đề xuất: framer gọi engine một lượt chỉ chữ.
    fenced = '```json\n' + json.dumps(proposal(), ensure_ascii=False) + '\n```'
    framer = FakeEngine([{'type': 'final', 'content': fenced, 'tokens_in': 300, 'tokens_out': 120}])
    framer_deps = deps_with(framer)
    framed = form('msg:s2:2', ctx(2, USER_TEXT), framer_deps)
    check(
        'form_goal không có đề xuất: framer tạo được mục tiêu',
        framed.revision == 1 and framed.id != from_brain.id,
    )
    check(
        'form_goal framer: gọi model đúng một lượt',
        framer.queries == 1 and framer_deps.budget.used == 1,
    )
    check(
        'form_goal framer: prompt chứa lời người dùng như DỮ LIỆU',
        USER_TEXT in framer.last_prompt and '<<<' in framer.last_prompt,
    )

    garbage = FakeEngine([{'type': 'final', 'content': 'không phải json'}])
    garbage_deps = deps_with(garbage)
    check(
        'form_goal framer trả rác: từ chối, không tạo mục tiêu',
        raises(R.GoalRejected, lambda: form('msg:s2:3', ctx(3, USER_TEXT), garbage_deps)),
    )
    check('form_goal framer trả rác: model đã gọi nên tính một lượt', garbage_deps.budget.used == 1)
    check(
        'form_goal framer trả rác: không có mục tiêu cho tin đó',
        not any(x.request_ref == 'msg:s2:3' for x in store.list_open(OWNER)),
    )

    blocked_deps = R.GoalDeps(
        engine_factory=lambda s, t: (None, {'blocked': 'engine không chỉ chữ'}),
        budget=R.CallBudget(1),
        store=store,
    )
    check(
        'form_goal engine bị chặn: từ chối, trả lại lượt',
        raises(R.GoalRejected, lambda: form('msg:s2:4', ctx(4, USER_TEXT), blocked_deps))
        and blocked_deps.budget.used == 0,
    )

    # Người dùng nêu ràng buộc: mục tiêu phải mang theo, đề xuất không được bỏ.
    constrained = form(
        'msg:s2:5',
        ctx(5, USER_TEXT, constraints=['không gửi tin cho ai'], proposal=proposal(constraints=[])),
        idle_deps,
    )
    check(
        'ràng buộc của người dùng luôn nằm trong mục tiêu',
        'không gửi tin cho ai' in constrained.constraints,
    )


check_form_goal()


# ───────────────────────────── công tắc theo brain ─────────────────────────────
def check_brain_switch():
    check('Resonance mặc định tắt', R.enabled_for(BRAIN) is False)
    switch = Path(BRAIN) / 'Naota' / 'resonance.json'
    switch.parent.mkdir(parents=True, exist_ok=True)
    switch.write_text('{"enabled": true}', encoding='utf-8')
    check(
        'bật bằng Naota/resonance.json của đúng brain',
        R.enabled_for(BRAIN) is True and R.enabled_for(OTHER) is False,
    )
    switch.write_text('{hỏng', encoding='utf-8')
    check('file công tắc hỏng thì coi như tắt', R.enabled_for(BRAIN) is False)

    # Mở lại kho vẫn còn dữ liệu (bền qua lần khởi động lại).
    reopened = RS.GoalStore(Path(_STATE) / 'resonance.sqlite3')
    check('mở lại kho: mục tiêu và revision còn nguyên', reopened.get(OWNER, GOAL.id).revision == 2)


check_brain_switch()

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
