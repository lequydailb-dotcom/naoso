"""Nơi lưu dữ liệu của bộ quyết định "bot có nên nói trong nhóm không".

Là một file SQLite (chế độ WAL) trong thư mục state, không bao giờ lên git. Mọi bảng tách theo
`bot_id`, nhiều bảng tách thêm theo `chat_id`:

  - `decisions`: từng lần quyết định, kể cả lần bot im. Trước đây tin bị loại sớm không để lại dấu
    vết gì, nên lỗi "gọi tên bot mà bot im" không có cách nào dò ra.
  - `cases`: tình huống đã có nhãn (chủ dạy, hoặc model viết lúc khởi tạo). Trước mỗi quyết định,
    bộ quyết định tìm những ca giống nhất ở đây.
  - `watches`: theo dõi phản ứng của người trong nhóm sau một quyết định, để gắn nhãn cho nó.
  - `threshold_offsets`, `role_profiles`, `lessons`: những gì bot học được về từng cuộc chat và về
    vai của nó.

Đây là chữ khách nhắn, nên: chỉ ghi khi chủ bật tính năng cho bot (xem `chatbot_reply_policy`),
mỗi đoạn chữ cắt còn 400 ký tự, dòng chưa có nhãn giữ 14 ngày, ca có nhãn giữ 180 ngày, xoá bot
là xoá hết dòng của bot, và `forget()` phục vụ nút "quên hết".

Chỉ dùng thư viện chuẩn. Mỗi lời gọi mở một kết nối ngắn (SQLite mở rất nhanh), nên không phải lo
chuyện dùng chung kết nối giữa các luồng.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import config as cfgmod

TEXT_MAX = 400
UNLABELED_KEEP_S = 14 * 86400
LABELED_KEEP_S = 180 * 86400
MAX_CASES_PER_BOT = 500
MAX_CASES_PER_CHAT = 200
MAX_LESSONS = 15
OFFSET_LIMIT = 0.25
OFFSET_HALF_LIFE_S = 14 * 86400
# Sau ngần này lần ghi thì tự dọn dữ liệu quá hạn một lượt.
PURGE_EVERY = 400
OPEN_QUESTION_KEEP_S = 86400

_lock = threading.RLock()
_write_count = 0
# Các file kho đã tạo bảng trong tiến trình này, để không chạy lại schema mỗi lần mở.
_initialised: set = set()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, msg_id TEXT, ts REAL NOT NULL,
  text TEXT, sender TEXT, sender_id TEXT, sender_role TEXT, address_level TEXT, signals_json TEXT,
  candidate INTEGER NOT NULL DEFAULT 0, verdict TEXT NOT NULL, score REAL, threshold REAL,
  reason TEXT, mode TEXT, silence_code TEXT,
  label TEXT, label_weight REAL, label_ts REAL);
CREATE INDEX IF NOT EXISTS idx_dec_bot_ts ON decisions(bot_id, ts);
CREATE INDEX IF NOT EXISTS idx_dec_chat_ts ON decisions(bot_id, chat_id, ts);
CREATE TABLE IF NOT EXISTS cases(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bot_id TEXT NOT NULL, chat_id TEXT, ts REAL NOT NULL, text TEXT, tokens TEXT,
  features_json TEXT, correct_verdict TEXT NOT NULL, reason TEXT,
  source TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1.0, origin_case_id INTEGER, decision_id INTEGER);
CREATE INDEX IF NOT EXISTS idx_cases_bot ON cases(bot_id, ts);
CREATE TABLE IF NOT EXISTS watches(
  decision_id INTEGER PRIMARY KEY, bot_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  expires_ts REAL NOT NULL, messages_left INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_watch_chat ON watches(bot_id, chat_id);
CREATE TABLE IF NOT EXISTS role_profiles(
  bot_id TEXT PRIMARY KEY, generated_text TEXT, agent_hash TEXT, updated_ts REAL);
CREATE TABLE IF NOT EXISTS threshold_offsets(
  bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, offset REAL NOT NULL, updated_ts REAL NOT NULL,
  PRIMARY KEY(bot_id, chat_id));
CREATE TABLE IF NOT EXISTS lessons(
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, text TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_lessons_bot ON lessons(bot_id, ts);
CREATE TABLE IF NOT EXISTS tuning(
  bot_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, updated_ts REAL NOT NULL,
  PRIMARY KEY(bot_id, key));
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL,
  review_id TEXT, op TEXT NOT NULL, target TEXT, before_json TEXT, after_json TEXT, reason TEXT,
  evidence_json TEXT, status TEXT NOT NULL, status_ts REAL);
CREATE INDEX IF NOT EXISTS idx_changes_bot ON changes(bot_id, ts);
CREATE TABLE IF NOT EXISTS review_state(bot_id TEXT PRIMARY KEY, last_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS open_questions(
  bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, addressee TEXT NOT NULL, asked_ts REAL NOT NULL,
  asked_by TEXT NOT NULL, answer_key TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(bot_id, chat_id, addressee));
"""

# Cột thêm vào sau khi bảng đã phát hành. `CREATE TABLE IF NOT EXISTS` không sửa bảng có sẵn, nên
# kho cũ cần thêm bằng tay. Mỗi câu chạy một lần mỗi tiến trình; báo cột đã có là chuyện bình thường.
_ADDED_COLUMNS = ("ALTER TABLE lessons ADD COLUMN source TEXT NOT NULL DEFAULT ''",)

# Chữ đệm tiếng Việt (đã bỏ dấu) không mang nghĩa khi so hai câu.
_FILLER_WORDS = frozenset(
    'la va cua thi cho voi nhe a oi da co khong roi ma nay kia the thoi vay nhi nha'.split()
)
_WORD = re.compile(r'[^\W_]+', re.U)

# Mọi bảng có cột bot_id, theo thứ tự delete_bot xoá.
_BOT_TABLES = (
    'decisions',
    'cases',
    'watches',
    'role_profiles',
    'threshold_offsets',
    'lessons',
    'tuning',
    'changes',
    'review_state',
    'open_questions',
)
_CLEAR_LABEL = 'label=NULL, label_weight=NULL, label_ts=NULL'


def db_path() -> Path:
    return Path(cfgmod.STATE_DIR) / 'chatbot_reply_policy.sqlite3'


def _store_exists() -> bool:
    return db_path().exists()


def _prepare(con: sqlite3.Connection) -> None:
    con.execute('PRAGMA journal_mode=WAL')
    con.executescript(_SCHEMA)
    for statement in _ADDED_COLUMNS:
        with contextlib.suppress(sqlite3.OperationalError):  # cột đã có
            con.execute(statement)
    try:
        _repair_inferred_labels(con)
    except sqlite3.Error as exc:
        # Dọn nhãn hỏng không được làm kho không mở được.
        print(
            f'[reply policy store] label clean-up skipped: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )


@contextlib.contextmanager
def _conn():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Nhóm đông thì mỗi tin gọi kho nhiều lần, nên chỉ tạo bảng ở lần mở đầu tiên của mỗi file.
    # File bị xoá khi máy chủ đang chạy thì tạo lại.
    needs_schema = str(path) not in _initialised or not path.exists()
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        if needs_schema:
            _prepare(con)
            _initialised.add(str(path))
        yield con
        con.commit()
    finally:
        con.close()


def _rows(sql: str, args=()) -> List[dict]:
    with _lock, _conn() as con:
        return [dict(row) for row in con.execute(sql, args).fetchall()]


def _first(sql: str, args=()) -> Optional[dict]:
    with _lock, _conn() as con:
        row = con.execute(sql, args).fetchone()
    return None if row is None else dict(row)


def _run(sql: str, args=()) -> int:
    with _lock, _conn() as con:
        return con.execute(sql, args).rowcount


def _count(con: sqlite3.Connection, sql: str, args=()) -> int:
    return int(con.execute(sql, args).fetchone()[0])


def _insert_sql(table: str, columns: tuple, verb: str = 'INSERT') -> str:
    marks = ','.join('?' * len(columns))
    return f'{verb} INTO {table}({", ".join(columns)}) VALUES({marks})'


def _cut(s: Any, n: int = TEXT_MAX) -> str:
    return str(s or '')[:n]


def _limit(value, top: int = 500) -> int:
    return max(1, min(int(value), top))


def tokens_of(text: str) -> List[str]:
    """Các từ đã chuẩn hoá (bỏ dấu, chữ thường, bỏ chữ đệm, không trùng) để so độ giống hai câu."""
    import chatbot_grounding

    plain = chatbot_grounding._bo_dau(str(text or '')).lower()
    words: List[str] = []
    for word in _WORD.findall(plain):
        if len(word) >= 2 and word not in _FILLER_WORDS and word not in words:
            words.append(word)
    return words


# Gọi với (bot_id, chat_id) sau khi một quyết định được ghi hoặc sửa. Hòm thư hiển thị các quyết định
# này (vì sao bot im, bộ lọc "khách đang chờ") nhưng chúng nằm ngoài kho hội thoại, nên nhật ký thay
# đổi của kho đó không thấy: `inbox_live` gán hàm này để báo các trang đang mở của cuộc chat. Kho
# không bao giờ tự gán.
on_change: Optional[Callable[[str, str], None]] = None


def _changed(bot_id: Any, chat_id: Any) -> None:
    hook = on_change
    if hook is None:
        return
    try:
        hook(str(bot_id or ''), str(chat_id or ''))
    except Exception as exc:  # noqa: BLE001 - trang vẫn tự làm mới theo nhịp an toàn của nó
        print(f'[reply policy store] change hook: {type(exc).__name__}: {exc}', file=sys.stderr)


def _note_write(now: float) -> None:
    """Đếm lần ghi; cứ PURGE_EVERY lần thì dọn một lượt, nên kho tự giữ hạn mà không cần vòng nền."""
    global _write_count
    _write_count += 1
    if _write_count % PURGE_EVERY:
        return
    with contextlib.suppress(Exception):  # dọn hỏng không được làm hỏng việc ghi
        purge(now)


# ---- quyết định ----
_DECISION_COLUMNS = (
    'bot_id',
    'chat_id',
    'msg_id',
    'ts',
    'text',
    'sender',
    'sender_id',
    'sender_role',
    'address_level',
    'signals_json',
    'candidate',
    'verdict',
    'score',
    'threshold',
    'reason',
    'mode',
    'silence_code',
)


def log_decision(rec: dict, now: Optional[float] = None) -> int:
    """Ghi một quyết định và trả về id của nó. Chữ cắt còn 400 ký tự."""
    if now is None:
        now = time.time()
    with _lock, _conn() as con:
        signals = json.dumps(rec.get('signals') or {}, ensure_ascii=False)[:2000]
        values = (
            str(rec.get('bot_id') or ''),
            str(rec.get('chat_id') or ''),
            _cut(rec.get('msg_id'), 80),
            float(rec.get('ts') or now),
            _cut(rec.get('text')),
            _cut(rec.get('sender'), 120),
            _cut(rec.get('sender_id'), 80),
            _cut(rec.get('sender_role'), 12),
            _cut(rec.get('address_level'), 12),
            signals,
            1 if rec.get('candidate') else 0,
            str(rec.get('verdict') or 'silent'),
            rec.get('score'),
            rec.get('threshold'),
            _cut(rec.get('reason'), 200),
            _cut(rec.get('mode'), 10),
            _cut(rec.get('silence_code'), 40),
        )
        new_id = int(con.execute(_insert_sql('decisions', _DECISION_COLUMNS), values).lastrowid)
    _note_write(now)
    _changed(rec.get('bot_id'), rec.get('chat_id'))
    return new_id


def get_decision(decision_id: int) -> Optional[dict]:
    return _first('SELECT * FROM decisions WHERE id=?', (int(decision_id),))


def recent_decisions(
    bot_id: str, limit: int = 100, chat_id: str = '', only_silent: bool = False
) -> List[dict]:
    conditions = ['bot_id=?']
    args: list = [str(bot_id)]
    if chat_id:
        conditions.append('chat_id=?')
        args.append(str(chat_id))
    if only_silent:
        conditions.append("verdict='silent'")
    args.append(_limit(limit or 100))
    where = ' AND '.join(conditions)
    return _rows(f'SELECT * FROM decisions WHERE {where} ORDER BY id DESC LIMIT ?', args)


def last_decision(bot_id: str, chat_id: str) -> Optional[dict]:
    """Quyết định GẦN NHẤT của bot trong một cuộc chat; hòm thư dùng để giải thích vì sao bot im
    dưới tin cuối của khách. Kho chưa có thì trả None và KHÔNG tạo file."""
    if not _store_exists():
        return None
    row = _first(
        'SELECT * FROM decisions WHERE bot_id=? AND chat_id=? ORDER BY id DESC LIMIT 1',
        (str(bot_id), str(chat_id)),
    )
    return row or None


# Mã im đáng để chủ xem lại: bot ĐÃ tính chuyện nói (tin đã qua bước lọc thô) nhưng rồi im vì chưa
# chắc, vì hết hạn mức, hoặc vì bộ quyết định lỗi. Không gồm `agent_silent` (Agent tự chọn im) và
# các luật cứng (tin rác, tin nhắn cho người khác...).
HESITANT_CODES = (
    'judge_silent',
    'below_threshold',
    'rate_limited',
    'rate_limited_user',
    'policy_error',
)


def hesitant_chats(since_ts: float, limit: int = 200) -> List[tuple]:
    """Các cặp (bot_id, chat_id) mà bot vừa tính nói rồi im, chủ chưa gắn nhãn Đúng/Sai.

    Hòm thư dùng để biết nhóm nào thật sự "cần trả lời": trong nhóm mà bot chỉ nói khi được gọi thì
    khách nhắn sau cùng là bình thường, không phải việc tồn. Bot chưa từng bật tính năng thì kho
    chưa có: trả rỗng và KHÔNG tạo file.
    """
    if not _store_exists():
        return []
    marks = ','.join('?' * len(HESITANT_CODES))
    sql = (
        'SELECT DISTINCT bot_id, chat_id FROM decisions'
        " WHERE candidate=1 AND verdict='silent' AND label IS NULL"
        f' AND ts>=? AND silence_code IN ({marks}) ORDER BY ts DESC LIMIT ?'
    )
    with _lock, _conn() as con:
        found = con.execute(sql, [float(since_ts), *HESITANT_CODES, _limit(limit)]).fetchall()
    return [(str(row['bot_id']), str(row['chat_id'])) for row in found]


# Dọn một lần những nhãn ghi sai trước bản sửa bộ gắn nhãn 1.28.0. Bản sửa chặn nhãn sai MỚI, còn
# nhãn cũ vẫn nằm trong kho và tiếp tục kéo lệch tỉ lệ lỗi, việc tự xem lại và ngưỡng từng cuộc chat.
# Chỉ đụng tới hai loại nhận ra được từ chính dữ liệu trong kho:
#   1. Ca `owner` chỉ được SUY ra từ một tin của chủ (`label:missed` / `label:correct`, trọng số
#      dưới 1.5 của một cú bấm ngón tay thật). Ca đó thành `auto`: hết nặng gấp 100 lần và già đi
#      như các ca khác.
#   2. Nhãn `missed` trên một quyết định im mà chữ của nó là dòng thả cảm xúc. Im trước một trái tim
#      là đúng: bỏ nhãn và các ca của nó, trả lại cho ngưỡng cuộc chat phần nhãn đã lấy (không vượt 0).
# Nhãn `missed` trên tin chữ thật thì để nguyên: kho không phân biệt được chủ thả cảm xúc hay trả lời.
REPAIR_1286_KEY = 'repair:1286'
OWNER_THUMB_WEIGHT = 1.5
# Phần một nhãn `missed` trọng số 1.0 đã trừ vào ngưỡng của cuộc chat (DELTA_MISSED).
MISSED_OFFSET_STEP = 0.05
_REACTION_LINE = re.compile(
    r'^\[[^\]\n]{0,200}?(thả cảm xúc|bỏ cảm xúc|reacted |removed the reaction)', re.I
)


def _faded(offset, updated_ts, now: float) -> float:
    """Độ lệch ngưỡng sau khi nhạt dần theo chu kỳ bán rã OFFSET_HALF_LIFE_S."""
    age = max(0.0, now - float(updated_ts))
    return float(offset) * (0.5 ** (age / OFFSET_HALF_LIFE_S))


def _read_offset(con: sqlite3.Connection, bot_id: str, chat_id: str):
    return con.execute(
        'SELECT offset, updated_ts FROM threshold_offsets WHERE bot_id=? AND chat_id=?',
        (bot_id, chat_id),
    ).fetchone()


def _write_offset(con: sqlite3.Connection, bot_id, chat_id, value: float, now: float) -> None:
    con.execute(
        'INSERT OR REPLACE INTO threshold_offsets(bot_id, chat_id, offset, updated_ts)'
        ' VALUES(?,?,?,?)',
        (str(bot_id), str(chat_id), value, now),
    )


def _repair_inferred_labels(con: sqlite3.Connection, now: Optional[float] = None) -> dict:
    """Chạy một lần cho mỗi kho (đánh dấu bằng một dòng trong `tuning`, bot_id rỗng).

    Trả về những gì đã đổi, hoặc {} nếu đã chạy rồi.
    """
    done = con.execute(
        "SELECT 1 FROM tuning WHERE bot_id='' AND key=?", (REPAIR_1286_KEY,)
    ).fetchone()
    if done:
        return {}
    if now is None:
        now = time.time()
    demoted = con.execute(
        "UPDATE cases SET source='auto' WHERE source='owner'"
        " AND reason IN ('label:missed','label:correct') AND weight<?",
        (OWNER_THUMB_WEIGHT,),
    ).rowcount
    suspects = con.execute(
        'SELECT id, bot_id, chat_id, text, label_weight FROM decisions'
        " WHERE label='missed' AND verdict='silent' AND text LIKE '[%'"
    ).fetchall()
    cleared = 0
    refunds: Dict[tuple, float] = {}
    for row in suspects:
        if not _REACTION_LINE.match(str(row['text'] or '')):
            continue
        decision_id = int(row['id'])
        con.execute(
            "DELETE FROM cases WHERE decision_id=? AND reason='label:missed'", (decision_id,)
        )
        con.execute(f'UPDATE decisions SET {_CLEAR_LABEL} WHERE id=?', (decision_id,))
        chat = (str(row['bot_id']), str(row['chat_id']))
        taken = MISSED_OFFSET_STEP * float(row['label_weight'] or 0.0)
        refunds[chat] = refunds.get(chat, 0.0) + taken
        cleared += 1
    for (bot_id, chat_id), amount in refunds.items():
        stored = _read_offset(con, bot_id, chat_id)
        if not stored:
            continue
        current = _faded(stored['offset'], stored['updated_ts'], now)
        if current < 0:
            con.execute(
                'UPDATE threshold_offsets SET offset=?, updated_ts=? WHERE bot_id=? AND chat_id=?',
                (min(0.0, current + amount), now, bot_id, chat_id),
            )
    con.execute(
        "INSERT OR REPLACE INTO tuning(bot_id, key, value, updated_ts) VALUES('', ?, ?, ?)",
        (REPAIR_1286_KEY, f'demoted={demoted};cleared={cleared}', now),
    )
    if demoted or cleared:
        print(
            f'[reply policy store] #1286 clean-up: {demoted} inferred case(s) no longer count as'
            f' owner-taught, {cleared} wrong `missed` label(s) on reactions removed.',
            file=sys.stderr,
        )
    return {'demoted': demoted, 'cleared': cleared}


def _apply_label(decision_id, label, weight, now, only_unlabeled: bool) -> Optional[dict]:
    sql = 'UPDATE decisions SET label=?, label_weight=?, label_ts=? WHERE id=?'
    if only_unlabeled:
        sql += ' AND label IS NULL'
    with _lock, _conn() as con:
        changed = con.execute(sql, (str(label), float(weight), now, int(decision_id))).rowcount
        if not changed:
            return None
        row = con.execute('SELECT * FROM decisions WHERE id=?', (int(decision_id),)).fetchone()
        return None if row is None else dict(row)


def set_label(
    decision_id: int, label: str, weight: float, now: Optional[float] = None
) -> Optional[dict]:
    """Gắn nhãn cho một quyết định, chỉ MỘT lần: nhãn đầu tiên được giữ, để một cuộc trò chuyện
    dài không lật qua lật lại kết luận về cùng một ca."""
    when = time.time() if now is None else now
    return _apply_label(decision_id, label, weight, when, only_unlabeled=True)


def force_label(
    decision_id: int, label: str, weight: float, now: Optional[float] = None
) -> Optional[dict]:
    """Như `set_label` nhưng ghi đè nhãn cũ: dành cho nhãn của CHỦ (👍/👎), nặng hơn nhãn tự động."""
    when = time.time() if now is None else now
    return _apply_label(decision_id, label, weight, when, only_unlabeled=False)


def last_decisions_in_chat(
    bot_id: str, chat_id: str, since_ts: float, limit: int = 5
) -> List[dict]:
    return _rows(
        'SELECT * FROM decisions WHERE bot_id=? AND chat_id=? AND ts>=? AND candidate=1'
        ' ORDER BY id DESC LIMIT ?',
        (str(bot_id), str(chat_id), float(since_ts), int(limit)),
    )


# ---- theo dõi phản ứng sau quyết định ----
def add_watch(
    decision_id: int, bot_id: str, chat_id: str, expires_ts: float, messages_left: int
) -> None:
    columns = ('decision_id', 'bot_id', 'chat_id', 'expires_ts', 'messages_left')
    values = (int(decision_id), str(bot_id), str(chat_id), float(expires_ts), int(messages_left))
    _run(_insert_sql('watches', columns, 'INSERT OR REPLACE'), values)


def open_watches(bot_id: str, chat_id: str, now: Optional[float] = None) -> List[dict]:
    """Các quyết định của cuộc chat này còn đang được theo dõi, kèm toàn bộ dòng quyết định."""
    if now is None:
        now = time.time()
    with _lock, _conn() as con:
        con.execute('DELETE FROM watches WHERE expires_ts<? OR messages_left<=0', (now,))
        found = con.execute(
            'SELECT d.*, w.expires_ts AS w_expires, w.messages_left AS w_left FROM watches w'
            ' JOIN decisions d ON d.id=w.decision_id'
            ' WHERE w.bot_id=? AND w.chat_id=? AND d.label IS NULL ORDER BY d.id',
            (str(bot_id), str(chat_id)),
        ).fetchall()
        return [dict(row) for row in found]


def tick_watch(decision_id: int) -> None:
    _run(
        'UPDATE watches SET messages_left=messages_left-1 WHERE decision_id=?', (int(decision_id),)
    )


def close_watch(decision_id: int) -> None:
    _run('DELETE FROM watches WHERE decision_id=?', (int(decision_id),))


# ---- các ca đã có nhãn ----
_CASE_COLUMNS = (
    'bot_id',
    'chat_id',
    'ts',
    'text',
    'tokens',
    'features_json',
    'correct_verdict',
    'reason',
    'source',
    'weight',
    'origin_case_id',
    'decision_id',
)


def add_case(
    bot_id: str,
    chat_id: str,
    text: str,
    features: dict,
    correct_verdict: str,
    reason: str,
    source: str,
    weight: float,
    origin_case_id: Optional[int] = None,
    now: Optional[float] = None,
    decision_id: Optional[int] = None,
) -> int:
    """Thêm một ca rồi giữ trần 500 ca mỗi bot, 200 ca mỗi cuộc chat.

    Vượt trần thì bỏ những ca có `trọng số × độ mới` thấp nhất TRONG phạm vi bị vượt; ca do chủ dạy
    được tính nặng gấp 100 nên luôn bị bỏ sau cùng.
    """
    if now is None:
        now = time.time()
    chat = str(chat_id or '')
    with _lock, _conn() as con:
        values = (
            str(bot_id),
            chat,
            now,
            _cut(text),
            ' '.join(tokens_of(text)),
            json.dumps(features or {}, ensure_ascii=False),
            str(correct_verdict),
            _cut(reason, 200),
            str(source),
            float(weight),
            origin_case_id,
            decision_id,
        )
        case_id = int(con.execute(_insert_sql('cases', _CASE_COLUMNS), values).lastrowid)
        _trim_cases(con, str(bot_id), chat, now)
    _note_write(now)
    return case_id


def _case_value(row, now: float) -> float:
    age_days = max(0.0, now - float(row['ts'])) / 86400.0
    owner_bonus = 100.0 if row['source'] == 'owner' else 1.0
    return float(row['weight']) * (0.5 ** (age_days / 30.0)) * owner_bonus


def _trim_cases(con: sqlite3.Connection, bot_id: str, chat_id: str, now: float) -> None:
    scopes = [('bot_id=?', (bot_id,), MAX_CASES_PER_BOT)]
    if chat_id:
        scopes.append(('bot_id=? AND chat_id=?', (bot_id, chat_id), MAX_CASES_PER_CHAT))
    for where, args, cap in scopes:
        total = con.execute(f'SELECT COUNT(*) FROM cases WHERE {where}', args).fetchone()[0]
        excess = total - cap
        if excess <= 0:
            continue
        members = con.execute(
            f'SELECT id, ts, weight, source FROM cases WHERE {where}', args
        ).fetchall()
        weakest = sorted(members, key=lambda row: _case_value(row, now))[:excess]
        for row in weakest:
            con.execute('DELETE FROM cases WHERE id=?', (row['id'],))


def candidate_cases(bot_id: str, limit: int = 600) -> List[dict]:
    return _rows(
        'SELECT * FROM cases WHERE bot_id=? ORDER BY id DESC LIMIT ?', (str(bot_id), int(limit))
    )


def list_cases(bot_id: str, limit: int = 100, offset: int = 0) -> List[dict]:
    return _rows(
        'SELECT * FROM cases WHERE bot_id=? ORDER BY id DESC LIMIT ? OFFSET ?',
        (str(bot_id), _limit(limit), max(0, int(offset))),
    )


def count_cases(bot_id: str, source: str = '') -> int:
    with _lock, _conn() as con:
        if not source:
            return _count(con, 'SELECT COUNT(*) FROM cases WHERE bot_id=?', (str(bot_id),))
        return _count(
            con, 'SELECT COUNT(*) FROM cases WHERE bot_id=? AND source=?', (str(bot_id), source)
        )


def delete_case(bot_id: str, case_id: int) -> bool:
    removed = _run('DELETE FROM cases WHERE id=? AND bot_id=?', (int(case_id), str(bot_id)))
    return removed > 0


def delete_cases_by_decision(bot_id: str, decision_id: int) -> int:
    """Xoá các ca sinh ra từ MỘT quyết định (chủ đổi nhãn hay bấm lại): nhãn của chủ thay thế chứ
    không cộng dồn."""
    return _run(
        'DELETE FROM cases WHERE bot_id=? AND decision_id=?', (str(bot_id), int(decision_id))
    )


def amend_decision(decision_id: int, verdict: str, silence_code: str) -> None:
    """Sửa quyết định cho khớp với điều thật sự xảy ra.

    Bộ quyết định nói `reply` nhưng bước sau (hạn mức, Tiếp quản, Agent tự chọn im) đã chặn, nên
    bot chưa hề nói. Không sửa thì tin kế tiếp sẽ gắn nhãn "đúng" cho một câu bot chưa từng gửi.
    """
    with _lock, _conn() as con:
        con.execute(
            'UPDATE decisions SET verdict=?, silence_code=? WHERE id=?',
            (str(verdict), str(silence_code)[:40], int(decision_id)),
        )
        owner = con.execute(
            'SELECT bot_id, chat_id FROM decisions WHERE id=?', (int(decision_id),)
        ).fetchone()
    if owner is not None:
        _changed(owner['bot_id'], owner['chat_id'])


def delete_cases_by_source(bot_id: str, source: str) -> int:
    return _run('DELETE FROM cases WHERE bot_id=? AND source=?', (str(bot_id), str(source)))


def set_case_weight(case_id: int, weight: float) -> None:
    """Đổi trọng số một ca (ca khởi tạo nhạt dần khi có ca thật). Dưới 0.1 thì xoá luôn."""
    if weight < 0.1:
        _run('DELETE FROM cases WHERE id=?', (int(case_id),))
    else:
        _run('UPDATE cases SET weight=? WHERE id=?', (float(weight), int(case_id)))


# ---- độ lệch ngưỡng theo cuộc chat ----
def _clamp_offset(value: float) -> float:
    return max(-OFFSET_LIMIT, min(OFFSET_LIMIT, value))


def get_offset(bot_id: str, chat_id: str, now: Optional[float] = None) -> float:
    """Độ lệch ngưỡng của cuộc chat, đã nhạt dần về 0 với chu kỳ bán rã 14 ngày từ lần cập nhật."""
    if now is None:
        now = time.time()
    with _lock, _conn() as con:
        stored = _read_offset(con, str(bot_id), str(chat_id))
    if not stored:
        return 0.0
    return _faded(stored['offset'], stored['updated_ts'], now)


def adjust_offset(bot_id: str, chat_id: str, delta: float, now: Optional[float] = None) -> float:
    """Cộng `delta` vào độ lệch hiện tại (đã nhạt dần), giữ trong [-0.25, +0.25]. Trả giá trị mới."""
    if now is None:
        now = time.time()
    value = _clamp_offset(get_offset(bot_id, chat_id, now) + float(delta))
    with _lock, _conn() as con:
        _write_offset(con, bot_id, chat_id, value, now)
    return value


def list_offsets(bot_id: str) -> List[dict]:
    return _rows(
        'SELECT chat_id, offset, updated_ts FROM threshold_offsets WHERE bot_id=?', (str(bot_id),)
    )


# ---- hồ sơ vai và bài học ----
def get_role_profile(bot_id: str) -> Optional[dict]:
    return _first('SELECT * FROM role_profiles WHERE bot_id=?', (str(bot_id),))


def set_role_profile(
    bot_id: str, generated_text: str, agent_hash: str, now: Optional[float] = None
) -> None:
    if now is None:
        now = time.time()
    columns = ('bot_id', 'generated_text', 'agent_hash', 'updated_ts')
    values = (str(bot_id), str(generated_text or '')[:3000], str(agent_hash), now)
    _run(_insert_sql('role_profiles', columns, 'INSERT OR REPLACE'), values)


def add_lesson(bot_id: str, text: str, now: Optional[float] = None, source: str = '') -> bool:
    """Thêm một bài học (bỏ trùng, tối đa 15 dòng, dòng cũ nhất rơi ra). True nếu thật sự thêm."""
    return insert_lesson(bot_id, text, now, source) is not None


def _lesson_ids(con, bot_id: str, keep_id: int, review_only: bool, how_many: int) -> List[int]:
    kind = "source='review'" if review_only else "source!='review'"
    found = con.execute(
        f'SELECT id FROM lessons WHERE bot_id=? AND id!=? AND {kind} ORDER BY id LIMIT ?',
        (bot_id, keep_id, how_many),
    ).fetchall()
    return [row[0] for row in found]


def insert_lesson(
    bot_id: str, text: str, now: Optional[float] = None, source: str = ''
) -> Optional[int]:
    """Như `add_lesson` nhưng trả về id dòng mới (None khi rỗng hoặc trùng).

    `source`: '' là bài học của chủ (dạy trong nhóm, hoặc dòng cũ), 'owner_chat' khi chủ nhờ Naota
    trong chat, 'review' khi việc tự xem lại viết ra. Quá trần thì bài 'review' do máy viết rơi ra
    trước, nên việc tự xem lại không bao giờ đẩy được bài chủ dạy ra ngoài.
    """
    if now is None:
        now = time.time()
    line = ' '.join(str(text or '').split())[:200]
    if not line:
        return None
    fingerprint = ' '.join(tokens_of(line))
    bot = str(bot_id)
    with _lock, _conn() as con:
        existing = con.execute('SELECT text FROM lessons WHERE bot_id=?', (bot,)).fetchall()
        if any(' '.join(tokens_of(row['text'])) == fingerprint for row in existing):
            return None
        lesson_id = int(
            con.execute(
                'INSERT INTO lessons(bot_id, text, ts, source) VALUES(?,?,?,?)',
                (bot, line, now, str(source or '')),
            ).lastrowid
        )
        over = _count(con, 'SELECT COUNT(*) FROM lessons WHERE bot_id=?', (bot,)) - MAX_LESSONS
        if over <= 0:
            return lesson_id
        doomed = _lesson_ids(con, bot, lesson_id, True, over)
        if len(doomed) < over:
            if source == 'review':
                # Việc tự xem lại chỉ được đẩy bài của chính nó; danh sách đầy bài của chủ thì chủ thắng.
                con.execute('DELETE FROM lessons WHERE id=?', (lesson_id,))
                return None
            doomed += _lesson_ids(con, bot, lesson_id, False, over - len(doomed))
        con.executemany('DELETE FROM lessons WHERE id=?', [(old,) for old in doomed])
    return lesson_id


def get_lesson(bot_id: str, lesson_id: int) -> Optional[dict]:
    return _first(
        'SELECT id, text, ts, source FROM lessons WHERE bot_id=? AND id=?',
        (str(bot_id), int(lesson_id)),
    )


def delete_lesson(bot_id: str, lesson_id: int) -> bool:
    removed = _run('DELETE FROM lessons WHERE bot_id=? AND id=?', (str(bot_id), int(lesson_id)))
    return removed > 0


def list_lessons(bot_id: str) -> List[dict]:
    return _rows(
        'SELECT id, text, ts, source FROM lessons WHERE bot_id=? ORDER BY id', (str(bot_id),)
    )


# ---- tự xem lại: núm chỉnh, nhật ký thay đổi, mốc xem lại, số liệu ----
def get_case(bot_id: str, case_id: int) -> Optional[dict]:
    return _first('SELECT * FROM cases WHERE bot_id=? AND id=?', (str(bot_id), int(case_id)))


def set_offset(bot_id: str, chat_id: str, value: float, now: Optional[float] = None) -> float:
    """Đặt thẳng độ lệch ngưỡng của một cuộc chat (có kẹp). Nó vẫn nhạt dần như độ lệch học được."""
    if now is None:
        now = time.time()
    clamped = _clamp_offset(float(value))
    with _lock, _conn() as con:
        _write_offset(con, bot_id, chat_id, clamped, now)
    return clamped


def get_tuning(bot_id: str) -> Dict[str, str]:
    """Các núm chỉnh mà việc tự xem lại (hoặc chủ, qua chat) đã đặt cho bot; thiếu khoá là dùng mặc
    định của engine. Kho chưa từng có thì trả {} và không tạo file."""
    if not _store_exists():
        return {}
    knobs = _rows('SELECT key, value FROM tuning WHERE bot_id=?', (str(bot_id),))
    return {knob['key']: knob['value'] for knob in knobs}


def set_tuning(bot_id: str, key: str, value: Optional[str], now: Optional[float] = None) -> None:
    """`value=None` xoá núm (về mặc định)."""
    if now is None:
        now = time.time()
    if value is None:
        _run('DELETE FROM tuning WHERE bot_id=? AND key=?', (str(bot_id), str(key)))
        return
    columns = ('bot_id', 'key', 'value', 'updated_ts')
    _run(
        _insert_sql('tuning', columns, 'INSERT OR REPLACE'),
        (str(bot_id), str(key), str(value), now),
    )


_CHANGE_COLUMNS = (
    'bot_id',
    'ts',
    'actor',
    'review_id',
    'op',
    'target',
    'before_json',
    'after_json',
    'reason',
    'evidence_json',
    'status',
    'status_ts',
)
_CHANGE_JSON = ('before_json', 'after_json', 'evidence_json')


def log_change(rec: dict, now: Optional[float] = None) -> int:
    if now is None:
        now = time.time()
    with _lock, _conn() as con:
        values = (
            str(rec.get('bot_id') or ''),
            now,
            str(rec.get('actor') or ''),
            rec.get('review_id') or None,
            str(rec.get('op') or ''),
            _cut(rec.get('target'), 200),
            json.dumps(rec.get('before'), ensure_ascii=False)[:4000],
            json.dumps(rec.get('after'), ensure_ascii=False)[:4000],
            _cut(rec.get('reason'), 400),
            json.dumps(rec.get('evidence') or [], ensure_ascii=False)[:1000],
            str(rec.get('status') or 'applied'),
            now,
        )
        return int(con.execute(_insert_sql('changes', _CHANGE_COLUMNS), values).lastrowid)


def _change_row(r) -> dict:
    change = dict(r)
    for column in _CHANGE_JSON:
        field = column[: -len('_json')]
        try:
            change[field] = json.loads(change.pop(column) or 'null')
        except ValueError:
            change[field] = None
    return change


def get_change(change_id: int) -> Optional[dict]:
    row = _first('SELECT * FROM changes WHERE id=?', (int(change_id),))
    return _change_row(row) if row else None


def list_changes(
    bot_id: str = '', limit: int = 50, status: str = '', review_id: str = '', since_ts: float = 0.0
) -> List[dict]:
    conditions = ['ts>=?']
    args: list = [float(since_ts)]
    for column, value in (('bot_id', bot_id), ('status', status), ('review_id', review_id)):
        if value:
            conditions.append(f'{column}=?')
            args.append(str(value))
    args.append(_limit(limit))
    if not _store_exists():
        return []
    where = ' AND '.join(conditions)
    sql = f'SELECT * FROM changes WHERE {where} ORDER BY id DESC LIMIT ?'
    with _lock, _conn() as con:
        return [_change_row(row) for row in con.execute(sql, args).fetchall()]


def set_change_status(change_id: int, status: str, now: Optional[float] = None) -> None:
    if now is None:
        now = time.time()
    _run('UPDATE changes SET status=?, status_ts=? WHERE id=?', (str(status), now, int(change_id)))


def get_review_ts(bot_id: str) -> float:
    row = _first('SELECT last_ts FROM review_state WHERE bot_id=?', (str(bot_id),))
    return float(row['last_ts']) if row else 0.0


def set_review_ts(bot_id: str, ts: float) -> None:
    _run(
        'INSERT OR REPLACE INTO review_state(bot_id, last_ts) VALUES(?,?)', (str(bot_id), float(ts))
    )


def activity_since(since_ts: float) -> List[dict]:
    """Theo từng bot, chuyện gì xảy ra sau `since_ts`: số quyết định, số lần im, số nhãn được gắn.

    Một truy vấn gom nhóm, đủ rẻ cho nhịp 30 phút. Kho chưa từng có thì trả [] và không tạo file.
    """
    if not _store_exists():
        return []
    since = float(since_ts)
    with _lock, _conn() as con:
        per_bot = con.execute(
            "SELECT bot_id, COUNT(*) AS n, SUM(verdict='silent') AS silent, MIN(ts) AS first_ts"
            ' FROM decisions WHERE ts>=? GROUP BY bot_id',
            (since,),
        ).fetchall()
        labelled = con.execute(
            'SELECT bot_id, COUNT(*) AS n FROM decisions WHERE label_ts>=? GROUP BY bot_id',
            (since,),
        )
        label_totals = {row['bot_id']: int(row['n']) for row in labelled}
    return [
        {
            'bot_id': row['bot_id'],
            'decisions': int(row['n']),
            'silent': int(row['silent'] or 0),
            'labels': label_totals.get(row['bot_id'], 0),
        }
        for row in per_bot
    ]


def counts_since(bot_id: str, since_ts: float) -> dict:
    """{'labels': n, 'silent': n} của một bot sau `since_ts` (nhãn tính theo lúc được gắn)."""
    args = (str(bot_id), float(since_ts))
    with _lock, _conn() as con:
        labels = _count(con, 'SELECT COUNT(*) FROM decisions WHERE bot_id=? AND label_ts>=?', args)
        silent = _count(
            con,
            "SELECT COUNT(*) FROM decisions WHERE bot_id=? AND ts>=? AND verdict='silent'",
            args,
        )
    return {'labels': labels, 'silent': silent}


def label_counts(bot_id: str, since_ts: float, until_ts: float) -> Dict[str, int]:
    """Nhãn trên các quyết định ĐƯA RA trong [since, until): {'correct': n, 'missed': n, ...}."""
    found = _rows(
        'SELECT label, COUNT(*) AS n FROM decisions WHERE bot_id=? AND ts>=? AND ts<?'
        ' AND label IS NOT NULL GROUP BY label',
        (str(bot_id), float(since_ts), float(until_ts)),
    )
    return {row['label']: int(row['n']) for row in found}


def decisions_between(
    bot_id: str,
    since_ts: float,
    until_ts: float = 0.0,
    *,
    chat_id: str = '',
    code: str = '',
    label: str = '',
    only_silent: bool = False,
    labeled_wrong: bool = False,
    limit: int = 50,
) -> List[dict]:
    """Các dòng quyết định đã lọc, mới nhất trước. `labeled_wrong` là nhãn missed hoặc intruded."""
    conditions = ['bot_id=?', 'ts>=?']
    args: list = [str(bot_id), float(since_ts)]
    if until_ts:
        conditions.append('ts<?')
        args.append(float(until_ts))
    for column, value in (('chat_id', chat_id), ('silence_code', code), ('label', label)):
        if value:
            conditions.append(f'{column}=?')
            args.append(str(value))
    if only_silent:
        conditions.append("verdict='silent'")
    if labeled_wrong:
        conditions.append("label IN ('missed','intruded')")
    args.append(_limit(limit))
    where = ' AND '.join(conditions)
    return _rows(f'SELECT * FROM decisions WHERE {where} ORDER BY id DESC LIMIT ?', args)


def summary_between(bot_id: str, since_ts: float, until_ts: float) -> dict:
    """Tổng cho một báo cáo: theo kết luận, theo mã im, theo nhãn, và theo từng cuộc chat."""
    window = (str(bot_id), float(since_ts), float(until_ts))
    in_window = 'FROM decisions WHERE bot_id=? AND ts>=? AND ts<?'
    with _lock, _conn() as con:

        def grouped(sql):
            return con.execute(sql, window)

        verdicts = {
            row['verdict']: int(row['n'])
            for row in grouped(f'SELECT verdict, COUNT(*) AS n {in_window} GROUP BY verdict')
        }
        codes = {
            row['silence_code'] or '': int(row['n'])
            for row in grouped(
                f"SELECT silence_code, COUNT(*) AS n {in_window} AND verdict='silent'"
                ' GROUP BY silence_code ORDER BY n DESC'
            )
        }
        labels = {
            row['label']: int(row['n'])
            for row in grouped(
                f'SELECT label, COUNT(*) AS n {in_window} AND label IS NOT NULL GROUP BY label'
            )
        }
        chats = [
            dict(row)
            for row in grouped(
                "SELECT chat_id, COUNT(*) AS n, SUM(verdict='silent') AS silent,"
                " SUM(label='missed') AS missed, SUM(label='intruded') AS intruded"
                f' {in_window} GROUP BY chat_id ORDER BY n DESC LIMIT 20'
            )
        ]
    return {'verdicts': verdicts, 'codes': codes, 'labels': labels, 'chats': chats}


# ---- câu hỏi đang chờ trả lời ----
# Bot hoặc nhân viên vừa hỏi một người trong chat và đang chờ câu trả lời. Chỉ lưu id và thời điểm,
# không lưu chữ. Khi câu hỏi còn mở, tin KẾ TIẾP của người đó trong chat là câu trả lời: bộ quyết
# định đọc nó như một câu nối tiếp dù đến muộn bao nhiêu (`chatbot_reply_policy.OPEN_QUESTION_S`).
# `answer_key` ghi tên tin đó, nên cùng một tin được xét hai lần (lúc nhận, rồi lúc tới lượt) cho
# cùng kết quả, còn tin sau đó thì không.
_QUESTION_KEY = 'bot_id=? AND chat_id=? AND addressee=?'


def set_open_question(
    bot_id: str, chat_id: str, addressee: str, asked_by: str, now: Optional[float] = None
) -> None:
    if now is None:
        now = time.time()
    _run(
        'INSERT OR REPLACE INTO open_questions'
        '(bot_id, chat_id, addressee, asked_ts, asked_by, answer_key)'
        " VALUES(?,?,?,?,?,'')",
        (str(bot_id), str(chat_id), str(addressee), float(now), _cut(asked_by, 12)),
    )
    _note_write(now)


def clear_open_question(bot_id: str, chat_id: str, addressee: str) -> None:
    _run(
        f'DELETE FROM open_questions WHERE {_QUESTION_KEY}',
        (str(bot_id), str(chat_id), str(addressee)),
    )


def claim_open_question(
    bot_id: str,
    chat_id: str,
    addressee: str,
    message_key: str,
    message_ts: float,
    max_age_s: float,
    now: Optional[float] = None,
) -> str:
    """Ai đã hỏi (`bot`/`staff`) khi tin này là câu trả lời cho một câu hỏi đang chờ, không thì "".

    Tin đầu tiên của người đó sau câu hỏi sẽ nhận câu hỏi; hỏi lại với cùng `message_key` cho cùng
    kết quả.
    """
    if now is None:
        now = time.time()
    key = _cut(message_key, 120)
    if not key:
        return ''
    who = (str(bot_id), str(chat_id), str(addressee))
    with _lock, _conn() as con:
        question = con.execute(
            f'SELECT asked_ts, asked_by, answer_key FROM open_questions WHERE {_QUESTION_KEY}', who
        ).fetchone()
        if question is None:
            return ''
        asked_ts = float(question['asked_ts'])
        if now - asked_ts > max_age_s:
            con.execute(f'DELETE FROM open_questions WHERE {_QUESTION_KEY}', who)
            return ''
        claimed_by = question['answer_key']
        if float(message_ts) < asked_ts:
            return ''
        if claimed_by and claimed_by != key:
            return ''
        if not claimed_by:
            con.execute(
                f'UPDATE open_questions SET answer_key=? WHERE {_QUESTION_KEY}', (key, *who)
            )
        return str(question['asked_by'] or '')


# ---- quên, xoá, dọn, thống kê ----
def _forget_chat(con, bot: str, chat: str, keep_log: bool) -> dict:
    scope = (bot, chat)
    removed_cases = con.execute(
        "DELETE FROM cases WHERE bot_id=? AND chat_id=? AND source!='bootstrap'", scope
    ).rowcount
    for table in ('threshold_offsets', 'watches', 'open_questions'):
        con.execute(f'DELETE FROM {table} WHERE bot_id=? AND chat_id=?', scope)
    if keep_log:
        con.execute(f'UPDATE decisions SET {_CLEAR_LABEL} WHERE bot_id=? AND chat_id=?', scope)
        removed_log = 0
    else:
        removed_log = con.execute(
            'DELETE FROM decisions WHERE bot_id=? AND chat_id=?', scope
        ).rowcount
    return {'cases': removed_cases, 'lessons': 0, 'decisions': removed_log}


def _forget_bot(con, bot: str, keep_log: bool) -> dict:
    scope = (bot,)
    removed_cases = con.execute(
        "DELETE FROM cases WHERE bot_id=? AND source!='bootstrap'", scope
    ).rowcount
    removed_lessons = con.execute('DELETE FROM lessons WHERE bot_id=?', scope).rowcount
    for table in (
        'threshold_offsets',
        'tuning',
        'changes',
        'review_state',
        'open_questions',
        'watches',
    ):
        con.execute(f'DELETE FROM {table} WHERE bot_id=?', scope)
    if keep_log:
        con.execute(f'UPDATE decisions SET {_CLEAR_LABEL} WHERE bot_id=?', scope)
        removed_log = 0
    else:
        removed_log = con.execute('DELETE FROM decisions WHERE bot_id=?', scope).rowcount
    return {'cases': removed_cases, 'lessons': removed_lessons, 'decisions': removed_log}


def forget(bot_id: str, chat_id: str = '', keep_log: bool = False) -> dict:
    """Nút "quên hết": xoá ca, độ lệch, bài học, theo dõi VÀ nhật ký quyết định.

    Nhật ký là chữ khách nhắn, nên "quên" phải quên thật. Có `chat_id` thì chỉ cuộc chat đó.
    `keep_log=True` chỉ dùng khi cần giữ dấu vết (khi đó chỉ bỏ nhãn trên nhật ký).
    """
    with _lock, _conn() as con:
        if chat_id:
            return _forget_chat(con, str(bot_id), str(chat_id), keep_log)
        return _forget_bot(con, str(bot_id), keep_log)


def delete_bot(bot_id: str) -> None:
    """Xoá sạch mọi dữ liệu của bot; gọi khi bot bị xoá."""
    with _lock, _conn() as con:
        for table in _BOT_TABLES:
            con.execute(f'DELETE FROM {table} WHERE bot_id=?', (str(bot_id),))


def purge(now: Optional[float] = None) -> dict:
    """Giữ hạn: quyết định chưa nhãn 14 ngày, quyết định có nhãn và ca 180 ngày, bỏ theo dõi hết hạn."""
    if now is None:
        now = time.time()
    unlabeled_before = now - UNLABELED_KEEP_S
    labeled_before = now - LABELED_KEEP_S
    with _lock, _conn() as con:
        report = {
            'decisions_unlabeled': con.execute(
                'DELETE FROM decisions WHERE label IS NULL AND ts<?', (unlabeled_before,)
            ).rowcount,
            'decisions_labeled': con.execute(
                'DELETE FROM decisions WHERE label IS NOT NULL AND ts<?', (labeled_before,)
            ).rowcount,
            'cases': con.execute(
                "DELETE FROM cases WHERE ts<? AND source!='owner'", (labeled_before,)
            ).rowcount,
            'watches': con.execute('DELETE FROM watches WHERE expires_ts<?', (now,)).rowcount,
        }
        # Câu hỏi đang chờ chỉ sống vài giờ (chatbot_reply_policy.OPEN_QUESTION_S), một ngày là thừa.
        con.execute('DELETE FROM open_questions WHERE asked_ts<?', (now - OPEN_QUESTION_KEEP_S,))
    return report


_STAT_QUERIES = (
    ('decisions', 'SELECT COUNT(*) FROM decisions WHERE bot_id=?'),
    ('silent', "SELECT COUNT(*) FROM decisions WHERE bot_id=? AND verdict='silent'"),
    ('labeled', 'SELECT COUNT(*) FROM decisions WHERE bot_id=? AND label IS NOT NULL'),
    ('cases', 'SELECT COUNT(*) FROM cases WHERE bot_id=?'),
    ('cases_bootstrap', "SELECT COUNT(*) FROM cases WHERE bot_id=? AND source='bootstrap'"),
    ('lessons', 'SELECT COUNT(*) FROM lessons WHERE bot_id=?'),
)


def stats(bot_id: str) -> dict:
    with _lock, _conn() as con:
        return {name: _count(con, sql, (str(bot_id),)) for name, sql in _STAT_QUERIES}
