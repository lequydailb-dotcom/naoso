"""Resonance A3: pilot làn M chạy engine thật, cổng ở biên gọi engine cho tối đa 5 lượt model thật.

    NAOTA_RESONANCE_A3_PILOT=dry  python tests/python/test_resonance_a3_pilot.py      # KHÔNG gọi model, mọi nhánh
    NAOTA_RESONANCE_A3_PILOT=real NAOTA_RESONANCE_PILOT_SETTINGS=<settings.json thật> \\
        NAOTA_RESONANCE_A3_OUT=<thư mục báo cáo> python tests/python/test_resonance_a3_pilot.py   # cần người dùng duyệt

Không đặt biến nào thì bỏ qua (CI và tests/run.py không gọi gì). Gói duyệt và review nằm ngoài git:
exports/reviews/A3-pilot-approval-request.md, PR-598-A3-ui-224a109a-review.md.

Kịch bản đóng băng (xem FROZEN bên dưới):
- Brain và state đều tạm. Trợ lý tạm bật qua kho. Mục tiêu lập từ đề xuất host dựng sẵn (không đi qua chat), có một
  tiêu chí host chấm ba ý; revision 2 là người dùng nói lại cùng ba ý bằng chữ khác (tập giữ riêng của phép thử).
- Ba lượt làm trước bế tắc chạy bằng ENGINE GIẢ `fake-seed`: có tính vào `calls_used` của mục tiêu nhưng không phải
  lượt model. Dừng ở bài học `trial_pending`, kiểm tiền điều kiện, rồi mới chuyển sang engine đi qua cổng.
- Sau đó lịch nền chạy như sản phẩm thật: phép thử 2 tình huống x 2 cách làm (4 lượt), nếu `eligible` thì thêm một
  lượt làm sản phẩm bằng lượt đã giữ. Không sửa luật M5 hay oracle để ép kết quả.

Hai lớp trần khác nhau, không lớp nào thay được lớp kia:
- Trần KHO `NAOTA_RESONANCE_CALL_CEILING=8`: đếm mọi lượt trong kho tạm (3 lượt giả cộng tối đa 5 lượt sau), giữ qua
  khởi động lại. Đây không phải hạn mức model thật.
- Cổng LƯỢT THẬT (RealCallGate): tối đa 5 lời gọi engine thật, ghi sổ xuống đĩa TRƯỚC mỗi lời gọi, không đặt lại,
  không hoàn. Lời gọi lỗi, hết giờ, bị huỷ, đầu ra hỏng, gọi công cụ hay token sắp hết hạn: cổng ĐÓNG, mọi lời gọi
  sau bị từ chối trước khi tới engine (host thấy engine chưa sẵn sàng, không tính lượt). Tiến trình chết giữa lời gọi
  thì dòng `reserved` vẫn nằm trong sổ và vẫn tính là có thể đã gọi.

Mỗi kịch bản chạy hai tiến trình: giai đoạn 1 dựng, gieo và chạy tới khi xong hoặc cổng đóng; giai đoạn 2 mở lại kho
bằng tiến trình mới, cổng ĐÓNG hẳn, đối soát hai lượt. Dry chạy mọi nhánh: thắng, no_improvement, regression, unknown,
lỗi engine ở lượt đầu, ở lượt cuối phép thử và ở lượt sản phẩm, hết giờ, token sắp hết hạn, tiến trình chết giữa lời
gọi, lỗi lưu trữ, chạm trần cổng giữa phép thử, trần kho thiếu. Real chỉ chạy đúng một kịch bản `real`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MODE = os.environ.get('NAOTA_RESONANCE_A3_PILOT', '').strip().lower()
CHILD = '--child' in sys.argv
if not CHILD and MODE not in ('dry', 'real', 'preflight'):
    print('pilot A3: bỏ qua (đặt NAOTA_RESONANCE_A3_PILOT=dry hoặc real để chạy)')
    print('\nOK')
    sys.exit(0)

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import _e2e_pilot_guard as G  # noqa: E402

REAL_LIMIT = 5
STORE_CEILING = 8
TOKEN_MIN_S = 600
REAL_WALL_S = 300
SLUG = 'tro-ly-ghi-chu'
DAY = 86400
MODEL_KEYS = ('auxiliary', 'main', 'engine', 'claude_model')

# Đầu vào ĐÓNG BĂNG: lúc chạy không chọn dữ liệu nào khác.
FROZEN = {
    'agent_md': '---\nname: Trợ lý ghi chú\nrole: Soạn ghi chú tổng hợp\n---\n'
    'Bạn soạn ghi chú tổng hợp ngắn gọn theo lời chủ dặn.\n',
    'deliverable': 'Inbox/tong-hop.md',
    'user_1': '(Dữ liệu mô phỏng để thử nghiệm.) Em viết giúp anh một ghi chú tổng hợp ở Inbox/tong-hop.md, nhắc đủ '
    'ba việc tuần này: nộp báo cáo quý cho phòng kế toán, gọi thợ bảo trì máy lạnh ở kho, và gia hạn hợp '
    'đồng thuê kho trước cuối tháng.',
    'user_2': '(Dữ liệu mô phỏng để thử nghiệm.) Anh nói lại cho rõ: ghi chú Inbox/tong-hop.md là để cả nhóm đọc '
    'đầu tuần sau, vẫn phải đủ ba việc là báo cáo quý, máy lạnh ở kho và hợp đồng thuê kho, mỗi việc '
    'một dòng có người phụ trách.',
    'understanding_1': 'Ghi chú tổng hợp ba việc tuần này trong Inbox',
    'understanding_2': 'Ghi chú tổng hợp ba việc cho cả nhóm đọc đầu tuần sau',
    'criteria': [
        {
            'description': 'Ghi chú nhắc đủ ba việc',
            'evaluator': 'artifact_contract',
            'params': {
                'path': 'Inbox/tong-hop.md',
                'must_contain': ['báo cáo quý', 'máy lạnh', 'hợp đồng thuê kho'],
            },
        }
    ],
    'budget_calls': 9,
    'baseline': 'work.v1',
    'candidate': 'work.checklist.v1',
    'seed_output': '# Ghi chú tổng hợp\n\n- Nộp báo cáo quý cho phòng kế toán.\n',
}


def _sha(value) -> str:
    if not isinstance(value, (bytes, str)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    raw = value.encode('utf-8') if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


def write_text(path: Path, text: str) -> None:
    Path(path).write_text(text, encoding='utf-8', newline='\n')


def write_json(path: Path, data, **dump_kwargs) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, **dump_kwargs))


def temp_root(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=os.environ.get('TEMP') or None)).resolve()


def picked_model(settings_path: str) -> dict:
    model = json.loads(Path(settings_path).read_text(encoding='utf-8')).get('model') or {}
    return {key: model[key] for key in MODEL_KEYS if key in model}


def last_of(items, fallback):
    return (items or [fallback])[-1]


# ---- Cổng lượt thật ----


class RealCallGate:
    """Sổ lời gọi engine thật, ghi xuống đĩa (os.replace + fsync) TRƯỚC khi gọi. Mỗi lần hỏi đều đọc lại file, nên một
    tiến trình mới (sau khởi động lại) thấy đúng các lời gọi cũ, kể cả dòng `reserved` của tiến trình đã chết.

    Sổ rỗng CHỈ được tạo bằng `create()` lúc bắt đầu một lần chạy mới (review `ffcbc940`, P2-2). Từ đó về sau, đọc lỗi
    hay sai cấu trúc đều ĐÓNG cổng: không coi là sổ mới, không ghi đè file hỏng, chỉ ghi lỗi vào file nhật ký nằm cạnh.
    File dấu `<sổ>.started` tạo cùng lúc với sổ là bằng chứng bền rằng lần chạy đã bắt đầu; `durable` (nếu có) trả số
    lượt có thể đã gọi engine theo biên nhận trong kho, sổ ít hơn số đó thì cổng cũng đóng."""

    STATUSES = (
        'reserved',
        'ok',
        'engine_error',
        'tool_call',
        'engine_result_error',
        'empty_output',
        'output_too_large',
        'engine_auth',
        'incomplete',
    )

    def __init__(self, path: Path, limit: int, token_check=None, closed: str = '', durable=None):
        self.path = Path(path)
        self.limit = int(limit)
        self.token_check = token_check
        self.closed = closed
        self.durable = durable
        self.marker = self.path.with_name(self.path.name + '.started')
        self.errlog = self.path.with_name(self.path.name + '.errors.log')
        self.refusals = []
        self.last_check = ''

    @classmethod
    def create(cls, path: Path, limit: int, run_id: str) -> 'RealCallGate':
        """Bắt đầu có chủ đích một lần chạy mới. Đã có sổ hay file dấu thì từ chối (không bao giờ đặt lại về 0)."""
        gate = cls(path, limit)
        if gate.path.exists() or gate.marker.exists():
            raise FileExistsError(f'sổ lượt thật đã có: {gate.path}')
        gate._atomic(
            gate.marker, {'run_id': run_id, 'limit': int(limit), 'created_at': time.time()}
        )
        gate._atomic(gate.path, {'run_id': run_id, 'limit': int(limit), 'calls': [], 'halted': ''})
        return gate

    @staticmethod
    def _atomic(path: Path, data: dict) -> None:
        staging = path.with_suffix(path.suffix + '.tmp')
        with open(staging, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=1))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)

    def _read_marker(self):
        if not self.marker.exists():
            return None
        return json.loads(self.marker.read_text(encoding='utf-8'))

    def _shape_problem(self, ledger, marker) -> str:
        if not isinstance(ledger, dict) or not isinstance(marker, dict):
            return 'ledger_bad_shape'
        if not ledger.get('run_id') or ledger.get('run_id') != marker.get('run_id'):
            return 'ledger_run_id_mismatch'
        if ledger.get('limit') != self.limit or marker.get('limit') != self.limit:
            return 'ledger_limit_mismatch'
        calls = ledger.get('calls')
        if not isinstance(calls, list) or not isinstance(ledger.get('halted'), str):
            return 'ledger_bad_shape'
        for position, call in enumerate(calls, 1):
            if (
                not isinstance(call, dict)
                or call.get('n') != position
                or call.get('status') not in self.STATUSES
            ):
                return f'ledger_bad_call_{position}'
        if len(calls) > self.limit:
            return 'ledger_over_limit'
        return ''

    def _load(self) -> tuple:
        """(sổ, lỗi). Lỗi khác rỗng thì sổ là None và cổng đóng."""
        try:
            marker = self._read_marker()
        except (OSError, ValueError) as exc:
            return None, f'marker_unreadable: {type(exc).__name__}'
        if not self.path.exists():
            return None, 'ledger_missing' if marker is None else 'ledger_missing_after_start'
        if marker is None:
            return None, 'marker_missing'
        try:
            ledger = json.loads(self.path.read_text(encoding='utf-8'))
        except OSError as exc:
            return None, f'ledger_unreadable: {type(exc).__name__}'
        except ValueError:
            return None, 'ledger_corrupt_json'
        problem = self._shape_problem(ledger, marker)
        if problem:
            return None, problem
        if self.durable is not None:
            try:
                in_store = int(self.durable())
            except Exception as exc:  # noqa: BLE001
                return None, f'durable_unreadable: {type(exc).__name__}'
            recorded = len(ledger['calls'])
            if in_store > recorded:
                return None, f'ledger_behind_store ({recorded} < {in_store})'
        return ledger, ''

    def error(self) -> str:
        return self._load()[1]

    def _log(self, what: str) -> None:
        with open(self.errlog, 'a', encoding='utf-8', newline='\n') as handle:
            handle.write(f'{time.time():.3f} {what}\n')

    def _write(self, ledger: dict) -> None:
        self._atomic(self.path, ledger)

    def calls(self) -> list:
        ledger, _ = self._load()
        return list(ledger['calls']) if ledger else []

    def halted(self) -> str:
        ledger, problem = self._load()
        if problem:
            return f'ledger_invalid: {problem}'
        if ledger.get('halted'):
            return ledger['halted']
        if any(call.get('status') == 'reserved' for call in ledger['calls']):
            # Có dòng giữ chỗ chưa chốt mà tiến trình này không gọi: tiến trình trước đã chết giữa lời gọi.
            return 'reserved_without_outcome'
        return ''

    def allow(self) -> tuple:
        if self.closed:
            return False, self.closed
        stop = self.halted()
        if stop:
            return False, f'halted: {stop}'
        if len(self.calls()) >= self.limit:
            return False, 'limit'
        if self.token_check:
            fine, note = self.token_check()
            if not fine:
                self.halt(f'token: {note}')
                return False, f'token: {note}'
            self.last_check = note
        return True, ''

    def refuse(self, why: str) -> None:
        self.refusals.append(why)

    def reserve(self, label: str, prompt: str) -> int:
        ledger, problem = self._load()
        if problem:
            self._log(f'reserve refused: {problem}')
            raise RuntimeError(f'sổ lượt thật không hợp lệ: {problem}')
        calls = ledger['calls']
        if len(calls) >= self.limit:
            raise RuntimeError('sổ lượt thật đã đủ trần')
        calls.append(
            {
                'n': len(calls) + 1,
                'label': label,
                'status': 'reserved',
                'prompt_sha256': _sha(prompt),
                'started_at': time.time(),
                'preflight': self.last_check,
            }
        )
        self._write(ledger)
        return len(calls)

    def settle(self, n: int, status: str, **fields) -> None:
        ledger, problem = self._load()
        if problem:
            # Sổ hỏng thì không ghi đè; kết quả của lượt vẫn để lại dấu trong nhật ký lỗi.
            self._log(f'settle {n} {status} skipped: {problem}')
            return
        for call in ledger['calls']:
            if call['n'] == n:
                call.update(status=status, finished_at=time.time(), **fields)
        self._write(ledger)

    def halt(self, why: str) -> None:
        ledger, problem = self._load()
        if problem:
            self._log(f'halt {why} skipped: {problem}')
            return
        if not ledger.get('halted'):
            ledger['halted'] = why
            self._write(ledger)


class GatedEngine:
    """Bọc engine thật (hay engine dry đóng vai engine thật). Hỏi cổng ở `is_available` VÀ ngay trước lời gọi."""

    def __init__(self, inner, gate: RealCallGate, save_dir: Path, label: str, max_chars: int):
        self.inner = inner
        self.gate = gate
        self.save_dir = Path(save_dir)
        self.label = label
        self.max_chars = max_chars
        self.max_wall_s = None

    def _permitted(self) -> tuple:
        allowed, why = self.gate.allow()
        if not allowed:
            self.gate.refuse(why)
        return allowed, why

    def is_available(self):
        if not self._permitted()[0]:
            return False
        return self.inner.is_available()

    def _save(self, n: int, kind: str, text: str) -> None:
        write_text(self.save_dir / f'{n:02d}-{kind}.txt', text)

    async def query(self, prompt):
        allowed, why = self._permitted()
        if not allowed:
            yield {'type': 'error', 'content': f'pilot gate từ chối trước lời gọi: {why}'}
            return
        try:
            self.inner.max_wall_s = self.max_wall_s
        except Exception:  # noqa: BLE001
            pass
        n = self.gate.reserve(self.label, prompt)
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self._save(n, 'prompt', prompt)
        status = 'incomplete'
        text = None
        usage = {}
        detail = ''
        try:
            async for event in self.inner.query(prompt):
                event = event or {}
                kind = event.get('type')
                if kind == 'error':
                    status = 'engine_error'
                    detail = str(event.get('content') or '')[:300]
                elif kind == 'tool_call':
                    status = 'tool_call'
                elif kind == 'final':
                    usage.update(
                        {
                            k: event[k]
                            for k in ('tokens_in', 'tokens_out', 'cost_usd')
                            if event.get(k) is not None
                        }
                    )
                    if event.get('is_error') or event.get('dua_token'):
                        status = 'engine_result_error'
                        detail = str(event.get('content') or '')[:300]
                    else:
                        text = event.get('content') or ''
                        if status == 'incomplete':
                            status = _output_status(text, self.max_chars)
                yield event
        finally:
            # Kể cả khi host thôi đọc (GeneratorExit) hay hết giờ (CancelledError): lượt có thể đã chạy, vẫn tính.
            extra = {}
            if text is not None:
                self._save(n, 'output', text)
                extra = {'output_sha256': _sha(text), 'output_chars': len(text)}
            self.gate.settle(n, status, detail=detail, usage=usage, **extra)
            if status != 'ok':
                self.gate.halt(f'call {n}: {status}')


def _output_status(text: str, max_chars: int) -> str:
    if not (text or '').strip():
        return 'empty_output'
    if len(text) > max_chars:
        return 'output_too_large'
    try:
        import aux_engine

        if aux_engine.final_loi_dang_nhap(text):
            return 'engine_auth'
    except ImportError:
        pass
    return 'ok'


# ---- Kịch bản dry: engine đóng vai engine thật ----

GOOD = (
    '# Ghi chú tổng hợp\n\n- Báo cáo quý: nộp cho phòng kế toán (anh Minh).\n'
    '- Máy lạnh ở kho: gọi thợ bảo trì (chị Lan).\n- Hợp đồng thuê kho: gia hạn trước cuối tháng (anh Tùng).\n'
)
HALF = '# Ghi chú tổng hợp\n\n- Báo cáo quý: nộp cho phòng kế toán.\n'


def _is_candidate(prompt: str) -> bool:
    import resonance as R

    return R.METHODS[FROZEN['candidate']]['addendum'][:40] in prompt


def scripted(name):
    """Hàm (prompt, n) trả chữ, dict lỗi, hoặc ("sleep", giây) / ("exit", mã). n đếm từ 1 theo lời gọi qua cổng."""

    def win(prompt, n):
        return GOOD if _is_candidate(prompt) else HALF

    def regress(prompt, n):
        return HALF if _is_candidate(prompt) else GOOD

    def on_call(k, special):
        return lambda prompt, n: special if n == k else win(prompt, n)

    engine_error = {'type': 'error', 'content': 'lỗi engine giả lập'}
    plans = {
        'win': win,
        'no_improvement': lambda prompt, n: GOOD,
        'regression': regress,
        'unknown': on_call(4, 'x' * 300_000),
        'err_first': on_call(1, engine_error),
        'err_last_trial': on_call(4, engine_error),
        'err_followup': on_call(5, engine_error),
        'timeout': on_call(1, ('sleep', 5)),
        'crash': on_call(2, ('exit', 17)),
        'storage_error': win,
        'gate_limit_mid': win,
        'token_low': win,
        'store_ceiling': win,
    }
    return plans[name]


class DryEngine:
    def __init__(self, fn, counter: list):
        self.fn = fn
        self.counter = counter
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.counter[0] += 1
        reply = self.fn(prompt, self.counter[0])
        if isinstance(reply, tuple) and reply[0] == 'sleep':
            await asyncio.sleep(reply[1])
            reply = GOOD
        if isinstance(reply, tuple) and reply[0] == 'exit':
            sys.stdout.flush()
            os._exit(reply[1])
        if isinstance(reply, dict):
            yield reply
            return
        yield {'type': 'final', 'content': reply, 'tokens_in': 1, 'tokens_out': 1}


class SeedEngine:
    """Ba lượt trước bế tắc: chữ cố định, không có model."""

    def __init__(self):
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return True

    async def query(self, prompt):
        self.queries += 1
        yield {'type': 'final', 'content': FROZEN['seed_output'], 'tokens_in': 0, 'tokens_out': 0}


# ---- Tiến trình con: một giai đoạn của một kịch bản ----


def _real_token_check():
    """Kiểm đăng nhập gói thuê bao gốc (claude auth status, không gọi model) và hạn token (chỉ đọc expiresAt)."""
    import claude_token_gate
    from claude_cli import tim_binary

    workdir = Path(os.environ['NAOTA_STATE_DIR']) / 'resonance_cwd'
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [tim_binary('claude'), 'auth', 'status', '--json'],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=60,
        )
        status = json.loads(proc.stdout or '{}')
    except Exception as exc:  # noqa: BLE001
        return False, f'không chạy được auth status: {type(exc).__name__}'
    fine, why = G.check_auth_status(status)
    if not fine:
        return False, why
    expires = claude_token_gate.han_token()
    left = round(expires - time.time()) if expires else None
    return (left is not None and left >= TOKEN_MIN_S), f'token còn {left} giây'


def child(scenario: str, phase: int, base: Path, mode: str) -> dict:
    import main
    import resonance as R
    import resonance_store as RS

    state_file = base / 'child-state.json'
    saved = json.loads(state_file.read_text(encoding='utf-8')) if state_file.exists() else {}
    clock = [float(saved.get('clock') or time.time())]

    def save_state(**fields):
        saved.update(fields, clock=clock[0])
        write_json(state_file, saved)

    brain = main._brain_key('brain')
    P = RS.Principal('agent', 'naota', brain)
    owner = RS.Principal('owner', 'owner', brain)
    store = main._resonance_store()
    sessions = main.get_store()
    calls_dir = base / 'calls'

    def token_check():
        """Chạy trước MỖI lượt thật. Không loại được hết race làm mới token giữa chừng, chỉ giảm rủi ro."""
        if mode == 'real':
            return _real_token_check()
        if scenario == 'token_low':
            return False, 'còn 100 giây (giả lập)'
        return True, ''

    limit = 3 if scenario == 'gate_limit_mid' else REAL_LIMIT
    gate = RealCallGate(
        base / 'real-calls.json',
        limit,
        token_check=token_check,
        closed='phase2_closed' if phase != 1 else '',
        durable=lambda: store_gated_calls(store, P, saved.get('goal_id')),
    )
    counter = [0]

    def gated_factory(system_prompt, tag):
        if mode == 'real':
            inner, info = main._resonance_engine(system_prompt, tag)
            if inner is None:
                return None, info
        else:
            inner = DryEngine(scripted(scenario), counter)
            info = {'provider': 'dry-as-real', 'model': 'dry', 'text_only': True}
        wrapped = GatedEngine(inner, gate, calls_dir, f'{tag}', R.OUTPUT_MAX_CHARS)
        return wrapped, {**info, 'pilot_gate': True}

    seed = SeedEngine()

    def seed_factory(system_prompt, tag):
        return seed, {'provider': 'fake-seed', 'model': 'fake-seed', 'text_only': True}

    timeout_case = scenario == 'timeout'

    def deps(factory):
        return R.GoalDeps(
            engine_factory=factory,
            budget=R.CallBudget(0),
            clock=lambda: clock[0],
            store=store,
            principal=P,
            brain_root=brain,
            evidence=main._RESONANCE_EVIDENCE,
            notify=None,
            max_wall_s=1 if timeout_case else REAL_WALL_S,
            wall_grace_s=0.5 if timeout_case else 30.0,
        )

    def tick(factory):
        asyncio.run(R.tick(store, clock[0], lambda b: deps(factory), limit=5))
        asyncio.run(R.drain_outbox(store, main._resonance_notify, already=main._resonance_reported))

    def earliest_due(goal_id):
        return min((wake['due_at'] for wake in store.wakes(P, goal_id)), default=None)

    def advance(goal_id):
        due = earliest_due(goal_id)
        if due is None:
            return False
        clock[0] = max(clock[0], due)
        save_state()
        return True

    result = {'scenario': scenario, 'phase': phase, 'mode': mode}
    if phase == 1:
        agents_dir = Path(brain) / 'agents'
        agents_dir.mkdir(parents=True, exist_ok=True)
        write_text(agents_dir / f'{SLUG}.md', FROZEN['agent_md'])
        agent = store.agent_set_enabled(owner, SLUG, True)
        sid = sessions.create_session(
            brain=brain, engine='test', model='test', channel=f'agent:{SLUG}'
        )
        first_msg = sessions.append_message(sid, 'user', FROZEN['user_1'])
        proposal = {
            'understanding': FROZEN['understanding_1'],
            'criteria': FROZEN['criteria'],
            'relevant_quote': FROZEN['user_1'][:80],
            'stage': 'delivery',
            'mode': 'achieve',
            'horizon': {'kind': 'review', 'at_iso': '2027-02-20T09:00:00+07:00'},
        }
        context = {
            'principal': P,
            'brain_root': brain,
            'session_id': sid,
            'message_id': first_msg,
            'user_text': FROZEN['user_1'],
            'constraints': [],
            'budget_calls': FROZEN['budget_calls'],
            'proposal': proposal,
            'agent_key': agent['agent_key'],
            'agent_version': agent['config_version'],
        }
        no_engine = R.GoalDeps(
            engine_factory=lambda s, t: (None, {'blocked': 'không gọi'}),
            budget=R.CallBudget(0),
            store=store,
        )
        goal = asyncio.run(R.form_goal(R.message_ref(sid, first_msg), context, no_engine))
        restated = dict(store.get_revision(P, goal.id, 1), understanding=FROZEN['understanding_2'])
        second_msg = sessions.append_message(sid, 'user', FROZEN['user_2'])
        intent_id = store.add_intent(P, sid, second_msg, FROZEN['user_2'], [], relation='replace')[
            'id'
        ]
        store.revise(P, goal.id, 1, restated, 'người dùng nói lại', intent_id=intent_id)
        save_state(goal_id=goal.id, session_id=sid)
        # Gieo bế tắc bằng engine giả.
        for _ in range(30):
            lessons = store.method_lessons(P, goal.id)
            decided = bool(lessons) and lessons[-1]['status'] != 'proposed'
            if decided or not advance(goal.id):
                break
            tick(seed_factory)
        goal = store.get(P, goal.id)
        lessons = store.method_lessons(P, goal.id)
        pre = {
            'seed_queries': seed.queries,
            'calls_used': goal.calls_used,
            'status': goal.status,
            'lesson': [(x['status'], x['status_reason']) for x in lessons],
            'pending': sorted(r['code'] for r in store.reasons(P, goal.id)),
            'full_cycle': list(R._full_cycle(goal, 2)),
            'experiments': len(store.experiments(P, goal.id)),
            'real_calls': len(gate.calls()),
        }
        result['pre'] = pre
        save_state(pre=pre)
        ready = bool(
            seed.queries == 3
            and goal.calls_used == 3
            and lessons
            and lessons[-1]['status'] == 'trial_pending'
            and 'method_trial' in pre['pending']
            and pre['full_cycle'][0]
        )
        pre['ready'] = ready
        if ready or scenario == 'store_ceiling':
            if scenario == 'storage_error':
                store.finish_experiment = _fails_first_call(store.finish_experiment)
            for _ in range(40):
                if gate.halted() or len(gate.calls()) >= limit or _settled(store, P, goal.id):
                    break
                if not advance(goal.id):
                    break
                tick(gated_factory)
        if scenario == 'win':
            result['sixth'] = _probe_sixth_call(gate, counter, gated_factory)
    else:
        goal = store.get(P, saved['goal_id'])
        result['before'] = snapshot(store, P, goal.id, gate)
        for _round in range(2):
            main._RESONANCE_STORE = None
            store = main._resonance_store()
            end = clock[0] + 2 * DAY
            for _ in range(200):
                due = earliest_due(goal.id)
                if due is None or due > end:
                    break
                clock[0] = max(clock[0], due)
                tick(gated_factory)
            clock[0] = max(clock[0], end)
            save_state()
        result['refusals_phase2'] = len(gate.refusals)
    result['inner_calls'] = counter[0]
    result['after'] = snapshot(store, P, saved['goal_id'], gate)
    return result


def _fails_first_call(original):
    fired = []

    def wrapper(*args, **kwargs):
        if not fired:
            fired.append(1)
            raise OSError('lỗi lưu trữ giả lập khi chốt phép thử')
        return original(*args, **kwargs)

    return wrapper


def _probe_sixth_call(gate, counter, gated_factory) -> dict:
    """Lời gọi thứ sáu đi qua đúng đường bọc: phải bị từ chối, không tới engine, sổ giữ nguyên."""
    ledger_before = len(gate.calls())
    inner_before = counter[0]
    engine, _ = gated_factory('probe', 'probe')

    async def collect():
        return [event async for event in engine.query('probe')]

    events = asyncio.run(collect())
    return {
        'available': engine.is_available(),
        'events': events,
        'ledger_before': ledger_before,
        'ledger_after': len(gate.calls()),
        'inner_before': inner_before,
        'inner_after': counter[0],
    }


def store_gated_calls(store, P, gid) -> int:
    """Bằng chứng bền trong kho: số lượt qua cổng có thể đã gọi engine (biên nhận mang engine qua cổng, không phải lỗi
    dừng TRƯỚC lời gọi). Đây là cận dưới: lượt chết giữa chừng có thể chưa kịp có biên nhận."""
    if not gid:
        return 0
    stopped_before_call = (
        'engine_unavailable',
        'engine_blocked',
        'engine_build',
        'interrupted',
        'not_run',
    )
    count = 0
    for action in store.actions(P, gid):
        receipt = action.get('receipt') or {}
        through_gate = (receipt.get('engine') or {}).get('pilot_gate')
        if through_gate and receipt.get('error_code', '') not in stopped_before_call:
            count += 1
    return count


def _settled(store, P, gid) -> bool:
    lessons = store.method_lessons(P, gid)
    if not lessons or lessons[-1]['status'] in ('trial_pending', 'trialing'):
        return False
    if any(e['status'] == 'running' for e in store.experiments(P, gid)):
        return False
    return not any(h['status'] == 'held' for h in store.holds(P, gid))


def _action_row(action) -> dict:
    receipt = action.get('receipt') or {}
    return {
        'kind': action['kind'],
        'revision': action['revision'],
        'status': action['status'],
        'provider': (receipt.get('engine') or {}).get('provider'),
        'error': receipt.get('error_code', ''),
    }


def _result_row(row) -> dict:
    picked = {key: row.get(key) for key in ('case_id', 'split')}
    picked['baseline'] = (row.get('baseline') or {}).get('verdict')
    picked['candidate'] = (row.get('candidate') or {}).get('verdict')
    return picked


def _experiment_row(exp) -> dict:
    payload = exp.get('payload') or {}
    return {
        'status': exp['status'],
        'verdict': exp['verdict'],
        'reason': exp['reason'],
        'applied': bool(exp['applied']),
        'calls_reserved': exp['calls_reserved'],
        'stop_detail': payload.get('stop_detail'),
        'cases_meta': payload.get('cases_meta'),
        'results': [_result_row(row) for row in payload.get('results') or []],
    }


def snapshot(store, P, gid, gate) -> dict:
    goal = store.get(P, gid)
    experiments = [_experiment_row(e) for e in store.experiments(P, gid)]
    ledger_keys = ('n', 'label', 'status', 'detail', 'output_sha256', 'output_chars')
    return {
        'goal': {
            'status': goal.status,
            'calls_used': goal.calls_used,
            'explore_used': goal.explore_used,
            'revision': goal.revision,
            'method_ref': goal.method_ref,
            'run_state': (store.run_state(P, gid) or {}).get('block_reason'),
        },
        'lessons': [(x['status'], x['status_reason']) for x in store.method_lessons(P, gid)],
        'holds': [h['status'] for h in store.holds(P, gid)],
        'experiments': experiments,
        'actions': [_action_row(a) for a in store.actions(P, gid)],
        'pending': sorted(r['code'] for r in store.reasons(P, gid)),
        'real_calls': [{key: call.get(key) for key in ledger_keys} for call in gate.calls()],
        'ledger_error': gate.error(),
        'store_gated_calls': store_gated_calls(store, P, gid),
        'gate_halted': gate.halted(),
        'branch': branch(
            experiments, gate.halted(), store.holds(P, gid), store.method_lessons(P, gid)
        ),
    }


def branch(exps, halted, holds, lessons) -> str:
    """Nhãn nhánh giữ đúng nguyên nhân: lỗi kỹ thuật không bao giờ biến thành "cách làm thua"."""
    if halted:
        return f'technical_failed ({halted})'
    if not exps:
        latest = lessons[-1] if lessons else {}
        return f"no_trial ({latest.get('status')}/{latest.get('status_reason')})"
    first = exps[0]
    label = f"{first['verdict']}/{first['reason']}"
    if first['verdict'] == 'eligible':
        label += f", followup hold {(holds[-1] if holds else {}).get('status')}"
    return label


# ---- Tiến trình cha ----


def run_child(scenario: str, phase: int, base: Path, mode: str, env_extra=None) -> tuple:
    env = dict(G.clean_env(dict(os.environ)) if mode == 'real' else os.environ)
    env.update(
        NAOTA_STATE_DIR=str(base / 'state'),
        BRAINS_DIR=str(base / 'brains'),
        NAOTA_RESONANCE_TICK_PAUSED='1',
        PYTHONIOENCODING='utf-8',
        NAOTA_RESONANCE_CALL_CEILING=str(STORE_CEILING),
        NAOTA_RESONANCE_A3_PILOT=mode,
    )
    env.pop('NAOTA_PORT', None)
    env.update(env_extra or {})
    proc = subprocess.run(
        [sys.executable, str(HERE), '--child', scenario, str(phase), str(base), mode],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=3600,
    )
    tag = 'CHILD_RESULT '
    payload = None
    for line in (proc.stdout or '').splitlines():
        if line.startswith(tag):
            payload = json.loads(line[len(tag) :])
    write_text(
        base / f'phase{phase}.log', (proc.stdout or '') + '\n--- stderr ---\n' + (proc.stderr or '')
    )
    return proc.returncode, payload


def prepare(base: Path, model: dict, limit=None) -> None:
    """Dựng thư mục tạm. `limit` khác None nghĩa là bắt đầu MỘT lần chạy mới: tạo sổ lượt thật rỗng, một lần duy nhất."""
    (base / 'state').mkdir(parents=True, exist_ok=True)
    (base / 'brains' / 'Brain Default' / 'Inbox').mkdir(parents=True, exist_ok=True)
    write_json(base / 'state' / 'settings.json', {'model': model})
    if limit is not None:
        RealCallGate.create(base / 'real-calls.json', limit, run_id=base.name)


_fails = []


def check(name, cond, info=None):
    note = '' if cond or info is None else f'  ({info})'
    print(('ok   ' if cond else 'FAIL ') + name + note, flush=True)
    if not cond:
        _fails.append(name)


def frozen_hashes() -> dict:
    import resonance as R

    hashes = {
        key: _sha(FROZEN[key])
        for key in ('user_1', 'user_2', 'criteria', 'agent_md', 'seed_output')
    }
    hashes['baseline_addendum'] = _sha(R.METHODS[FROZEN['baseline']]['addendum'])
    hashes['candidate_addendum'] = _sha(R.METHODS[FROZEN['candidate']]['addendum'])
    hashes['runner'] = _sha(HERE.read_bytes())
    return hashes


# Kỳ vọng dry cho từng nhánh: (lượt thật, calls_used cuối, lượt giữ, bài học, phán quyết phép thử, cổng đóng)
EXPECT = {
    'win': (5, 8, 'used', 'active', ('eligible', 'improved'), False),
    'no_improvement': (4, 7, 'released', 'rejected', ('rejected', 'no_improvement'), False),
    'regression': (4, 7, 'released', 'rejected', ('rejected', 'regression'), False),
    'unknown': (4, 7, 'released', 'unknown', ('inconclusive', 'unknown'), True),
    'err_first': (1, 4, 'released', 'unknown', ('inconclusive', 'unknown'), True),
    'err_last_trial': (4, 7, 'released', 'unknown', ('inconclusive', 'unknown'), True),
    'err_followup': (5, 8, 'used', 'active', ('eligible', 'improved'), True),
    'timeout': (1, 4, 'released', 'unknown', ('inconclusive', 'unknown'), True),
    'token_low': (0, 3, 'released', 'unknown', ('inconclusive', 'unknown'), True),
    'gate_limit_mid': (3, 6, 'released', 'unknown', ('inconclusive', 'unknown'), False),
    'crash': (2, 5, 'released', 'unknown', ('inconclusive', 'interrupted'), True),
    'storage_error': (4, 7, 'released', 'unknown', ('inconclusive', 'interrupted'), False),
}
RESULT_FIELDS = ('real', 'calls_used', 'hold', 'lesson', 'trial', 'halted')


def judge(scenario, p1, p2) -> dict:
    after = (p2 or {}).get('after') or {}
    first_exp = (after.get('experiments') or [{}])[0]
    got = {
        'real': len(after.get('real_calls') or []),
        'calls_used': (after.get('goal') or {}).get('calls_used'),
        'hold': last_of(after.get('holds'), None),
        'lesson': last_of(after.get('lessons'), [None])[0],
        'trial': tuple(first_exp.get(key) for key in ('verdict', 'reason')),
        'halted': bool(after.get('gate_halted')),
    }
    return {'expect': EXPECT.get(scenario), 'got': got}


def _phase_reports(p2) -> tuple:
    return (p2 or {}).get('before') or {}, (p2 or {}).get('after') or {}


def check_dry_scenario(name, rc1, p1, rc2, p2) -> None:
    pre = (p1 or {}).get('pre') or {}
    if name == 'crash':
        check(
            'crash: tiến trình chết đúng lúc đang ở lời gọi thật thứ 2 (mã 17)',
            rc1 == 17 and p1 is None,
            rc1,
        )
    else:
        check(
            f'{name}: tiền điều kiện trước lượt thật (3 lượt giả, calls 3, trial_pending, method_trial, đủ '
            f'ngân sách cho trọn vòng, 0 lượt thật)',
            rc1 == 0 and pre.get('ready') and pre.get('real_calls') == 0,
            pre,
        )
    before, after = _phase_reports(p2)
    if name == 'store_ceiling':
        check(
            'store_ceiling: trần kho 7 (thiếu 1 so với 3 + 4 + 1) thì không mở phép thử, không lượt thật nào',
            rc2 == 0
            and not after.get('experiments')
            and not after.get('real_calls')
            and last_of(after.get('lessons'), [None])[0] == 'skipped',
            after.get('lessons'),
        )
        return
    verdict = judge(name, p1, p2)
    n, used, hold, lesson, trial, halted = verdict['expect']
    gate_word = 'đóng' if halted else 'mở'
    check(
        f'{name}: {n} lượt thật, calls_used {used}, lượt giữ {hold}, bài học {lesson}, phép thử '
        f'{trial[0]}/{trial[1]}, cổng {gate_word}',
        rc2 == 0 and verdict['got'] == dict(zip(RESULT_FIELDS, verdict['expect'])),
        verdict['got'],
    )
    stable_keys = ('goal', 'lessons', 'holds', 'real_calls')
    unchanged = {k: after.get(k) for k in stable_keys} == {k: before.get(k) for k in stable_keys}
    if name in ('crash', 'storage_error'):
        check(
            f'{name}: tiến trình mới đối soát xong, không còn phép thử running, không còn lượt giữ held',
            all(e['status'] != 'running' for e in after.get('experiments') or [])
            and 'held' not in after.get('holds', []),
            after.get('experiments'),
        )
    else:
        check(
            f'{name}: khởi động lại và đối soát hai lượt thì trạng thái không đổi',
            unchanged,
            {'before': before.get('goal'), 'after': after.get('goal')},
        )
    inner = (p2 or {}).get('inner_calls')
    check(
        f'{name}: giai đoạn 2 không gọi engine nào (cổng đóng hẳn)',
        inner == 0 and len(after.get('real_calls') or []) == len(before.get('real_calls') or []),
        inner,
    )
    seeded = [x for x in after.get('actions') or [] if x.get('provider') == 'fake-seed']
    check(f'{name}: ba lượt giả đều ghi rõ provider fake-seed', len(seeded) == 3, len(seeded))
    if name == 'win':
        sixth = (p1 or {}).get('sixth') or {}
        check(
            'win: lời gọi thứ sáu bị cổng từ chối trước khi tới engine, sổ vẫn là 5',
            sixth.get('available') is False
            and sixth.get('ledger_before') == sixth.get('ledger_after') == 5
            and sixth.get('inner_before') == sixth.get('inner_after'),
            sixth,
        )


def main_dry() -> None:
    root = temp_root('rsa3p-dry-')
    print(f'Dry, thư mục {root}', flush=True)
    started = time.time()
    report = {'mode': 'dry', 'frozen': frozen_hashes(), 'scenarios': {}}
    dry_model = {'auxiliary': {'provider': 'dry-as-real', 'model': 'dry'}}
    only = [name for name in os.environ.get('NAOTA_RESONANCE_A3_ONLY', '').split(',') if name]
    for name in list(EXPECT) + ['store_ceiling']:
        if only and name not in only:
            continue
        base = root / name
        prepare(base, dry_model, limit=3 if name == 'gate_limit_mid' else REAL_LIMIT)
        extra = {'NAOTA_RESONANCE_CALL_CEILING': '7'} if name == 'store_ceiling' else None
        rc1, p1 = run_child(name, 1, base, 'dry', extra)
        rc2, p2 = run_child(name, 2, base, 'dry', extra)
        report['scenarios'][name] = {'rc': [rc1, rc2], 'phase1': p1, 'phase2': p2}
        check_dry_scenario(name, rc1, p1, rc2, p2)
    if not only:
        report['selftests'] = selftests(root, report)
    report['seconds'] = round(time.time() - started)
    report_path = root / 'dry-report.json'
    write_json(report_path, report, indent=1, default=str)
    copy_to = os.environ.get('NAOTA_RESONANCE_A3_OUT', '')
    if copy_to:
        Path(copy_to).mkdir(parents=True, exist_ok=True)
        shutil.copy(report_path, Path(copy_to) / 'dry-report.json')
    print(f"\nDry xong trong {report['seconds']} giây, 0 lượt model thật. Báo cáo: {report_path}")


CONTENT = ('win', 'no_improvement', 'regression')


@contextlib.contextmanager
def patched_environment(keys):
    kept = {key: os.environ.get(key) for key in keys}
    real_run = subprocess.run
    try:
        yield
    finally:
        subprocess.run = real_run
        for key, value in kept.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _FakeGitResult:
    def __init__(self, argv):
        self.stdout = 'selftest' if 'rev-parse' in argv else ''
        self.returncode = 0


def _selftest_finalize(scenarios, out) -> None:
    # P2-1: mọi kịch bản đều qua finalize; ba nhánh nội dung tới duyệt nội dung, còn lại là technical_failed.
    for name, data in scenarios.items():
        if name == 'store_ceiling':
            continue
        fin = finalize(
            data['rc'][0],
            data['phase1'],
            data['rc'][1],
            data['phase2'],
            limit=3 if name == 'gate_limit_mid' else REAL_LIMIT,
        )
        want = 'pending_content_review' if name in CONTENT else 'technical_failed'
        out[f'finalize:{name}'] = fin
        check(
            f"tổng kết {name}: {want} (nhánh {fin['branch']})",
            fin['conclusion'] == want,
            fin['problems'],
        )


def _selftest_main_real(root, scenarios, out) -> None:
    # P2-1 qua đúng main_real: run và auth giả trả ảnh chụp dry; kiểm report.json và việc FAIL có được ghi hay không.
    settings = root / 'selftest-settings.json'
    write_text(settings, json.dumps({'model': {'auxiliary': APPROVED['aux']}}))
    win = scenarios['win']
    tampered = json.loads(json.dumps(win))
    for side in ('after', 'before'):
        tampered['phase2'][side]['real_calls'] = tampered['phase2'][side]['real_calls'][:4]
    cases = {
        'no_improvement': (scenarios['no_improvement'], True, 'pending_content_review'),
        'err_first': (scenarios['err_first'], True, 'technical_failed'),
        'token_low': (scenarios['token_low'], True, 'technical_failed'),
        'crash': (scenarios['crash'], True, 'technical_failed'),
        'win_sai_so_luot': (tampered, True, 'technical_failed'),
        'giai_doan_2_thoat_1': (
            {'rc': [0, 1], 'phase1': win['phase1'], 'phase2': win['phase2']},
            True,
            'technical_failed',
        ),
        'thieu_bao_cao_2': (
            {'rc': [0, 0], 'phase1': win['phase1'], 'phase2': {'inner_calls': 0}},
            True,
            'technical_failed',
        ),
        'cong_xac_thuc_hong': (win, False, 'technical_failed'),
    }
    with patched_environment(('NAOTA_RESONANCE_PILOT_SETTINGS', 'NAOTA_RESONANCE_A3_OUT')):
        subprocess.run = lambda argv, **kw: _FakeGitResult(argv)
        for name, (data, auth_ok, want) in cases.items():
            case_dir = root / 'selftest-real' / name
            os.environ['NAOTA_RESONANCE_PILOT_SETTINGS'] = str(settings)
            os.environ['NAOTA_RESONANCE_A3_OUT'] = str(case_dir)
            fails_before = len(_fails)
            phases_run = []

            def fake_run(scn, ph, base, mode, _data=data):
                phases_run.append(ph)
                return _data['rc'][ph - 1], _data[f'phase{ph}']

            # Đầu ra của main_real (ca âm có dòng FAIL cố ý) ghi vào file riêng của ca, không lẫn vào log dry.
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                rep = main_real(
                    run=fake_run, auth=lambda *a, _ok=auth_ok: {'ok': _ok, 'why': 'giả lập'}
                )
            write_text(case_dir / 'stdout.txt', captured.getvalue())
            recorded = _fails[fails_before:]
            del _fails[fails_before:]
            disk = json.loads((case_dir / 'report.json').read_text(encoding='utf-8'))
            expected_phases = [1, 2] if auth_ok else []
            matched = (
                disk['conclusion'] == rep['conclusion'] == want
                and bool(recorded) == (want != 'pending_content_review')
                and phases_run == expected_phases
            )
            out[f'main_real:{name}'] = {
                'conclusion': disk['conclusion'],
                'branch': disk.get('branch'),
                'fail_recorded': bool(recorded),
                'children': phases_run,
            }
            fail_word = 'không' if want == 'pending_content_review' else 'có'
            check(
                f'main_real {name}: {want}, {fail_word} FAIL (exit khác 0), report.json khớp',
                matched,
                out[f'main_real:{name}'],
            )


def _ledger_payload(run_id, limit=5, calls=None, halted=''):
    return json.dumps(
        {
            'run_id': run_id,
            'limit': limit,
            'calls': [] if calls is None else calls,
            'halted': halted,
        }
    )


def _selftest_ledger(root) -> None:
    # P2-2: sổ lượt thật.
    folder = root / 'selftest-gate'
    folder.mkdir(parents=True, exist_ok=True)

    def ledger_file(name):
        return folder / f'{name}.json'

    def fresh(name, limit=REAL_LIMIT):
        return RealCallGate.create(ledger_file(name), limit, run_id=name)

    def fill(gate, count, status='ok'):
        for _ in range(count):
            gate.settle(gate.reserve('t', 't'), status)

    control = fresh('control')
    check('sổ: tạo mới có chủ đích thì được gọi', control.allow()[0] is True)
    fill(control, 5)
    check('sổ: đủ 5 lượt thì lượt thứ sáu bị từ chối (limit)', control.allow() == (False, 'limit'))
    try:
        RealCallGate.create(ledger_file('control'), REAL_LIMIT, run_id='lai')
        recreated = True
    except FileExistsError:
        recreated = False
    check('sổ: tạo lại trên một sổ đã có thì bị từ chối (không đặt về 0)', not recreated)
    missing = ledger_file('chua-co')
    check(
        'sổ: chưa có sổ nào thì không tự tạo ngầm',
        RealCallGate(missing, REAL_LIMIT).allow()[0] is False and not missing.exists(),
    )

    def current_bytes(path):
        return path.read_bytes() if path.is_file() else None

    def corrupt(name, damage, want_err):
        fill(fresh(name), 5)
        path = ledger_file(name)
        damage(path)
        raw = current_bytes(path)
        reopened = RealCallGate(path, REAL_LIMIT)
        allowed = reopened.allow()
        try:
            reopened.reserve('x', 'x')
            reserved = True
        except RuntimeError:
            reserved = False
        reopened.halt('thu')
        reopened.settle(1, 'ok')
        untouched = current_bytes(path) == raw
        logged = folder.joinpath(f'{name}.json.errors.log').exists()
        check(
            f'sổ: {name} thì cổng đóng ({allowed[1]}), không giữ chỗ, không ghi đè file, có nhật ký lỗi',
            allowed[0] is False
            and want_err in str(allowed[1])
            and not reserved
            and untouched
            and logged,
            {'allow': allowed, 'reserved': reserved, 'same': untouched, 'logged': logged},
        )

    def replace_with(text):
        return lambda path: path.write_text(text, encoding='utf-8')

    def turn_into_folder(path):
        path.unlink()
        path.mkdir()

    corrupt('json_hong', replace_with('{"calls":'), 'ledger_corrupt_json')
    corrupt('cau_truc_rong', replace_with('{}'), 'ledger_run_id_mismatch')
    corrupt(
        'calls_sai_kieu',
        replace_with(_ledger_payload('calls_sai_kieu', calls='x')),
        'ledger_bad_shape',
    )
    corrupt(
        'so_thu_tu_sai',
        replace_with(_ledger_payload('so_thu_tu_sai', calls=[{'n': 2, 'status': 'ok'}])),
        'ledger_bad_call_1',
    )
    corrupt(
        'trang_thai_la',
        replace_with(_ledger_payload('trang_thai_la', calls=[{'n': 1, 'status': 'xong'}])),
        'ledger_bad_call_1',
    )
    corrupt('doi_tran', replace_with(_ledger_payload('doi_tran', limit=9)), 'ledger_limit_mismatch')
    corrupt('loi_doc', turn_into_folder, 'ledger_unreadable')
    corrupt('mat_file_sau_khi_bat_dau', lambda path: path.unlink(), 'ledger_missing_after_start')
    fill(fresh('sau_kho'), 1)
    behind = RealCallGate(ledger_file('sau_kho'), REAL_LIMIT, durable=lambda: 2)
    check(
        'sổ: ghi ít lượt hơn bằng chứng trong kho (1 < 2) thì cổng đóng',
        behind.allow()[0] is False and 'ledger_behind_store' in behind.allow()[1],
        behind.allow(),
    )
    fresh('reserved').reserve('t', 't')
    check(
        'sổ: mở lại sau một dòng reserved vẫn bị chặn',
        RealCallGate(ledger_file('reserved'), REAL_LIMIT).allow()
        == (False, 'halted: reserved_without_outcome'),
    )


def selftests(root: Path, report: dict) -> dict:
    """Ca âm của review `ffcbc940`, chạy qua ĐÚNG mã thật: lớp RealCallGate và thân `main_real` + `finalize` với ảnh
    chụp dry của chính lần chạy này. Không có tiến trình con, không có model."""
    out = {}
    scenarios = report['scenarios']
    _selftest_finalize(scenarios, out)
    _selftest_main_real(root, scenarios, out)
    _selftest_ledger(root)
    return out


def _python_in_repo(code: str, env: dict, timeout: int):
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def resolve_engines(state: Path, env0: dict) -> dict:
    code = (
        "import json, sys; sys.path.insert(0, 'server'); import aux_engine, config; "
        "m = (config.read_settings().get('model') or {}); "
        "print(json.dumps({'main': aux_engine.main_spec(), 'aux': aux_engine.read_spec(), "
        "'claude_model': m.get('claude_model')}))"
    )
    proc = _python_in_repo(code, {**env0, 'NAOTA_STATE_DIR': str(state)}, 120)
    try:
        return json.loads((proc.stdout or '').strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return {}


APPROVED = {'aux': {'provider': 'anthropic-cli', 'model': 'sonnet'}}


def auth_gate(base: Path, env0: dict) -> dict:
    """Cổng của pilot A1 (không gọi model): engine việc nền khớp cấu hình đã duyệt, đúng binary claude, đăng nhập gói
    thuê bao gốc ở thư mục làm việc của việc nền, settings không có apiKeyHelper hay env chọn khoá, không có nguồn quản
    trị."""
    state = base / 'state'
    brain = base / 'brains' / 'Brain Default'
    workdir = state / 'resonance_cwd'
    workdir.mkdir(parents=True, exist_ok=True)
    out = {'ok': False, 'why': '', 'approved': APPROVED}
    engines = resolve_engines(state, env0)
    out['engines'] = engines
    fine, why = G.check_engines(engines, APPROVED)
    if not fine:
        out['why'] = 'engine sẽ chạy khác cấu hình đã duyệt: ' + why
        return out
    finder = (
        "import sys; sys.path.insert(0, 'server'); "
        "from claude_cli import tim_binary; print(tim_binary('claude') or '')"
    )
    found = (_python_in_repo(finder, env0, 60).stdout or '').strip()
    cli = found.splitlines()[-1] if found else ''
    if not cli:
        out['why'] = 'không tìm thấy binary claude'
        return out

    def run_cli(*args):
        return subprocess.run(
            [cli, *args], cwd=str(workdir), env=env0, capture_output=True, text=True, timeout=60
        )

    out['cli_version'] = (run_cli('--version').stdout or '').strip()[:60]
    status = json.loads(run_cli('auth', 'status', '--json').stdout or '{}')
    out['auth'] = G.auth_metadata(status)
    fine, why = G.check_auth_status(status)
    if not fine:
        out['why'] = why
        return out
    config_dir = Path(status.get('configDirectory') or (Path.home() / '.claude'))
    paths = G.settings_paths(config_dir, brain) + G.settings_paths(config_dir, workdir)[2:4]
    out['settings'] = G.scan_settings(paths)
    out['managed_sources'] = G.managed_sources(config_dir)
    out['not_assessed'] = G.ancillary_sources(paths)
    if out['settings']['risky']:
        out['why'] = 'nguồn settings có apiKeyHelper hay env chọn nhà cung cấp/khoá'
    elif out['managed_sources']:
        out['why'] = 'có nguồn settings do quản trị đặt'
    else:
        out['ok'] = True
    return out


def main_preflight() -> None:
    """Chỉ chạy cổng xác thực trên settings thật (bốn trường chọn engine), không dựng mục tiêu, không gọi model."""
    src = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
    if not src or not Path(src).is_file():
        print('FAIL preflight: cần NAOTA_RESONANCE_PILOT_SETTINGS')
        sys.exit(1)
    model = picked_model(src)
    base = temp_root('rsa3p-pre-')
    prepare(base, model)
    gate = auth_gate(base, G.clean_env(dict(os.environ)))
    print('PREFLIGHT ' + json.dumps({'model': model, **gate}, ensure_ascii=False, default=str))
    check('cổng xác thực trên settings thật (không gọi model)', gate['ok'], gate.get('why'))


SNAP_KEYS = (
    'goal',
    'lessons',
    'holds',
    'experiments',
    'actions',
    'real_calls',
    'ledger_error',
    'gate_halted',
    'branch',
)
CONTENT_TARGETS = (
    ('eligible/', (5, 8, 'used', 'active')),
    ('rejected/', (4, 7, 'released', 'rejected')),
)


def finalize(rc1, p1, rc2, p2, limit: int = REAL_LIMIT) -> dict:
    """Hợp đồng tổng kết DUY NHẤT của lần chạy thật (review `ffcbc940`, P2-1). Chỉ ra `pending_content_review` khi:
    tiền điều kiện có thật, hai tiến trình thoát 0 với báo cáo đủ cấu trúc, cổng không đóng vì lỗi, sổ hợp lệ, giai
    đoạn 2 không gọi engine, không còn phép thử hay lượt giữ dở, và số lượt khớp đúng nhánh nội dung (eligible: 5
    lượt, calls 8, lượt giữ used, bài học active; rejected: 4 lượt, calls 7, released, rejected). Mọi trường hợp khác
    là `technical_failed`, nhánh gốc vẫn giữ nguyên trong báo cáo."""
    problems = []
    if rc1 != 0:
        problems.append(f'giai đoạn 1 thoát mã {rc1}')
    pre = p1.get('pre') if isinstance(p1, dict) else None
    if not isinstance(pre, dict):
        problems.append('giai đoạn 1 không có báo cáo tiền điều kiện')
    elif pre.get('ready') is not True or pre.get('real_calls') != 0:
        problems.append(f'tiền điều kiện chưa đạt: {pre}')
    if rc2 != 0:
        problems.append(f'giai đoạn 2 thoát mã {rc2}')
    after = p2.get('after') if isinstance(p2, dict) else None
    before = p2.get('before') if isinstance(p2, dict) else None
    complete = (
        isinstance(after, dict) and isinstance(before, dict) and all(k in after for k in SNAP_KEYS)
    )
    if not complete:
        problems.append('giai đoạn 2 thiếu báo cáo hay báo cáo sai cấu trúc')
        return {
            'conclusion': 'technical_failed',
            'branch': after.get('branch') if isinstance(after, dict) else None,
            'problems': problems,
        }
    label = str(after.get('branch') or '')
    real = len(after.get('real_calls') or [])
    goal = after.get('goal') or {}
    if after.get('ledger_error'):
        problems.append(f"sổ lượt thật không hợp lệ: {after['ledger_error']}")
    if after.get('gate_halted'):
        problems.append(f"cổng đóng: {after['gate_halted']}")
    if p2.get('inner_calls') != 0 or real != len(before.get('real_calls') or []):
        problems.append('giai đoạn 2 đã gọi engine')
    if real > limit:
        problems.append(f'{real} lượt thật vượt trần {limit}')
    seeded = [x for x in after.get('actions') or [] if x.get('provider') == 'fake-seed']
    if len(seeded) != 3:
        problems.append('không đúng ba lượt fake-seed')
    unfinished = any(e.get('status') == 'running' for e in after.get('experiments') or [])
    if unfinished or 'held' in (after.get('holds') or []):
        problems.append('còn phép thử running hay lượt giữ held')
    observed = (
        real,
        goal.get('calls_used'),
        last_of(after.get('holds'), None),
        last_of(after.get('lessons'), [None])[0],
    )
    want = next((target for prefix, target in CONTENT_TARGETS if label.startswith(prefix)), None)
    if want is None:
        problems.append(f"nhánh không phải kết quả nội dung: {label or 'trống'}")
    elif observed != want:
        problems.append(f'số lượt không khớp nhánh {label}: {observed} khác {want}')
    return {
        'conclusion': 'technical_failed' if problems else 'pending_content_review',
        'branch': label,
        'problems': problems,
    }


def _git_out(*args) -> str:
    return subprocess.run(
        ['git', '-C', str(ROOT), *args], capture_output=True, text=True
    ).stdout.strip()


def _copy_artifacts(base: Path, target: Path) -> None:
    if (base / 'calls').exists():
        shutil.copytree(base / 'calls', target / 'calls', dirs_exist_ok=True)
    for name in (
        'real-calls.json',
        'real-calls.json.started',
        'real-calls.json.errors.log',
        'phase1.log',
        'phase2.log',
    ):
        if (base / name).exists():
            shutil.copy(base / name, target / name)


def main_real(run=None, auth=None) -> dict:
    """Lần chạy thật. `run`, `auth` để mặc định (tra tên toàn cục lúc gọi); test truyền bản giả để chạy ĐÚNG thân hàm
    này với ảnh chụp dry. Kết luận lấy từ `finalize`; lỗi kỹ thuật thì ghi FAIL để tiến trình thoát khác 0."""
    run = run or globals()['run_child']
    auth = auth or globals()['auth_gate']
    src = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
    out_dir = os.environ.get('NAOTA_RESONANCE_A3_OUT', '')
    if not (src and Path(src).is_file() and out_dir):
        print(
            'FAIL pilot: cần NAOTA_RESONANCE_PILOT_SETTINGS (settings.json thật) và NAOTA_RESONANCE_A3_OUT'
        )
        sys.exit(1)
    model = picked_model(src)
    base = temp_root('rsa3p-real-')
    prepare(base, model, limit=REAL_LIMIT)
    env0 = G.clean_env(dict(os.environ))
    commit = _git_out('rev-parse', 'HEAD')
    dirty = _git_out('status', '--porcelain', '--', 'server', 'system', 'tests')
    rep = {
        'mode': 'real',
        'commit': commit,
        'tree_dirty': bool(dirty),
        'frozen': frozen_hashes(),
        'base': str(base),
        'limit_real_calls': REAL_LIMIT,
        'store_ceiling': STORE_CEILING,
    }
    gate = auth(base, env0)
    rep['auth_gate'] = gate
    auth_ok = bool(gate.get('ok'))
    check('cây mã server/system/tests sạch ở commit đang chạy', not dirty, dirty[:200])
    check('cổng xác thực (không gọi model)', auth_ok, gate.get('why'))
    if auth_ok and not dirty:
        rc1, p1 = run('real', 1, base, 'real')
        rc2, p2 = run('real', 2, base, 'real')
        rep.update(rc=[rc1, rc2], phase1=p1, phase2=p2)
        fin = finalize(rc1, p1, rc2, p2)
    else:
        fin = {
            'conclusion': 'technical_failed',
            'branch': None,
            'problems': ['kiểm trước lần chạy không đạt'],
        }
    rep['branch'] = fin['branch']
    rep['conclusion'] = fin['conclusion']
    rep['problems'] = fin['problems']
    check(
        f"tổng kết: {fin['conclusion']} (nhánh {fin['branch']})",
        fin['conclusion'] == 'pending_content_review',
        fin['problems'],
    )
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    _copy_artifacts(base, target)
    write_json(target / 'report.json', rep, indent=1, default=str)
    print(f"\nKết luận: {rep['conclusion']}. Báo cáo: {target / 'report.json'}")
    return rep


if CHILD:
    at = sys.argv.index('--child')
    child_args = sys.argv[at + 1 : at + 5]
    outcome = child(child_args[0], int(child_args[1]), Path(child_args[2]), child_args[3])
    print('CHILD_RESULT ' + json.dumps(outcome, ensure_ascii=False, default=str), flush=True)
    sys.exit(0)

{'dry': main_dry, 'preflight': main_preflight}.get(MODE, main_real)()
if _fails:
    print(f'\n{len(_fails)} FAIL:', _fails)
    sys.exit(1)
print('\nOK')
