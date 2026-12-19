"""Resonance A2: nhịp tim thích nghi, chạy trên mã thật.

    python tests/run.py resonance_a2 -v

Đi qua kho SQLite thật (`GoalStore`), `advance`, `tick`, cổng quyền thật của A1 và một engine GIẢ (số lần dựng engine
chính là số lượt model). Đồng hồ giả, không gọi model thật. Ma trận nghiệm thu nằm ở thiết kế resonance-a2-heartbeat
mục 13; các phản ví dụ của bốn vòng review thiết kế (7504bf6a, e95a3260, fe92e753, cb11fc23) đã thành ca ở đây.

Mỗi kịch bản có kho riêng, để lịch của kịch bản này không chen vào nhịp của kịch bản khác.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import datetime as _dt
import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

STATE_DIR = tempfile.mkdtemp(prefix='naota-resonance-a2-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402

RA.preapprove()  # A4: chủ dự án cho phép phạm vi ngay sau khi lập (D1); xem _resonance_agent.preapprove

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-a2-')).resolve())
for sub in ('Naota', 'Inbox'):
    (Path(BRAIN) / sub).mkdir(parents=True)
P = RS.Principal('agent', 'naota', BRAIN)
OWNER = RS.Principal('owner', 'owner', BRAIN)
T0 = 1_800_000_000.0
POLICY = HB.POLICY
DELIV = 'Inbox/a2-viec.md'
QUOTE = 'Viết giúp anh một ghi chú tổng hợp trong Inbox'
USER = QUOTE + ' gồm báo cáo quý và máy lạnh, xong trước 8 giờ 20 sáng nay nhé, giữ tiêu đề Sample.'
GOOD = '# Sample\n\nBáo cáo quý, máy lạnh. Ghi chú tổng hợp đủ hai việc anh nhờ.\n'
HALF = '# Sample\n\nBáo cáo quý thôi.\n'
NONE = '# Sample\n\nChưa có gì.\n'
HOUR = 3600
DAY = 86400
MAINTAIN = {'mode': 'maintain', 'horizon': {'kind': 'maintain'}}
ENGINE_ERROR = [
    {'type': 'final', 'content': 'upstream overloaded', 'is_error': True, 'subtype': 'error'}
]


def deadline_horizon(at):
    return {
        'kind': 'deadline',
        'from_user': True,
        'quote': 'xong trước 8 giờ 20 sáng nay',
        'at_iso': iso(at),
    }


def keeps_sample(path=DELIV, description='Tiêu đề Sample còn giữ'):
    return [
        {
            'description': description,
            'evaluator': 'artifact_contract',
            'params': {'path': path, 'must_contain': ['Sample']},
        }
    ]


def needs(text, path=DELIV, description=None):
    return {
        'description': description or f'Có {text}',
        'evaluator': 'artifact_contract',
        'params': {'path': path, 'must_contain': [text]},
    }


HUMAN_OK = {'description': 'Anh duyệt bản này', 'evaluator': 'human_confirmation'}


class FakeClock:
    def __init__(self, start=T0):
        self.t = start

    def __call__(self):
        return self.t


class FakeEngine:
    """Engine giả. `texts` trả lần lượt (hết thì lặp cái cuối); `events` (nếu có) thay cho văn bản."""

    def __init__(self, texts=(GOOD,), events=None, on_query=None):
        self.texts = list(texts)
        self.events = events
        self.on_query = on_query
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        pick = min(self.queries, len(self.texts) - 1)
        self.queries += 1
        if self.on_query:
            self.on_query()
        planned = self.events(self.queries) if callable(self.events) else self.events
        default = [{'type': 'final', 'content': self.texts[pick], 'tokens_in': 1, 'tokens_out': 1}]
        for event in planned or default:
            yield event


class EvidenceShelf:
    def __init__(self):
        self.items = {}

    def put(self, goal, action_id, text, metadata):
        evidence_id = f'ev_{len(self.items) + 1}'
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self.items[evidence_id] = {'text': text, 'content_hash': digest}
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


class NoteLog:
    def __init__(self):
        self.sent = []

    async def __call__(self, goal, kind, text, card=''):
        self.sent.append((goal.id, kind, text))
        return True


class World:
    """Một kịch bản: kho riêng, trợ lý đã bật, đồng hồ giả, engine giả có đếm lượt."""

    serial = 0

    def __init__(self, name, engine=None):
        World.serial += 1
        self.path = Path(STATE_DIR) / f'{name}-{World.serial}.sqlite3'
        self.store = RS.GoalStore(self.path)
        self.agent = RA.enable(self.store, BRAIN)
        self.clock = FakeClock()
        self.engine = engine or FakeEngine()
        self.built = 0
        self.notes = NoteLog()
        self.deps = self.make_deps()

    def make_deps(self):
        def factory(system_prompt, tag):
            self.built += 1
            return self.engine, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}

        return R.GoalDeps(
            engine_factory=factory,
            budget=R.CallBudget(0),
            clock=self.clock,
            store=self.store,
            principal=P,
            brain_root=BRAIN,
            evidence=EvidenceShelf(),
            notify=self.notes,
        )

    def swap_factory(self, factory):
        self.deps = R.GoalDeps(**{**self.deps.__dict__, 'engine_factory': factory})

    def reopen(self):
        """Khởi động lại thật: mở lại kho từ file, deps mới; chỉ còn lại những gì đã lưu."""
        self.store = RS.GoalStore(self.path)
        self.deps = self.make_deps()

    def goal(self, budget=6, criteria=None, guards=None, horizon=None, mode='achieve', path=DELIV):
        proposal = {
            'understanding': 'Ghi chú tổng hợp hai việc trong Inbox',
            'criteria': criteria or [needs('báo cáo quý', path), needs('máy lạnh', path)],
            'relevant_quote': QUOTE,
            'horizon': horizon or {'kind': 'review', 'at_iso': '2027-02-20T09:00:00+07:00'},
            'stage': 'delivery',
            'mode': mode,
        }
        if guards:
            proposal['guards'] = guards
        World.serial += 1
        message_id = 10_000 + World.serial
        context = {
            'principal': P,
            'brain_root': BRAIN,
            'session_id': 's-a2',
            'message_id': message_id,
            'user_text': USER,
            'constraints': [],
            'budget_calls': budget,
            'proposal': proposal,
            **RA.ctx(self.agent),
        }
        no_engine = R.GoalDeps(
            engine_factory=lambda s, t: (None, {'blocked': 'không gọi'}),
            budget=R.CallBudget(0),
            store=self.store,
        )
        created = asyncio.run(R.form_goal(R.message_ref('s-a2', message_id), context, no_engine))
        (Path(BRAIN) / path).unlink(missing_ok=True)
        return created

    def revise(self, goal_id, message_id):
        change = {'understanding': 'Ghi chú tổng hợp hai việc, bản sửa', 'relevant_quote': QUOTE}
        context = {
            'message_ref': R.message_ref('s-a2', message_id),
            'session_id': 's-a2',
            'message_id': message_id,
            'user_text': USER,
            **RA.ctx(self.agent),
        }
        return R.revise_goal(self.store, P, goal_id, 1, change, context)

    # ---- nhịp ----
    def tick(self, limit=3):
        return asyncio.run(R.tick(self.store, self.clock(), lambda b: self.deps, limit=limit))

    def wake_now(self, goal_id):
        return R.advance(goal_id, {'kind': 'wake'}, self.deps)

    def at(self, moment, limit=3):
        self.clock.t = moment
        return self.tick(limit=limit)

    def run_until(self, goal_id, end, max_wakes=500):
        """Chạy nhịp tới `end`, mỗi lần nhảy đồng hồ tới lịch vật lý sớm nhất của mục tiêu. Trả số lần thức."""
        wakes = 0
        while wakes < max_wakes:
            dues = [wk['due_at'] for wk in self.store.wakes(P, goal_id)]
            if not dues or min(dues) > end:
                break
            self.clock.t = max(self.clock.t, min(dues))
            self.tick(limit=10)
            wakes += 1
        self.clock.t = max(self.clock.t, end)
        return wakes

    def timer(self, goal_id, code, due, created=T0, recompute=True):
        self.store.add_timer(P, goal_id, code, due, created)
        if recompute:
            self.store.recompute_wake(P, goal_id)

    def quiet(self, goal_id):
        """Phục vụ hết lý do đang chờ của mục tiêu, như thể đã xử lý xong."""
        self.store.serve_reasons(P, goal_id, [r['id'] for r in self.reasons(goal_id)], 'test')

    def drop_retries(self, goal_id):
        self.store.supersede_timers(P, goal_id, ('retry',))

    # ---- trợ lý ----
    def agent_off(self):
        RA.disable(self.store, BRAIN)

    def agent_on(self):
        self.agent = RA.enable(self.store, BRAIN)
        return self.store.wake_agent_goals(BRAIN, self.agent['agent_key'])

    # ---- đọc trạng thái ----
    def cur(self, goal_id):
        return self.store.get(P, goal_id)

    def status(self, goal_id):
        return self.cur(goal_id).status

    def chain(self, goal_id):
        return R._chain(self.store, P, self.cur(goal_id))

    def due(self, goal_id, kind='work'):
        return next(
            (wk['due_at'] for wk in self.store.wakes(P, goal_id) if wk['kind'] == kind), None
        )

    def state(self, goal_id):
        return self.store.run_state(P, goal_id) or {}

    def block(self, goal_id):
        return self.state(goal_id).get('block_reason')

    def log(self, goal_id):
        return self.store.wake_log(P, goal_id)

    def reasons(self, goal_id, state='pending'):
        return self.store.reasons(P, goal_id, state=state)

    def waiting(self, goal_id, code):
        return any(r['code'] == code for r in self.reasons(goal_id))

    def due_by_code(self, goal_id):
        return {r['code']: r['due_at'] for r in self.reasons(goal_id)}

    def works(self, goal_id, status=None, revision=None):
        acts = [a for a in self.store.actions(P, goal_id) if a['kind'] == 'work']
        if status is not None:
            acts = [a for a in acts if a['status'] == status]
        if revision is not None:
            acts = [a for a in acts if a['revision'] == revision]
        return acts

    def outbox(self, goal_id, kind):
        with sqlite3.connect(str(self.path)) as conn:
            return conn.execute(
                'SELECT COUNT(*) FROM outbox WHERE goal_id=? AND kind=?', (goal_id, kind)
            ).fetchone()[0]

    def view(self, goal_id):
        return R.goal_view(self.store, P, goal_id, BRAIN)

    def feedback(self, goal_id, kind='outcome_rejected', key=None, data=None):
        revision = self.store.get(OWNER, goal_id).revision
        return self.store.record_feedback(OWNER, goal_id, revision, kind, data or {}, key)

    def trace_release(self, order):
        original = self.store.release_lease

        def traced(*args, **kwargs):
            order.append('lease_released')
            return original(*args, **kwargs)

        self.store.release_lease = traced


def write(rel, text):
    target = Path(BRAIN) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8', newline='\n')


def iso(moment):
    return _dt.datetime.fromtimestamp(moment, _dt.timezone.utc).isoformat()


# ---- Chính sách thuần ----
check(
    'chuỗi: tụt xuống rồi hồi về đúng mốc cũ thì không tính là tiến bộ',
    HB.chain_from([{'met_count': 1}, {'met_count': 0}, {'met_count': 1}]).stall == 2,
)
check(
    'chuỗi: vượt mốc tốt nhất thì là tiến bộ',
    HB.chain_from([{'met_count': 0}, {'met_count': 1}]).stall == 0,
)
check(
    'chuỗi: đầu ra bị giữ lại (held) không phải lỗi, cũng không phải tiến bộ',
    HB.chain_from([{'met_count': 1}, {'met_count': None, 'error': 'held'}])
    == HB.Chain(1, 0, 0, ''),
)
check(
    'trần chung: chỉ còn đúng lượt dự phòng thì cả hai nhánh đều không tự thử lại',
    not HB.auto_allowed('retry_not_met', HB.Chain(), 1)[0]
    and not HB.auto_allowed('error_retry', HB.Chain(), 1)[0],
)
check(
    'đủ ba lượt lỗi tổng cộng thì dừng',
    HB.auto_allowed('error_retry', HB.Chain(fails=2), 5)[0]
    and not HB.auto_allowed('error_retry', HB.Chain(fails=3), 5)[0],
)
check(
    'lỗi cố định thì không thử lại',
    not HB.auto_allowed('error_retry', HB.Chain(fails=1, last_error='engine_build'), 5)[0],
)
check_only = HB.decide(
    [{'code': 'review'}, {'code': 'deadline'}, {'code': 'mystery'}],
    attempted=False,
    outcome='not_met',
    left=5,
    chain=HB.Chain(),
)
check(
    'mã lạ và các mã chỉ để kiểm không mở lượt model, kể cả khi revision chưa có đầu ra',
    check_only.action == 'evaluate',
)
check(
    'gần hạn: còn 20 phút thì kiểm đúng lúc tới hạn',
    HB.check_due(T0, 6 * HOUR, {'kind': 'deadline', 'at': T0 + 1200}) == (T0 + 1200, 'deadline'),
)
check(
    'gần hạn: còn 2 giờ thì kiểm ở giữa khoảng còn lại',
    HB.check_due(T0, 6 * HOUR, {'kind': 'deadline', 'at': T0 + 7200}) == (T0 + 3600, 'deadline'),
)

# ---- Nhịp và lượt model ----

# Duy trì đạt, sản phẩm không đổi, 30 ngày: sau lượt đầu không có lượt nào, khoảng xem lại giãn dần.
world = World('maintain', FakeEngine([GOOD]))
goal = world.goal(**MAINTAIN)
world.tick()
first_built = world.built
wake_count = world.run_until(goal.id, T0 + 30 * DAY)
review_gaps = [
    round((row['next_due_at'] - row['created_at']) / HOUR)
    for row in world.log(goal.id)
    if row.get('next_code') == 'review' and row.get('next_due_at')
]
check(
    'duy trì đạt suốt 30 ngày: chỉ có một lượt model (lượt đầu)',
    first_built == 1 and world.built == 1,
)
check(
    f'duy trì đạt suốt 30 ngày: xem lại giãn dần 6, 12, 24... tới 7 ngày ({review_gaps[:6]})',
    review_gaps[:4] == [6, 12, 24, 48] and max(review_gaps) == 168 and wake_count <= 12,
)
check('lần thức nào cũng có dòng sổ', len(world.log(goal.id)) >= wake_count)
reviews = [r for r in world.reasons(goal.id, state=None) if r['code'] == 'review']
check(
    'hai lần xem lại định kỳ liên tiếp là hai lý do riêng, cả hai đều được phục vụ',
    len(reviews) >= 2
    and len({r['source_ref'] for r in reviews}) == len(reviews)
    and sum(1 for r in reviews if r['state'] == 'served') >= 2,
)

# Đạt rồi chờ người dùng xác nhận: 30 ngày không lượt nào.
world = World('human', FakeEngine([GOOD]))
goal = world.goal(criteria=[needs('báo cáo quý'), HUMAN_OK])
world.tick()
built_after_first = world.built
world.run_until(goal.id, T0 + 30 * DAY)
check(
    'chờ người dùng xác nhận 30 ngày: không thêm lượt model, không có lịch work',
    built_after_first == 1
    and world.built == 1
    and world.block(goal.id) == 'human_confirmation'
    and world.due(goal.id) is None,
)

# Ảnh chụp chỉ có review và mã lạ, revision chưa có đầu ra: không lượt nào.
world = World('checkonly')
goal = world.goal()
world.quiet(goal.id)
world.store.add_timer(P, goal.id, 'review', T0, T0)
world.timer(goal.id, 'mystery_code', T0)
world.tick()
check(
    'chỉ có review và mã lạ, chưa có đầu ra: không gọi model',
    world.built == 0 and world.log(goal.id),
)

# Mọi lối ra không bị gác đều phục vụ hết lý do đã tới hạn: bước đầu khi revision đã có lượt (ví dụ `assigned` của mục
# tiêu cũ đã làm) không nằm chờ rồi kéo lịch về quá khứ ở mỗi nhịp.
world = World('start-attempted', FakeEngine([HALF]))
goal = world.goal(budget=8)
world.tick()
world.drop_retries(goal.id)
with sqlite3.connect(str(world.path)) as conn:
    conn.execute(
        'INSERT INTO wake_reasons(goal_id,brain_id,wake_kind,code,origin,slot,revision,source_ref,due_at,created_at) '
        "VALUES(?,?,'work','assigned','event','',1,'ev:test',?,?)",
        (goal.id, BRAIN, T0, T0),
    )
world.store.recompute_wake(P, goal.id)
claimed = sum(world.tick() for _ in range(5))
check(
    'bước đầu khi đã có lượt: phục vụ một lần, không thức lại mỗi nhịp, không gọi model',
    claimed == 1 and world.built == 1 and not world.waiting(goal.id, 'assigned'),
)

# Bế tắc: hai lượt liền không vượt mốc thì ngừng thử, chờ, không coi là thất bại.
world = World('stall', FakeEngine([HALF, HALF, HALF, HALF]))
goal = world.goal(budget=8)
world.run_until(goal.id, T0 + 6 * HOUR)
check('bế tắc: lượt đầu cộng 2 lần thử không tiến bộ là 3 lượt, rồi dừng', world.built == 3)
check(
    'bế tắc: chờ (stalled), mục tiêu vẫn active, báo một lần',
    world.block(goal.id) == 'stalled'
    and world.status(goal.id) == 'active'
    and world.outbox(goal.id, 'goal.stalled') == 1,
)
world.run_until(goal.id, T0 + 10 * DAY)
check('bế tắc: về sau không gọi thêm', world.built == 3)
world.feedback(goal.id, 'goal_fit_confirmed', key='fb-stall')
world.engine.texts = [GOOD]
world.engine.queries = 0
world.tick()
check(
    'góp ý sau bế tắc: đúng một lượt và đạt',
    world.built == 4 and world.status(goal.id) == 'succeeded',
)

# Có tiến bộ thì được thử tiếp.
world = World('progress', FakeEngine([NONE, HALF, GOOD]))
goal = world.goal(budget=8)
world.run_until(goal.id, T0 + 3 * HOUR)
check(
    'lượt sau vượt mốc tốt nhất thì được thử tiếp cho tới khi đạt',
    world.built == 3 and world.status(goal.id) == 'succeeded',
)

# Lượt dự phòng: chỉ còn một lượt thì thử lại tự động không được dùng, góp ý thì được.
world = World('reserve', FakeEngine([HALF, GOOD]))
goal = world.goal(budget=2)
world.run_until(goal.id, T0 + DAY)
check('còn một lượt: không tự thử lại, chờ', world.built == 1 and world.block(goal.id) == 'stalled')
world.feedback(goal.id, 'goal_fit_confirmed', key='fb-res')
world.tick()
check(
    'còn một lượt: góp ý được dùng lượt cuối',
    world.built == 2 and world.status(goal.id) == 'succeeded',
)

# Lỗi tạm thời: tổng cộng ba lượt lỗi rồi dừng, báo ngừng một lần.
world = World('transient', FakeEngine(events=ENGINE_ERROR))
goal = world.goal(budget=8)
world.run_until(goal.id, T0 + 3 * DAY)
check('lỗi tạm thời: tổng cộng tối đa 3 lượt lỗi', world.built == 3)
check(
    'lỗi tạm thời: hết trần thì gác, không hẹn work',
    world.state(goal.id).get('run_state') == 'blocked' and world.due(goal.id) is None,
)
with sqlite3.connect(str(world.path)) as conn:
    blocked_notes = conn.execute(
        "SELECT payload_json FROM outbox WHERE goal_id=? AND kind='goal.blocked'", (goal.id,)
    ).fetchall()
check('lỗi tạm thời: báo đúng một lần (cùng khoá revision)', len(blocked_notes) == 1)

# Lỗi cố định: không thử lại.
world = World('fixed')
world.swap_factory(lambda s, t: (None, {'blocked': 'engine_build'}))
goal = world.goal(budget=8)
world.run_until(goal.id, T0 + 3 * DAY)
check(
    'lỗi cố định: không tự thử lại',
    len(world.works(goal.id)) == 1
    and world.due(goal.id) is None
    and world.state(goal.id).get('run_state') == 'blocked',
)

# Chết giữa lượt model: đối soát, tính một lượt lỗi, thử lại trong trần.
world = World('crash', FakeEngine([GOOD]))
goal = world.goal(budget=6)
snapshot = [r['id'] for r in world.reasons(goal.id)]
agent_intent = R._agent_intent(world.cur(goal.id), world.deps)
action = world.store.begin_action(
    P,
    goal.id,
    1,
    'work',
    lease_until=T0 + 10,
    now=T0,
    intent={'prompt_kind': 'work', 'wake_reasons': snapshot, **agent_intent},
)
# A5 R1: host thật ghi mốc engine ngay trước lời gọi engine; lượt chết GIỮA lời gọi đã qua mốc này.
world.store.mark_engine(P, action['id'], T0)
check(
    'chết giữa lượt: lý do được phục vụ cùng ý định',
    set(action['served']) == set(snapshot)
    and not world.reasons(goal.id, 'pending')
    or all(r['code'] == 'recovery' for r in world.reasons(goal.id)),
)
world.reopen()
world.at(T0 + 11)
interrupted = [row for row in world.log(goal.id) if row['error_code'] == 'interrupted']
check(
    'chết giữa lượt: đối soát ghi một lượt lỗi interrupted, rồi thử lại trong trần đúng một lượt',
    len(interrupted) == 1 and world.built == 1 and world.status(goal.id) == 'succeeded',
)

# Hạn chót còn 20 phút; qua hạn mà chưa đạt.
world = World('deadline', FakeEngine([HALF, HALF, HALF]))
goal = world.goal(budget=8, horizon=deadline_horizon(T0 + 1200))
world.tick()
waiting_at = world.due_by_code(goal.id)
check(
    'thử lại ở phút 15 và kiểm hạn ở phút 20 cùng chờ',
    waiting_at.get('retry_not_met') == T0 + 900 and waiting_at.get('deadline') == T0 + 1200,
)
world.clock.t = T0 + 300
world.timer(goal.id, 'deadline', T0 + 300)  # một lần kiểm hạn sớm, ở phút 5
world.tick()
waiting_at = world.due_by_code(goal.id)
check(
    'kiểm hạn ở phút 5: không gọi model, không xoá, không chạy sớm lần thử lại',
    world.built == 1
    and waiting_at.get('retry_not_met') == T0 + 900
    and world.due(goal.id) <= T0 + 900,
)
world.reopen()
check(
    'khởi động lại khi đang có hai nghĩa vụ: cả hai còn, đúng mốc',
    world.due_by_code(goal.id).get('retry_not_met') == T0 + 900,
)
world.at(T0 + 900)
check('phút 15: thử lại đúng một lượt', world.built == 2)
world.run_until(goal.id, T0 + 1300)
check(
    'qua hạn mà chưa đạt: báo một lần, không gia hạn, không kết luận',
    world.outbox(goal.id, 'goal.deadline_passed') == 1
    and world.status(goal.id) == 'active'
    and world.cur(goal.id).horizon.get('at') == T0 + 1200,
)

# Backoff một giờ, hạn chót sau 20 phút: kiểm hạn không biến backoff thành lượt sớm.
world = World(
    'backoff', FakeEngine(events=lambda n: ENGINE_ERROR if n == 1 else None, texts=[GOOD])
)
goal = world.goal(budget=8, horizon=deadline_horizon(T0 + 1200))
world.tick()
waiting_at = world.due_by_code(goal.id)
world.run_until(goal.id, T0 + 3000)
check(
    'backoff 1 giờ, hạn chót ở phút 20: kiểm hạn không gọi model',
    waiting_at.get('error_retry') == T0 + 3600 and world.built == 1,
)
world.run_until(goal.id, T0 + 3700)
check('tới mốc backoff mới thử lại', world.built == 2)

# Cùng một thời điểm: thử lại và kiểm hạn cùng tới hạn.
world = World('sametime', FakeEngine([HALF, GOOD]))
goal = world.goal(budget=8)
world.tick()
world.timer(goal.id, 'deadline', T0 + 900, recompute=False)
world.at(T0 + 900)
last_row = world.log(goal.id)[-1]
check(
    'thử lại và kiểm hạn cùng lúc: một lần thức, một quyết định, cả hai đều được phục vụ',
    world.built == 2
    and last_row['decision'] == 'work'
    and set(last_row['codes']) >= {'retry_not_met', 'deadline'},
)

# Hết hạn mức: gác, giữ lý do, không lượt nào.
world = World('budget', FakeEngine([HALF]))
goal = world.goal(budget=1)
world.tick()
world.feedback(goal.id, 'goal_fit_confirmed', key='fb-b')
world.tick()
check(
    'hết hạn mức: gác budget, góp ý vẫn chờ, không gọi thêm',
    world.built == 1
    and world.block(goal.id) == 'budget'
    and world.waiting(goal.id, 'feedback')
    and world.due(goal.id) is None,
)

# ---- Vòng đời lý do ----

# Góp ý, rồi tạm dừng trước lần thức, rồi tiếp tục.
world = World('pause-fb', FakeEngine([HALF, GOOD]))
goal = world.goal(budget=8)
world.tick()
world.drop_retries(goal.id)
world.feedback(goal.id, key='fb-p')
world.store.set_paused(OWNER, goal.id, True)
world.tick()
check(
    'đang tạm dừng: không gọi model, góp ý vẫn chờ',
    world.built == 1 and world.waiting(goal.id, 'feedback'),
)
world.store.set_paused(OWNER, goal.id, False)
world.tick()
world.tick()
check(
    'tiếp tục: góp ý được xử lý đúng một lần',
    world.built == 2 and not world.waiting(goal.id, 'feedback'),
)

# Góp ý, rồi tắt trợ lý, rồi bật lại.
world = World('off-fb', FakeEngine([HALF, GOOD]))
goal = world.goal(budget=8)
world.tick()
world.drop_retries(goal.id)
world.feedback(goal.id, key='fb-o')
world.agent_off()
world.tick()
check(
    'trợ lý đang tắt: không gọi model, góp ý vẫn chờ',
    world.built == 1 and world.waiting(goal.id, 'feedback'),
)
world.agent_on()
world.tick()
world.tick()
check('bật lại: góp ý được xử lý đúng một lần', world.built == 2)


class GuardStub:
    """Thay R.observe_guards bằng một bản trả cùng một kết luận cho mọi guard; đổi kết luận qua `verdict`."""

    def __init__(self):
        self.verdict = 'unknown'
        self.original = R.observe_guards

    def observe(self, goal, deps):
        return tuple(
            {
                'id': x.get('id'),
                'description': x.get('description', ''),
                'verdict': self.verdict,
                'reason': 'giả',
            }
            for x in goal.guards
        )

    def install(self):
        R.observe_guards = self.observe

    def restore(self):
        R.observe_guards = self.original


GUARD = keeps_sample()
guards = GuardStub()
guards.install()
try:
    # Góp ý trong lúc guard chưa đọc được, rồi đọc lại được.
    guards.verdict = 'clear'
    world = World('gu-fb', FakeEngine([HALF, GOOD]))
    goal = world.goal(budget=8, guards=GUARD)
    world.tick()
    world.drop_retries(goal.id)
    world.feedback(goal.id, key='fb-g')
    guards.verdict = 'unknown'
    world.tick()
    check(
        'guard chưa đọc được: không lượt nào, góp ý vẫn chờ',
        world.built == 1
        and world.block(goal.id) == 'guard_unknown'
        and world.waiting(goal.id, 'feedback'),
    )
    check(
        'guard chưa đọc được: lịch đặt ở mốc guard_recheck',
        abs(world.due(goal.id) - (world.clock() + POLICY['REVIEW_MIN_S'])) < 1,
    )
    guards.verdict = 'clear'
    world.at(world.due(goal.id))
    check('guard đọc lại được: góp ý được xử lý đúng một lần', world.built == 2)

    # Quan sát trong lúc tạm dừng không đụng tới góp ý.
    world = World('obs-pause', FakeEngine([HALF]))
    goal = world.goal(budget=8, guards=GUARD)
    world.tick()
    world.feedback(goal.id, key='fb-op')
    world.store.set_paused(OWNER, goal.id, True)
    world.at(world.due(goal.id, 'observe'))
    check(
        'quan sát khi đang tạm dừng: vẫn chạy, góp ý vẫn chờ',
        world.log(goal.id)[-1]['wake_kind'] == 'observe' and world.waiting(goal.id, 'feedback'),
    )
    guards.verdict = 'triggered'
    world.at(world.due(goal.id, 'observe'))
    check(
        'đang tạm dừng mà guard bị chạm: vẫn phát hiện, chốt guard, có báo',
        world.block(goal.id) == 'guard' and world.outbox(goal.id, 'goal.guard') == 1,
    )
    guards.verdict = 'clear'

    # Đang chờ xác nhận, hoặc cách hiểu bị bác: guard bị chạm vẫn được phát hiện.
    for label, setup in (('chờ xác nhận', 'human'), ('cách hiểu bị bác', 'fit')):
        world = World(f'obs-{setup}', FakeEngine([GOOD]))
        if setup == 'human':
            extra = {
                'criteria': [
                    needs('báo cáo quý'),
                    {'description': 'Anh duyệt', 'evaluator': 'human_confirmation'},
                ]
            }
        else:
            extra = dict(MAINTAIN)
        goal = world.goal(budget=8, guards=GUARD, **extra)
        world.tick()
        if setup == 'fit':
            world.feedback(goal.id, 'goal_fit_rejected', key='fb-fit')
        guards.verdict = 'triggered'
        world.at(world.due(goal.id, 'observe'))
        check(f'{label}, guard bị chạm: vẫn phát hiện', world.block(goal.id) == 'guard')
        guards.verdict = 'clear'

    # Tắt trợ lý có guard: báo mất theo dõi một lần mỗi đợt, thẻ hiện đã ngừng; bật lại thì quan sát ngay.
    world = World('lost', FakeEngine([GOOD]))
    goal = world.goal(budget=8, guards=GUARD, **MAINTAIN)
    world.tick()
    world.agent_off()
    world.at(world.due(goal.id, 'observe'))
    card = world.view(goal.id)
    check(
        'tắt trợ lý: báo monitoring_lost một lần, thẻ hiện không còn theo dõi, không thêm lượt',
        world.outbox(goal.id, 'goal.monitoring_lost') == 1
        and card['observe']['state'] == 'lost'
        and world.built == 1
        and world.due(goal.id, 'observe') is None,
    )
    world.agent_on()
    check(
        'bật lại: hẹn quan sát ngay',
        world.due(goal.id, 'observe') is not None
        and world.due(goal.id, 'observe') <= time.time() + 1,
    )
    world.tick()
    check('bật lại: thẻ hiện đang theo dõi', world.view(goal.id)['observe']['state'] == 'on')
    world.agent_off()
    world.clock.t = max(world.clock.t, world.due(goal.id, 'observe') or world.clock.t)
    world.store.set_wake(P, goal.id, 'observe', world.clock.t, 'test')
    world.tick()
    check(
        'tắt lần hai sau khi đã bật lại: báo thêm một lần',
        world.outbox(goal.id, 'goal.monitoring_lost') == 2,
    )
    world.agent = RA.enable(world.store, BRAIN)

    # Vòng 3: lần thử lại tới hạn đúng lúc mục tiêu đang bị gác.
    for gate, recheck in (('guard_unknown', 'guard_recheck'), ('agent_off', 'agent_recheck')):
        world = World(f'park-{gate}', FakeEngine([HALF, GOOD]))
        goal = world.goal(budget=8, guards=GUARD if gate == 'guard_unknown' else None)
        world.tick()
        retry_at = next(r['due_at'] for r in world.reasons(goal.id) if r['code'] == 'retry_not_met')
        if gate == 'guard_unknown':
            guards.verdict = 'unknown'
        else:
            world.agent_off()
        world.at(retry_at)
        parked_due = world.due(goal.id)
        check(
            f'thử lại tới hạn khi {gate}: không lượt model, lần thử lại vẫn chờ',
            world.built == 1 and world.waiting(goal.id, 'retry_not_met'),
        )
        check(
            f'thử lại tới hạn khi {gate}: lịch đặt ở mốc {recheck}',
            parked_due is not None and abs(parked_due - (retry_at + POLICY['REVIEW_MIN_S'])) < 1,
        )
        claimed = sum(world.at(retry_at + 30 * k) for k in range(1, 50))
        check(f'thử lại tới hạn khi {gate}: các nhịp ở giữa không nhận mục tiêu', claimed == 0)
        world.reopen()
        check(
            f'khởi động lại khi đang bị gác ({gate}): lịch giữ mốc gỡ gác',
            world.due(goal.id) == parked_due,
        )
        claimed = sum(world.at(retry_at + 30 * k) for k in range(50, 80))
        check(f'khởi động lại khi đang bị gác ({gate}): không thức dày', claimed == 0)
        if gate == 'guard_unknown':
            guards.verdict = 'clear'
            world.at(parked_due)
        else:
            world.agent_on()
            world.tick()
        check(f'gỡ gác ({gate}): lần thử lại đã quá giờ chạy đúng một lần', world.built == 2)
        world.tick()
        check(f'gỡ gác ({gate}): không chạy lần thứ hai', world.built == 2)
        RA.enable(world.store, BRAIN)

    # Gỡ gác trước mốc backoff: không chạy sớm, không đặt lại chuỗi lỗi.
    world = World(
        'park-backoff', FakeEngine(events=lambda n: ENGINE_ERROR if n == 1 else None, texts=[GOOD])
    )
    goal = world.goal(budget=8)
    world.tick()
    world.agent_off()
    world.clock.t = T0 + 600
    world.timer(goal.id, 'agent_recheck', T0 + 600)
    world.tick()
    world.agent_on()
    world.tick()
    check(
        'gỡ gác trước mốc backoff: không chạy sớm, lịch quay về mốc backoff',
        world.built == 1 and world.due(goal.id) == T0 + 3600,
    )
    check('gỡ gác không đặt lại chuỗi lỗi', world.chain(goal.id).fails == 1)

    # Tạm dừng khi có lần thử lại tới hạn: không có lịch work.
    world = World('park-pause', FakeEngine([HALF]))
    goal = world.goal(budget=8)
    world.tick()
    world.store.set_paused(OWNER, goal.id, True)
    check(
        'tạm dừng: không có lịch work; lần thử lại vẫn chờ và giữ giờ',
        world.due(goal.id) is None
        and any(
            r['code'] == 'retry_not_met' and r['due_at'] == T0 + 900 for r in world.reasons(goal.id)
        ),
    )
    check('tạm dừng: nhịp không nhận mục tiêu', world.at(T0 + 900) == 0)

    # Chờ bàn giao và source_drift: lần thử lại cũ không thắng hẹn chờ.
    world = World('park-drift', FakeEngine([HALF, GOOD]))
    goal = world.goal(budget=8)
    world.tick()
    write(DELIV, '# Sample\n\nAnh sửa tay.\n')
    world.timer(goal.id, 'review', T0 + 60)
    world.at(T0 + 60)
    check(
        'source_drift: lịch là hẹn drift_recheck, lần thử lại cũ không thắng',
        world.block(goal.id) == 'source_drift'
        and world.due(goal.id) == T0 + 60 + POLICY['DRIFT_RECHECK_MIN_S']
        and world.waiting(goal.id, 'retry_not_met'),
    )

    # Hàng đợi: 5 mục tiêu bị gác có lần thử lại cũ, 3 mục tiêu đã sẵn sàng.
    world = World('queue', FakeEngine([HALF]))
    guards.verdict = 'clear'
    parked = [world.goal(budget=8, guards=GUARD) for _ in range(5)]
    world.tick(limit=10)
    world.tick(limit=10)
    guards.verdict = 'unknown'
    world.at(T0 + 900, limit=10)
    world.tick(limit=10)
    guards.verdict = 'clear'
    ready = [world.goal(budget=8) for _ in range(3)]
    built_before = world.built
    taken = world.at(T0 + 930, limit=3)
    check(
        'hàng đợi: nhịp kế tiếp nhận cả 3 mục tiêu sẵn sàng, mục tiêu bị gác không chiếm suất',
        taken == 3
        and world.built == built_before + 3
        and all(world.block(gp.id) == 'guard_unknown' for gp in parked),
    )
finally:
    guards.restore()

# Góp ý đến đúng lúc lượt model đang chạy.
world = World('during', FakeEngine([HALF, GOOD]))
goal = world.goal(budget=8)
world.engine.on_query = (
    lambda: world.feedback(goal.id, key='fb-during') if world.engine.queries == 1 else None
)
world.tick()
check(
    'góp ý giữa lượt: vẫn chờ, lịch về ngay sau lượt',
    world.waiting(goal.id, 'feedback') and world.due(goal.id) <= time.time() + 1,
)
world.engine.on_query = None
world.tick()
check('góp ý giữa lượt: xử lý ở lần sau, đúng một lượt', world.built == 2)


def feedback_rows(world, goal_id):
    return sum(1 for r in world.reasons(goal_id, None) if r['code'] == 'feedback')


# Giao lại cùng một góp ý, trước và sau khi đã phục vụ.
world = World('redeliver', FakeEngine([HALF, HALF, GOOD]))
goal = world.goal(budget=8)
world.tick()
world.drop_retries(goal.id)
world.feedback(goal.id, key='same')
world.feedback(goal.id, key='same')
check('giao lại khi còn chờ: chỉ một dòng', feedback_rows(world, goal.id) == 1)
world.tick()
world.feedback(goal.id, key='same')
world.tick()
check(
    'giao lại sau khi đã phục vụ: không xử lý lần hai',
    world.built == 2 and feedback_rows(world, goal.id) == 1,
)

# Chết sau khi nhận lịch, trước khi ghi sổ: lý do còn, xử lý đúng một lần.
world = World('claimcrash', FakeEngine([GOOD]))
goal = world.goal()
row = world.store.due_wakeups(world.clock(), 5)[0]
world.store.claim_wake(P, row['goal_id'], row['kind'], row['due_at'], world.clock() + 900)
world.reopen()
check('chết sau khi nhận lịch: lý do created vẫn chờ', world.waiting(goal.id, 'created'))
world.clock.t += 901
world.tick()
world.tick()
check('chết sau khi nhận lịch: xử lý đúng một lần', world.built == 1)

# Quay về 0.87 làm việc (lượt không gắn lý do) rồi nâng lại: đối soát theo lúc lượt BẮT ĐẦU.
world = World('reconcile', FakeEngine([GOOD]))
goal = world.goal()
early_fb = world.feedback(goal.id, key='fb-before')
time.sleep(0.01)
started_at = time.time()
with sqlite3.connect(str(world.path)) as conn:
    conn.execute(
        'INSERT INTO actions(id,goal_id,revision,kind,seq,status,lease_until,intent_json,receipt_json,created_at,'
        "updated_at) VALUES('act_old087',?,1,'work',1,'succeeded',NULL,'{}','{}',?,?)",
        (goal.id, started_at, started_at),
    )
time.sleep(0.01)
late_fb = world.feedback(goal.id, key='fb-after')
world.reopen()
by_ref = {r['source_ref']: r for r in world.reasons(goal.id, None)}
early_row = by_ref[f"fb:{early_fb['event_id']}"]
check(
    'nâng lại: sự kiện có trước lúc lượt cũ bắt đầu được chốt theo lượt đó',
    early_row['state'] == 'served' and early_row['settled_by'] == 'reconciled:act_old087',
)
check(
    'nâng lại: sự kiện đến sau lúc lượt cũ bắt đầu vẫn chờ',
    by_ref[f"fb:{late_fb['event_id']}"]['state'] == 'pending',
)

# Tin báo của trợ lý vào chat không sinh lý do.
world = World('notify', FakeEngine([GOOD]))
goal = world.goal()
world.tick()
reason_count = len(world.reasons(goal.id, None))
asyncio.run(R.drain_outbox(world.store, world.notes))
check(
    'tin báo của trợ lý: không sinh lý do, không lần thức',
    len(world.reasons(goal.id, None)) == reason_count and world.notes.sent,
)

# Hai tick song song trên cùng một kho.
world = World('twotick', FakeEngine([GOOD]))
goal = world.goal()


async def two_ticks():
    return await asyncio.gather(
        R.tick(world.store, world.clock(), lambda b: world.deps),
        R.tick(RS.GoalStore(world.path), world.clock(), lambda b: world.make_deps()),
    )


asyncio.run(two_ticks())
check('hai tick song song: nhiều nhất một lượt model', world.built == 1)

# Lý do của revision cũ.
world = World('stale', FakeEngine([HALF, HALF]))
goal = world.goal(budget=8)
world.tick()
world.feedback(goal.id, key='fb-old')
world.revise(goal.id, 99_001)
world.tick()
stale_rows = [r for r in world.reasons(goal.id, None) if r['settled_by'] == 'stale_revision']
check(
    'lý do của revision cũ: chốt stale_revision, không đặt lại trần của revision mới',
    {r['code'] for r in stale_rows} >= {'feedback'}
    and world.built == 2
    and world.chain(goal.id).fails == 0,
)

# ---- Sửa ngoài luồng ----

world = World('drift', FakeEngine([GOOD]))
goal = world.goal(budget=8, **MAINTAIN)
world.tick()
published_before = dict(world.store.published(P, goal.id, DELIV))
write(DELIV, '# Sample\n\nAnh sửa tay, bỏ hết.\n')
world.feedback(goal.id, 'goal_fit_confirmed', key='fb-drift')
world.run_until(goal.id, T0 + 30 * DAY)
log_rows = list(world.log(goal.id))
check('sửa tay làm hỏng tiêu chí, 30 ngày: không lượt model nào', world.built == 1)
check(
    'sửa tay: một dòng quan sát, báo một lần, source_drift',
    len(world.store.source_observations(P, goal.id)) == 1
    and world.block(goal.id) == 'source_drift'
    and world.outbox(goal.id, 'goal.publish_conflict') == 1,
)
check('sửa tay: chỉ thức theo drift_recheck, không thức mỗi 30 giây', len(log_rows) < 45)
check('sửa tay: góp ý vẫn chờ', world.waiting(goal.id, 'feedback'))
check(
    'mốc được phép thay file không bị quan sát làm đổi',
    world.store.published(P, goal.id, DELIV) == published_before,
)
write(DELIV, '# Sample\n\nAnh sửa lần hai.\n')
world.at(world.due(goal.id))
check(
    'sửa tiếp thành H2: thêm một dòng quan sát, báo thêm một lần',
    len(world.store.source_observations(P, goal.id)) == 2
    and world.outbox(goal.id, 'goal.publish_conflict') == 2,
)
write(DELIV, GOOD)
world.at(world.due(goal.id))
world.tick()
check(
    'đưa file về đúng mốc đã đăng: hết source_drift, góp ý xử lý đúng một lần, không lượt nào (đã đạt)',
    world.block(goal.id) != 'source_drift'
    and not world.waiting(goal.id, 'feedback')
    and world.built == 1,
)

# Sửa tay mà vẫn đạt: ghi nhận, healthy.
world = World('drift-ok', FakeEngine([GOOD]))
goal = world.goal(budget=8, **MAINTAIN)
world.tick()
write(DELIV, GOOD + '\nThêm một dòng anh tự viết.\n')
world.at(world.due(goal.id))
check(
    'sửa tay mà vẫn đạt: ghi nhận, healthy, không lượt nào',
    world.block(goal.id) == 'healthy'
    and world.built == 1
    and len(world.store.source_observations(P, goal.id)) == 1,
)

# Xoá file, bản hiệu lực đến từ việc nền: đăng lại, không lượt nào.
world = World('drift-del', FakeEngine([GOOD]))
goal = world.goal(budget=8, **MAINTAIN)
world.tick()
(Path(BRAIN) / DELIV).unlink()
world.at(world.due(goal.id))
check(
    'xoá file, bản của việc nền: đăng lại đầu ra đã lưu, không lượt nào',
    (Path(BRAIN) / DELIV).read_text(encoding='utf-8') == GOOD and world.built == 1,
)

# Cùng path, size, mtime mà bytes khác: lần kiểm kế tiếp vẫn nhận ra.
world = World('drift-mtime', FakeEngine([GOOD]))
goal = world.goal(budget=8, **MAINTAIN)
world.tick()
product = Path(BRAIN) / DELIV
stat_before = product.stat()
data = bytearray(product.read_bytes())
spot = data.index('máy lạnh'.encode('utf-8'))
data[spot : spot + 3] = b'XYZ'
product.write_bytes(bytes(data))
os.utime(product, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
check(
    'tiền đề: size và mtime giữ nguyên',
    (product.stat().st_size, product.stat().st_mtime_ns)
    == (stat_before.st_size, stat_before.st_mtime_ns),
)
world.at(world.due(goal.id))
check(
    'cùng metadata mà bytes khác: nhận ra sửa ngoài luồng, không gọi model',
    world.block(goal.id) == 'source_drift' and world.built == 1,
)
current_ref = R._artifact_ref_of(world.store, P, world.cur(goal.id), BRAIN)
check(
    'nhận diện sản phẩm dựa trên hash của bytes hiện tại',
    current_ref and current_ref != world.store.published(P, goal.id, DELIV)['sha256'],
)

# Góp ý mới trong lúc chờ file sửa tay: kiểm ngay một lần; vẫn còn sửa ngoài luồng thì gác lại.
world = World('drift-fb', FakeEngine([GOOD]))
goal = world.goal(budget=8, **MAINTAIN)
world.tick()
write(DELIV, '# Sample\n\nSửa tay.\n')
world.at(world.due(goal.id))
recheck_due = world.due(goal.id)
world.feedback(goal.id, 'goal_fit_confirmed', key='fb-dr')
first_due = world.due(goal.id)
rows_before = len(world.log(goal.id))
world.tick()
check(
    'góp ý khi đang chờ file: thức đúng một lần để kiểm, rồi lịch quay về drift_recheck, không lượt nào',
    first_due <= time.time() + 1
    and len(world.log(goal.id)) == rows_before + 1
    and world.due(goal.id) == recheck_due
    and world.built == 1,
)
world.reopen()
check('khởi động lại khi đang chờ file: góp ý không mất', world.waiting(goal.id, 'feedback'))

# ---- Lịch người dùng hẹn ----

world = World('user-sched', FakeEngine([HALF, HALF]))
goal = world.goal(budget=8)
world.tick()
world.drop_retries(goal.id)
user_wake = {'kind': 'user_schedule', 'at': T0 + 3600, 'ref': 'us-1'}
for _ in range(2):
    asyncio.run(R.advance(goal.id, dict(user_wake), world.deps))
check(
    'gửi lại cùng một lịch hẹn: không bị nhân đôi',
    sum(1 for r in world.reasons(goal.id) if r['code'] == 'user_schedule') == 1,
)
world.timer(goal.id, 'review', T0 + 30)
world.at(T0 + 30)
check(
    'hẹn sau 1 giờ, lần thức ở giây 30 chỉ để kiểm: không gọi model, không phục vụ lịch hẹn',
    world.built == 1
    and any(
        r['code'] == 'user_schedule' and r['state'] == 'pending' for r in world.reasons(goal.id)
    )
    and 'user_schedule' not in world.log(goal.id)[-1]['codes'],
)
check('lịch vật lý vẫn ở mốc hẹn, không bị kéo sớm', world.due(goal.id) == T0 + 3600)
world.reopen()
check('khởi động lại: giờ hẹn giữ nguyên', world.due(goal.id) == T0 + 3600)
world.at(T0 + 3600)
check('tới giờ hẹn: mở lượt (còn hạn mức, trạng thái cho phép)', world.built == 2)

# Chờ bàn giao trong khi lần thử lại cũ đã quá giờ: lịch là hẹn chờ bàn giao, lần thử lại không thắng.
world = World('handoff', FakeEngine([HALF]))
goal = world.goal(budget=8)
world.tick()
with patch.object(R, '_handoff_gate', lambda goal, deps: 'pending'):
    world.at(T0 + 900)
    handoff_due = world.due(goal.id)
    check(
        'chờ bàn giao: lịch là hẹn handoff_wait 30 giây, lần thử lại cũ không thắng',
        handoff_due == T0 + 900 + POLICY['HANDOFF_POLL_S']
        and world.waiting(goal.id, 'retry_not_met')
        and world.built == 1,
    )
world.at(handoff_due)
check('bàn giao xong: lần thử lại quá giờ được xét đúng một lần', world.built == 2)

# ---- Hiệu năng ----


def park_review(world, goal_ids, due):
    for goal_id in goal_ids:
        world.timer(goal_id, 'review', due)


world = World('perf', FakeEngine([GOOD]))
many = [world.goal(budget=2, path=f'Inbox/perf-{i}.md') for i in range(40)]
for gx in many:
    world.quiet(gx.id)
park_review(world, [gx.id for gx in many], T0 + DAY)
park_review(world, [gx.id for gx in many[:3]], T0)
files_read = []
real_read_bytes, real_read_text = Path.read_bytes, Path.read_text


def counting_read_bytes(self):
    files_read.append(str(self))
    return real_read_bytes(self)


def counting_read_text(self, *args, **kwargs):
    files_read.append(str(self))
    return real_read_text(self, *args, **kwargs)


Path.read_bytes, Path.read_text = counting_read_bytes, counting_read_text
try:
    taken = world.tick(limit=3)
finally:
    Path.read_bytes, Path.read_text = real_read_bytes, real_read_text
untouched = [path for path in files_read if any(f'perf-{i}.md' in path for i in range(3, 40))]
check(
    '200 lịch chưa tới hạn (ở đây là 40): một nhịp không đọc file nào của mục tiêu chưa tới hạn',
    taken == 3 and not untouched,
)

world = World('perf-limit', FakeEngine([GOOD]))
queue = [world.goal(budget=2, path=f'Inbox/q-{i}.md') for i in range(10)]
for position, gx in enumerate(queue):
    world.quiet(gx.id)
    world.timer(gx.id, 'review', T0 + position)
world.clock.t = T0 + 20
counts = [world.tick(limit=3)]
first_three = [gx.id for gx in queue if world.log(gx.id)]
counts += [world.tick(limit=3) for _ in range(3)]
check(
    f'10 lịch cùng tới hạn: mỗi nhịp đúng 3, xong trong 4 nhịp ({counts})', counts == [3, 3, 3, 1]
)
check(
    'nhận theo thứ tự due_at (cũ nhất trước), không để mục nào đói',
    first_three == [gx.id for gx in queue[:3]] and all(world.log(gx.id) for gx in queue),
)

# Trễ event loop khi nhịp xử lý 3 mục tiêu có file 1 MB.
world = World('perf-loop', FakeEngine([GOOD]))
big_text = '# Sample\n\nBáo cáo quý, máy lạnh.\n' + ('x' * 1_000_000)
for i in range(3):
    gx = world.goal(budget=2, path=f'Inbox/big-{i}.md', **MAINTAIN)
    write(f'Inbox/big-{i}.md', big_text)
    world.quiet(gx.id)
    world.timer(gx.id, 'review', T0)


async def worst_loop_lag():
    worst = [0.0]
    stop = asyncio.Event()

    async def probe():
        while not stop.is_set():
            before = time.perf_counter()
            await asyncio.sleep(0.005)
            worst[0] = max(worst[0], time.perf_counter() - before - 0.005)

    probe_task = asyncio.create_task(probe())
    await asyncio.sleep(0.02)
    await R.tick(world.store, world.clock(), lambda b: world.deps, limit=3)
    stop.set()
    await probe_task
    return worst[0]


lag = asyncio.run(worst_loop_lag())
check(
    f'trễ event loop khi nhịp đọc 3 file 1 MB: {lag * 1000:.1f} ms < 50 ms (đo trong môi trường test)',
    lag < 0.05,
)


# Số câu SQLite mỗi lần thức không tăng theo số mục tiêu.
def statements_per_wake(goal_count):
    world = World(f'perf-sql-{goal_count}', FakeEngine([GOOD]))
    goals = [world.goal(budget=2, path=f'Inbox/s-{goal_count}-{i}.md') for i in range(goal_count)]
    for gx in goals:
        world.quiet(gx.id)
    park_review(world, [gx.id for gx in goals], T0 + DAY)
    world.timer(goals[0].id, 'review', T0)
    counter = [0]
    open_conn = world.store._conn

    def traced_conn():
        conn = open_conn()
        conn.set_trace_callback(lambda statement: counter.__setitem__(0, counter[0] + 1))
        return conn

    world.store._conn = traced_conn
    world.tick()
    return counter[0]


few, lots = statements_per_wake(5), statements_per_wake(30)
check(
    f'số câu SQLite mỗi lần thức không tăng theo số mục tiêu ({few} so với {lots})', lots <= few + 2
)

# ---- Review mã vòng 1 (50c355f1) ----
# Ca tái hiện của reviewer (`PR-593-A2-code-50c355f1-checks.py`) đã thành kỳ vọng đúng.

# P1-1: trần thử lại không phụ thuộc vào sổ thức.
world = World('rv-logfail', FakeEngine(events=ENGINE_ERROR))
goal = world.goal(budget=10)
real_log_wake = world.store.log_wake
log_failures = {'n': 0}


def log_wake_fails_once(*args, **kwargs):
    if log_failures['n'] == 0:
        log_failures['n'] += 1
        raise sqlite3.OperationalError('lỗi ghi sổ thức chèn một lần')
    return real_log_wake(*args, **kwargs)


world.store.log_wake = log_wake_fails_once
world.run_until(goal.id, T0 + 3 * DAY)
check(
    'ghi sổ thức lỗi một lần: vẫn đúng 3 lượt lỗi',
    log_failures['n'] == 1 and world.built == 3 and len(world.works(goal.id, status='failed')) == 3,
)

world = World('rv-gap', FakeEngine(events=ENGINE_ERROR))
goal = world.goal(budget=10)
world.tick()
agent_intent = R._agent_intent(world.cur(goal.id), world.deps)
gap_action = world.store.begin_action(
    P,
    goal.id,
    1,
    'work',
    lease_until=T0 + 5,
    now=T0,
    intent={'prompt_kind': 'work', **agent_intent},
)
world.store.finish_action(
    P, gap_action['id'], 'failed', {'error_code': 'upstream', 'status': 'failed'}
)
check(
    'chết giữa receipt và kết sổ: lượt lỗi vẫn được tính (gấp bảo thủ)',
    world.chain(goal.id).fails == 2,
)
world.reopen()
world.clock.t = T0 + 10
world.run_until(goal.id, T0 + 3 * DAY)
check(
    'chết giữa receipt và kết sổ, khởi động lại: tổng cộng không quá 3 lượt lỗi',
    len(world.works(goal.id, status='failed')) == 3,
)

world = World('rv-trim', FakeEngine(events=ENGINE_ERROR))
goal = world.goal(budget=10)
world.tick()
fails_before = world.chain(goal.id).fails
for i in range(250):
    world.store.log_wake(
        P, goal.id, {'revision': 1, 'wake_kind': 'observe', 'decision': 'observe', 'at': T0 + i + 1}
    )
world.reopen()
check(
    'hơn 200 lần quan sát rồi mở lại kho: số lỗi giữ nguyên',
    fails_before == 1 and world.chain(goal.id).fails == 1 and len(world.log(goal.id)) == 200,
)

world = World('rv-progress', FakeEngine([HALF, HALF, GOOD]))
goal = world.goal(budget=10)
world.tick()
world.at(T0 + 900)
chain_before = world.chain(goal.id)
world.agent_off()
world.agent_on()
world.tick()
world.reopen()
chain_after = world.chain(goal.id)
check(
    'bật lại trợ lý rồi mở lại kho: mốc tiến bộ và chuỗi bế tắc không bị đặt lại',
    chain_before.best == 1
    and chain_before.stall == 1
    and (chain_after.best, chain_after.stall) == (chain_before.best, chain_before.stall),
)

# P1-2: tạm dừng, tắt, mất theo dõi, bật lại: quan sát được dựng lại, kể cả qua khởi động lại.
for restart in (False, True):
    world = World(f'rv-pause-observe-{restart}')
    write('Inbox/protect.md', 'Sample')
    goal = world.goal(guards=keeps_sample('Inbox/protect.md', 'Giữ Sample'), **MAINTAIN)
    world.tick()
    built_before = world.built
    world.store.set_paused(OWNER, goal.id, True)
    world.agent_off()
    world.at(world.due(goal.id, 'observe'))
    lost_ok = (
        world.due(goal.id, 'observe') is None and world.view(goal.id)['observe']['state'] == 'lost'
    )
    if restart:
        world.reopen()
    woke = world.agent_on()
    if restart:
        world.reopen()
    write('Inbox/protect.md', 'BROKEN')
    world.run_until(goal.id, world.clock.t + 2 * DAY)
    suffix = ' (có khởi động lại)' if restart else ''
    check(
        f'tạm dừng rồi tắt, bật lại{suffix}: dựng lại quan sát, báo guard, không gọi model, vẫn tạm dừng',
        lost_ok
        and woke == 1
        and world.outbox(goal.id, 'goal.guard') == 1
        and world.built == built_before
        and world.cur(goal.id).paused
        and world.block(goal.id) == 'guard',
    )

world = World('rv-latched')
write('Inbox/protect2.md', 'Sample')
protect2 = keeps_sample('Inbox/protect2.md', 'Giữ Sample')
goal = world.goal(guards=protect2, **MAINTAIN)
world.tick()
write('Inbox/protect2.md', 'BROKEN')
world.at(world.due(goal.id, 'observe'))
world.agent_off()
world.agent_on()
check(
    'đối chứng: guard đã chốt không tự mở khi bật lại trợ lý',
    world.block(goal.id) == 'guard'
    and world.due(goal.id, 'observe') is None
    and world.view(goal.id)['observe']['state'] == 'stopped',
)
other_world = World('rv-view-sched')
other_goal = other_world.goal(guards=protect2, **MAINTAIN)
other_world.store.supersede_timers(P, other_goal.id, ('observe',))
other_world.store.recompute_wake(P, other_goal.id)
check(
    'thẻ: đang bật mà không có lịch quan sát thì không hiện như đang theo dõi',
    other_world.view(other_goal.id)['observe']
    == {'state': 'lost', 'next_at': None, 'lost_reason': 'not_scheduled'},
)

# P2-1: lỗi của revision cũ không chặn revision mới.
for label, events, at_query in (
    ('lỗi cuối của trần', ENGINE_ERROR, 3),
    ('lỗi đầu', ENGINE_ERROR, 1),
):
    world = World(f'rv-rev-{at_query}-{label}', FakeEngine(events=events))
    goal = world.goal(budget=10)

    def revise_at_query(world=world, goal=goal, at_query=at_query):
        if world.engine.queries == at_query:
            world.revise(goal.id, 99_100 + at_query)

    world.engine.on_query = revise_at_query
    world.run_until(goal.id, T0 + 600 if at_query == 1 else T0 + 3 * DAY, max_wakes=at_query + 2)
    current = world.cur(goal.id)
    second_rev = world.works(goal.id, revision=2)
    check(
        f'đổi revision trong {label}: revision mới vẫn được làm, không bị lỗi cũ chặn',
        current.revision == 2
        and len(second_rev) >= 1
        and not world.waiting(goal.id, 'revised')
        and R._chain(world.store, P, current).fails
        <= len([a for a in second_rev if a['status'] == 'failed']),
    )

# Lỗi cố định (engine không dựng được) đúng lúc revision đổi: dựng engine là lúc lượt đang chạy.
world = World('rv-rev-fixed', FakeEngine([GOOD]))
goal = world.goal(budget=10)
factory_calls = {'n': 0}


def build_fails_while_revising(system_prompt, tag, world=world, goal=goal):
    factory_calls['n'] += 1
    if factory_calls['n'] == 1:
        world.revise(goal.id, 99_150)
        return None, {'blocked': 'engine_build'}
    world.built += 1
    return world.engine, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}


world.swap_factory(build_fails_while_revising)
world.tick()
state_after_fixed = world.state(goal.id)
world.tick()
check(
    'đổi revision trong lượt lỗi cố định: revision mới không bị lỗi cũ gác, được làm và đạt',
    state_after_fixed.get('run_state') != 'blocked'
    and world.built == 1
    and world.cur(goal.id).revision == 2
    and world.status(goal.id) == 'succeeded',
)

world = World('rv-rev-cleanup', FakeEngine([HALF, HALF, GOOD]))
goal = world.goal(budget=10)
world.tick()


def revise_on_second_query():
    if world.engine.queries == 2:
        world.revise(goal.id, 99_200)
        world.store.add_timer(
            P, goal.id, 'retry_not_met', world.clock() + 50, world.clock()
        )  # nghĩa vụ của revision mới


world.engine.on_query = revise_on_second_query
world.at(T0 + 900)
check(
    'dọn hẹn thử lại của lượt cũ không đụng nghĩa vụ của revision mới; không đăng đầu ra cũ',
    any(r['code'] == 'retry_not_met' and r['revision'] == 2 for r in world.reasons(goal.id))
    and world.waiting(goal.id, 'revised')
    and world.store.published(P, goal.id, DELIV)['sha256']
    == hashlib.sha256(HALF.encode()).hexdigest(),
)


# P2-2: pha trước và pha sau lời gọi engine chạy ngoài event loop.
def slowed(original, threads, delay=0.16):
    def wrapper(*args, **kwargs):
        threads.append(threading.current_thread().name)
        time.sleep(delay)
        return original(*args, **kwargs)

    return wrapper


async def widest_timer_gap(world, goal_id):
    gaps = []
    done = [False]

    async def timer():
        last = time.perf_counter()
        while not done[0]:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    timer_task = asyncio.create_task(timer())
    await world.wake_now(goal_id)
    done[0] = True
    await timer_task
    return max(gaps)


for slow in ('finish_action', 'evidence'):
    world = World(f'rv-loop-{slow}', FakeEngine([GOOD]))
    goal = world.goal()
    threads = []
    if slow == 'finish_action':
        world.store.finish_action = slowed(world.store.finish_action, threads)
    else:
        shelf = world.deps.evidence
        shelf.put = slowed(shelf.put, threads)
    gap = asyncio.run(widest_timer_gap(world, goal.id))
    check(
        f'ghi {slow} chậm 160 ms: không chạy trên luồng chính, timer giãn dưới 60 ms ({gap * 1000:.0f} ms)',
        threads
        and 'MainThread' not in threads
        and gap < 0.06
        and world.status(goal.id) == 'succeeded',
    )

# Huỷ lần thức ở pha sau: khoá lượt chỉ được nhả khi pha sau đã ghi xong, không ghi trùng.
world = World('rv-cancel', FakeEngine([GOOD]))
goal = world.goal()
real_finish = world.store.finish_action
timeline = []


def finish_slowly(*args, **kwargs):
    timeline.append('post_start')
    time.sleep(0.3)
    result = real_finish(*args, **kwargs)
    timeline.append('post_end')
    return result


world.store.finish_action = finish_slowly
real_release = world.store.release_lease


def note_release(*args, **kwargs):
    timeline.append('release')
    return real_release(*args, **kwargs)


world.store.release_lease = note_release


async def cancel_during_post():
    task = asyncio.create_task(world.wake_now(goal.id))
    while 'post_start' not in timeline:
        await asyncio.sleep(0.01)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


asyncio.run(cancel_during_post())
work_acts = world.works(goal.id)
check(
    'huỷ giữa pha sau: nhả khoá sau khi pha sau ghi xong, không ghi trùng, không mất lượt',
    timeline.index('post_end') < timeline.index('release')
    and len(work_acts) == 1
    and work_acts[0]['status'] == 'succeeded'
    and world.built == 1,
)

# ---- Review mã vòng 2 (d1f64b46): huỷ lần thức ----
# Ca tái hiện của reviewer (`PR-593-A2-d1f64b46-checks.py`) đã thành kỳ vọng đúng. Event loop và luồng phụ đồng bộ bằng
# threading.Event, không trông vào thời gian may rủi.


async def settles_early(task, order, window=0.5):
    """Trong lúc luồng phụ còn bị giữ, tác vụ có xong hay nhả khoá không. Mã đúng thì KHÔNG (hết cả cửa sổ); mã sai thì
    xảy ra ngay khi lời huỷ tới, nên một cửa sổ có hạn là đủ để bắt."""
    until = time.monotonic() + window
    while time.monotonic() < until:
        if task.done() or 'lease_released' in order:
            return True
        await asyncio.sleep(0.01)
    return False


async def wait_event(event, timeout=10.0):
    until = time.monotonic() + timeout
    while not event.is_set():
        assert time.monotonic() < until, 'hết giờ chờ luồng phụ'
        await asyncio.sleep(0.005)


async def outcome(task):
    try:
        await task
        return 'returned'
    except asyncio.CancelledError:
        return 'cancelled'


# Huỷ trong lúc ghi đầu ra sau model: chờ ghi xong, lưu receipt, rồi mới nhả khoá.
world = World('rv2-cancel-write', FakeEngine([GOOD]))
goal = world.goal()
entered, allow, finished = threading.Event(), threading.Event(), threading.Event()
order = []
real_replace = R.os.replace


def replace_slowly(src, dst):
    if Path(dst).parent == Path(goal.output_root) and str(dst).endswith('.md'):
        order.append('write_started')
        entered.set()
        assert allow.wait(10)
        result = real_replace(src, dst)
        order.append('write_finished')
        finished.set()
        return result
    return real_replace(src, dst)


world.trace_release(order)


async def cancel_while_writing():
    task = asyncio.create_task(world.wake_now(goal.id))
    await wait_event(entered)
    task.cancel()
    early = await settles_early(task, order)
    allow.set()
    return early, await outcome(task)


with patch.object(R.os, 'replace', replace_slowly):
    early, got = asyncio.run(cancel_while_writing())
work_acts = world.works(goal.id)
check(
    'huỷ khi đang ghi đầu ra: không nhả khoá trước khi ghi xong; báo huỷ cho người gọi',
    not early
    and got == 'cancelled'
    and order.index('write_finished') < order.index('lease_released'),
)
check(
    'huỷ khi đang ghi đầu ra: receipt đã lưu (action succeeded, không còn running), một lượt model, không trả lượt',
    len(work_acts) == 1
    and work_acts[0]['status'] == 'succeeded'
    and world.built == 1
    and world.cur(goal.id).calls_used == 1
    and world.status(goal.id) == 'succeeded',
)

# Huỷ trong lúc chuẩn bị (pha chỉ có code, đã giữ khoá): nhận lại kết quả, nhả khoá, không gọi model.
world = World('rv2-cancel-prepare', FakeEngine([GOOD]))
goal = world.goal()
entered, allow, finished = threading.Event(), threading.Event(), threading.Event()
order = []
real_wake_work = R._wake_work


def wake_work_slowly(*args):
    entered.set()
    assert allow.wait(10)
    try:
        return real_wake_work(*args)
    finally:
        finished.set()


world.trace_release(order)


async def cancel_while_preparing():
    task = asyncio.create_task(world.wake_now(goal.id))
    await wait_event(entered)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # huỷ thêm lần nữa khi pha chuẩn bị còn chạy
    allow.set()
    return await outcome(task)


with patch.object(R, '_wake_work', wake_work_slowly):
    got = asyncio.run(cancel_while_preparing())
next_claim = world.store.claim_lease(P, goal.id, 'lan-sau', world.clock() + 30, world.clock())
check(
    'huỷ khi đang chuẩn bị (kể cả huỷ lặp): nhả khoá đúng một lần, lần sau nhận được, không gọi model',
    got == 'cancelled' and order.count('lease_released') == 1 and next_claim and world.built == 0,
)
world.store.release_lease(P, goal.id, 'lan-sau')
check(
    'huỷ khi đang chuẩn bị: lý do created vẫn chờ, việc không mất',
    world.waiting(goal.id, 'created') and world.cur(goal.id).calls_used == 0,
)
world.tick()
check(
    'huỷ khi đang chuẩn bị: lần thức sau làm đúng một lượt',
    world.built == 1 and world.status(goal.id) == 'succeeded',
)

# Huỷ ngay sau pha trước (đã ghi ý định, chưa gọi model): huỷ lượt, trả lượt, trả lý do.
world = World('rv2-cancel-pre', FakeEngine([GOOD]))
goal = world.goal()
entered, allow = threading.Event(), threading.Event()
real_work_pre = R._work_pre


def work_pre_then_hold(*args):
    result = real_work_pre(*args)
    entered.set()
    assert allow.wait(10)
    return result


async def cancel_after_pre():
    task = asyncio.create_task(world.wake_now(goal.id))
    await wait_event(entered)
    task.cancel()
    allow.set()
    return await outcome(task)


with patch.object(R, '_work_pre', work_pre_then_hold):
    got = asyncio.run(cancel_after_pre())
work_acts = world.works(goal.id)
check(
    'huỷ sau pha trước, trước lời gọi engine: action not_run, trả lượt, lý do về chờ, không gọi model',
    got == 'cancelled'
    and world.built == 0
    and len(work_acts) == 1
    and work_acts[0]['status'] == 'cancelled'
    and work_acts[0]['receipt'].get('error_code') == 'not_run'
    and world.cur(goal.id).calls_used == 0
    and world.waiting(goal.id, 'created')
    and world.chain(goal.id).fails == 0,
)
world.tick()
check(
    'huỷ sau pha trước: lần thức sau làm đúng một lượt',
    world.built == 1 and world.status(goal.id) == 'succeeded',
)

# Huỷ trong lúc gọi engine: model có thể đã chạy nên không trả lượt; kết sổ như một lượt lỗi, vẫn có đường thử lại.
world = World('rv2-cancel-engine', FakeEngine([GOOD]))
goal = world.goal(budget=6)


class HangingEngine(FakeEngine):
    async def query(self, prompt):
        self.queries += 1
        await asyncio.sleep(30)
        yield {'type': 'final', 'content': GOOD}


world.engine = HangingEngine()
order = []
world.trace_release(order)


async def cancel_during_engine():
    task = asyncio.create_task(world.wake_now(goal.id))
    while world.engine.queries == 0:
        await asyncio.sleep(0.005)
    task.cancel()
    return await outcome(task)


got = asyncio.run(cancel_during_engine())
work_acts = world.works(goal.id)
check(
    'huỷ trong lúc gọi engine: receipt lỗi `cancelled`, không trả lượt, tính một lượt lỗi, có hẹn thử lại, nhả khoá',
    got == 'cancelled'
    and len(work_acts) == 1
    and work_acts[0]['status'] == 'failed'
    and work_acts[0]['receipt'].get('error_code') == 'cancelled'
    and world.cur(goal.id).calls_used == 1
    and world.chain(goal.id).fails == 1
    and world.waiting(goal.id, 'error_retry')
    and order.count('lease_released') == 1,
)

# Huỷ lặp khi đang dọn (nhả khoá chạy ở luồng phụ): việc dọn vẫn chạy hết, khoá nhả đúng một lần.
world = World('rv2-cancel-cleanup', FakeEngine([GOOD]))
goal = world.goal()
entered, allow = threading.Event(), threading.Event()
order = []
real_finish_wake = R._finish_wake


def finish_wake_slowly(*args):
    entered.set()
    assert allow.wait(10)
    result = real_finish_wake(*args)
    order.append('cleanup_done')
    return result


world.trace_release(order)


async def cancel_during_cleanup():
    task = asyncio.create_task(world.wake_now(goal.id))
    await wait_event(entered)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0)
    early = await settles_early(task, [])
    allow.set()
    return await outcome(task), early


with patch.object(R, '_finish_wake', finish_wake_slowly):
    got, early = asyncio.run(cancel_during_cleanup())
check(
    'huỷ lặp trong lúc dọn: không xong trước khi dọn xong, khoá nhả đúng một lần, kết quả lượt giữ nguyên',
    got == 'cancelled'
    and not early
    and order == ['lease_released', 'cleanup_done']
    and world.status(goal.id) == 'succeeded'
    and world.store.claim_lease(P, goal.id, 'x', world.clock() + 5, world.clock()),
)


# ---- Review mã vòng 3 (f7cbab4c): lỗi của một pha không che lời huỷ ----
async def thread_runner_case(fail: bool, cancels: int):
    """Bộ chạy luồng phụ khi thành công hoặc lỗi, với 0, 1 hoặc nhiều lời huỷ."""
    entered, allow = threading.Event(), threading.Event()

    def work():
        entered.set()
        assert allow.wait(10)
        if fail:
            raise OSError('ghi hỏng')
        return 'xong'

    task = asyncio.create_task(R._thread_done(work))
    await wait_event(entered)
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0)
    early = await settles_early(task, [], window=0.2)
    allow.set()
    try:
        return early, ('ok', await task)
    except R._CancelledWith as c:
        return early, ('cancelled_with', c.value, type(c.error).__name__ if c.error else None)
    except asyncio.CancelledError:
        return early, ('cancelled',)
    except OSError as e:
        return early, ('error', str(e))


def expected_runner_result(fail, cancels):
    if cancels == 0:
        return ('error', 'ghi hỏng') if fail else ('ok', ('xong', False))
    return ('cancelled_with', None, 'OSError') if fail else ('ok', ('xong', True))


for fail in (False, True):
    for cancels in (0, 1, 3):
        early, got = asyncio.run(thread_runner_case(fail, cancels))
        kind = 'lỗi' if fail else 'thành công'
        expectation = 'giữ cả lời huỷ lẫn lỗi' if fail and cancels else 'đúng kết quả'
        check(
            f'bộ chạy luồng phụ: {kind}, huỷ {cancels} lần: chờ pha xong, {expectation}',
            not early and got == expected_runner_result(fail, cancels),
        )

# Tái hiện: huỷ tick khi mục tiêu đầu đang ghi đầu ra, và lần ghi đó lỗi.
for cancel in (True, False):
    world = World(f'rv3-tick-{cancel}', FakeEngine([GOOD]))
    first_goal = world.goal(path='Inbox/rv3-a.md')
    other_goal = world.goal(path='Inbox/rv3-b.md')
    entered, allow = threading.Event(), threading.Event()
    order = []
    real_replace = R.os.replace

    def replace_breaks(src, dst, first_goal=first_goal, real_replace=real_replace):
        if Path(dst).parent == Path(first_goal.output_root) and str(dst).endswith('.md'):
            entered.set()
            assert allow.wait(10)
            raise OSError('ổ đĩa lỗi khi ghi đầu ra')
        return real_replace(src, dst)

    world.trace_release(order)

    async def tick_with_failing_write(cancel=cancel, world=world):
        task = asyncio.create_task(
            R.tick(world.store, world.clock(), lambda b: world.deps, limit=5)
        )
        await wait_event(entered)
        if cancel:
            task.cancel()
        allow.set()
        try:
            return ('returned', await task)
        except asyncio.CancelledError:
            return ('cancelled',)

    with patch.object(R.os, 'replace', replace_breaks):
        got = asyncio.run(tick_with_failing_write())
    first_acts = world.works(first_goal.id)
    second_acts = world.works(other_goal.id)
    if cancel:
        check(
            'huỷ tick khi ghi đầu ra lỗi: tick báo huỷ, không xử lý mục tiêu thứ hai, tổng cộng một lượt engine',
            got == ('cancelled',)
            and world.built == 1
            and not second_acts
            and world.waiting(other_goal.id, 'created'),
        )
        check(
            'huỷ tick khi ghi đầu ra lỗi: lỗi write_failed được lưu, lượt đã dùng vẫn là 1, khoá mục tiêu đầu đã nhả',
            len(first_acts) == 1
            and first_acts[0]['status'] == 'failed'
            and first_acts[0]['receipt'].get('error_code') == 'write_failed'
            and world.cur(first_goal.id).calls_used == 1
            and order.count('lease_released') == 1
            and world.store.claim_lease(P, first_goal.id, 'sau', world.clock() + 5, world.clock()),
        )
    else:
        check(
            'đối chứng, cùng lỗi ghi mà không huỷ: lỗi ghi thông thường, tick làm tiếp mục tiêu thứ hai',
            got[0] == 'returned'
            and got[1] == 2
            and world.built == 2
            and len(first_acts) == 1
            and first_acts[0]['receipt'].get('error_code') == 'write_failed'
            and world.waiting(first_goal.id, 'error_retry')
            and len(second_acts) == 1
            and second_acts[0]['status'] == 'succeeded',
        )

# ---- Kiểm tích hợp (sau review đạt ở b5975b7e) ----
# Soi dữ liệu thẻ trên sandbox thấy hẹn `recovery` của hành động ĐĂNG còn chờ ở nghĩa vụ thử lại. Hẹn phục hồi của một
# hành động không phải lượt việc chỉ được đối soát bằng code, không bao giờ là một lần thử lại tự động.
world = World('int-publish-recovery', FakeEngine([GOOD]))
goal = world.goal(**MAINTAIN)
world.tick()
check(
    'sau khi đăng: không còn lý do thử lại tự động nào đang chờ (hẹn phục hồi của hành động đăng chỉ để kiểm)',
    not any(HB.classify(r['code']) == HB.AUTO for r in world.reasons(goal.id))
    and any(
        r['code'] == 'action_recovery' and r['state'] != 'pending'
        for r in world.reasons(goal.id, None)
    ),
)
world = World('int-publish-blocked', FakeEngine(['Báo cáo quý, máy lạnh, mất tiêu đề.\n', GOOD]))
goal = world.goal(budget=8, guards=keeps_sample())
write(DELIV, '# Sample\n\nBản cũ.\n')
world.tick()
built_first = world.built
for k in range(1, 25):
    world.at(T0 + 30 * k)
check(
    'bản mới làm sai guard (không đăng): không gọi lại model trước mốc thử lại 15 phút',
    built_first == 1 and world.built == 1,
)

# ---- Sao lưu và nâng cấp ----
old_db = Path(STATE_DIR) / 'pre-a2.sqlite3'
with sqlite3.connect(str(old_db)) as conn:
    conn.executescript(RS._SCHEMA.split('CREATE TABLE IF NOT EXISTS wake_reasons')[0])
    for table, column, decl in RS._ADDED_COLUMNS:
        present = {row[1] for row in conn.execute(f'PRAGMA table_info({table})').fetchall()}
        if column not in present:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
    conn.execute(
        'INSERT INTO goals(id,brain_id,owner,revision,status,session_id,request_ref,idempotency_key,output_root,'
        "budget_calls,calls_used,paused,created_at,updated_at) VALUES('g_old','b','o',1,'active','','','k','/tmp',"
        '4,0,0,1,1)'
    )
    conn.execute(
        "INSERT INTO goal_events(goal_id,revision,kind,source,payload_json,by,created_at) VALUES('g_old',1,"
        "'feedback.outcome_rejected','owner','{}','owner:o',2)"
    )
RS.GoalStore(old_db)
check('nâng lên A2: chép bản sao pre-a2 đúng một lần', Path(str(old_db) + '.pre-a2.bak').is_file())
with sqlite3.connect(str(old_db)) as conn:
    rebuilt = sorted(
        row[0] for row in conn.execute("SELECT code FROM wake_reasons WHERE goal_id='g_old'")
    )
check(
    'nâng lên A2: dựng lại lý do created và feedback từ goal_events',
    rebuilt == ['created', 'feedback'],
)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
