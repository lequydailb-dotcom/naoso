"""Cổng của bộ chạy pilot A4 (review cổng pilot tại 1719303d, ba mục P2): kiểm bằng chính mã của bộ chạy.

    python tests/run.py resonance_a4_pilot_gate -v

`tests/python/test_resonance_a4_pilot.py` tự thoát khi không đặt biến pilot nên không import được. File này đọc nó bằng
AST rồi chạy đúng từng mảnh: lớp `ChatLedger`, hàm `audit_notices`, các hàm lồng trong `run_case` (`check`, `cut`,
`ws_chat`, `chat`) và đoạn điều phối thật từ câu kiểm bytes bản 1 tới lời gọi lượt chat 2. Thứ duy nhất được làm giả là
nguồn khung WebSocket; không có server, mạng, xác thực hay model nào.

- P2-1: lượt chỉ thành công khi `engine_status == "ok"` và `turn_status == "completed"`. Engine lỗi, không rõ, bị huỷ,
  thất bại, thiếu trạng thái hay không có turn_done thì lượt vẫn bị tính, sổ đóng, và lượt sau không được gửi.
- P2-2: kiểm bắt buộc đã hỏng thì không giữ chỗ, không gửi thêm lượt (cổng nằm trong `reserve`); token không đạt trước
  lượt cũng vậy; đoạn điều phối thật dừng trước lượt 2 với từng tiền điều kiện bị làm hỏng.
- P2-3: phiên rỗng, tin ở revision cũ, tin của mục tiêu khác, thiếu biên nhận, outbox đã gửi mà phiên không có tin, khoá
  lặp, tin còn chờ gửi đều không đạt; ca hợp lệ thì đạt.
- Sau pilot real-1: thẻ `turn:` host đặt sau lượt chat được chấp nhận khi biên nhận khớp chính tin, phiên, mục tiêu và
  nối được tới sự kiện lập hay sửa mục tiêu cùng revision; nó không bao giờ thay được tin outbox bắt buộc. Dữ liệu mẫu
  là đúng ba thẻ của lần chạy thật đó.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import patch

PILOT = Path(__file__).with_name('test_resonance_a4_pilot.py')
PILOT_TREE = ast.parse(PILOT.read_text(encoding='utf-8'))
RUN_CASE = next(
    node
    for node in PILOT_TREE.body
    if isinstance(node, ast.FunctionDef) and node.name == 'run_case'
)
NESTED = {
    node.name: node
    for node in RUN_CASE.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}
TOP_LEVEL = {
    node.name: node for node in PILOT_TREE.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
}

failures = []


def report(name, cond, extra=''):
    tail = '' if cond or not extra else f'  {extra}'
    print(('ok   ' if cond else 'FAIL ') + name + tail)
    if not cond:
        failures.append(name)


def run_nodes(nodes, ns: dict) -> None:
    """Chạy một dãy nút AST của bộ chạy trong không gian tên `ns`."""
    module = ast.Module(body=list(nodes), type_ignores=[])
    exec(compile(module, str(PILOT), 'exec'), ns)


def first_call_with_label(nodes, prefix: str) -> int:
    """Vị trí câu lệnh đầu tiên là lời gọi có đối số đầu là chuỗi bắt đầu bằng `prefix`."""
    return next(
        i
        for i, node in enumerate(nodes)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and node.value.args
        and isinstance(node.value.args[0], ast.Constant)
        and str(node.value.args[0].value).startswith(prefix)
    )


def load_pieces(extra: dict) -> dict:
    ns = {'Path': Path, 'os': os, 'json': json, 'time': time, 'asyncio': asyncio, **extra}
    # Bộ chạy trước bản sửa chưa có `audit_notices`: thiếu thì bỏ qua, các ca P2-3 tương ứng báo hỏng chứ không làm sập
    # test, nhờ vậy vẫn chạy đối chứng được trên head cũ.
    helpers = [
        TOP_LEVEL[name] for name in ('audit_notices', 'read_notice_evidence') if name in TOP_LEVEL
    ]
    nested = [NESTED[name] for name in ('check', 'cut', 'ws_chat', 'chat')]
    run_nodes([TOP_LEVEL['ChatLedger'], *helpers, *nested], ns)
    return ns


class ScriptedSocket:
    """Đứng thay WebSocket: khung chào, vài khung giữa lượt, rồi khung kết thúc hoặc đóng kết nối."""

    opened = 0

    def __init__(self, end):
        ScriptedSocket.opened += 1
        self.frames = [
            {'type': 'hello'},
            {'type': 'status'},
            {'type': 'response', 'content': '...'},
        ]
        if end is not None:
            self.frames.append({'type': 'turn_done', **end})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def recv(self):
        if not self.frames:
            raise ConnectionError('đóng kết nối trước turn_done')
        return json.dumps(self.frames.pop(0))

    async def send(self, _payload):
        pass


def make_world(tmp: Path, name: str, end, mode='real', fails=None):
    """Các mảnh của bộ chạy cùng một sổ mới và module websockets giả trả đúng khung `end`."""
    fails = [] if fails is None else fails
    no_snapshots = types.SimpleNamespace(snapshot_files=lambda b: {}, snapshot_diff=lambda a, b: {})
    ns = load_pieces(
        {
            'MODE': mode,
            'PORT': 0,
            'origin': 'http://fake',
            'sid': 's',
            'TURN_WALL_S': 2,
            'limit_env': 2,
            'scen': 'main',
            'brain': str(tmp),
            'rep': {'turns': {}},
            'fails': fails,
            'log': [],
            'G': no_snapshots,
        }
    )
    ledger = ns['ChatLedger'].create(tmp / f'{name}.json', 2, name)
    ledger.gate = lambda: fails[0] if fails else ''
    ns['led'] = ledger
    fake_websockets = types.SimpleNamespace(connect=lambda *a, **k: ScriptedSocket(end))
    return ns, ledger, fake_websockets


# Các mảnh câu lệnh của run_case mà cổng chạy riêng, tìm một lần ở đây.
FLOW = next(node for node in RUN_CASE.body if isinstance(node, ast.Try) and len(node.body) > 20)
FLOW_START = first_call_with_label(FLOW.body, 'bytes file đích')
FLOW_STOP = next(
    i
    for i, node in enumerate(FLOW.body)
    if i > FLOW_START
    and isinstance(node, ast.Assign)
    and isinstance(node.value, ast.Call)
    and getattr(node.value.func, 'id', '') == 'chat'
)
FLOW_SLICE = ast.Module(body=FLOW.body[FLOW_START : FLOW_STOP + 1], type_ignores=[])
OK_TURN = {'engine_status': 'ok', 'engine_error': None, 'turn_status': 'completed'}


# ───────────── P2-1: kết cục của lượt đọc từ khung turn_done ─────────────
def check_turn_outcomes(tmp: Path) -> None:
    endings = {
        'ok': (OK_TURN, True, 'ok'),
        'engine_error': (
            {
                'engine_status': 'error',
                'engine_error': {'source': 'exception', 'kind': 'auth_refresh_race'},
                'turn_status': 'completed',
            },
            False,
            'engine_error',
        ),
        'unknown': (
            {
                'engine_status': 'unknown',
                'engine_error': {'source': 'no_final'},
                'turn_status': 'completed',
            },
            False,
            'engine_unknown',
        ),
        'cancelled': ({'engine_status': 'ok', 'turn_status': 'cancelled'}, False, 'cancelled'),
        'failed': ({'engine_status': 'ok', 'turn_status': 'failed'}, False, 'engine_error'),
        'missing_status': ({}, False, 'no_status'),
        'only_engine': ({'engine_status': 'ok'}, False, 'no_status'),
        'no_turn_done': (None, False, 'transport_error'),
    }
    for name, (end, want_ok, want_status) in endings.items():
        ns, ledger, fake_websockets = make_world(tmp, 'r1-' + name, end)
        with patch.dict(sys.modules, {'websockets': fake_websockets}):
            got_ok, status = ns['chat'](1, 'tin')
            opened_before = ScriptedSocket.opened
            second = ns['chat'](2, 'tin 2')
            second_sends = ScriptedSocket.opened - opened_before
        trace = ns['rep']['turns'].get('turn_1', {})
        if want_ok:
            report(
                f'P2-1 {name}: lượt thành công, sổ ok, lượt 2 vẫn được gửi',
                got_ok
                and status == 'ok'
                and not ledger.halted()
                and second[0]
                and second_sends == 1
                and ledger.used() == 2,
                (got_ok, status, ledger.halted(), second, second_sends),
            )
        else:
            report(
                f'P2-1 {name}: không thành công ({want_status}); lượt 1 vẫn bị tính, sổ đóng, lượt 2 không '
                'được giữ chỗ hay gửi đi',
                not got_ok
                and status == want_status
                and ledger.used() == 1
                and bool(ledger.halted())
                and not second[0]
                and second_sends == 0,
                (got_ok, status, ledger.halted(), ledger.used(), second, second_sends),
            )
        recorded = trace.get('turn_done')
        report(
            f'P2-1 {name}: dấu vết giữ đúng các trường của turn_done',
            end is None
            and recorded is None
            or (end is not None and recorded == {field: end[field] for field in end}),
            recorded,
        )

    # Dry không bao giờ được gửi tin qua /ws (sự cố đã gặp thật).
    ns, _ledger, fake_websockets = make_world(tmp, 'dry-ws', OK_TURN, mode='dry')
    try:
        with patch.dict(sys.modules, {'websockets': fake_websockets}):
            asyncio.run(ns['ws_chat']('tin'))
        refused = False
    except RuntimeError as exc:
        refused = 'dry_never_sends_ws' in str(exc)
    report('dry: ws_chat không chịu gửi tin qua /ws', refused)


# ───────────── P2-2: hai cổng nằm trong reserve ─────────────
def check_reserve_gates(tmp: Path) -> None:
    fails = []
    ns, ledger, fake_websockets = make_world(tmp, 'gate', OK_TURN, fails=fails)
    with patch.dict(sys.modules, {'websockets': fake_websockets}):
        first = ns['chat'](1, 'tin')
        fails.append('bytes file đích khớp sha bản nháp chủ đã duyệt')
        snapshot = (ledger.path.read_bytes(), ScriptedSocket.opened)
        second = ns['chat'](2, 'tin 2')
    report(
        'P2-2 kiểm bắt buộc đã hỏng: reserve từ chối lượt 2, sổ giữ nguyên, không mở WebSocket',
        first[0]
        and not second[0]
        and second[1].startswith('contract:')
        and (ledger.path.read_bytes(), ScriptedSocket.opened) == snapshot
        and ledger.used() == 1,
        (first, second),
    )

    ns, ledger, fake_websockets = make_world(tmp, 'token', OK_TURN)
    asked_at = []
    ledger.token_check = lambda: (
        asked_at.append(ledger.used()) or (ledger.used() < 1, 'token còn 100 giây')
    )
    with patch.dict(sys.modules, {'websockets': fake_websockets}):
        first = ns['chat'](1, 'tin')
        opened = ScriptedSocket.opened
        second = ns['chat'](2, 'tin 2')
    report(
        'P2-2 token được hỏi trước từng lượt: lượt 2 bị từ chối, không giữ chỗ, không gửi',
        first[0]
        and not second[0]
        and second[1].startswith('token:')
        and asked_at == [0, 1]
        and ledger.used() == 1
        and ScriptedSocket.opened == opened,
        (first, second, asked_at),
    )


def check_real_flow(tmp: Path) -> None:
    """Đoạn điều phối thật từ câu kiểm bytes bản 1 tới lượt chat 2: tiền điều kiện nào hỏng cũng phải dừng trước lượt 2."""
    target = tmp / 'out.md'
    target.write_text('# Tóm tắt\n\n## Kết luận\n', encoding='utf-8')
    variants = {
        'valid': {},
        'hash': {'dr': {'sha256': 'khac'}},
        'not_published': {'s1': {'status': 'publishing', 'adopted_at': None}},
        'not_adopted': {'s1': {'status': 'published', 'adopted_at': None}},
        'store_calls': {'store_calls': lambda: 1},
        'evidence': {'G': types.SimpleNamespace(preserve_artifact=lambda *a: {'ok': False})},
        'earlier_soft_fail': {'fails': ['một kiểm mềm trước đó']},
    }
    for name, overrides in variants.items():
        turns_sent = []
        ns = load_pieces({})
        ns.update(
            fails=[],
            log=[],
            deliv=target,
            dr={'sha256': 'thuc'},
            s1={'status': 'published', 'adopted_at': 1},
            _sha_file=lambda f: 'thuc',
            store_calls=lambda: 0,
            calls0=0,
            out_dir=tmp,
            scen='main',
            rep={},
            FROZEN={'content_v1': [], 'turn_2': 'tin 2'},
            ChatLedger=ns['ChatLedger'],
            G=types.SimpleNamespace(preserve_artifact=lambda *a: {'ok': True, 'sha256': 'thuc'}),
        )
        ns.update(overrides)
        ns['chat'] = lambda n, m: (turns_sent.append(n) or (True, 'ok'))
        stop_reason = ''
        try:
            exec(compile(FLOW_SLICE, str(PILOT), 'exec'), ns)
        except SystemExit as exc:
            stop_reason = str(exc)
        if name == 'valid':
            report(
                'P2-2 điều phối thật, đủ mọi tiền điều kiện: lượt 2 được gọi',
                turns_sent == [2] and not stop_reason,
                (turns_sent, stop_reason),
            )
        else:
            report(
                f'P2-2 điều phối thật, hỏng {name}: dừng trước lượt 2 và không gọi lượt 2',
                turns_sent == [] and bool(stop_reason),
                (turns_sent, stop_reason),
            )


# ───────────── P2-3: tin báo về đúng phiên ─────────────
def check_session_notices() -> None:
    audit = load_pieces({}).get('audit_notices') or (
        lambda *a: {'matched_ok': None, 'required_ok': None, 'error': 'không có hàm audit_notices'}
    )
    kinds = ('goal.succeeded', 'goal.blocked', 'goal.waiting_human')

    def row(ident, kind='goal.succeeded', rev=2, delivered=True):
        return {'id': ident, 'kind': kind, 'revision': rev, 'delivered': delivered}

    def msg(key, goal='g1', receipt=True):
        return {'key': key, 'goal_id': goal, 'receipt': receipt}

    created = {'id': 1, 'kind': 'goal.created', 'revision': 1, 'delivered': True}
    cases = {
        'valid': ([row(3), created], [msg('outbox:3')], True, True),
        'empty_session': ([row(3)], [], False, False),
        'no_notice_at_all': ([], [], False, False),
        'only_old_revision': ([row(3, rev=1)], [msg('outbox:3')], True, False),
        'other_goal': ([row(3)], [msg('outbox:3', goal='g2')], False, False),
        'no_receipt': ([row(3)], [msg('outbox:3', receipt=False)], False, False),
        'delivered_without_message': ([row(3), row(4)], [msg('outbox:3')], False, False),
        'duplicate': ([row(3)], [msg('outbox:3'), msg('outbox:3')], False, False),
        'stranger_key': ([row(3)], [msg('outbox:3'), msg('outbox:99')], False, False),
        'pending': ([row(3), row(5, delivered=False)], [msg('outbox:3')], False, False),
    }
    for name, (rows, msgs, want_match, want_req) in cases.items():
        verdict = audit(rows, msgs, 2, 'g1', kinds)
        report(
            f'P2-3 {name}: matched={want_match}, required={want_req}',
            verdict['matched_ok'] == want_match and verdict['required_ok'] == want_req,
            verdict,
        )

    # Câu kiểm của bộ chạy trên danh sách khoá trong phiên: danh sách rỗng không còn được tính là đạt.
    notice_check = FLOW.body[first_call_with_label(FLOW.body, 'sau khởi động lại: mỗi tin báo')]
    for keys, want in (
        ([], False),
        ([('outbox:1', True)], True),
        ([('outbox:1', False)], False),
        ([('outbox:1', True), ('outbox:1', True)], False),
    ):
        ns = load_pieces({})
        ns.update(fails=[], log=[], keys=keys)
        run_nodes([notice_check], ns)
        report(
            f"P2-3 câu kiểm khoá trong phiên {keys}: {'đạt' if want else 'không đạt'}",
            (not ns['fails']) == want,
        )


with tempfile.TemporaryDirectory(prefix='a4-pilot-gate-') as td:
    workdir = Path(td)
    check_turn_outcomes(workdir)
    check_reserve_gates(workdir)
    check_real_flow(workdir)
    check_session_notices()

# ═══════════ Review cổng pilot vòng 2: hậu kiểm lượt engine của dry và dừng cả đợt ═══════════
# Chạy đúng các nút AST của bộ chạy: khối đọc sổ usage trong `finally` của run_case cùng câu kiểm ngay sau nó, đoạn giữ
# bằng chứng, và vòng điều phối dry (chỉ thay subprocess.run). Không server, không model.
FINALLY = next(
    node for node in RUN_CASE.body if isinstance(node, ast.Try) and node.finalbody
).finalbody
USAGE = next(
    i
    for i, node in enumerate(FINALLY)
    if isinstance(node, ast.Try) and 'engine_turns_logged' in ast.unparse(node)
)
# Bộ chạy trước bản sửa chưa có bước giữ bằng chứng: KEEP_AT khi đó là None và các ca liên quan báo hỏng (để đối chứng).
KEEP_AT = next(
    (
        i
        for i, node in enumerate(FINALLY)
        if isinstance(node, ast.Assign) and ast.unparse(node).startswith('keep =')
    ),
    None,
)
DRIVER = next(
    node
    for node in PILOT_TREE.body
    if isinstance(node, ast.For) and 'DRY_CASES.items' in ast.unparse(node.iter)
)
UNVERIFIED = {'engine_turns_logged': None, 'engine_turns_status': 'unverified: JSONDecodeError'}


def evidence_nodes() -> list:
    """Câu `keep =`, câu in A4_PILOT_KEPT ngay sau nó, và các câu if có dọn thư mục (rmtree) phía sau."""
    cleanup = [
        node
        for node in FINALLY[KEEP_AT + 2 :]
        if isinstance(node, ast.If) and 'rmtree' in ast.unparse(node)
    ]
    return FINALLY[KEEP_AT : KEEP_AT + 2] + cleanup


def capture_print(lines: list):
    return lambda *a, **k: lines.append(' '.join(map(str, a)))


def run_without_keep_env(nodes, ns: dict) -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop('NAOTA_RESONANCE_A4_KEEP', None)
        run_nodes(nodes, ns)


def drive(first: dict, dry_dir=None, kept_dir=None):
    """Chạy vòng điều phối dry thật với hai ca; chỉ subprocess.run là giả. Trả (các ca đã mở, danh sách bad)."""
    launched = []

    def fake_run(*args, **kw):
        scenario = kw['env']['NAOTA_RESONANCE_A4_SCENARIO']
        launched.append(scenario)
        summary = {
            'acceptance': 'stopped',
            'model_turns': {'chat_simulated': 0, 'chat_real': 0},
            'engine_turns_logged': 0,
            'engine_turns_status': 'verified',
        }
        stdout = 'dừng như mong đợi\n'
        if scenario == 'first':
            if first.get('no_report'):
                return types.SimpleNamespace(stdout='vỡ giữa chừng\n', stderr='', returncode=1)
            summary.update(first)
            if kept_dir:
                stdout += f'A4_PILOT_KEPT {kept_dir}\n'
        return types.SimpleNamespace(
            stdout=stdout + 'A4_PILOT ' + json.dumps(summary), stderr='', returncode=1
        )

    expectation = ({}, 'stopped', 'dừng như mong đợi')
    ns = {
        'os': os,
        'sys': sys,
        'HERE': PILOT,
        'ROOT': ROOT,
        'json': json,
        'Path': Path,
        'bad': [],
        'subprocess': types.SimpleNamespace(run=fake_run),
        'print': lambda *a, **k: None,
        'DRY_CASES': {'first': expectation, 'second': expectation},
        'DRY_TURNS': {'first': 0, 'second': 0},
    }
    env = {'NAOTA_RESONANCE_A4_DRY_DIR': str(dry_dir)} if dry_dir else {}
    with patch.dict(os.environ, env, clear=True):
        run_nodes([DRIVER], ns)
    return launched, ns['bad']


def check_usage_counts(tmp: Path) -> None:
    counts = {
        # tên: (usage.json, usage-events.jsonl hay None, đọc bị từ chối, số mong đợi)
        'zero': ('{"days": {}, "total": {}}', '', False, 0),
        # Vòng 3: sổ từng lượt có từ đầu ca, nên mất sổ là không xác minh được chứ không phải 0.
        'zero_no_events_file': ('{"days": {}, "total": {}}', None, False, None),
        'missing_turns': (
            '{"total": {"cli": {"in": 100, "out": 10, "cost": 0.1}}}',
            '',
            False,
            None,
        ),
        'missing_turns_next_to_valid': (
            '{"total": {"a": {"turns": 0}, "b": {"in": 5}}}',
            '',
            False,
            None,
        ),
        'one': (
            '{"total": {"cli|x": {"in": 9, "out": 1, "turns": 1, "cost": 0.1}}}',
            '{"model": "x"}\n',
            False,
            1,
        ),
        'truncated': ('{"total":', '', False, None),
        'permission': ('{"total": {"cli|x": {"turns": 1}}}', '{"m": 1}\n', True, None),
        'not_object': ('[]', '', False, None),
        'total_list': ('{"total": []}', '', False, None),
        'turns_text': ('{"total": {"a": {"turns": "1"}}}', '', False, None),
        'turns_negative': ('{"total": {"a": {"turns": -1}}}', '', False, None),
        'turns_bool': ('{"total": {"a": {"turns": true}}}', '', False, None),
        'missing_usage': (None, '', False, None),
        'events_disagree': ('{"days": {}, "total": {}}', '{"model": "lot"}\n', False, None),
    }
    usage_code = compile(
        ast.Module(body=FINALLY[USAGE : USAGE + 2], type_ignores=[]), str(PILOT), 'exec'
    )
    for name, (usage, events, denied, want) in counts.items():
        state = tmp / ('c-' + name)
        state.mkdir()
        if usage is not None:
            (state / 'usage.json').write_text(usage, encoding='utf-8')
        if events is not None:
            (state / 'usage-events.jsonl').write_text(events, encoding='utf-8')
        verdicts = []
        ns = {
            'state': state,
            'json': json,
            'rep': {},
            'MODE': 'dry',
            'check': lambda label, cond, **kw: verdicts.append(bool(cond)),
        }
        crash = ''
        try:
            if denied:
                with patch.object(Path, 'read_text', side_effect=PermissionError('bị khoá')):
                    exec(usage_code, ns)
            else:
                exec(usage_code, ns)
        except Exception as exc:  # noqa: BLE001 - dữ liệu sai cấu trúc làm mã cũ văng lỗi: tính là hỏng, không sập test
            crash = f'{type(exc).__name__}: {exc}'
        logged = ns['rep'].get('engine_turns_logged')
        label = ns['rep'].get('engine_turns_status', '')
        right_type = type(logged) is int if want is not None else logged is None
        report(
            f"vòng 2 sổ usage {name}: báo {want!r}, câu kiểm dry {'đạt' if want == 0 else 'không đạt'}",
            not crash and logged == want and right_type and verdicts == [want == 0],
            crash or ns['rep'],
        )
        report(
            f"vòng 2 sổ usage {name}: nhãn {'verified' if want is not None else 'unverified kèm lý do'}",
            label == 'verified' if want is not None else label.startswith('unverified: '),
            crash or ns['rep'],
        )


def check_case_evidence(tmp: Path) -> None:
    """Phía ca: chưa xác minh được 0 lượt thì giữ thư mục ca, cả tệp hỏng; đã xác minh 0 thì dọn."""
    for logged, want_kept in ((0, False), (1, True), (None, True)):
        if KEEP_AT is None:
            report(
                f'vòng 2 bằng chứng ca, lượt engine {logged!r}: bộ chạy có bước giữ bằng chứng',
                False,
                'không có `keep =`',
            )
            continue
        case_dir = tmp / f'ca-{logged}'
        (case_dir / 'state').mkdir(parents=True)
        (case_dir / 'state' / 'usage.json').write_text('{"total":', encoding='utf-8')
        printed = []
        ns = {
            'rep': {'engine_turns_logged': logged},
            'os': os,
            'base': case_dir,
            'json': json,
            'MODE': 'dry',
            'shutil': shutil,
            'print': capture_print(printed),
        }
        run_without_keep_env(evidence_nodes(), ns)
        kept = (
            case_dir.exists()
            and (case_dir / 'state' / 'usage.json').read_text(encoding='utf-8') == '{"total":'
        )
        announced = any(line.startswith('A4_PILOT_KEPT ') for line in printed)
        report(
            f"vòng 2 bằng chứng ca, lượt engine {logged!r}: {'giữ nguyên thư mục và tệp hỏng' if want_kept else 'dọn đi'}",
            kept == want_kept and announced == want_kept,
            printed,
        )


def check_driver(tmp: Path) -> None:
    """Vòng điều phối dry thật: dừng cả đợt ngay khi một ca có lượt engine hoặc không xác minh được."""
    launched, bad = drive({})
    report(
        'vòng 2 điều phối: ca âm ra đúng kỳ vọng và đã xác minh 0 lượt thì đợt chạy đủ',
        launched == ['first', 'second'] and bad == [],
        (launched, bad),
    )
    for name, first in (
        ('một lượt engine', {'engine_turns_logged': 1}),
        ('số đếm không xác minh được', UNVERIFIED),
        ('số đếm sai kiểu', {'engine_turns_logged': '0'}),
        ('có lượt thật', {'model_turns': {'chat_simulated': 0, 'chat_real': 1}}),
        ('tiến trình ca không có báo cáo', {'no_report': True}),
    ):
        launched, bad = drive(first)
        report(
            f'vòng 2 điều phối, {name}: dừng cả đợt sau ca đầu, ca thứ hai không được mở',
            launched == ['first'] and bad == ['first'],
            (launched, bad),
        )

    # Trước khi đợt dừng, bằng chứng của ca được chép nguyên vẹn vào hồ sơ dry.
    kept_dir = tmp / 'giu-lai'
    (kept_dir / 'state').mkdir(parents=True)
    (kept_dir / 'state' / 'usage.json').write_text('{"total":', encoding='utf-8')
    (kept_dir / 'server-1.log').write_text('nhật ký server\n', encoding='utf-8')
    dry_dir = tmp / 'ho-so-dry'
    launched, _bad = drive(UNVERIFIED, dry_dir=dry_dir, kept_dir=kept_dir)
    incident = dry_dir / 'incident-first'
    report(
        'vòng 2 điều phối: bằng chứng ca sự cố (tệp hỏng, log server) được chép nguyên vẹn rồi mới dừng',
        launched == ['first']
        and (incident / 'state' / 'usage.json').read_text(encoding='utf-8') == '{"total":'
        and (incident / 'server-1.log').is_file()
        and (dry_dir / 'a4-pilot-dry-first.txt').is_file(),
        launched,
    )


with tempfile.TemporaryDirectory(prefix='a4-pilot-gate-r2-') as td:
    workdir = Path(td)
    check_usage_counts(workdir)
    check_case_evidence(workdir)
    check_driver(workdir)


# ═══════════ Review cổng pilot vòng 3: hai phản ví dụ đi trọn chuỗi unverified, không đạt, giữ bằng chứng, dừng đợt ═══════════
def check_round_three(tmp: Path) -> None:
    for name, usage, events in (
        ('mất sổ từng lượt', '{"days": {}, "total": {}}', None),
        ('thiếu turns', '{"total": {"cli": {"in": 100, "out": 10, "cost": 0.1}}}', ''),
    ):
        case_dir = tmp / name.replace(' ', '-')
        state = case_dir / 'state'
        state.mkdir(parents=True)
        (state / 'usage.json').write_text(usage, encoding='utf-8')
        if events is not None:
            (state / 'usage-events.jsonl').write_text(events, encoding='utf-8')
        verdicts, printed = [], []
        ns = {
            'state': state,
            'json': json,
            'rep': {},
            'MODE': 'dry',
            'base': case_dir,
            'os': os,
            'shutil': shutil,
            'print': capture_print(printed),
            'check': lambda label, cond, **kw: verdicts.append(bool(cond)),
        }
        nodes = FINALLY[USAGE : USAGE + 2]
        if KEEP_AT is not None:
            nodes = nodes + evidence_nodes()
        run_without_keep_env(nodes, ns)
        rep = ns['rep']
        report(
            f'vòng 3 {name}: số đếm None, nhãn unverified, câu kiểm dry không đạt',
            rep.get('engine_turns_logged') is None
            and str(rep.get('engine_turns_status', '')).startswith('unverified: ')
            and verdicts == [False],
            rep,
        )
        # Mã cũ coi đây là 0 đã xác minh nên xoá luôn thư mục ca: tính là hỏng, không làm sập test (để đối chứng).
        usage_file = state / 'usage.json'
        kept = usage_file.is_file() and usage_file.read_text(encoding='utf-8') == usage
        report(
            f'vòng 3 {name}: thư mục ca và sổ còn y như lúc phát hiện',
            kept
            and (events is None) == (not (state / 'usage-events.jsonl').exists())
            and any(line.startswith('A4_PILOT_KEPT ') for line in printed),
            printed or 'thư mục ca đã bị xoá',
        )
        launched, bad = drive(
            {
                'engine_turns_logged': rep.get('engine_turns_logged'),
                'engine_turns_status': rep.get('engine_turns_status'),
            }
        )
        report(
            f'vòng 3 {name}: bộ điều phối dừng cả đợt sau ca đầu',
            launched == ['first'] and bad == ['first'],
            (launched, bad),
        )


with tempfile.TemporaryDirectory(prefix='a4-pilot-gate-r3-') as td:
    check_round_three(Path(td))

# ═══════════ Sau pilot real-1: thẻ turn của host khi đối chiếu tin báo ═══════════
# Lần chạy thật duy nhất (tại 5305687a) báo technical_failed vì `audit_notices` đòi tập khoá trong phiên phải bằng đúng tập
# outbox, trong khi host còn đặt thẻ `turn:<message_ref>` sau mỗi lượt chat lập hay sửa mục tiêu. Dry mô phỏng lượt chat
# nên không có thẻ này. Dữ liệu dưới đây chép đúng ba thẻ của lần chạy đó (khoá, mục tiêu, revision, id tin, nội dung).
RSID, RGID = 'aa2c8660c01540a2b2e78487c4e3173d', 'g_8163e17553dc'
T1, T2 = f'turn:msg:{RSID}:1', f'turn:msg:{RSID}:4'
REAL_CARDS = [  # (id tin, khoá, revision, câu)
    (3, T1, 1, 'Naota đã lập mục tiêu từ việc này.'),
    (6, T2, 2, 'Naota đã cập nhật cách hiểu mục tiêu.'),
    (7, 'outbox:3', 2, 'Đã xong phần kiểm được của mục tiêu: ...'),
]
REAL_OUTBOX = [(1, 'goal.created', 1), (2, 'goal.revised', 2), (3, 'goal.waiting_human', 2)]
REAL_EVENTS = [
    (1, 'created', f'msg:{RSID}:1'),
    (1, 'submission_received', ''),
    (2, 'reframe', f'msg:{RSID}:4'),
    (2, 'artifact_adopted', f'msg:{RSID}:4'),
]

import resonance as R  # noqa: E402

PIECES = load_pieces({})
# Bộ chạy trước bản sửa không có read_notice_evidence: phần hàm thuần vẫn chạy bằng audit_notices cũ (để đối chứng), còn
# phần đọc SQLite báo hỏng.
audit, reader = PIECES['audit_notices'], PIECES.get('read_notice_evidence')
NOTIFY = R.NOTIFY_KINDS


def outbox_row(ident, kind, rev, delivered=True):
    return {'id': ident, 'kind': kind, 'revision': rev, 'delivered': delivered}


def card(key, rev, goal=RGID, receipt=True, event=None):
    return {
        'key': key,
        'goal_id': goal,
        'revision': rev,
        'receipt': receipt,
        'turn_event': key.startswith('turn:') if event is None else event,
    }


def with_first(first_card):
    """Bộ ba thẻ thật, thay thẻ turn đầu bằng `first_card`."""
    return [first_card, card(T2, 2), card('outbox:3', 2)]


# 1) Hàm thuần: thẻ turn chỉ được thêm khi đủ chứng thực, và không thay được outbox bắt buộc.
ROWS = [outbox_row(*item) for item in REAL_OUTBOX]
REAL = [card(T1, 1), card(T2, 2), card('outbox:3', 2)]
PURE = {
    'ba thẻ thật (turn r1, turn r2, outbox r2)': (ROWS, REAL, True, True),
    'chỉ có turn, không có outbox': (ROWS, [card(T1, 1), card(T2, 2)], False, False),
    'chỉ có turn, outbox rỗng': ([], [card(T1, 1)], False, False),
    'turn không biên nhận': (ROWS, with_first(card(T1, 1, receipt=False)), False, False),
    'turn có biên nhận của tin khác (receipt không phải True)': (
        ROWS,
        with_first(card(T1, 1, receipt=None)),
        False,
        False,
    ),
    'turn sai mục tiêu': (ROWS, with_first(card(T1, 1, goal='g_khac')), False, False),
    'turn không nối được sự kiện lập/sửa mục tiêu': (
        ROWS,
        with_first(card(T1, 1, event=False)),
        False,
        False,
    ),
    'turn không có revision': (ROWS, with_first(card(T1, None)), False, False),
    'turn revision vượt revision cuối': (
        ROWS,
        [card(T1, 1), card(T2, 3), card('outbox:3', 2)],
        False,
        False,
    ),
    'turn lặp': (ROWS, [card(T1, 1), *REAL], False, False),
    'khoá lạ': (ROWS, REAL + [card('note:1', 2)], False, False),
    'outbox lạ (tin không có trong outbox)': (ROWS, REAL + [card('outbox:99', 2)], False, False),
    'outbox bắt buộc chỉ ở revision cũ': (
        [outbox_row(3, 'goal.waiting_human', 1)],
        [card(T1, 1), card(T2, 2), card('outbox:3', 1)],
        True,
        False,
    ),
    'thẻ outbox ghi sai revision của dòng outbox': (
        ROWS,
        [card(T1, 1), card(T2, 2), card('outbox:3', 1)],
        False,
        False,
    ),
    'outbox còn tin chờ gửi': (
        ROWS + [outbox_row(4, 'goal.succeeded', 2, delivered=False)],
        REAL,
        False,
        False,
    ),
    'outbox đã gửi mà phiên không có tin': (
        ROWS + [outbox_row(5, 'goal.succeeded', 2)],
        REAL,
        False,
        False,
    ),
}
for name, (rows, msgs, want_match, want_req) in PURE.items():
    verdict = audit(rows, msgs, 2, RGID, NOTIFY)
    report(
        f'real-1 {name}: matched={want_match}, required={want_req}',
        verdict['matched_ok'] == want_match and verdict['required_ok'] == want_req,
        verdict,
    )


def build_run_copy(root, name, mutate=None):
    """Dựng hai SQLite theo đúng lược đồ và dữ liệu của lần chạy thật; `mutate(sessions, goals)` làm hỏng một mắt xích."""
    folder = Path(root) / name
    folder.mkdir()
    conv_db = folder / 'conversations.db'
    goal_db = folder / 'resonance.sqlite3'
    convo = sqlite3.connect(str(conv_db))
    convo.executescript(
        'CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT);'
        'CREATE TABLE report_receipts (session_id TEXT, report_key TEXT, goal_id TEXT, message_id '
        'INTEGER, PRIMARY KEY(session_id, report_key, goal_id));'
    )
    for mid, role, text in (
        (1, 'user', 'lượt 1'),
        (2, 'assistant', 'trả lời lượt 1'),
        (4, 'user', 'lượt 2'),
        (5, 'assistant', 'trả lời lượt 2'),
    ):
        convo.execute('INSERT INTO messages VALUES (?, ?, ?, ?)', (mid, RSID, role, text))
    for mid, key, rev, text in REAL_CARDS:
        block = json.dumps({'goal_id': RGID, 'revision': rev, 'report': key})
        convo.execute(
            "INSERT INTO messages VALUES (?, ?, 'assistant', ?)",
            (mid, RSID, f'{text}\n<!-- NAOTA_RESONANCE: {block} -->'),
        )
        convo.execute('INSERT INTO report_receipts VALUES (?, ?, ?, ?)', (RSID, key, RGID, mid))
    goals = sqlite3.connect(str(goal_db))
    goals.executescript(
        'CREATE TABLE outbox (id INTEGER PRIMARY KEY, goal_id TEXT, kind TEXT, payload_json TEXT, '
        'delivered_at REAL);'
        'CREATE TABLE goal_events (id INTEGER PRIMARY KEY, goal_id TEXT, revision INTEGER, kind TEXT, '
        "message_ref TEXT NOT NULL DEFAULT '');"
    )
    for ident, kind, rev in REAL_OUTBOX:
        goals.execute(
            'INSERT INTO outbox VALUES (?, ?, ?, ?, ?)',
            (ident, RGID, kind, json.dumps({'revision': rev}), 1.0),
        )
    for rev, kind, ref in REAL_EVENTS:
        goals.execute(
            'INSERT INTO goal_events(goal_id, revision, kind, message_ref) VALUES (?, ?, ?, ?)',
            (RGID, rev, kind, ref),
        )
    try:
        if mutate:
            mutate(convo, goals)
        convo.commit()
        goals.commit()
    finally:
        convo.close()
        goals.close()
    return conv_db, goal_db


def retarget_first_turn(convo, goals):
    """Thẻ turn đầu trỏ sang message_ref của một phiên khác (thẻ, biên nhận và sự kiện cùng đổi)."""
    other = 'turn:msg:phien-khac:1'
    convo.execute('UPDATE messages SET content=replace(content, ?, ?) WHERE id=3', (T1, other))
    convo.execute(
        "UPDATE report_receipts SET report_key='turn:msg:phien-khac:1' WHERE report_key=?", (T1,)
    )
    goals.execute("UPDATE goal_events SET message_ref='msg:phien-khac:1' WHERE kind='created'")


def regoal_second_turn(convo, goals):
    """Thẻ turn thứ hai mang một mục tiêu khác (cả nội dung tin lẫn biên nhận)."""
    convo.execute("UPDATE messages SET content=replace(content, ?, 'g_khac') WHERE id=6", (RGID,))
    convo.execute("UPDATE report_receipts SET goal_id='g_khac' WHERE report_key=?", (T2,))


def drop_outbox_message(convo, goals):
    convo.execute('DELETE FROM messages WHERE id=7')
    convo.execute("DELETE FROM report_receipts WHERE report_key='outbox:3'")


if reader is None:
    report(
        'real-1: bộ chạy có read_notice_evidence (chỉ đọc, kiểm biên nhận và sự kiện của thẻ turn)',
        False,
    )
else:
    # 2) Đọc dữ liệu: mỗi biến thể làm hỏng một mắt xích chứng thực của thẻ turn trên bản SQLite của lần chạy.
    BROKEN = {
        'dữ liệu thật': (None, True, True),
        'biên nhận turn r1 trỏ tin khác (tin 2)': (
            lambda s, g: s.execute(
                'UPDATE report_receipts SET message_id=2 WHERE report_key=?', (T1,)
            ),
            False,
            False,
        ),
        'biên nhận turn r2 ở phiên khác': (
            lambda s, g: s.execute(
                "UPDATE report_receipts SET session_id='phien-khac' WHERE report_key=?", (T2,)
            ),
            False,
            False,
        ),
        'turn r2 mất biên nhận': (
            lambda s, g: s.execute('DELETE FROM report_receipts WHERE report_key=?', (T2,)),
            False,
            False,
        ),
        'sự kiện sửa mục tiêu của turn r2 ở revision khác': (
            lambda s, g: g.execute("UPDATE goal_events SET revision=1 WHERE kind='reframe'"),
            False,
            False,
        ),
        'sự kiện của turn r1 không phải lập/sửa mục tiêu': (
            lambda s, g: g.execute(
                "UPDATE goal_events SET kind='submission_received' WHERE kind='created'"
            ),
            False,
            False,
        ),
        'thẻ turn trỏ message_ref của phiên khác': (retarget_first_turn, False, False),
        'thẻ turn mang mục tiêu khác': (regoal_second_turn, False, False),
        'thêm một thẻ turn lặp khoá': (
            lambda s, g: s.execute(
                "INSERT INTO messages VALUES (8, ?, 'assistant', (SELECT content FROM messages "
                'WHERE id=3))',
                (RSID,),
            ),
            False,
            False,
        ),
        'outbox:3 mất tin trong phiên, chỉ còn turn': (drop_outbox_message, False, False),
    }
    with tempfile.TemporaryDirectory(prefix='a4-pilot-gate-real1-') as td:
        for index, (name, (mutate, want_match, want_req)) in enumerate(BROKEN.items()):
            conv_db, goal_db = build_run_copy(td, f'v{index}', mutate)
            before = (conv_db.read_bytes(), goal_db.read_bytes())
            rows, msgs = reader(conv_db, goal_db, RSID, RGID, R.parse_goal_blocks)
            verdict = audit(rows, msgs, 2, RGID, NOTIFY)
            report(
                f'real-1 đọc SQLite, {name}: matched={want_match}, required={want_req}',
                verdict['matched_ok'] == want_match and verdict['required_ok'] == want_req,
                (verdict, msgs),
            )
            report(
                f'real-1 đọc SQLite, {name}: chỉ đọc, không một byte nào đổi',
                (conv_db.read_bytes(), goal_db.read_bytes()) == before,
            )
        conv_db, goal_db = build_run_copy(td, 'keys')
        _rows, msgs = reader(conv_db, goal_db, RSID, RGID, R.parse_goal_blocks)
        seen = [
            (m['key'], m['revision'], m['message_id'], m['receipt'], m['turn_event']) for m in msgs
        ]
        report(
            'real-1 đọc SQLite: đúng ba thẻ, biên nhận khớp chính tin, hai thẻ turn nối được sự kiện',
            seen
            == [(T1, 1, 3, True, True), (T2, 2, 6, True, True), ('outbox:3', 2, 7, True, False)],
            msgs,
        )

    # 3) Bộ chạy đọc qua hàm chỉ đọc mới, không còn tự dò phiên bằng report_receipt (cách đó không tách được tin).
    audit_source = ast.unparse(NESTED['notice_audit'])
    report(
        'real-1: notice_audit đi qua read_notice_evidence và audit_notices',
        'read_notice_evidence(' in audit_source
        and 'audit_notices(' in audit_source
        and 'report_receipt(' not in audit_source,
        audit_source,
    )

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
