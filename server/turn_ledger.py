"""On-disk record of chat turns that are still running, so a restart does not lose them (16/11/2026).

Why
===
The owner asked on 16/11/2026: "Những việc nào đang dang dở kể cả ở cộng sự, ở chat hay team và
workflow, khởi động lại server sau khi update cũng phải khởi động lại tất cả các tiến trình".
Until then a chat turn still answering when the server stopped left no trace: the question was
saved, the answer was not, nothing recorded that a turn had been running, and after the restart
the question just sat there unanswered and unexplained. The list of running turns
(`luot_dang_chay`, `chat_runtime`) exists only in memory.

How
===
Each chat session with a running turn has one row: the stored user message it answers, the exact
text handed to the turn, and the brain. `begin` writes the row when the turn starts; `end` deletes
it when the turn finishes in any way this process witnesses (answer, error, the owner pressing
Stop). A row stamped with an EARLIER process id is therefore a turn the restart interrupted.
`take_cut` gives those rows out exactly once, and the chat host (main.py) reruns each as a normal
chat job.

The two safety checks match the team runner's (team_runner.RESTART_RESUME_MAX, once_ledger.py):

- `acted`: the turn already called a tool with an outside effect (send, post, order: any hub call
  that is not a read). A rerun might repeat it, so such a turn is NOT rerun; the chat gets a line
  explaining why.
- `resumes`: how often a restart has already interrupted this same question. Beyond MAX_RESUMES
  it is left alone, so a server that keeps crashing on one question cannot drain the plan's
  quota forever.

A clean shutdown cancels the running turns and a cancelled turn ends like any other, so the
shutdown hook sets `closing` first and those rows survive for the next process.

Plain sqlite3, no FastAPI and no import of main, so a bare test can drive it."""

from __future__ import annotations

import sqlite3
import time
from contextlib import suppress
from os import environ
from pathlib import Path
from secrets import token_hex
from threading import Lock

# Id of this process. A row with any other id was written by a process that no longer exists.
BOOT = token_hex(8)
MAX_RESUMES = 2
# Interrupted turns older than this are not rerun: the owner has moved on long ago, and an
# answer turning up a day later looks like a message out of nowhere.
MAX_AGE_S = 6 * 60 * 60
_MAX_TEXT_CHARS = 200_000

# Set by the server's shutdown hook: from then on `end` keeps rows for the next process.
closing = False

_lock = Lock()


class _Handle:
    """The ledger file and its connection, both unset until configured or first used."""

    path: Path | None = None
    db: sqlite3.Connection | None = None


_handle = _Handle()

_COLUMNS = (
    'session_id TEXT PRIMARY KEY',
    'user_mid INTEGER NOT NULL DEFAULT 0',
    "user_message TEXT NOT NULL DEFAULT ''",
    'user_text TEXT',
    "brain TEXT NOT NULL DEFAULT ''",
    "boot TEXT NOT NULL DEFAULT ''",
    'acted INTEGER NOT NULL DEFAULT 0',
    'resumes INTEGER NOT NULL DEFAULT 0',
    'started_at REAL NOT NULL',
)
_SCHEMA = 'CREATE TABLE IF NOT EXISTS turns (' + ', '.join(_COLUMNS) + ');'

# A restart of the same question keeps its resume count; anything else starts again from zero.
_UPSERT = (
    'INSERT INTO turns'
    '(session_id, user_mid, user_message, user_text, brain, boot, acted, resumes, started_at) '
    'VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?) '
    'ON CONFLICT(session_id) DO UPDATE SET '
    'resumes = CASE WHEN turns.user_mid = excluded.user_mid AND excluded.user_mid <> 0 '
    'THEN turns.resumes ELSE 0 END, '
    'user_mid = excluded.user_mid, user_message = excluded.user_message, '
    'user_text = excluded.user_text, brain = excluded.brain, boot = excluded.boot, '
    'acted = 0, started_at = excluded.started_at'
)

_OFF_VALUES = frozenset(('0', 'false', 'off', 'no'))


def resume_on() -> bool:
    """False when NAOTA_RESUME_AFTER_RESTART=0 restores the old behaviour (same switch as teams)."""
    setting = str(environ.get('NAOTA_RESUME_AFTER_RESTART', '1'))
    return setting.strip().lower() not in _OFF_VALUES


def configure(path) -> None:
    """Use this file for the ledger (tests, or a state dir the host picks); closes any open one."""
    with _lock:
        previous, _handle.db = _handle.db, None
        if previous is not None:
            with suppress(Exception):
                previous.close()
        _handle.path = Path(path)


def _prepare(connection: sqlite3.Connection) -> None:
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA journal_mode=WAL')
    connection.execute('PRAGMA busy_timeout=5000')
    connection.executescript(_SCHEMA)
    connection.commit()


def _conn() -> sqlite3.Connection:
    """The shared connection, opened on first use (default file: STATE_DIR/turn_ledger.sqlite3)."""
    if _handle.db is None:
        if _handle.path is None:
            import config

            _handle.path = Path(config.STATE_DIR) / 'turn_ledger.sqlite3'
        _handle.path.parent.mkdir(parents=True, exist_ok=True)
        _handle.db = sqlite3.connect(str(_handle.path), check_same_thread=False)
        _prepare(_handle.db)
    return _handle.db


def _locked(work, fallback=None):
    """work(connection) under the lock. The ledger must never get in a turn's way, so any error
    (bad argument or database trouble) gives `fallback` instead."""
    try:
        with _lock:
            return work(_conn())
    except Exception:
        return fallback


def _commit(connection: sqlite3.Connection, sql: str, params: tuple) -> None:
    connection.execute(sql, params)
    connection.commit()


def _clip(value) -> str:
    return str(value)[:_MAX_TEXT_CHARS]


def begin(
    session_id: str, user_mid: int, user_message: str, user_text: str | None, brain: str
) -> None:
    """A turn of this session starts. Rerunning the same question after a cut keeps its resumes."""
    sid = str(session_id or '')

    def record(connection):
        params = (
            sid,
            int(user_mid or 0),
            _clip(user_message or ''),
            None if user_text is None else _clip(user_text),
            str(brain or ''),
            BOOT,
            time.time(),
        )
        _commit(connection, _UPSERT, params)

    if sid:
        _locked(record)


def end(session_id: str) -> None:
    """The turn finished while this process lives: nothing to resume. Skipped during shutdown."""
    if session_id and not closing:
        query = 'DELETE FROM turns WHERE session_id = ? AND boot = ?'
        _locked(lambda connection: _commit(connection, query, (str(session_id), BOOT)))


def mark_acted(session_id: str) -> None:
    """This session's running turn just used a tool with an outside effect (no row: no-op)."""
    if session_id:
        query = 'UPDATE turns SET acted = 1 WHERE session_id = ? AND boot = ? AND acted = 0'
        _locked(lambda connection: _commit(connection, query, (str(session_id), BOOT)))


def _claim_orphans(connection: sqlite3.Connection) -> list[dict]:
    """Rows of earlier processes; they move to this process with one more resume counted."""
    found = [
        dict(row)
        for row in connection.execute(
            'SELECT * FROM turns WHERE boot <> ? ORDER BY started_at', (BOOT,)
        ).fetchall()
    ]
    if found:
        stale_before = time.time() - MAX_AGE_S
        connection.execute(
            'DELETE FROM turns WHERE boot <> ? AND started_at < ?', (BOOT, stale_before)
        )
        _commit(
            connection,
            'UPDATE turns SET boot = ?, resumes = resumes + 1 WHERE boot <> ?',
            (BOOT, BOOT),
        )
    return found


def take_cut() -> list[dict]:
    """Turns a restart interrupted, each handed out ONCE.

    Taking a row moves it to this process and bumps its resume count, so a second page that
    connects right after gets nothing and a turn that keeps being interrupted is counted. The
    `resumes` value returned is the count BEFORE this take. Rows too old to answer are deleted."""
    claimed = _locked(_claim_orphans)
    fresh = []
    with suppress(Exception):
        oldest_allowed = time.time() - MAX_AGE_S
        fresh = [row for row in claimed if float(row.get('started_at') or 0) >= oldest_allowed]
    return fresh


def drop(session_id: str) -> None:
    """Delete this session's row whichever process wrote it (the cut turn will not be rerun)."""
    query = 'DELETE FROM turns WHERE session_id = ?'
    _locked(lambda connection: _commit(connection, query, (str(session_id or ''),)))


def rows() -> list[dict]:
    """All rows, oldest first, for tests and the health page."""

    def listing(connection):
        return [dict(row) for row in connection.execute('SELECT * FROM turns ORDER BY started_at')]

    return _locked(listing, [])
