"""A "do it exactly once" ledger for the outside actions of Kanban background jobs.

Why this file exists
====================
A Kanban job that runs again runs from the START: transient errors get up to 3 tries, a server
restart mid-job puts the job back in the queue, the owner presses Retry. Each time the worker
calls the very same tools again, including the ones that send a Zalo message, publish a post or
create an order. Jobs run at the `full` level by default, so one message could reach a customer
two or three times.

The idea comes from OpenMuse (CopilotKit, MIT licence): each action of a job carries a
fingerprint (job id + tool name + normalised arguments), written down BEFORE the call and
updated AFTER it.

- A fingerprint already `succeeded`: not called again; the old result comes back with a note.
- Stuck at `started` (the server died during the call) or an error like a timeout or a dropped
  connection: nobody knows whether the action got through, so it becomes `unknown` and is NOT
  called again on its own. The job stops and asks the owner (tasks.py, the question flow).
- A clear `failed` (the service returned an error): may be called again.

It only applies to turns that carry a `job` in `turn_context` (attached when a Kanban job runs).
Ordinary chat has no `job` and goes straight through as before. Loops do not need it: a broken
iteration is not rerun, the next iteration is new work.

The ledger hashes arguments the same way as `capability_executor.arguments_hash` (json
sort_keys) and shares the status names of the Adaptive Runtime write ledger
(STARTED/SUCCEEDED/UNKNOWN), but it is its own table: that ledger is tied to the lease, trace and
registry of a canary branch that is switched off, and pulling all of that into every background
job would trade a small change for a large risk.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import turn_context

STARTED = 'started'
SUCCEEDED = 'succeeded'
FAILED = 'failed'
UNKNOWN = 'unknown'
# One id per process: a `started` row carrying the id of an EARLIER process is a call cut off by
# a dying server, not a call still running.
BOOT = secrets.token_hex(8)

_STORED_RESULT_CHARS = 2000
_RETENTION_S = 30 * 24 * 60 * 60
# Errors of this kind cannot tell whether the action arrived (sent, then the reply was lost).
_AMBIGUOUS_ERROR = re.compile(
    '|'.join(
        (
            'timeout',
            'timed out',
            'time-out',
            'TimeoutError',
            'CancelledError',
            'connection (?:reset|aborted|closed|lost)',
            'RemoteProtocolError',
            'ReadError',
            'ServerDisconnected',
            'BrokenPipe',
            'hết (?:thời )?giờ',
            'quá thời gian',
        )
    ),
    re.IGNORECASE,
)
# Argument names that usually say "who receives it": used to tell the owner, never to block.
_RECIPIENT_FIELDS = (
    'threadId',
    'thread_id',
    'chat_id',
    'chatId',
    'to',
    'recipient',
    'email',
    'phone',
    'user_id',
    'userId',
    'page_id',
    'channel',
    'customer',
    'order_id',
)
_BODY_FIELDS = ('message', 'text', 'content', 'body', 'caption', 'subject', 'title')

DONE_NOTE = (
    '[Naota] Thao tác này ĐÃ làm xong ở một lần chạy trước của chính việc này nên không làm lại '
    '(tránh gửi trùng). Kết quả lần đó:\n'
)
UNKNOWN_NOTE = (
    'ERROR: Thao tác này có thể ĐÃ được thực hiện ở lần chạy trước (máy chủ dừng hoặc mất kết '
    'nối đúng lúc đang gọi), nên Naota KHÔNG làm lại để tránh gửi trùng. Đừng tìm cách khác để '
    'làm cùng việc này. Làm nốt phần còn lại rồi kết thúc; Naota sẽ hỏi chủ.'
)
BUSY_NOTE = (
    'ERROR: Đúng thao tác này đang được gọi ở một nhánh khác của việc, chờ nó xong, đừng gọi lại.'
)
_OWNER_CONFIRMED = 'Chủ xác nhận thao tác này đã được thực hiện.'

_TABLE = """
CREATE TABLE IF NOT EXISTS writes (
    fp TEXT PRIMARY KEY,
    job TEXT NOT NULL,
    tool TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    boot TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_writes_job ON writes(job, status);
"""
_CLAIM = (
    'INSERT INTO writes(fp, job, tool, target, status, boot, started_at) VALUES (?,?,?,?,?,?,?) '
    'ON CONFLICT(fp) DO UPDATE SET status=excluded.status, boot=excluded.boot, '
    "started_at=excluded.started_at, finished_at=0, result=''"
)

_lock = threading.RLock()
_db: Optional[sqlite3.Connection] = None
_path: Optional[Path] = None
_inflight: set = set()


def configure(path) -> None:
    """Move the ledger somewhere else (tests). The old connection closes; the next use reopens
    at the new place."""
    global _db, _path
    with _lock:
        if _db is not None:
            _db.close()
        _db = None
        _path = Path(path)
        _inflight.clear()


def _conn() -> sqlite3.Connection:
    global _db, _path
    if _db is not None:
        return _db
    if _path is None:
        from config import STATE_DIR

        _path = Path(STATE_DIR) / 'once_ledger.sqlite3'
    _path.parent.mkdir(parents=True, exist_ok=True)
    opened = sqlite3.connect(str(_path), check_same_thread=False)
    opened.row_factory = sqlite3.Row
    for pragma in ('PRAGMA journal_mode=WAL', 'PRAGMA busy_timeout=5000'):
        opened.execute(pragma)
    opened.executescript(_TABLE)
    opened.commit()
    _db = opened
    return _db


def current_job() -> str:
    """Background job id of the running turn ("kanban:<id>"), "" outside background jobs."""
    context = turn_context.current() or {}
    return str(context.get('job') or '')


def fingerprint(job: str, tool: str, args: Any) -> str:
    canonical = json.dumps(
        {'job': job, 'tool': tool, 'args': args},
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        default=str,
    )
    return hashlib.sha256(canonical.encode('utf-8', errors='replace')).hexdigest()


def _first_recipient(fields: dict) -> str:
    for name in _RECIPIENT_FIELDS:
        value = fields.get(name)
        if value not in (None, ''):
            return f'tới {fields[name]}'
    return ''


def _first_body(fields: dict) -> str:
    for name in _BODY_FIELDS:
        value = fields.get(name)
        if isinstance(value, str) and value.strip():
            flat = ' '.join(value.split())
            tail = '...' if len(flat) > 80 else ''
            return f'"{flat[:80]}{tail}"'
    return ''


def describe(tool: str, args: Any) -> str:
    """One line describing the action for the owner: tool, where it goes, start of the content."""
    fields = args if isinstance(args, dict) else {}
    pieces = [str(tool), _first_recipient(fields), _first_body(fields)]
    return ' '.join(piece for piece in pieces if piece)[:240]


def _update(fp: str, **columns) -> None:
    assignments = ', '.join(f'{name}=?' for name in columns)
    connection = _conn()
    connection.execute(f'UPDATE writes SET {assignments} WHERE fp=?', (*columns.values(), fp))
    connection.commit()


def _admit(fp: str, job: str, tool: str, args: Any, now: float) -> Optional[str]:
    """Claim the fingerprint for a call, or return the note to answer with instead of calling."""
    with _lock:
        connection = _conn()
        earlier = connection.execute(
            'SELECT status, result, boot FROM writes WHERE fp=?', (fp,)
        ).fetchone()
        if earlier is not None:
            state = earlier['status']
            if state == SUCCEEDED:
                return DONE_NOTE + str(earlier['result'] or '')
            if state == STARTED and fp in _inflight:
                return BUSY_NOTE
            if state in (STARTED, UNKNOWN):
                _update(fp, status=UNKNOWN, finished_at=now)
                return UNKNOWN_NOTE
        connection.execute(_CLAIM, (fp, job, str(tool), describe(tool, args), STARTED, BOOT, now))
        connection.execute(
            'DELETE FROM writes WHERE finished_at > 0 AND finished_at < ?',
            (now - _RETENTION_S,),
        )
        connection.commit()
        _inflight.add(fp)
    return None


def _settle(fp: str, status: str, **extra) -> None:
    with _lock:
        _inflight.discard(fp)
        _update(fp, status=status, **extra, finished_at=time.time())


def _outcome_status(text: str) -> str:
    if not text.startswith('ERROR:'):
        return SUCCEEDED
    return UNKNOWN if _AMBIGUOUS_ERROR.search(text) else FAILED


async def run(
    tool: str, args: Any, call: Callable[[Any], Awaitable[Any]], job: Optional[str] = None
) -> Any:
    """Call `call(args)` exactly once per (job, tool, arguments). Outside a background job it is
    a plain call."""
    owner_job = current_job() if job is None else job
    if not owner_job:
        return await call(args)
    fp = fingerprint(owner_job, tool, args)
    refusal = _admit(fp, owner_job, tool, args, time.time())
    if refusal is not None:
        return refusal
    try:
        outcome = await call(args)
    except BaseException:
        # Cancelled or crashed IN the middle of the call: nobody knows whether it arrived.
        _settle(fp, UNKNOWN)
        raise
    text = str(outcome)
    _settle(fp, _outcome_status(text), result=text[:_STORED_RESULT_CHARS])
    return outcome


def unknowns(job: str) -> list[dict]:
    """The job's actions nobody knows arrived or not. `started` rows of an earlier process (the
    server died during the call) are settled as `unknown` here."""
    if not job:
        return []
    with _lock:
        connection = _conn()
        connection.execute(
            'UPDATE writes SET status=?, finished_at=? WHERE job=? AND status=? AND boot<>?',
            (UNKNOWN, time.time(), job, STARTED, BOOT),
        )
        connection.commit()
        pending = connection.execute(
            'SELECT fp, tool, target, started_at FROM writes WHERE job=? AND status=? '
            'ORDER BY started_at',
            (job, UNKNOWN),
        ).fetchall()
    return [dict(row) for row in pending]


def resolve(job: str, done: bool) -> int:
    """The owner checked: `done=True` treats them as done (skipped next time), `False` removes
    them from the ledger so they run again."""
    with _lock:
        connection = _conn()
        if done:
            cursor = connection.execute(
                'UPDATE writes SET status=?, result=?, finished_at=? WHERE job=? AND status=?',
                (SUCCEEDED, _OWNER_CONFIRMED, time.time(), job, UNKNOWN),
            )
        else:
            cursor = connection.execute(
                'DELETE FROM writes WHERE job=? AND status=?', (job, UNKNOWN)
            )
        connection.commit()
    return int(cursor.rowcount or 0)


# The owner's reply to "was it sent?". Only replies that START with "not yet / do it again" allow
# a rerun; anything else counts as done. Erring towards "done" at worst misses one message the
# owner can send by hand; erring towards "not yet" sends the customer two, exactly what this
# ledger exists to stop.
_RERUN_REPLY = re.compile(
    r'^\s*(chua|no\b|not\b|nope|lam lai|gui lai|chay lai|dang lai|redo|resend)'
)


def _fold(text: str) -> str:
    """Lowercase, strip Vietnamese marks (đ -> d included) and collapse whitespace."""
    swapped = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFKD', swapped.casefold())
    bare = ''.join(char for char in decomposed if not unicodedata.combining(char))
    return ' '.join(bare.split())


def answer_means_redo(text: str) -> bool:
    return bool(_RERUN_REPLY.search(_fold(text)))
