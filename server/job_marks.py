"""Dấu của chủ trên các việc đã xong: "xong, đã xem" đưa việc vào lưu trữ, xoá trong lưu trữ thì ẩn nó.

Luật: việc đã xong phải còn hiện trong danh sách Việc tới khi chủ bấm Xong; Xong chỉ chuyển nó sang
phần Lưu trữ trong cùng danh sách (không xoá gì, lịch sử còn để xem lại); chỉ từ Lưu trữ chủ mới xoá
được một việc hay dọn sạch. Bản thân các việc nằm ở kho riêng của chúng (hàng đợi team, Kanban, mục
tiêu Auto) và không bao giờ bị đụng tới ở đây: kho này chỉ nhớ chủ đã làm gì với từng việc đã xong,
theo đúng id mà danh sách Việc đang dùng ("team:<task>", "kanban:<task>", "auto:<goal>"), theo từng
bộ não."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, Iterable, Optional

STATES = ('archived', 'deleted')
MAX_IDS = 500

_TABLE_SQL = (
    'CREATE TABLE IF NOT EXISTS job_marks(brain TEXT NOT NULL, job_id TEXT NOT NULL, '
    'state TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(brain, job_id))'
)
_UPSERT_SQL = (
    'INSERT INTO job_marks(brain, job_id, state, at) VALUES(?,?,?,?) '
    'ON CONFLICT(brain, job_id) DO UPDATE SET state=excluded.state, at=excluded.at'
)
_UNMARK_SQL = 'DELETE FROM job_marks WHERE brain=? AND job_id=?'

_guard = threading.Lock()
_db_file: Optional[Path] = None


def configure(path) -> None:
    global _db_file
    _db_file = Path(path)


def _open() -> sqlite3.Connection:
    if _db_file is None:
        raise RuntimeError('job_marks not configured')
    connection = sqlite3.connect(str(_db_file), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute(_TABLE_SQL)
    return connection


def marks(brain: str) -> Dict[str, dict]:
    """{job_id: {"state", "at"}} của một bộ não."""
    query = 'SELECT job_id, state, at FROM job_marks WHERE brain=?'
    with _guard, closing(_open()) as connection:
        rows = connection.execute(query, (str(brain),)).fetchall()
    return {row['job_id']: {'state': row['state'], 'at': row['at']} for row in rows}


def set_state(brain: str, ids: Iterable[str], state: str) -> int:
    """Đánh dấu việc `archived` hay `deleted`; state rỗng thì gỡ dấu (việc về lại danh sách).

    Trả số dòng đã đổi."""
    chosen = [str(job) for job in list(ids or [])[:MAX_IDS] if str(job or '').strip()]
    if not chosen:
        return 0
    if state and state not in STATES:
        raise ValueError('state')
    owner = str(brain)
    if state:
        moment = time.time()
        sql, params = _UPSERT_SQL, [(owner, job, state, moment) for job in chosen]
    else:
        sql, params = _UNMARK_SQL, [(owner, job) for job in chosen]
    with _guard, closing(_open()) as connection:
        with connection:
            return connection.executemany(sql, params).rowcount


def split(jobs: list, mk: Dict[str, dict], done_bucket: str = 'done', archive_max: int = 50):
    """(kept, archived): việc đã xoá bị bỏ, việc ĐÃ XONG có dấu lưu trữ được tách ra (lưu trữ mới nhất trước).

    Việc không còn ở trạng thái xong (chạy lại, mở lại) thì bỏ qua dấu lưu trữ cũ và trở về danh sách."""
    kept, archived = [], []
    for job in jobs:
        mark = mk.get(job.get('id')) or {}
        finished = job.get('bucket') == done_bucket
        state = mark.get('state') if finished else None
        if state == 'archived':
            archived.append(dict(job, archived_at=mark.get('at')))
        elif state != 'deleted':
            kept.append(job)
    archived.sort(key=lambda job: -(job.get('archived_at') or 0))
    return kept, archived[:archive_max]
