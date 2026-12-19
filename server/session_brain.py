"""Bản đồ phiên -> bộ não, để trang Token gọi đúng TÊN DỰ ÁN.

Vì sao cần: engine Claude nào cũng chạy với cwd là gốc project (CLAUDE_CWD), không phải thư mục bộ
não, cả chat lẫn Telegram. Log thô của Claude Code chỉ ghi `cwd`, nên trang Token gộp mọi phiên vào
MỘT dự án ("naota" khi chạy trên máy, "app" khi chạy trong Docker), dù thật ra mỗi phiên làm việc
trên một bộ não khác nhau.

Đổi cwd sang thư mục bộ não thì sửa được nhãn nhưng làm hỏng chỗ khác (dò .claude/skills, vault_root
của plugin, xem chú thích ở `_apply_mcp` trong main.py), nên thay vào đó ghi riêng ra đây phiên nào
thuộc bộ não nào. Engine gọi `record()` ngay khi biết session_id, usage_index đọc `mapping()` lúc
lập chỉ mục log.

Chỉ có tác dụng với phiên chạy TỪ bản này trở đi: phiên cũ không có gì để tra nên vẫn mang nhãn theo
cwd như trước."""

import os
import sqlite3
import threading
from contextlib import closing

from config import STATE_DIR

DB_PATH = STATE_DIR / 'session_brain.db'
_LOCK = threading.Lock()

_CREATE = 'CREATE TABLE IF NOT EXISTS session_brain(session_id TEXT PRIMARY KEY, brain TEXT)'
_UPSERT = (
    'INSERT INTO session_brain(session_id, brain) VALUES(?,?) '
    'ON CONFLICT(session_id) DO UPDATE SET brain=excluded.brain'
)


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(str(DB_PATH), timeout=5)
    connection.execute(_CREATE)
    return connection


def record(session_id: str, brain: str) -> None:
    """Nhớ phiên này chạy trên bộ não nào. Lỗi thì lặng lẽ bỏ qua: đây chỉ là nhãn thống kê, không
    được làm hỏng một lượt chat."""
    if not (session_id and brain):
        return
    try:
        with _LOCK, closing(_connect()) as connection:
            connection.execute(_UPSERT, (str(session_id), str(brain)))
            connection.commit()
    except Exception:
        return


def mapping() -> dict:
    """{session_id: đường dẫn bộ não}. Không có file hay lỗi thì {} (không chặn việc lập chỉ mục)."""
    found: dict = {}
    if not os.path.exists(DB_PATH):
        return found
    try:
        reader = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=5)
        with closing(reader):
            for session_id, brain in reader.execute('SELECT session_id, brain FROM session_brain'):
                if session_id and brain:
                    found[session_id] = brain
    except Exception:
        return found
    return found
