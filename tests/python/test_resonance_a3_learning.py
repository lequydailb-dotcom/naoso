"""Resonance A3: học có kiểm chứng, chạy trên mã thật.

    python tests/run.py resonance_a3_learning -v

Dùng kho SQLite thật (`GoalStore`), `advance`, `tick`, cổng quyền thật của A1, nhịp tim A2 và phép thử M5 thật; chỉ
engine là GIẢ (có đếm lượt) và đồng hồ là giả. Không gọi model thật. Ma trận nghiệm thu nằm ở thiết kế
resonance-a3-feedback-learning mục 13 (G*, A*, R1 tới R7). Vòng quay về mã bản cũ thật nằm ở
`test_resonance_a3_rollback.py`; đường API (biên nhận tin báo) nằm ở `test_resonance_a3_api.py`.

Mỗi kịch bản có kho riêng.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-resonance-a3-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import resonance_heartbeat as HB  # noqa: E402
import resonance_learning as L  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402

RA.preapprove()  # A4: chủ dự án cho phép phạm vi ngay sau khi lập (D1); xem _resonance_agent.preapprove

failures = []


def check(name, cond, info=None):
    note = '' if cond or info is None else f'  ({info})'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-a3-')).resolve())
for sub in ('Naota', 'Inbox'):
    (Path(BRAIN) / sub).mkdir(parents=True)
P = RS.Principal('agent', 'naota', BRAIN)
OWNER = RS.Principal('owner', 'owner', BRAIN)
T0 = 1_800_000_000.0
DAY = 86400
DELIV = 'Inbox/a3-viec.md'
QUOTE = 'Viết giúp anh một ghi chú tổng hợp trong Inbox'
USER = QUOTE + ' gồm báo cáo quý và máy lạnh, giữ tiêu đề Sample.'
USER2 = 'Làm lại ghi chú tổng hợp cho tuần sau, vẫn đủ báo cáo quý và máy lạnh, giữ tiêu đề Sample.'
GOOD = '# Sample\n\nBáo cáo quý, máy lạnh. Ghi chú tổng hợp đủ hai việc.\n'
HALF = '# Sample\n\nBáo cáo quý thôi.\n'
NONE = '# Sample\n\nChưa có gì.\n'
MARK = R.METHODS['work.checklist.v1']['addendum'][:40]
PREV = 'Bản hiện có, sửa tiếp'
ENGINE_ERROR = {
    'type': 'final',
    'content': 'upstream overloaded',
    'is_error': True,
    'subtype': 'error',
}
HUMAN_ONLY = [{'description': 'Anh duyệt', 'evaluator': 'human_confirmation'}]
DECIDED = ('active', 'rejected', 'unknown', 'dismissed', 'skipped')


def contract(description, text, path=DELIV):
    return {
        'description': description,
        'evaluator': 'artifact_contract',
        'params': {'path': path, 'must_contain': [text]},
    }


CRIT = [contract('Có báo cáo quý', 'báo cáo quý'), contract('Có máy lạnh', 'máy lạnh')]
GUARD = [contract('Tiêu đề Sample còn giữ', 'Sample')]


def smart(prompt, n):
    """Cách làm mặc định chỉ ra nửa ý, cách "rà đủ ý" ra đủ. Lượt làm sản phẩm (có bản hiện có) theo cùng luật đó."""
    return GOOD if MARK in prompt else HALF


class FakeClock:
    def __init__(self, start=T0):
        self.t = start

    def __call__(self):
        return self.t


class FakeEngine:
    """Engine giả trả lời theo prompt. `fn(prompt, n)` trả văn bản hoặc dict sự kiện lỗi; `on_query(n, prompt)` chạy
    trước khi trả lời."""

    def __init__(self, fn=smart, on_query=None):
        self.fn = fn
        self.on_query = on_query
        self.queries = 0
        self.prompts = []
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.prompts.append(prompt)
        if self.on_query:
            self.on_query(self.queries, prompt)
        reply = self.fn(prompt, self.queries)
        if isinstance(reply, dict):
            yield reply
            return
        yield {'type': 'final', 'content': reply, 'tokens_in': 1, 'tokens_out': 1}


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

    async def __call__(self, goal, kind, text, card='', quiet=False):
        self.sent.append({'goal': goal.id, 'kind': kind, 'text': text, 'quiet': bool(quiet)})
        return True


class World:
    """Một kịch bản: kho riêng, trợ lý đã bật, đồng hồ giả, engine giả."""

    serial = 0

    @classmethod
    def next_id(cls):
        cls.serial += 1
        return cls.serial

    def __init__(self, name, engine=None):
        self.path = Path(STATE_DIR) / f'{name}-{World.next_id()}.sqlite3'
        self.store = RS.GoalStore(self.path)
        self.agent = RA.enable(self.store, BRAIN)
        self.clock = FakeClock()
        self.engine = engine or FakeEngine()
        self.notes = NoteLog()
        self.deps = self.make_deps()

    def make_deps(self):
        def factory(system_prompt, tag):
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

    def reopen(self):
        self.store = RS.GoalStore(self.path)
        self.deps = self.make_deps()

    def goal(self, budget=9, criteria=None, guards=None, user=USER, mode='achieve'):
        proposal = {
            'understanding': 'Ghi chú tổng hợp hai việc trong Inbox',
            'criteria': criteria or CRIT,
            'relevant_quote': QUOTE,
            'horizon': {'kind': 'review', 'at_iso': '2027-02-20T09:00:00+07:00'},
            'stage': 'delivery',
            'mode': mode,
        }
        if guards:
            proposal['guards'] = guards
        message_id = 20_000 + World.next_id()
        context = {
            'principal': P,
            'brain_root': BRAIN,
            'session_id': 's-a3',
            'message_id': message_id,
            'user_text': user,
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
        created = asyncio.run(R.form_goal(R.message_ref('s-a3', message_id), context, no_engine))
        (Path(BRAIN) / DELIV).unlink(missing_ok=True)
        return created

    def revise(
        self, gid, understanding=None, text=None, criteria=None, reason='người dùng nói lại'
    ):
        revision = self.g(gid).revision
        frame = dict(self.store.get_revision(P, gid, revision))
        if understanding is not None:
            frame['understanding'] = understanding
        if criteria is not None:
            frame['criteria'] = criteria
        intent_id = None
        if text is not None:
            intent = self.store.add_intent(
                P, 's-a3', 30_000 + World.next_id(), text, [], relation='replace'
            )
            intent_id = intent['id']
        return self.store.revise(P, gid, revision, frame, reason, intent_id=intent_id)

    def held_goal(self, budget=9, **kwargs):
        """Mục tiêu có revision 2 (cách hiểu và lời nói khác thật, cùng bộ tiêu chí), nên có tình huống giữ riêng."""
        created = self.goal(budget=budget, **kwargs)
        self.revise(created.id, understanding='Ghi chú tổng hợp hai việc cho tuần sau', text=USER2)
        return self.g(created.id)

    def tick(self, limit=5):
        return asyncio.run(R.tick(self.store, self.clock(), lambda b: self.deps, limit=limit))

    def earliest_due(self, gid):
        return min((wake['due_at'] for wake in self.store.wakes(P, gid)), default=None)

    def step(self, gid):
        """Một nhịp ở mốc lịch sớm nhất của mục tiêu (đồng hồ không lùi). Hết lịch thì trả False."""
        due = self.earliest_due(gid)
        if due is None:
            return False
        self.clock.t = max(self.clock.t, due)
        self.tick()
        return True

    def until(self, gid, pred, max_steps=40):
        for _ in range(max_steps):
            if pred():
                return True
            if not self.step(gid):
                break
        return pred()

    def run_days(self, gid, days):
        end = self.clock.t + days * DAY
        for _ in range(400):
            due = self.earliest_due(gid)
            if due is None or due > end:
                break
            self.clock.t = max(self.clock.t, due)
            self.tick()
        self.clock.t = max(self.clock.t, end)

    def g(self, gid):
        return self.store.get(P, gid)

    def lessons(self, gid):
        return self.store.method_lessons(P, gid)

    def lesson(self, gid):
        rows = self.lessons(gid)
        return rows[-1] if rows else None

    def lesson_status(self, gid):
        return (self.lesson(gid) or {}).get('status')

    def holds(self, gid):
        return self.store.holds(P, gid)

    def hold(self, gid):
        rows = self.holds(gid)
        return rows[-1] if rows else None

    def hold_status(self, gid):
        return (self.hold(gid) or {}).get('status')

    def pending(self, gid, code=None):
        return [r for r in self.store.reasons(P, gid) if code is None or r['code'] == code]

    def outbox(self, gid, kind):
        with sqlite3.connect(str(self.path)) as conn:
            rows = conn.execute(
                'SELECT payload_json FROM outbox WHERE goal_id=? AND kind=? ORDER BY id',
                (gid, kind),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def exps(self, gid):
        return self.store.experiments(P, gid)

    def first_exp(self, gid):
        return self.exps(gid)[0]

    def trial_finished(self, gid):
        return bool(self.exps(gid)) and self.exps(gid)[0]['status'] == 'finished'

    def actions(self, gid, kind):
        return [a for a in self.store.actions(P, gid) if a['kind'] == kind]

    def sql(self, query, args=()):
        with sqlite3.connect(str(self.path)) as conn:
            conn.execute(query, args)

    def block_reason(self, gid):
        return (self.store.run_state(P, gid) or {}).get('block_reason')

    def stalled(self, gid):
        return lambda: self.block_reason(gid) == 'stalled'


def write(rel, text):
    target = Path(BRAIN) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8', newline='\n')


def agent_snapshot(store):
    agent_file = Path(BRAIN) / 'agents' / f'{RA.SLUG}.md'
    with sqlite3.connect(str(store.path)) as conn:
        rows = conn.execute(
            'SELECT agent_key, status, enabled, config_version FROM resonance_agents ORDER BY agent_key'
        ).fetchall()
    return hashlib.sha256(agent_file.read_bytes()).hexdigest(), rows


def to_trial_pending(world, gid):
    """Chạy tới lúc bế tắc có đề xuất phép thử đang chờ (chưa chạy phép thử)."""
    world.until(gid, world.stalled(gid))
    return world.lesson(gid)


def to_applied(world, gid):
    """Chạy tới lúc phép thử đã có kết luận (thắng thì đã áp dụng, lượt giữ còn `held`, lý do làm sản phẩm đang chờ)."""
    to_trial_pending(world, gid)
    world.until(gid, lambda: world.lesson_status(gid) in DECIDED)
    return world.lesson(gid)


def until_trial_finished(world, gid):
    world.until(gid, lambda: world.trial_finished(gid))


# ---- Chính sách thuần ----

check(
    'danh sách tin bắt buộc đúng như thiết kế mục 5.1',
    L.MANDATORY_KINDS
    == (
        'goal.guard',
        'goal.monitoring_lost',
        'goal.deadline_passed',
        'goal.publish_conflict',
        'goal.failed',
        'goal.blocked',
        'goal.waiting_human',
        'goal.stalled',
        'goal.discovery_done',
        'goal.method_changed',
    ),
)
SHORT_AND_QUIET = {'notice_detail': 'brief', 'notice_ping': 'quiet'}
check(
    'tin bắt buộc luôn đầy đủ và có chuông, kể cả khi đang dùng bài học rút gọn và tắt chuông',
    all(
        L.presentation_for(kind, SHORT_AND_QUIET) == {'detail': 'full', 'quiet': False}
        for kind in L.MANDATORY_KINDS
    ),
)
check(
    'chỉ goal.succeeded và goal.maintained được rút gọn; chỉ goal.maintained được tắt chuông',
    L.presentation_for('goal.succeeded', SHORT_AND_QUIET) == {'detail': 'brief', 'quiet': False}
    and L.presentation_for('goal.maintained', SHORT_AND_QUIET)
    == {'detail': 'brief', 'quiet': True},
)


def rx(msg, reason='too_long', kind='goal.succeeded', value='down', alive=True, pres='full', at=T0):
    """Một reaction của người dùng trên tin `msg`."""
    return {
        'message': msg,
        'notice_kind': kind,
        'presentation': pres,
        'value': value,
        'reason': reason,
        'alive': alive,
        'updated_at': at,
        'ref': f'reaction:{msg}@1',
    }


def proposed_value(reactions, current=None, now=T0):
    return (L.propose(reactions, current or {}, [], [], now) or {}).get('to_value')


check('bộ học: chỉ một tin Dài quá thì chưa đủ', L.propose([rx('a')], {}, [], [], T0) is None)
check(
    'bộ học: hai tin khác nhau cùng Dài quá thì đề xuất rút gọn',
    proposed_value([rx('a'), rx('b')]) == 'brief',
)
check(
    'bộ học: hai reaction trên CÙNG một tin vẫn chỉ là một tin',
    L.propose([rx('a'), rx('a')], {}, [], [], T0) is None,
)
check(
    'bộ học: reaction mồ côi không được đếm',
    L.propose([rx('a'), rx('b', alive=False)], {}, [], [], T0) is None,
)
check(
    'bộ học: 👎 không kèm lý do và 👍 không mở đề xuất',
    L.propose(
        [rx('a', reason=''), rx('b', reason=''), rx('c', value='up', reason='')], {}, [], [], T0
    )
    is None,
)
check(
    'bộ học: đang có đề xuất chờ cùng khoá thì không đề xuất thêm',
    L.propose([rx('a'), rx('b')], {}, ['notice_detail'], [], T0) is None,
)
check(
    'bộ học: vừa bấm Bỏ qua trong 14 ngày thì không đề xuất lại',
    L.propose(
        [rx('a'), rx('b')],
        {},
        [],
        [{'key': 'notice_detail', 'to_value': 'brief', 'decided_at': T0}],
        T0 + DAY,
    )
    is None,
)
check(
    'bộ học: Khó hiểu trên tin rút gọn thì đề xuất quay về đầy đủ',
    proposed_value([rx('a', reason='unclear', pres='brief')], {'notice_detail': 'brief'}) == 'full',
)
check(
    'bộ học: reaction cũ quá 30 ngày không mở đề xuất',
    L.propose([rx('a', at=T0), rx('b', at=T0)], {}, [], [], T0 + 31 * DAY) is None,
)
check(
    'bộ học: Báo nhiều quá chỉ tính trên tin goal.maintained',
    L.propose([rx('a', 'too_often'), rx('b', 'too_often')], {}, [], [], T0) is None
    and proposed_value(
        [rx('a', 'too_often', 'goal.maintained'), rx('b', 'too_often', 'goal.maintained')]
    )
    == 'quiet',
)
check(
    'ngân sách trọn vòng: đã dùng 3 lượt thì cần hạn mức 9',
    L.full_cycle(9, 3, 0, 4, 4, 1) == (True, '')
    and L.full_cycle(8, 3, 0, 4, 4, 1)[0] is False
    and L.full_cycle(6, 3, 0, 4, 3, 1)[0] is False,
)


def decide(codes, left, **flags):
    return HB.decide(
        [{'code': code} for code in codes],
        attempted=True,
        outcome='not_met',
        left=left,
        chain=HB.Chain(),
        **flags,
    )


check(
    'decide: tin mới thắng lượt làm sản phẩm và phép thử; lượt giữ cho tin mới chạy được khi left=0',
    decide(['method_followup', 'feedback', 'method_trial'], 0, hold_ok=True, trial_ok=True).trigger
    == 'feedback',
)
check(
    'decide: FOLLOWUP trước TRIAL trước AUTO; không đòi phần dư trên lượt dự phòng',
    decide(
        ['retry_not_met', 'method_trial', 'method_followup'], 1, hold_ok=True, trial_ok=True
    ).trigger
    == 'method_followup'
    and decide(['retry_not_met', 'method_trial'], 5, trial_ok=True).action == 'trial',
)
check(
    'decide: lượt giữ không hợp lệ thì FOLLOWUP không mở lượt; phép thử không đủ điều kiện thì không chạy',
    decide(['method_followup', 'method_trial'], 5).action == 'evaluate',
)
# A5 đưa chính sách lên heartbeat.v3 (thêm mã của đội làm và review); các lớp của A3 vẫn như cũ.
check(
    'heartbeat.v3 (A3 thêm v2, A5 thêm v3)',
    HB.POLICY_VERSION == 'heartbeat.v3'
    and HB.classify('method_followup') == HB.FOLLOWUP
    and HB.classify('method_trial') == HB.TRIAL,
)

# ---- Làn M: trọn vòng (R3a) ----

world = World('r3a')
goal = world.held_goal(budget=9)
agent_before = agent_snapshot(world.store)
to_trial_pending(world, goal.id)
proposal_row = world.lesson(goal.id)
check(
    'R3a bế tắc sau 3 lượt việc: có đề xuất phép thử đang chờ kèm lý do method_trial',
    world.engine.queries == 3
    and proposal_row
    and proposal_row['status'] == 'trial_pending'
    and world.pending(goal.id, 'method_trial'),
    (world.engine.queries, proposal_row and proposal_row['status']),
)
pinned_cases = (proposal_row['evidence'].get('cases') or {}).values()
check(
    'R3a đề xuất ghim hash đầu vào của hai tình huống khác nhau',
    len({m['prompt_input_hash'] for m in pinned_cases}) == 2,
)
world.until(goal.id, lambda: world.g(goal.id).status != 'active')
current = world.g(goal.id)
work_acts = world.actions(goal.id, 'work')
trial_acts = world.actions(goal.id, 'trial')
check(
    'R3a phép thử 4 lượt cộng 1 lượt làm sản phẩm: tổng 8 lượt engine, calls_used 8, còn 1 lượt dự phòng',
    world.engine.queries == 8
    and current.calls_used == 8
    and current.budget_calls - current.calls_used == 1,
    (world.engine.queries, current.calls_used),
)
last_prompt = world.engine.prompts[-1]
check(
    'R3a lượt làm sản phẩm dùng cách mới (prompt có phần thêm), sửa trên bản hiện có, mục tiêu đạt',
    MARK in last_prompt and PREV in last_prompt and current.status == 'succeeded',
)
check(
    'R3a lượt làm sản phẩm mang lượt giữ; lượt giữ `used`; bài học `active`',
    work_acts[-1]['intent'].get('hold_id') == world.hold(goal.id)['id']
    and world.hold_status(goal.id) == 'used'
    and world.lesson_status(goal.id) == 'active',
)
check(
    'R3a các action phép thử mang revision hiện tại (2), kể cả tình huống giữ riêng lấy từ revision 1',
    len(trial_acts) == 4 and all(x['revision'] == 2 for x in trial_acts),
)
trial_prompts = world.engine.prompts[3:7]
check(
    'R3a prompt của tình huống giữ riêng dựng từ lời nói ở revision 1',
    sum(1 for text in trial_prompts if USER in text) == 2
    and sum(1 for text in trial_prompts if USER2 in text) == 2,
)
changed = world.outbox(goal.id, 'goal.method_changed')
check(
    'R3a tin method_changed gửi đúng một lần, sau lượt sản phẩm, có kèm kết quả',
    len(changed) == 1 and changed[0].get('result') == 'done' and changed[0].get('verdict') == 'met',
)
check(
    'R3a/A8 việc học không ghi quyền: file trợ lý và sổ đăng ký giữ nguyên',
    agent_snapshot(world.store) == agent_before,
)

# Biến thể: lượt sản phẩm vẫn chưa đạt thì chờ, không tự tiêu thêm (R3e: lịch xem lại là CHECK, không lượt nào).
world = World(
    'r3a-notmet',
    FakeEngine(fn=lambda text, n: GOOD if (MARK in text and PREV not in text) else HALF),
)
goal = world.held_goal(budget=9)
world.until(goal.id, lambda: world.hold_status(goal.id) == 'used')
queries_then = world.engine.queries
world.run_days(goal.id, 30)
check(
    'R3a/R3e lượt sản phẩm chưa đạt: bế tắc lại, 30 ngày sau không thêm lượt nào, còn đúng lượt dự phòng',
    queries_then == 8
    and world.engine.queries == 8
    and world.g(goal.id).calls_used == 8
    and world.g(goal.id).status == 'active'
    and world.outbox(goal.id, 'goal.method_changed')[0].get('verdict') != 'met',
    (queries_then, world.engine.queries),
)

# ---- Làn M: điều kiện và các lần bỏ qua ----

world = World('r3b')
goal = world.held_goal(budget=6)
world.until(goal.id, world.stalled(goal.id))
world.run_days(goal.id, 5)
check(
    'R3b hạn mức mặc định 6: bài học skipped/budget, không thêm lượt, không có phép thử',
    world.lesson_status(goal.id) == 'skipped'
    and world.lesson(goal.id)['status_reason'] == 'budget'
    and world.engine.queries == 3
    and world.g(goal.id).calls_used == 3
    and not world.exps(goal.id),
)

world = World('r3c')
goal = world.goal(budget=9)
world.until(goal.id, world.stalled(goal.id))
world.run_days(goal.id, 2)
check(
    'R3c không có revision trước: skipped/no_holdout, không thêm lượt',
    (world.lesson(goal.id) or {}).get('status_reason') == 'no_holdout'
    and world.engine.queries == 3
    and not world.exps(goal.id),
)

world = World('g7b', FakeEngine(fn=lambda text, n: HALF))
goal = world.held_goal(budget=2)
world.run_days(goal.id, 3)
check(
    'G7b bế tắc vì lượt dự phòng (không phải stalled): không đề xuất, không thêm lượt',
    not world.lessons(goal.id) and world.engine.queries == 1,
)

human_world = World('g7c')
human_goal = human_world.goal(budget=9, criteria=HUMAN_ONLY)
untestable = R._method_proposal(
    human_world.g(human_goal.id), HB.Chain(0, 2, 0, ''), human_world.deps
)
check(
    'G7c revision không có tiêu chí host chấm được: skipped/untestable',
    (untestable or {}).get('status_reason') == 'untestable',
)

# ---- R7: chọn tình huống giữ riêng ----


def trial_cases(world, gid):
    return R.host_trial_cases(world.g(gid), world.deps)


world = World('r7a')
goal = world.goal()
world.revise(goal.id, reason='chỉ đổi lý do sửa')  # cùng khung, cùng ý định: chỉ khác metadata
cases = trial_cases(world, goal.id)
check(
    'R7a revision trước chỉ khác metadata: không chọn, no_holdout',
    cases.get('skip') == 'no_holdout',
)

world = World('r7b')
goal = world.held_goal()
cases = trial_cases(world, goal.id)
check(
    'R7b revision trước khác thật, cùng tiêu chí: được chọn; ghim hash và bản ghi; prompt lấy từ revision cũ',
    not cases.get('skip')
    and cases['items']['cases'][1]['id'] == 'rev1'
    and cases['meta']['rev1']['prompt_input_hash'] != cases['meta']['rev2']['prompt_input_hash']
    and cases['case_goals']['rev1'].understanding == 'Ghi chú tổng hợp hai việc trong Inbox'
    and cases['case_goals']['rev1'].revision == 2
    and USER in cases['items']['cases'][1]['input'],
)

world = World('r7c')
goal = world.held_goal()
world.revise(goal.id, reason='chỉ đổi lý do')  # rev3 giống rev2 về đầu vào
cases = trial_cases(world, goal.id)
check(
    'R7c revision gần nhất chỉ khác metadata, revision cũ hơn khác thật: chọn revision cũ hơn',
    not cases.get('skip') and cases['items']['cases'][1]['id'] == 'rev1',
)

world = World('r7d')
goal = world.goal()
world.revise(goal.id, understanding='Khác hẳn', text=USER2, criteria=[CRIT[0]])
check(
    'R7d revision trước khác bộ tiêu chí host chấm: không chọn',
    trial_cases(world, goal.id).get('skip') == 'no_holdout',
)

# ---- Kết quả thua và chưa rõ ----


def candidate_loses(text, n):
    if MARK in text:
        return NONE
    return GOOD if USER in text and USER2 not in text else HALF


world = World('g4a', FakeEngine(fn=candidate_loses))
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
check(
    'G4a ứng viên tụt ở tình huống giữ riêng: rejected, giữ cách làm, trả lượt giữ (calls 3+4), không tin đổi',
    world.lesson_status(goal.id) == 'rejected'
    and R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.hold_status(goal.id) == 'released'
    and world.g(goal.id).calls_used == 7
    and not world.pending(goal.id, 'method_followup')
    and not world.outbox(goal.id, 'goal.method_changed'),
    (world.lesson_status(goal.id), world.g(goal.id).calls_used),
)
world.run_days(goal.id, 3)
check('G4a về sau không thêm lượt', world.engine.queries == 7)

world = World('g4b', FakeEngine(fn=lambda text, n: ENGINE_ERROR if MARK in text else HALF))
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
check(
    'G4b một bên chưa rõ: unknown, giữ cách làm, trả lượt giữ',
    world.lesson_status(goal.id) == 'unknown'
    and R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.hold_status(goal.id) == 'released'
    and world.first_exp(goal.id)['verdict'] == 'inconclusive',
)

# ---- R1: Bỏ qua và Áp dụng trong giao dịch chốt ----

world = World('r1a')
goal = world.held_goal(budget=9)
lesson_id = to_trial_pending(world, goal.id)['id']
real_finish = world.store.finish_experiment


def dismiss_then_finish(*args, **kwargs):
    # Móc kiểm thử: chạy ĐÚNG sau cổng cuối nằm ngoài giao dịch, ngay trước giao dịch chốt.
    world.store.lesson_decide(OWNER, lesson_id, 'dismiss')
    return real_finish(*args, **kwargs)


world.store.finish_experiment = dismiss_then_finish
until_trial_finished(world, goal.id)
exp = world.first_exp(goal.id)
check(
    'R1a Bỏ qua commit trước giao dịch chốt: giữ cách làm, bài học dismissed, phép thử inconclusive/lesson_dismissed',
    R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.lesson_status(goal.id) == 'dismissed'
    and exp['verdict'] == 'inconclusive'
    and exp['reason'] == 'lesson_dismissed'
    and not exp['applied'],
    exp,
)
check(
    'R1a các lượt đã gọi giữ nguyên (3+4), lượt giữ released, không có lý do method_followup, không tin đổi',
    world.g(goal.id).calls_used == 7
    and world.hold_status(goal.id) == 'released'
    and not world.pending(goal.id, 'method_followup')
    and not world.outbox(goal.id, 'goal.method_changed')
    and world.engine.queries == 7,
)

world = World('r1b')
goal = world.held_goal(budget=9)
applied = to_applied(world, goal.id)
outcome = world.store.lesson_decide(OWNER, applied['id'], 'dismiss', expected_status='trialing')
check(
    'R1b áp dụng commit trước: lệnh Bỏ qua cũ nhận xung đột, trạng thái vẫn active',
    outcome['ok'] is False and outcome['lesson']['status'] == 'active',
)
outcome = world.store.lesson_decide(OWNER, applied['id'], 'revoke')
check(
    'R1b Thu hồi: quay về cách cũ, bài học revoked, lượt giữ released (7), lý do method_followup đã chốt',
    outcome['ok']
    and R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.lesson_status(goal.id) == 'revoked'
    and world.hold_status(goal.id) == 'released'
    and world.g(goal.id).calls_used == 7
    and not world.pending(goal.id, 'method_followup'),
)
world.run_days(goal.id, 3)
check('R1b sau khi thu hồi không chạy lượt sản phẩm', world.engine.queries == 7)
check(
    'R1b thu hồi lần thứ hai không gây lỗi',
    world.store.lesson_decide(OWNER, applied['id'], 'revoke')['ok'] is False,
)

world = World('r1c')
goal = world.held_goal(budget=9)
pending_lesson = to_trial_pending(world, goal.id)
world.store.lesson_decide(OWNER, pending_lesson['id'], 'dismiss')
world.run_days(goal.id, 3)
check(
    'R1c Bỏ qua lúc trial_pending: không phép thử, không giữ lượt, không thêm lượt',
    not world.exps(goal.id)
    and not world.holds(goal.id)
    and world.engine.queries == 3
    and not world.pending(goal.id, 'method_trial'),
)

r1d = {}


def skip_lesson_on_fifth(n, text):
    if n == 5:
        r1d['world'].sql(
            "UPDATE lessons SET status='skipped' WHERE goal_id=? AND lane='method'", (r1d['goal'],)
        )


world = World('r1d', FakeEngine(on_query=skip_lesson_on_fifth))
r1d['world'] = world
goal = world.held_goal(budget=9)
r1d['goal'] = goal.id
to_applied(world, goal.id)
check(
    'R1d bài học bị đổi ngoài luồng giữa hai lượt: dừng ở cổng, CAS chốt thất bại, giữ cách làm',
    R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.first_exp(goal.id)['applied'] is False
    and world.engine.queries == 5
    and world.hold_status(goal.id) == 'released',
    world.engine.queries,
)

# ---- G6: chốt dừng giữa phép thử ----


def mid_trial(name, act, guards=None, prewrite=None):
    """Chạy phép thử, gọi `act(world, gid)` ngay ở lượt engine thứ 4 (sau lượt baseline đầu tiên)."""
    holder = {}

    def on_query(n, text):
        if n == 4:
            act(holder['world'], holder['gid'])

    world = World(name, FakeEngine(on_query=on_query))
    goal = world.held_goal(budget=9, guards=guards)
    holder.update(world=world, gid=goal.id)
    if prewrite:
        write(DELIV, prewrite)
    to_trial_pending(world, goal.id)
    until_trial_finished(world, goal.id)
    return world, goal


world, goal = mid_trial('g6a', lambda w, gid: w.store.set_paused(OWNER, gid, True))
exp = world.first_exp(goal.id)
check(
    'G6a pause sau lượt baseline đầu: dừng, inconclusive/stopped, tính 1 lượt, hoàn 3, trả lượt giữ (calls 4)',
    exp['verdict'] == 'inconclusive'
    and exp['reason'] == 'stopped'
    and world.g(goal.id).calls_used == 4
    and world.engine.queries == 4
    and world.hold_status(goal.id) == 'released'
    and world.lesson_status(goal.id) == 'unknown',
    (exp['reason'], world.g(goal.id).calls_used, world.engine.queries),
)
world, goal = mid_trial('g6b', lambda w, gid: RA.disable(w.store, BRAIN))
check(
    'G6b tắt trợ lý giữa phép thử: dừng, không áp dụng',
    world.first_exp(goal.id)['verdict'] == 'inconclusive'
    and R.effective_method(world.g(goal.id)) == 'work.v1'
    and world.engine.queries == 4,
)
RA.enable(World('reenable').store, BRAIN)
world, goal = mid_trial(
    'g6e', lambda w, gid: w.store.lesson_decide(OWNER, w.lesson(gid)['id'], 'dismiss')
)
check(
    'G6e Bỏ qua giữa hai lượt: dừng ở cổng của lượt kế, lượt đã bắt đầu vẫn được tính',
    world.lesson_status(goal.id) == 'dismissed'
    and world.engine.queries == 4
    and world.g(goal.id).calls_used == 4
    and R.effective_method(world.g(goal.id)) == 'work.v1',
)

world, goal = mid_trial(
    'g6c',
    lambda w, gid: write(DELIV, 'Mất tiêu đề rồi.\n'),
    guards=GUARD,
    prewrite='# Sample\n\nBản cũ.\n',
)
check(
    'G6c guard bị chạm giữa phép thử: dừng, chốt guard, không áp dụng',
    world.first_exp(goal.id)['verdict'] == 'inconclusive'
    and world.block_reason(goal.id) == 'guard'
    and R.effective_method(world.g(goal.id)) == 'work.v1',
    world.store.run_state(P, goal.id),
)

world = World('g6d')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
world.sql('UPDATE goals SET budget_calls=8 WHERE id=?', (goal.id,))
world.run_days(goal.id, 2)
check(
    'G6d hạn mức bị hạ trước khi phép thử chạy: skipped/budget, không lượt nào, calls_used không đổi',
    world.lesson_status(goal.id) == 'skipped'
    and world.lesson(goal.id)['status_reason'] == 'budget'
    and world.engine.queries == 3
    and world.g(goal.id).calls_used == 3
    and not world.exps(goal.id),
)

# ---- A5, A6: tin mới và "Hiểu chưa đúng" ----


def owner_feedback(world, gid, kind, key):
    return world.store.record_feedback(OWNER, gid, world.g(gid).revision, kind, {}, key)


world = World('a5')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
owner_feedback(world, goal.id, 'goal_fit_confirmed', 'fb-a5')
world.tick()
check(
    'A5 tin mới tới trước phép thử: lượt sửa dùng cách cũ, đề xuất skipped/new_feedback, không có phép thử',
    world.engine.queries == 4
    and MARK not in world.engine.prompts[-1]
    and world.lesson_status(goal.id) == 'skipped'
    and world.lesson(goal.id)['status_reason'] == 'new_feedback'
    and not world.exps(goal.id),
)

world = World('a6')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
owner_feedback(world, goal.id, 'goal_fit_rejected', 'fb-a6')
world.run_days(goal.id, 3)
check(
    'A6 Hiểu chưa đúng sau khi có đề xuất: lý do bị gác, không chạy phép thử',
    not world.exps(goal.id)
    and world.engine.queries == 3
    and world.lesson_status(goal.id) == 'trial_pending',
)

# ---- R3d, R3f, R3g, R3h, R3i: sau khi áp dụng ----

world = World('r3d')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
check(
    'R3d trước khi sửa cách hiểu: lượt giữ held, calls 8',
    world.hold_status(goal.id) == 'held' and world.g(goal.id).calls_used == 8,
)
world.revise(
    goal.id,
    understanding='Cách hiểu thứ ba',
    text='Thêm một ý nữa cho ghi chú, giữ tiêu đề Sample.',
)
check(
    'R3d sửa cách hiểu: lượt giữ released (calls 7), bài học out_of_scope, về cách làm mặc định',
    world.hold_status(goal.id) == 'released'
    and world.g(goal.id).calls_used == 7
    and world.lesson_status(goal.id) == 'out_of_scope'
    and R.effective_method(world.g(goal.id)) == 'work.v1',
)
queries_then = world.engine.queries
world.tick()
check(
    'R3d revision mới làm bằng cách mặc định, không dùng lượt giữ cũ',
    world.engine.queries == queries_then + 1
    and MARK not in world.engine.prompts[-1]
    and not world.actions(goal.id, 'work')[-1]['intent'].get('hold_id'),
)

world = World('r3f')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
owner_feedback(world, goal.id, 'goal_fit_confirmed', 'fb-r3f')
world.run_days(goal.id, 3)
latest = world.actions(goal.id, 'work')[-1]
check(
    'R3f tin mới tiếp quản lượt giữ: dùng cách mới, calls 8, FOLLOWUP không chạy thêm, lượt giữ used',
    latest['intent'].get('hold_id') == world.hold(goal.id)['id']
    and MARK in world.engine.prompts[-1]
    and world.g(goal.id).calls_used == 8
    and world.engine.queries == 8
    and world.hold_status(goal.id) == 'used'
    and not world.pending(goal.id, 'method_followup'),
    (world.engine.queries, world.g(goal.id).calls_used),
)

world = World('r3g')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
world.reopen()
world.until(goal.id, lambda: world.hold_status(goal.id) == 'used')
queries_then = world.engine.queries
world.reopen()
world.run_days(goal.id, 3)
check(
    'R3g khởi động lại giữa lúc áp dụng và lượt sản phẩm: chạy đúng một lần; mở lại không dựng lý do mới',
    queries_then == 8
    and world.engine.queries == 8
    and not world.pending(goal.id, 'method_followup'),
)

world = World('r3h')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
world.store.set_paused(OWNER, goal.id, True)
world.run_days(goal.id, 2)
check(
    'R3h pause trước lượt sản phẩm: không lượt nào, lượt giữ held',
    world.engine.queries == 7 and world.hold_status(goal.id) == 'held',
)
world.store.set_paused(OWNER, goal.id, False)
world.run_days(goal.id, 1)
check(
    'R3h resume: lượt sản phẩm chạy một lần',
    world.engine.queries == 8 and world.hold_status(goal.id) == 'used',
)

world = World('r3i1')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
write(DELIV, '# Sample\n\nAnh tự sửa tay.\n')
world.run_days(goal.id, 2)
check(
    'R3i1 sửa tay đã thấy trước khi mở lượt: gác, không lượt nào, lượt giữ held',
    world.engine.queries == 7
    and world.hold_status(goal.id) == 'held'
    and world.block_reason(goal.id) == 'source_drift',
    world.store.run_state(P, goal.id),
)

HAND_EDIT = '# Sample\n\nSửa tay giữa lượt.\n'
world = World(
    'r3i2',
    FakeEngine(fn=smart, on_query=lambda n, text: write(DELIV, HAND_EDIT) if n == 8 else None),
)
goal = world.held_goal(budget=9)
world.until(goal.id, lambda: world.hold_status(goal.id) == 'used')
check(
    'R3i2 sửa tay trong lúc lượt sản phẩm chạy: không ghi đè, lượt giữ used, tin đổi cách làm vẫn gửi',
    (Path(BRAIN) / DELIV).read_text(encoding='utf-8') == HAND_EDIT
    and world.engine.queries == 8
    and len(world.outbox(goal.id, 'goal.method_changed')) == 1,
)

# ---- R4: tiếp quản lượt giữ khi chạm trần ----

os.environ['NAOTA_RESONANCE_CALL_CEILING'] = '8'
world = World('r4a')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
check(
    'R4a trần 8: phép thử và lượt giữ vừa khít trần (calls 8)',
    world.g(goal.id).calls_used == 8 and world.hold_status(goal.id) == 'held',
)
owner_feedback(world, goal.id, 'goal_fit_confirmed', 'fb-r4a')
world.tick()
check(
    'R4a góp ý cùng revision nhận lượt giữ dù đã chạm trần: 1 lượt, calls 8, FOLLOWUP không chạy',
    world.engine.queries == 8
    and world.g(goal.id).calls_used == 8
    and world.hold_status(goal.id) == 'used'
    and not world.pending(goal.id, 'method_followup'),
    (world.engine.queries, world.g(goal.id).calls_used),
)

world = World('r4b')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
world.revise(
    goal.id, understanding='Cách hiểu thứ ba', text='Viết lại theo ý mới, giữ tiêu đề Sample.'
)
world.tick()
latest = world.actions(goal.id, 'work')[-1]
check(
    'R4b revision mới không mượn lượt giữ cũ: lượt giữ released (7), lượt mới giữ như thường (8)',
    world.hold_status(goal.id) == 'released'
    and not latest['intent'].get('hold_id')
    and world.g(goal.id).calls_used == 8
    and world.engine.queries == 8,
)

world = World('r4c')
goal = world.held_goal(budget=10)
to_applied(world, goal.id)
world.until(goal.id, lambda: world.hold_status(goal.id) == 'used')
queries_then = world.engine.queries
calls_then = world.g(goal.id).calls_used
if world.g(goal.id).status == 'active':
    owner_feedback(world, goal.id, 'goal_fit_confirmed', 'fb-r4c')
    world.tick()
check(
    'R4c lượt giữ đã dùng, đã chạm trần 8: góp ý không mượn lại lượt giữ, bị trần chặn, không lượt nào',
    calls_then == 8 and world.engine.queries == queries_then,
    (calls_then, queries_then, world.engine.queries),
)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

# ---- R5: huỷ trước và sau engine, đối soát ----


def cancel_in_pre(world, gid):
    """Huỷ lần thức ĐÚNG lúc pha chuẩn bị đang chạy (đã ghi ý định, chưa tới engine), qua đường huỷ thật."""
    entered = threading.Event()
    release = threading.Event()
    real_pre = R._work_pre

    def held_pre(*args):
        result = real_pre(*args)
        entered.set()
        release.wait(5)
        return result

    R._work_pre = held_pre

    async def run():
        task = asyncio.create_task(R.advance(gid, {'kind': 'wake'}, world.deps))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(run())
    finally:
        R._work_pre = real_pre


world = World('r5a')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
cancel_in_pre(world, goal.id)
hold_row = world.hold(goal.id)
work_acts = world.actions(goal.id, 'work')
check(
    'R5a huỷ FOLLOWUP trước engine: action not_run, lượt giữ held gen+1, calls 8 (không thành 7), lý do chờ lại',
    work_acts[-1]['status'] == 'cancelled'
    and work_acts[-1]['receipt'].get('error_code') == 'not_run'
    and hold_row['status'] == 'held'
    and hold_row['gen'] == 2
    and world.g(goal.id).calls_used == 8
    and world.pending(goal.id, 'method_followup')
    and world.engine.queries == 7,
    (hold_row, world.g(goal.id).calls_used),
)
check(
    'R5b huỷ lặp cùng một action: trả False, không đổi gì',
    world.store.abort_action(P, work_acts[-1]['id']) is False
    and world.g(goal.id).calls_used == 8
    and world.hold(goal.id)['gen'] == 2,
)
world.run_days(goal.id, 1)
check(
    'R5a nhịp sau: lượt sản phẩm chạy đúng một lần',
    world.engine.queries == 8
    and world.hold_status(goal.id) == 'used'
    and world.g(goal.id).calls_used == 8,
)

world = World('r5c')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
owner_feedback(world, goal.id, 'goal_fit_confirmed', 'fb-r5c')
cancel_in_pre(world, goal.id)
check(
    'R5c huỷ trước engine ở lượt góp ý đã tiếp quản: lượt giữ held, lý do góp ý và method_followup cùng chờ, calls 8',
    world.hold_status(goal.id) == 'held'
    and world.pending(goal.id, 'feedback')
    and world.pending(goal.id, 'method_followup')
    and world.g(goal.id).calls_used == 8
    and world.engine.queries == 7,
)
world.run_days(goal.id, 1)
latest = world.actions(goal.id, 'work')[-1]
check(
    'R5c nhịp sau: góp ý thắng và tiếp quản lại; FOLLOWUP không chạy; tổng cộng 1 lượt',
    world.engine.queries == 8
    and latest['intent'].get('hold_id')
    and world.hold_status(goal.id) == 'used'
    and not world.pending(goal.id, 'method_followup'),
)

world = World('r5d')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
followup_ids = [r['id'] for r in world.pending(goal.id, 'method_followup')]
crashed = world.store.begin_action(
    P,
    goal.id,
    world.g(goal.id).revision,
    'work',
    lease_until=world.clock() + 5,
    now=world.clock(),
    intent={
        'require_hold': True,
        'wake_reasons': followup_ids,
        **R._agent_intent(world.g(goal.id), world.deps),
    },
)
# A5 R1: host thật ghi mốc engine ngay trước lời gọi engine; lượt chết GIỮA lời gọi đã qua mốc này.
world.store.mark_engine(P, crashed['id'], world.clock())
world.clock.t += 3600
world.reopen()
world.run_days(goal.id, 1)
check(
    'R5d chết sau khi lượt sản phẩm có thể đã gọi engine: đối soát chốt action, lượt giữ used, không chạy lại',
    world.store.get_action(P, crashed['id'])['status'] == 'failed'
    and world.hold_status(goal.id) == 'used'
    and world.g(goal.id).calls_used == 8
    and world.engine.queries == 7
    and not world.pending(goal.id, 'method_followup'),
)


def die_on_sixth(n, text):
    if n == 6:
        raise asyncio.CancelledError()


world = World('r5e', FakeEngine(on_query=die_on_sixth))
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
try:
    world.tick()
except BaseException:  # noqa: BLE001
    pass
trials_started = len(world.actions(goal.id, 'trial'))
check(
    'R5e tiến trình chết giữa phép thử: phép thử còn running, lượt giữ held',
    world.first_exp(goal.id)['status'] == 'running' and world.hold_status(goal.id) == 'held',
    (world.first_exp(goal.id)['status'], trials_started),
)
world.clock.t += 3600
world.reopen()
world.store.reconcile_holds()
check(
    'R5e mở kho: đối soát tôn trọng việc đang chạy, chưa chốt phép thử khi chưa có lần thức giữ khoá',
    world.first_exp(goal.id)['status'] == 'running' and world.hold_status(goal.id) == 'held',
)
world.run_days(goal.id, 1)
exp = world.first_exp(goal.id)
check(
    'R5e lần thức sau: phép thử inconclusive/interrupted, hoàn lượt chưa ghi ý định, bài học unknown, lượt giữ released',
    exp['status'] == 'finished'
    and exp['reason'] == 'interrupted'
    and world.lesson_status(goal.id) == 'unknown'
    and world.hold_status(goal.id) == 'released'
    and world.g(goal.id).calls_used == 3 + trials_started
    and not world.pending(goal.id, 'method_followup'),
    (exp['reason'], world.g(goal.id).calls_used, trials_started),
)
world.reopen()
world.run_days(goal.id, 2)
check(
    'R5e không có phép thử thứ hai cho cùng cặp và revision; mở lại không trả hai lần',
    len(world.exps(goal.id)) == 1 and world.g(goal.id).calls_used == 3 + trials_started,
)

# Đối soát chạy lặp: không tạo hai lý do, không trả hai lần.
world = World('reconcile-repeat')
goal = world.held_goal(budget=9)
to_applied(world, goal.id)
world.sql(
    "UPDATE wake_reasons SET state='served', settled_by='evaluate' WHERE goal_id=? AND code='method_followup'",
    (goal.id,),
)
first_pass = world.store.reconcile_holds()
second_pass = world.store.reconcile_holds()
world.reopen()
check(
    'đối soát: lý do bị bản cũ chốt thì dựng lại đúng một lý do; chạy lặp và mở lại không tạo thêm',
    first_pass == 1
    and second_pass == 0
    and len(world.pending(goal.id, 'method_followup')) == 1
    and world.hold(goal.id)['gen'] == 2,
)
world.sql("UPDATE goals SET status='cancelled' WHERE id=?", (goal.id,))
first_pass, second_pass = world.store.reconcile_holds(), world.store.reconcile_holds()
check(
    'đối soát: mục tiêu đã bị huỷ bên ngoài thì trả lượt giữ đúng một lần',
    first_pass == 1
    and second_pass == 0
    and world.hold_status(goal.id) == 'released'
    and world.g(goal.id).calls_used == 7,
)

# ---- Làn P ở mức kho (A1, A2, A3, A9, A10, A11, G1, G3, G4c, G5a, R2) ----

message_seq = [0]


def src(world, goal, kind='goal.succeeded', pres='full'):
    """Nguồn của một tin báo đã gửi (mỗi lần gọi là một tin mới)."""
    message_seq[0] += 1
    n = message_seq[0]
    return {
        'session_id': 's-a3',
        'message_id': n,
        'report_key': f'outbox:{n}',
        'goal_id': goal.id,
        'revision': goal.revision,
        'notice_kind': kind,
        'presentation': pres,
        'content_sha': f'sha{n}',
    }


DEAD = set()


def alive(sid, mid, sha):
    return mid not in DEAD


def react(world, source, value='down', reason='too_long', nonce=None):
    return world.store.record_reaction(
        OWNER,
        source,
        value,
        reason,
        nonce or f'n{os.urandom(4).hex()}',
        alive=alive,
        now=world.clock(),
    )


def presentation(world):
    return world.store.presentation(BRAIN, world.agent['agent_key'])


def agent_lessons(world):
    return world.store.agent_lessons(
        OWNER, world.agent['agent_key'], alive=alive, now=world.clock()
    )


def pending_proposals(world):
    return [x for x in agent_lessons(world)['lessons'] if x['status'] == 'proposed']


def schedule_of(world, gid):
    return (
        sorted(map(str, world.store.wakes(P, gid))),
        sorted(map(str, world.store.reasons(P, gid, state=None))),
    )


def count_rows(world, query):
    with sqlite3.connect(str(world.path)) as conn:
        return conn.execute(query).fetchall()


def two_reactions_proposal(world, goal, **kwargs):
    react(world, src(world, goal), **kwargs)
    return react(world, src(world, goal), **kwargs)['proposal']


world = World('lane-p')
goal = world.goal(budget=9)
schedule_before = schedule_of(world, goal.id)
agent_before = agent_snapshot(world.store)
first_source = src(world, goal)
for _ in range(10):
    result = react(world, first_source)
check(
    'G3a 10 request cùng giá trị, nonce mới: một dòng, seq 10, giá trị cuối down/too_long, không đề xuất',
    result['reaction']['seq'] == 10
    and result['reaction']['value'] == 'down'
    and result['proposal'] is None,
)
log_rows = count_rows(world, 'SELECT COUNT(*) FROM reaction_log')[0][0]
reaction_rows = count_rows(world, 'SELECT COUNT(*) FROM reactions')[0][0]
check('G3a có 10 dòng log và 1 dòng reaction', log_rows == 10 and reaction_rows == 1)
first_send = react(world, first_source, nonce='fixed')
resend = react(world, first_source, nonce='fixed')
check(
    'G3b gửi lại cùng nonce: duplicate, seq không đổi',
    resend['duplicate'] and resend['reaction']['seq'] == first_send['reaction']['seq'],
)
check(
    'G1/A3/G7a reaction không mở lượt, không đổi lịch hay lý do thức, không làm mục tiêu đạt',
    schedule_of(world, goal.id) == schedule_before
    and world.engine.queries == 0
    and world.g(goal.id).status == 'active'
    and not world.store.assessments(P, goal.id),
)
result = react(world, src(world, goal))
check(
    'A1 hai tin cùng Dài quá: đề xuất rút gọn, nền là mặc định',
    result['proposal']
    and result['proposal']['to_value'] == 'brief'
    and result['proposal']['base_lesson_id'] == '',
)
brief_id = result['proposal']['id']
world.reopen()
result = react(world, src(world, goal))
waiting = count_rows(world, "SELECT COUNT(*) FROM lessons WHERE status='proposed'")[0][0]
check(
    'G3c/R2f không tạo đề xuất thứ hai cùng khoá, kể cả sau khi mở lại kho',
    waiting == 1 and result['proposal'] is None,
)
decision = world.store.lesson_decide(
    OWNER,
    brief_id,
    'apply',
    expected_status='proposed',
    expected_updated_at=world.store.lesson(OWNER, brief_id)['updated_at'],
)
check(
    'A1 Áp dụng: đề xuất thành active, cách trình bày là brief',
    decision['ok'] and presentation(world) == {'notice_detail': 'brief'},
)
world.store.notice(P, goal.id, 'goal.maintained', {'deliverable': DELIV}, idem='m1')
world.store.notice(P, goal.id, 'goal.stalled', {'why': 'stalled'}, idem='s1')
asyncio.run(R.drain_outbox(world.store, world.notes))
sent_by_kind = {note['kind']: note for note in world.notes.sent}
check(
    'A1 tin goal.maintained được rút gọn; tin bắt buộc goal.stalled vẫn đầy đủ',
    sent_by_kind['goal.maintained']['text'].startswith(('Đã cập nhật', 'Updated'))
    and len(sent_by_kind['goal.stalled']['text']) > 80,
)
check(
    'A3 áp dụng làn P không đổi lịch',
    sorted(map(str, world.store.wakes(P, goal.id))) == schedule_before[0],
)
# R2: cấu hình đang dùng và đề xuất thay thế nó cùng tồn tại.
result = react(world, src(world, goal, pres='brief'), reason='unclear')
check(
    'R2a brief đang active và đề xuất full ở trạng thái proposed cùng tồn tại',
    result['proposal']
    and result['proposal']['to_value'] == 'full'
    and result['proposal']['base_lesson_id'] == brief_id
    and presentation(world) == {'notice_detail': 'brief'},
)
full_id = result['proposal']['id']
decision = world.store.lesson_decide(OWNER, full_id, 'dismiss')
check(
    'R2b Bỏ qua: vẫn dùng brief',
    decision['ok'] and presentation(world) == {'notice_detail': 'brief'},
)
# Hết thời gian chờ thì có đề xuất mới, rồi áp dụng.
world.clock.t += 15 * DAY
result = react(world, src(world, goal, pres='brief'), reason='unclear')
full_id = result['proposal']['id']
decision = world.store.lesson_decide(OWNER, full_id, 'apply')
actives = count_rows(world, "SELECT key, to_value FROM lessons WHERE status='active'")
check(
    'R2c Áp dụng full: một giao dịch, brief thành superseded, đúng một bài học active',
    decision['ok']
    and actives == [('notice_detail', 'full')]
    and world.store.lesson(OWNER, brief_id)['status'] == 'superseded',
)
# R2d: thu hồi nền, rồi Áp dụng một đề xuất cũ dựa trên nền đó.
later_sources = (src(world, goal), src(world, goal))
world.clock.t += 15 * DAY
for source in later_sources:
    result = react(world, source)
rebased = result['proposal'] or pending_proposals(world)[0]
check(
    'R2d có đề xuất rút gọn dựa trên nền full đang dùng',
    rebased['to_value'] == 'brief' and rebased['base_lesson_id'] == full_id,
)
world.store.lesson_decide(OWNER, full_id, 'revoke')
decision = world.store.lesson_decide(OWNER, rebased['id'], 'apply')
check(
    'R2d nền đã bị thu hồi: Áp dụng trả xung đột, đề xuất stale, cấu hình về mặc định, không còn active',
    decision['ok'] is False
    and decision['conflict'] == 'base_changed'
    and decision['lesson']['status'] == 'stale'
    and presentation(world) == {},
)
check('A8 làn P không ghi quyền', agent_snapshot(world.store) == agent_before)

world = World('r2e')
goal = world.goal()
react(world, src(world, goal, 'goal.maintained'), reason='too_often')
ping = react(world, src(world, goal, 'goal.maintained'), reason='too_often')['proposal']
world.store.lesson_decide(OWNER, ping['id'], 'apply')
react(world, src(world, goal, 'goal.maintained'), reason='too_long')
brief = react(world, src(world, goal, 'goal.maintained'), reason='too_long')['proposal']
check(
    'R2e các khoá khác nhau độc lập: đang tắt chuông mà đề xuất rút gọn vẫn tạo được',
    brief and brief['key'] == 'notice_detail',
)
world.store.notice(P, goal.id, 'goal.maintained', {'deliverable': DELIV}, idem='m2')
world.store.notice(P, goal.id, 'goal.deadline_passed', {}, idem='d2')
world.store.notice(
    P, goal.id, 'goal.monitoring_lost', {'guards': [], 'reason': 'agent_off'}, idem='ml2'
)
asyncio.run(R.drain_outbox(world.store, world.notes))
quiet_by_kind = {note['kind']: note['quiet'] for note in world.notes.sent}
check(
    'A2 tắt chuông: goal.maintained gửi quiet, deadline_passed và monitoring_lost vẫn có chuông',
    quiet_by_kind.get('goal.maintained') is True
    and quiet_by_kind.get('goal.deadline_passed') is False
    and quiet_by_kind.get('goal.monitoring_lost') is False,
    quiet_by_kind,
)
payloads = [
    json.loads(row[0])
    for row in count_rows(world, "SELECT payload_json FROM outbox WHERE kind='goal.maintained'")
]
check(
    'A2 payload trong outbox ghi lại cách dựng tin đã dùng',
    payloads and payloads[-1].get('presentation', {}).get('quiet') is True,
)

world = World('g4c')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
world.clock.t += 15 * DAY
react(world, src(world, goal), value='up', reason='')
check(
    'G4c đề xuất quá 14 ngày: expired, tin vẫn đầy đủ',
    world.store.lesson(OWNER, proposal['id'])['status'] == 'expired' and presentation(world) == {},
)

world = World('g5a')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
world.store.lesson_decide(OWNER, proposal['id'], 'apply')
world.store.lesson_decide(OWNER, proposal['id'], 'revoke')
world.store.notice(P, goal.id, 'goal.maintained', {'deliverable': DELIV}, idem='m3')
asyncio.run(R.drain_outbox(world.store, world.notes))
last_text = world.notes.sent[-1]['text']
check(
    'G5a thu hồi làn P: tin kế tiếp đầy đủ như mặc định',
    not last_text.startswith(('Đã cập nhật:', 'Updated:')) and len(last_text) > 60,
)

# TV (learning.v2, sau pilot A3): Thu hồi cũng chờ 14 ngày cho cùng (trợ lý, khoá, giá trị), giống Bỏ qua.
REVOKED = [{'key': 'notice_detail', 'to_value': 'brief', 'decided_at': T0, 'status': 'revoked'}]
check(
    'TV chính sách: vừa Thu hồi trong 14 ngày thì không đề xuất lại cùng thay đổi',
    L.propose([rx('a', at=T0 + DAY), rx('b', at=T0 + DAY)], {}, [], REVOKED, T0 + DAY) is None,
)
after_wait = T0 + 14 * DAY
check(
    'TV chính sách: đủ 14 ngày và phản hồi còn trong cửa sổ thì được đề xuất lại (vẫn chỉ là đề xuất)',
    (
        L.propose([rx('a', at=after_wait), rx('b', at=after_wait)], {}, [], REVOKED, after_wait + 1)
        or {}
    ).get('to_value')
    == 'brief',
)
too_often = [rx(msg, reason='too_often', kind='goal.maintained') for msg in ('a', 'b')]
check(
    'TV chính sách: Thu hồi một thay đổi không chặn khoá khác',
    (L.propose(too_often, {}, [], REVOKED, T0) or {}).get('key') == 'notice_ping',
)
check(
    'TV chính sách: thời gian chờ sau Thu hồi là tham số riêng, có phiên bản',
    L.POLICY['P_REVOKE_COOLDOWN_S'] == 14 * DAY and L.POLICY_VERSION == 'learning.v2',
)

world = World('tv')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
world.store.lesson_decide(OWNER, proposal['id'], 'apply', now=world.clock())
world.clock.t += 3600
world.store.lesson_decide(OWNER, proposal['id'], 'revoke', now=world.clock())
world.clock.t += DAY
result = react(world, src(world, goal))
check(
    'TV kho: phản hồi mới một ngày sau Thu hồi không đề xuất lại rút gọn (phản hồi cũ vẫn đủ số)',
    result['proposal'] is None and presentation(world) == {},
    result['proposal'],
)
react(world, src(world, goal, 'goal.maintained'), reason='too_often')
ping = react(world, src(world, goal, 'goal.maintained'), reason='too_often')['proposal']
check(
    'TV kho: khoá khác vẫn đề xuất được trong thời gian chờ', ping and ping['key'] == 'notice_ping'
)
world.store.lesson_decide(OWNER, ping['id'], 'dismiss', now=world.clock())
main_agent = world.agent
second_agent = RA.enable(world.store, BRAIN, 'tro-ly-khac')
world.agent = second_agent
second_goal = world.goal()
world.agent = main_agent
other_proposal = two_reactions_proposal(world, second_goal)
check(
    'TV kho: Thu hồi của trợ lý này không chặn trợ lý khác',
    other_proposal
    and other_proposal['to_value'] == 'brief'
    and other_proposal['agent_key'] == second_agent['agent_key'],
    other_proposal,
)
world.clock.t += 14 * DAY
result = react(world, src(world, goal))
check(
    'TV kho: hết 14 ngày, phản hồi còn trong cửa sổ 30 ngày thì đề xuất lại rút gọn (không tự áp dụng)',
    result['proposal']
    and result['proposal']['to_value'] == 'brief'
    and result['proposal']['status'] == 'proposed'
    and presentation(world) == {},
    result['proposal'],
)

world = World('tv-old')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
world.store.lesson_decide(OWNER, proposal['id'], 'apply', now=world.clock())
world.store.lesson_decide(OWNER, proposal['id'], 'revoke', now=world.clock())
world.clock.t += 31 * DAY
check(
    'TV kho: hết thời gian chờ nhưng phản hồi cũ đã ra khỏi cửa sổ 30 ngày thì một phản hồi mới chưa đủ',
    react(world, src(world, goal))['proposal'] is None,
)

world = World('a9')
goal = world.goal()
kept_source, deleted_source = src(world, goal), src(world, goal)
react(world, kept_source)
proposal = react(world, deleted_source)['proposal']
world.store.lesson_decide(OWNER, proposal['id'], 'apply')
DEAD.add(deleted_source['message_id'])
view = agent_lessons(world)
mine = next(x for x in view['lessons'] if x['id'] == proposal['id'])
check(
    'A9 tin bị xoá: reaction mồ côi không được đếm; bài học đã áp dụng vẫn áp, danh sách hiện nguồn đã xoá',
    mine['status'] == 'active' and mine['evidence_missing'] == 1 and view['stats']['orphaned'] == 1,
)
orphan = src(world, goal)
react(world, orphan)
DEAD.add(orphan['message_id'])
check('A9 không tạo đề xuất mới từ reaction mồ côi', not pending_proposals(world))

world = World('a10')
goal = world.goal()
old_source = src(world, goal)
old_source['revision'] = 1
world.revise(goal.id, understanding='Cách hiểu 2', text=USER2)
world.store.cancel(OWNER, goal.id)
result = react(world, old_source)
check(
    'A10 reaction trên tin của revision cũ, mục tiêu đã huỷ: vẫn ghi được, mục tiêu không đổi',
    result['reaction']['seq'] == 1 and world.g(goal.id).status == 'cancelled',
)

world = World('a11')
goal = world.goal()
RA.disable(world.store, BRAIN)
react(world, src(world, goal))
result = react(world, src(world, goal))
check(
    'A11 trợ lý đang tắt: reaction ghi được, không đề xuất',
    result['reaction']['seq'] == 1 and result['proposal'] is None,
)
RA.enable(world.store, BRAIN)
check(
    'A11 bật lại rồi bấm thêm: có đề xuất', react(world, src(world, goal))['proposal'] is not None
)


def raises(error, call):
    try:
        call()
    except error:
        return True
    return False


world = World('g2')
goal = world.goal()
agent_cannot_react = raises(
    PermissionError,
    lambda: world.store.record_reaction(P, src(world, goal), 'down', 'too_long', 'n1'),
)
agent_cannot_decide = raises(
    PermissionError, lambda: world.store.lesson_decide(P, 'ls_x', 'dismiss')
)
check(
    'G2a principal agent không ghi được reaction, không quyết được bài học',
    agent_cannot_react and agent_cannot_decide,
)
stranger = RS.Principal(
    'owner', 'owner', str(Path(tempfile.mkdtemp(prefix='brain-a3x-')).resolve())
)
check(
    'G2b sai brain: ScopeError, không ghi',
    raises(
        RS.ScopeError,
        lambda: world.store.record_reaction(stranger, src(world, goal), 'down', 'too_long', 'n2'),
    ),
)
check(
    'G2c phản hồi M4 sai revision: ConflictError (không đổi gì)',
    raises(
        RS.ConflictError,
        lambda: world.store.record_feedback(
            OWNER, goal.id, 7, 'goal_fit_confirmed', {}, 'fb-wrong'
        ),
    ),
)

# ---- Hồi quy review mã vòng 1 (5b4f48a6): RV1 tới RV3 ----

import time as _time  # noqa: E402

# RV1: dọn phép thử không được xoá hẹn gỡ chặn mà cổng vừa ghi trong lúc thử (P2-1).
GUARDED_FILE = 'Inbox/a3-guard-src.txt'
GUARDED_SOURCE = [
    {
        'description': 'Nguồn được bảo vệ',
        'evaluator': 'artifact_contract',
        'params': {'path': GUARDED_FILE, 'must_contain': ['safe']},
    }
]


def guard_trial(name, breaker):
    write(GUARDED_FILE, 'safe')
    world = World(name, FakeEngine(on_query=lambda n, text: breaker() if n == 4 else None))
    goal = world.held_goal(budget=9, guards=GUARDED_SOURCE)
    to_trial_pending(world, goal.id)
    until_trial_finished(world, goal.id)
    return world, goal


world, goal = guard_trial('rv1', lambda: (Path(BRAIN) / GUARDED_FILE).write_bytes(b'\xff\xfe'))
waiting_codes = [r['code'] for r in world.pending(goal.id)]
check(
    'RV1 guard chưa xác định giữa phép thử: phép thử dừng, hẹn guard_recheck VẪN CÒN sau khi dọn phép thử',
    world.first_exp(goal.id)['verdict'] == 'inconclusive'
    and 'guard_recheck' in waiting_codes
    and world.block_reason(goal.id) == 'guard_unknown',
    waiting_codes,
)
recovery = [r for r in world.store.reasons(P, goal.id, state=None) if r['code'] == 'trial_recovery']
check(
    'RV1 hẹn đối soát của phép thử có nghĩa vụ riêng, chỉ nó được chốt theo id (trial_done)',
    len(recovery) == 1
    and recovery[0]['slot'] == 'trial'
    and recovery[0]['state'] == 'served'
    and recovery[0]['settled_by'] == 'trial_done',
)
write(GUARDED_FILE, 'safe')
world.run_days(goal.id, 2)
check(
    'RV1 nguồn hồi phục: lần kiểm lại gỡ chặn, mục tiêu không còn kẹt guard_unknown',
    world.block_reason(goal.id) not in ('guard_unknown', 'guard'),
    world.store.run_state(P, goal.id),
)
world, goal = guard_trial('rv1-control', lambda: write(GUARDED_FILE, 'đã mất chữ khoá'))
write(GUARDED_FILE, 'đã mất chữ khoá')
world.run_days(goal.id, 2)
check(
    'RV1 đối chứng: guard bị chạm thật thì giữ chốt guard, không tự mở lại',
    world.block_reason(goal.id) == 'guard' and R.effective_method(world.g(goal.id)) == 'work.v1',
)

# RV2: Áp dụng kiểm hạn và căn cứ ngay trong giao dịch, không cần đọc lại danh sách (P2-2).
world = World('rv2')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
decision = world.store.lesson_decide(
    OWNER,
    proposal['id'],
    'apply',
    expected_status='proposed',
    expected_updated_at=proposal['updated_at'],
    now=proposal['expires_at'] + 1,
    alive=alive,
)
check(
    'RV2 thẻ cũ bấm Áp dụng sau khi hết hạn (không GET ở giữa): xung đột expired, cấu hình cũ giữ nguyên',
    decision['ok'] is False
    and decision['conflict'] == 'expired'
    and decision['lesson']['status'] == 'expired'
    and presentation(world) == {},
)


def apply_proposal(world, proposal, now):
    return world.store.lesson_decide(
        OWNER,
        proposal['id'],
        'apply',
        expected_status='proposed',
        expected_updated_at=proposal['updated_at'],
        now=now,
        alive=alive,
    )


world = World('rv2-evidence')
goal = world.goal()
kept_source, deleted_source = src(world, goal), src(world, goal)
react(world, kept_source)
proposal = react(world, deleted_source)['proposal']
DEAD.add(deleted_source['message_id'])
decision = apply_proposal(world, proposal, world.clock())
check(
    'RV2 căn cứ đã mất (tin bị xoá) lúc Áp dụng: xung đột evidence_gone, không áp dụng',
    decision['ok'] is False
    and decision['conflict'] == 'evidence_gone'
    and presentation(world) == {},
)
world = World('rv2-control')
goal = world.goal()
proposal = two_reactions_proposal(world, goal)
decision = apply_proposal(world, proposal, world.clock() + DAY)
check(
    'RV2 đối chứng: còn hạn, đúng CAS, đủ căn cứ thì áp dụng được',
    decision['ok'] and decision['lesson']['status'] == 'active',
)


# RV3: phần kho và file của phép thử chạy ngoài event loop; khoá chỉ nhả khi worker đã xong (P2-3).
def slow(store, name, delay, seen, gate=None, fail=None):
    """Bọc một hàm của kho: ghi lại luồng gọi, chờ `delay` giây, và (nếu `fail`) hỏng đúng số lần đó."""
    original = getattr(store, name)

    def wrapped(*args, **kwargs):
        seen.append((name, threading.get_ident()))
        if gate is not None:
            gate.set()
        _time.sleep(delay)
        if fail is not None and fail[0]:
            fail[0] -= 1
            raise RuntimeError('kho chậm rồi hỏng')
        return original(*args, **kwargs)

    setattr(store, name, wrapped)


async def widest_loop_gap(coro):
    """Chạy `coro` trong lúc một con chó canh đo khoảng nghỉ dài nhất của event loop."""
    gaps = []
    running = [True]

    async def watchdog():
        last = _time.perf_counter()
        while running[0]:
            await asyncio.sleep(0.005)
            now = _time.perf_counter()
            gaps.append(now - last)
            last = now

    watcher = asyncio.create_task(watchdog())
    await asyncio.sleep(0.01)
    try:
        await coro
    finally:
        running[0] = False
        await watcher
    return max(gaps) if gaps else 0.0


def jump_to_next_wake(world, gid):
    world.clock.t = max(world.clock(), min(x['due_at'] for x in world.store.wakes(P, gid)))


def lease_owner(world, gid):
    with sqlite3.connect(str(world.path)) as conn:
        return conn.execute('SELECT lease_owner FROM goals WHERE id=?', (gid,)).fetchone()[0]


world = World('rv3')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
store_calls = []
for method in ('begin_experiment', 'finish_experiment', 'finish_action'):
    slow(world.store, method, 0.15, store_calls)
loop_thread = []


async def one_trial_tick():
    loop_thread.append(threading.get_ident())
    jump_to_next_wake(world, goal.id)
    await R.tick(world.store, world.clock(), lambda b: world.deps, limit=1)


gap = asyncio.run(widest_loop_gap(one_trial_tick()))
called = {name for name, _ in store_calls}
check(
    'RV3 kho chậm 150 ms ở giữ chỗ, ghi kết quả lượt thử và chốt phép thử: không bước nào chạy trên event loop',
    {'begin_experiment', 'finish_experiment', 'finish_action'} <= called
    and all(thread != loop_thread[0] for _, thread in store_calls),
    store_calls[:4],
)
check(f'RV3 event loop không bị chặn (khoảng lớn nhất {gap:.3f}s < 0.1s)', gap < 0.1)
check(
    'RV3 phép thử vẫn đi hết và áp dụng như trước',
    world.first_exp(goal.id)['applied'] is True and world.engine.queries == 7,
)


def cancel_trial_during(name, delay=0.3):
    """Huỷ lần thức phép thử ĐÚNG lúc bước `name` của kho đang chạy ở luồng phụ. Trả (world, goal, info)."""
    world = World(f'rv3-cancel-{name}')
    goal = world.held_goal(budget=9)
    to_trial_pending(world, goal.id)
    entered = threading.Event()
    info = {}
    original = getattr(world.store, name)

    def wrapped(*args, **kwargs):
        entered.set()
        _time.sleep(delay)
        result = original(*args, **kwargs)
        info['lease_after_worker'] = lease_owner(world, goal.id)
        return result

    setattr(world.store, name, wrapped)

    async def run():
        jump_to_next_wake(world, goal.id)
        task = asyncio.create_task(R.advance(goal.id, {'kind': 'wake'}, world.deps))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # huỷ thêm lần nữa
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    setattr(world.store, name, original)
    return world, goal, info


world, goal, info = cancel_trial_during('finish_experiment')
lease_now = lease_owner(world, goal.id)
check(
    'RV3 huỷ (kể cả huỷ lặp) lúc đang chốt phép thử: worker xong khi khoá VẪN giữ, khoá nhả sau đó, phép thử đã chốt',
    info.get('lease_after_worker') is not None
    and lease_now is None
    and world.first_exp(goal.id)['status'] == 'finished'
    and world.first_exp(goal.id)['applied'] is True,
    (info, lease_now),
)
world, goal, info = cancel_trial_during('begin_experiment')
check(
    'RV3 huỷ lúc đang giữ chỗ phép thử: khoá giữ tới khi worker xong, phép thử còn running chờ đối soát',
    info.get('lease_after_worker') is not None
    and world.first_exp(goal.id)['status'] == 'running'
    and world.engine.queries == 3,
)
world.clock.t += 3600
world.run_days(goal.id, 1)
check(
    'RV3 sau khi khoá hết hạn: hẹn đối soát chốt phép thử interrupted, hoàn đủ 4 lượt, trả lượt giữ (calls 3), 0 lượt engine',
    world.first_exp(goal.id)['reason'] == 'interrupted'
    and world.g(goal.id).calls_used == 3
    and world.hold_status(goal.id) == 'released'
    and world.engine.queries == 3,
    (world.first_exp(goal.id)['reason'], world.g(goal.id).calls_used),
)
world, goal, info = cancel_trial_during('begin_action')
trial_acts = world.actions(goal.id, 'trial')
check(
    'RV3 huỷ sau khi ghi ý định lượt thử, trước engine: action not_run, engine không thêm lượt',
    len(trial_acts) == 1
    and trial_acts[0]['status'] == 'cancelled'
    and trial_acts[0]['receipt'].get('error_code') == 'not_run'
    and world.engine.queries == 3,
    [(a['status'], a['receipt'].get('error_code')) for a in trial_acts],
)
world.clock.t += 3600
world.run_days(goal.id, 1)
check(
    'RV3 đối soát hoàn cả lượt not_run: calls 3, lượt giữ released',
    world.first_exp(goal.id)['reason'] == 'interrupted'
    and world.g(goal.id).calls_used == 3
    and world.hold_status(goal.id) == 'released',
    world.g(goal.id).calls_used,
)

world = World('rv3-storage-error')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
slow(world.store, 'finish_experiment', 0.0, [], fail=[1])
world.tick()
check(
    'RV3 lỗi lưu trữ lúc chốt phép thử: lần thức kết thúc có ghi lỗi, khoá được nhả, phép thử còn running',
    lease_owner(world, goal.id) is None
    and world.first_exp(goal.id)['status'] == 'running'
    and world.engine.queries == 7
    and world.pending(goal.id, 'trial_recovery'),
)
world.clock.t += 3600 * 4
world.run_days(goal.id, 1)
check(
    'RV3 sau lỗi lưu trữ: đối soát chốt interrupted, 4 lượt đã gọi vẫn tính, lượt giữ released (calls 7)',
    world.first_exp(goal.id)['reason'] == 'interrupted'
    and world.g(goal.id).calls_used == 7
    and world.hold_status(goal.id) == 'released',
    (world.first_exp(goal.id)['reason'], world.g(goal.id).calls_used),
)

# ---- Hồi quy review mã vòng 2 (61d0d8ca): RV4, RV5 ----


# RV4: lỗi file hệ thống xảy ra SAU khi giữ chỗ đã commit (P2-1). Một file thường tên `trials` trong vùng làm việc khiến
# mkdir thư mục con của phép thử hỏng thật (không giả lập lỗi kho).
def blocked_trial_root(world, gid):
    root = Path(world.g(gid).output_root)
    root.mkdir(parents=True, exist_ok=True)
    blocker = root / 'trials'
    if blocker.is_dir():
        import shutil

        shutil.rmtree(blocker)
    blocker.write_text('cản', encoding='utf-8')
    return blocker


def trial_state(world, gid):
    return {
        'exp': [(e['status'], e['reason']) for e in world.exps(gid)],
        'calls': world.g(gid).calls_used,
        'hold': world.hold_status(gid),
        'lesson': world.lesson_status(gid),
        'pending': [r['code'] for r in world.pending(gid)],
        'q': world.engine.queries,
    }


world = World('rv4')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
blocker = blocked_trial_root(world, goal.id)
world.tick()
state = trial_state(world, goal.id)
stop_detail = world.first_exp(goal.id)['payload'].get('stop_detail')
check(
    'RV4 mkdir lỗi sau khi giữ chỗ: phép thử được chốt (không báo nhầm là chưa tạo), lý do là lỗi lưu trữ sau commit',
    state['exp'] == [('finished', 'stopped')] and 'storage_error_after_commit' in str(stop_detail),
    state,
)
check(
    'RV4 hoàn đủ lượt đã giữ (calls 3), trả lượt giữ, bài học unknown, không thêm lượt engine, không lý do treo',
    state['calls'] == 3
    and state['hold'] == 'released'
    and state['lesson'] == 'unknown'
    and state['q'] == 3
    and 'trial_recovery' not in state['pending']
    and 'method_trial' not in state['pending'],
    state,
)
blocker.unlink()
world.run_days(goal.id, 2)
world.reopen()
world.run_days(goal.id, 2)
check(
    'RV4 khôi phục file hệ thống, khởi động lại, đối soát lặp: không đổi gì, không gọi thêm model',
    trial_state(world, goal.id) == state,
    trial_state(world, goal.id),
)

world = World('rv4-finish-fails')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
blocker = blocked_trial_root(world, goal.id)
slow(world.store, 'finish_experiment', 0.0, [], fail=[1])
world.tick()
state = trial_state(world, goal.id)
check(
    'RV4 mkdir lỗi rồi chốt cũng lỗi: phép thử còn running, lượt giữ còn, hẹn trial_recovery VẪN CÒN để tự chốt sau',
    state['exp'] == [('running', '')]
    and state['hold'] == 'held'
    and 'trial_recovery' in state['pending']
    and state['q'] == 3,
    state,
)
blocker.unlink()
world.clock.t += 3600 * 4
world.reopen()
world.run_days(goal.id, 1)
state = trial_state(world, goal.id)
check(
    'RV4 lần thức đối soát sau đó: interrupted, hoàn đủ (calls 3), lượt giữ released, không thêm lượt engine',
    state['exp'] == [('finished', 'interrupted')]
    and state['calls'] == 3
    and state['hold'] == 'released'
    and state['q'] == 3,
    state,
)
world.reopen()
world.run_days(goal.id, 2)
check('RV4 đối soát lặp và mở lại: không trả hai lần', trial_state(world, goal.id) == state)

world = World('rv4-before-commit')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
slow(world.store, 'begin_experiment', 0.0, [], fail=[1])
world.tick()
check(
    'RV4 lỗi lưu trữ TRƯỚC commit: không phép thử, không giữ lượt, ghi đúng là lỗi lưu trữ (không phải lỗi quyền)',
    not world.exps(goal.id)
    and world.g(goal.id).calls_used == 3
    and world.lesson_status(goal.id) == 'skipped'
    and world.lesson(goal.id)['status_reason'] == 'storage_error'
    and world.engine.queries == 3,
    (world.lesson_status(goal.id), world.lesson(goal.id)['status_reason']),
)

# RV5: đọc sổ đăng ký agent (ghim quyền) cũng phải chạy ngoài event loop (P2-2); đo cả hàm đọc, không chỉ hàm ghi.
world = World('rv5')
goal = world.held_goal(budget=9)
to_trial_pending(world, goal.id)
loop_thread = []
read_threads = []
real_agent_by_key = world.store.agent_by_key


def agent_by_key_traced(*args, **kwargs):
    thread = threading.get_ident()
    read_threads.append(thread)
    if loop_thread and thread == loop_thread[0]:
        _time.sleep(0.25)
    return real_agent_by_key(*args, **kwargs)


world.store.agent_by_key = agent_by_key_traced
gap = asyncio.run(widest_loop_gap(one_trial_tick()))
check(
    f'RV5 mọi lần đọc agent khi chạy phép thử đều ngoài event loop ({len(read_threads)} lần), loop không khựng ({gap:.3f}s)',
    read_threads and loop_thread[0] not in read_threads and gap < 0.1,
    (len(read_threads), gap),
)
check(
    'RV5 phép thử vẫn thắng và áp dụng như trước',
    world.first_exp(goal.id)['applied'] is True and world.engine.queries == 7,
)

# ---- A13: di chuyển dữ liệu ----


def table_columns(db, tables):
    with sqlite3.connect(str(db)) as conn:
        return {t: [row[1] for row in conn.execute(f'PRAGMA table_info({t})')] for t in tables}


old_db = Path(STATE_DIR) / 'pre-a3.sqlite3'
with sqlite3.connect(str(old_db)) as conn:
    conn.executescript(RS._SCHEMA.split('CREATE TABLE IF NOT EXISTS reactions')[0])
    for table, column, decl in RS._ADDED_COLUMNS:
        present = {row[1] for row in conn.execute(f'PRAGMA table_info({table})').fetchall()}
        if column not in present:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
    conn.execute(
        'INSERT INTO goals(id,brain_id,owner,revision,status,session_id,request_ref,idempotency_key,output_root,'
        "budget_calls,calls_used,paused,created_at,updated_at) VALUES('g_old','b','o',1,'active','','','k','/tmp',"
        '4,0,0,1,1)'
    )
columns_before = table_columns(old_db, RS.PRE_A1_TABLES)
RS.GoalStore(old_db)
backup = Path(str(old_db) + '.pre-a3.bak')
first_mtime = backup.stat().st_mtime if backup.is_file() else None
RS.GoalStore(old_db)
columns_after = table_columns(old_db, RS.PRE_A1_TABLES)
with sqlite3.connect(str(old_db)) as conn:
    has_a3_tables = all(
        conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (t,)).fetchone()
        for t in RS.A3_TABLES
    )
check(
    'A13 nâng lên A3: sao lưu pre-a3 đúng một lần, bảng cũ không đổi cột, có đủ bảng A3',
    first_mtime is not None
    and backup.stat().st_mtime == first_mtime
    and columns_before == columns_after
    and has_a3_tables,
)

# ---- A16: không có ký tự gạch dài ----

LONG_DASH = '\u2014'
scanned = [
    ROOT / 'server' / name
    for name in (
        'resonance_learning.py',
        'resonance.py',
        'resonance_store.py',
        'resonance_api.py',
        'resonance_heartbeat.py',
    )
]
scanned += [ROOT / 'dashboard' / name for name in ('chat-resonance.js', 'resonance-agent.js')]
scanned += [ROOT / 'dashboard' / 'i18n' / name for name in ('vi.json', 'en.json')]
offenders = [
    str(f.name) for f in scanned if f.is_file() and LONG_DASH in f.read_text(encoding='utf-8')
]
check('A16 không có ký tự gạch dài trong mã, i18n và thiết kế A3', not offenders, offenders)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
