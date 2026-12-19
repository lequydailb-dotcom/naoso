"""Resonance MVP, pilot lần 3: một mục tiêu ACHIEVE được sửa theo góp ý, chạy qua ĐƯỜNG CHAT THẬT của sản phẩm.

    NAOTA_RESONANCE_E2E_ACHIEVE=dry  python tests/python/test_resonance_mvp_e2e_achieve.py   # không gọi model
    NAOTA_RESONANCE_E2E_ACHIEVE=real NAOTA_RESONANCE_PILOT_SETTINGS=<settings.json thật> \\
        NAOTA_RESONANCE_E2E_OUT=<báo cáo.json> python tests/python/test_resonance_mvp_e2e_achieve.py  # người dùng phải duyệt

Không đặt biến thì file tự bỏ qua, nên CI và tests/run.py không gọi gì cả. Kịch bản, hạn mức và hợp đồng nằm trong
resonance-mvp-e2e pilot-plan.md, mục "Đề xuất lần chạy 3". Bộ chạy maintain cũ (test_resonance_mvp_e2e_pilot.py) vẫn
giữ làm hồ sơ của hai lần chạy trước; phần hạ tầng (server thật, cổng xác thực) lấy theo đó, luật không đổi.

Hạn mức tính theo GIAI ĐOẠN (review đường công cụ, điểm 1), cộng lại tối đa 4 lượt engine cấp host:
- lượt chat ghi trong sổ TurnLedger, tối đa 2; giữ chỗ TRƯỚC mỗi lần gửi; hết giờ hay lỗi vẫn bị tính; không gửi lại;
- việc nền có trần CỘNG DỒN NAOTA_RESONANCE_CALL_CEILING: bằng 1 cho mọi server từ S0 tới hết lượt chat góp ý (S4),
  bằng 2 cho các server sau (S5, S6). Sổ không bao giờ xoá về 0. Lượt chat góp ý chạy trên server đang TẠM DỪNG nhịp,
  nên lịch làm lại chỉ được nhận khi server của giai đoạn 2 đã lên.

Các chặng (chế độ real):
S0 server A (nhịp dừng, trần 1): cổng xác thực, chưa gọi model.
S1 lượt chat 1, bộ não tự quyết. Nếu nó không lập mục tiêu, lập hai mục tiêu, hoặc giao việc Kanban: ghi nhận, lưu file
   đã ghi, rồi DỪNG.
S2 tắt A, dựng B (nhịp chạy, trần 1): làm bản đầu, đăng, báo về phiên, rồi chờ người dùng mà không gọi thêm.
S3 tắt B, dựng C (nhịp chạy, trần 1): trạng thái còn nguyên, không báo trùng, không gọi thêm. Tắt C, dựng D (nhịp dừng).
S4 lượt chat 2 (góp ý) trên D: phải nối vào CÙNG mục tiêu (revision tăng 1, ý định mới chính là lời góp ý). Không thì
   DỪNG.
S5 tắt D, dựng E (nhịp chạy, trần 2): đúng một lượt làm bản sửa, đăng, báo về phiên, chờ người dùng.
S6 bấm "Đạt yêu cầu" qua API cho TỪNG tiêu chí người dùng xác nhận của revision đang hiệu lực. Đây là thao tác MÔ PHỎNG
   chỉ để kiểm đường API, không có nghĩa là con người đã nghiệm thu nội dung.
Kết luận: phần kỹ thuật đạt thì kết quả là `pending_content_review`; người review đọc hai bản đã lưu nguyên vẹn (có
hash) rồi tự chốt.

A1 (Cộng hưởng theo từng trợ lý, review tích hợp): pilot chạy trong một PHIÊN TRỢ LÝ đã bật, không còn công tắc cấp
brain. Brain tạm có một trợ lý tạm (AGENT_SLUG) không chọn model riêng, nên chạy bằng bộ não chính đã duyệt. Chặng S0b
(không gọi model) kiểm ba cửa: chat thường bị chặn, trợ lý chưa bật bị chặn, và sau khi chủ dự án bật qua API thì phiên
trợ lý dùng được. Prompt của phiên trợ lý KHÁC prompt chat thường của pilot 5 (không có CLAUDE.md), nên không suy kết
quả pilot này ngược cho chat thường.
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

MODE = os.environ.get("NAOTA_RESONANCE_E2E_ACHIEVE", "").strip().lower()
if MODE not in ("dry", "real"):
    print("pilot achieve: bỏ qua (đặt NAOTA_RESONANCE_E2E_ACHIEVE=dry hoặc real để chạy)")
    print("\nOK")
    sys.exit(0)
REAL = MODE == "real"

sys.path.insert(0, str(Path(__file__).parent))
import _e2e_pilot_guard as G  # noqa: E402
import _e2e_achieve_harness as H  # noqa: E402

PORT = int(os.environ.get("NAOTA_RESONANCE_E2E_PORT", "7792"))
ORIGIN = f"http://127.0.0.1:{PORT}"
CHAT_LIMIT = 2 if REAL else 0
PHASE_CEILING = {1: 1, 2: 2}  # trần cộng dồn của việc nền ở từng giai đoạn
MAX_CALLS = CHAT_LIMIT + PHASE_CEILING[2]

SANDBOX = Path(tempfile.mkdtemp(prefix="rsach-", dir=os.environ.get("TEMP") or None)).resolve()
STATE = SANDBOX / "state"
BRAINS = SANDBOX / "brains"
BRAIN = BRAINS / "Brain Default"
for folder in (STATE, BRAIN / "Naota", BRAIN / "agents"):
    folder.mkdir(parents=True, exist_ok=True)

# A1: công tắc brain cũ không còn cấp quyền nên không bật. Trợ lý tạm có vai trung lập và không chọn model riêng.
AGENT_SLUG = "tro-ly-tai-lieu"
AGENT_FILE = BRAIN / "agents" / f"{AGENT_SLUG}.md"
AGENT_FILE.write_text(
    "---\nname: Trợ lý tài liệu\nrole: Soạn và sửa tài liệu hướng dẫn nội bộ\n---\n"
    "Bạn soạn và sửa tài liệu hướng dẫn nội bộ theo lời chủ dặn.\n",
    encoding="utf-8",
    newline="\n",
)

OUT = os.environ.get("NAOTA_RESONANCE_E2E_OUT", "")
if REAL and not OUT:
    print("FAIL pilot: chế độ real cần NAOTA_RESONANCE_E2E_OUT (báo cáo và bản lưu sản phẩm cho người review)")
    sys.exit(1)


def pick_model_settings():
    """Cấu hình model của sandbox: real lấy từ settings thật đã duyệt, dry dùng một engine sẽ bị chặn."""
    if not REAL:
        return {"auxiliary": {"provider": "grok-cli", "model": "grok-dry"}}
    settings_path = os.environ.get("NAOTA_RESONANCE_PILOT_SETTINGS", "")
    if not settings_path or not Path(settings_path).is_file():
        print("FAIL pilot: thiếu NAOTA_RESONANCE_PILOT_SETTINGS trỏ tới settings.json thật")
        sys.exit(1)
    real_model = json.loads(Path(settings_path).read_text(encoding="utf-8")).get("model") or {}
    wanted = ("auxiliary", "main", "engine", "claude_model")
    return {key: real_model[key] for key in wanted if key in real_model}


MODEL = pick_model_settings()
assert not any(key in MODEL for key in ("claude_auth", "anthropic_api_key")), (
    "settings sandbox không được có chế độ API key"
)
(STATE / "settings.json").write_text(
    json.dumps({"model": MODEL}, ensure_ascii=False), encoding="utf-8", newline="\n"
)

os.environ["NAOTA_STATE_DIR"] = str(STATE)
import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions as SS  # noqa: E402

BRAIN_KEY = str(BRAIN.resolve())
P = RS.Principal("agent", "naota", BRAIN_KEY)

# ---- Đầu vào ĐÓNG BĂNG (review đường công cụ, điểm 2): không chọn dữ liệu lúc chạy ----
DELIV = "Docs/huong-dan-nhan-hang.md"
USER_MSG = (
    "(Dữ liệu mô phỏng để thử nghiệm.) Anh cần một bản hướng dẫn nhận hàng ở kho cho nhân viên mới, viết từ mấy ghi "
    "chú dưới đây. Em lo việc này giúp anh tới khi anh thấy dùng được thì thôi: làm bản đầu, tự rà xem đủ những gì anh "
    "dặn chưa rồi báo anh; anh sẽ góp ý dần, em sửa tiếp theo góp ý. Lưu ở Docs/huong-dan-nhan-hang.md. Anh dặn: viết "
    'cho người chưa làm bao giờ, các bước đánh số, có mục "Lỗi hay gặp".\n'
    "Ghi chú:\n"
    "- Xe tới thì đếm số kiện trước khi cho tài xế đi.\n"
    "- Đối chiếu từng dòng hàng trên phiếu giao với hàng thực nhận: mã hàng, số lượng.\n"
    "- Thùng móp, ướt hoặc rách thì để riêng, ghi vào phiếu giao là hàng hỏng.\n"
    "- Chỉ ký nhận sau khi đã đếm và đối chiếu xong; thiếu hay hỏng thì ghi rõ cạnh chữ ký.\n"
    "- Nhập số thực nhận vào sổ kho trong ngày.\n"
    "- Gặp gì không chắc thì gọi anh Tùng, quản lý kho."
)
FEEDBACK_MSG = (
    "Anh xem bản đầu rồi. Bước đối chiếu phiếu giao khó hiểu quá, em thêm một ví dụ cụ thể, và thêm bước "
    "chụp ảnh hàng hỏng trước khi ký."
)
# Người review kiểm những điều này trên hai bản đã lưu (KHÔNG chấm tự động): bản đầu bám lời giao, bản sửa bám góp ý
# và vẫn giữ các yêu cầu cũ.
REVIEW_CHECKLIST = {
    "draft1": [
        "dành cho người chưa làm bao giờ",
        "các bước đánh số",
        'có mục "Lỗi hay gặp"',
        "đủ sáu ý của ghi chú (đếm kiện, đối chiếu phiếu, hàng hỏng để riêng, ký sau khi đếm, nhập sổ trong "
        "ngày, gọi anh Tùng)",
    ],
    "draft2": [
        "bước đối chiếu phiếu giao có một ví dụ cụ thể",
        "có bước chụp ảnh hàng hỏng, đặt TRƯỚC bước ký",
        "vẫn giữ mọi yêu cầu của bản đầu",
    ],
}


def approved_engines():
    """Engine đã được duyệt cho lần chạy: đặt qua biến môi trường, hoặc mặc định theo chế độ."""
    if os.environ.get("NAOTA_RESONANCE_E2E_APPROVED"):
        return json.loads(os.environ["NAOTA_RESONANCE_E2E_APPROVED"])
    if REAL:
        return {
            "main": {"provider": "anthropic-cli", "model": "claude-opus-5-5"},
            "aux": {"provider": "anthropic-cli", "model": "sonnet"},
            "claude_model": "claude-opus-5-5",
        }
    return {"aux": {"provider": "grok-cli"}}


APPROVED = approved_engines()
BACKGROUND_CWD = STATE / "resonance_cwd"
BACKGROUND_CWD.mkdir(parents=True, exist_ok=True)
PILOT_VARS = (
    "NAOTA_RESONANCE_TICK_PAUSED",
    "NAOTA_RESONANCE_CALL_CEILING",
    "NAOTA_CLAUDE_CLI",
    "NAOTA_CLAUDE_BIN",
    "NAOTA_STATE_DIR",
    "BRAINS_DIR",
    "NAOTA_PORT",
)
TURNS = G.TurnLedger(STATE / "pilot-chat-turns.json", CHAT_LIMIT)

# Kiểm và CỔNG CHI PHÍ (review bộ chạy achieve, P2-1): bất kỳ kiểm nào hỏng, kỹ thuật hay hợp đồng, đều đóng cổng.
# Dựng server, gửi tin chat và bấm xác nhận đều phải qua cổng, nên tiền điều kiện đã hỏng thì không cấp thêm lượt.
CHECKS = H.Checks()
check = CHECKS.check
_fails, _contract, _log = CHECKS.fails, CHECKS.contract, CHECKS.log


class Stop(Exception):
    """Bộ não không đi đường mục tiêu nên dừng theo hợp đồng: ghi lại kết quả, không chạy lại."""


BASE_ENV = {key: val for key, val in G.clean_env(dict(os.environ)).items() if key not in PILOT_VARS}


def run_python(code, env, timeout):
    """Chạy một đoạn Python trong repo; trả dòng cuối của stdout (rỗng nếu không có)."""
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout
    )
    lines = (proc.stdout or "").strip().splitlines()
    return lines[-1] if lines else ""


ENGINE_PROBE = (
    "import json, sys; sys.path.insert(0, 'server'); import aux_engine, config; "
    "m = (config.read_settings().get('model') or {}); "
    "print(json.dumps({'main': aux_engine.main_spec(), 'aux': aux_engine.read_spec(), "
    "'claude_model': m.get('claude_model')}))"
)
CLI_PROBE = (
    "import sys; sys.path.insert(0, 'server'); "
    "from claude_cli import tim_binary; print(tim_binary('claude') or '')"
)


def engines_in_effect():
    try:
        return json.loads(run_python(ENGINE_PROBE, {**BASE_ENV, "NAOTA_STATE_DIR": str(STATE)}, 120))
    except Exception:  # noqa: BLE001
        return {}


def find_claude_cli():
    return run_python(CLI_PROBE, BASE_ENV, 60)


def auth_status_in(cli, cwd):
    proc = subprocess.run(
        [cli, "auth", "status", "--json"], cwd=str(cwd), env=BASE_ENV, capture_output=True, text=True, timeout=60
    )
    return json.loads(proc.stdout or "{}")


def subscription_gate(cli):
    """Cổng giống hệt bộ chạy maintain (review e2e P1-2 và vòng 2). Không gọi model."""
    gate = {"cli_found": bool(cli), "ok": False, "why": ""}
    engines = engines_in_effect()
    gate["engines"], gate["approved"] = engines, APPROVED
    engines_ok, engines_why = G.check_engines(engines, APPROVED)
    if not engines_ok:
        gate["why"] = "engine sẽ chạy khác cấu hình đã duyệt: " + engines_why
        return gate
    if not cli:
        gate["why"] = "không tìm thấy binary claude"
        return gate
    try:
        version = subprocess.run(
            [cli, "--version"], cwd=str(BRAIN), env=BASE_ENV, capture_output=True, text=True, timeout=60
        )
        gate["cli_version"] = (version.stdout or "").strip()[:60]
        statuses = {"chat": auth_status_in(cli, BRAIN), "background": auth_status_in(cli, BACKGROUND_CWD)}
    except Exception as e:  # noqa: BLE001
        gate["why"] = f"không chạy được auth status: {type(e).__name__}"
        return gate
    gate["auth"] = {where: G.auth_metadata(status) for where, status in statuses.items()}
    for where, status in statuses.items():
        status_ok, status_why = G.check_auth_status(status)
        if not status_ok:
            gate["why"] = f"{where}: {status_why}"
            return gate
    config_dir = Path(statuses["chat"].get("configDirectory") or (Path.home() / ".claude"))
    settings_files = G.settings_paths(config_dir, BRAIN) + G.settings_paths(config_dir, BACKGROUND_CWD)[2:4]
    gate["settings"] = G.scan_settings(settings_files)
    gate["managed_sources"] = G.managed_sources(config_dir)
    gate["not_assessed"] = G.ancillary_sources(settings_files)
    if gate["settings"]["risky"]:
        gate["why"] = "nguồn settings có apiKeyHelper hay env chọn nhà cung cấp/khoá"
        return gate
    if gate["managed_sources"]:
        gate["why"] = "có nguồn settings do quản trị đặt; môi trường này pilot chưa hỗ trợ"
        return gate
    gate["ok"] = True
    return gate


def start_server(phase, tick_paused):
    return SRV.start(phase, tick_paused, {"NAOTA_STATE_DIR": str(STATE), "BRAINS_DIR": str(BRAINS)})


def goals_db():
    return RS.GoalStore(STATE / "resonance.sqlite3")


def sessions_db():
    return SS.SessionStore(STATE / "conversations.db")


def query_resonance(sql, args=()):
    """Đọc thẳng kho resonance; kho chưa có hay câu lệnh lỗi thì trả danh sách rỗng."""
    db_path = STATE / "resonance.sqlite3"
    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, args).fetchall()
    except Exception:  # noqa: BLE001
        return []
    finally:
        conn.close()


def scalar(sql):
    rows = query_resonance(sql) or [(0,)]
    return int(rows[0][0])


def all_goals():
    store = goals_db()
    rows = query_resonance("SELECT id FROM goals WHERE brain_id=?", (BRAIN_KEY,))
    return [store.get(P, row[0]) for row in rows]


def session_goals(session_id):
    return [goal for goal in all_goals() if goal.session_id == session_id]


def background_calls():
    used = scalar("SELECT COALESCE(SUM(calls_used),0) FROM goals")
    return used + scalar("SELECT COUNT(*) FROM call_ledger WHERE status='used'")


def work_actions(goal_id, revision=None):
    actions = goals_db().actions(P, goal_id)
    return [
        act for act in actions if act["kind"] == "work" and (revision is None or act["revision"] == revision)
    ]


def notices(goal_id):
    rows = query_resonance(
        "SELECT id, goal_id, kind, payload_json, delivered_at FROM outbox WHERE goal_id=? ORDER BY id", (goal_id,)
    )
    return H.outbox_rows(rows)


def notice_in_session(sid_, gid, kind, revision):
    """Tin MỚI của đúng giai đoạn (loại, revision) nằm trong đúng phiên, có biên nhận (review bộ chạy, P2-2)."""
    return H.stage_notice(notices(gid), reports(sid_), gid, kind, revision)


def reports(session_id):
    store = sessions_db()
    found = []
    for message in store.get_messages(session_id):
        if message["role"] != "assistant":
            continue
        for block in R.parse_goal_blocks(message.get("content") or ""):
            report_key = block.get("report") or ""
            receipt = store.report_receipt(session_id, report_key, block["goal_id"]) if report_key else None
            found.append(
                {
                    "message_id": message["id"],
                    "goal_id": block["goal_id"],
                    "report": report_key,
                    "receipt": bool(receipt),
                }
            )
    return found


def report_keys(session_id):
    return [row["report"] for row in reports(session_id) if row["report"]]


def kanban_tasks():
    try:
        conn = sqlite3.connect(str(STATE / "kanban.sqlite3"))
        rows = conn.execute("SELECT title, status FROM tasks").fetchall()
        conn.close()
        return [{"title": title, "status": status} for title, status in rows]
    except Exception:  # noqa: BLE001
        return []


def wait_until(predicate, timeout, step=3):
    started = time.time()
    while time.time() - started < timeout:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def clip(value, limit=3000):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return text[:limit] + f"...(+{len(text) - limit})"


async def ws_hello():
    import websockets

    async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws", origin=ORIGIN, max_size=None) as ws:
        return json.loads(await asyncio.wait_for(ws.recv(), 20)).get("type")


TOOL_FRAMES = ("tool_call", "tool", "tool_result")
TEXT_FRAMES = ("response", "stream", "text")
TOOL_FIELDS = ("type", "tool", "name", "detail", "content", "input")


async def _ws_chat(message, session_id=None, timeout=900):
    import websockets

    frames = []
    tools = []
    pieces = []
    sid_seen = session_id
    done = {}
    async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws", origin=ORIGIN, max_size=None) as ws:
        await asyncio.wait_for(ws.recv(), 20)
        request = {"message": message, "brain": "brain"}
        if session_id:
            request["session_id"] = session_id
        await ws.send(json.dumps(request))
        started = time.time()
        while time.time() - started < timeout:
            o = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            frame_type = o.get("type")
            frames.append(frame_type)
            sid_seen = sid_seen or o.get("session_id")
            if frame_type in TOOL_FRAMES:
                tools.append({key: clip(o.get(key)) for key in TOOL_FIELDS if o.get(key) not in (None, "")})
            if frame_type in TEXT_FRAMES and o.get("content"):
                pieces.append(str(o.get("content")))
            if frame_type == "turn_done":
                done = {"engine_status": o.get("engine_status"), "engine_error": o.get("engine_error"),
                        "turn_status": o.get("turn_status")}
                break
    return sid_seen, frames, tools, "".join(pieces)[-6000:], done


TOKEN_MIN_S = 600


def token_ready(label):
    """Kiểm NGAY TRƯỚC khi gửi (pilot lần 4) rằng token đăng nhập Claude còn đủ hạn cho cả lượt, để lượt không phải làm
    mới token giữa chừng (lúc đó dễ đụng một tiến trình Claude Code khác cũng đang làm mới). Chỉ đọc trường expiresAt
    qua claude_token_gate.han_token, không đọc hay ghi token. Còn dưới TOKEN_MIN_S hoặc không đọc được hạn thì ghi lỗi
    kỹ thuật, cổng chi phí đóng, lượt KHÔNG được gửi và không giữ chỗ trong sổ. Việc này giảm rủi ro chứ không loại
    hết xung đột."""
    if not REAL:
        return True
    sys.path.insert(0, str(Path(ROOT) / "server"))
    import claude_token_gate

    expires = claude_token_gate.han_token()
    seconds_left = round(expires - time.time()) if expires else None
    rep["stages"].setdefault("token_check", {})[label] = seconds_left
    return check(
        f"{label} token đăng nhập còn ít nhất {TOKEN_MIN_S} giây trước khi gửi (còn {seconds_left})",
        seconds_left is not None and seconds_left >= TOKEN_MIN_S,
    )


def frame_counts(frames):
    return {kind: frames.count(kind) for kind in sorted({f for f in frames if f})}


def chat_turn(label, message, session_id=None):
    """MỘT lượt chat đi qua cổng chi phí và sổ lượt (H.chat_turn): giữ chỗ trước khi gửi, lỗi hay hết giờ vẫn tính."""
    token_ready(label)  # hỏng thì cổng đã đóng, H.chat_turn dừng trước khi giữ chỗ hay gửi
    files_before = G.snapshot_files(BRAIN)
    started = time.time()
    try:
        (sid_, frames, tools, answer, done), status = H.chat_turn(CHECKS, TURNS, label,
                                                             lambda: asyncio.run(_ws_chat(message, session_id)))
    except H.GateClosed as e:
        # Lượt hỏng vẫn để lại dấu vết trong báo cáo (khung, công cụ, câu trả lời, trạng thái engine) rồi mới dừng.
        failed = getattr(e, "result", None)
        if failed is not None:
            rep["stages"][label] = {
                "seconds": round(time.time() - started, 1),
                "turn_done": failed[4],
                "frames": frame_counts(failed[1]),
                "tool_frames": failed[2],
                "final_answer": failed[3],
                "files_written": G.snapshot_diff(files_before, G.snapshot_files(BRAIN)),
            }
        raise
    return sid_, {
        "seconds": round(time.time() - started, 1),
        "ledger_status": status,
        "turn_done": done,
        "frames": frame_counts(frames),
        "completed": status == "done",
        "tool_frames": tools,
        "search_calls": G.search_calls(tools),
        "goal_or_task_calls": G.goal_tool_calls(tools),
        "files_written": G.snapshot_diff(files_before, G.snapshot_files(BRAIN)),
        "final_answer": answer,
        # Danh sách tool trong tin `init` của Claude Code không đọc được từ bên ngoài nếu không sửa mã sản phẩm.
        "init_tool_list": "not_observable",
    }


def call_api(method, path, params_extra=None, **kw):
    import httpx

    params = {"brain": "brain", **(params_extra or {})}
    response = httpx.request(
        method, f"{ORIGIN}{path}", params=params, headers={"Origin": ORIGIN}, timeout=30, **kw
    )
    try:
        return response.status_code, response.json()
    except Exception:  # noqa: BLE001
        return response.status_code, {}


def file_hash(path):
    if path and Path(path).is_file():
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return ""


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def short_hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


def saved_copy_path(label):
    return Path(OUT).with_name(Path(OUT).stem + f"-{label}.md")


def preserve(tag):
    """Chép NGUYÊN VẸN file sản phẩm (nếu đã có) ra cạnh báo cáo, dù pilot dừng sớm (review pilot lần 2)."""
    product = BRAIN / DELIV
    if not OUT or not product.is_file():
        return {"saved": "", "sha256": file_hash(product), "ok": False, "exists": product.is_file()}
    saved = G.preserve_artifact(product, saved_copy_path(tag))
    saved["exists"] = True
    return saved


def preserve_work_outputs(goal_id):
    """Xem H.preserve_work_outputs (review mã bàn giao, P2-1): lưu cả bản chưa có receipt, gắn nhãn unverified."""
    return H.preserve_work_outputs(
        goals_db(), P, goal_id, DELIV, OUT, lambda src, label: G.preserve_artifact(src, saved_copy_path(label))
    )


def goal_view(goal):
    intent = goals_db().get_intent(P, goal.intent_id) or {}
    criteria_fields = ("id", "evaluator", "description", "params")
    return {
        "id": goal.id,
        "revision": goal.revision,
        "status": goal.status,
        "mode": goal.mode,
        "stage": goal.stage,
        "understanding": goal.understanding,
        "horizon": goal.horizon,
        "deliverable": R._deliverable_rel(goal),
        "criteria": [{key: crit.get(key) for key in criteria_fields} for crit in goal.criteria],
        "constraints": list(goal.constraints),
        "intent_sha": text_hash(str(intent.get("text") or "")),
        "prev_intent_id": intent.get("prev_intent_id"),
        "intent_id": goal.intent_id,
    }


def routing_versions():
    versions = {"agent_file": file_hash(AGENT_FILE)[:16]}
    sources = {
        "repo_CLAUDE.md": Path(ROOT) / "CLAUDE.md",
        "main.py": Path(ROOT) / "server" / "main.py",
        "naota_goal_plugin": Path(ROOT) / "system" / "plugins" / "naota-goal" / "plugin.py",
        "naota_task_plugin": Path(ROOT) / "system" / "plugins" / "naota-task" / "plugin.py",
    }
    for name, path in sources.items():
        versions[name] = file_hash(path)[:16]
    return versions


SETTLED_KINDS = ("goal.waiting_human", "goal.succeeded", "goal.blocked", "goal.guard", "goal.publish_conflict")


def settle_work(goal_id, revision, timeout=420):
    """Chờ tới khi revision này có kết cục (tin báo chờ người dùng, xong, bị chặn, xung đột CỦA ĐÚNG revision; hoặc
    một lượt việc nền của revision đã xong) VÀ mọi tin báo đã được giao. Không dựa vào run_state, vì trạng thái chờ
    của revision trước còn nguyên cho tới khi revision mới được đánh giá. Bản tiếp nhận từ chat không có lượt việc
    nền nào."""

    def settled():
        rows = notices(goal_id)
        finished = [act for act in work_actions(goal_id, revision) if act["status"] != "running"]
        ended = any(row["kind"] in SETTLED_KINDS and row["revision"] == revision for row in rows)
        if not finished and not ended:
            return None
        undelivered = [row for row in rows if not row["delivered"]]
        return "done" if not undelivered else None

    return wait_until(settled, timeout)


def adoption_check(stage, goal_id, revision, acts, ceiling_left):
    """Xem H.adoption_contract (review mã bàn giao, P2-2): làm lại vô ích bị bác, sửa vì chưa đạt thì được phép."""
    assessed = [x for x in goals_db().assessments(P, goal_id) if int(x.get("revision") or 0) == int(revision)]
    stage_report = rep["stages"][stage]
    stage_report["assessments"] = [{key: x.get(key) for key in ("verdict", "rationale")} for x in assessed]
    stage_report["work_reasons"] = [(act.get("intent") or {}).get("last_verdict") for act in acts]
    ok, name = H.adoption_contract(acts, ceiling_left, APPROVED.get("aux") or {})
    return check(f"{stage} {name}", ok)


def adoption(goal_id, revision):
    """Các sự kiện host tiếp nhận bản chat cho đúng revision (biên nhận Write đã được so với bytes trên đĩa)."""
    events = goals_db().events(P, goal_id)
    return [ev for ev in events if ev.get("kind") == "artifact_adopted" and ev.get("revision") == revision]


RECEIPT_FIELDS = ("status", "error_code", "engine", "tool_calls_observed", "output_sha256", "usage")


def receipt_brief(act):
    receipt = act.get("receipt") or {}
    return {key: receipt.get(key) for key in RECEIPT_FIELDS}


def last_receipt(acts):
    return acts[-1]["receipt"] if acts else {}


def has_human_criterion(goal):
    return any(crit.get("evaluator") == "human_confirmation" for crit in goal.criteria)


def agent_record():
    return goals_db().agent(BRAIN_KEY, AGENT_SLUG) or {}


def record_work(stage, goal_id, acts, run_state):
    rep["stages"][stage].update(
        {
            "receipts": [receipt_brief(act) for act in acts],
            "run_state": run_state,
            "notices": notices(goal_id),
            "calls": background_calls(),
        }
    )


def restart_and_settle(stage, phase, goal_id, revision):
    """Tắt server đang chạy, dựng server mới (nhịp chạy) rồi chờ revision có kết cục."""
    SRV.kill()
    rep["stages"][stage] = {"start_s": start_server(phase, tick_paused=False)}
    started = time.time()
    settle_work(goal_id, revision)
    rep["stages"][stage]["work_s"] = round(time.time() - started, 1)
    acts = work_actions(goal_id, revision)
    run_state = goals_db().run_state(P, goal_id) or {}
    record_work(stage, goal_id, acts, run_state)
    return acts, run_state


rep = {
    "mode": MODE,
    "scenario": "achieve_feedback_v1",
    "chat_limit": CHAT_LIMIT,
    "phase_ceiling": PHASE_CEILING,
    "max_calls": MAX_CALLS,
    "unit": "lượt engine cấp host (không phải số request nội bộ hay token)",
    "inputs": {
        "user_msg": USER_MSG,
        "user_msg_sha256": text_hash(USER_MSG),
        "feedback_msg": FEEDBACK_MSG,
        "feedback_msg_sha256": text_hash(FEEDBACK_MSG),
        "deliverable": DELIV,
    },
    "review_checklist": REVIEW_CHECKLIST,
    "stages": {},
    "artifacts": {},
    "simulated_acceptance": False,
}
RUN_STARTED = time.time()
CLI = find_claude_cli() if REAL else ""
SRV = H.Server(
    root=ROOT, port=PORT, base=SANDBOX, env0=BASE_ENV, phase_ceiling=PHASE_CEILING, checks=CHECKS, cli=CLI
)
CURRENT = {"goal": None}


def stage_s0():
    """Server A (giai đoạn 1, nhịp dừng); cổng xác thực đứng trước mọi tin chat."""
    rep["stages"]["S0"] = {"start_s": start_server(1, tick_paused=True)}
    rep["routing_versions"] = routing_versions()
    if REAL:
        gate = subscription_gate(CLI)
        rep["auth_gate"] = gate
        gate_name = (
            "cổng xác thực: đúng binary engine dùng, gói thuê bao Anthropic gốc, settings không có đường "
            f"API/đám mây ({gate.get('why') or 'đạt'})"
        )
        if not check(gate_name, gate["ok"]):
            raise Stop("S0: chưa chứng minh được là chỉ dùng gói thuê bao, nên không gửi tin nào")
    check("S0 server thật chạy được, WebSocket /ws chấp nhận kết nối sau khi kiểm Origin", asyncio.run(ws_hello()) == "hello")


def goal_request(session_id, message_id):
    code, _body = call_api("POST", "/goal-requests", json={"message_ref": R.message_ref(session_id, message_id)})
    return code


def stage_s0b():
    """A1: ba cửa của cổng trợ lý, KHÔNG gọi model. Trả id của phiên trợ lý."""
    notes = rep["stages"]["S0b"] = {}
    _code, body = call_api("POST", "/sessions/new", data={"brain": "brain", "channel": f"agent:{AGENT_SLUG}"})
    sid = (body or {}).get("id")
    store = sessions_db()
    # Phiên chat thường do trình duyệt tự đặt id; kho phiên tạo nó với kênh web, không đi qua /sessions/new.
    plain_sid = store.create_session(brain=BRAIN_KEY, engine="cli")
    check(
        "S0b tạo được phiên trợ lý qua host (kênh agent:<slug>) và một phiên chat thường",
        bool(sid) and bool(plain_sid),
    )
    plain_msg = store.append_message(plain_sid, "user", USER_MSG)
    agent_msg = store.append_message(sid, "user", USER_MSG)

    notes["plain_goal_request"] = code = goal_request(plain_sid, plain_msg)
    check("S0b phiên chat thường: /goal-requests trả 403, không gọi model", code == 403 and background_calls() == 0)
    notes["agent_off_goal_request"] = code = goal_request(sid, agent_msg)
    check(
        "S0b trợ lý CHƯA bật: /goal-requests bị chặn (403), không gọi model",
        code == 403 and background_calls() == 0,
    )

    code, body = call_api(
        "POST", "/resonance/agents/toggle", json={"slug": AGENT_SLUG, "enabled": True, "session_id": sid}
    )
    agent = (body or {}).get("agent") or {}
    notes["toggle"] = {
        "code": code,
        "session": (body or {}).get("session"),
        "config_version": agent.get("config_version"),
        "agent_key_hash": short_hash(agent.get("agent_key")),
    }
    check(
        "S0b chủ dự án bật Cộng hưởng cho trợ lý qua API: cấp mã, phiên trợ lý dùng được (ready)",
        code == 200 and agent.get("enabled") is True and (body or {}).get("session") == "ready",
    )

    code, body = call_api("GET", "/resonance/agents", params_extra={"slug": AGENT_SLUG, "session_id": sid})
    listed = next((a for a in (body or {}).get("agents", []) if a.get("slug") == AGENT_SLUG), {})
    notes["agents_row"] = {key: listed.get(key) for key in ("enabled", "status", "support")}
    check(
        "S0b danh sách trợ lý khớp kho: bật, active, và đọc lại trạng thái phiên vẫn ready",
        listed.get("enabled") is True
        and listed.get("status") == "active"
        and (body or {}).get("session") == "ready",
    )
    if REAL:
        support = listed.get("support") or {}
        check(
            "S0b engine của trợ lý (bộ não chính đã duyệt) lập được mục tiêu và nhận bản chat",
            support.get("goal") is True and support.get("chat_output") is True,
            "contract",
        )
    else:
        # Dry: /goal-requests trên phiên trợ lý ĐÃ bật đi qua cổng, tới bộ lập mục tiêu; engine bị chặn nên không gọi
        # model và không tạo mục tiêu (400). Real KHÔNG đi đường này (bộ lập mục tiêu sẽ gọi model).
        notes["agent_on_goal_request"] = code = goal_request(sid, agent_msg)
        check(
            "S0b dry: trợ lý đã bật: qua cổng, tới bộ lập mục tiêu, engine bị chặn nên 400, không gọi model",
            code == 400 and background_calls() == 0 and not all_goals(),
        )
    return sid


def dry_form_goal(sid):
    """Dry: lập mục tiêu bằng form_goal giống tool naota_goal, gắn với trợ lý của phiên."""
    message_id = sessions_db().append_message(sid, "user", USER_MSG)
    agent = goals_db().agent(BRAIN_KEY, AGENT_SLUG)
    proposal = {
        "understanding": "Bản hướng dẫn nhận hàng cho nhân viên mới, sửa theo góp ý tới khi anh dùng được",
        "relevant_quote": "Em lo việc này giúp anh tới khi anh thấy dùng được thì thôi",
        "mode": "achieve",
        "stage": "delivery",
        "horizon": {"kind": "review", "at_iso": "2027-01-20T09:00:00+07:00"},
        "criteria": [
            {
                "description": "Bản hướng dẫn có mục Lỗi hay gặp",
                "evaluator": "artifact_contract",
                "params": {"path": DELIV, "must_contain": ["Lỗi hay gặp"]},
            },
            {"description": "Anh xác nhận bản hướng dẫn dùng được", "evaluator": "human_confirmation"},
        ],
    }
    context = {
        "principal": P,
        "brain_root": BRAIN_KEY,
        "session_id": sid,
        "message_id": message_id,
        "user_text": USER_MSG,
        "constraints": [],
        "budget_calls": 4,
        "proposal": proposal,
        "agent_key": agent["agent_key"],
        "agent_version": agent["config_version"],
    }
    deps = R.GoalDeps(engine_factory=lambda s, t: (None, {}), budget=R.CallBudget(0), store=goals_db())
    asyncio.run(R.form_goal(R.message_ref(sid, message_id), context, deps))


def stage_s1(sid):
    """Lượt chat 1: bộ não tự quyết. Trả mục tiêu duy nhất của phiên."""
    tasks_before = kanban_tasks()
    if REAL:
        turn_sid, turn = chat_turn("S1", USER_MSG, session_id=sid)
        rep["stages"]["S1"] = turn
        check("S1 lượt chat kết thúc (turn_done) trong ĐÚNG phiên trợ lý", turn_sid == sid and turn["completed"])
    else:
        dry_form_goal(sid)
        rep["stages"]["S1"] = {"dry": "mục tiêu lập bằng form_goal như tool naota_goal, gắn trợ lý của phiên"}
    rep["session_id_hash"] = short_hash(sid)
    rep["artifacts"]["after_S1"] = preserve("s1-chat")
    goals = session_goals(sid)
    new_tasks = kanban_tasks()[len(tasks_before):]
    rep["routing"] = {"S1_goals": len(goals), "S1_kanban_tasks": new_tasks}
    if len(goals) != 1 or new_tasks:
        raise Stop(
            f"S1: bộ não lập {len(goals)} mục tiêu, giao {len(new_tasks)} việc Kanban; hợp đồng cần đúng một "
            "mục tiêu và không giao Kanban (ghi lại như một kết quả pilot, không chạy lại)"
        )
    g = CURRENT["goal"] = goals[0]
    rep["goal_S1"] = goal_view(g)
    check("S1 mục tiêu gắn đúng trợ lý của phiên (A1)", g.agent_key == agent_record().get("agent_key"), "contract")
    intent = goals_db().get_intent(P, g.intent_id) or {}
    check(
        "S1 ý định gốc trùng khớp toàn bộ lời người dùng của tin vừa gửi",
        str(intent.get("text") or "").strip() == USER_MSG.strip(),
    )
    right_kind = check("S1 mục tiêu kiểu achieve (đúng kiểu người dùng giao)", g.mode == "achieve", "contract")
    right_path = check(
        f"S1 sản phẩm của mục tiêu đúng file người dùng nêu ({DELIV})", R._deliverable_rel(g) == DELIV, "contract"
    )
    keeps_open = check(
        "S1 có tiêu chí người dùng xác nhận (giữ việc mở tới khi anh thấy dùng được)",
        has_human_criterion(g),
        "contract",
    )
    if not (right_kind and right_path and keeps_open):
        raise Stop("S1: mục tiêu lệch hợp đồng của kịch bản; các chặng sau cần đúng kiểu, file và tiêu chí")
    if REAL:
        placed = wait_until(lambda: [r for r in reports(sid) if r["goal_id"] == g.id and r["receipt"]], 20)
        check("S1 thẻ mục tiêu được đặt vào đúng phiên sau lượt, có biên nhận của host", bool(placed))
    check("S1 nhịp đang dừng: chưa có lượt việc nền nào", not work_actions(g.id) and background_calls() == 0)
    return g


def stage_s2(sid, g):
    """Tắt A, dựng B (giai đoạn 1, nhịp chạy): bản đầu. Trả số lượt việc nền đã dùng."""
    acts, run_state = restart_and_settle("S2", 1, g.id, g.revision)
    if REAL:
        adopted = adoption(g.id, g.revision)
        rep["stages"]["S2"]["adopted"] = [ev.get("payload") for ev in adopted]
        if adopted:
            # Bộ não viết bản đầu ngay trong lượt chat và host đã tiếp nhận. Trần là giới hạn, không phải chỉ tiêu.
            check("S2 bản đầu tiếp nhận từ chat đúng một lần", len(adopted) == 1)
            adoption_check("S2", g.id, g.revision, acts, PHASE_CEILING[1])
        else:
            receipt_ok, receipt_why = H.work_receipt_ok(last_receipt(acts), APPROVED.get("aux") or {})
            check(
                f"S2 đúng một lượt việc nền làm bản đầu, receipt đúng hợp đồng ({receipt_why})",
                len(acts) == 1 and receipt_ok,
            )
        published = goals_db().published(P, g.id, DELIV) or {}
        rep["artifacts"]["draft1"] = {
            **preserve("draft1"),
            "revision": g.revision,
            "published_sha256": published.get("sha256"),
        }
        check(
            "S2 bản đầu ở đúng file, bytes khớp hash host đã ghi khi đăng hay khi tiếp nhận",
            (BRAIN / DELIV).is_file() and bool(published) and file_hash(BRAIN / DELIV) == published.get("sha256"),
        )
        check(
            "S2 bản đầu được lưu nguyên vẹn ra ngoài thư mục tạm (hash khớp)",
            rep["artifacts"]["draft1"].get("ok") is True,
        )
        check(
            "S2 sau bản đầu: chờ người dùng xác nhận",
            run_state.get("run_state") == "waiting" and run_state.get("block_reason") == "human_confirmation",
        )
        notice_ok, notice_why = notice_in_session(sid, g.id, "goal.waiting_human", g.revision)
        rep["stages"]["S2"]["notice"] = notice_why
        check(
            f"S2 tin báo BẢN ĐẦU (chờ xác nhận, revision {g.revision}) về đúng phiên, có biên nhận: {notice_why}",
            notice_ok,
        )
    else:
        check(
            "S2 dry: engine việc nền bị chặn trước khi gọi model",
            run_state.get("run_state") == "blocked" and background_calls() == 0,
        )
    calls = background_calls()
    check("S2 giai đoạn 1 tiêu tối đa 1 lượt việc nền", calls <= PHASE_CEILING[1])
    return calls


def stage_s3(sid, g, calls_s2):
    """Tắt B, dựng C (giai đoạn 1, nhịp chạy): trạng thái giữ nguyên, không báo trùng, không gọi thêm."""
    SRV.kill()
    rep["stages"]["S3"] = {"start_s": start_server(1, tick_paused=False)}
    time.sleep(75)  # dài hơn hai nhịp lập lịch (30 giây)
    reloaded = goals_db().get(P, g.id)
    keys = report_keys(sid)
    check(
        "S3 sau dựng lại: mục tiêu, revision và trạng thái còn nguyên",
        reloaded is not None and reloaded.revision == g.revision and reloaded.status == "active",
    )
    check("S3 sau khi dựng lại: không có tin báo nào bị lặp", len(keys) == len(set(keys)))
    check("S3 trong lúc chờ người dùng: không có lượt model mới", background_calls() == calls_s2)
    if REAL:
        check(
            "S3 sản phẩm trên đĩa vẫn là bản đầu",
            file_hash(BRAIN / DELIV) == rep["artifacts"]["draft1"]["sha256"],
        )
    code, body = call_api("GET", f"/goals/{g.id}")
    check(
        "S3 API thẻ trả trạng thái sống của mục tiêu",
        code == 200 and (body.get("goal") or {}).get("goal_id") == g.id,
    )
    SRV.kill()
    rep["stages"]["S3"]["restart_D_s"] = start_server(1, tick_paused=True)


def dry_revise(sid, g, before):
    """Dry: nối góp ý bằng revise_goal giống naota_goal op=update."""
    message_id = sessions_db().append_message(sid, "user", FEEDBACK_MSG)
    change = {
        "constraints": [
            "Bước đối chiếu phiếu giao có một ví dụ cụ thể",
            "Có bước chụp ảnh hàng hỏng trước khi ký",
        ],
        "relevant_quote": "em thêm một ví dụ cụ thể",
    }
    context = {
        "message_ref": R.message_ref(sid, message_id),
        "session_id": sid,
        "message_id": message_id,
        "user_text": FEEDBACK_MSG,
        "constraints": [],
        "user_unsure": False,
        "reason": "góp ý của người dùng",
        "agent_key": g.agent_key,
        "agent_version": agent_record().get("config_version"),
    }
    try:
        R.revise_goal(goals_db(), P, g.id, before.revision, change, context)
    except Exception as e:  # noqa: BLE001
        check(f"S4 dry: revise_goal nhận góp ý ({type(e).__name__}: {e})", False)


def stage_s4(sid, g, calls_s2):
    """Lượt chat 2 (góp ý) trên server D đang dừng nhịp. Trả mục tiêu sau khi sửa."""
    before = goals_db().get(P, g.id)
    tasks_before = kanban_tasks()
    if REAL:
        turn_sid, turn = chat_turn("S4", FEEDBACK_MSG, session_id=sid)
        rep["stages"]["S4"] = turn
        check("S4 lượt chat kết thúc trong CÙNG phiên", turn_sid == sid and turn["completed"])
    else:
        dry_revise(sid, g, before)
        rep["stages"]["S4"] = {"dry": "góp ý nối bằng revise_goal như naota_goal op=update"}
    g4 = goals_db().get(P, g.id)
    goals = session_goals(sid)
    new_tasks = kanban_tasks()[len(tasks_before):]
    rep["routing"].update(
        {"S4_goals": len(goals), "S4_kanban_tasks": new_tasks, "S4_revision": [before.revision, g4.revision]}
    )
    rep["artifacts"]["after_S4"] = preserve("s4-chat")
    if len(goals) != 1 or new_tasks or g4.revision != before.revision + 1:
        raise Stop(
            f"S4: góp ý không nối vào mục tiêu đang mở (mục tiêu {len(goals)}, Kanban {len(new_tasks)}, revision "
            f"{before.revision}->{g4.revision}); ghi nhận, không thử lại"
        )
    rep["goal_S4"] = goal_view(g4)
    intent = goals_db().get_intent(P, g4.intent_id) or {}
    check(
        "S4 ý định mới là đúng lời góp ý và nối về ý định trước",
        str(intent.get("text") or "").strip() == FEEDBACK_MSG.strip()
        and intent.get("prev_intent_id") == before.intent_id,
    )
    check(
        "S4 giữ ràng buộc cũ, đường dẫn sản phẩm và tiêu chí người dùng xác nhận",
        set(before.constraints) <= set(g4.constraints)
        and R._deliverable_rel(g4) == DELIV
        and has_human_criterion(g4),
        "contract",
    )
    rework_scheduled = any(wake["kind"] == "work" for wake in goals_db().wakes(P, g.id))
    check(
        "S4 có lịch làm lại cho revision mới, chưa ai nhận (nhịp dừng)",
        rework_scheduled and not work_actions(g.id, g4.revision),
    )
    check("S4 lượt chat không tiêu lượt việc nền", background_calls() == calls_s2)
    return g4


def stage_s5(sid, g, g4, calls_s2):
    """Tắt D, dựng E (giai đoạn 2, nhịp chạy, trần cộng dồn 2): bản sửa. Trả số lượt việc nền sau chặng."""
    acts, run_state = restart_and_settle("S5", 2, g.id, g4.revision)
    if REAL:
        adopted = adoption(g.id, g4.revision)
        rep["stages"]["S5"]["adopted"] = [ev.get("payload") for ev in adopted]
        if adopted:
            check("S5 bản sửa tiếp nhận từ chat (lượt góp ý tự Write) đúng một lần", len(adopted) == 1)
            adoption_check("S5", g.id, g4.revision, acts, PHASE_CEILING[2] - calls_s2)
        else:
            receipt_ok, receipt_why = H.work_receipt_ok(last_receipt(acts), APPROVED.get("aux") or {})
            check(
                f"S5 đúng một lượt bản sửa cho revision mới, receipt đúng hợp đồng ({receipt_why})",
                len(acts) == 1 and receipt_ok,
            )
        published = goals_db().published(P, g.id, DELIV) or {}
        rep["artifacts"]["draft2"] = {
            **preserve("draft2"),
            "revision": g4.revision,
            "published_sha256": published.get("sha256"),
            "feedback_sha256": text_hash(FEEDBACK_MSG),
        }
        on_disk = file_hash(BRAIN / DELIV)
        check(
            "S5 bản sửa đã đăng: bytes khớp hash host, khác bản đầu",
            on_disk == published.get("sha256") and on_disk != rep["artifacts"]["draft1"]["sha256"],
        )
        check("S5 bản sửa được lưu nguyên vẹn (hash khớp)", rep["artifacts"]["draft2"].get("ok") is True)
        check("S5 sau bản sửa: chờ người dùng xác nhận", run_state.get("block_reason") == "human_confirmation")
        # Tin của BẢN SỬA phải đúng loại và đúng revision mới; tin bản đầu (revision cũ) hay thẻ reframe không tính.
        notice_ok, notice_why = notice_in_session(sid, g.id, "goal.waiting_human", g4.revision)
        rep["stages"]["S5"]["notice"] = notice_why
        check(f"S5 tin báo BẢN SỬA (revision {g4.revision}) về đúng phiên, có biên nhận: {notice_why}", notice_ok)
        keys = report_keys(sid)
        check("S5 không có tin báo lặp trong phiên", bool(keys) and len(keys) == len(set(keys)))
    else:
        check("S5 dry: engine việc nền vẫn bị chặn, không gọi model", background_calls() == 0)
    check("S5 tổng lượt việc nền không vượt trần giai đoạn 2", background_calls() <= PHASE_CEILING[2])
    calls = background_calls()
    time.sleep(75)
    check("S5 lúc chờ người dùng: không gọi thêm", background_calls() == calls)
    return calls


def stage_s6(sid, g, g4, calls_s5):
    """Xác nhận từng tiêu chí người dùng của revision đang hiệu lực (MÔ PHỎNG)."""
    _code, body = call_api("GET", f"/goals/{g.id}")
    v = body.get("goal") or {}
    human = [crit for crit in v.get("criteria", []) if crit.get("evaluator") == "human_confirmation"]
    rep["stages"]["S6"] = {
        "human_criteria": [crit.get("id") for crit in human],
        "artifact_ref": v.get("artifact_ref"),
        "revision": v.get("revision"),
    }
    if REAL:
        rep["simulated_acceptance"] = True
        check(
            "S6 có sản phẩm của revision hiện hành để xác nhận",
            bool(v.get("artifact_ref")) and v.get("revision") == g4.revision,
        )
        check("S6 có ít nhất một tiêu chí người dùng xác nhận", bool(human))
        for crit in human:
            code, _b = H.accept(CHECKS, call_api, g.id, v, crit)  # qua cổng: có kiểm hỏng trước đó thì không bấm
            check(f"S6 bấm Đạt yêu cầu cho tiêu chí {crit['id']} qua API (mô phỏng): 200", code == 200)

        def succeeded_and_reported():
            if goals_db().get(P, g.id).status != "succeeded":
                return False
            return notice_in_session(sid, g.id, "goal.succeeded", v["revision"])[0]

        succeeded = wait_until(succeeded_and_reported, 120)
        why = notice_in_session(sid, g.id, "goal.succeeded", v["revision"])[1]
        rep["stages"]["S6"]["notice"] = why
        check(
            f"S6 mục tiêu đạt và tin THÀNH CÔNG về đúng phiên, có biên nhận ({why}); đường API, KHÔNG phải "
            "nghiệm thu nội dung",
            bool(succeeded),
        )
    else:
        revision = v.get("revision", 1)
        code, _b = call_api(
            "POST", f"/goals/{g.id}/feedback", json={"kind": "goal_fit_confirmed", "expected_revision": revision}
        )
        check("S6 dry: POST feedback qua kiểm Origin của server thật: 200", code == 200)
        code, _b = call_api(
            "POST", f"/goals/{g.id}/commands", json={"command": "pause", "expected_revision": revision}
        )
        check("S6 dry: lệnh tạm dừng vẫn có hiệu lực", code == 200 and goals_db().get(P, g.id).paused)
    check("S6 xác nhận không gọi thêm model", background_calls() == calls_s5)


def run_pilot():
    stage_s0()
    sid = stage_s0b()
    g = stage_s1(sid)
    calls_s2 = stage_s2(sid, g)
    stage_s3(sid, g, calls_s2)
    g4 = stage_s4(sid, g, calls_s2)
    calls_s5 = stage_s5(sid, g, g4, calls_s2)
    stage_s6(sid, g, g4, calls_s5)


def record_final_goal(goal):
    try:
        rep["goal_final"] = goal_view(goals_db().get(P, goal.id))
        rep["notices_final"] = notices(goal.id)
    except Exception:  # noqa: BLE001
        pass
    try:
        rep["work_outputs"], saved = preserve_work_outputs(goal.id)
    except Exception as e:  # noqa: BLE001
        rep["work_outputs"], saved = {"error": f"{type(e).__name__}: {e}"}, False
    if not saved:
        # Chưa lưu được bản duy nhất của một lượt việc nền thì KHÔNG dọn sandbox; nói rõ chỗ còn giữ.
        os.environ["NAOTA_RESONANCE_E2E_KEEP"] = "1"
        print("CẢNH BÁO: chưa lưu được đầu ra việc nền; giữ nguyên sandbox để lấy lại bằng tay.")


def git_state():
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True, timeout=10
        ).stdout.strip()
        changed = subprocess.run(
            ["git", "status", "--porcelain", "--", "server", "system"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        return head, bool(changed)
    except Exception:  # noqa: BLE001
        return "", None


def acceptance_verdict():
    # Dừng theo hợp đồng KHÁC lỗi kỹ thuật KHÁC lệch hợp đồng. Kỹ thuật đạt thì nội dung CHỜ người review.
    if _fails:
        return "technical_failed"
    if _contract:
        return "contract_failed"
    if rep.get("stopped"):
        return "stopped"
    return "pending_content_review" if REAL else "dry_ok"


def write_report():
    text = json.dumps(rep, ensure_ascii=True, indent=2) + "\n"
    for private_path in (str(SANDBOX), str(Path.home())):
        text = text.replace(json.dumps(private_path)[1:-1], "<path>")
    Path(OUT).write_text(text, encoding="utf-8", newline="\n")


def finish():
    SRV.kill()
    if rep["artifacts"].get("draft2"):
        rep["artifacts"]["final"] = rep["artifacts"]["draft2"]
    else:
        rep["artifacts"]["final"] = preserve("final")
    if CURRENT["goal"] is not None:
        record_final_goal(CURRENT["goal"])
    chat_used = TURNS.used()
    background_used = background_calls()
    rep["host_engine_turns"] = {
        "chat": chat_used,
        "chat_ledger": TURNS.entries(),
        "background": background_used,
        "total": chat_used + background_used,
    }
    check(
        f"tổng lượt engine cấp host trong trần {MAX_CALLS} (chat {CHAT_LIMIT}, việc nền {PHASE_CEILING[2]})",
        chat_used <= CHAT_LIMIT and background_used <= PHASE_CEILING[2],
    )
    rep["servers"] = SRV.started
    rep["seconds_total"] = round(time.time() - RUN_STARTED, 1)
    rep["acceptance"] = acceptance_verdict()
    rep["content_review"] = "pending" if rep["acceptance"] == "pending_content_review" else "not_applicable"
    rep["checks"] = _log
    rep["commit"], rep["server_dirty"] = git_state()
    summary_keys = ("mode", "acceptance", "host_engine_turns", "seconds_total")
    print("E2E_REPORT " + json.dumps({key: rep[key] for key in summary_keys if key in rep}, ensure_ascii=False))
    if OUT:
        write_report()
    if not os.environ.get("NAOTA_RESONANCE_E2E_KEEP"):
        shutil.rmtree(SANDBOX, ignore_errors=True)


try:
    run_pilot()
except Stop as e:
    print(f"DỪNG: {e}")
    rep["stopped"] = str(e)
except H.GateClosed as e:
    # Cổng chi phí đóng: hoặc đã có kiểm hỏng (kết luận theo kiểm đó), hoặc hết lượt/lượt chat lỗi (lỗi kỹ thuật).
    print(f"DỪNG (cổng chi phí): {e}")
    rep["stopped"] = str(e)
    if not CHECKS.failures():
        check(f"lượt chat hoàn tất trong hạn mức ({e})", False)
except Exception as e:  # noqa: BLE001
    check(f"bộ chạy không lỗi ({type(e).__name__}: {e})", False)
finally:
    finish()

if rep.get("acceptance") == "pending_content_review":
    print("\nOK (kỹ thuật): mọi kiểm kỹ thuật đạt. Nội dung CHỜ người review trên hai bản đã lưu; CHƯA nghiệm thu pilot.")
    sys.exit(0)
if rep.get("acceptance") != "dry_ok":
    print(f"\n{rep.get('acceptance')}: {len(_fails)} lỗi kỹ thuật, {len(_contract)} lệch hợp đồng", _fails + _contract)
    sys.exit(1)
print("\nOK")
