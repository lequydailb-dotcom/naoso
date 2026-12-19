"""The single place that sets how durable Naota's SQLite stores are (performance, 2026-11-10).

In WAL mode at SQLite's default `synchronous=FULL`, every commit waits for an fsync. A chat
turn commits roughly 26 times across the stores (measured with strace: telemetry rows, the two
chat messages, the registry), partly on the event loop. That is about a millisecond on a fast
dev disk, but 2 to 20 ms per fsync on a small VPS or a spinning disk, so 50 to 500 ms a turn.

With WAL, `synchronous=NORMAL` syncs at checkpoints instead. Naota crashing loses nothing; a
power cut or kernel crash may drop the last few commits but never corrupts the database
(SQLite's guarantee for WAL plus NORMAL). `task_store` has made this trade since the Kanban store
was written. The setting is only safe in WAL mode, so it is applied only when the database truly
is in WAL; a filesystem that refuses WAL stays on FULL.

Stores where one lost commit breaks a promise (the webhook inbox, whose accepted deliveries must
survive) do not use this module."""

import sqlite3


def _pragma(conn: sqlite3.Connection, statement: str) -> tuple[bool, object]:
    """Run one PRAGMA; return whether it ran and the first row it produced."""
    try:
        return True, conn.execute(statement).fetchone()
    except sqlite3.OperationalError:
        return False, None


def _reports_wal(answer) -> bool:
    return bool(answer) and str(answer[0]).lower() == 'wal'


def wal_normal(conn: sqlite3.Connection) -> bool:
    """Switch `conn` to WAL and, when that works, to synchronous=NORMAL; True when both apply."""
    _, mode = _pragma(conn, 'PRAGMA journal_mode=WAL')
    return _reports_wal(mode) and normal_if_wal(conn)


def normal_if_wal(conn: sqlite3.Connection) -> bool:
    """Use synchronous=NORMAL when the database already runs in WAL; leave any other mode alone."""
    _, mode = _pragma(conn, 'PRAGMA journal_mode')
    if not _reports_wal(mode):
        return False
    applied, _ = _pragma(conn, 'PRAGMA synchronous=NORMAL')
    return applied
