"""Resonance pilot 3: a STAGED call ceiling for an achieve goal revised through feedback (fake engine).

    python tests/run.py resonance_achieve_stages -v

Tool-path review (point 1): an overall ceiling NAOTA_RESONANCE_CALL_CEILING=2 cannot tell the first
draft's turn from the revision's; if the first draft falls short, the runtime schedules a redo on
its own and spends the revision's turn. Pilot 3's runner therefore sets a CUMULATIVE ceiling per
stage: 1 until valid feedback is attached to the goal, then 2. The ledger is never reset.

This checks exactly that mechanism on a real SQLite store, the real advance path and a FAKE engine:
- ceiling 1: when the first draft falls short, the next wake does NOT call the engine a second
  time (blocked before the call), even after a "restart" (a new store object on the same file);
- when the first draft passes its self-checks the goal waits for the user, and waking it again
  calls no model;
- feedback attached to the goal (revise_goal, like op=update) and the ceiling raised to 2: EXACTLY
  one more turn, its prompt carrying the feedback and the previous draft; the following wake adds
  none.
No real model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-stages-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402  - A1: Resonance is switched on per assistant

RA.preapprove()  # A4: the owner allows the scope right after creating it (D1); see _resonance_agent.preapprove

_fails = []
HOUR = 3600
WEEK = 7 * 24 * HOUR
SESSION = 's-stages'
DELIV = 'Docs/huong-dan-nhan-hang.md'
USER = (
    'Anh cần một bản hướng dẫn nhận hàng ở kho cho nhân viên mới. Em lo việc này giúp anh tới khi anh thấy dùng '
    'được thì thôi. Lưu ở Docs/huong-dan-nhan-hang.md. Có mục "Lỗi hay gặp".'
)
FEEDBACK = 'Bước đối chiếu phiếu giao khó hiểu quá, em thêm một ví dụ cụ thể.'
GOOD = '# Hướng dẫn nhận hàng\n\n1. Đếm số kiện.\n2. Đối chiếu phiếu giao.\n\n## Lỗi hay gặp\n\n- Ký trước khi đếm.\n'
BAD = '# Hướng dẫn nhận hàng\n\n1. Đếm số kiện.\n'
REVISED = (
    GOOD
    + '\nVí dụ đối chiếu: phiếu ghi 10 thùng mã A12, thực nhận 9 thì ghi thiếu 1 cạnh chữ ký.\n'
)
GOAL_PROPOSAL = {
    'understanding': 'Bản hướng dẫn nhận hàng cho nhân viên mới, sửa theo góp ý tới khi anh dùng được',
    'criteria': [
        {
            'description': 'Bản hướng dẫn có mục Lỗi hay gặp',
            'evaluator': 'artifact_contract',
            'params': {'path': DELIV, 'must_contain': ['Lỗi hay gặp']},
        },
        {
            'description': 'Anh xác nhận bản hướng dẫn dùng được',
            'evaluator': 'human_confirmation',
        },
    ],
    'relevant_quote': 'Em lo việc này giúp anh tới khi anh thấy dùng được thì thôi',
    'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
    'stage': 'delivery',
    'mode': 'achieve',
}


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.t = now

    def __call__(self):
        return self.t


class FakeEngine:
    """Answers each query with the next text in line (repeating the last one)."""

    def __init__(self, texts):
        self.texts = list(texts)
        self.queries = 0
        self.prompts = []
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.prompts.append(prompt)
        text = self.texts[min(self.queries - 1, len(self.texts) - 1)]
        yield {'type': 'final', 'content': text, 'tokens_in': 10, 'tokens_out': 20}


class FakeEvidence:
    def __init__(self):
        self.items = {}

    def put(self, goal, action_id, text, metadata):
        evidence_id = f'ev_{len(self.items) + 1}'
        self.items[evidence_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(),
        }
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


# ONE shared fake evidence store: evidence ids must be unique as in the real EvidenceStore; a new
# store each time would hand out the same ids and the second attachment would be ignored.
EVIDENCE = FakeEvidence()


async def _notes(goal, kind, text, card=''):
    return True


def principal_of(brain):
    return RS.Principal('agent', 'naota', brain)


def world(name):
    """A store and a brain of its own: the ceiling is OVERALL per store, so two cases must not share one."""
    brain = Path(tempfile.mkdtemp(prefix=f'brain-{name}-')).resolve()
    (brain / 'Naota').mkdir(parents=True)
    db_path = _STATE / f'{name}.sqlite3'
    RA.enable(
        RS.GoalStore(db_path), brain
    )  # A1: the goal belongs to an assistant enabled in this store
    return str(brain), db_path


def make_goal(brain, db_path, message_id=1):
    store = RS.GoalStore(db_path)
    principal = principal_of(brain)
    forming_deps = R.GoalDeps(
        engine_factory=lambda system, tag: (None, {'blocked': 'không gọi'}),
        budget=R.CallBudget(0),
        store=store,
    )
    context = {
        'principal': principal,
        'brain_root': brain,
        'session_id': SESSION,
        'message_id': message_id,
        'user_text': USER,
        'constraints': [],
        'budget_calls': 4,
        'proposal': GOAL_PROPOSAL,
        **RA.ctx(store.agent(brain, RA.SLUG)),
    }
    goal = asyncio.run(R.form_goal(R.message_ref(SESSION, message_id), context, forming_deps))
    return goal, principal


def deps_for(brain, db_path, engine, clock):
    def engine_factory(system_prompt, tag):
        return engine, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}

    return R.GoalDeps(
        engine_factory=engine_factory,
        budget=R.CallBudget(0),
        clock=clock,
        store=RS.GoalStore(db_path),
        principal=principal_of(brain),
        brain_root=brain,
        evidence=EVIDENCE,
        notify=_notes,
    )


def advance(goal_id, deps, kind='wake'):
    return asyncio.run(R.advance(goal_id, {'kind': kind}, deps))


def ledger_used(db_path):
    connection = sqlite3.connect(str(db_path))
    used = int(connection.execute('SELECT COALESCE(SUM(calls_used),0) FROM goals').fetchone()[0])
    connection.close()
    return used


def set_ceiling(calls):
    os.environ['NAOTA_RESONANCE_CALL_CEILING'] = str(calls)


def has_work_wake(store, principal, goal_id):
    return any(wake['kind'] == 'work' for wake in store.wakes(principal, goal_id))


def block_reason(store, principal, goal_id):
    return (store.run_state(principal, goal_id) or {}).get('block_reason')


# ---- Case 1: the first draft falls SHORT; the stage-1 ceiling blocks the redo ----
retry_brain, retry_db = world('retry')
retry_goal, retry_principal = make_goal(retry_brain, retry_db)
set_ceiling(1)
retry_clock = Clock()
retry_engine = FakeEngine([BAD, GOOD])


def advance_retry(kind='wake'):
    return advance(retry_goal.id, deps_for(retry_brain, retry_db, retry_engine, retry_clock), kind)


first = advance_retry('start')
check(
    'trần 1: bản đầu một lượt engine, thiếu mục bắt buộc nên not_met',
    retry_engine.queries == 1 and first.verdict == 'not_met',
)
check(
    'runtime tự hẹn làm lại (đúng rủi ro review nêu)',
    has_work_wake(RS.GoalStore(retry_db), retry_principal, retry_goal.id),
)
retry_clock.t += WEEK
advance_retry()
check(
    'trần 1: lần đánh thức làm lại KHÔNG gọi engine lần hai',
    retry_engine.queries == 1 and ledger_used(retry_db) == 1,
)
reopened = RS.GoalStore(retry_db)
check(
    'trần 1: mục tiêu bị chặn vì hết hạn mức, không còn lịch làm việc',
    block_reason(reopened, retry_principal, retry_goal.id) == 'budget'
    and not has_work_wake(reopened, retry_principal, retry_goal.id),
)
retry_clock.t += HOUR
advance_retry()  # a new store on the same file: as if the server were rebuilt
check(
    'trần 1, sau khi dựng lại kho: vẫn không gọi thêm, sổ giữ nguyên',
    retry_engine.queries == 1 and ledger_used(retry_db) == 1,
)

# ---- Case 2: the happy path: first draft, wait for the user, feedback, revision ----
happy_brain, happy_db = world('happy')
happy_goal, happy_principal = make_goal(happy_brain, happy_db)
set_ceiling(1)
happy_clock = Clock()
happy_engine = FakeEngine([GOOD, REVISED, REVISED])


def advance_happy(kind='wake'):
    return advance(happy_goal.id, deps_for(happy_brain, happy_db, happy_engine, happy_clock), kind)


first = advance_happy('start')
store = RS.GoalStore(happy_db)
check(
    'bản đầu: một lượt, tự kiểm đạt, chờ người dùng xác nhận',
    happy_engine.queries == 1
    and first.verdict == 'unknown'
    and block_reason(store, happy_principal, happy_goal.id) == 'human_confirmation',
)
deliverable = Path(happy_brain) / DELIV
first_draft = deliverable.read_bytes()
happy_clock.t += HOUR
advance_happy()
check(
    'đang chờ người dùng: đánh thức lại không gọi model',
    happy_engine.queries == 1 and ledger_used(happy_db) == 1,
)

# Feedback arrives in a chat turn (like naota_goal op=update): one real field changes and the
# intent is chained on.
before_feedback = store.get(happy_principal, happy_goal.id)
revised_goal, relation, _kept = R.revise_goal(
    store,
    happy_principal,
    happy_goal.id,
    before_feedback.revision,
    {
        'constraints': ['Bước đối chiếu phiếu giao có một ví dụ cụ thể'],
        'relevant_quote': 'em thêm một ví dụ cụ thể',
    },
    {
        'message_ref': R.message_ref(SESSION, 2),
        'session_id': SESSION,
        'message_id': 2,
        'user_text': FEEDBACK,
        'constraints': [],
        'user_unsure': False,
        'reason': 'góp ý của người dùng',
    },
)
check(
    'góp ý: cùng mục tiêu, revision tăng đúng 1',
    revised_goal.id == happy_goal.id
    and revised_goal.revision == before_feedback.revision + 1
    and relation != 'none',
)
new_intent = store.get_intent(happy_principal, revised_goal.intent_id) or {}
check(
    'góp ý: ý định mới là lời góp ý, nối về ý định trước',
    new_intent.get('text') == FEEDBACK
    and new_intent.get('prev_intent_id') == before_feedback.intent_id,
)
check(
    'góp ý: giữ tiêu chí người dùng xác nhận và đường dẫn sản phẩm',
    any(c.get('evaluator') == 'human_confirmation' for c in revised_goal.criteria)
    and R._deliverable_rel(revised_goal) == DELIV,
)
check(
    'góp ý: có lịch làm lại cho revision mới',
    has_work_wake(store, happy_principal, happy_goal.id),
)

# Stage change: raise the CUMULATIVE ceiling to 2 without resetting the ledger. In the runner the
# feedback chat turn runs on a server whose pulse is PAUSED, so nobody claims the redo before the
# stage-2 server comes up. If the pulse ran with ceiling 1 that redo would be blocked for budget
# (as in case 1) and stage 2 would not continue on its own: the runner must not edit the store to
# unblock it.
set_ceiling(2)
happy_clock.t += 60
advance_happy()
check(
    'giai đoạn 2 (trần 2): thêm ĐÚNG một lượt cho bản sửa',
    happy_engine.queries == 2 and ledger_used(happy_db) == 2,
)
revision_prompt = happy_engine.prompts[-1] if happy_engine.prompts else ''
check(
    'prompt bản sửa có lời góp ý và bản trước',
    FEEDBACK in revision_prompt and 'Đối chiếu phiếu giao' in revision_prompt,
)
check('bản sửa thay bản đầu trên đĩa', deliverable.read_bytes() != first_draft)
check(
    'bản sửa: lại chờ người dùng xác nhận',
    block_reason(store, happy_principal, happy_goal.id) == 'human_confirmation',
)
happy_clock.t += HOUR
advance_happy()
check(
    'giai đoạn 2: đánh thức lại không gọi thêm (tổng 2)',
    happy_engine.queries == 2 and ledger_used(happy_db) == 2,
)
third_turn = RS.GoalStore(happy_db).begin_action(
    happy_principal,
    happy_goal.id,
    store.get(happy_principal, happy_goal.id).revision,
    'work',
    lease_until=happy_clock() + 60,
    now=happy_clock(),
    intent=RA.pin(store, happy_brain),
)
check('giai đoạn 2: lượt thứ ba không giữ được chỗ trước lượt gọi', third_turn is None)

# ---- The runner's chat-turn ledger ----
sys.path.insert(0, str(Path(__file__).parent))
import _e2e_pilot_guard as G  # noqa: E402

ledger_path = _STATE / 'chat-turns.json'
chat_ledger = G.TurnLedger(ledger_path, 2)
check('sổ chat: giữ chỗ lượt 1', chat_ledger.reserve('s1'))


def _send_that_times_out():
    raise TimeoutError('hết giờ')


try:
    _send_that_times_out()
except TimeoutError:
    chat_ledger.settle('s1', 'timeout')
check(
    'sổ chat: lượt hết giờ vẫn được tính',
    chat_ledger.used() == 1 and chat_ledger.entries()[0]['status'] == 'timeout',
)
check('sổ chat: không giữ lại cùng lượt (không thử lại)', not chat_ledger.reserve('s1'))
check('sổ chat: đối tượng mới đọc lại đúng số đã giữ', G.TurnLedger(ledger_path, 2).used() == 1)
check('sổ chat: giữ được lượt 2', G.TurnLedger(ledger_path, 2).reserve('s4'))
check('sổ chat: hết chỗ thì từ chối lượt thứ ba', not G.TurnLedger(ledger_path, 2).reserve('s7'))

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
print(f"\n{'FAIL' if _fails else 'OK'}: {len(_fails)} lỗi")
raise SystemExit(1 if _fails else 0)
