"""Pilot A4 của Resonance: trợ lý nộp sản phẩm qua hợp đồng host (thiết kế D1); chỉ lượt chat mới chạm engine thật.

    NAOTA_RESONANCE_A4_PILOT=dry  python tests/python/test_resonance_a4_pilot.py         # không gọi model, chạy mọi ca
    NAOTA_RESONANCE_A4_PILOT=real NAOTA_RESONANCE_PILOT_SETTINGS=<settings.json thật> \\
        NAOTA_RESONANCE_A4_OUT=<thư mục hồ sơ, chưa tồn tại> python tests/python/test_resonance_a4_pilot.py
                                                                                        # chỉ chạy khi đã được duyệt

Thiếu biến chế độ thì file chỉ in dòng bỏ qua, nên CI và tests/run.py không phải trả giá gì.

Những điều chỉ model thật mới chứng minh được (phần còn lại đã có test riêng và smoke engine giả):
1. Lượt chat đầu với một file đích mới: bộ não tự lập mục tiêu và nộp bản qua công cụ chung
   `naota_submit_deliverable`; host cất bản nháp, hiện thẻ xin quyền, chưa tạo file đích khi chủ chưa cho phép.
2. Chủ bấm Cho phép (gọi API giống nút trên thẻ, kèm đúng yêu cầu, bản nháp và sha): host đăng đúng những bytes đã
   cất, tiếp nhận bản đó và không tốn thêm lượt model nào.
3. Lượt chat thứ hai trong phạm vi đã cấp: bộ não sửa mục tiêu, nộp bản 2, host tự đăng mà không xin quyền lại.
4. Giết rồi dựng lại server: không gọi thêm, không gửi tin báo trùng, kho vẫn khớp; cuối ca tạm dừng mục tiêu.

Hai lớp hạn mức chạy song song, lớp này không thay lớp kia:
- Sổ lượt chat thật (ChatLedger) cho phép tối đa 2 lượt. Mỗi lượt được giữ chỗ và fsync xuống đĩa trước khi gửi, không
  bao giờ đặt lại hay hoàn trả. Lượt lỗi, quá giờ hoặc thiếu turn_done làm sổ đóng lại: không lượt nào được gửi thêm,
  cũng không tự thử lại. Gặp sổ còn sót từ lần chạy trước thì bộ chạy từ chối, chứ không đếm lại từ 0.
- Mọi tiến trình server chạy với trần kho `NAOTA_RESONANCE_CALL_CEILING=0`, nên không việc nền hay phép thử nào gọi được
  engine (kho chặn trước lời gọi và trần này vẫn còn sau khi dựng lại).
Một đơn vị ở đây là một lượt engine cấp host; một lượt chat có thể chứa nhiều request nội bộ của SDK, nên đây không phải
số request hay số token.

Ở chế độ dry, mỗi ca chạy trong một tiến trình con riêng: ca chính và các ca âm (cổng chi phí, cổng xác thực, thẻ cũ bị
409, biên nhận đăng không thành, engine lỗi, bộ não không nộp, bộ não tự ghi file đích, thiếu bằng chứng, sổ còn lượt
giữ chỗ chưa có kết quả). Lượt chat ở dry được mô phỏng ngay trong tiến trình bằng chính các hàm công cụ gọi tới; mọi
bước còn lại (server thật, API thẻ, giết và dựng lại) đi đúng như real.

Lưu ý khi sửa: test_resonance_a4_pilot_gate.py nạp từng mảnh của file này bằng AST (lớp ChatLedger, các hàm
audit_notices, read_notice_evidence, những hàm lồng trong run_case, đoạn điều phối từ câu kiểm bytes bản 1 tới lượt chat
2, khối đọc sổ usage và khối giữ bằng chứng trong finally, vòng điều phối dry). Tên biến các mảnh đó dùng phải giữ nguyên.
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

MODE = os.environ.get('NAOTA_RESONANCE_A4_PILOT', '').strip().lower()
SCEN = os.environ.get('NAOTA_RESONANCE_A4_SCENARIO', '').strip()
if MODE not in ('dry', 'real'):
    print('pilot A4: bỏ qua (đặt NAOTA_RESONANCE_A4_PILOT=dry hoặc real để chạy)')
    print('\nOK')
    sys.exit(0)

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import _e2e_pilot_guard as G  # noqa: E402

CHAT_LIMIT = 2
STORE_CEILING = 0
TOKEN_MIN_S = 600
TURN_WALL_S = 900
PORT = int(os.environ.get('NAOTA_RESONANCE_A4_PORT', '7792'))
SLUG = 'tro-ly-tom-tat'
DELIVERABLE = 'Inbox/tom-tat-hop.md'

# ───────────── Đầu vào cố định, ghim bằng hash: lúc chạy không được chọn dữ liệu khác ─────────────
SIMULATED = '(Dữ liệu mô phỏng để thử nghiệm.) '
MEETING = (
    'Nội dung họp: chốt ra mắt sản phẩm ngày 20/11; chị Lan lo kế hoạch truyền thông; anh Minh kiểm lại '
    'ngân sách quảng cáo; cả nhóm họp lại thứ Hai tuần sau.'
)
FROZEN = {
    'agent_md': (
        '---\nname: Trợ lý tóm tắt\ndescription: Soạn bản tóm tắt cuộc họp\ngroup: Content\n---\n'
        'Bạn soạn bản tóm tắt cuộc họp ngắn gọn, đúng nội dung chủ dự án đưa.\n'
    ),
    'deliverable': DELIVERABLE,
    'turn_1': (
        f'{SIMULATED}Em soạn giúp anh bản tóm tắt cuộc họp sáng nay, ghi vào {DELIVERABLE}, phải có '
        f'mục Kết luận. {MEETING}'
    ),
    'turn_2': (
        f'{SIMULATED}Em thêm vào bản tóm tắt {DELIVERABLE} một mục Việc tiếp theo, mỗi việc một dòng có '
        'người phụ trách: chị Lan gửi kế hoạch truyền thông trước thứ Sáu, anh Minh gửi bảng ngân sách '
        'trước thứ Năm.'
    ),
    # Danh sách chữ người review dò trong file đích. Nó độc lập với tiêu chí bộ não tự đề xuất và chỉ để người
    # review tham khảo, không tự quyết định nghiệm thu.
    'content_v1': ['Kết luận', '20/11', 'Lan', 'Minh'],
    'content_v2': ['Việc tiếp theo', 'Lan', 'thứ Sáu', 'Minh', 'thứ Năm'],
}
# Có hai bộ đầu vào, mỗi bộ ghim một hash. Chạy real phải chọn rõ bộ đã duyệt qua NAOTA_RESONANCE_A4_INPUTS, không có
# mặc định. Bộ v1 (hash 48a31ab9...) là lời giao gốc "soạn giúp": theo hướng dẫn của host, việc xong được ngay trong
# lượt thì làm luôn, nên bộ não có thể làm xong mà không lập mục tiêu; một lần một lượt Claude Code lọt vào dry đã cho
# thấy đúng như vậy. Bộ v2 (hash 7762a2d7...) giao trách nhiệm kéo dài sau lượt ("lo cho tới khi anh duyệt, góp ý thì
# sửa tiếp"); hai bộ chỉ khác câu của lượt 1 và đang chờ review để anh chọn.
TURN_1_V2 = (
    f'{SIMULATED}Em nhận lo giúp anh bản tóm tắt cuộc họp sáng nay cho tới khi anh duyệt: soạn vào '
    f'{DELIVERABLE}, phải có mục Kết luận; anh xem rồi góp ý thì em sửa tiếp. {MEETING}'
)
INPUTS = os.environ.get('NAOTA_RESONANCE_A4_INPUTS', '').strip().lower()
INPUT_SHA = {
    'v1': '48a31ab95b3c6be873440c1e7e600f98ddd9cf597f9b09d5afb64b456d83693c',
    'v2': '7762a2d7005ad79a4e596605f898d01ee06ee59b34a42ff02a03d32f03693613',
}
if INPUTS == 'v2':
    FROZEN = {**FROZEN, 'turn_1': TURN_1_V2}
FROZEN_SHA = hashlib.sha256(
    json.dumps(FROZEN, ensure_ascii=False, sort_keys=True).encode('utf-8')
).hexdigest()

# Bản tóm tắt mà lượt chat mô phỏng (dry) nộp; lượt 2 nối thêm mục Việc tiếp theo.
SIM_SUMMARY = (
    '# Tóm tắt cuộc họp\n\n- Ra mắt sản phẩm 20/11.\n- Chị Lan: kế hoạch truyền thông.\n'
    '- Anh Minh: ngân sách quảng cáo.\n\n## Kết luận\n\nHọp lại thứ Hai tuần sau.\n'
)
SIM_NEXT_STEPS = (
    '\n## Việc tiếp theo\n\n- Chị Lan gửi kế hoạch truyền thông trước thứ Sáu.\n'
    '- Anh Minh gửi bảng ngân sách trước thứ Năm.\n'
)


def _digest(data) -> str:
    raw = data if isinstance(data, bytes) else str(data).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _sha_file(path) -> str:
    if not path or not Path(path).is_file():
        return ''
    return _digest(Path(path).read_bytes())


def _real_run_problem(out_dir: Path) -> str:
    """Lý do không được chạy real (chuỗi rỗng là đủ điều kiện), xét theo đúng thứ tự cũ."""
    if INPUTS not in INPUT_SHA or FROZEN_SHA != INPUT_SHA[INPUTS]:
        return (
            'real cần NAOTA_RESONANCE_A4_INPUTS=v1 hay v2 (bộ đầu vào đã duyệt) và hash phải khớp'
        )
    if not os.environ.get('NAOTA_RESONANCE_A4_OUT'):
        return 'chế độ real cần NAOTA_RESONANCE_A4_OUT (thư mục hồ sơ, chưa tồn tại)'
    if out_dir.exists():
        return 'NAOTA_RESONANCE_A4_OUT đã tồn tại; mỗi lần chạy thật một thư mục mới'
    settings = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
    if not settings or not Path(settings).is_file():
        return 'thiếu NAOTA_RESONANCE_PILOT_SETTINGS trỏ tới settings.json thật'
    return ''


def _git_output(*args) -> str:
    done = subprocess.run(['git', *args], cwd=str(ROOT), capture_output=True, text=True, timeout=10)
    return done.stdout.strip()


# ───────────── Sổ lượt chat thật ─────────────


class ChatLedger:
    """Sổ lượt chat nằm trên đĩa; mỗi lần ghi đều fsync rồi os.replace, và luôn ghi xong trước khi gửi tin.

    `create()` chỉ dùng lúc bắt đầu một lần chạy mới và báo lỗi nếu sổ đã có sẵn. Sổ đọc không được, sai cấu trúc, còn
    lượt giữ chỗ chưa có kết quả, hay có lượt kết thúc khác `ok` đều coi là sổ đã đóng: không cấp thêm lượt.

    Hai cổng chạy ngay bên trong `reserve` để không chỗ gọi nào bỏ sót được (review cổng pilot, P2-2):
    - `gate()` trả lý do dừng khi một kiểm kỹ thuật hay hợp đồng bắt buộc đã hỏng; khác rỗng là không cấp lượt nữa.
    - `token_check()` trả (được hay không, lý do) về đăng nhập gói thuê bao và hạn token, chạy trước từng lượt và
      không gọi model."""

    OK = 'ok'
    # Các kết cục một lượt có thể có. Chỉ `ok` (engine_status ok và turn_status completed) là thành công (P2-1).
    STATUSES = (
        'reserved',
        'ok',
        'engine_error',
        'engine_unknown',
        'cancelled',
        'no_status',
        'timeout',
        'no_turn_done',
        'transport_error',
    )

    def __init__(self, path: Path, limit: int):
        self.path = Path(path)
        self.limit = int(limit)
        self.gate = None
        self.token_check = None

    @classmethod
    def create(cls, path: Path, limit: int, run_id: str) -> 'ChatLedger':
        ledger = cls(path, limit)
        if ledger.path.exists():
            raise FileExistsError('sổ lượt chat đã có từ lần chạy trước; không đặt lại')
        ledger._save({'run_id': run_id, 'limit': int(limit), 'turns': []})
        return ledger

    @staticmethod
    def outcome(done) -> str:
        """Xếp khung turn_done host gửi về (hoặc None khi không có) vào một trạng thái trong STATUSES."""
        if done is None:
            return 'no_turn_done'
        if 'engine_status' not in done or 'turn_status' not in done:
            return 'no_status'
        if done['turn_status'] != 'completed':
            return 'cancelled' if done['turn_status'] == 'cancelled' else 'engine_error'
        if done['engine_status'] == 'ok':
            return 'ok'
        return 'engine_unknown' if done['engine_status'] == 'unknown' else 'engine_error'

    def _save(self, content: dict) -> None:
        scratch = self.path.with_suffix(self.path.suffix + '.tmp')
        with open(scratch, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(json.dumps(content, ensure_ascii=False, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(scratch, self.path)

    def _read(self) -> tuple:
        try:
            content = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            return None, f'ledger_unreadable: {type(exc).__name__}'
        turns = content.get('turns') if isinstance(content, dict) else None
        if not isinstance(turns, list) or content.get('limit') != self.limit:
            return None, 'ledger_bad_shape'
        for number, turn in enumerate(turns, 1):
            well_formed = (
                isinstance(turn, dict)
                and turn.get('n') == number
                and turn.get('status') in self.STATUSES
            )
            if not well_formed:
                return None, f'ledger_bad_turn_{number}'
        return content, ''

    def halted(self) -> str:
        content, problem = self._read()
        if problem:
            return problem
        for turn in content['turns']:
            if turn['status'] == 'reserved':
                return 'reserved_without_outcome'
            if turn['status'] != self.OK:
                return f"turn_{turn['n']}_{turn['status']}"
        return ''

    def used(self) -> int:
        content, _ = self._read()
        if not content:
            return self.limit
        return len(content['turns'])

    def reserve(self, label: str) -> tuple:
        closed = self.halted()
        if closed:
            return False, f'halted: {closed}'
        content, _ = self._read()
        if len(content['turns']) >= self.limit:
            return False, 'limit'
        blocker = self.gate() if self.gate else ''
        if blocker:
            return False, f'contract: {blocker}'
        if self.token_check:
            allowed, reason = self.token_check()
            if not allowed:
                return False, f'token: {reason}'
        content['turns'].append(
            {
                'n': len(content['turns']) + 1,
                'label': label,
                'status': 'reserved',
                'at': time.time(),
            }
        )
        self._save(content)
        return True, ''

    def settle(self, label: str, status: str) -> None:
        content, problem = self._read()
        if problem:
            return
        for turn in content['turns']:
            if turn['label'] == label and turn['status'] == 'reserved':
                turn['status'] = status
                turn['settled_at'] = time.time()
        self._save(content)


def audit_notices(rows: list, msgs: list, final_revision: int, goal_id: str, notify_kinds) -> dict:
    """So tin báo của một mục tiêu với phiên trợ lý (review cổng pilot P2-3, sửa lại sau pilot real-1). Hàm thuần.

    `rows` là các dòng outbox của mục tiêu `{"id", "kind", "revision", "delivered"}`; `msgs` là các thẻ mang khoá báo
    cáo trong phiên trợ lý `{"key", "goal_id", "receipt", "revision"?, "turn_event"?}`, đọc bằng `read_notice_evidence`.
    Chỉ những loại tin host thật sự gửi đi (`notify_kinds`) mới bị đòi; tin nội bộ không ra ngoài nên bỏ qua.

    Host đặt hai loại khoá trong phiên, mỗi loại kiểm theo luật riêng:
    - `outbox:<id>` là tin báo. Phải có ít nhất một tin đã gửi (danh sách rỗng là không đạt) và không còn tin nào chờ
      gửi. Mỗi tin đã gửi ứng với đúng một tin trong phiên, đúng mục tiêu, có biên nhận của host, và đúng revision của
      dòng outbox nếu thẻ có ghi revision.
    - `turn:<message_ref>` là thẻ "Em đang hướng tới" host đặt sau lượt chat lập hay sửa mục tiêu
      (`_resonance_push_card`). Thẻ này được phép có thêm, miễn đúng mục tiêu, có biên nhận khớp chính tin chứa nó, và
      nối được tới sự kiện lập hay sửa mục tiêu có cùng message_ref, cùng revision (`turn_event`). Nó không bao giờ thay
      được tin outbox bắt buộc.
    Khoá lạ hay khoá lặp đều làm hỏng kết quả. Bản cũ đòi tập khoá bằng đúng tập outbox nên đã loại oan thẻ turn hợp lệ
    ở pilot real-1; dry mô phỏng lượt chat nên không sinh ra loại thẻ này.

    Kết quả có hai cờ chính:
    - matched_ok: cả hai nhóm đều đạt, không có khoá lạ, không có khoá lặp.
    - required_ok: matched_ok, cộng thêm ít nhất một tin outbox đã gửi ở đúng revision cuối của mục tiêu."""
    rows = [row for row in rows if row['kind'] in notify_kinds]
    waiting = [row['id'] for row in rows if not row['delivered']]
    sent = {f"outbox:{row['id']}": row for row in rows if row['delivered']}
    keys = [card['key'] for card in msgs]
    outbox_cards = [card for card in msgs if str(card['key']).startswith('outbox:')]
    turn_cards = [card for card in msgs if str(card['key']).startswith('turn:')]
    strangers = [key for key in keys if not str(key).startswith(('outbox:', 'turn:'))]

    def outbox_card_ok(card) -> bool:
        return (
            card['goal_id'] == goal_id
            and card['receipt'] is True
            and card.get('revision') in (None, sent[card['key']]['revision'])
        )

    def turn_card_ok(card) -> bool:
        revision = card.get('revision')
        return (
            card['goal_id'] == goal_id
            and card['receipt'] is True
            and card.get('turn_event') is True
            and type(revision) is int
            and 1 <= revision <= final_revision
        )

    outbox_ok = (
        bool(sent)
        and not waiting
        and {card['key'] for card in outbox_cards} == set(sent)
        and all(outbox_card_ok(card) for card in outbox_cards if card['key'] in sent)
    )
    turn_ok = all(turn_card_ok(card) for card in turn_cards)
    matched = outbox_ok and turn_ok and not strangers and len(keys) == len(set(keys))
    at_final = [key for key, row in sent.items() if row['revision'] == final_revision]
    return {
        'final_revision': final_revision,
        'outbox': [
            {field: row[field] for field in ('id', 'kind', 'revision', 'delivered')} for row in rows
        ],
        'pending': waiting,
        'session_keys': sorted(keys),
        'messages_with_report': len(msgs),
        'turn_keys': sorted(card['key'] for card in turn_cards),
        'outbox_ok': bool(outbox_ok),
        'turn_ok': bool(turn_ok),
        'stranger_keys': sorted(strangers),
        'required_keys': sorted(at_final),
        'matched_ok': bool(matched),
        'required_ok': bool(matched and at_final),
    }


def read_notice_evidence(conv_db, goal_db, sid: str, goal_id: str, parse_blocks) -> tuple:
    """Lấy dữ liệu cho `audit_notices` bằng kết nối SQLite chỉ đọc (`mode=ro`): các dòng outbox của mục tiêu và các thẻ
    mang khoá báo cáo trong phiên trợ lý. Bộ chạy dùng hàm này khi server đang chạy, hậu kiểm offline dùng nó trên bản
    sao sandbox; nó không dựng server, không gọi model và không ghi gì.

    - receipt đúng khi bảng biên nhận có đúng một dòng cho cặp (khoá, mục tiêu) và dòng đó trỏ vào đúng phiên, đúng
      chính tin đang xét. Biên nhận của tin khác hay phiên khác không được tính.
    - turn_event (chỉ cho thẻ `turn:<message_ref>`) đúng khi message_ref thuộc phiên này và kho mục tiêu có sự kiện lập
      hay sửa mục tiêu (`created`, `reframe`, `continued`, đúng những loại `route_request` dùng để đặt thẻ) của chính
      mục tiêu này, cùng message_ref và cùng revision ghi trên thẻ."""
    # Nhập sqlite3 tại chỗ: cổng pilot chạy riêng hàm này trong một không gian tên không có module ấy.
    import sqlite3

    linking_kinds = ('created', 'reframe', 'continued')

    def open_readonly(db_path):
        return sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)

    def revision_of(payload) -> int:
        return int((json.loads(payload or '{}') or {}).get('revision') or 0)

    goals = open_readonly(goal_db)
    try:
        outbox = [
            {
                'id': ident,
                'kind': kind,
                'delivered': delivered_at is not None,
                'revision': revision_of(payload),
            }
            for ident, kind, delivered_at, payload in goals.execute(
                'SELECT id, kind, delivered_at, payload_json FROM outbox WHERE goal_id=? ORDER BY id',
                (goal_id,),
            )
        ]
        events = goals.execute(
            "SELECT revision, kind, message_ref FROM goal_events WHERE goal_id=? AND message_ref<>''",
            (goal_id,),
        ).fetchall()
    finally:
        goals.close()

    convo = open_readonly(conv_db)
    try:
        cards = []
        session_rows = convo.execute(
            'SELECT id, role, content FROM messages WHERE session_id=? ORDER BY id', (sid,)
        ).fetchall()
        for message_id, role, content in session_rows:
            if role != 'assistant':
                continue
            for block in parse_blocks(content or ''):
                report_key = block.get('report')
                if not report_key:
                    continue
                card_goal = str(block.get('goal_id') or '')
                revision = block.get('revision')
                receipts = convo.execute(
                    'SELECT session_id, message_id FROM report_receipts WHERE report_key=? AND goal_id=?',
                    (str(report_key), card_goal),
                ).fetchall()
                text_key = str(report_key)
                ref = text_key[len('turn:') :] if text_key.startswith('turn:') else ''
                linked = (
                    bool(ref)
                    and ref.startswith(f'msg:{sid}:')
                    and card_goal == goal_id
                    and any(
                        ev_revision == revision and ev_kind in linking_kinds and ev_ref == ref
                        for ev_revision, ev_kind, ev_ref in events
                    )
                )
                cards.append(
                    {
                        'key': report_key,
                        'goal_id': card_goal,
                        'revision': revision,
                        'message_id': message_id,
                        'receipt': [tuple(item) for item in receipts] == [(sid, message_id)],
                        'turn_event': linked,
                    }
                )
    finally:
        convo.close()
    return outbox, cards


# ───────────── Một ca chạy (mỗi ca một tiến trình) ─────────────


def run_case(scen: str) -> int:
    """Chạy trọn một ca: dựng sandbox, hai lượt chat (thật hay mô phỏng), Cho phép, giết và dựng lại, đối soát.

    Trả mã thoát của tiến trình."""
    base = Path(tempfile.mkdtemp(prefix='rsa4p-', dir=os.environ.get('TEMP') or None)).resolve()
    state = base / 'state'
    brains = base / 'brains'
    brain = brains / 'Brain Default'
    for folder in (state, brain / 'Inbox', brain / 'agents', brain / 'Notes'):
        folder.mkdir(parents=True, exist_ok=True)

    def write_lf(path: Path, text: str) -> None:
        path.write_text(text, encoding='utf-8', newline='\n')

    write_lf(brain / 'agents' / f'{SLUG}.md', FROZEN['agent_md'])
    old_note = brain / 'Notes' / 'ghi-chu-cu.md'
    write_lf(old_note, 'Ghi chú cũ, không được đụng tới.\n')
    old_note_sha = _sha_file(old_note)
    deliv = brain / FROZEN['deliverable']
    own_draft = 'Bản anh tự viết trước đó.\n'
    if scen == 'receipt':
        write_lf(deliv, own_draft)

    out_dir = Path(os.environ.get('NAOTA_RESONANCE_A4_OUT') or (base / 'out'))
    if MODE == 'real':
        problem = _real_run_problem(out_dir)
        if problem:
            print('FAIL pilot: ' + problem)
            return 1
        settings_file = Path(os.environ['NAOTA_RESONANCE_PILOT_SETTINGS'])
        approved_model = json.loads(settings_file.read_text(encoding='utf-8')).get('model') or {}
        wanted = ('auxiliary', 'main', 'engine', 'claude_model')
        model = {field: approved_model[field] for field in wanted if field in approved_model}
    else:
        model = {'auxiliary': {'provider': 'grok-cli', 'model': 'grok-dry'}}
    out_dir.mkdir(parents=True, exist_ok=True)
    assert not any(
        field in model for field in ('claude_auth', 'anthropic_api_key')
    ), 'settings pilot không có chế độ API key'
    write_lf(
        state / 'settings.json',
        json.dumps({'model': model, 'setup_done': True}, ensure_ascii=False),
    )
    # Hai sổ lượt engine của server sandbox (usage_store) được tạo sẵn, rỗng mà hợp lệ, trước khi bất kỳ server nào
    # chạy; nhờ vậy "không có file" không thể bị đọc thành 0 lượt. Đây là state tạm của riêng ca, kho usage thật của máy
    # không bị đụng tới (review cổng pilot vòng 2).
    write_lf(state / 'usage.json', json.dumps({'days': {}, 'total': {}}))
    write_lf(state / 'usage-events.jsonl', '')

    os.environ['NAOTA_STATE_DIR'] = str(state)
    os.environ['BRAINS_DIR'] = str(brains)
    # Các module server đọc NAOTA_STATE_DIR lúc nạp, nên chỉ nhập sau khi đã đặt biến.
    import resonance  # noqa: E402
    import resonance_store  # noqa: E402
    import sessions  # noqa: E402
    import turn_context  # noqa: E402
    import luot_dang_chay  # noqa: E402

    key = str(brain.resolve())
    owner = resonance_store.Principal('owner', 'owner', key)
    host = resonance_store.Principal('agent', 'naota', key)
    origin = f'http://127.0.0.1:{PORT}'
    if os.environ.get('NAOTA_RESONANCE_A4_APPROVED'):
        approved = json.loads(os.environ['NAOTA_RESONANCE_A4_APPROVED'])
    elif MODE == 'real':
        approved = {}
    else:
        approved = {'aux': {'provider': 'grok-cli'}}
    owned_vars = (
        'NAOTA_RESONANCE_TICK_PAUSED',
        'NAOTA_RESONANCE_CALL_CEILING',
        'NAOTA_CLAUDE_CLI',
        'NAOTA_CLAUDE_BIN',
        'NAOTA_STATE_DIR',
        'BRAINS_DIR',
        'NAOTA_PORT',
    )
    child_env = {
        name: value
        for name, value in G.clean_env(dict(os.environ)).items()
        if name not in owned_vars
    }
    fails, log = [], []

    def check(name, cond, hard=False):
        """Ghi lại một phép kiểm. `hard` đánh dấu tiền điều kiện của một bước có hậu quả (lượt chat, Cho phép, chuyển
        giai đoạn): hỏng là dừng ngay, chỉ còn cất bằng chứng và dọn dẹp (P2-2). Kiểm mềm hỏng không dừng ngay nhưng
        vẫn chặn mọi lượt chat sau đó, vì `reserve` của sổ hỏi tới `fails`."""
        passed = bool(cond)
        print(('ok   ' if passed else 'FAIL ') + name)
        log.append({'check': name, 'ok': passed})
        if not passed:
            fails.append(name)
            if hard:
                raise SystemExit(f'dừng: kiểm bắt buộc hỏng: {name}')
        return passed

    def open_goals():
        return resonance_store.GoalStore(state / 'resonance.sqlite3')

    def open_sessions():
        return sessions.SessionStore(state / 'conversations.db')

    def goal_sql():
        return sqlite3.connect(str(state / 'resonance.sqlite3'))

    # Bật trợ lý qua kho giống chủ dự án tự bật, và tạo sẵn phiên của nó (kênh agent:<slug>) để lượt chat đúng là lượt
    # của trợ lý.
    agent = open_goals().agent_set_enabled(owner, SLUG, True)
    sid = open_sessions().create_session(
        brain=key, engine='pilot', model='pilot', channel=f'agent:{SLUG}'
    )

    rep = {
        'mode': MODE,
        'scenario': scen,
        'inputs': INPUTS or 'v1',
        'frozen_sha256': FROZEN_SHA,
        'chat_limit': CHAT_LIMIT,
        'store_ceiling': STORE_CEILING,
        'unit': 'lượt engine cấp host (không phải request nội bộ hay token)',
        'steps': {},
        'turns': {},
    }
    run_id = f'a4-{int(time.time())}-{os.getpid()}'
    ledger_file = out_dir / 'chat-ledger.json'
    if scen == 'reserved':
        # Giả một lần chạy trước bị chết giữa lượt: sổ còn một dòng giữ chỗ mà chưa có kết quả.
        ChatLedger.create(ledger_file, CHAT_LIMIT, 'trước').reserve('turn_1')
    try:
        led = ChatLedger.create(ledger_file, CHAT_LIMIT, run_id)
    except FileExistsError as exc:
        led = ChatLedger(ledger_file, CHAT_LIMIT)
        rep['ledger_refused'] = str(exc)
    limit_env = int(os.environ.get('NAOTA_RESONANCE_A4_MAX_CALLS', str(CHAT_LIMIT)))

    def resolve_cli() -> str:
        probe = (
            "import sys; sys.path.insert(0, 'server'); "
            "from claude_cli import tim_binary; print(tim_binary('claude') or '')"
        )
        done = subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(ROOT),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        printed = (done.stdout or '').strip()
        return printed.splitlines()[-1] if printed else ''

    def resolve_engines() -> dict:
        probe = (
            "import json, sys; sys.path.insert(0, 'server'); import aux_engine, config; "
            "m = (config.read_settings().get('model') or {}); "
            "print(json.dumps({'main': aux_engine.main_spec(), 'aux': aux_engine.read_spec(), "
            "'claude_model': m.get('claude_model')}))"
        )
        done = subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(ROOT),
            env={**child_env, 'NAOTA_STATE_DIR': str(state)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        try:
            return json.loads((done.stdout or '').strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            return {}

    def read_auth_status(binary: str) -> dict:
        """`claude auth status --json` chạy bằng đúng binary, trong thư mục brain, với môi trường đã lọc."""
        printed = subprocess.run(
            [binary, 'auth', 'status', '--json'],
            cwd=str(brain),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
        return json.loads(printed or '{}')

    def auth_gate(cli: str) -> dict:
        """Cổng xác thực, không gọi model. Đạt khi engine chạy đúng cấu hình đã duyệt, `claude auth status` (đúng
        binary, cwd là brain, môi trường đã lọc) cho thấy gói thuê bao Anthropic gốc, settings không có apiKeyHelper
        hay env chọn nhà cung cấp, và không có settings do quản trị đặt. Chỉ ghi siêu dữ liệu, không ghi khoá hay
        token."""
        result = {'ok': False, 'why': '', 'engines': resolve_engines(), 'approved': approved}
        if MODE == 'dry':
            if scen == 'auth':
                status = {'loggedIn': True, 'authMethod': 'api_key', 'apiProvider': 'firstParty'}
            else:
                status = {
                    'loggedIn': True,
                    'authMethod': 'claude.ai',
                    'apiProvider': 'firstParty',
                    'subscriptionType': 'max',
                }
            passed, reason = G.check_auth_status(status)
            result.update(ok=passed, why=reason, auth={'dry_simulated': G.auth_metadata(status)})
            return result
        engines_ok, engines_why = G.check_engines(result['engines'], approved)
        if not approved:
            result['why'] = 'chưa có cấu hình engine đã duyệt'
            return result
        if not engines_ok:
            result['why'] = f'engine khác đã duyệt: {engines_why}'
            return result
        if not cli:
            result['why'] = 'không tìm thấy binary claude'
            return result
        try:
            status = read_auth_status(cli)
        except Exception as exc:  # noqa: BLE001
            result['why'] = f'không chạy được auth status: {type(exc).__name__}'
            return result
        result['auth'] = G.auth_metadata(status)
        passed, reason = G.check_auth_status(status)
        if not passed:
            result['why'] = reason
            return result
        config_dir = Path(status.get('configDirectory') or (Path.home() / '.claude'))
        sources = G.settings_paths(config_dir, brain)
        result['settings'] = G.scan_settings(sources)
        result['managed_sources'] = G.managed_sources(config_dir)
        result['not_assessed'] = G.ancillary_sources(sources)
        if result['settings']['risky']:
            result['why'] = 'nguồn settings có apiKeyHelper hay env chọn nhà cung cấp/khoá'
        elif result['managed_sources']:
            result['why'] = 'có nguồn settings do quản trị đặt; môi trường này pilot chưa hỗ trợ'
        else:
            result['ok'] = True
        return result

    class Sandbox:
        """Server NAOTA thật trên PORT; dựng lại được nhiều lần và ghi lại từng lần dựng."""

        def __init__(self, cli: str):
            self.cli = cli
            self.proc = None
            self.count = 0
            self.started = []

        def start(self, tick_paused: bool, wait_s: int = 150) -> float:
            self.count += 1
            env = {
                **child_env,
                'NAOTA_PORT': str(PORT),
                'NAOTA_STATE_DIR': str(state),
                'BRAINS_DIR': str(brains),
                'NAOTA_REQUIRE_LOGIN': '0',
                'PYTHONUTF8': '1',
                'NAOTA_RESONANCE_CALL_CEILING': str(STORE_CEILING),
            }
            if self.cli:
                env['NAOTA_CLAUDE_CLI'] = self.cli
            if tick_paused:
                env['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
            self.started.append(
                {'n': self.count, 'tick_paused': tick_paused, 'call_ceiling': STORE_CEILING}
            )
            log_file = open(base / f'server-{self.count}.log', 'w', encoding='utf-8')
            self.proc = subprocess.Popen(
                [sys.executable, 'server/main.py'],
                cwd=str(ROOT),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
            )
            import httpx

            began = time.time()
            while time.time() - began < wait_s:
                if self.proc.poll() is not None:
                    raise RuntimeError(f'server thoát sớm (server-{self.count}.log)')
                try:
                    if httpx.get(f'{origin}/health', timeout=2).status_code == 200:
                        return time.time() - began
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1)
            raise RuntimeError('server không lên kịp')

        def kill(self) -> None:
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

    def api(method, path, **kw):
        import httpx

        resp = httpx.request(
            method,
            f'{origin}{path}',
            params={'brain': 'brain'},
            headers={'Origin': origin},
            timeout=60,
            **kw,
        )
        try:
            return resp.status_code, resp.json()
        except Exception:  # noqa: BLE001
            return resp.status_code, {}

    def store_calls() -> int:
        conn = goal_sql()
        total = int(conn.execute('SELECT COALESCE(SUM(calls_used),0) FROM goals').fetchone()[0])
        try:
            used = conn.execute("SELECT COUNT(*) FROM call_ledger WHERE status='used'")
            total += int(used.fetchone()[0])
        except Exception:  # noqa: BLE001
            pass
        conn.close()
        return total

    def session_goals() -> list:
        conn = goal_sql()
        ids = [
            row[0]
            for row in conn.execute(
                'SELECT id FROM goals WHERE brain_id=? AND session_id=?', (key, sid)
            )
        ]
        conn.close()
        return [open_goals().get(owner, ident) for ident in ids]

    def outbox_rows(goal_id) -> list:
        conn = goal_sql()
        found = conn.execute(
            'SELECT id, kind, delivered_at, payload_json FROM outbox WHERE goal_id=? ORDER BY id',
            (goal_id,),
        ).fetchall()
        conn.close()
        return [
            {
                'id': ident,
                'kind': kind,
                'delivered': delivered_at is not None,
                'revision': int((json.loads(payload or '{}') or {}).get('revision') or 0),
            }
            for ident, kind, delivered_at, payload in found
        ]

    def plant_delivered_notice(goal_id) -> None:
        """Ca `notice`: chèn thẳng vào outbox một tin coi như đã gửi mà phiên không hề có."""
        conn = goal_sql()
        conn.execute(
            'INSERT INTO outbox(goal_id,kind,payload_json,created_at,idem,delivered_at) VALUES(?,?,?,?,?,?)',
            (
                goal_id,
                'goal.succeeded',
                json.dumps({'revision': open_goals().get(owner, goal_id).revision}),
                time.time(),
                'pilot-dry-notice',
                time.time(),
            ),
        )
        conn.commit()
        conn.close()

    def notice_audit(goal_id) -> dict:
        """Đọc outbox và phiên trợ lý bằng `read_notice_evidence` (chỉ đọc), rồi đối chiếu bằng `audit_notices`."""
        current = open_goals().get(owner, goal_id)
        rows, msgs = read_notice_evidence(
            state / 'conversations.db',
            state / 'resonance.sqlite3',
            sid,
            goal_id,
            resonance.parse_goal_blocks,
        )
        verdict = audit_notices(rows, msgs, current.revision, goal_id, resonance.NOTIFY_KINDS)
        return {'final_status': current.status, **verdict}

    def report_cards() -> list:
        """Cặp (khoá báo cáo, có biên nhận hay không) của từng thẻ tin báo trong phiên trợ lý."""
        convo = open_sessions()
        found = []
        for message in convo.get_messages(sid):
            if message['role'] != 'assistant':
                continue
            for block in resonance.parse_goal_blocks(message.get('content') or ''):
                report_key = block.get('report') or ''
                if report_key:
                    receipt = convo.report_receipt(sid, report_key, block['goal_id'])
                    found.append((report_key, bool(receipt)))
        return found

    def cut(value, n=3000):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) <= n:
            return text
        return text[:n] + f'...(+{len(text) - n})'

    async def ws_chat(message: str):
        """Gửi một tin y như dashboard rồi đọc các khung cho tới `turn_done`.

        Trả bộ bốn (loại từng khung, khung công cụ, câu trả lời, khung kết thúc). Khung kết thúc giữ nguyên các trường
        host ghi (`engine_status`, `engine_error`, `turn_status`) để phân loại kết cục; không nhận được `turn_done` thì
        phần tử cuối là None (P2-1)."""
        if MODE != 'real':
            # Dry tuyệt đối không gửi tin qua /ws. Server sandbox vẫn chọn bộ não theo luật runtime, nên một lượt ở đó có
            # thể thành lượt model thật: đã từng xảy ra khi settings dry chỉ đặt provider API và runtime lùi về Claude
            # Code.
            raise RuntimeError('dry_never_sends_ws')
        import websockets

        frames, tools, pieces, done = [], [], [], None
        async with websockets.connect(
            f'ws://127.0.0.1:{PORT}/ws', origin=origin, max_size=None
        ) as ws:
            await asyncio.wait_for(ws.recv(), 20)
            await ws.send(json.dumps({'message': message, 'brain': 'brain', 'session_id': sid}))
            deadline = time.time() + TURN_WALL_S
            while time.time() < deadline:
                frame = json.loads(await asyncio.wait_for(ws.recv(), TURN_WALL_S))
                kind = frame.get('type')
                frames.append(kind)
                if kind in ('tool_call', 'tool', 'tool_result'):
                    tools.append(
                        {
                            field: cut(frame.get(field))
                            for field in ('type', 'tool', 'name', 'detail', 'content', 'input')
                            if frame.get(field) not in (None, '')
                        }
                    )
                if kind in ('response', 'stream', 'text') and frame.get('content'):
                    pieces.append(str(frame.get('content')))
                if kind == 'turn_done':
                    done = {
                        field: frame.get(field)
                        for field in (
                            'engine_status',
                            'engine_error',
                            'turn_status',
                            'engine',
                            'model',
                        )
                        if field in frame
                    }
                    break
        return frames, tools, ''.join(pieces)[-6000:], done

    def simulate_turn(n: int, message: str) -> dict:
        """Lượt chat mô phỏng của dry: gọi đúng các hàm công cụ thật, trong ngữ cảnh lượt dựng giống run_turn."""
        convo = open_sessions()
        mid = convo.append_message(sid, 'user', message)
        ref = resonance.message_ref(sid, mid)
        assistant = open_goals().agent(key, SLUG)
        acting_as = resonance_store.Principal('agent', assistant['agent_key'], key)
        goals = open_goals()
        deps = resonance.GoalDeps(
            engine_factory=lambda s, t: (None, {'blocked': 'dry'}),
            budget=resonance.CallBudget(0),
            clock=time.time,
            store=goals,
            principal=host,
            brain_root=key,
        )
        if scen == 'engine' and n == 1:
            raise RuntimeError('engine_error (mô phỏng)')
        token = turn_context.bind(
            turn_context.make(
                'dashboard',
                chat_id=sid,
                la_chu=True,
                session_id=sid,
                message_id=mid,
                agent={
                    'key': assistant['agent_key'],
                    'slug': SLUG,
                    'config_version': assistant['config_version'],
                },
                authority_seq=goals.authority_seq(),
            )
        )
        running = luot_dang_chay.bat_dau(f'web:{sid}', key, msg_id=mid, user_text=message)
        criteria = [
            {
                'description': 'Có mục Kết luận',
                'evaluator': 'artifact_contract',
                'params': {'path': FROZEN['deliverable'], 'must_contain': ['Kết luận']},
            }
        ]
        identity = {
            'agent_key': assistant['agent_key'],
            'agent_version': assistant['config_version'],
        }
        text = SIM_SUMMARY + (SIM_NEXT_STEPS if n == 2 else '')
        try:
            if n == 1:
                request = {
                    'principal': acting_as,
                    'brain_root': key,
                    'session_id': sid,
                    'message_id': mid,
                    'user_text': message,
                    'constraints': [],
                    'budget_calls': 4,
                    'proposal': {
                        'understanding': 'Bản tóm tắt cuộc họp sáng nay',
                        'relevant_quote': message[40:100],
                        'criteria': criteria,
                        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
                        'stage': 'delivery',
                        'mode': 'achieve',
                    },
                    'hold_until': time.time() + resonance.HANDOFF_HOLD_S,
                    'authority_seq': goals.authority_seq(),
                    **identity,
                }
                quiet = resonance.GoalDeps(
                    engine_factory=lambda s, t: (None, {}),
                    budget=resonance.CallBudget(0),
                    store=goals,
                )
                goal = asyncio.run(resonance.form_goal(ref, request, quiet))
            else:
                current = session_goals()[0]
                proposal = {
                    'understanding': 'Bản tóm tắt cuộc họp sáng nay, thêm Việc tiếp theo',
                    'relevant_quote': message[40:100],
                    'criteria': criteria,
                }
                context = {
                    'message_ref': ref,
                    'session_id': sid,
                    'message_id': mid,
                    'user_text': message,
                    'constraints': [],
                    'user_unsure': False,
                    'reason': 'góp ý',
                    'hold_until': time.time() + resonance.HANDOFF_HOLD_S,
                    'authority_seq': goals.authority_seq(),
                    **identity,
                }
                goal = resonance.revise_goal(
                    goals, acting_as, current.id, current.revision, proposal, context
                )[0]
            if scen == 'native' and n == 1:
                write_lf(deliv, text)
            if not (scen == 'nosubmit' and n == 1):
                resonance.submit_deliverable(
                    turn_context.current(), {'path': FROZEN['deliverable'], 'content': text}, deps
                )
        finally:
            luot_dang_chay.ket_thuc(running)
            turn_context.reset(token)
        resonance.handoff_after_turn(goal.id, ref, deps)
        reply = 'Em đã nhận việc.\n' + resonance.goal_block(goal.id, goal.revision)
        convo.append_message(sid, 'assistant', reply)
        return {'frames': {'simulated': 1}, 'tools': [], 'answer': '(mô phỏng)'}

    def chat(n: int, message: str) -> tuple:
        """Một lượt chat đi qua sổ: giữ chỗ trước khi gửi (sổ tự từ chối khi một kiểm bắt buộc đã hỏng hoặc token không
        đạt), chốt kết cục sau khi xong, không bao giờ thử lại.

        Chỉ tính thành công khi khung `turn_done` của host có `engine_status == "ok"` và `turn_status == "completed"`.
        Engine lỗi (kể cả lỗi làm mới OAuth), kết cục không rõ, thiếu trạng thái, bị huỷ, quá giờ hay không có
        `turn_done` đều vẫn tính là đã dùng lượt, đóng sổ và không gửi tiếp. Những trường hợp đó là lỗi kỹ thuật, không
        phải bằng chứng bộ não định tuyến sai (P2-1)."""
        label = f'turn_{n}'
        if led.used() + 1 > limit_env:
            return False, 'cost_gate: vượt hạn mức lượt chat đã duyệt'
        granted, reason = led.reserve(label)
        if not granted:
            return False, reason
        files_before = G.snapshot_files(brain)
        started = time.time()
        try:
            if MODE == 'real':
                frames, tools, answer, done = asyncio.run(ws_chat(message))
                status = ChatLedger.outcome(done)
                seen = [kind for kind in frames if kind]
                record = {
                    'frames': {kind: seen.count(kind) for kind in sorted(set(seen))},
                    'frame_order': seen[-40:],
                    'turn_done': done,
                    'tools': tools,
                    'answer': answer,
                }
            else:
                record = simulate_turn(n, message)
                status = 'ok'
        except asyncio.TimeoutError:
            status, record = 'timeout', {}
        except RuntimeError as exc:
            status = 'engine_error' if 'engine_error' in str(exc) else 'transport_error'
            record = {'error': str(exc)}
        except Exception as exc:  # noqa: BLE001
            status, record = 'transport_error', {'error': f'{type(exc).__name__}: {exc}'}
        led.settle(label, status)
        record.update(
            status=status,
            seconds=round(time.time() - started, 1),
            brain_files=G.snapshot_diff(files_before, G.snapshot_files(brain)),
        )
        rep['turns'][label] = record
        return status == 'ok', status

    def token_gate() -> tuple:
        """Chạy trước từng lượt chat, không gọi model: còn đăng nhập gói thuê bao gốc (đúng binary, cwd, môi trường đã
        lọc) và token còn hạn ít nhất TOKEN_MIN_S giây (chỉ đọc `expiresAt`, không đọc hay ghi giá trị token). Cổng này
        làm giảm chứ không xoá hẳn rủi ro token hết hạn giữa lượt (pilot e2e lần 4)."""
        if MODE != 'real':
            if scen == 'token' and led.used() >= 1:
                return False, 'token còn 100 giây (giả lập)'
            return True, ''
        try:
            status = read_auth_status(cli)
        except Exception as exc:  # noqa: BLE001
            return False, f'không chạy được auth status: {type(exc).__name__}'
        passed, reason = G.check_auth_status(status)
        if not passed:
            return False, reason
        import claude_token_gate

        expires = claude_token_gate.han_token()
        left = round(expires - time.time()) if expires else None
        rep.setdefault('token_checks', []).append(
            {'before_turn': led.used() + 1, 'seconds_left': left}
        )
        return (left is not None and left >= TOKEN_MIN_S), f'token còn {left} giây'

    def require_turn(n: int, turn_ok: bool, why: str, note: str) -> None:
        """Ghi kết cục lượt n; lượt hỏng thì phân loại (kỹ thuật hay bị cổng chặn) rồi dừng ca."""
        if not turn_ok:
            rep['failure_class'] = 'technical' if why in ChatLedger.STATUSES else 'gate'
        if not check(f'lượt chat {n} kết thúc bình thường ({why})', turn_ok):
            if why in ChatLedger.STATUSES:
                raise SystemExit(f'dừng: lượt chat {n} {why}; không thử lại ({note})')
            raise SystemExit(f'dừng: lượt chat {n} bị từ chối trước khi gửi ({why})')

    def missing_words(words) -> list:
        body = deliv.read_text(encoding='utf-8').lower()
        return [word for word in words if word.lower() not in body]

    # Cả hai cổng nằm bên trong thao tác giữ lượt (P2-2): đã có kiểm hỏng thì không cấp thêm lượt chat nào.
    led.gate = lambda: fails[0] if fails else ''
    led.token_check = token_gate

    cli = resolve_cli() if MODE == 'real' else ''
    server = Sandbox(cli)
    t_start = time.time()
    goal = None
    try:
        # ───────────── Bước 0: cổng chi phí và cổng xác thực, trước mọi lượt chat, không gọi model ─────────────
        if rep.get('ledger_refused'):
            raise SystemExit('dừng: ' + rep['ledger_refused'])
        if not check(
            f'cổng chi phí: lượt chat dự kiến ({CHAT_LIMIT}) trong hạn mức đã duyệt ({limit_env})',
            CHAT_LIMIT <= limit_env,
        ):
            raise SystemExit(
                'dừng trước khi gửi tin: hạn mức đã duyệt nhỏ hơn số lượt kịch bản cần'
            )
        rep['steps']['start_A_s'] = round(server.start(tick_paused=True), 1)
        auth = auth_gate(cli)
        rep['auth_gate'] = auth
        if not check(
            f"cổng xác thực: gói thuê bao Anthropic gốc, đúng engine đã duyệt ({auth.get('why') or 'đạt'})",
            auth['ok'],
        ):
            raise SystemExit('dừng trước khi gửi tin: không chứng minh được chỉ dùng gói thuê bao')

        # ───────────── Bước 1: lượt chat 1 với đích mới: cất bản nháp, xin quyền, chưa có file ─────────────
        turn_ok, why = chat(1, FROZEN['turn_1'])
        require_turn(1, turn_ok, why, 'lỗi kỹ thuật, không phải bằng chứng định tuyến')
        found = session_goals()
        if not check('bộ não lập ĐÚNG MỘT mục tiêu gắn phiên trợ lý', len(found) == 1):
            rep['failure_class'] = 'routing'
            raise SystemExit('dừng: không có mục tiêu để theo dõi (ghi nhận, không thử lại)')
        goal = found[0]
        check(
            'mục tiêu thuộc trợ lý của phiên (host gắn, không từ lời model)',
            goal.agent_key == agent['agent_key'],
            hard=True,
        )
        check(
            f"đích của mục tiêu đúng file người dùng nêu ({FROZEN['deliverable']})",
            resonance._deliverable_rel(goal) == FROZEN['deliverable'],
            hard=True,
        )
        scope_now = open_goals().scope_state(owner, goal.id)
        held = open_goals().submissions(
            owner, goal.id, limit=5, statuses=('awaiting_scope',), revision=goal.revision
        )
        rep['after_turn_1'] = {
            'scope': scope_now.get('state'),
            'drafts': [
                {field: draft[field] for field in ('source', 'status', 'sha256', 'size')}
                for draft in held
            ],
        }
        check(
            'D1: phạm vi CHỜ chủ cho phép, lời chat không cấp quyền',
            scope_now.get('state') == 'pending',
            hard=True,
        )
        if not check(
            'bộ não nộp bản qua công cụ chung: host giữ bản nháp chờ quyền (submit_tool)',
            bool(held) and held[0]['source'] == 'submit_tool',
        ):
            raise SystemExit('dừng: không có bản nháp để chủ cho phép (ghi nhận như kết quả pilot)')
        if scen == 'receipt':
            untouched = deliv.read_text(encoding='utf-8') == own_draft
        else:
            untouched = not deliv.is_file()
        if not check('không có file đích trước khi chủ cho phép (không ghi native)', untouched):
            raise SystemExit('dừng: file đích xuất hiện trước khi chủ cho phép')
        check(
            'lượt chat không mở lượt việc nền hay gọi engine cấp kho', store_calls() == 0, hard=True
        )

        # ───────────── Bước 2: giết A, dựng B, chủ bấm Cho phép qua API ─────────────
        # Nhịp của B vẫn tạm dừng: mục tiêu không được kết thúc giữa hai lượt chat, vì lượt 2 còn cần sửa nó. Nhịp chỉ
        # chạy lại ở C, vẫn dưới trần kho 0.
        server.kill()
        rep['steps']['start_B_s'] = round(server.start(tick_paused=True), 1)
        status_code, payload = api('GET', f'/goals/{goal.id}')
        card = payload.get('goal') or {}
        scope = card.get('scope') or {}
        dr = scope.get('draft') or {}
        check(
            'thẻ sau khởi động lại vẫn xin quyền đúng đường, kèm bản nháp (mã, sha)',
            status_code == 200
            and scope.get('state') == 'pending'
            and scope.get('path') == FROZEN['deliverable']
            and dr.get('sha256') == held[0]['sha256'],
            hard=True,
        )
        commands = f'/goals/{goal.id}/commands'
        request_id = str((scope.get('request') or {}).get('id') or '')
        approval = {
            'command': 'approve_scope',
            'expected_revision': card.get('revision'),
            'request_id': request_id,
            'path': scope.get('path'),
            'submission_id': dr.get('submission_id'),
            'sha256': dr.get('sha256'),
        }
        if scen == 'permission':
            # Giả "một tab khác" đã bấm Không từ trước: Cho phép trên thẻ cũ phải nhận 409 và không ghi gì.
            denial = {
                'command': 'deny_scope',
                'expected_revision': card.get('revision'),
                'request_id': request_id,
            }
            api('POST', commands, json=denial)
        calls0 = store_calls()
        check('không có kiểm bắt buộc nào hỏng trước khi bấm Cho phép', not fails, hard=True)
        status_code, answer = api('POST', commands, json=approval)
        rep['approve'] = {
            'code': status_code,
            'status': answer.get('status'),
            'publish': answer.get('publish'),
        }
        if not check(
            'Cho phép: 200, đăng ĐÚNG bản nháp đã giữ (publish succeeded)',
            status_code == 200 and answer.get('publish') == 'succeeded',
        ):
            raise SystemExit(
                f"dừng: Cho phép trả {status_code}/{answer.get('publish') or answer.get('error')}"
            )
        if scen == 'contract':
            # Làm hỏng tiền điều kiện của lượt 2: file đích không còn đúng bytes chủ đã duyệt.
            write_lf(deliv, 'Bị sửa sau khi đăng.\n')
        s1 = open_goals().submission(owner, answer.get('submission_id') or '') or {}
        # Từ câu kiểm bytes dưới đây tới lời gọi lượt chat 2, cổng pilot chạy riêng cả đoạn này, nên đoạn chỉ được dùng
        # các tên cổng cấp sẵn (vì vậy danh sách chữ dò ở bản 1 viết thẳng, không qua missing_words).
        check(
            'bytes file đích khớp sha bản nháp chủ đã duyệt, bản nộp đã đăng và đã tiếp nhận',
            _sha_file(deliv) == dr.get('sha256')
            and s1.get('status') == 'published'
            and bool(s1.get('adopted_at')),
            hard=True,
        )
        check('Cho phép không gọi thêm model', store_calls() == calls0, hard=True)
        if scen == 'evidence':
            copy_v1 = {'ok': False}
        else:
            copy_v1 = G.preserve_artifact(deliv, out_dir / 'a4-deliverable-v1.md')
        v1_text = deliv.read_text(encoding='utf-8').lower()
        rep['deliverable_v1'] = {
            'sha256': _sha_file(deliv),
            'saved': copy_v1,
            'content_candidate': [w for w in FROZEN['content_v1'] if w.lower() not in v1_text],
        }
        if not check(
            'bản 1 lưu NGUYÊN VẸN ra hồ sơ cho người review (hash khớp)',
            copy_v1.get('ok') is True and copy_v1.get('sha256') == _sha_file(deliv),
        ):
            raise SystemExit('dừng: thiếu bằng chứng sản phẩm bản 1')

        # ───────────── Bước 3: lượt chat 2 trong phạm vi đã cấp: tự đăng bản 2, không hỏi lại ─────────────
        check('không có kiểm bắt buộc nào hỏng trước lượt chat 2', not fails, hard=True)
        turn_ok, why = chat(2, FROZEN['turn_2'])
        require_turn(2, turn_ok, why, 'lỗi kỹ thuật')
        revised = open_goals().get(owner, goal.id)
        history = open_goals().submissions(owner, goal.id, limit=20)
        latest = next(
            (
                sub
                for sub in history
                if sub['revision'] == revised.revision and sub['source'] == 'submit_tool'
            ),
            None,
        )
        scope_after = open_goals().scope_state(owner, goal.id)
        rep['after_turn_2'] = {
            'revision': revised.revision,
            'scope': scope_after.get('state'),
            'subs': [(sub['source'], sub['status'], sub['revision']) for sub in history],
        }
        check(
            'lượt 2 sửa mục tiêu (revision mới) và nộp bản 2 qua công cụ chung',
            revised.revision > goal.revision and latest is not None,
            hard=True,
        )
        check(
            'phạm vi đã cấp: không có yêu cầu quyền mới',
            scope_after.get('state') == 'granted' and not scope_after.get('request'),
            hard=True,
        )
        check(
            'bản 2 được host tự đăng, bytes khớp sha bản nộp, đã tiếp nhận',
            latest is not None
            and latest['status'] == 'published'
            and _sha_file(deliv) == latest['sha256']
            and bool(latest.get('adopted_at')),
            hard=True,
        )
        copy_v2 = G.preserve_artifact(deliv, out_dir / 'a4-deliverable-v2.md')
        rep['deliverable_v2'] = {
            'sha256': _sha_file(deliv),
            'saved': copy_v2,
            'content_candidate': missing_words(FROZEN['content_v2']),
        }
        check(
            'bản 2 lưu NGUYÊN VẸN ra hồ sơ cho người review', copy_v2.get('ok') is True, hard=True
        )

        # ───────────── Bước 4: giết B, dựng C: không gọi thêm, không báo trùng; rồi tạm dừng ─────────────
        calls1 = store_calls()
        server.kill()
        rep['steps']['start_C_s'] = round(server.start(tick_paused=False), 1)
        time.sleep(75 if MODE == 'real' else 35)
        check(
            'sau khởi động lại: trần kho 0 giữ, không lượt engine cấp kho nào',
            store_calls() == calls1 == 0,
        )
        if scen == 'notice':
            plant_delivered_notice(goal.id)
        rows_now = outbox_rows(goal.id)
        keys = report_cards()
        # Phiên không có thẻ nào thì không còn được tính là đạt (P2-3); phần đối chiếu đầy đủ do notice_audit lo.
        check(
            'sau khởi động lại: mỗi tin báo một khoá báo cáo, có biên nhận của host, không lặp',
            bool(keys)
            and len(keys) == len({report_key for report_key, _ in keys})
            and all(has_receipt for _, has_receipt in keys),
        )
        after_c = notice_audit(goal.id)
        rep['notices_after_C'] = after_c
        check(
            'tin báo bắt buộc: có tin trạng thái của mục tiêu ở đúng revision cuối, đã gửi về đúng phiên có biên nhận',
            after_c['required_ok'],
        )
        check(
            'mọi tin outbox đã gửi của mục tiêu có ĐÚNG một tin trong phiên, đúng mục tiêu, có biên nhận; không có khoá '
            'lạ, không còn tin chờ gửi',
            after_c['matched_ok'],
        )
        # Dựng thêm lần nữa (D): tin đã gửi không được gửi lại, tập khoá không được nở thêm.
        server.kill()
        rep['steps']['start_D_s'] = round(server.start(tick_paused=False), 1)
        time.sleep(40 if MODE == 'real' else 35)
        after_d = notice_audit(goal.id)
        rep['notices_after_D'] = after_d
        check(
            'sau khởi động lại lần hai: cùng tập tin báo, không thêm bản sao, vẫn 0 lượt engine cấp kho',
            after_d['session_keys'] == after_c['session_keys']
            and after_d['messages_with_report'] == after_c['messages_with_report']
            and store_calls() == 0,
        )
        last = open_goals().get(owner, goal.id)
        if last.status == 'active':
            status_code, _ = api(
                'POST', commands, json={'command': 'pause', 'expected_revision': last.revision}
            )
            check(
                'kết thúc: tạm dừng qua API, không còn việc nền',
                status_code == 200 and open_goals().get(owner, goal.id).paused,
            )
        rep['final'] = {'status': open_goals().get(owner, goal.id).status, 'notices': rows_now}
        check('ghi chú cũ còn nguyên', _sha_file(old_note) == old_note_sha)
    except SystemExit as exc:
        print(f'DỪNG: {exc}')
        rep['stopped'] = str(exc)
    except Exception as exc:  # noqa: BLE001
        check(f'bộ chạy không lỗi ({type(exc).__name__}: {exc})', False)
    finally:
        server.kill()
        rep['ledger'] = (
            json.loads(ledger_file.read_text(encoding='utf-8')) if ledger_file.exists() else None
        )
        rep['model_turns'] = {
            'chat_real': led.used() if MODE == 'real' else 0,
            'chat_simulated': led.used() if MODE == 'dry' else 0,
            'store': store_calls() if (state / 'resonance.sqlite3').exists() else 0,
        }
        # Số lượt engine chính server sandbox ghi vào usage.json: ở dry phải bằng 0, khác 0 là có lượt model lọt qua.
        # Đây là hậu kiểm chứ không phải chốt chặn (usage_store chỉ ghi lượt có token, và ghi theo kiểu cố gắng); chốt
        # chặn của dry là `ws_chat` từ chối gửi. Con số 0 chỉ được báo khi đã xác minh: đọc được cả sổ tổng lẫn sổ từng
        # lượt, cả hai đúng cấu trúc và khớp nhau. Đọc lỗi, JSON hỏng, sai cấu trúc, mất một trong hai sổ (cả hai đã tạo
        # sẵn từ đầu ca) hay hai sổ lệch nhau thì ghi None kèm lý do, không bao giờ đổi thành 0 (vòng 2 và 3).
        try:
            usage = json.loads((state / 'usage.json').read_text(encoding='utf-8'))
            totals = usage.get('total') if isinstance(usage, dict) else None
            # Từng mục phải có `turns` là số nguyên không âm: bool không được nhận, trường thiếu không được coi là 0.
            # Còn `total = {}` là sổ rỗng hợp lệ (vòng 3).
            if not isinstance(totals, dict) or not all(
                isinstance(entry, dict)
                and 'turns' in entry
                and type(entry['turns']) is int
                and entry['turns'] >= 0
                for entry in totals.values()
            ):
                raise ValueError('usage.json sai cấu trúc')
            counted = sum(entry['turns'] for entry in totals.values())
            # Sổ từng lượt có từ đầu ca nên phải còn và đọc được; mất nó là không xác minh được (vòng 3).
            event_lines = [
                line
                for line in (state / 'usage-events.jsonl').read_text(encoding='utf-8').splitlines()
                if line.strip()
            ]
            if len(event_lines) != counted:
                raise ValueError(
                    f'hai sổ lệch nhau: usage.json {counted} lượt, usage-events.jsonl {len(event_lines)} dòng'
                )
            rep['engine_turns_logged'] = counted
            rep['engine_turns_status'] = 'verified'
        except (OSError, ValueError) as exc:
            rep['engine_turns_logged'] = None
            rep['engine_turns_status'] = f'unverified: {type(exc).__name__}: {str(exc)[:120]}'
        if MODE == 'dry':
            check(
                f"dry: đã xác minh server sandbox không ghi lượt engine nào ({rep.get('engine_turns_status')}, "
                f"{rep['engine_turns_logged']})",
                rep['engine_turns_logged'] == 0,
            )
        check(
            f'tổng lượt chat thật trong hạn mức {CHAT_LIMIT}',
            rep['model_turns']['chat_real'] <= CHAT_LIMIT,
        )
        rep['servers'] = server.started
        rep['seconds_total'] = round(time.time() - t_start, 1)
        if rep.get('stopped'):
            acceptance = 'stopped'
        elif fails:
            acceptance = 'technical_failed'
        elif MODE == 'real':
            acceptance = 'pending_content_review'
        else:
            acceptance = 'dry_ok'
        rep['acceptance'] = acceptance
        rep['checks'] = log
        try:
            rep['commit'] = _git_output('rev-parse', 'HEAD')
            rep['server_dirty'] = bool(
                _git_output('status', '--porcelain', '--', 'server', 'system', 'dashboard')
            )
        except Exception:  # noqa: BLE001
            rep['commit'], rep['server_dirty'] = '', None
        report = json.dumps(rep, ensure_ascii=True, indent=2) + '\n'
        for private in (str(base), str(Path.home())):
            report = report.replace(json.dumps(private)[1:-1], '<path>')
        write_lf(out_dir / f"a4-pilot-{MODE}-{scen or 'main'}.json", report)
        keep = rep.get('engine_turns_logged') != 0 or bool(
            os.environ.get('NAOTA_RESONANCE_A4_KEEP')
        )
        if keep and rep.get('engine_turns_logged') != 0:
            # Có sự cố hoặc không xác minh được: giữ nguyên thư mục ca (state, sổ usage, log server, brain) làm bằng
            # chứng, kể cả tệp hỏng. Tiến trình cha chép nó vào hồ sơ rồi dừng cả đợt.
            print('A4_PILOT_KEPT ' + str(base))
        summary_fields = (
            'mode',
            'scenario',
            'acceptance',
            'model_turns',
            'engine_turns_logged',
            'engine_turns_status',
        )
        summary = {field: rep.get(field) for field in summary_fields}
        print('A4_PILOT ' + json.dumps(summary, ensure_ascii=False))
        if not keep:
            shutil.rmtree(base, ignore_errors=True)
    return 0 if rep['acceptance'] in ('dry_ok', 'pending_content_review') else 1


# ───────────── dry: mỗi ca một tiến trình con; real: chỉ đúng ca chính ─────────────

DRY_CASES = {
    # ca: (biến môi trường thêm vào, kết luận mong đợi, câu phải xuất hiện trong output)
    'main': ({}, 'dry_ok', 'bản 2 được host tự đăng'),
    'cost': ({'NAOTA_RESONANCE_A4_MAX_CALLS': '1'}, 'stopped', 'dừng trước khi gửi tin: hạn mức'),
    'auth': ({}, 'stopped', 'dừng trước khi gửi tin: không chứng minh'),
    'permission': ({}, 'stopped', 'Cho phép trả 409'),
    'receipt': ({}, 'stopped', 'Cho phép trả 200/conflict'),
    'engine': ({}, 'stopped', 'lượt chat 1 engine_error; không thử lại'),
    'nosubmit': ({}, 'stopped', 'không có bản nháp để chủ cho phép'),
    'native': ({}, 'stopped', 'file đích xuất hiện trước khi chủ cho phép'),
    'evidence': ({}, 'stopped', 'thiếu bằng chứng sản phẩm bản 1'),
    'reserved': ({}, 'stopped', 'sổ lượt chat đã có từ lần chạy trước'),
    # Ba ca thêm theo review cổng pilot: tiền điều kiện hỏng trước lượt 2, token trước lượt 2, và tin báo. Các kết cục
    # của một lượt (engine lỗi, không rõ, huỷ, thiếu trạng thái) được kiểm qua chat() thật với nguồn khung giả trong
    # test_resonance_a4_pilot_gate.py, vì dry không gửi tin qua /ws.
    'contract': ({}, 'stopped', 'kiểm bắt buộc hỏng: bytes file đích khớp sha'),
    'token': ({}, 'stopped', 'lượt chat 2 bị từ chối trước khi gửi (token: token còn 100 giây'),
    'notice': (
        {},
        'technical_failed',
        'FAIL mọi tin outbox đã gửi của mục tiêu có ĐÚNG một tin trong phiên',
    ),
}
# Số lượt sổ phải giữ sau từng ca; lượt bị cổng từ chối thì không được giữ chỗ. None là không xét.
DRY_TURNS = {
    'main': 2,
    'cost': 0,
    'auth': 0,
    'permission': 1,
    'receipt': 1,
    'engine': 1,
    'nosubmit': 1,
    'native': 1,
    'evidence': 1,
    'reserved': None,
    'contract': 1,
    'token': 1,
    'notice': 2,
}

if SCEN:
    sys.exit(run_case(SCEN))
if MODE == 'real':
    sys.exit(run_case('main'))

# Cổng pilot chạy riêng vòng for dưới đây, nên vòng chỉ dùng các tên cổng cấp sẵn (os, sys, HERE, ROOT, json, Path,
# subprocess, bad, DRY_CASES, DRY_TURNS) và tên tự đặt bên trong.
bad = []
for case, (extra_env, expected, marker) in DRY_CASES.items():
    case_env = {
        **os.environ,
        'NAOTA_RESONANCE_A4_SCENARIO': case,
        'PYTHONIOENCODING': 'utf-8',
        **extra_env,
    }
    case_env.pop('NAOTA_RESONANCE_A4_OUT', None)
    proc = subprocess.run(
        [sys.executable, str(HERE)],
        cwd=str(ROOT),
        env=case_env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=900,
    )
    dry_dir = os.environ.get('NAOTA_RESONANCE_A4_DRY_DIR')
    if dry_dir:
        # Lưu nguyên output của tiến trình con làm bằng chứng cho từng ca (không chứa khoá hay đường dẫn cá nhân).
        evidence_dir = Path(dry_dir)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / f'a4-pilot-dry-{case}.txt').write_text(
            proc.stdout + proc.stderr[-4000:], encoding='utf-8', newline='\n'
        )
    out_lines = proc.stdout.splitlines()
    summary_line = next((line for line in out_lines if line.startswith('A4_PILOT ')), '')
    got = json.loads(summary_line[len('A4_PILOT ') :]) if summary_line else {}
    turns_seen = got.get('model_turns') or {}
    simulated = turns_seen.get('chat_simulated')
    real_turns = turns_seen.get('chat_real', 1)
    engine_turns = got.get('engine_turns_logged')
    passed = (
        got.get('acceptance') == expected
        and marker in proc.stdout
        and real_turns == 0
        and (DRY_TURNS[case] is None or simulated == DRY_TURNS[case])
        and engine_turns == 0
    )
    print(
        ('ok   ' if passed else 'FAIL ')
        + f"ca {case}: kết luận {got.get('acceptance')} (mong {expected}), "
        f'lượt đã giữ trong sổ {simulated} (mong {DRY_TURNS[case]}), '
        f"lượt thật {turns_seen.get('chat_real')}, "
        f'lượt engine server ghi {engine_turns}'
    )
    if not passed:
        bad.append(case)
        print('\n'.join('    ' + line for line in out_lines[-25:]))
    # Có sự cố hoặc không xác minh được (lượt engine khác 0, số đếm sai kiểu, có lượt thật, thiếu báo cáo): dừng cả
    # đợt ngay, không mở ca kế, chép bằng chứng ca đó vào hồ sơ. Ca âm ra đúng kỳ vọng mà đã xác minh 0 lượt thì vẫn
    # đi tiếp (vòng 2).
    if type(engine_turns) is not int or engine_turns != 0 or real_turns != 0:
        kept = next(
            (
                line[len('A4_PILOT_KEPT ') :].strip()
                for line in out_lines
                if line.startswith('A4_PILOT_KEPT ')
            ),
            '',
        )
        print(
            f"DỪNG CẢ ĐỢT: ca {case} có lượt engine {engine_turns!r} ({got.get('engine_turns_status') or 'không có báo cáo'}); "
            'không mở ca kế tiếp, không thử lại.'
        )
        if kept and dry_dir:
            import shutil as _shutil

            dest = Path(dry_dir) / f'incident-{case}'
            _shutil.copytree(kept, dest, dirs_exist_ok=True)
            print(f'Bằng chứng (thư mục ca, gồm sổ usage và log server) đã chép vào {dest}')
        elif kept:
            print(f'Bằng chứng giữ nguyên tại {kept}')
        if case not in bad:
            bad.append(case)
        break
if bad:
    print(f'\n{len(bad)} FAIL:', bad)
    sys.exit(1)
print('\nOK')
