"""Resonance: tiếp nhận bản mà bộ não viết ngay trong lượt chat (review pilot lần 3, review mã bàn giao). Kho SQLite thật,
engine GIẢ, mapper SDK thật cho sự kiện công cụ.

    python tests/run.py resonance_inline_handoff -v

Pilot lần 3: bộ não Write bản đầu rồi mới lập mục tiêu; việc nền vẫn tiêu một lượt viết lại mà không đăng được, thẻ trỏ
bản chat nhưng receipt lại mô tả bản việc nền. Bản sửa:
- biên nhận ghi do host lập: lời gọi Write chỉ là ứng viên, chỉ kết quả THÀNH CÔNG đúng id mới xác nhận; công cụ không
  chắc chỉ đọc mà gọi sau Write thì Write đó mất hiệu lực (P1-1 của review mã);
- bàn giao có TRẠNG THÁI trong kho, không dựa vào thời gian: việc nền chỉ làm khi lượt chat đã bàn giao, đã thôi chạy,
  hay tiến trình sở hữu đã chết; bàn giao đến muộn sau khi việc nền nhận quyền thì bị từ chối; đầu ra cũ không đăng đè
  bản tiếp nhận mới hơn (P1-2).
Thiết kế: resonance-inline-artifact-handoff. Không gọi model thật.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path

_STATE = Path(tempfile.mkdtemp(prefix='naota-res-handoff-'))
os.environ['NAOTA_STATE_DIR'] = str(_STATE)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import claude_sdk_engine  # noqa: E402
import luot_dang_chay  # noqa: E402
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import _resonance_agent as RA  # noqa: E402  - A1: Cộng hưởng bật theo từng trợ lý

RA.preapprove()  # A4: chủ dự án cho phép phạm vi ngay sau khi lập (D1); xem _resonance_agent.preapprove
from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


SESSION = 's-hand'
CHAT = 'web:s-hand'
DELIV = 'Docs/huong-dan.md'
USER = 'Em lo giúp anh bản hướng dẫn nhận hàng tới khi anh thấy dùng được thì thôi. Lưu ở Docs/huong-dan.md.'
QUOTE = 'Em lo giúp anh bản hướng dẫn nhận hàng'
FEEDBACK = 'Bước đối chiếu khó hiểu quá, em thêm một ví dụ cụ thể.'
A = '# Hướng dẫn\n\n1. Đếm kiện.\n2. Đối chiếu phiếu.\n\n## Lỗi hay gặp\n\n- Ký trước khi đếm.\n'
A2 = A + '\nVí dụ: phiếu ghi 10 thùng, đếm được 9 thì ghi thiếu 1.\n'
BAD = '# Hướng dẫn\n\n1. Đếm kiện.\n'
WORKER = A + '\nBản việc nền.\n'


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeEngine:
    """Engine việc nền giả: mỗi lượt trả `text`, nhớ mọi prompt nhận được."""

    def __init__(self, text=WORKER):
        self.text = text
        self.queries = 0
        self.prompts = []
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        self.prompts.append(prompt)
        yield {'type': 'final', 'content': self.text, 'tokens_in': 10, 'tokens_out': 20}


class FakeEvidence:
    def __init__(self):
        self.items = {}
        self.fail = False

    def put(self, goal, action_id, text, metadata):
        if self.fail:
            raise RuntimeError('evidence_encryption_unavailable')
        evidence_id = f'ev_{len(self.items) + 1}'
        self.items[evidence_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(),
        }
        return evidence_id

    def valid(self, evidence_id):
        return self.items.get(evidence_id)


EVIDENCE = FakeEvidence()


async def quiet_notify(goal, kind, text, card=''):
    return True


counters = {'mid': 0, 'call': 0}


def next_message():
    counters['mid'] += 1
    return counters['mid'], R.message_ref(SESSION, counters['mid'])


def next_call_id():
    counters['call'] += 1
    return f"toolu_{counters['call']}"


def world(name):
    """Brain tạm có thư mục Naota, kho riêng, trợ lý đang bật; trả (brain, kho, principal)."""
    brain = Path(tempfile.mkdtemp(prefix=f'brain-{name}-')).resolve()
    (brain / 'Naota').mkdir(parents=True)
    store = RS.GoalStore(_STATE / f'{name}.sqlite3')
    RA.enable(store, brain)  # A1: mục tiêu thuộc một trợ lý đang bật trong kho của thế giới này
    return str(brain), store, RS.Principal('agent', 'naota', str(brain))


def deps_for(brain, store, engine, clock):
    def factory(system_prompt, tag):
        return engine, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}

    return R.GoalDeps(
        engine_factory=factory,
        budget=R.CallBudget(0),
        clock=clock,
        store=store,
        principal=RS.Principal('agent', 'naota', brain),
        brain_root=brain,
        evidence=EVIDENCE,
        notify=quiet_notify,
    )


def proposal():
    return {
        'understanding': 'Bản hướng dẫn nhận hàng, sửa theo góp ý tới khi anh dùng được',
        'criteria': [
            {
                'description': 'Có mục Lỗi hay gặp',
                'evaluator': 'artifact_contract',
                'params': {'path': DELIV, 'must_contain': ['Lỗi hay gặp']},
            },
            {'description': 'Anh xác nhận dùng được', 'evaluator': 'human_confirmation'},
        ],
        'relevant_quote': QUOTE,
        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
        'stage': 'delivery',
        'mode': 'achieve',
    }


def form_fresh(brain, store, who, mid, ref):
    """Lập mục tiêu mới ở tin `ref` bằng form_goal thật, không có bộ lập (không gọi model)."""
    no_framer = R.GoalDeps(
        engine_factory=lambda s, t: (None, {'blocked': 'không gọi'}),
        budget=R.CallBudget(0),
        store=store,
    )
    request = {
        'principal': who,
        'brain_root': brain,
        'session_id': SESSION,
        'message_id': mid,
        'user_text': USER,
        'constraints': [],
        'budget_calls': 4,
        'proposal': proposal(),
        **RA.ctx(store.agent(brain, RA.SLUG)),
    }
    return asyncio.run(R.form_goal(ref, request, no_framer))


def turn_context(store, brain, clock, mid, ref, text, reason):
    return {
        'message_ref': ref,
        'session_id': SESSION,
        'message_id': mid,
        'user_text': text,
        'constraints': [],
        'user_unsure': False,
        'reason': reason,
        'hold_until': clock() + R.HANDOFF_HOLD_S,
        'authority_seq': store.authority_seq(),
        **RA.ctx(store.agent(brain, RA.SLUG)),
    }


def create(brain, store, who, clock, mid, ref):
    """Mục tiêu có lượt chat ĐANG MỞ bàn giao ở tin `ref`, phạm vi đã được cho phép.

    A4 (D1): lượt LẬP mục tiêu không bao giờ có quyền ghi (đích mới chờ chủ dự án cho phép, sau ảnh chụp đầu lượt). Các
    ca trong file này kiểm bàn giao bản chat, nên mục tiêu được lập ở một tin trước (chủ dự án cho phép ngay, xem
    RA.preapprove), rồi tin `ref` là lượt CẬP NHẬT cùng đích: phạm vi đã có trước khi lượt bắt đầu, nên lượt đó nhận
    liên kết `grant` và bản chat của nó được bàn giao như trước A4."""
    seed_mid = 100000 + mid
    seed = form_fresh(brain, store, who, seed_mid, R.message_ref(SESSION, seed_mid))
    update = {
        'understanding': 'Bản hướng dẫn nhận hàng, sửa theo góp ý tới khi anh thấy dùng được',
        'relevant_quote': QUOTE,
    }
    context = turn_context(store, brain, clock, mid, ref, USER, 'lượt chat')
    return R.revise_goal(store, who, seed.id, seed.revision, update, context)[0]


def revise(store, who, goal_id, revision, clock, mid, ref, text=FEEDBACK):
    update = {'constraints': ['Có ví dụ'], 'relevant_quote': 'em thêm một ví dụ'}
    context = turn_context(store, who.brain_id, clock, mid, ref, text, 'góp ý')
    return R.revise_goal(store, who, goal_id, revision, update, context)[0]


def sdk_events(messages):
    """Sự kiện công cụ đi qua mapper SDK THẬT (claude_sdk_engine.map_message), như nhánh Claude trong main."""
    events = []
    for message in messages:
        events += claude_sdk_engine.map_message(message)[0]
    return events


def feed(ref, brain, events):
    return [R.note_turn_event(ref, brain, event) for event in events]


def tool_use(call_id, name, tool_input):
    return AssistantMessage(
        content=[ToolUseBlock(id=call_id, name=name, input=tool_input)], model='fake'
    )


def tool_result(call_id, content, is_error=False):
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=call_id, content=content, is_error=is_error)]
    )


def write_msgs(brain, rel, content, ok=True, result=True, other_id=False):
    call_id = next_call_id()
    messages = [
        tool_use(call_id, 'Write', {'file_path': str(Path(brain) / rel), 'content': content})
    ]
    if result:
        answered = 'other' if other_id else call_id
        outcome = 'File created' if ok else 'Permission denied'
        messages.append(tool_result(answered, outcome, is_error=not ok))
    return messages


def tool_msgs(name, tool_input):
    call_id = next_call_id()
    return [tool_use(call_id, name, tool_input), tool_result(call_id, 'ok')]


def put_file(brain, rel, content, crlf=False):
    path = Path(brain) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((content.replace('\n', '\r\n') if crlf else content).encode('utf-8'))
    return path


def deliverable(brain):
    return (Path(brain) / DELIV).read_text(encoding='utf-8')


def advance(goal_id, deps, kind='wake'):
    return asyncio.run(R.advance(goal_id, {'kind': kind}, deps))


def tick(store, clock, deps):
    asyncio.run(R.tick(store, clock(), lambda bid: deps))


def run_state(store, who, goal_id):
    return store.run_state(who, goal_id) or {}


def handoff_status(store, who, goal):
    return (store.handoff(who, goal.id, goal.revision) or {}).get('status')


def wake_due(store, who, goal_id):
    work = [w for w in store.wakes(who, goal_id) if w['kind'] == 'work']
    return work[0]['due_at'] if work else None


def adopted(store, who, goal_id):
    return [e for e in store.events(who, goal_id) if e['kind'] == 'artifact_adopted']


def background_works(store, who, goal_id):
    return [a for a in store.actions(who, goal_id) if a['kind'] == 'work']


class Case:
    """Một thế giới nhỏ: brain, kho, đồng hồ, tin nhắn hiện tại, mục tiêu, engine giả và deps."""

    def __init__(self, name):
        self.brain, self.store, self.who = world(name)
        self.clock = Clock()
        self.mid, self.ref = next_message()
        self.goal = None
        self.engine = FakeEngine()
        self.deps = None
        self.status = None

    def written_by_chat(self, text=A):
        """Lượt chat hiện tại Write `text` vào file đích thành công, và file trên đĩa đúng như vậy."""
        feed(self.ref, self.brain, sdk_events(write_msgs(self.brain, DELIV, text)))
        put_file(self.brain, DELIV, text)

    def open_goal(self):
        self.goal = create(self.brain, self.store, self.who, self.clock, self.mid, self.ref)
        self.deps = deps_for(self.brain, self.store, self.engine, self.clock)
        return self.goal

    def hand_off(self, ref=None, deps=None):
        return R.handoff_after_turn(self.goal.id, ref or self.ref, deps or self.deps)

    def hand_off_fresh(self):
        """Bàn giao bằng deps mới với engine riêng, như một lượt chat bàn giao độc lập."""
        return self.hand_off(deps=deps_for(self.brain, self.store, FakeEngine(), self.clock))

    def published(self):
        return self.store.published(self.who, self.goal.id, DELIV)


def scenario(name, make_msgs, file_text=None, crlf=False):
    """Một lượt: sự kiện công cụ qua mapper thật, file trên đĩa, rồi lập mục tiêu và bàn giao."""
    case = Case(name)
    feed(case.ref, case.brain, sdk_events(make_msgs(case.brain)))
    if file_text is not None:
        put_file(case.brain, DELIV, file_text, crlf)
    case.open_goal()
    case.status = case.hand_off()
    return case


def status_of(name, make_msgs, file_text=A):
    return scenario(name, make_msgs, file_text).status


# ═══════════ Mapper SDK giữ id lời gọi và cờ lỗi ═══════════
def check_sdk_mapper():
    events = sdk_events(write_msgs('/brain', DELIV, A, ok=False))
    check(
        'mapper SDK: lời gọi mang id, kết quả mang tool_use_id và is_error',
        events[0]['type'] == 'tool_call'
        and events[0]['id']
        and events[1]['tool_use_id'] == events[0]['id']
        and events[1]['is_error'] is True,
    )


# ═══════════ 1. Write thành công rồi lập mục tiêu: tiếp nhận, không gọi việc nền ═══════════
def check_adopt_after_write():
    case = scenario('c1', lambda brain: write_msgs(brain, DELIV, A), A, crlf=True)
    store, who, goal = case.store, case.who, case.goal
    check(
        '1 Write có kết quả thành công đúng id: tiếp nhận (khớp sau khi chuẩn hoá xuống dòng)',
        case.status == 'adopted',
    )
    disk_sha = R._sha((Path(case.brain) / DELIV).read_bytes())
    events = adopted(store, who, goal.id)
    check(
        '1 sự kiện artifact_adopted: đúng file, hash BYTES THẬT, tin nhắn',
        len(events) == 1
        and events[0]['payload']['path'] == DELIV
        and events[0]['payload']['sha256'] == disk_sha,
    )
    mark = case.published() or {}
    check(
        '1 mốc đăng nguồn chat bằng hash bytes thật',
        mark.get('sha256') == disk_sha and str(mark.get('action_id')).startswith('chat:'),
    )
    check(
        '1 bàn giao xong, lịch nhả về ngay',
        handoff_status(store, who, goal) == 'done'
        and (wake_due(store, who, goal.id) or 1e18) <= case.clock(),
    )
    advance(goal.id, case.deps)
    check(
        '1 đánh giá: KHÔNG gọi việc nền, chờ người dùng xác nhận',
        case.engine.queries == 0
        and run_state(store, who, goal.id).get('block_reason') == 'human_confirmation',
    )
    check('1 không có receipt việc nền giả', not background_works(store, who, goal.id))
    check(
        '1 thẻ trỏ đúng bản chat',
        R._artifact_ref_of(store, who, store.get(who, goal.id), case.brain) == disk_sha,
    )
    created_ref = next(
        e['message_ref'] for e in store.events(who, goal.id) if e['kind'] == 'created'
    )
    check(
        '1 bàn giao lặp: không tiếp nhận lần hai',
        case.hand_off(ref=created_ref) != 'adopted' and len(adopted(store, who, goal.id)) == 1,
    )
    return case


# ═══════════ P1-1: chỉ Write THÀNH CÔNG đúng lời gọi mới là biên nhận ═══════════
def target(brain):
    return str(Path(brain) / DELIV)


def check_receipts(first):
    check(
        'P1-1 Write lỗi (Permission denied), file cũ trùng nội dung: KHÔNG tiếp nhận, không mốc thay file',
        status_of('p11a', lambda b: write_msgs(b, DELIV, A, ok=False)) == 'no_receipt',
    )
    case = scenario('p11b', lambda b: write_msgs(b, DELIV, A, result=False), A)
    check(
        'P1-1 Write không có kết quả: không tiếp nhận',
        case.status == 'no_receipt' and case.published() is None,
    )
    check(
        'P1-1 kết quả của lời gọi khác: không tiếp nhận',
        status_of('p11c', lambda b: write_msgs(b, DELIV, A, other_id=True)) == 'no_receipt',
    )
    check(
        'P1-1 Write thành công rồi Bash: Write mất hiệu lực',
        status_of(
            'p11d', lambda b: write_msgs(b, DELIV, A) + tool_msgs('Bash', {'command': 'echo'})
        )
        == 'no_receipt',
    )
    check(
        'P1-1 Write rồi Edit rồi nội dung hoàn lại như cũ: vẫn KHÔNG tiếp nhận (hash không bắt được)',
        status_of(
            'p11e',
            lambda b: write_msgs(b, DELIV, A) + tool_msgs('Edit', {'file_path': target(b)}),
        )
        == 'no_receipt',
    )
    background_shell = {'command': 'sleep 1', 'run_in_background': True}
    check(
        'P1-1 shell chạy nền ở bất kỳ đâu trong lượt: cả lượt không tiếp nhận',
        status_of('p11f', lambda b: tool_msgs('Bash', background_shell) + write_msgs(b, DELIV, A))
        == 'no_receipt',
    )
    check(
        'P1-1 Bash TRƯỚC Write (xem thư mục): Write sau vẫn là biên nhận',
        status_of('p11g', lambda b: tool_msgs('Bash', {'command': 'ls'}) + write_msgs(b, DELIV, A))
        == 'adopted',
    )
    check(
        'P1-1 Write rồi ToolSearch, naota_goal (chỉ đọc hay lập mục tiêu, như pilot lần 3): vẫn tiếp nhận',
        status_of(
            'p11h',
            lambda b: write_msgs(b, DELIV, A)
            + tool_msgs('ToolSearch', {'query': 'x'})
            + tool_msgs('mcp__naota-plugins__naota_goal', {'op': 'create'}),
        )
        == 'adopted',
    )
    check(
        'P1-1 Write thành công, Write sau cùng file bị lỗi: bản thành công trước vẫn là biên nhận',
        status_of('p11i', lambda b: write_msgs(b, DELIV, A) + write_msgs(b, DELIV, A2, ok=False))
        == 'adopted',
    )
    check(
        'P1-1 Write thành công nhưng file bị sửa ngoài công cụ: không tiếp nhận',
        status_of('p11j', lambda b: write_msgs(b, DELIV, A), A.replace('Đếm kiện', 'Đếm kiện kỹ'))
        == 'changed_after_write',
    )

    def remote_write(brain):
        return [
            tool_use(
                'remote-write', 'mcp__remote__Write', {'file_path': target(brain), 'content': A}
            ),
            tool_result('remote-write', 'Remote record accepted'),
        ]

    check(
        'vòng 2 P1-1 MCP mang đuôi Write (mcp__remote__Write) báo thành công, không có lần ghi local: KHÔNG tiếp nhận',
        status_of('r2a', remote_write) == 'no_receipt',
    )
    check(
        'vòng 2 P1-1 Write gốc rồi MCP lạ mang đuôi Read (mcp__untrusted__Read): Write mất hiệu lực',
        status_of(
            'r2b',
            lambda b: write_msgs(b, DELIV, A)
            + tool_msgs('mcp__untrusted__Read', {'file_path': target(b)}),
        )
        == 'no_receipt',
    )
    check(
        'vòng 2 P1-1 đối chứng: Write gốc rồi đúng tool Naota đã biết (mcp__naota__naota_read_file): vẫn tiếp nhận',
        status_of(
            'r2c',
            lambda b: write_msgs(b, DELIV, A)
            + tool_msgs('mcp__naota__naota_read_file', {'path': DELIV}),
        )
        == 'adopted',
    )
    vault_write = {
        'type': 'tool_call',
        'name': 'naota_write_file',
        'id': 'c',
        'input': {'path': DELIV, 'content': A},
    }
    check(
        'P1-1 naota_write_file (chưa có kết quả ghi gắn đúng lời gọi): không lập biên nhận',
        R.note_turn_event('msg:x:1', first.brain, vault_write) != 'candidate',
    )
    outside_write = {
        'type': 'tool_call',
        'name': 'Write',
        'id': 'c',
        'input': {'file_path': str(_STATE / 'x.md'), 'content': 'x'},
    }
    check(
        'P1-1 Write ra ngoài brain: bỏ qua, không lập biên nhận',
        R.note_turn_event('msg:x:2', first.brain, outside_write) == 'ignored',
    )
    R.drop_turn_writes('msg:x:1')
    R.drop_turn_writes('msg:x:2')


# ═══════════ P1-2: bàn giao có trạng thái, không dựa vào thời gian ═══════════
def live_chat_case(name, write=True):
    """Lượt chat đang chạy (đã đăng ký vào sổ lượt sống), đã Write bản A nếu `write`, và mục tiêu đã lập."""
    case = Case(name)
    case.turn_key = luot_dang_chay.bat_dau(CHAT, case.brain, msg_id=case.mid, user_text=USER)
    if write:
        case.written_by_chat()
    case.open_goal()
    return case


def past_hold(case):
    case.clock.t += R.HANDOFF_HOLD_S + 1
    tick(case.store, case.clock, case.deps)


def check_turn_still_running():
    case = live_chat_case('p12')
    past_hold(case)
    check(
        'P1-2 quá 900 giây mà lượt chat VẪN CHẠY: tick thật không gọi việc nền',
        case.engine.queries == 0 and handoff_status(case.store, case.who, case.goal) == 'pending',
    )
    check(
        'P1-2 lúc chờ: lịch được đánh thức lại sau HANDOFF_POLL_S',
        (wake_due(case.store, case.who, case.goal.id) or 0) == case.clock() + R.HANDOFF_POLL_S,
    )
    check('P1-2 lượt chat bàn giao (vẫn đang chạy): tiếp nhận', case.hand_off() == 'adopted')
    luot_dang_chay.ket_thuc(case.turn_key)
    case.clock.t += 60
    tick(case.store, case.clock, case.deps)
    check(
        'P1-2 sau bàn giao: chờ người dùng, 0 lượt việc nền',
        case.engine.queries == 0
        and run_state(case.store, case.who, case.goal.id).get('block_reason')
        == 'human_confirmation',
    )


def check_long_running_turn():
    """Vòng 2 P2-1: lượt chat còn sống quá ba giờ (mục đoán người giao việc bị dọn theo tuổi) vẫn giữ quyền."""
    case = live_chat_case('p12l')
    luot_dang_chay._DANG[case.turn_key]['at'] -= 4 * 3600
    luot_dang_chay.doan_chat_id(
        case.brain
    )  # dọn mục đoán quá tuổi, như mọi lần tool hỏi người giao việc
    past_hold(case)
    check(
        'vòng 2 P2-1 lượt chat còn sống sau ba giờ: KHÔNG mất quyền, việc nền không chạy',
        case.turn_key not in luot_dang_chay._DANG
        and case.engine.queries == 0
        and handoff_status(case.store, case.who, case.goal) == 'pending',
    )
    check('vòng 2 P2-1 bàn giao của lượt vẫn sống được nhận', case.hand_off() == 'adopted')
    luot_dang_chay.ket_thuc(case.turn_key)
    check(
        'vòng 2 P2-1 lượt kết thúc thật: sổ sống gỡ đúng lượt',
        not luot_dang_chay.dang_chay(CHAT, case.mid),
    )


def check_turn_ended_without_handoff():
    """Lượt chat kết thúc mà KHÔNG bàn giao (lỗi giữa lượt): quyền chuyển cho việc nền; bàn giao muộn bị từ chối."""
    case = live_chat_case('p12b')
    luot_dang_chay.ket_thuc(case.turn_key)
    past_hold(case)
    check(
        'P1-2 lượt đã kết thúc không bàn giao: quyền chuyển cho việc nền (expired), việc nền chạy',
        case.engine.queries == 1 and handoff_status(case.store, case.who, case.goal) == 'expired',
    )
    check('P1-2 bản việc nền không đè file chưa tiếp nhận', deliverable(case.brain) == A)
    check(
        'P1-2 bàn giao đến MUỘN sau khi việc nền nhận quyền: bị từ chối, không tiếp nhận, không mốc',
        case.hand_off() == 'handoff_expired'
        and not adopted(case.store, case.who, case.goal.id)
        and case.published() is None,
    )
    case.clock.t += 3600
    advance(case.goal.id, case.deps)
    check(
        'P1-2 lần chạy kế tiếp: đầu ra việc nền cũ KHÔNG đè bản chat', deliverable(case.brain) == A
    )


def check_owner_process_died():
    """Tiến trình sở hữu đã chết (khởi động lại): không chờ lượt chat của tiến trình cũ."""
    case = live_chat_case('p12c', write=False)
    boot_before = R.BOOT_ID
    R.BOOT_ID = 'tien-trinh-moi'
    past_hold(case)
    check(
        'P1-2 khởi động lại (BOOT_ID khác): bàn giao của tiến trình cũ hết hiệu lực, việc nền chạy',
        case.engine.queries == 1 and handoff_status(case.store, case.who, case.goal) == 'expired',
    )
    R.BOOT_ID = boot_before
    luot_dang_chay.ket_thuc(case.turn_key)


def check_old_output_not_published():
    """Phòng thủ thêm: đầu ra việc nền CŨ hơn một bản tiếp nhận không được đăng đè."""
    case = Case('p12d')
    put_file(case.brain, DELIV, A)
    goal = form_fresh(case.brain, case.store, case.who, case.mid, case.ref)
    deps = deps_for(case.brain, case.store, case.engine, case.clock)
    advance(goal.id, deps)  # việc nền chạy, xung đột với file có sẵn: đầu ra nằm ở vùng làm việc
    chat_sha = R._sha(A.encode())
    case.store.link_evidence(
        case.who, goal.id, goal.revision, 'chat:x', 'ev_y', 'chat_output', chat_sha
    )
    conn = sqlite3.connect(str(_STATE / 'p12d.sqlite3'))
    conn.execute("UPDATE evidence_links SET created_at=? WHERE kind='chat_output'", (9e18,))
    conn.execute(
        'INSERT OR REPLACE INTO published VALUES(?,?,?,?,?)',
        (goal.id, DELIV, chat_sha, 'chat:x', 0),
    )
    conn.commit()
    conn.close()
    # A4: bản nộp của lượt việc nền gặp xung đột đã ở trạng thái cuối `conflict`; _publish_latest chỉ lấy bản
    # `candidate`, nên không còn gì để đăng đè (trước A4 nhánh này trả "superseded" khi so thời điểm với bản tiếp nhận).
    submissions = case.store.submissions(case.who, goal.id)
    check(
        'P1-2 đầu ra việc nền cũ hơn bản tiếp nhận: _publish_latest không đăng đè',
        R._publish_latest(case.store.get(case.who, goal.id), deps, case.clock())['status'] == 'none'
        and [s['status'] for s in submissions] == ['conflict']
        and deliverable(case.brain) == A,
    )


# ═══════════ 3. Không tự cấp quyền thay file ═══════════
def check_no_self_grant():
    case = scenario('c3a', lambda brain: [], A)
    check('3a file có sẵn, lượt này không Write: không tiếp nhận', case.status == 'no_receipt')
    advance(case.goal.id, case.deps)
    check(
        '3a việc nền chạy như cũ, không ghi đè, báo đúng nguyên nhân (had_baseline=False)',
        case.engine.queries == 1
        and deliverable(case.brain) == A
        and any(
            row['kind'] == 'goal.publish_conflict' and row['payload'].get('had_baseline') is False
            for row in case.store.outbox_pending(200)
            if row['goal_id'] == case.goal.id
        ),
    )

    case = Case('c3b')
    other_ref = case.ref  # tin nhắn này Write, nhưng mục tiêu lại lập ở tin sau
    case.written_by_chat()
    case.mid, case.ref = next_message()
    case.open_goal()
    check(
        '3b biên nhận của lượt khác không dùng cho lượt này', case.hand_off_fresh() == 'no_receipt'
    )
    R.drop_turn_writes(other_ref)

    EVIDENCE.fail = True
    case = scenario('c3e', lambda brain: write_msgs(brain, DELIV, A), A)
    EVIDENCE.fail = False
    check(
        '3e không lưu được bằng chứng: không tiếp nhận, không mốc đăng',
        case.status == 'evidence_failed'
        and case.published() is None
        and not adopted(case.store, case.who, case.goal.id),
    )


# ═══════════ 4. Bản chat chưa đạt: việc nền sửa TỪ bản đó; tạm dừng, tắt tính năng ═══════════
def check_unfinished_chat_draft():
    case = scenario('c4', lambda brain: write_msgs(brain, DELIV, BAD), BAD)
    check('4 tiếp nhận bản chat chưa đạt', case.status == 'adopted')
    advance(case.goal.id, case.deps)
    # A2 (thiết kế mục 3): bản chat là lượt đầu của revision. Lần thức sau bàn giao chỉ kết sổ lượt đó và hẹn thử lại
    # theo trần chung, không gọi model ngay; tới mốc thử lại thì việc nền sửa TỪ bản chat.
    reasons = case.store.reasons(case.who, case.goal.id)
    check(
        '4 A2: lần thức sau bàn giao không gọi model, hẹn thử lại',
        case.engine.queries == 0 and any(r['code'] == 'retry_not_met' for r in reasons),
    )
    case.deps.clock.t += R.HB.POLICY['RETRY_BASE_S']
    advance(case.goal.id, case.deps)
    check(
        '4 chưa đạt: việc nền chạy một lượt, prompt có bản chat, thay được file, chờ người dùng',
        case.engine.queries == 1
        and BAD in case.engine.prompts[0]
        and deliverable(case.brain) == WORKER
        and run_state(case.store, case.who, case.goal.id).get('block_reason')
        == 'human_confirmation',
    )

    case = Case('c4p')
    case.written_by_chat()
    case.open_goal()
    conn = sqlite3.connect(str(_STATE / 'c4p.sqlite3'))
    conn.execute('UPDATE goals SET paused=1 WHERE id=?', (case.goal.id,))
    conn.commit()
    conn.close()
    check(
        '4 mục tiêu tạm dừng: không tiếp nhận',
        case.hand_off_fresh() == 'gate_closed' and case.published() is None,
    )

    case = Case('c4o')
    case.written_by_chat()
    case.open_goal()
    RA.disable(case.store, case.brain)
    check('4 tắt Cộng hưởng của trợ lý: không tiếp nhận', case.hand_off_fresh() == 'gate_closed')


# ═══════════ 5. Góp ý: việc nền sửa từ bản anh đã xem; chat tự sửa thì tiếp nhận ═══════════
def check_feedback(first):
    store, who, goal = first.store, first.who, first.goal
    mid, ref = next_message()
    revised = revise(store, who, goal.id, store.get(who, goal.id).revision, first.clock, mid, ref)
    check(
        '5 góp ý trong lượt chat: revision mới có dòng bàn giao pending',
        handoff_status(store, who, revised) == 'pending',
    )
    check(
        '5a lượt góp ý không Write: không tiếp nhận, nhả lịch',
        first.hand_off(ref=ref) == 'no_receipt',
    )
    seen = deliverable(first.brain)
    advance(goal.id, first.deps)
    prompt = first.engine.prompts[0] if first.engine.prompts else ''
    check(
        '5a việc nền sửa từ ĐÚNG bản anh đã xem, kèm lời góp ý',
        first.engine.queries == 1 and seen in prompt and FEEDBACK in prompt,
    )
    check(
        '5a bản sửa thay được bản chat, chờ người dùng',
        deliverable(first.brain) == WORKER
        and run_state(store, who, goal.id).get('block_reason') == 'human_confirmation',
    )

    case = scenario('c5b', lambda brain: write_msgs(brain, DELIV, A), A)
    advance(case.goal.id, case.deps)
    mid, ref = next_message()
    feed(ref, case.brain, sdk_events(write_msgs(case.brain, DELIV, A2)))
    put_file(case.brain, DELIV, A2)
    current = case.store.get(case.who, case.goal.id).revision
    revised = revise(case.store, case.who, case.goal.id, current, case.clock, mid, ref)
    handed = case.hand_off(ref=ref)
    evidence_kinds = [
        e['kind'] for e in case.store.evidence_for(case.who, case.goal.id, revised.revision)
    ]
    check(
        '5b chat tự Write bản sửa: tiếp nhận cho revision mới',
        handed == 'adopted' and evidence_kinds == ['chat_output'],
    )
    advance(case.goal.id, case.deps)
    check(
        '5b không gọi việc nền viết lại, chờ người dùng xác nhận bản mới',
        case.engine.queries == 0
        and run_state(case.store, case.who, case.goal.id).get('block_reason')
        == 'human_confirmation',
    )


# ═══════════ 6. Revision đổi giữa chừng ═══════════
def check_revision_moved_on():
    case = Case('c6')
    case.written_by_chat()
    goal = case.open_goal()
    mid, ref = next_message()
    revise(case.store, case.who, goal.id, goal.revision, case.clock, mid, ref)
    due_before = wake_due(case.store, case.who, goal.id)
    check(
        '6 revision đã sang tin khác: bàn giao của lượt cũ không tiếp nhận, không đụng bàn giao của tin mới',
        case.hand_off_fresh() == 'not_this_turn'
        and wake_due(case.store, case.who, goal.id) == due_before
        and case.published() is None,
    )


# ═══════════ 7. Bản tiếp nhận không tạo receipt việc nền ═══════════
def check_only_real_work_has_receipt(first):
    check(
        '7 chỉ lượt việc nền thật có receipt',
        len(background_works(first.store, first.who, first.goal.id)) == 1,
    )


check_sdk_mapper()
FIRST = check_adopt_after_write()
check_receipts(FIRST)
check_turn_still_running()
check_long_running_turn()
check_turn_ended_without_handoff()
check_owner_process_died()
check_old_output_not_published()
check_no_self_grant()
check_unfinished_chat_draft()
check_feedback(FIRST)
check_revision_moved_on()
check_only_real_work_has_receipt(FIRST)

print(f"\n{'FAIL' if failures else 'OK'}: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
