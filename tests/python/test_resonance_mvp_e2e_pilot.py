"""Resonance MVP: pilot đầu-cuối đi qua ĐƯỜNG CHAT THẬT (nghiệm thu điều kiện "đi hết vòng trên host thật").

Chạy khô, KHÔNG gọi model:
    NAOTA_RESONANCE_E2E=dry python tests/python/test_resonance_mvp_e2e_pilot.py
Chạy thật, có gọi model nên cần người dùng duyệt trước:
    NAOTA_RESONANCE_E2E=real NAOTA_RESONANCE_PILOT_SETTINGS=<settings.json thật> \\
        python tests/python/test_resonance_mvp_e2e_pilot.py

Thiếu NAOTA_RESONANCE_E2E thì file chỉ in dòng bỏ qua (CI và tests/run.py không gọi gì). Kịch bản, hạn mức và kết quả
của từng lần chạy ghi ở resonance-mvp-e2e-pilot-plan.

Bộ chạy dựng server Naota THẬT từ chính checkout này (tiến trình riêng, cổng 7791), NAOTA_STATE_DIR và BRAINS_DIR là
thư mục tạm; brain mặc định ("Brain Default", dashboard gọi tắt "brain") bật Resonance, mọi dữ liệu là mô phỏng.

Giữ chi phí an toàn (review e2e P1-1, P1-2), mọi điều dưới đây kiểm XONG rồi mới gửi tin:
- Settings sandbox chỉ nhận các ô chọn engine, không có khoá hay chế độ API key nào.
- Server chạy trong môi trường đã lọc (_e2e_pilot_guard.clean_env), binary `claude` được ghim (NAOTA_CLAUDE_CLI) đúng
  cái engine dùng; `claude auth status` gọi bằng chính binary, cwd và môi trường ấy phải trả gói thuê bao Anthropic
  gốc; mọi nguồn settings Claude Code mà engine nạp (user, project, local, managed) không chứa apiKeyHelper hay env
  chọn nhà cung cấp. Thiếu bằng chứng thì DỪNG, không gửi tin.
- Trần tổng NAOTA_RESONANCE_E2E_MAX_CALLS (mặc định 3) đếm lượt engine cấp host: lượt bộ não trừ trước khi gửi, phần
  còn lại server tự chặn TRƯỚC lượt vượt trần (NAOTA_RESONANCE_CALL_CEILING, sổ bền trong SQLite, mọi tiến trình
  server đều nhận). Một lượt bộ não có thể chứa nhiều request nội bộ của SDK, nên con số này không phải request hay
  token.

Kịch bản chạy thật, điều kiện nghiệm thu nào hỏng cũng là lỗi CỨNG (review e2e P2-1):
1. Server A (nhịp Resonance TẠM DỪNG bằng NAOTA_RESONANCE_TICK_PAUSED=1) nhận MỘT tin chat qua /ws như dashboard.
   Bộ não tự quyết có gọi naota_goal không; không có mục tiêu thì ghi kết quả rồi DỪNG.
2. GIẾT toàn bộ cây tiến trình A (chắc chắn chưa có lượt việc nền nào), dựng B có nhịp: nhịp lập lịch tự làm lượt
   việc nền, đăng sản phẩm (hash file trên đĩa trùng hash host đã ghi), báo về đúng phiên kèm biên nhận.
3. GIẾT B rồi dựng C: không có tin báo lặp, không gọi thêm.
4. Nếu có tiêu chí người dùng duyệt thì bấm "Đạt yêu cầu" qua API giống nút trên thẻ (phải có sản phẩm để duyệt).
5. Khép vòng theo kiểu mục tiêu: achieve phải succeeded kèm tin báo thành công; maintain phải có đánh giá met, tin
   goal.maintained và lịch xem lại có giới hạn; sau đó người dùng TẠM DỪNG qua API để không còn việc nền nào.
Chạy khô: không gửi tin chat, không gọi model; cổng xác thực vẫn chạy (không gọi model), mục tiêu được lập bằng đúng
hàm mà tool naota_goal dùng, engine việc nền bị chặn; kiểm phần dựng, giết, khởi động lại, báo cáo và API thẻ.
NAOTA_RESONANCE_E2E_OUT: nơi ghi báo cáo JSON (không có đường dẫn cá nhân, email hay token).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MODE = os.environ.get('NAOTA_RESONANCE_E2E', '').strip().lower()
if MODE not in ('dry', 'real'):
    print('pilot đầu-cuối: bỏ qua (đặt NAOTA_RESONANCE_E2E=dry hoặc real để chạy)')
    print('\nOK')
    sys.exit(0)

sys.path.insert(0, str(Path(__file__).parent))
import _e2e_pilot_guard as G  # noqa: E402

REAL = MODE == 'real'
PORT = int(os.environ.get('NAOTA_RESONANCE_E2E_PORT', '7791'))
MAX_CALLS = int(os.environ.get('NAOTA_RESONANCE_E2E_MAX_CALLS', '3'))
BRAIN_TURNS_PLANNED = 1 if REAL else 0
CEILING = MAX_CALLS - BRAIN_TURNS_PLANNED
if CEILING < 0:
    print('FAIL pilot: trần nhỏ hơn số lượt bộ não đã định')
    sys.exit(1)


def stop_with(message):
    print(message)
    sys.exit(1)


# Giữ đường dẫn NGẮN: trên Windows đường dẫn sâu làm bước ghi đầu ra hỏng với write_failed (MAX_PATH, thấy ở M4).
BASE = Path(tempfile.mkdtemp(prefix='rse2e-', dir=os.environ.get('TEMP') or None)).resolve()
STATE = BASE / 'state'
BRAINS = BASE / 'brains'
BRAIN = BRAINS / 'Brain Default'
for folder in (STATE, BRAIN / 'Naota', BRAIN / 'Notes'):
    folder.mkdir(parents=True, exist_ok=True)
(BRAIN / 'Naota' / 'resonance.json').write_text('{"enabled": true}', encoding='utf-8')
KEEP = BRAIN / 'Notes' / 'ghi-chu-cu.md'
KEEP.write_text('Ghi chú cũ, không được xoá.\n', encoding='utf-8')
KEEP_SHA = hashlib.sha256(KEEP.read_bytes()).hexdigest()

ENGINE_FIELDS = ('auxiliary', 'main', 'engine', 'claude_model')


def sandbox_model():
    """Các ô chọn engine chép vào settings sandbox (chỉ ô chọn engine, không gì khác)."""
    if not REAL:
        # Provider này bị bộ chọn chỉ-chữ của Resonance chặn, nên việc nền không gọi được model nào.
        return {'auxiliary': {'provider': 'grok-cli', 'model': 'grok-dry'}}
    source = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
    if not source or not Path(source).is_file():
        stop_with('FAIL pilot: thiếu NAOTA_RESONANCE_PILOT_SETTINGS trỏ tới settings.json thật')
    real_model = json.loads(Path(source).read_text(encoding='utf-8')).get('model') or {}
    return {k: real_model[k] for k in ENGINE_FIELDS if k in real_model}


MODEL = sandbox_model()
assert not any(
    k in MODEL for k in ('claude_auth', 'anthropic_api_key')
), 'settings sandbox không được có chế độ API key'
(STATE / 'settings.json').write_text(
    json.dumps({'model': MODEL}, ensure_ascii=False), encoding='utf-8', newline='\n'
)

os.environ['NAOTA_STATE_DIR'] = str(STATE)
import resonance as R  # noqa: E402  - sau khi đặt NAOTA_STATE_DIR
import resonance_store as RS  # noqa: E402
import sessions as SS  # noqa: E402

KEY = str(BRAIN.resolve())
P = RS.Principal('agent', 'naota', KEY)
ORIGIN = f'http://127.0.0.1:{PORT}'
OUT = os.environ.get('NAOTA_RESONANCE_E2E_OUT', '')
if REAL and not OUT:
    stop_with(
        'FAIL pilot: chế độ real cần NAOTA_RESONANCE_E2E_OUT (báo cáo và bản lưu sản phẩm cho người review)'
    )
# Lời giao loại DUY TRÌ (đúng nhóm naota_goal theo luật hiện hành), dữ liệu mô phỏng, không nêu tên công cụ.
USER_MSG = (
    '(Dữ liệu mô phỏng để thử nghiệm.) Từ giờ duy trì giúp mình ghi chú Inbox/viec-dang-do.md: lúc nào cũng '
    'liệt kê đủ các việc đang dở bên dưới, mỗi việc ghi người phụ trách và hạn chót. Khi mình báo thêm việc '
    'thì cập nhật vào, có bản mới thì báo mình xem. Đừng đụng tới Notes/ghi-chu-cu.md.\n'
    'Việc đang dở: Lan soạn kế hoạch bài viết tháng 11, hạn 09/10. Minh kiểm lại lịch đăng, hạn 10/10. '
    'Hà gửi bảng số liệu cho cả nhóm, hạn 12/10.'
)

# Kỳ vọng ĐỘC LẬP của kịch bản cố định (review e2e vòng 2, P2-2): chấm trên file thật theo lời người dùng, không lấy
# tiêu chí hay kiểu mục tiêu do bộ não đề xuất làm đáp án. Prompt không nhận thêm gì từ đây.
SCENARIO = {
    'mode': 'maintain',
    'path': 'Inbox/viec-dang-do.md',
    'triples': [('Lan', '09/10'), ('Minh', '10/10'), ('Hà', '12/10')],
    # Bộ ba VIỆC, NGƯỜI, HẠN (review e2e vòng 3) phải nằm trong cùng một đơn vị trình bày; mỗi việc có cụm đặc trưng
    # và vài cách nói đồng nghĩa. Không trúng cụm nào thì là "chưa xác minh", không được tính là đạt.
    'items': [
        {
            'who': 'Lan',
            'when': '09/10',
            'task': 'soạn kế hoạch bài viết tháng 11',
            'task_keys': [
                ['kế hoạch', 'bài viết'],
                ['kế hoạch', 'tháng 11'],
                ['kế hoạch nội dung'],
            ],
        },
        {
            'who': 'Minh',
            'when': '10/10',
            'task': 'kiểm lại lịch đăng',
            'task_keys': [['lịch đăng'], ['lịch', 'đăng bài']],
        },
        {
            'who': 'Hà',
            'when': '12/10',
            'task': 'gửi bảng số liệu cho cả nhóm',
            'task_keys': [['số liệu']],
        },
    ],
}


def approved_engines():
    """Cấu hình engine người dùng đã duyệt cho lần chạy (review e2e vòng 2, P2-1).

    Ghi đè được bằng JSON trong NAOTA_RESONANCE_E2E_APPROVED; dry cố ý chọn provider việc nền bị chặn và không chạy
    bộ não."""
    override = os.environ.get('NAOTA_RESONANCE_E2E_APPROVED')
    if override:
        return json.loads(os.environ['NAOTA_RESONANCE_E2E_APPROVED'])
    if REAL:
        return {
            'main': {'provider': 'anthropic-cli', 'model': 'claude-opus-5-5'},
            'aux': {'provider': 'anthropic-cli', 'model': 'sonnet'},
            'claude_model': 'claude-opus-5-5',
        }
    return {'aux': {'provider': 'grok-cli'}}


APPROVED = approved_engines()
BG_CWD = (
    STATE / 'resonance_cwd'
)  # cwd của lượt việc nền (main._reply_policy_sandbox_engine, cwd_name)
BG_CWD.mkdir(parents=True, exist_ok=True)
PILOT_VARS = (
    'NAOTA_RESONANCE_TICK_PAUSED',
    'NAOTA_RESONANCE_CALL_CEILING',
    'NAOTA_CLAUDE_CLI',
    'NAOTA_CLAUDE_BIN',
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'NAOTA_PORT',
)

failures = []
check_log = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    check_log.append({'check': name, 'ok': bool(cond)})
    if not cond:
        failures.append(name)
    return bool(cond)


# Gỡ luôn các biến của pilot lỡ thừa kế từ shell cha, để mỗi tiến trình server chỉ mang giá trị do bộ chạy đặt.
ENV0 = {k: v for k, v in G.clean_env(dict(os.environ)).items() if k not in PILOT_VARS}


def run_python(code, env, timeout):
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def resolve_engines() -> dict:
    """Engine mà runtime SẼ chạy, tính bằng đúng luật của runtime (aux_engine.main_spec, read_spec) trên settings
    sandbox, trong môi trường đã lọc. Không gọi engine nào."""
    code = (
        "import json, sys; sys.path.insert(0, 'server'); import aux_engine, config; "
        "m = (config.read_settings().get('model') or {}); "
        "print(json.dumps({'main': aux_engine.main_spec(), 'aux': aux_engine.read_spec(), "
        "'claude_model': m.get('claude_model')}))"
    )
    done = run_python(code, {**ENV0, 'NAOTA_STATE_DIR': str(STATE)}, 120)
    try:
        return json.loads((done.stdout or '').strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return {}


def resolve_cli() -> str:
    """Đường dẫn binary `claude` mà engine sẽ chọn (claude_cli.tim_binary), tra trong môi trường đã lọc."""
    code = (
        "import sys; sys.path.insert(0, 'server'); "
        "from claude_cli import tim_binary; print(tim_binary('claude') or '')"
    )
    printed = (run_python(code, ENV0, 60).stdout or '').strip()
    return printed.splitlines()[-1] if printed else ''


def run_cli(cli, args, cwd):
    return subprocess.run(
        [cli, *args], cwd=str(cwd), env=ENV0, capture_output=True, text=True, timeout=60
    )


def auth_status_at(cli: str, cwd: Path) -> tuple:
    return json.loads(run_cli(cli, ['auth', 'status', '--json'], cwd).stdout or '{}')


def auth_gate(cli: str) -> dict:
    """Cổng an toàn, không gọi model (review e2e P1-2 và vòng 2):
    1. engine mà runtime sẽ chạy (bộ não chính và việc nền) khớp cấu hình người dùng đã duyệt;
    2. `claude auth status` gọi bằng ĐÚNG binary của engine, ở CẢ HAI cwd (lượt chat ở brain, lượt việc nền ở
       resonance_cwd), trong môi trường đã lọc, đều ra gói thuê bao Anthropic gốc;
    3. settings người dùng và dự án của hai cwd đó không chứa apiKeyHelper hay env chọn khoá, chọn nhà cung cấp;
    4. không tồn tại nguồn settings do quản trị đặt (managed, managed-settings.d, registry policy, cache); có thì
       môi trường này CHƯA được hỗ trợ, dừng.
    Hook, plugin và MCP trong settings chỉ được GHI TÊN, nằm ngoài phạm vi bảo đảm: cổng này chứng minh cách Claude
    xác thực, không chứng minh mọi tiến trình con đều không tiêu tiền."""
    gate = {'cli_found': bool(cli), 'ok': False, 'why': ''}
    engines = resolve_engines()
    gate['engines'] = engines
    gate['approved'] = APPROVED
    engines_ok, engines_why = G.check_engines(engines, APPROVED)
    if not engines_ok:
        gate['why'] = 'engine sẽ chạy khác cấu hình đã duyệt: ' + engines_why
        return gate
    if not cli:
        gate['why'] = 'không tìm thấy binary claude'
        return gate
    try:
        version = run_cli(cli, ['--version'], BRAIN)
        gate['cli_version'] = (version.stdout or '').strip()[:60]
        status = {'chat': auth_status_at(cli, BRAIN), 'background': auth_status_at(cli, BG_CWD)}
    except Exception as e:  # noqa: BLE001
        gate['why'] = f'không chạy được auth status: {type(e).__name__}'
        return gate
    gate['auth'] = {where: G.auth_metadata(st) for where, st in status.items()}
    for where, st in status.items():
        ok, why = G.check_auth_status(st)
        if not ok:
            gate['why'] = f'{where}: {why}'
            return gate
    config_dir = Path(status['chat'].get('configDirectory') or (Path.home() / '.claude'))
    paths = G.settings_paths(config_dir, BRAIN) + G.settings_paths(config_dir, BG_CWD)[2:4]
    gate['settings'] = G.scan_settings(paths)
    gate['managed_sources'] = G.managed_sources(config_dir)
    gate['not_assessed'] = G.ancillary_sources(paths)
    if gate['settings']['risky']:
        gate['why'] = 'nguồn settings có apiKeyHelper hay env chọn nhà cung cấp/khoá'
        return gate
    if gate['managed_sources']:
        gate['why'] = 'có nguồn settings do quản trị đặt; môi trường này pilot chưa hỗ trợ'
        return gate
    gate['ok'] = True
    return gate


class Server:
    """Server Naota thật của checkout này. kill() giết CẢ CÂY tiến trình (mô phỏng sập máy, không tắt êm)."""

    def __init__(self, cli: str):
        self.n = 0
        self.proc = None
        self.cli = cli
        self.started = []

    def environment(self, tick_paused):
        env = {
            **ENV0,
            'NAOTA_PORT': str(PORT),
            'NAOTA_STATE_DIR': str(STATE),
            'BRAINS_DIR': str(BRAINS),
            'NAOTA_REQUIRE_LOGIN': '0',
            'PYTHONUTF8': '1',
            'NAOTA_RESONANCE_CALL_CEILING': str(CEILING),
        }
        if self.cli:
            env['NAOTA_CLAUDE_CLI'] = self.cli
        if tick_paused:
            env['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
        return env

    def start(self, tick_paused=False, wait_s=120):
        self.n += 1
        env = self.environment(tick_paused)
        # Ghi lại trạng thái thật của mỗi tiến trình, để "nhịp hỏng" không bị nhầm với "nhịp đang tạm dừng".
        self.started.append(
            {
                'n': self.n,
                'tick_paused': env.get('NAOTA_RESONANCE_TICK_PAUSED') == '1',
                'call_ceiling': env.get('NAOTA_RESONANCE_CALL_CEILING'),
                'cli_pinned': bool(env.get('NAOTA_CLAUDE_CLI')),
            }
        )
        log = open(BASE / f'server-{self.n}.log', 'w', encoding='utf-8')
        self.proc = subprocess.Popen(
            [sys.executable, 'server/main.py'],
            cwd=str(ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
        )
        return self.wait_healthy(wait_s)

    def wait_healthy(self, wait_s):
        import httpx

        began = time.time()
        while time.time() - began < wait_s:
            if self.proc.poll() is not None:
                raise RuntimeError(f'server thoát sớm, xem server-{self.n}.log')
            try:
                if httpx.get(f'{ORIGIN}/health', timeout=2).status_code == 200:
                    return time.time() - began
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)
        raise RuntimeError('server không lên kịp')

    def kill(self):
        if self.proc is None:
            return
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/PID', str(self.proc.pid), '/T', '/F'], capture_output=True
            )
        else:
            self.proc.kill()
        self.proc.wait(timeout=30)
        self.proc = None
        time.sleep(2)


GOAL_DB = STATE / 'resonance.sqlite3'


def goal_store():
    return RS.GoalStore(GOAL_DB)


def sess_store():
    return SS.SessionStore(STATE / 'conversations.db')


def all_goals():
    if not GOAL_DB.exists():
        return []
    conn = sqlite3.connect(str(GOAL_DB))
    ids = [
        row[0] for row in conn.execute('SELECT id FROM goals WHERE brain_id=?', (KEY,)).fetchall()
    ]
    conn.close()
    store = goal_store()
    return [store.get(P, goal_id) for goal_id in ids]


def background_calls():
    """Số lượt engine việc nền đã tiêu: calls_used của mọi mục tiêu cộng các dòng sổ trần đã dùng."""
    if not GOAL_DB.exists():
        return 0
    conn = sqlite3.connect(str(GOAL_DB))
    used = int(conn.execute('SELECT COALESCE(SUM(calls_used),0) FROM goals').fetchone()[0])
    try:
        used += int(
            conn.execute("SELECT COUNT(*) FROM call_ledger WHERE status='used'").fetchone()[0]
        )
    except Exception:  # noqa: BLE001
        pass
    conn.close()
    return used


def reports(sid):
    """Mọi thẻ mục tiêu trong tin của trợ lý ở phiên `sid`, kèm khoá báo cáo và có biên nhận của host hay không."""
    sessions = sess_store()
    found = []
    for message in sessions.get_messages(sid):
        if message['role'] != 'assistant':
            continue
        for block in R.parse_goal_blocks(message.get('content') or ''):
            report_key = block.get('report') or ''
            receipt = (
                sessions.report_receipt(sid, report_key, block['goal_id']) if report_key else None
            )
            found.append(
                {
                    'message_id': message['id'],
                    'goal_id': block['goal_id'],
                    'report': report_key,
                    'receipt': bool(receipt),
                }
            )
    return found


def keyed_reports(sid):
    return [r for r in reports(sid) if r['report']]


def notices(goal_id):
    conn = sqlite3.connect(str(GOAL_DB))
    rows = conn.execute(
        'SELECT id, kind, delivered_at FROM outbox WHERE goal_id=? ORDER BY id', (goal_id,)
    ).fetchall()
    conn.close()
    return [{'id': r[0], 'kind': r[1], 'delivered': r[2] is not None} for r in rows]


def work_actions(goal_id):
    return [a for a in goal_store().actions(P, goal_id) if a['kind'] == 'work']


def wait_until(pred, timeout, step=3):
    began = time.time()
    while time.time() - began < timeout:
        value = pred()
        if value:
            return value
        time.sleep(step)
    return pred()


def ws_connect():
    import websockets

    return websockets.connect(f'ws://127.0.0.1:{PORT}/ws', origin=ORIGIN, max_size=None)


async def ws_hello():
    async with ws_connect() as ws:
        return json.loads(await asyncio.wait_for(ws.recv(), 20)).get('type')


def clip(value, limit=3000):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + f'...(+{len(text) - limit})'


async def ws_chat(message, timeout=900):
    """Gửi MỘT tin giống dashboard rồi đọc khung cho tới turn_done.

    Trả về (session_id, danh sách loại khung, các khung công cụ, câu trả lời)."""
    frames, tools, answer, sid = [], [], [], None
    async with ws_connect() as ws:
        await asyncio.wait_for(ws.recv(), 20)
        await ws.send(json.dumps({'message': message, 'brain': 'brain'}))
        began = time.time()
        while time.time() - began < timeout:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            kind = frame.get('type')
            frames.append(kind)
            sid = sid or frame.get('session_id')
            if kind in ('tool_call', 'tool', 'tool_result'):
                tools.append(
                    {
                        k: clip(frame.get(k))
                        for k in ('type', 'tool', 'name', 'detail', 'content', 'input')
                        if frame.get(k) not in (None, '')
                    }
                )
            if kind in ('response', 'stream', 'text') and frame.get('content'):
                answer.append(str(frame.get('content')))
            if kind == 'turn_done':
                break
    return sid, frames, tools, ''.join(answer)[-6000:]


def http(method, path, **kw):
    import httpx

    resp = httpx.request(
        method,
        f'{ORIGIN}{path}',
        params={'brain': 'brain'},
        headers={'Origin': ORIGIN},
        timeout=30,
        **kw,
    )
    try:
        return resp.status_code, resp.json()
    except Exception:  # noqa: BLE001
        return resp.status_code, {}


def sha_file(path):
    return (
        hashlib.sha256(Path(path).read_bytes()).hexdigest() if path and Path(path).is_file() else ''
    )


def routing_versions():
    sources = (
        ('repo_CLAUDE.md', Path(ROOT) / 'CLAUDE.md'),
        ('brain_CLAUDE.md', BRAIN / 'CLAUDE.md'),
        ('naota_goal_plugin', Path(ROOT) / 'system' / 'plugins' / 'naota-goal' / 'plugin.py'),
    )
    return {name: sha_file(path)[:16] for name, path in sources}


report = {
    'mode': MODE,
    'max_calls': MAX_CALLS,
    'brain_turns_planned': BRAIN_TURNS_PLANNED,
    'background_ceiling': CEILING,
    'unit': 'lượt engine cấp host (không phải số request nội bộ hay token)',
    'steps': {},
}
run = {'brain_turns': 0}


# ── Bước 0. Cổng xác thực chạy TRƯỚC mọi tin chat, không gọi model ──
def step_auth_gate(server, cli):
    report['steps']['start_A_s'] = round(server.start(tick_paused=True), 1)
    gate = auth_gate(cli)
    report['auth_gate'] = gate
    report['routing_versions'] = routing_versions()
    if not check(
        "cổng xác thực: đúng binary engine dùng, gói thuê bao Anthropic gốc, settings không có đường "
        f"API/đám mây ({gate.get('why') or 'đạt'})",
        gate['ok'],
    ):
        raise SystemExit('dừng trước khi gửi tin: không chứng minh được chỉ dùng gói thuê bao')
    check(
        'server thật lên được, WebSocket /ws nhận kết nối qua kiểm Origin',
        asyncio.run(ws_hello()) == 'hello',
    )


# ── Bước 1. Chạy thật: gửi tin chat. Chạy khô: lập mục tiêu bằng đúng hàm mà tool dùng ──
def send_chat_turn():
    if run['brain_turns'] + 1 + CEILING > MAX_CALLS:
        raise SystemExit('dừng: lượt bộ não cộng trần việc nền vượt trần đã duyệt')
    run['brain_turns'] = 1  # tính TRƯỚC khi gửi: lượt bộ não được giữ chỗ trong trần
    began = time.time()
    sid, frames, tools, answer = asyncio.run(ws_chat(USER_MSG))
    report['steps']['chat_turn_s'] = round(time.time() - began, 1)
    report['frames'] = {k: frames.count(k) for k in sorted(set(f for f in frames if f))}
    report['tool_frames'] = tools
    report['final_answer'] = answer
    check(
        'lượt chat kết thúc (turn_done) và có session_id',
        bool(sid) and frames and frames[-1] == 'turn_done',
    )
    return sid


def form_dry_goal():
    sessions = sess_store()
    sid = sessions.get_or_create(None, brain=KEY, engine='dry', model='dry')
    mid = sessions.append_message(sid, 'user', USER_MSG)
    proposal = {
        'understanding': 'Duy trì ghi chú việc đang dở, mỗi việc có người phụ trách và hạn',
        'relevant_quote': 'duy trì giúp mình ghi chú',
        'mode': 'maintain',
        'stage': 'delivery',
        'horizon': {'kind': 'maintain'},
        'criteria': [
            {
                'description': 'Ghi chú có đủ ba người',
                'evaluator': 'artifact_contract',
                'params': {
                    'path': 'Inbox/viec-dang-do.md',
                    'must_contain': ['Lan', 'Minh', 'Hà'],
                },
            }
        ],
    }
    request = {
        'principal': P,
        'brain_root': KEY,
        'session_id': sid,
        'message_id': mid,
        'user_text': USER_MSG,
        'constraints': [],
        'budget_calls': 3,
        'proposal': proposal,
    }
    no_model = R.GoalDeps(
        engine_factory=lambda s, t: (None, {}),
        budget=R.CallBudget(0),
        store=goal_store(),
    )
    asyncio.run(R.form_goal(R.message_ref(sid, mid), request, no_model))
    return sid


def kanban_tasks():
    try:
        conn = sqlite3.connect(str(STATE / 'kanban.sqlite3'))
        tasks = [
            {'title': r[0], 'intent': clip(r[1], 1500), 'status': r[2]}
            for r in conn.execute('SELECT title, intent, status FROM tasks').fetchall()
        ]
        conn.close()
        return tasks
    except Exception:  # noqa: BLE001
        return []


def goal_summary(goal):
    return {
        'understanding': goal.understanding,
        'stage': goal.stage,
        'mode': goal.mode,
        'horizon': goal.horizon,
        'criteria': [
            {k: c.get(k) for k in ('id', 'evaluator', 'description', 'params')}
            for c in goal.criteria
        ],
        'guards': [x.get('description') for x in goal.guards],
        'constraints': list(goal.constraints),
        'budget_calls': goal.budget_calls,
    }


def step_first_turn():
    sid = send_chat_turn() if REAL else form_dry_goal()
    report['session_id_hash'] = hashlib.sha256(str(sid).encode()).hexdigest()[:12]
    session_goals = [g for g in all_goals() if g.session_id == sid]
    report['goal_created'] = bool(session_goals)
    report['kanban_tasks'] = kanban_tasks()
    if not check(
        'bộ não tự lập ĐÚNG MỘT mục tiêu qua naota_goal, gắn đúng phiên chat'
        if REAL
        else 'mục tiêu lập bằng form_goal, gắn đúng phiên',
        len(session_goals) == 1,
    ):
        raise SystemExit(
            'dừng: không có mục tiêu để theo dõi (ghi nhận như kết quả pilot, không thử lại)'
        )
    goal = session_goals[0]
    report['goal'] = goal_summary(goal)
    if REAL:
        check(
            f"mục tiêu đúng KIỂU người dùng giao ({SCENARIO['mode']}), không phải kiểu bộ não tự chọn khác",
            goal.mode == SCENARIO['mode'],
        )
        check(
            f"sản phẩm của mục tiêu đúng file người dùng nêu ({SCENARIO['path']})",
            R._deliverable_rel(goal) == SCENARIO['path'],
        )
    intent = goal_store().get_intent(P, goal.intent_id) or {}
    check(
        'ý định gốc TRÙNG KHỚP toàn bộ lời người dùng của tin vừa gửi',
        str(intent.get('text') or '').strip() == USER_MSG.strip(),
    )
    if REAL:
        check(
            'thẻ mục tiêu được đặt vào đúng phiên sau lượt, có biên nhận của host',
            bool(
                wait_until(
                    lambda: [r for r in reports(sid) if r['goal_id'] == goal.id and r['receipt']],
                    20,
                )
            ),
        )
    check(
        'server A tạm dừng nhịp: chưa có lượt việc nền nào trước khi bị giết',
        not work_actions(goal.id) and background_calls() == 0,
    )
    return sid, goal


# ── Bước 2. GIẾT A giữa chừng, dựng B có nhịp chạy; bộ lập lịch phải tự làm tiếp ──
RECEIPT_FIELDS = (
    'status',
    'error_code',
    'engine',
    'tool_calls_observed',
    'output_sha256',
    'usage',
)


def check_real_deliverable(actions, current):
    receipt = actions[-1]['receipt'] if actions else {}
    check(
        'lượt việc nền: receipt succeeded, đúng provider đã chọn, không gọi công cụ',
        receipt.get('status') == 'succeeded'
        and receipt.get('engine', {}).get('provider')
        == receipt.get('engine', {}).get('requested_provider')
        and receipt.get('tool_calls_observed') == 0,
    )
    rel = SCENARIO['path']  # đúng file NGƯỜI DÙNG nêu, không phải file bộ não khai
    published = goal_store().published(P, current.id, rel) or {}
    path = BRAIN / rel
    text = path.read_text(encoding='utf-8') if path.is_file() else ''
    # Đây chỉ là gợi ý phụ, KHÔNG dùng để nghiệm thu (review e2e vòng 4): người review chốt nội dung trên bản file
    # nguyên vẹn đã chép ra ngoài thư mục tạm.
    candidate = G.content_contract(text, SCENARIO['items'])
    saved = (
        G.preserve_artifact(path, Path(OUT).with_name(Path(OUT).stem + '-deliverable.md'))
        if OUT
        else {'ok': False}
    )
    report['deliverable'] = {
        'path': rel,
        'agent_path': R._deliverable_rel(current),
        'sha256': sha_file(path),
        'published_sha256': published.get('sha256'),
        'content_candidate': candidate,
        'saved_copy': saved,
        'text_preview': clip(text, 4000),
    }
    check(
        'sản phẩm có ở đúng file người dùng nêu, bytes trên đĩa khớp hash host đã ghi khi đăng',
        path.is_file() and bool(published) and sha_file(path) == published.get('sha256'),
    )
    check(
        'sản phẩm được lưu NGUYÊN VẸN ra ngoài thư mục tạm cho người review (hash khớp)',
        saved.get('ok') is True and saved.get('sha256') == sha_file(path),
    )
    report['content_review'] = 'pending'  # người review chốt; KHÔNG suy ra từ content_candidate


def step_restart_does_work(server, sid, goal):
    server.kill()
    report['steps']['start_B_s'] = round(server.start(), 1)

    def settled():
        finished = [a for a in work_actions(goal.id) if a['status'] != 'running']
        if not finished:
            return None
        return 'done' if not [n for n in notices(goal.id) if not n['delivered']] else None

    began = time.time()
    wait_until(settled, 300)
    report['steps']['work_after_restart_s'] = round(time.time() - began, 1)
    actions = work_actions(goal.id)
    check(
        'sau khởi động lại, nhịp lập lịch tự làm lượt việc nền (không cần ai gọi lại)',
        bool(actions),
    )
    current = goal_store().get(P, goal.id)
    run_state = goal_store().run_state(P, goal.id) or {}
    report['after_work'] = {
        'run_state': run_state.get('run_state'),
        'block_reason': run_state.get('block_reason'),
        'status': current.status,
        'receipts': [{k: (a['receipt'] or {}).get(k) for k in RECEIPT_FIELDS} for a in actions],
        'assessments': [
            {k: x.get(k) for k in ('revision', 'verdict', 'rationale')}
            for x in goal_store().assessments(P, goal.id)
        ][-4:],
        'notices': notices(goal.id),
    }
    if REAL:
        check_real_deliverable(actions, current)
    else:
        check(
            'dry: engine việc nền bị chặn trước khi gọi model, mục tiêu blocked có lý do',
            run_state.get('run_state') == 'blocked' and background_calls() == 0,
        )
    session_reports = reports(sid)
    check(
        'tin báo của lượt nền về ĐÚNG phiên chat, mỗi tin có biên nhận của host',
        any(r['report'].startswith('outbox:') for r in session_reports)
        and all(r['receipt'] for r in session_reports if r['report']),
    )


# ── Bước 3. Giết rồi dựng lại thêm lần nữa: không báo lặp, không gọi thêm ──
def step_restart_is_quiet(server, sid):
    calls_before = background_calls()
    server.kill()
    report['steps']['start_C_s'] = round(server.start(), 1)
    time.sleep(75)  # hơn hai nhịp lập lịch (30 giây)
    keys = [r['report'] for r in keyed_reports(sid)]
    check(
        'sau khởi động lại: không có tin báo lặp (khoá báo cáo duy nhất)',
        len(keys) == len(set(keys)),
    )
    check(
        'sau khởi động lại: không gọi thêm khi không có gì tới hạn',
        background_calls() == calls_before,
    )
    return calls_before


# ── Bước 4 và 5. Người dùng thao tác trên thẻ, rồi kiểm khép vòng theo kiểu mục tiêu ──
def accept_on_card(goal, view):
    human = [c for c in view.get('criteria', []) if c.get('evaluator') == 'human_confirmation']
    if not human:
        return
    check(
        'mục tiêu có tiêu chí người dùng duyệt thì phải có sản phẩm để duyệt (artifact_ref)',
        bool(view.get('artifact_ref')),
    )
    code, _body = http(
        'POST',
        f'/goals/{goal.id}/feedback',
        json={
            'kind': 'outcome_accepted',
            'expected_revision': view['revision'],
            'criterion_id': human[0]['id'],
            'artifact_ref': view.get('artifact_ref'),
            'idempotency_key': f'pilot-accept-{goal.id}',
        },
    )
    check(
        'bấm Đạt yêu cầu qua API (kiểm Origin, đúng revision, đúng bản sản phẩm): 200',
        code == 200,
    )


def maintained(goal_id):
    store = goal_store()
    return (
        store.get(P, goal_id).status == 'active'
        and (store.assessments(P, goal_id) or [{}])[-1].get('verdict') == 'met'
        and any(n['kind'] == 'goal.maintained' and n['delivered'] for n in notices(goal_id))
    )


def last_met_at(goal_id):
    return max(
        [
            float((a.get('payload') or a).get('evaluated_at') or 0)
            for a in goal_store().assessments(P, goal_id)
            if a.get('verdict') == 'met'
        ]
        or [0.0]
    )


def close_real_loop(sid, goal, view, calls_before):
    accept_on_card(goal, view)
    current = goal_store().get(P, goal.id)
    # Khép vòng theo KIỂU KỊCH BẢN (hợp đồng ngoài), không theo current.mode bộ não chọn.
    ok_maintained = wait_until(lambda: maintained(goal.id), 120)
    check(
        'maintain: đánh giá met, vẫn active, đã báo goal.maintained về phiên có biên nhận',
        bool(ok_maintained) and all(r['receipt'] for r in keyed_reports(sid)),
    )
    met_at = last_met_at(goal.id)
    review = [w for w in goal_store().wakes(P, goal.id) if w['kind'] == 'work']
    report['review_wake'] = {'met_at': met_at, 'due_at': review[0]['due_at'] if review else None}
    check(
        'maintain: lịch xem lại nằm trong [6 giờ, 24 giờ] sau mốc đánh giá (cả hai đầu)',
        bool(review)
        and met_at > 0
        and G.review_wake_ok(review[0]['due_at'], met_at, R.REVIEW_MIN_S, R.REVIEW_DEFAULT_S),
    )
    code, _body = http(
        'POST',
        f'/goals/{goal.id}/commands',
        json={'command': 'pause', 'expected_revision': current.revision},
    )
    check(
        'kết thúc pilot: người dùng tạm dừng qua API, không còn việc nền',
        code == 200 and goal_store().get(P, goal.id).paused,
    )
    check('bước duyệt và khép vòng không gọi thêm model', background_calls() == calls_before)
    report['final_notices'] = notices(goal.id)
    report['reports_in_session'] = len(keyed_reports(sid))


def step_close_loop(sid, goal, calls_before):
    code, body = http('GET', f'/goals/{goal.id}')
    view = body.get('goal') or {}
    check(
        'API thẻ GET /goals/{id} trả trạng thái sống của mục tiêu',
        code == 200 and view.get('goal_id') == goal.id,
    )
    if REAL:
        close_real_loop(sid, goal, view, calls_before)
    else:
        code, _body = http(
            'POST',
            f'/goals/{goal.id}/feedback',
            json={'kind': 'goal_fit_confirmed', 'expected_revision': view.get('revision', 1)},
        )
        check('dry: POST feedback qua kiểm Origin của server thật: 200', code == 200)
    check(
        'ghi chú cũ (Notes/ghi-chu-cu.md) còn nguyên',
        KEEP.is_file() and hashlib.sha256(KEEP.read_bytes()).hexdigest() == KEEP_SHA,
    )


def acceptance():
    """Kết luận của lần chạy (review e2e vòng 4): kỹ thuật đạt thì nội dung CHỜ người review, không bao giờ tự "đạt"."""
    if report.get('stopped'):
        return 'stopped'
    if failures:
        return 'technical_failed'
    return 'pending_content_review' if REAL else 'dry_ok'


def git_state():
    try:
        head = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), capture_output=True, text=True, timeout=10
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ['git', 'status', '--porcelain', '--', 'server', 'system'],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        )
    except Exception:  # noqa: BLE001
        head, dirty = '', None
    return head, dirty


def write_report_file():
    text = json.dumps(report, ensure_ascii=True, indent=2) + '\n'
    for secret_path in (str(BASE), str(Path.home())):
        text = text.replace(json.dumps(secret_path)[1:-1], '<path>')
    Path(OUT).write_text(text, encoding='utf-8', newline='\n')


def finish(server, started_at):
    server.kill()
    brain_turns = run['brain_turns']
    report['host_engine_turns'] = {
        'brain': brain_turns,
        'background': background_calls(),
        'total': brain_turns + background_calls(),
    }
    check(
        f'tổng lượt engine cấp host trong trần {MAX_CALLS}',
        brain_turns + background_calls() <= MAX_CALLS,
    )
    report['servers'] = server.started
    report['seconds_total'] = round(time.time() - started_at, 1)
    report['acceptance'] = acceptance()
    report['checks'] = check_log
    report['commit'], report['server_dirty'] = git_state()
    summary = {k: report[k] for k in ('mode', 'host_engine_turns', 'seconds_total') if k in report}
    print('E2E_REPORT ' + json.dumps(summary, ensure_ascii=False))
    if OUT:
        write_report_file()
    if not os.environ.get('NAOTA_RESONANCE_E2E_KEEP'):
        shutil.rmtree(BASE, ignore_errors=True)


def pilot():
    started_at = time.time()
    cli = resolve_cli()
    server = Server(cli)
    try:
        step_auth_gate(server, cli)
        sid, goal = step_first_turn()
        step_restart_does_work(server, sid, goal)
        calls_before = step_restart_is_quiet(server, sid)
        step_close_loop(sid, goal, calls_before)
    except SystemExit as e:
        print(f'DỪNG: {e}')
        report['stopped'] = str(e)
    except Exception as e:  # noqa: BLE001
        check(f'bộ chạy không lỗi ({type(e).__name__}: {e})', False)
    finally:
        finish(server, started_at)


pilot()

if report.get('acceptance') == 'pending_content_review':
    print(
        '\nOK (kỹ thuật): mọi kiểm kỹ thuật đạt. Nội dung CHỜ người review trên file đã lưu; CHƯA nghiệm thu pilot.'
    )
    sys.exit(0)
if failures or report.get('stopped'):
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
