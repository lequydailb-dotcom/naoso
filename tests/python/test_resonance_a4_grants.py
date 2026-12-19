"""Resonance A4: sản phẩm được nộp qua một hợp đồng của host, trong phạm vi chủ dự án đã cho phép (thiết kế chốt, D1).

    python tests/run.py resonance_a4_grants -v

Dùng kho SQLite thật, engine GIẢ và đồng hồ giả, nên không gọi model thật. Mỗi ca có kho và brain riêng. Tên ca lấy
theo ma trận nghiệm thu mục 12 của resonance-a4-handoff-grants. Với ca âm, khi liên quan thì kiểm đủ ba mặt: không có
gốc quyền, không đọc đích vào prompt, không đăng và không giữ lượt nền.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

STATE_DIR = Path(tempfile.mkdtemp(prefix='naota-res-a4-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import resonance_grants as G  # noqa: E402
import resonance_store as RS  # noqa: E402
import turn_context  # noqa: E402
import _resonance_agent as RA  # noqa: E402

failures = []


def check(name, cond, detail=''):
    tail = '' if cond or not detail else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + tail)
    if not cond:
        failures.append(name)


DELIV = 'Inbox/ban-tom-tat.md'
GOOD = '# Tóm tắt\n\nMột bản tóm tắt đủ dài để qua tiêu chí, có mục Kết luận.\n\n## Kết luận\n\nXong.\n'
USER = (
    'Em lo giúp anh bản tóm tắt cuộc họp tới khi anh thấy dùng được. Ghi vào Inbox/ban-tom-tat.md.'
)
QUOTE = 'Em lo giúp anh bản tóm tắt cuộc họp'


def sha_text(text):
    return R._sha(text.encode('utf-8'))


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = start

    def __call__(self):
        return self.t


class FakeEngine:
    """Engine giả: luôn trả cùng một văn bản, đếm số lần được hỏi và giữ lại các prompt."""

    def __init__(self, text=GOOD):
        self.text = text
        self.queries = 0
        self.prompts = []
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.prompts.append(prompt)
        yield {'type': 'final', 'content': self.text, 'tokens_in': 1, 'tokens_out': 1}


class EvidenceShelf:
    def __init__(self):
        self.items = {}

    def put(self, goal, label, text, meta):
        evidence_id = f'ev_{len(self.items) + 1}'
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self.items[evidence_id] = {'text': text, 'content_hash': digest}
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


SHELF = EvidenceShelf()


async def silent_notify(goal, kind, text, card=''):
    return True


@contextlib.contextmanager
def boot_as(boot_id):
    """Giả như host đã khởi động lại: đổi BOOT_ID trong lúc chạy khối lệnh."""
    previous = R.BOOT_ID
    R.BOOT_ID = boot_id
    try:
        yield
    finally:
        R.BOOT_ID = previous


class World:
    """Một kho, một brain và một trợ lý đang bật."""

    count = 0

    def __init__(self, name):
        World.count += 1
        self.brain = str(Path(tempfile.mkdtemp(prefix=f'brain-a4-{name}-')).resolve())
        (Path(self.brain) / 'Naota').mkdir(parents=True)
        self.store = RS.GoalStore(STATE_DIR / f'{name}.sqlite3')
        self.agent = RA.enable(self.store, self.brain)
        self.p = RS.Principal('agent', self.agent['agent_key'], self.brain)
        self.owner = RA.owner(self.brain)
        self.clock = FakeClock()
        self.eng = FakeEngine()
        self.message_no = 0
        self.sid = f's-{name}'

    @classmethod
    def granted(cls, name):
        """Mục tiêu đã có phạm vi; lượt cập nhật kế tiếp mở được liên kết grant. Trả (world, goal)."""
        world = cls(name)
        mid, ref = world.next()
        with world.turn(mid):
            goal = world.create(mid, ref, hold=False)
        world.approve(goal)
        return world, world.current(goal)

    # ---- dựng phụ thuộc và lượt ----
    def deps(self, engine=None):
        chosen = engine or self.eng
        spec = {'provider': 'fake', 'model': 'fake-1', 'text_only': True}
        return R.GoalDeps(
            engine_factory=lambda s, t: (chosen, spec),
            budget=R.CallBudget(0),
            clock=self.clock,
            store=self.store,
            principal=RS.Principal('agent', 'naota', self.brain),
            brain_root=self.brain,
            evidence=SHELF,
            notify=silent_notify,
        )

    def next(self):
        self.message_no += 1
        return self.message_no, R.message_ref(self.sid, self.message_no)

    def ag(self):
        return self.store.agent(self.brain, RA.SLUG)

    def seq(self, given):
        return self.store.authority_seq() if given is None else given

    def criteria(self, path=DELIV):
        return [
            {
                'description': 'Có mục Kết luận',
                'evaluator': 'artifact_contract',
                'params': {'path': path, 'must_contain': ['Kết luận']},
            }
        ]

    def proposal(self, path=DELIV):
        return {
            'understanding': 'Bản tóm tắt cuộc họp',
            'relevant_quote': QUOTE,
            'criteria': self.criteria(path),
            'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
            'stage': 'delivery',
            'mode': 'achieve',
        }

    def create(self, mid, ref, text=USER, path=DELIV, hold=True, seq=None):
        hold_until = self.clock() + R.HANDOFF_HOLD_S if hold else None
        context = {
            'principal': self.p,
            'brain_root': self.brain,
            'session_id': self.sid,
            'message_id': mid,
            'user_text': text,
            'constraints': [],
            'budget_calls': 4,
            'proposal': self.proposal(path),
            'hold_until': hold_until,
            'authority_seq': self.seq(seq),
            **RA.ctx(self.ag()),
        }
        no_engine = R.GoalDeps(
            engine_factory=lambda s, t: (None, {}), budget=R.CallBudget(0), store=self.store
        )
        return asyncio.run(R.form_goal(ref, context, no_engine))

    def revise_context(self, mid, ref, hold_until, seq, **extra):
        return {
            'message_ref': ref,
            'session_id': self.sid,
            'message_id': mid,
            'user_text': USER,
            'constraints': [],
            **extra,
            'hold_until': hold_until,
            'authority_seq': seq,
            **RA.ctx(self.ag()),
        }

    def revise(
        self, goal, mid, ref, path=DELIV, understanding='Bản tóm tắt cuộc họp, bản sửa', seq=None
    ):
        change = {
            'understanding': understanding,
            'relevant_quote': QUOTE,
            'criteria': self.criteria(path),
        }
        context = self.revise_context(
            mid,
            ref,
            self.clock() + R.HANDOFF_HOLD_S,
            self.seq(seq),
            user_unsure=False,
            reason='góp ý',
        )
        return R.revise_goal(self.store, self.p, goal.id, goal.revision, change, context)[0]

    def turn(self, mid, seq=None, text=USER):
        return RA.turn(self.ag(), self.sid, mid, text, self.brain, store=self.store, seq=seq)

    def submit(self, content=GOOD, path=DELIV, **extra):
        payload = {'path': path, 'content': content, **extra}
        return R.submit_deliverable(turn_context.current(), payload, self.deps())

    def adv(self, eng=None):
        return asyncio.run(R.tick(self.store, self.clock(), lambda bid: self.deps(eng)))

    def after_hold(self):
        self.clock.t += R.HANDOFF_HOLD_S + 1
        return self.adv()

    def ticks(self, count=2, step=3700):
        results = []
        for _ in range(count):
            self.clock.t += step
            results.append(asyncio.run(R.tick(self.store, self.clock(), lambda bid: self.deps())))
        return results

    def settle(self, goal):
        """Một lần thức của lịch `settle`, đúng đường scheduler gọi: chỉ đối soát lần đăng đã chốt."""
        return asyncio.run(R.advance(goal.id, {'kind': 'settle'}, self.deps()))

    def reopen(self):
        self.store = RS.GoalStore(self.store.path)

    # ---- lệnh của chủ dự án ----
    def command(self, goal, name, body=None):
        return R.apply_command(self.store, self.owner, goal.id, name, body or {}, self.brain)

    def revoke(self, goal):
        return self.command(goal, 'revoke_grant', {'expected_revision': goal.revision})

    def resume(self, goal):
        return self.command(goal, 'resume')

    def approve(self, goal, **override):
        scope = self.store.scope_state(self.owner, goal.id)
        current = self.store.get(self.owner, goal.id)
        drafts = self.store.submissions(
            self.owner, goal.id, limit=1, statuses=('awaiting_scope',), revision=current.revision
        )
        body = {
            'request_id': (scope.get('request') or {}).get('id', ''),
            'path': R._deliverable_rel(current),
        }
        if drafts:
            body.update(submission_id=drafts[0]['id'], sha256=drafts[0]['sha256'])
        body.update(override)
        return self.command(goal, 'approve_scope', body)

    def feedback(self, goal, kind):
        revision = self.current(goal).revision
        return R.apply_feedback(
            self.store, self.owner, goal.id, kind, {'expected_revision': revision}, self.brain
        )

    # ---- đọc trạng thái ----
    def current(self, goal):
        return self.store.get(self.owner, goal.id)

    def calls_used(self, goal):
        return self.current(goal).calls_used

    def block(self, goal):
        return (self.store.run_state(self.owner, goal.id) or {}).get('block_reason')

    def binding(self, goal, ref):
        return self.store.turn_binding(self.owner, goal.id, goal.revision, ref)

    def scope(self, goal):
        return self.store.scope_state(self.owner, goal.id)

    def subs(self, goal):
        return self.store.submissions(self.owner, goal.id, limit=50)

    def sub(self, submission_id):
        return self.store.submission(self.owner, submission_id)

    def sub_status(self, submission_id):
        return self.sub(submission_id)['status']

    def events(self, goal, kind):
        return [ev for ev in self.store.events(self.owner, goal.id) if ev['kind'] == kind]

    def adopted(self, goal):
        return len(self.events(goal, 'artifact_adopted'))

    def actions(self, goal, kind, status=None):
        acts = [a for a in self.store.actions(self.owner, goal.id) if a['kind'] == kind]
        return [a for a in acts if status is None or a['status'] == status]

    def settle_wakes(self, goal):
        return [wk for wk in self.store.wakes(self.owner, goal.id) if wk['kind'] == 'settle']

    def published_sha(self, goal):
        return (self.store.published(self.owner, goal.id, DELIV) or {}).get('sha256')

    # ---- file đích và kho ----
    def target(self):
        return Path(self.brain) / DELIV

    def write_target(self, text):
        self.target().parent.mkdir(parents=True, exist_ok=True)
        self.target().write_text(text, encoding='utf-8')

    def target_text(self):
        return self.target().read_text(encoding='utf-8')

    def has(self, text):
        """File đích đúng nội dung; thiếu file thì False chứ không ném lỗi (ca đối chứng trên head cũ chạy hết)."""
        return self.target().is_file() and self.target_text() == text

    def note_write(self, ref, content, tool_id):
        call = {
            'type': 'tool_call',
            'name': 'Write',
            'id': tool_id,
            'input': {'file_path': str(self.target()), 'content': content},
        }
        R.note_turn_event(ref, self.brain, call)
        R.note_turn_event(
            ref, self.brain, {'type': 'tool_result', 'tool_use_id': tool_id, 'is_error': False}
        )

    def handoff(self, goal, ref):
        return R.handoff_after_turn(goal.id, ref, self.deps())

    def reconcile(self, goal):
        return R._reconcile(self.current(goal), self.deps(), self.clock())

    def host_publish(self, goal, submission_id):
        return R.host_publish(
            self.current(goal), self.sub(submission_id), self.deps(), self.clock()
        )

    def intent(self, submission_id, base=None, **extra):
        return self.store.publish_intent(self.p, submission_id, DELIV, base, {}, **extra)

    def commit(self, action_id):
        return self.store.publish_commit(self.p, action_id, lambda: None)

    @contextlib.contextmanager
    def sql(self):
        conn = sqlite3.connect(str(self.store.path))
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def stale_err(action):
    try:
        action()
    except RS.ConflictError as e:
        return 'scope_request_stale' in str(e)
    return False


def revise_in_new_turn(world, goal, **extra):
    """Mở một tin mới, sửa mục tiêu trong lượt đó và nộp bản mặc định. Trả (goal mới, kết quả nộp, ref)."""
    mid, ref = world.next()
    with world.turn(mid):
        revised = world.revise(goal, mid, ref, **extra)
        submitted = world.submit()
    return revised, submitted, ref


def fresh_goal(world, hold=True):
    mid, ref = world.next()
    with world.turn(mid):
        goal = world.create(mid, ref, hold=hold)
    return goal, mid, ref


# ---- G1, G2: narrow chỉ được thu hẹp ----
PARENT = {
    'goal_id': 'g',
    'brain_id': 'b',
    'actions': ['read_deliverable', 'submit', 'publish'],
    'write_paths': ['a.md'],
    'read_paths': ['a.md'],
    'recipients': [],
}
wider_child = {
    'goal_id': 'g',
    'brain_id': 'b',
    'actions': ['submit', 'publish'],
    'write_paths': ['a.md', 'b.md'],
    'read_paths': [],
    'recipients': ['tro-ly-khac'],
}
narrowed, _why = G.narrow(PARENT, wider_child)
check(
    'G1 narrow: phần giao của cha và con; người nhận cha không có thì bị bỏ',
    narrowed['actions'] == ['publish', 'submit']
    and narrowed['write_paths'] == ['a.md']
    and narrowed['recipients'] == []
    and narrowed['read_paths'] == [],
    narrowed,
)
check(
    'G2 narrow: con trỏ sang mục tiêu khác thì bị từ chối',
    G.narrow(PARENT, {**PARENT, 'goal_id': 'khac'}) == (None, 'scope_mismatch'),
)
check(
    'G2 narrow: có thao tác lạ thì danh sách thao tác sau khi giao là rỗng',
    G.narrow(PARENT, {**PARENT, 'actions': ['publish', 'communicate']})[0]['actions'] == [],
)

# ---- G13, G45: khoá đường (D15) ----
path_brain = str(Path(tempfile.mkdtemp(prefix='brain-a4-path-')).resolve())
(Path(path_brain) / 'Inbox').mkdir()


def key_of(rel):
    return G.path_key(path_brain, rel)


check(
    'G45 _brain_file hiện tại chấp nhận a/../a (đính chính vòng 3), còn khoá đường A4 từ chối',
    R._brain_file(path_brain, 'Inbox/../Inbox/x.md') is not None
    and key_of('Inbox/../Inbox/x.md') is None,
)
check('G45 đoạn `.` bị từ chối', key_of('./Inbox/x.md') is None)
check(
    'G13 `..` thoát khỏi brain, đường tuyệt đối và ký tự điều khiển đều bị từ chối',
    key_of('../x.md') is None
    and key_of(str(Path(path_brain) / 'Inbox' / 'x.md')) is None
    and key_of('Inbox/x\x01.md') is None,
)
check(
    'G13 đuôi file lạ và các thư mục cấm đều bị từ chối',
    all(
        key_of(rel) is None
        for rel in ('Inbox/x.py', 'agents/x.md', 'memory/facts/x.md', '.claude/x.md')
    ),
)
if os.name == 'nt':
    check(
        'G45 trên Windows: khác chữ hoa thường vẫn ra cùng một khoá',
        key_of('INBOX/X.md') == key_of('Inbox/x.md') == 'inbox/x.md',
    )
else:
    check('G45 trên POSIX: khoá giữ nguyên chữ hoa thường', key_of('Inbox/x.md') == 'Inbox/x.md')

# ---- G22: bảng khả năng của từng engine ----
caps = G.engine_caps
check(
    'G22 Claude: có khoá lượt, nộp qua công cụ, có biên nhận Write',
    caps('anthropic-cli') == {'turn_key': True, 'submit_tool': True, 'observed_write': True},
)
check(
    'G22 Codex và engine API: nộp qua công cụ, không có biên nhận Write',
    caps('openai-oauth')['submit_tool']
    and not caps('openai-oauth')['observed_write']
    and caps('openrouter')['submit_tool'],
)
check(
    'G22 Grok và Antigravity: không có khoá lượt, không nhận bàn giao từ chat',
    not caps('grok-cli')['turn_key'] and not caps('antigravity-cli')['submit_tool'],
)

# ---- G27, G51 tới G55, G73 tới G79: lời chat không tự cấp quyền (D1) ----
CHAT_TEXTS = {
    'G54 lệnh trực tiếp': 'Ghi vào Inbox/ban-tom-tat.md bản tóm tắt. Em lo giúp anh bản tóm tắt cuộc họp.',
    'G51 phủ định': 'Em lo giúp anh bản tóm tắt cuộc họp, đừng ghi vào Inbox/ban-tom-tat.md.',
    'G73 điều kiện': 'Em lo giúp anh bản tóm tắt cuộc họp. Nếu anh duyệt sau, ghi vào Inbox/ban-tom-tat.md.',
    'G74 câu hỏi': 'Em lo giúp anh bản tóm tắt cuộc họp. Có nên ghi vào Inbox/ban-tom-tat.md?',
    'G79 ví dụ minh họa': 'Em lo giúp anh bản tóm tắt cuộc họp. Đây là ví dụ minh họa. Ghi vào Inbox/ban-tom-tat.md.',
    'G79 câu cần dịch': 'Em lo giúp anh bản tóm tắt cuộc họp. Ghi vào Inbox/ban-tom-tat.md là câu cần dịch.',
}
for label, text in CHAT_TEXTS.items():
    w = World('d1-' + label.split()[0].lower())
    mid, ref = w.next()
    with w.turn(mid, text=text):
        g = w.create(mid, ref, text=text)
    scope = w.scope(g)
    w.after_hold()
    check(
        f'{label}: chờ chủ dự án cho phép; không gốc, không gọi model, không ghi file',
        scope['state'] == 'pending'
        and scope['root'] is None
        and w.eng.queries == 0
        and not w.target().exists()
        and w.calls_used(g) == 0
        and w.block(g) == 'scope_pending',
        scope,
    )
try:
    w.store.begin_action(
        w.p, g.id, g.revision, 'work', lease_until=9e18, now=1.0, intent=RA.pin(w.store, w.brain)
    )
    lease_taken = True
except RS.GrantError as e:
    lease_taken = str(e) == 'scope_pending'
check(
    'G15 giữ lượt khi chưa có phạm vi: GrantError(scope_pending) và không có lượt nào bị giữ',
    lease_taken is True and w.calls_used(g) == 0,
)

# ---- G57: lập, nộp nháp, hết lượt chat, chủ dự án cho phép: đăng đúng bản đó, 0 lượt model ----
w = World('g57')
mid, ref = w.next()
with w.turn(mid):
    g = w.create(mid, ref)
    draft = w.submit()
check(
    'G57 nộp lúc chưa có phạm vi: giữ thành nháp awaiting_scope, chưa ghi file',
    draft.get('ok') and draft['status'] == 'awaiting_scope' and not w.target().exists(),
    draft,
)
check(
    'G61 bản nháp không đăng được (publish_intent chỉ nhận candidate)',
    w.intent(draft['submission_id'])['status'] == 'not_candidate',
)
handed = w.handoff(g, ref)
draft_binding = w.binding(g, ref)
check(
    'G57 cuối lượt: liên kết draft được niêm, không đăng, không giữ lượt',
    draft_binding['authority'] == 'draft'
    and draft_binding['status'] == 'sealed'
    and not w.target().exists()
    and w.eng.queries == 0,
    (handed, draft_binding),
)
approval = w.approve(g)
by_source = {s['source']: s for s in w.subs(g)}
scope = w.scope(g)
check(
    'G57 Cho phép: đăng đúng bản nháp, 0 lượt model',
    approval.get('ok')
    and approval.get('publish') == 'succeeded'
    and w.target_text() == GOOD
    and w.eng.queries == 0
    and w.calls_used(g) == 0,
    approval,
)
check(
    'G57 trong sổ: bản nháp promoted, bản approved_draft published và đã tiếp nhận, gốc là owner_approved',
    by_source['submit_tool']['status'] == 'promoted'
    and by_source['approved_draft']['status'] == 'published'
    and by_source['approved_draft']['adopted_at']
    and scope['state'] == 'granted'
    and scope['root']['source'] == 'owner_approved',
    (by_source, scope),
)
check(
    'G57 tiếp nhận đúng một lần (một sự kiện artifact_adopted, nguồn owner_approval)',
    [ev['source'] for ev in w.events(g, 'artifact_adopted')] == ['owner_approval'],
)
check(
    'G57 liên kết approval ghim gốc mới; liên kết draft đã đóng',
    w.binding(g, ref)['status'] == 'closed',
)
check(
    'G59 bấm lại thẻ đã duyệt: scope_request_stale, không sinh thêm gốc',
    stale_err(lambda: w.approve(g)) and len([root for root in [w.scope(g)['root']] if root]) == 1,
)

# ---- G58: chủ dự án bấm Không ----
w = World('g58')
mid, ref = w.next()
with w.turn(mid):
    g = w.create(mid, ref)
    w.submit()
w.handoff(g, ref)
w.command(g, 'deny_scope', {'request_id': w.scope(g)['request']['id']})
w.clock.t += 60
w.adv()
check(
    'G58 Không: bản nháp rejected, không gốc, không đăng, không gọi model',
    [s['status'] for s in w.subs(g)] == ['rejected']
    and w.scope(g)['root'] is None
    and w.scope(g)['state'] == 'denied'
    and not w.target().exists()
    and w.eng.queries == 0,
)
check(
    'G58 sau khi bấm Không: host không tự mở lại yêu cầu cho cùng revision và đường',
    w.scope(g)['request'] is None,
)

# ---- G59: thẻ đã cũ ----
w = World('g59')
mid, ref = w.next()
with w.turn(mid):
    g = w.create(mid, ref)
    w.submit()
first_request = w.scope(g)['request']
first_draft = w.subs(g)[0]
with w.turn(mid):
    w.submit(content=GOOD + '\nBản thứ hai.\n', submission_key='v2')
check(
    'G59 đã có bản nháp mới hơn: thẻ mang bản cũ bị từ chối',
    stale_err(lambda: w.approve(g, submission_id=first_draft['id'], sha256=first_draft['sha256'])),
)
check(
    'G59 thẻ không mang bản nháp trong khi đã có bản nháp: bị từ chối',
    stale_err(lambda: w.approve(g, submission_id='', sha256='')),
)
check(
    'G25 đường gửi lên khác đường của yêu cầu: bị từ chối',
    stale_err(lambda: w.approve(g, path='Inbox/khac.md')),
)
mid2, ref2 = w.next()
with w.turn(mid2):
    g2 = w.revise(g, mid2, ref2)
check(
    'G59 sang revision mới: yêu cầu cũ superseded, bấm thẻ cũ không sinh gốc',
    stale_err(lambda: w.approve(g, request_id=first_request['id'])) and w.scope(g2)['root'] is None,
)

# ---- G24, G23: revision cùng đích tự có quyền, khác đích thì chờ ----
w = World('g24')
g, _mid, _ref = fresh_goal(w, hold=False)
w.approve(g)
mid2, ref2 = w.next()
with w.turn(mid2):
    g2 = w.revise(g, mid2, ref2)
    binding2 = w.binding(g2, ref2)
check(
    'G24 revision mới cùng đích: quyền revision tự cấp, không hỏi lại, lượt nhận liên kết grant',
    w.scope(g2)['state'] == 'granted'
    and w.scope(g2)['request'] is None
    and binding2['authority'] == 'grant',
)
mid3, ref3 = w.next()
with w.turn(mid3):
    g3 = w.revise(g2, mid3, ref3, path='Inbox/dich-moi.md')
w.after_hold()
scope3 = w.scope(g3)
check(
    'G23 đổi đích (câu trích hợp lệ): không cấp quyền, có yêu cầu expand, không gọi model, không ghi file mới',
    scope3['state'] == 'pending'
    and scope3['request']['kind'] == 'expand'
    and w.eng.queries == 0
    and not (Path(w.brain) / 'Inbox/dich-moi.md').exists(),
    scope3,
)

# ---- G17, G36: việc nền trong phạm vi nộp và đăng đúng một lần ----
w = World('g17')
g, _mid, _ref = fresh_goal(w, hold=False)
w.approve(g)
w.adv()
publishes = w.actions(g, 'publish')
background = [s for s in w.subs(g) if s['source'] == 'background_text']
check(
    'G36/G17 việc nền: một lượt model, file được tạo, mốc đúng sha, bản nộp published',
    w.eng.queries == 1
    and w.target_text() == GOOD
    and len(publishes) == 1
    and publishes[0]['status'] == 'succeeded'
    and background
    and background[0]['status'] == 'published'
    and w.published_sha(g) == sha_text(GOOD),
    (publishes, background),
)
check(
    'G17 ý định đăng mang liên kết và bản nộp, có mốc commit',
    publishes[0]['intent'].get('binding_id')
    and publishes[0]['intent'].get('submission_id') == background[0]['id']
    and publishes[0]['receipt'].get('commit_at'),
)
check(
    'G12 prompt của việc nền không chứa bản nháp chưa đăng',
    all('Bản thứ hai' not in prompt for prompt in w.eng.prompts),
)

# ---- G37: đích đã có bản của người dùng, không có baseline ----
w = World('g37')
w.write_target('bản của anh\n')
g, _mid, _ref = fresh_goal(w, hold=False)
w.approve(g)
w.adv()
check(
    'G37 file của người dùng không có baseline: conflict, file giữ nguyên, bản nộp ở trạng thái conflict',
    w.target_text() == 'bản của anh\n' and [s['status'] for s in w.subs(g)] == ['conflict'],
)

# ---- G41, G38, G39: lượt chat nộp B, có hoặc không có Write A ----
w, g = World.granted('g41')
g2, submitted, ref = revise_in_new_turn(w, g)
handed = w.handoff(g2, ref)
check(
    'G41 lượt chat nộp B trong quyền: cuối lượt host đăng và tiếp nhận, 0 lượt model',
    submitted['status'] == 'candidate'
    and handed == 'submission_published'
    and w.target_text() == GOOD
    and w.eng.queries == 0
    and w.adopted(g2) == 1,
    (submitted, handed),
)

TEXT_A = '# Tóm tắt A\n\nBản Write A.\n\n## Kết luận\n\nA.\n'
TEXT_B = '# Tóm tắt B\n\nBản nộp B.\n\n## Kết luận\n\nB.\n'


def write_a_then_submit_b(name, with_receipt):
    world, goal = World.granted(name)
    mid, ref = world.next()
    with world.turn(mid):
        revised = world.revise(goal, mid, ref)
        world.write_target(TEXT_A)
        if with_receipt:
            world.note_write(ref, TEXT_A, 'w1')
        world.submit(content=TEXT_B)
    return world, revised, world.handoff(revised, ref)


w, g2, handed = write_a_then_submit_b('g38', with_receipt=True)
in_place = [s['source'] for s in w.subs(g2) if s['status'] in ('adopted_in_place', 'published')]
check(
    'G38 Write A hợp lệ rồi nộp B: A được tiếp nhận trước, B đăng qua CAS, mốc cuối là B',
    handed == 'submission_published'
    and w.target_text() == TEXT_B
    and w.published_sha(g2) == sha_text(TEXT_B)
    and in_place.count('observed_write') == 1,
    handed,
)

w, g2, handed = write_a_then_submit_b('g39', with_receipt=False)
check(
    'G39 Write A không có biên nhận, nộp B: conflict, không ghi baseline B đè lên A',
    w.target_text() == TEXT_A
    and w.store.published(w.owner, g2.id, DELIV) is None
    and [s['status'] for s in w.subs(g2)] == ['conflict'],
    handed,
)

# ---- G10, G44, G46: khoá nộp, dấu vân tay, phát lại ----
w, g = World.granted('g10')
mid, ref = w.next()
with w.turn(mid):
    g2 = w.revise(g, mid, ref)
    first = w.submit(submission_key='k1')
    repeat = w.submit(submission_key='k1')
    changed = w.submit(content=GOOD + '\nkhác\n', submission_key='k1')
check(
    'G10 cùng khoá, cùng dấu vân tay: trả lại biên nhận cũ (replay), không có bản mới',
    repeat.get('replay')
    and repeat['submission_id'] == first['submission_id']
    and len(w.subs(g2)) == 1,
)
check(
    'G10 cùng khoá, khác nội dung: submission_conflict',
    changed.get('code') == 'submission_conflict',
)
dashboard_turn = turn_context.make('dashboard', session_id='x', message_id=1)
check(
    'G20 lời gọi ngoài một lượt có trợ lý: no_turn hoặc not_agent_turn',
    R.submit_deliverable(None, {'path': DELIV, 'content': GOOD}, w.deps())['code'] == 'no_turn'
    and R.submit_deliverable(dashboard_turn, {'path': DELIV, 'content': GOOD}, w.deps())['code']
    == 'not_agent_turn',
)
w.revoke(g2)
with w.turn(mid):
    replay_after = w.submit(submission_key='k1')
    brand_new = w.submit(content='mới hẳn sau thu hồi\n', submission_key='k2')
check(
    'G46 phát lại sau thu hồi trong cùng lượt: biên nhận cũ với trạng thái stale, không tác động mới',
    replay_after.get('replay') and replay_after['status'] == 'stale' and len(w.subs(g2)) == 1,
    replay_after,
)
check(
    'G5 lời nộp mới sau thu hồi: grant_revoked, không có bản nộp',
    brand_new.get('code') == 'grant_revoked',
    brand_new,
)

# ---- G43, G30: liên kết chọn theo đúng tin; hai mục tiêu cùng đích ----
w = World('g43')
for _ in range(2):
    extra_goal, _mid, _ref = fresh_goal(w, hold=False)
    w.approve(extra_goal)
goal_a, goal_b = [w.current(x) for x in w.store.list_open(w.owner)][:2]
mid, ref = w.next()
with w.turn(mid):
    goal_a2 = w.revise(goal_a, mid, ref)
    goal_b2 = w.revise(goal_b, mid, ref)
    ambiguous = w.submit()
    picked = w.submit(handoff=w.binding(goal_b2, ref)['id'])
check(
    'G43 hai mục tiêu cùng đích trong cùng tin: ambiguous_handoff; có handoff thì chọn đúng mục tiêu',
    ambiguous.get('code') == 'ambiguous_handoff'
    and picked.get('ok')
    and picked['goal_id'] == goal_b2.id,
    (ambiguous, picked),
)
other_mid, _other_ref = w.next()
with w.turn(other_mid):
    other = w.submit()
check(
    'G30 tin khác của cùng phiên không thấy liên kết của tin trước',
    other.get('code') == 'no_open_handoff',
)
with w.turn(mid):
    elsewhere = w.submit(path='Inbox/khac.md', submission_key='k1')
check(
    'G44 cùng khoá tuỳ chọn, cùng bytes nhưng khác đích: không trả biên nhận cũ (đích ngoài phạm vi lượt)',
    elsewhere.get('code') == 'path_not_in_scope',
    elsewhere,
)

# ---- G29, G70, G80 tới G84: thứ tự quyền do kho cấp ----
w, g = World.granted('g29')
mid, ref = w.next()
turn_seq = w.store.authority_seq()
with w.turn(mid, seq=turn_seq):
    g2 = w.revise(g, mid, ref, seq=turn_seq)
    w.revoke(g2)
    w.resume(g2)
    late = w.submit(content='sau cấp lại\n')
    g3 = w.revise(w.current(g2), mid, ref, understanding='sửa thêm trong lượt cũ', seq=turn_seq)
    binding3 = w.binding(g3, ref)
check(
    'G29 thu hồi rồi cấp lại khi lượt còn sống: lượt cũ không nộp được',
    late.get('code') == 'grant_revoked',
    late,
)
check(
    'G70 lượt cũ sửa mục tiêu để xin liên kết mới: không có liên kết (cổng ghim gốc chặn, không nhờ UNIQUE)',
    binding3 is None and w.scope(g3)['state'] == 'granted',
)

w, g = World.granted('g80')
mid, ref = w.next()
turn_seq = w.store.authority_seq()
w.revoke(g)
w.resume(g)
with w.turn(mid, seq=turn_seq):
    g2 = w.revise(w.current(g), mid, ref, seq=turn_seq)
    first_binding = w.binding(g2, ref)
    late = w.submit()
check(
    'G80/G81 lượt chưa chạm mục tiêu, thu hồi và cấp lại sau ảnh chụp: lần chạm đầu không nhận gốc mới',
    first_binding is None
    and late.get('code') in ('no_open_handoff', 'path_not_in_scope')
    and w.scope(g2)['state'] == 'granted',
    (first_binding, late),
)
mid2, ref2 = w.next()
with w.turn(mid2):
    g3 = w.revise(g2, mid2, ref2, understanding='G82 lượt mới')
    fresh_binding = w.binding(g3, ref2)
check(
    'G82 đối chứng: lượt mới chụp SAU lần cấp lại thì có liên kết grant',
    fresh_binding is not None and fresh_binding['authority'] == 'grant',
)
mid3, ref3 = w.next()
with w.turn(mid3, seq=-1):
    g4 = w.revise(g3, mid3, ref3, understanding='G84 ảnh chụp lỗi', seq=-1)
    broken_binding = w.binding(g4, ref3)
check('G84 ảnh chụp lỗi (-1): không mở liên kết grant dưới gốc đang có', broken_binding is None)
# Giờ máy không có vai trò: gốc mới vẫn mang seq lớn hơn dù created_at bị đặt lùi về quá khứ.
with w.sql() as conn:
    conn.execute("UPDATE grants SET created_at=0 WHERE kind='root'")
mid4, ref4 = w.next()
seq4 = w.store.authority_seq()
w.revoke(g4)
w.resume(g4)
with w.sql() as conn:
    conn.execute('UPDATE grants SET created_at=0')
with w.turn(mid4, seq=seq4):
    g5 = w.revise(w.current(g4), mid4, ref4, understanding='G81 đồng hồ lùi', seq=seq4)
check(
    'G81 created_at lùi về 0 (giả đồng hồ chạy lùi): vẫn không nhận gốc cấp lại sau ảnh chụp',
    w.binding(g5, ref4) is None,
)

# ---- G60: lượt còn sống nộp tiếp sau khi chủ dự án đã cho phép ----
w = World('g60')
mid, ref = w.next()
seq60 = w.store.authority_seq()
with w.turn(mid, seq=seq60):
    g = w.create(mid, ref, seq=seq60)
    w.submit()
    w.approve(g)
    late = w.submit(content='thêm sau khi cho phép\n', submission_key='sau')
    g2 = w.revise(w.current(g), mid, ref, seq=seq60)
    binding2 = w.binding(g2, ref)
check(
    'G60 lượt chat còn sống sau khi đã cho phép: scope_decided; sửa thêm không có liên kết dưới gốc mới',
    late.get('code') == 'scope_decided' and binding2 is None,
    (late, binding2),
)

# ---- G31, G32, G33: thứ tự giữa mốc commit và thu hồi ----
w, g = World.granted('g31')
g2, submitted, _ref = revise_in_new_turn(w, g)
sub_id = w.sub(submitted['submission_id'])['id']
intent = w.intent(sub_id)
w.revoke(g2)
committed = w.commit(intent['action_id'])
check(
    'G31 thu hồi sau ý định, trước mốc commit: lần đăng bị huỷ, file không đổi, bản nộp stale',
    intent['status'] == 'intent'
    and committed['status'] == 'aborted'
    and not w.target().exists()
    and w.sub_status(sub_id) == 'stale',
    (intent, committed),
)

w, g = World.granted('g32')
g2, submitted, _ref = revise_in_new_turn(w, g)
sub_id = w.sub(submitted['submission_id'])['id']
intent = w.intent(sub_id)
committed = w.commit(intent['action_id'])
w.revoke(g2)
check(
    'G32 mốc commit có trước thu hồi: thu hồi không biến bản nộp thành stale',
    w.sub_status(sub_id) == 'publishing',
)
w.write_target(GOOD)
finished = w.store.publish_finish(w.p, intent['action_id'], sha_text(GOOD))
with w.turn(w.message_no):
    again = w.submit(content='sau thu hồi\n', submission_key='x')
check(
    'G32 tác động đã commit được hoàn tất (luật tác động đã commit), lần nộp sau bị chặn',
    committed['status'] == 'committed'
    and finished['status'] == 'published'
    and again.get('code') == 'grant_revoked',
    (committed, finished),
)

w, g = World.granted('g33')
g2, submitted, _ref = revise_in_new_turn(w, g)
w.write_target(GOOD)
w.revoke(g2)
intent = w.intent(submitted['submission_id'], sha_text(GOOD))
check(
    'G33 nhánh same sau thu hồi: không tạo baseline',
    intent['status'] in ('not_candidate', 'stale')
    and w.store.published(w.owner, g2.id, DELIV) is None,
    intent,
)

# ---- G72: host_publish vẫn đi đủ các cổng (tạm dừng) ----
w, g = World.granted('g72')
g2, submitted, _ref = revise_in_new_turn(w, g)
w.store.set_paused(w.owner, g2.id, True)
held = w.host_publish(g2, submitted['submission_id'])
check(
    'G72 đang tạm dừng: không đăng dù liên kết hợp lệ',
    held['status'] == 'held' and not w.target().exists(),
    held,
)

# ---- G62, G64, G65, G66: khởi động lại và đối soát ----
w, g = World.granted('g62')
g2, submitted, ref = revise_in_new_turn(w, g)
with boot_as('tien-trinh-moi'):
    w.after_hold()
closed_binding = w.binding(g2, ref)
check(
    'G62 khởi động lại sau khi đã chèn candidate: liên kết sealed rồi closed, đăng và tiếp nhận, 0 lượt model',
    w.target_text() == GOOD
    and w.eng.queries == 0
    and w.sub(submitted['submission_id'])['adopted_at']
    and closed_binding['status'] == 'closed',
    closed_binding,
)

w, g = World.granted('g64')
g2, submitted, _ref = revise_in_new_turn(w, g)
sub_id = w.sub(submitted['submission_id'])['id']
intent = w.intent(sub_id)
w.commit(intent['action_id'])
w.write_target(GOOD)
w.store.publish_finish(w.p, intent['action_id'], sha_text(GOOD))
w.reconcile(g2)
w.reconcile(g2)
handoff_done = [
    r for r in w.store.reasons(w.owner, g2.id, state=None) if r['code'] == 'handoff_done'
]
check(
    'G64 đã đăng nhưng chưa tiếp nhận: đối soát tiếp nhận đúng một lần (một sự kiện, một bằng chứng chat_output)',
    w.adopted(g2) == 1
    and len(w.store.evidence_for(w.owner, g2.id, g2.revision, kind='chat_output')) == 1
    and len(handoff_done) == 1,
)

w, g = World.granted('g65')
g2, submitted, _ref = revise_in_new_turn(w, g)
w.revoke(g2)
with boot_as('tien-trinh-moi-2'):
    w.after_hold()
check(
    'G65 thu hồi trước lúc đối soát: không đăng, bản nộp stale, không ghim sang quyền mới',
    not w.target().exists() and w.sub_status(submitted['submission_id']) == 'stale',
)

w, g = World.granted('g66')
mid, ref = w.next()
with w.turn(mid):
    g2 = w.revise(g, mid, ref)
w.handoff(g2, ref)
with w.turn(mid):
    too_late = w.submit()
check(
    'G66 nộp muộn sau khi lượt đã bàn giao (liên kết sealed): turn_closed',
    too_late.get('code') == 'turn_closed',
    too_late,
)

# ---- G67, G68, G69: nhiều revision trong cùng một tin ----
w, g = World.granted('g67')
mid, ref = w.next()
with w.turn(mid):
    g2 = w.revise(g, mid, ref, understanding='r2')
    binding2 = w.binding(g2, ref)
    sub_r2 = w.submit(content=GOOD + 'r2\n', handoff=binding2['id'])
    g3 = w.revise(g2, mid, ref, understanding='r3')
    binding3 = w.binding(g3, ref)
    ambiguous = w.submit(content=GOOD + 'r3\n')
    sub_r3 = w.submit(content=GOOD + 'r3\n', handoff=binding3['id'])
check(
    'G67 cùng tin sửa hai lần: mỗi revision một liên kết, liên kết của revision cũ đã closed',
    binding2['id'] != binding3['id'] and w.binding(g2, ref)['status'] == 'closed',
)
check(
    'G85 nộp không kèm handoff khi có hai liên kết cùng đích: ambiguous_handoff; kèm mã mới thì đúng',
    ambiguous.get('code') == 'ambiguous_handoff'
    and sub_r3.get('ok')
    and sub_r3['revision'] == g3.revision,
    (ambiguous, sub_r3),
)
check(
    'G67 sang r3 thì bản nộp r2 superseded', w.sub_status(sub_r2['submission_id']) == 'superseded'
)
check(
    'G69 bản nộp r2 không đăng được cho r3',
    w.intent(sub_r2['submission_id'])['status'] == 'not_candidate',
)
with w.turn(mid):
    unchanged = R.revise_goal(
        w.store,
        w.p,
        g3.id,
        g3.revision,
        {'understanding': 'r3', 'relevant_quote': QUOTE, 'criteria': w.criteria()},
        w.revise_context(mid, ref, w.clock() + 900, w.store.authority_seq()),
    )
agent_now = w.ag()
bindings_of_turn = list(
    w.store.turn_bindings(w.owner, ref, agent_now['agent_key'], agent_now['config_version'])
)
check(
    'G68 phát lại một lời sửa không đổi gì: không revision mới, không liên kết mới',
    unchanged[1] == 'none' and len(bindings_of_turn) == 2,
)

# ---- G7: thu hồi đúng lúc lượt nền đang gọi engine ----
w, g = World.granted('g7')


class RevokingEngine(FakeEngine):
    """Thu hồi quyền ngay khi được gọi, rồi trả lời như engine giả thường."""

    def __init__(self, world, goal):
        super().__init__()
        self.world = world
        self.goal = goal

    async def query(self, prompt):
        self.world.revoke(self.goal)
        async for event in FakeEngine.query(self, prompt):
            yield event


revoking = RevokingEngine(w, g)
w.adv(eng=revoking)
background = [s for s in w.subs(g) if s['source'] == 'background_text']
check(
    'G7 thu hồi khi lượt nền đang gọi engine: lượt vẫn tính, bản nộp stale, không đăng',
    revoking.queries == 1
    and w.calls_used(g) == 1
    and background
    and background[0]['status'] == 'stale'
    and not w.target().exists(),
    background,
)

# ---- G47, G28, G49: nâng kho cũ, đóng băng legacy ----
legacy_db = STATE_DIR / 'legacy.sqlite3'
legacy_src = World('legacy-src')
mid, ref = legacy_src.next()
legacy_goal = legacy_src.create(mid, ref, hold=False)
# Dựng kho cũ: chép kho này sang file mới rồi xoá các bảng A4, giữ mục tiêu đang mở có trợ lý và đường sản phẩm.
source_conn = sqlite3.connect(str(legacy_src.store.path))
legacy_conn = sqlite3.connect(str(legacy_db))
source_conn.backup(legacy_conn)
source_conn.close()
for table in RS.A4_TABLES:
    legacy_conn.execute(f'DROP TABLE IF EXISTS {table}')
legacy_conn.commit()
legacy_conn.close()
legacy_store = RS.GoalStore(legacy_db)
snapshot = legacy_db.with_name(legacy_db.name + RS.A4_BACKUP_SUFFIX)
snapshot_conn = sqlite3.connect(str(snapshot))
snapshot_tables = {
    row[0]
    for row in snapshot_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
}
snapshot_conn.close()
legacy_owner = RA.owner(legacy_src.brain)
legacy_scope = legacy_store.scope_state(legacy_owner, legacy_goal.id)
check(
    'G47 nâng cấp: có đúng một bản resonance.sqlite3.pre-a4 và bản đó không có bảng A4',
    snapshot.is_file() and 'grants' not in snapshot_tables and 'goals' in snapshot_tables,
)
check(
    'G28 legacy_frozen đúng _deliverable_rel tại lúc nâng, có quyền revision',
    legacy_scope['state'] == 'granted'
    and legacy_scope['root']['source'] == 'legacy_frozen'
    and legacy_scope['root']['write_paths'] == [G.path_key(legacy_src.brain, DELIV)],
    legacy_scope,
)
RS.GoalStore(legacy_db)
count_conn = sqlite3.connect(str(legacy_db))
grant_rows = count_conn.execute(
    'SELECT COUNT(*) FROM grants WHERE goal_id=?', (legacy_goal.id,)
).fetchone()[0]
count_conn.close()
check(
    'G47 mở lại kho đã nâng: không chép snapshot lần hai, không đóng băng lại',
    grant_rows == 2 and len(list(STATE_DIR.glob('legacy.sqlite3.pre-a4*'))) == 1,
    grant_rows,
)


def add_old_code_revision(db_path, goal_id):
    """Giả một revision 2 do mã cũ tạo (không có quyền revision)."""
    conn = sqlite3.connect(str(db_path))
    frame = conn.execute(
        'SELECT frame_json FROM goal_revisions WHERE goal_id=? ORDER BY revision DESC LIMIT 1',
        (goal_id,),
    ).fetchone()[0]
    conn.execute(
        'INSERT INTO goal_revisions VALUES(?,?,?,?,?,?,?)',
        (goal_id, 2, '', frame, 'mã cũ', 'agent:x', time.time()),
    )
    conn.execute('UPDATE goals SET revision=2 WHERE id=?', (goal_id,))
    conn.commit()
    conn.close()


# G49: revision mã cũ tạo ra sau khi đã nâng lại thì không được tự cấp quyền.
add_old_code_revision(legacy_db, legacy_goal.id)
scope_49 = legacy_store.scope_state(legacy_owner, legacy_goal.id)
request_49 = legacy_store.ensure_scope_request(legacy_owner, legacy_goal.id)
check(
    'G49 revision do mã cũ tạo sau khi nâng lại: không tự cấp, chỉ ghi yêu cầu chờ chủ dự án',
    scope_49['state'] == 'missing'
    and request_49['state'] == 'pending'
    and request_49['grant'] is None,
    (scope_49, request_49),
)

# ---- G86: đối soát một tác động đã commit dưới quyền đã thu hồi ----
w, g = World.granted('g86')
mid, ref = w.next()
with w.turn(mid):
    g2 = w.revise(g, mid, ref)
    kept = w.submit()
    other_sub = w.submit(content=GOOD + 'bản khác\n', submission_key='khac')
sub_id = w.sub(kept['submission_id'])['id']
intent = w.intent(sub_id, now=w.clock())
w.commit(intent['action_id'])
w.revoke(g2)
w.clock.t += R.LEASE_EXTRA_S + 5
w.reconcile(g2)
publishes = w.actions(g2, 'publish')
check(
    'G86 đối soát tác động đã commit dưới quyền đã thu hồi: chỉ hoàn tất đúng hành động đó, không mở lần đăng mới',
    w.target_text() == GOOD
    and len(publishes) == 1
    and publishes[0]['status'] == 'succeeded'
    and w.sub_status(other_sub['submission_id']) == 'stale',
    publishes,
)

# ---- G34: phép thử ghim quyền vào liên kết experiment; thu hồi giữa chừng thì lượt thử kế tiếp dừng ----
w, g = World.granted('g34')
pin = RA.pin(w.store, w.brain)


def open_experiment():
    return w.store.begin_experiment(
        w.p, g.id, g.revision, 'work.v1', 'work.checklist.v1', 2, 10, {}, agent=pin
    )


experiment = open_experiment()
check(
    'G34 phép thử dưới quyền đang hiệu lực: giữ chỗ được, có liên kết experiment',
    experiment and w.store.binding_block(w.p, 'experiment', experiment) == '',
)
w.revoke(g)
trial_stop = R._trial_stop(w.current(g), w.deps(), pin, None, experiment)
check(
    'G34 thu hồi giữa phép thử: cổng của lượt thử kế tiếp dừng (tạm dừng hoặc grant_gate), không gọi model',
    bool(trial_stop) and w.eng.queries == 0,
    trial_stop,
)
try:
    open_experiment()
    second_experiment = 'opened'
except RS.GrantError as e:
    second_experiment = str(e)
check(
    'G34 sau thu hồi không mở được phép thử mới',
    second_experiment == 'grant_revoked',
    second_experiment,
)

# ---- G40 (một phần): tiến trình chết giữa ý định và mốc commit ----
w, g = World.granted('g40')
g2, submitted, _ref = revise_in_new_turn(w, g)
intent = w.intent(submitted['submission_id'], now=w.clock())
w.clock.t += R.LEASE_EXTRA_S + 5
w.reconcile(g2)
action = w.store.get_action(w.owner, intent['action_id'])
check(
    'G40 có ý định, chưa qua mốc commit, tiến trình chết: đối soát huỷ đăng, bản nộp về candidate, file không đổi',
    action['status'] == 'cancelled'
    and (action['receipt'] or {}).get('error_code') == 'aborted'
    and w.sub_status(submitted['submission_id']) == 'candidate'
    and not w.target().exists(),
    action,
)
w.adv()
check(
    'G40 lần thức kế tiếp đăng lại chính bản nộp đó, không gọi model',
    w.target_text() == GOOD and w.eng.queries == 0,
)

# ---- Hồi quy theo review mã nội bộ (sáu lỗi) ----
# R1: đường sản phẩm có `.` hay đoạn rỗng không được lọt thành "không cần phạm vi".
w = World('r1')
try:
    w.create(*w.next(), path='./Inbox/ban-tom-tat.md')
    r1_outcome = 'created'
except R.GoalRejected:
    r1_outcome = 'rejected'
check(
    'R1 lập mục tiêu với đường ./Inbox/x.md: bị từ chối ngay', r1_outcome == 'rejected', r1_outcome
)
mid, ref = w.next()
with w.turn(mid):
    g = w.create(mid, ref)
with w.sql() as conn:
    frame = json.loads(
        conn.execute('SELECT frame_json FROM goal_revisions WHERE goal_id=?', (g.id,)).fetchone()[0]
    )
    frame['criteria'][0]['params']['path'] = './Inbox/ban-tom-tat.md'
    conn.execute(
        'UPDATE goal_revisions SET frame_json=? WHERE goal_id=?',
        (json.dumps(frame, ensure_ascii=False), g.id),
    )
w.write_target(GOOD)
w.note_write(ref, GOOD, 'r1w')
r1_handoff = w.handoff(g, ref)
w.after_hold()
check(
    'R1 đường cũ trong kho có `./`: phạm vi invalid (chặn), không tiếp nhận Write, không baseline, không gọi model',
    w.scope(g)['state'] == 'invalid'
    and w.store.published(w.owner, g.id, './Inbox/ban-tom-tat.md') is None
    and not w.events(g, 'artifact_adopted')
    and w.eng.queries == 0
    and w.block(g) == 'path_rejected',
    (r1_handoff, w.scope(g)['state']),
)

# R2: yêu cầu còn chờ của revision cũ không làm ensure_scope_request vỡ khoá duy nhất.
w = World('r2')
mid, ref = w.next()
g = w.create(mid, ref, hold=False)
add_old_code_revision(w.store.path, g.id)
try:
    r2_outcome = w.store.ensure_scope_request(w.owner, g.id)['state']
except Exception as e:  # noqa: BLE001
    r2_outcome = f'{type(e).__name__}: {e}'
w.adv()
check(
    'R2 revision mã cũ tạo khi revision trước còn yêu cầu chờ: thay yêu cầu, chờ cho phép, không lỗi',
    r2_outcome == 'pending' and w.scope(g)['request']['revision'] == 2 and w.eng.queries == 0,
    r2_outcome,
)


@contextlib.contextmanager
def replace_raises(message='file đang mở'):
    """os.replace của resonance luôn ném PermissionError trong khối lệnh."""
    original = R.os.replace

    def busy(src, dst):
        raise PermissionError(message)

    R.os.replace = busy
    try:
        yield
    finally:
        R.os.replace = original


# R3: os.replace lỗi sau mốc commit thì không chốt xung đột; đối soát hoàn tất sau đó.
w, g = World.granted('r3')
g2, submitted, _ref = revise_in_new_turn(w, g)
with replace_raises():
    r3_publish = w.host_publish(g2, submitted['submission_id'])
r3_sub = w.sub(submitted['submission_id'])
check(
    'R3 thay file lỗi sau mốc commit: không chốt conflict, bản nộp vẫn publishing',
    r3_publish['status'] == 'uncertain' and r3_sub['status'] == 'publishing',
    (r3_publish, r3_sub['status']),
)
w.clock.t += R.LEASE_EXTRA_S + 5
w.reconcile(g2)
r3_final = w.sub(submitted['submission_id'])
check(
    'R3 đối soát theo luật tác động đã commit: thay file từ bản nháp, published và đã tiếp nhận',
    w.target_text() == GOOD and r3_final['status'] == 'published' and r3_final['adopted_at'],
)

# R4: bàn giao hay Cho phép không được ghi đè chốt guard.
w, g = World.granted('r4')
g2, _submitted, ref = revise_in_new_turn(w, g)
with w.sql() as conn:
    conn.execute("UPDATE goals SET run_state='blocked', block_reason='guard' WHERE id=?", (g2.id,))
r4_handoff = w.handoff(g2, ref)
check(
    'R4 mục tiêu đã chốt guard: bàn giao không đăng, chốt guard vẫn giữ',
    r4_handoff == 'submission_held' and not w.target().exists() and w.block(g2) == 'guard',
    r4_handoff,
)

# R5: đang thu hồi thì lời sửa của model không dựng lại thẻ Cho phép; bấm Tiếp tục mới cấp lại.
w, g = World.granted('r5')
w.revoke(g)
mid, ref = w.next()
with w.turn(mid):
    g2 = w.revise(w.current(g), mid, ref, understanding='model sửa khi đang thu hồi')
    r5_binding = w.binding(g2, ref)
check(
    'R5 model sửa mục tiêu khi đang thu hồi: vẫn revoked, không có yêu cầu mới, lượt không có liên kết',
    w.scope(g2)['state'] == 'revoked' and w.scope(g2)['request'] is None and r5_binding is None,
    w.scope(g2)['state'],
)
w.resume(g2)
check(
    'R5 Tiếp tục: cấp lại một gốc mới cho revision hiện tại',
    w.scope(g2)['state'] == 'granted' and w.scope(g2)['root']['source_ref'].get('regrant_of'),
)


# ---- Hồi quy review mã A4 vòng 1 (qua handoff_after_turn, tick thật, mở lại kho) ----
def run_before_commit(world, action):
    """Chạy `action` NGAY TRƯỚC giao dịch mốc commit, đúng chỗ thao tác của người dùng có thể chen vào.
    Trả hàm gỡ."""
    original = world.store.publish_commit

    def wrapped(*args, **kwargs):
        action()
        return original(*args, **kwargs)

    world.store.publish_commit = wrapped
    return lambda: setattr(world.store, 'publish_commit', original)


# P1-1: "Chưa đúng ý" ghi xong trước mốc commit thì không đăng; đổi lại "Đúng ý" thì đăng mà không gọi model.
w, g = World.granted('c1p1')
g2, submitted, ref = revise_in_new_turn(w, g)
undo = run_before_commit(w, lambda: w.feedback(g2, 'goal_fit_rejected'))
p1_handoff = w.handoff(g2, ref)
undo()
check(
    "V1-P1 'Chưa đúng ý' trước mốc commit: không đăng, bản nộp vẫn candidate, không báo là đã đăng",
    not w.target().exists()
    and w.sub_status(submitted['submission_id']) == 'candidate'
    and p1_handoff != 'submission_published',
    p1_handoff,
)
w.feedback(g2, 'goal_fit_confirmed')
w.clock.t += 60
w.adv()
check(
    "V1-P1 đổi lại thành 'Đúng ý': lần thức sau đăng đúng bản đó, 0 lượt model",
    w.has(GOOD) and w.eng.queries == 0 and w.sub_status(submitted['submission_id']) == 'published',
)

w, g = World.granted('c1p1same')
g2, submitted, _ref = revise_in_new_turn(w, g)
w.write_target(GOOD)
w.feedback(g2, 'goal_fit_rejected')
intent = w.intent(submitted['submission_id'], sha_text(GOOD))
check(
    "V1-P1 'Chưa đúng ý' trước nhánh same: không ghi mốc, bản nộp vẫn candidate",
    intent['status'] == 'held'
    and intent.get('reason') == 'fit_rejected'
    and w.store.published(w.owner, g2.id, DELIV) is None
    and w.sub_status(submitted['submission_id']) == 'candidate',
    intent,
)

w, g = World.granted('c1p1ok')
g2, _submitted, ref = revise_in_new_turn(w, g)
w.feedback(g2, 'goal_fit_confirmed')
check(
    "V1-P1 đối chứng 'Đúng ý': bàn giao đăng như bình thường",
    w.handoff(g2, ref) == 'submission_published' and w.target().is_file(),
)


def committed_but_replace_failed(name):
    """Bản nộp đã qua mốc commit nhưng lần thay file đích đầu tiên lỗi. Trả (world, goal, kết quả nộp, kết quả đăng)."""
    world, goal = World.granted(name)
    revised, submitted, _ref = revise_in_new_turn(world, goal)
    with replace_raises():
        result = world.host_publish(revised, submitted['submission_id'])
    return world, revised, submitted, result


# P2-1: lỗi I/O tạm thời ở MỘT hay NHIỀU lần đối soát vẫn phục hồi được, đúng một lần, kể cả có khởi động lại xen giữa.
w, g2, submitted, first_publish = committed_but_replace_failed('c1p21')
with replace_raises('vẫn đang mở'):
    for _ in range(3):
        w.clock.t += 3700
        w.settle(g2)
status_while_locked = w.sub_status(submitted['submission_id'])
action = w.store.get_action(w.owner, first_publish['action_id'])
check(
    'V1-P2-1 lỗi khoá file lặp lại lúc đối soát: không chốt conflict, hành động vẫn chạy, có giãn cách',
    first_publish['status'] == 'uncertain'
    and status_while_locked == 'publishing'
    and action['status'] == 'running'
    and int(action['receipt'].get('recovery_attempts') or 0) >= 2,
    (status_while_locked, action),
)
w.reopen()  # khởi động lại xen giữa
for _ in range(2):
    w.clock.t += 3700
    w.settle(g2)
final_sub = w.sub(submitted['submission_id'])
check(
    'V1-P2-1 hết khoá (sau khởi động lại): hoàn tất đúng một lần, published, tiếp nhận, 0 lượt model',
    w.has(GOOD)
    and final_sub['status'] == 'published'
    and final_sub['adopted_at']
    and w.adopted(g2) == 1
    and w.eng.queries == 0,
    (
        final_sub['status'],
        final_sub['adopted_at'],
        w.adopted(g2),
        w.eng.queries,
        w.target().exists(),
    ),
)

w, g2, submitted, _first = committed_but_replace_failed('c1p21x')
w.write_target('anh sửa tay\n')
w.clock.t += 3700
w.settle(g2)
check(
    'V1-P2-1 đối chứng: đích bị người dùng sửa thật thì giữ file của người dùng và chốt conflict',
    w.target_text() == 'anh sửa tay\n' and w.sub_status(submitted['submission_id']) == 'conflict',
)

# P2-2: thu hồi (tạm dừng) sau commit: scheduler thật vẫn hoàn tất qua lịch settle, kể cả sau khi mở lại kho.
for variant in ('not_replaced', 'replaced_unrecorded'):
    w, g2, submitted, _first = committed_but_replace_failed('c1p22' + variant[:3])
    if variant == 'replaced_unrecorded':
        w.target().parent.mkdir(parents=True, exist_ok=True)
        w.target().write_bytes(
            GOOD.encode('utf-8')
        )  # đúng các bytes host sẽ ghi (giữ nguyên xuống dòng)
    w.revoke(g2)
    w.reopen()
    first_tick, second_tick = w.ticks(2)
    publishes = w.actions(g2, 'publish')
    check(
        f'V1-P2-2 thu hồi sau commit ({variant}): tick thật hoàn tất đúng một lần, không lịch thừa, 0 lượt model',
        first_tick == 1
        and second_tick == 0
        and w.has(GOOD)
        and len(publishes) == 1
        and publishes[0]['status'] == 'succeeded'
        and not w.settle_wakes(g2)
        and w.eng.queries == 0
        and w.current(g2).paused,
        (first_tick, second_tick, publishes),
    )

w, g2, submitted, _first = committed_but_replace_failed('c1p22cancel')
w.store.cancel(w.owner, g2.id, g2.revision)
(cancel_tick,) = w.ticks(1)
check(
    'V1-P2-2 mục tiêu bị huỷ sau commit: lịch settle vẫn hoàn tất lần đăng đã chốt',
    cancel_tick == 1 and w.has(GOOD) and w.current(g2).status == 'cancelled',
)

w, g = World.granted('c1p22pre')
g2, submitted, ref = revise_in_new_turn(w, g)
undo = run_before_commit(w, lambda: w.revoke(g2))
w.handoff(g2, ref)
undo()
w.ticks(1)
check(
    'V1-P2-2 đối chứng: thu hồi TRƯỚC mốc commit vẫn chặn, tick không đăng',
    not w.target().exists() and w.sub_status(submitted['submission_id']) == 'stale',
)


# ---- Hồi quy review mã A4 vòng 2 (phục hồi lần đăng; tick thật có cả lịch thường lẫn settle) ----
def block_read(path_str):
    """Chặn đọc ĐÚNG một file (file nháp) bằng PermissionError. Trả hàm gỡ."""
    original = Path.read_bytes

    def guarded(self):
        if str(self) == path_str:
            raise PermissionError('file nháp đang bị khoá')
        return original(self)

    Path.read_bytes = guarded
    return lambda: setattr(Path, 'read_bytes', original)


def block_target_replace(world):
    """os.replace lỗi khi đích là file sản phẩm của world. Trả hàm gỡ."""
    original = R.os.replace

    def guarded(src, dst):
        if Path(dst) == world.target():
            raise PermissionError('file đích đang mở')
        return original(src, dst)

    R.os.replace = guarded
    return lambda: setattr(R.os, 'replace', original)


def block_draft_read(world, submission_id):
    return block_read(str(Path(world.sub(submission_id)['draft_ref'])))


def handoff_with_stuck_target(name):
    """Bàn giao thật một bản nộp hợp lệ nhưng thay file đích lỗi sau mốc commit: bản nộp ở `publishing`."""
    world, goal = World.granted(name)
    revised, submitted, ref = revise_in_new_turn(world, goal)
    undo = block_target_replace(world)
    try:
        result = world.handoff(revised, ref)
    finally:
        undo()
    return world, revised, submitted, result


# V2-P2-1: file nháp tạm thời không đọc được thì không phải xung đột; nháp mất hay sai hash có lý do riêng.
w, g2, submitted, stuck_handoff = handoff_with_stuck_target('v2n1')
undo_read = block_read(w.sub(submitted['submission_id'])['draft_ref'])
undo_target = block_target_replace(w)
try:
    w.ticks(1)
    undo_target()
    w.ticks(2)
finally:
    undo_read()
    undo_target()
locked_sub = w.sub(submitted['submission_id'])
w.reopen()
w.ticks(2)
final_sub = w.sub(submitted['submission_id'])
check(
    'V2-P2-1 file nháp bị khoá (một lần và nhiều lần): vẫn publishing, không có lý do target_changed',
    stuck_handoff == 'submission_uncertain'
    and locked_sub['status'] == 'publishing'
    and locked_sub['status_reason'] != 'target_changed',
    (stuck_handoff, locked_sub['status'], locked_sub['status_reason']),
)
check(
    'V2-P2-1 hết khoá (sau khi mở lại kho): đăng đúng bản gốc, tiếp nhận một lần, 0 lượt engine',
    w.has(GOOD)
    and final_sub['status'] == 'published'
    and final_sub['adopted_at']
    and w.adopted(g2) == 1
    and w.eng.queries == 0,
    (final_sub['status'], w.eng.queries),
)

w, g2, submitted, _h = handoff_with_stuck_target('v2n1h')
Path(w.sub(submitted['submission_id'])['draft_ref']).write_bytes(b'# bi sua sau khi nop\n')
w.ticks(1)
tampered = w.sub(submitted['submission_id'])
# Bản nháp đã mất thì việc nền được làm lại một bản mới (mục tiêu gỡ gác); điều phải giữ là bytes SAI không bao giờ
# lên tới đích.
check(
    'V2-P2-1 bản nháp sai hash: không đăng bytes sai, rejected với lý do riêng (không phải xung đột đích)',
    not (w.target().is_file() and b'bi sua sau khi nop' in w.target().read_bytes())
    and tampered['status'] == 'rejected'
    and tampered['status_reason'] == 'draft_hash_mismatch'
    and not w.events(g2, 'publish_conflict'),
    (tampered['status'], tampered['status_reason']),
)

w, g2, submitted, _h = handoff_with_stuck_target('v2n1c')
w.target().parent.mkdir(parents=True, exist_ok=True)
w.target().write_bytes('anh sửa tay\n'.encode('utf-8'))
w.ticks(1)
check(
    'V2-P2-1 đối chứng: file đích bị sửa thật vẫn conflict, file của người dùng giữ nguyên',
    w.has('anh sửa tay\n') and w.sub_status(submitted['submission_id']) == 'conflict',
)


class AdoptFailsOnce:
    """Thay GoalStore.adopt_submission để lần gọi đầu ném 'database is locked'."""

    def __init__(self):
        self.original = RS.GoalStore.adopt_submission
        self.calls = 0

    def __enter__(self):
        original = self.original
        guard = self

        def flaky(store, *args, **kwargs):
            if guard.calls == 0:
                guard.calls += 1
                raise sqlite3.OperationalError('database is locked')
            return original(store, *args, **kwargs)

        RS.GoalStore.adopt_submission = flaky
        return self

    def __exit__(self, *exc):
        RS.GoalStore.adopt_submission = self.original
        return False


# V2-P2-2: tiếp nhận lỗi sau khi đã đăng: nghĩa vụ vẫn còn, settle tiếp nhận đúng một lần ở mọi trạng thái.
for state in ('active', 'revoked', 'cancelled', 'paused'):
    w, g = World.granted('v2n2' + state[:3])
    g2, submitted, ref = revise_in_new_turn(w, g)
    with AdoptFailsOnce():
        adopt_handoff = w.handoff(g2, ref)
    if state == 'revoked':
        w.revoke(g2)
    elif state == 'cancelled':
        w.store.cancel(w.owner, g2.id, g2.revision)
    elif state == 'paused':
        w.store.set_paused(w.owner, g2.id, True)
    w.reopen()
    tick_results = w.ticks(3)
    after = w.sub(submitted['submission_id'])
    check(
        f'V2-P2-2 tiếp nhận lỗi sau khi đăng ({state}): settle tiếp nhận đúng một lần, không đăng mới, 0 lượt engine',
        w.has(GOOD)
        and after['adopted_at']
        and w.adopted(g2) == 1
        and len(w.actions(g2, 'publish')) == 1
        and not w.settle_wakes(g2)
        and w.eng.queries == 0,
        (adopt_handoff, tick_results, after['adopted_at'], w.eng.queries),
    )

# V2-P2-3: lần đăng đã chốt còn chờ thay file thì lịch làm việc KHÔNG gọi model; xong rồi mới xét tiếp.
w, g2, submitted, _h = handoff_with_stuck_target('v2n3')
undo_target = block_target_replace(w)
try:
    w.ticks(3)
    queries_while_stuck = w.eng.queries
    work_while_stuck = len(w.actions(g2, 'work'))
    block_while_stuck = w.block(g2)
    w.reopen()
    w.ticks(2)
finally:
    undo_target()
w.ticks(3)
done_publishes = w.actions(g2, 'publish', status='succeeded')
check(
    'V2-P2-3 chờ thay file (lặp, có mở lại kho): không lượt engine, không action work, mục tiêu gác publish_settling',
    queries_while_stuck == 0 and work_while_stuck == 0 and block_while_stuck == 'publish_settling',
    (queries_while_stuck, work_while_stuck, block_while_stuck),
)
check(
    'V2-P2-3 mở khoá: bản gốc đăng đúng một lần, tiếp nhận, gỡ gác, vẫn 0 lượt engine',
    w.has(GOOD)
    and len(done_publishes) == 1
    and w.sub(submitted['submission_id'])['adopted_at']
    and w.block(g2) != 'publish_settling'
    and w.eng.queries == 0,
    (len(done_publishes), w.eng.queries, w.block(g2)),
)


# ---- Hồi quy review mã A4 vòng 3: lỗi đăng xảy ra NGAY trong lần thức của scheduler ----
# Bản nộp còn `candidate` (tiến trình bị ngắt trước bàn giao); scheduler thức dậy và tự đăng, và lỗi I/O xảy ra đúng
# lúc đó: thay file đích sau mốc commit, hoặc đọc file nháp trước mốc commit. Không được mở lượt model nào.
for fault in ('replace', 'draft_read'):
    w, g = World.granted('v3' + fault[:3])
    g2, submitted, _ref = revise_in_new_turn(w, g)
    sub_id = submitted['submission_id']
    before = (w.sub_status(sub_id), w.store.settle_pending(w.owner, g2.id))
    w.reopen()
    undo = block_target_replace(w) if fault == 'replace' else block_draft_read(w, sub_id)
    try:
        w.ticks(1)
        first_state = w.sub(sub_id)
        first_block = w.block(g2)
        open_reasons = [r['code'] for r in w.store.reasons(w.owner, g2.id)]
        # Lỗi kéo dài: nhịp 30 giây trong 10 phút, mở lại kho ở giữa.
        busy_ticks = []
        for i in range(20):
            if i == 10:
                w.reopen()
            busy_ticks += w.ticks(1, step=30)
        later_state = w.sub(sub_id)
    finally:
        undo()
    work_count = len(w.actions(g2, 'work'))
    used_calls = w.calls_used(g2)
    expected_status = 'publishing' if fault == 'replace' else 'candidate'
    check(
        f'V3 lỗi {fault} ngay trong lần thức: 0 lượt engine, calls_used 0, không action work, gác publish_settling, '
        'lý do làm việc còn chờ',
        before == ('candidate', 0)
        and w.eng.queries == 0
        and used_calls == 0
        and work_count == 0
        and first_block == 'publish_settling'
        and open_reasons
        and first_state['status'] == expected_status
        and later_state['status'] == first_state['status'],
        (
            before,
            w.eng.queries,
            used_calls,
            work_count,
            first_block,
            open_reasons,
            first_state['status'],
            later_state['status'],
        ),
    )
    check(
        f'V3 lỗi {fault} kéo dài: thức thưa dần (không phải mỗi nhịp 30 giây), không mở model',
        sum(1 for result in busy_ticks if result) <= 6 and w.eng.queries == 0,
        (busy_ticks, w.eng.queries),
    )
    if fault == 'draft_read':
        check(
            'V3 file nháp bị khoá trước mốc commit: không chốt xung đột, không loại bản nộp, chưa có hành động đăng',
            not w.events(g2, 'publish_conflict')
            and not w.events(g2, 'submission_draft_lost')
            and not w.actions(g2, 'publish'),
        )
    for _ in range(40):
        w.ticks(1, step=60)
    done_publishes = w.actions(g2, 'publish', status='succeeded')
    final_sub = w.sub(sub_id)
    check(
        f'V3 hết lỗi {fault}: đăng đúng bản đang giữ một lần, tiếp nhận một lần, gỡ gác, hết lịch settle, '
        '0 lượt engine',
        w.has(GOOD)
        and len(done_publishes) == 1
        and final_sub['status'] == 'published'
        and final_sub['adopted_at']
        and w.adopted(g2) == 1
        and w.block(g2) != 'publish_settling'
        and not w.settle_wakes(g2)
        and w.eng.queries == 0,
        (len(done_publishes), final_sub['status'], w.eng.queries, w.block(g2)),
    )

# Bản nộp đang được giữ KHÔNG được tự đăng trái quyền khi mục tiêu đổi trạng thái trong lúc giữ: tạm dừng, thu hồi,
# huỷ, đổi revision (bản mới hơn ở revision mới). Hết khoá file nháp vẫn không đăng bản cũ; nghĩa vụ giữ bị bỏ, không
# còn lịch `settle` treo. Trong CÙNG revision, liên kết của lượt chỉ nhận một bản nộp: bản khác nội dung bị từ chối
# `submission_conflict`, nên bản đang giữ vẫn là bản hợp lệ duy nhất và được đăng đúng một lần khi hết khoá.
HELD_A = GOOD + '\nDấu riêng của bản A.\n'
HELD_B = GOOD + '\nDấu riêng của bản B.\n'


def held_submission(name):
    world, goal = World.granted(name)
    mid, ref = world.next()
    with world.turn(mid):
        revised = world.revise(goal, mid, ref)
        submitted = world.submit(content=HELD_A)
    world.reopen()
    undo = block_draft_read(world, submitted['submission_id'])
    world.ticks(1)
    return world, revised, submitted['submission_id'], undo, mid


for change in ('paused', 'revoked', 'cancelled', 'revision', 'newer'):
    w, g2, sub_id, undo, held_mid = held_submission('v3h' + change[:3])
    held_before = w.sub(sub_id)
    try:
        if change == 'paused':
            w.store.set_paused(w.owner, g2.id, True)
        elif change == 'revoked':
            w.revoke(g2)
        elif change == 'cancelled':
            w.store.cancel(w.owner, g2.id, g2.revision)
        elif change == 'revision':
            mid, ref = w.next()
            with w.turn(mid):
                g3 = w.revise(g2, mid, ref, understanding='Bản tóm tắt cuộc họp, bản sửa lần hai')
                w.submit(content=HELD_B)
            w.handoff(g3, ref)
        else:
            with w.turn(held_mid):
                newer = w.submit(content=HELD_B)
    finally:
        undo()
    for _ in range(40):
        w.ticks(1, step=60)
    held_after = w.sub(sub_id)
    text = w.target_text() if w.target().is_file() else ''
    if change == 'newer':
        done_publishes = w.actions(g2, 'publish', status='succeeded')
        check(
            'V3 bản nộp đang giữ, lượt cùng revision nộp bản khác: submission_conflict, hết khoá đăng đúng bản đang '
            'giữ một lần, 0 lượt engine',
            newer.get('code') == 'submission_conflict'
            and 'bản A' in text
            and 'bản B' not in text
            and held_after['status'] == 'published'
            and held_after['adopted_at']
            and len(done_publishes) == 1
            and w.eng.queries == 0,
            (newer, held_after['status'], len(done_publishes), w.eng.queries),
        )
        continue
    expect_b = change == 'revision'
    check(
        f'V3 bản nộp đang giữ rồi {change}: hết khoá không tự đăng bản cũ, bỏ giữ, không còn lịch settle'
        + (', đăng bản mới hơn' if expect_b else ', 0 lượt engine'),
        held_before['status'] == 'candidate'
        and held_before['hold_until'] is not None
        and 'bản A' not in text
        and held_after['status'] != 'published'
        and held_after['hold_until'] is None
        and not w.settle_wakes(g2)
        and (('bản B' in text) if expect_b else w.eng.queries == 0),
        (
            held_before['status'],
            held_before['hold_until'],
            held_after['status'],
            held_after['hold_until'],
            'bản A' in text,
            'bản B' in text,
            w.eng.queries,
        ),
    )

# Đối chứng: không có lỗi thì ngay lần thức đó đăng luôn, không gác, 0 lượt engine.
w, g = World.granted('v3ctl')
g2, submitted, _ref = revise_in_new_turn(w, g)
w.reopen()
w.ticks(1)
control = w.sub(submitted['submission_id'])
check(
    'V3 đối chứng không lỗi: lần thức đăng và tiếp nhận ngay, không gác, 0 lượt engine',
    control['status'] == 'published'
    and control['adopted_at']
    and w.eng.queries == 0
    and w.block(g2) != 'publish_settling',
)

# ---- G18: chưa có gì tới hạn thì không quét gì ----
w = World('g18')
started = time.perf_counter()
for _ in range(5):
    w.adv()
check(
    'G18 không có gì tới hạn: không dựng engine, nhịp chạy rẻ',
    w.eng.queries == 0 and time.perf_counter() - started < 5,
)

if failures:
    print(f'\n{len(failures)} FAIL: {failures}')
raise SystemExit(1 if failures else 0)
