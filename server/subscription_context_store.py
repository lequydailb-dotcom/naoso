"""How much input the most recent model request of a native thread really carried (Codex app-server).

This lives in a small table of its own rather than in a new `sessions` column, which leaves the chat
schema untouched. Rows come only from an actual measurement of one request: the older per-turn totals
in `sessions.last_input_tokens` are never copied in. When the native thread a row belongs to is
replaced or dropped, the row is deleted too, so a figure never survives its thread.
"""

from __future__ import annotations

_TABLE = 'subscription_request_context'

_CREATE = (
    f'CREATE TABLE IF NOT EXISTS {_TABLE} ('
    ' session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,'
    " provider TEXT NOT NULL DEFAULT '',"
    ' input_tokens INTEGER NOT NULL DEFAULT 0)'
)


def migrate(connection):
    """Create the table when it is not there yet; an existing table is left as it is."""
    connection.execute(_CREATE)


def clear(connection, session_id, provider):
    """Forget the measurement one provider stored for one session."""
    connection.execute(
        f'DELETE FROM {_TABLE} WHERE provider=? AND session_id=?', (provider, session_id)
    )
