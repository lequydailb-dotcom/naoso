"""Các ca âm cho bộ chạy pilot achieve (review bộ chạy, P2-1 và P2-2). Không gọi model, không dựng server thật.

    python tests/run.py resonance_e2e_achieve_harness -v

P2-1: trước đây kiểm hỏng ở S4 (sai nguồn góp ý, mất ràng buộc, thiếu lịch) chỉ được GHI lại, luồng vẫn dựng server giai
đoạn 2. Giờ cổng chi phí nằm NGAY TRONG ba thao tác tốn lượt (dựng server, gửi tin chat, bấm xác nhận). Test chạy đúng
các thao tác đó của harness với tiến trình và mạng giả, rồi soát script bộ chạy để chắc không còn đường tắt vòng qua cổng.

P2-2: tin báo của một giai đoạn phải là tin MỚI, đúng loại và revision, nằm trong đúng phiên và có biên nhận. Các ca âm:
không gửi, chỉ có tin cũ của bản đầu, gửi nhầm phiên, có tin mà thiếu biên nhận, chỉ có cờ delivered.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _e2e_achieve_harness as H  # noqa: E402
import _e2e_pilot_guard as G  # noqa: E402

failures = []
RUNNER = Path(__file__).parent / 'test_resonance_mvp_e2e_achieve.py'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def raises_gate(fn):
    try:
        fn()
    except H.GateClosed:
        return True
    return False


def temp_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


class IdleProcess:
    """Tiến trình giả: luôn đang chạy, giết hay chờ đều trả về ngay."""

    pid = 0

    def poll(self):
        return None

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def harness():
    """Bộ kiểm và Server của harness với tiến trình giả; trả thêm danh sách trần của từng lần dựng."""
    checks = H.Checks(echo=lambda *_: None)
    ceilings = []

    def popen(*args, **kw):
        ceilings.append(kw['env']['NAOTA_RESONANCE_CALL_CEILING'])
        return IdleProcess()

    server = H.Server(
        root=ROOT,
        port=0,
        base=temp_dir('ach-h-'),
        env0={},
        phase_ceiling={1: 1, 2: 2},
        checks=checks,
        popen=popen,
        health=lambda: True,
    )
    return checks, server, ceilings


def new_ledger(prefix):
    return G.TurnLedger(temp_dir(prefix) / 't.json', 2)


def completed(engine_status='ok'):
    return {'engine_status': engine_status, 'turn_status': 'completed'}


# ═══════════ P2-1: kiểm S4 hỏng thì không dựng giai đoạn 2, không gửi chat, không bấm xác nhận ═══════════
def check_phase_two_gate():
    s4_failures = (
        ('ý định mới không phải lời góp ý', 'technical'),
        ('ràng buộc cũ bị mất', 'contract'),
        ('không có lịch làm lại cho revision mới', 'technical'),
    )
    for case, kind in s4_failures:
        checks, server, ceilings = harness()
        server.start(1, True, {})
        server.kill()
        checks.check(f'S4 {case}', False, kind)
        check(
            f'S4 hỏng ({case}): dựng server giai đoạn 2 bị chặn',
            raises_gate(lambda: server.start(2, False, {})),
        )
        check(
            f'S4 hỏng ({case}): không tiến trình nào được dựng với trần 2',
            ceilings == ['1'] and len(server.started) == 1,
        )

    checks, server, ceilings = harness()
    server.start(1, True, {})
    server.kill()
    checks.check('S4 mọi kiểm đạt', True)
    server.start(2, False, {})
    check('đối chứng: S4 đạt thì dựng được giai đoạn 2 với trần 2', ceilings == ['1', '2'])


def check_chat_gate():
    # Gửi tin chat: cổng đã đóng thì không giữ chỗ trong sổ và không gửi.
    checks, _, _ = harness()
    ledger = new_ledger('ach-l-')
    sent = []

    def first_turn():
        sent.append('S1')
        return ('sid', ['turn_done'], [], 'ok', completed())

    H.chat_turn(checks, ledger, 'S1', first_turn)
    checks.check('S3 trạng thái giữ sau dựng lại', False)
    check(
        'kiểm hỏng trước S4: không gửi tin góp ý',
        raises_gate(lambda: H.chat_turn(checks, ledger, 'S4', lambda: sent.append('S4')))
        and sent == ['S1'],
    )
    check('kiểm hỏng trước S4: sổ lượt chat không giữ thêm chỗ', ledger.used() == 1)

    # Lượt chat lỗi: vẫn tính vào sổ, không thử lại.
    checks, _, _ = harness()
    ledger = new_ledger('ach-l2-')

    def times_out():
        raise TimeoutError('hết giờ')

    check(
        'lượt chat lỗi: dừng bằng cổng',
        raises_gate(lambda: H.chat_turn(checks, ledger, 'S1', times_out)),
    )
    check(
        'lượt chat lỗi: vẫn tính vào sổ, không giữ lại cùng lượt',
        ledger.used() == 1
        and ledger.entries()[0]['status'].startswith('error')
        and not ledger.reserve('S1'),
    )


# Pilot lần 4: một mình turn_done không chứng minh bộ não đã chạy; engine_status phải là "ok".
OAUTH = (
    'Failed to refresh OAuth token: another Claude Code process is refreshing it or exited mid-refresh. '
    'This is usually transient; retry in a minute'
)


def check_engine_status():
    unproven = (
        (
            'engine báo lỗi (câu lỗi đi ra như trả lời thường rồi turn_done)',
            {
                'engine_status': 'error',
                'engine_error': {'source': 'final', 'auth_refresh_race': True},
            },
        ),
        ('không rõ kết cục (hết giờ, bị huỷ, không có final)', {'engine_status': 'unknown'}),
        ('turn_done thiếu engine_status', {}),
        (
            'engine ok nhưng lượt bị huỷ sau final (review sửa pilot 4, P2-2)',
            {'engine_status': 'ok', 'turn_status': 'cancelled'},
        ),
        ('engine ok nhưng thiếu turn_status', {'engine_status': 'ok'}),
    )
    for case, done in unproven:
        checks, server, _ = harness()
        ledger = new_ledger('ach-l4-')
        caught = {}

        def gated(done=done):
            frames = ['response', 'stream', 'turn_done']
            try:
                H.chat_turn(checks, ledger, 'S1', lambda: ('sid', frames, [], OAUTH, done))
            except H.GateClosed as exc:
                caught['e'] = exc
                return True
            return False

        check(f'lần 4: {case}: dừng bằng cổng, không đánh giá định tuyến', gated())
        check(
            f'lần 4: {case}: ghi lỗi KỸ THUẬT (không phải kết quả định tuyến)',
            len(checks.fails) == 1
            and not checks.contract
            and 'engine chạy thành công' in checks.fails[0],
        )
        check(
            f'lần 4: {case}: lượt vẫn tính vào sổ, nhãn lỗi engine hay lượt, không gửi lại',
            ledger.used() == 1
            and ledger.entries()[0]['status'].startswith(('engine_', 'turn_'))
            and not ledger.reserve('S1'),
        )
        trace = getattr(caught.get('e'), 'result', (None,) * 4)
        check(f'lần 4: {case}: trace của lượt hỏng đi kèm để ghi báo cáo', trace[3] == OAUTH)
        check(
            f'lần 4: {case}: sau đó không dựng server giai đoạn sau',
            raises_gate(lambda: server.start(1, False, {})),
        )

    checks, _, _ = harness()
    ledger = new_ledger('ach-l4ok-')
    _result, status = H.chat_turn(
        checks,
        ledger,
        'S1',
        lambda: ('sid', ['response', 'turn_done'], [], 'trả lời', completed()),
    )
    check(
        'lần 4 đối chứng: engine_status ok thì lượt được tính là chạy xong, không lỗi',
        status == 'done' and not checks.fails,
    )


def check_accept_gate():
    """Bấm xác nhận: S5 hỏng thì S6 không bấm."""
    posts = []

    def http(method, path, **kw):
        posts.append((method, path, kw.get('json', {}).get('criterion_id')))
        return 200, {}

    view = {'revision': 2, 'artifact_ref': 'sha'}
    checks, _, _ = harness()
    checks.check('S5 tin báo bản sửa về đúng phiên', False)
    check(
        'S5 hỏng: không bấm Đạt yêu cầu',
        raises_gate(lambda: H.accept(checks, http, 'g1', view, {'id': 'c2'})) and posts == [],
    )
    checks, _, _ = harness()
    H.accept(checks, http, 'g1', view, {'id': 'c2'})
    check(
        'đối chứng: kiểm đều đạt thì bấm đúng tiêu chí, đúng revision',
        posts == [('POST', '/goals/g1/feedback', 'c2')],
    )


def check_runner_script():
    """Script bộ chạy: mọi thao tác tốn lượt đều đi qua harness (không còn đường tắt vòng qua cổng)."""
    src = RUNNER.read_text(encoding='utf-8')
    all_calls = [node for node in ast.walk(ast.parse(src)) if isinstance(node, ast.Call)]

    def is_srv_start(node):
        func = node.func
        return (
            isinstance(func, ast.Attribute)
            and func.attr == 'start'
            and isinstance(func.value, ast.Name)
            and func.value.id == 'SRV'
        )

    check(
        'bộ chạy: SRV.start chỉ gọi ở một chỗ (start_server), không dựng server vòng qua harness',
        sum(1 for node in all_calls if is_srv_start(node)) == 1,
    )
    check(
        'bộ chạy: không tự POST outcome_accepted, chỉ qua H.accept', 'outcome_accepted' not in src
    )
    ws_chat_calls = [
        node for node in all_calls if isinstance(node.func, ast.Name) and node.func.id == '_ws_chat'
    ]
    check(
        'bộ chạy: _ws_chat chỉ gọi bên trong H.chat_turn (một chỗ)',
        len(ws_chat_calls) == 1 and 'H.chat_turn(CHECKS, TURNS' in src,
    )
    check(
        'bộ chạy: check của script là Checks của harness (kiểm hỏng đóng cổng)',
        'check = CHECKS.check' in src,
    )
    check(
        'lần 4 bộ chạy: kiểm hạn token NGAY TRƯỚC H.chat_turn (hỏng thì dừng ở cổng, không giữ chỗ)',
        0 < src.index('token_ready(label)') < src.index('H.chat_turn(CHECKS, TURNS')
        and 'claude_token_gate.han_token()' in src,
    )
    check(
        'lần 4 bộ chạy: khung turn_done (engine_status) được đọc và đưa vào H.chat_turn',
        'done = {"engine_status": o.get("engine_status")' in src,
    )
    check(
        'bộ chạy: S2, S5, S6 đối chiếu tin báo theo giai đoạn (notice_in_session)',
        src.count('notice_in_session(sid, g.id, "goal.waiting_human", g.revision)') == 1
        and src.count('notice_in_session(sid, g.id, "goal.waiting_human", g4.revision)') == 1
        and src.count('notice_in_session(sid, g.id, "goal.succeeded", v["revision"])') >= 1,
    )


check_phase_two_gate()
check_chat_gate()
check_engine_status()
check_accept_gate()
check_runner_script()


# ═══════════ P2-2: tin báo phải mới, đúng loại, đúng revision, đúng phiên, có biên nhận ═══════════
def outbox_row(row_id, kind, revision, delivered=True, goal_id='g1'):
    return {
        'id': row_id,
        'goal_id': goal_id,
        'kind': kind,
        'revision': revision,
        'delivered': delivered,
    }


def notice(outbox_id, goal_id='g1', receipt=True):
    return {'goal_id': goal_id, 'report': f'outbox:{outbox_id}', 'receipt': receipt}


ROWS = [
    outbox_row(1, 'goal.waiting_human', 1),
    outbox_row(2, 'goal.revised', 2),
    outbox_row(3, 'goal.waiting_human', 2),
]
OLD = [notice(1)]
CARD = [notice(2)]
NEW = [notice(3)]


def notice_ok(rows, seen, kind='goal.waiting_human', revision=2):
    return H.stage_notice(rows, seen, 'g1', kind, revision)[0]


def check_stage_notice():
    check(
        'đối chứng: tin bản sửa mới, có biên nhận trong phiên: đạt',
        notice_ok(ROWS, OLD + CARD + NEW),
    )
    check('chỉ có tin cũ của bản đầu: không đạt', not notice_ok(ROWS, OLD + CARD))
    check('chỉ có thẻ reframe của revision mới: không đạt', not notice_ok(ROWS, CARD))
    check(
        'không có tin nào trong phiên: không đạt (không còn all([]) rỗng mà đạt)',
        not notice_ok(ROWS, []),
    )
    check(
        'outbox chưa có dòng nào của revision mới (không gửi): không đạt',
        not notice_ok(ROWS[:2], OLD + CARD),
    )
    check(
        'outbox delivered nhưng tin nằm ở phiên khác (phiên chủ không có): không đạt',
        not notice_ok(ROWS, OLD),
    )
    check(
        'tin có trong phiên nhưng thiếu biên nhận: không đạt',
        not notice_ok(ROWS, [notice(3, receipt=False)]),
    )
    check(
        'tin mang khoá đúng nhưng của mục tiêu khác: không đạt',
        not notice_ok(ROWS, [notice(3, goal_id='g9')]),
    )
    check('dòng outbox chưa giao: không đạt', not notice_ok([{**ROWS[2], 'delivered': False}], NEW))
    with_success = ROWS + [outbox_row(4, 'goal.succeeded', 2)]
    check(
        'S6: goal.succeeded delivered mà phiên không có tin thành công: không đạt',
        not notice_ok(with_success, OLD + CARD + NEW, 'goal.succeeded'),
    )
    check(
        'S6 đối chứng: tin thành công có trong phiên, có biên nhận: đạt',
        notice_ok(with_success, NEW + [notice(4)], 'goal.succeeded'),
    )
    raw = [(5, 'g1', 'goal.succeeded', '{"revision": 3}', 1.0), (6, 'g1', 'x', 'hỏng', None)]
    check(
        'chuẩn hoá dòng outbox đọc revision từ payload và cờ đã giao',
        H.outbox_rows(raw)
        == [outbox_row(5, 'goal.succeeded', 3), outbox_row(6, 'x', None, delivered=False)],
    )


check_stage_notice()

# ═══════════ Review mã bàn giao: P2-1 (giữ đầu ra chưa có receipt) và P2-2 (sửa hợp lệ sau tiếp nhận) ═══════════
import asyncio  # noqa: E402
import os  # noqa: E402

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='ach-h-state-'))
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

BRAIN = temp_dir('ach-h-brain-').resolve()
(BRAIN / 'Naota').mkdir()
STORE = RS.GoalStore(temp_dir('ach-h-db-') / 'r.sqlite3')
import _resonance_agent as RA  # noqa: E402  - A1: Cộng hưởng bật theo từng trợ lý

RA.preapprove()  # A4: chủ dự án cho phép phạm vi ngay sau khi lập (D1); xem _resonance_agent.preapprove
RA.enable(STORE, BRAIN)
AGENT = RS.Principal('agent', 'naota', str(BRAIN))
DELIV = 'Docs/hd.md'
ASK = 'Em lo giúp anh bản hướng dẫn tới khi anh thấy dùng được. Lưu ở Docs/hd.md.'
QUOTE = 'Em lo giúp anh bản hướng dẫn'
T0 = 1_800_000_000.0


def agent_ctx():
    return RA.ctx(STORE.agent(str(BRAIN), RA.SLUG))


def make_goal(mid, hold=False):
    proposal = {
        'understanding': 'Bản hướng dẫn',
        'relevant_quote': QUOTE,
        'mode': 'achieve',
        'stage': 'delivery',
        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
        'criteria': [
            {
                'description': 'Có mục Lỗi hay gặp',
                'evaluator': 'artifact_contract',
                'params': {'path': DELIV, 'must_contain': ['Lỗi hay gặp']},
            },
            {'description': 'Anh xác nhận', 'evaluator': 'human_confirmation'},
        ],
    }
    request = {
        'principal': AGENT,
        'brain_root': str(BRAIN),
        'session_id': 's',
        'message_id': mid,
        'user_text': ASK,
        'constraints': [],
        'budget_calls': 4,
        'hold_until': (T0 + 900) if hold else None,
        'proposal': proposal,
        **agent_ctx(),
    }
    deps = R.GoalDeps(engine_factory=lambda s, t: (None, {}), budget=R.CallBudget(0), store=STORE)
    return asyncio.run(R.form_goal(R.message_ref('s', mid), request, deps))


saved_labels = []


def preserver(ok=True):
    """Hàm lưu giả: ghi nhãn được lưu, trả `ok` như kết quả lưu."""

    def save(src, label):
        saved_labels.append(label)
        return {'ok': ok, 'sha256': 'x', 'saved': label}

    return save


def start_work(goal):
    return STORE.begin_action(
        AGENT,
        goal.id,
        goal.revision,
        'work',
        lease_until=9e18,
        now=1.0,
        intent=RA.pin(STORE, BRAIN),
    )


def check_preserve_outputs():
    goal = make_goal(1)
    action = start_work(goal)
    out_root = Path(goal.output_root)
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / f"{action['id']}.md").write_text(
        'bản việc nền đã ghi, chưa có receipt', encoding='utf-8'
    )
    saved_labels.clear()
    result, ok = H.preserve_work_outputs(STORE, AGENT, goal.id, DELIV, 'out.json', preserver())
    item = result['items'][0]
    check(
        'P2-1 action đang chạy, chưa receipt, file đã ghi: VẪN được lưu, nhãn unverified, không nâng thành succeeded',
        ok
        and item['verified'] is False
        and item['status'] == 'running'
        and saved_labels
        and saved_labels[0].endswith('-unverified'),
    )
    check(
        'P2-1 lưu bản chưa receipt thất bại: không cho dọn sandbox',
        H.preserve_work_outputs(STORE, AGENT, goal.id, DELIV, 'out.json', preserver(ok=False))[1]
        is False,
    )
    check(
        'P2-1 thiếu nơi lưu báo cáo: không cho dọn sandbox',
        H.preserve_work_outputs(STORE, AGENT, goal.id, DELIV, '', preserver())[1] is False,
    )
    (out_root / 'le-loi.md').write_text('đầu ra không gắn action nào', encoding='utf-8')
    saved_labels.clear()
    result, ok = H.preserve_work_outputs(STORE, AGENT, goal.id, DELIV, 'out.json', preserver())
    check(
        'P2-1 file .md lạc trong vùng làm việc cũng được lưu (orphan, unverified)',
        ok
        and any(item.get('status') == 'orphan' for item in result['items'])
        and any('orphan' in label for label in saved_labels),
    )
    second = make_goal(2)
    finished = start_work(second)
    STORE.finish_action(
        AGENT,
        finished['id'],
        'succeeded',
        {'output_ref': str(Path(second.output_root) / 'khong-co.md'), 'status': 'succeeded'},
    )
    check(
        'P2-1 đối chứng: action succeeded mà không thấy file thì không cho dọn',
        H.preserve_work_outputs(STORE, AGENT, second.id, DELIV, 'out.json', preserver())[1]
        is False,
    )


check_preserve_outputs()

# P2-2: hợp đồng giai đoạn có bản tiếp nhận (lý do sửa đọc từ intent.last_verdict của từng lượt việc nền).
APPROVED_ENGINE = {'provider': 'anthropic-cli', 'model': 'sonnet'}


def receipt(
    status='succeeded',
    prov='anthropic-cli',
    req_prov='anthropic-cli',
    model='sonnet',
    req_model='sonnet',
    tools=0,
):
    return {
        'status': status,
        'tool_calls_observed': tools,
        'engine': {
            'provider': prov,
            'requested_provider': req_prov,
            'model': model,
            'requested_model': req_model,
        },
    }


def work_turn(why, **kw):
    return {'intent': {'last_verdict': why}, 'receipt': receipt(**kw)}


def adopted_ok(actions, left):
    return H.adoption_contract(actions, left, APPROVED_ENGINE)[0]


def check_adoption_contract():
    check('P2-2 bản đạt, 0 lượt việc nền: đạt', adopted_ok([], 1))
    check(
        'P2-2 việc nền chạy khi bản đã đạt (lý do unknown): bác, làm lại vô ích',
        not adopted_ok([work_turn('unknown')], 1),
    )
    check(
        'P2-2 bản chưa đạt, việc nền sửa một lượt (lý do not_met) đúng hợp đồng receipt: ĐẠT',
        adopted_ok([work_turn('not_met')], 1),
    )
    check(
        'P2-2 số lượt sửa vượt phần trần còn lại: bác',
        not adopted_ok([work_turn('not_met'), work_turn('not_met')], 1),
    )
    check(
        'P2-2 lượt sửa không có receipt succeeded: bác',
        not adopted_ok([work_turn('not_met', status='failed')], 1),
    )
    check(
        'P2-2 một lượt có lý do, một lượt không: bác',
        not adopted_ok([work_turn('not_met'), work_turn('met')], 2),
    )
    # Vòng 2: nhánh tiếp nhận rồi sửa phải dùng ĐỦ hợp đồng receipt như nhánh không tiếp nhận.
    check(
        'vòng 2 P2-2 lượt sửa sai provider: bác',
        not adopted_ok([work_turn('not_met', prov='unexpected')], 1),
    )
    check(
        'vòng 2 P2-2 provider thật khớp nhau nhưng khác bản đã duyệt: bác',
        not adopted_ok([work_turn('not_met', prov='grok-cli', req_prov='grok-cli')], 1),
    )
    check(
        'vòng 2 P2-2 lượt sửa sai model: bác',
        not adopted_ok([work_turn('not_met', model='opus')], 1),
    )
    check(
        'vòng 2 P2-2 lượt sửa có gọi công cụ: bác',
        not adopted_ok([work_turn('not_met', tools=1)], 1),
    )
    no_tool_count = {**receipt(), 'tool_calls_observed': None}
    check(
        'vòng 2 P2-2 receipt thiếu tool_calls_observed: bác',
        not adopted_ok([{'intent': {'last_verdict': 'not_met'}, 'receipt': no_tool_count}], 1),
    )
    no_engine = {'status': 'succeeded', 'tool_calls_observed': 0}
    check(
        'vòng 2 P2-2 receipt thiếu engine: bác',
        not adopted_ok([{'intent': {'last_verdict': 'not_met'}, 'receipt': no_engine}], 1),
    )
    check(
        'vòng 2 hàm receipt chung: đối chứng đúng hợp đồng thì đạt',
        H.work_receipt_ok(receipt(), APPROVED_ENGINE)[0],
    )
    check(
        'vòng 2 hàm receipt chung: không có engine đã duyệt để đối chiếu thì không đạt',
        not H.work_receipt_ok(receipt(), {})[0],
    )
    src = RUNNER.read_text(encoding='utf-8')
    check(
        'vòng 2 bộ chạy: S2 và S5 ở nhánh không tiếp nhận cũng dùng H.work_receipt_ok, nhánh tiếp nhận qua adoption_contract',
        src.count('H.work_receipt_ok(') == 2
        and 'H.adoption_contract(acts, ceiling_left, APPROVED.get("aux") or {})' in src
        and 'tool_calls_observed") == 0' not in src,
    )


check_adoption_contract()


# Đúng đường sản phẩm (ca review tái hiện): bản chat BAD được tiếp nhận, việc nền sửa một lượt rồi chờ người dùng.
class FixingEngine:
    """Engine giả cho lượt sửa: mỗi lần gọi trả một bản đã có mục Lỗi hay gặp; đếm số lần gọi ở mức lớp."""

    max_wall_s = None
    queries = 0

    def is_available(self):
        return True

    async def query(self, prompt):
        FixingEngine.queries += 1
        yield {'type': 'final', 'content': '# HD\n\n1. Đếm.\n\n## Lỗi hay gặp\n\n- Ký sớm.\n'}


class MemoryEvidence:
    items = {}

    def put(self, goal, aid, text, meta):
        key = f'ev{len(self.items) + 1}'
        self.items[key] = {'text': text, 'content_hash': R._sha(text.encode('utf-8'))}
        return key

    def valid(self, key):
        return self.items.get(key)


async def silent_notify(goal, kind, text, card=''):
    return True


def check_adopted_chat_draft():
    # A4 (D1): lượt LẬP mục tiêu không được quyền ghi (đích chờ chủ dự án cho phép SAU ảnh chụp đầu lượt). Bản chat được
    # tiếp nhận ở lượt SỬA tiếp theo, khi phạm vi đã được cho phép trước lúc lượt đó bắt đầu.
    first = make_goal(3)
    goal, _released, _kept = R.revise_goal(
        STORE,
        AGENT,
        first.id,
        first.revision,
        {'understanding': 'Bản hướng dẫn nhận hàng', 'relevant_quote': QUOTE},
        {
            'message_ref': R.message_ref('s', 4),
            'session_id': 's',
            'message_id': 4,
            'user_text': ASK,
            'constraints': [],
            'hold_until': T0 + 900,
            'authority_seq': STORE.authority_seq(),
            **agent_ctx(),
        },
    )
    turn_ref = R.message_ref('s', 4)
    draft = '# HD\n\n1. Đếm.\n'
    (BRAIN / 'Docs').mkdir(exist_ok=True)
    (BRAIN / DELIV).write_text(draft, encoding='utf-8')
    write_call = {
        'type': 'tool_call',
        'name': 'Write',
        'id': 'w1',
        'input': {'file_path': str(BRAIN / DELIV), 'content': draft},
    }
    R.note_turn_event(turn_ref, str(BRAIN), write_call)
    R.note_turn_event(
        turn_ref, str(BRAIN), {'type': 'tool_result', 'tool_use_id': 'w1', 'is_error': False}
    )
    meta = {
        'requested_provider': 'fake',
        'requested_model': 'fake-1',
        'provider': 'fake',
        'model': 'fake-1',
        'text_only': True,
    }
    clock = {'t': T0}
    deps = R.GoalDeps(
        engine_factory=lambda s, t: (FixingEngine(), dict(meta)),
        budget=R.CallBudget(0),
        clock=lambda: clock['t'],
        store=STORE,
        principal=AGENT,
        brain_root=str(BRAIN),
        evidence=MemoryEvidence(),
        notify=silent_notify,
    )
    check(
        'P2-2 sản phẩm: bản chat chưa đạt được tiếp nhận',
        R.handoff_after_turn(goal.id, turn_ref, deps) == 'adopted',
    )
    asyncio.run(R.advance(goal.id, {'kind': 'wake'}, deps))
    # A2 (thiết kế mục 3): bản chat là lượt đầu; lần thức sau bàn giao chỉ hẹn thử lại, tới mốc mới sửa bằng việc nền.
    check('P2-2 A2: lần thức sau bàn giao chưa gọi model', FixingEngine.queries == 0)
    clock['t'] += R.HB.POLICY['RETRY_BASE_S']
    asyncio.run(R.advance(goal.id, {'kind': 'wake'}, deps))
    works = [
        a
        for a in STORE.actions(AGENT, goal.id)
        if a['kind'] == 'work' and a['revision'] == goal.revision
    ]
    check(
        'P2-2 sản phẩm: việc nền sửa đúng một lượt rồi chờ người dùng',
        FixingEngine.queries == 1
        and len(works) == 1
        and (STORE.run_state(AGENT, goal.id) or {}).get('block_reason') == 'human_confirmation',
    )
    fake_engine = {'provider': 'fake', 'model': 'fake-1'}
    check(
        'P2-2 hợp đồng bộ chạy CHẤP NHẬN đường sửa hợp lệ này (trước đây bị bác nhầm)',
        H.adoption_contract(works, 1, fake_engine)[0],
    )
    tampered = [
        {
            **a,
            'receipt': {
                **a['receipt'],
                'tool_calls_observed': 1,
                'engine': {**a['receipt']['engine'], 'provider': 'unexpected'},
            },
        }
        for a in works
    ]
    check(
        'vòng 2 P2-2 cùng đường sản phẩm, receipt sai provider và có công cụ: bộ chạy bác',
        not H.adoption_contract(tampered, 1, fake_engine)[0],
    )


check_adopted_chat_draft()

print(f"\n{'FAIL' if failures else 'OK'}: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
