"""Persistent record of GitHub work per conversation and repository (spec github-trong-chat-spec, section 14).

Each (conversation, repo) pair has one row: its branch, the commit Naota pushed last, the PR, and
three INDEPENDENT state fields (section 12.1) that the status icons are derived from:

    exec        idle | running | done | stuck                 what Naota is doing with it now
    ci          none | pending | running | green | red | no_ci | cancelled    for the pushed commit ONLY
    integ       no_pr | pr_open | ready | merged | conflict | merge_failed
    post_merge  "" | pending | green | red                     checks of the merge commit on the base branch

There is deliberately no single catch-all field: a merged PR whose post-merge check failed stays
`merged` AND shows the warning.

`steps` makes every outward action idempotent (pushing a SHA, opening a PR, a fix round for a SHA, a
merge): a repeated event, or a restart halfway, finds the step recorded and skips it. `checks` stores
the check runs seen for each SHA, so a result always belongs to its own commit. `metrics` is filled
in phase G5.

SQLite in WAL mode behind one lock-guarded connection, as in task_store. No FastAPI, no import of main.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from config import STATE_DIR

DB_PATH = STATE_DIR / 'github_work.db'

EXEC = ('idle', 'running', 'done', 'stuck')
CI = ('none', 'pending', 'running', 'green', 'red', 'no_ci', 'cancelled')
INTEG = ('no_pr', 'pr_open', 'ready', 'merged', 'conflict', 'merge_failed')
POST_MERGE = ('', 'pending', 'green', 'red')

_TEXT = "TEXT NOT NULL DEFAULT ''"
_ZERO_INT = 'INTEGER NOT NULL DEFAULT 0'
_ZERO_REAL = 'REAL NOT NULL DEFAULT 0'

# Column name and SQL declaration of the `work` table, in table order.
_WORK_COLUMNS = (
    ('sid', 'TEXT NOT NULL'),
    ('full_name', 'TEXT NOT NULL'),
    ('brain', _TEXT),
    ('branch', _TEXT),
    ('worktree', _TEXT),
    ('base_branch', _TEXT),
    ('head_sha', _TEXT),
    ('pushed_at', _ZERO_REAL),
    ('pr_number', _ZERO_INT),
    ('pr_url', _TEXT),
    ('pr_node_id', _TEXT),
    ('exec', "TEXT NOT NULL DEFAULT 'idle'"),
    ('ci', "TEXT NOT NULL DEFAULT 'none'"),
    ('integ', "TEXT NOT NULL DEFAULT 'no_pr'"),
    ('stuck_reason', _TEXT),
    ('fix_rounds', _ZERO_INT),
    ('rerun_used', _ZERO_INT),
    ('merge_block', "TEXT NOT NULL DEFAULT '[]'"),
    ('gate', "TEXT NOT NULL DEFAULT '{}'"),
    ('checks_summary', "TEXT NOT NULL DEFAULT '[]'"),
    ('merged_sha', _TEXT),
    ('post_merge', _TEXT),
    ('title', _TEXT),
    ('engine', _TEXT),
    ('model', _TEXT),
    ('notified', _TEXT),
    ('created_at', 'REAL NOT NULL'),
    ('updated_at', 'REAL NOT NULL'),
)
_COLS = tuple(name for name, _ in _WORK_COLUMNS)

_TABLES = (
    ('work', _WORK_COLUMNS, 'PRIMARY KEY (sid, full_name)'),
    (
        'steps',
        (('key', 'TEXT PRIMARY KEY'), ('done_at', 'REAL NOT NULL'), ('result', _TEXT)),
        '',
    ),
    (
        'checks',
        (
            ('full_name', 'TEXT NOT NULL'),
            ('sha', 'TEXT NOT NULL'),
            ('name', 'TEXT NOT NULL'),
            ('status', _TEXT),
            ('conclusion', _TEXT),
            ('url', _TEXT),
            ('job_id', _ZERO_INT),
            ('seen_at', 'REAL NOT NULL'),
        ),
        'PRIMARY KEY (full_name, sha, name)',
    ),
    (
        'queue',
        (
            ('id', 'INTEGER PRIMARY KEY AUTOINCREMENT'),
            ('sid', 'TEXT NOT NULL'),
            ('text', 'TEXT NOT NULL'),
            ('state', "TEXT NOT NULL DEFAULT 'waiting'"),
            ('created_at', 'REAL NOT NULL'),
            ('started_at', _ZERO_REAL),
        ),
        '',
    ),
    (
        'metrics',
        (
            ('id', 'INTEGER PRIMARY KEY AUTOINCREMENT'),
            ('sid', 'TEXT NOT NULL'),
            ('full_name', 'TEXT NOT NULL'),
            ('engine', _TEXT),
            ('model', _TEXT),
            ('first_push_green', _ZERO_INT),
            ('fix_rounds', _ZERO_INT),
            ('review_findings', _ZERO_INT),
            ('seconds', _ZERO_REAL),
            ('outcome', _TEXT),
            ('at', 'REAL NOT NULL'),
        ),
        '',
    ),
)

# Fields that only accept a fixed set of values, and fields stored as JSON text.
_ALLOWED_VALUES = {'exec': EXEC, 'ci': CI, 'integ': INTEG, 'post_merge': POST_MERGE}
_JSON_LISTS = ('merge_block', 'checks_summary')
_JSON_FIELDS = (*_JSON_LISTS, 'gate')
_IMMUTABLE = ('sid', 'full_name', 'created_at')

Row = dict[str, Any]


def _ddl(table: str, columns, constraint: str) -> str:
    lines = [f'{name} {declaration}' for name, declaration in columns]
    if constraint:
        lines.append(constraint)
    return f'CREATE TABLE IF NOT EXISTS {table} (\n    ' + ',\n    '.join(lines) + '\n);'


def _parse_json(raw, empty):
    try:
        return json.loads(raw or json.dumps(empty))
    except ValueError:
        return empty


class Store:
    def __init__(self, path: Path = DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        for pragma in ('journal_mode=WAL', 'busy_timeout=5000'):
            connection.execute(f'PRAGMA {pragma}')
        self._db = connection
        self._create_tables()

    def _create_tables(self) -> None:
        script = '\n'.join(_ddl(*table) for table in _TABLES)
        with self._lock:
            self._db.executescript(script)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _all(self, sql: str, params=()) -> list:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params=()):
        """Run one statement and commit; returns the cursor."""
        with self._lock:
            cursor = self._db.execute(sql, params)
            self._db.commit()
            return cursor

    # Work rows

    @staticmethod
    def _decode(record: sqlite3.Row) -> Row:
        row = dict(record)
        for field in _JSON_LISTS:
            row[field] = _parse_json(row.get(field), [])
        row['gate'] = _parse_json(row.get('gate'), {})
        return row

    def _rows(self, sql: str, params=()) -> list[Row]:
        return [self._decode(record) for record in self._all(sql, params)]

    def get(self, sid: str, full_name: str) -> Row | None:
        found = self._rows('SELECT * FROM work WHERE sid=? AND full_name=?', (sid, full_name))
        return found[0] if found else None

    def ensure(self, sid: str, full_name: str, **fields) -> Row:
        now = time.time()
        self._write(
            'INSERT OR IGNORE INTO work (sid, full_name, created_at, updated_at) VALUES (?,?,?,?)',
            (sid, full_name, now, now),
        )
        if fields:
            return self.update(sid, full_name, **fields)
        return self.get(sid, full_name) or {}

    def update(self, sid: str, full_name: str, **fields) -> Row:
        assignments, values = [], []
        for column, value in fields.items():
            if column in _IMMUTABLE or column not in _COLS:
                raise KeyError(column)
            allowed = _ALLOWED_VALUES.get(column)
            if allowed is not None and value not in allowed:
                raise ValueError(f'{column}={value}')
            if column in _JSON_FIELDS:
                value = json.dumps(value, ensure_ascii=False)
            assignments.append(f'{column}=?')
            values.append(value)
        assignments.append('updated_at=?')
        values.append(time.time())
        self._write(
            f'UPDATE work SET {", ".join(assignments)} WHERE sid=? AND full_name=?',
            (*values, sid, full_name),
        )
        return self.get(sid, full_name) or {}

    def for_session(self, sid: str) -> list[Row]:
        return self._rows('SELECT * FROM work WHERE sid=? ORDER BY created_at', (sid,))

    def running(self) -> list[Row]:
        """Rows currently being worked on, pushed or not (used by the cleanup after a restart)."""
        return self._rows("SELECT * FROM work WHERE exec='running'")

    def active(self) -> list[Row]:
        """Rows the watcher has to poll: a pushed commit whose CI or PR has not settled."""
        return self._rows(
            "SELECT * FROM work WHERE head_sha != '' AND ("
            "(ci IN ('pending','running') AND integ != 'merged')"
            " OR integ IN ('pr_open','ready')"
            " OR (integ='merged' AND post_merge='pending'))"
        )

    def ship_pending(self) -> list[Row]:
        """Rows that passed the gate but failed to push or open the PR; github_work retries them."""
        return self._rows("SELECT * FROM work WHERE exec='stuck' AND gate LIKE '%\"ship_failed\"%'")

    def for_repo(self, brain: str, full_name: str) -> list[Row]:
        return self._rows(
            'SELECT * FROM work WHERE brain=? AND lower(full_name)=lower(?)', (brain, full_name)
        )

    def sessions(self, sids: list[str]) -> dict[str, list[Row]]:
        """Rows of many conversations in one query (the chat list shows an icon per conversation)."""
        grouped: dict[str, list[Row]] = {}
        wanted = [sid for sid in sids if sid][:500]
        if not wanted:
            return grouped
        marks = ','.join('?' for _ in wanted)
        for row in self._rows(f'SELECT * FROM work WHERE sid IN ({marks})', wanted):
            grouped.setdefault(row['sid'], []).append(row)
        return grouped

    def delete_session(self, sid: str) -> None:
        with self._lock:
            for table in ('work', 'queue'):
                self._db.execute(f'DELETE FROM {table} WHERE sid=?', (sid,))
            self._db.commit()

    # Steps, for idempotency

    def step_done(self, key: str) -> bool:
        return bool(self._all('SELECT 1 FROM steps WHERE key=?', (key,)))

    def mark_step(self, key: str, result: str = '') -> bool:
        """Record a step; False when it was recorded already (someone else got there first)."""
        cursor = self._write(
            'INSERT OR IGNORE INTO steps (key, done_at, result) VALUES (?,?,?)',
            (key, time.time(), result),
        )
        return cursor.rowcount == 1

    # Check runs

    def save_checks(self, full_name: str, sha: str, runs: list[Row]) -> None:
        seen_at = time.time()
        upsert = (
            'INSERT INTO checks (full_name, sha, name, status, conclusion, url, job_id, seen_at)'
            ' VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(full_name, sha, name) DO UPDATE SET'
            ' status=excluded.status, conclusion=excluded.conclusion, url=excluded.url,'
            ' job_id=excluded.job_id, seen_at=excluded.seen_at'
        )
        with self._lock:
            for run in runs:
                text_fields = tuple(
                    run.get(field) or '' for field in ('name', 'status', 'conclusion', 'url')
                )
                params = (full_name, sha, *text_fields, int(run.get('job_id') or 0), seen_at)
                self._db.execute(upsert, params)
            self._db.commit()

    def checks(self, full_name: str, sha: str) -> list[Row]:
        records = self._all(
            'SELECT * FROM checks WHERE full_name=? AND sha=? ORDER BY name', (full_name, sha)
        )
        return [dict(record) for record in records]

    # Follow-up jobs (spec 11.2): what the person asked for once this chat's PRs are merged

    def queue_add(self, sid: str, text: str) -> int:
        cursor = self._write(
            'INSERT INTO queue (sid, text, created_at) VALUES (?,?,?)', (sid, text, time.time())
        )
        return int(cursor.lastrowid)

    def queue_list(self, sid: str, state: str = 'waiting') -> list[Row]:
        records = self._all('SELECT * FROM queue WHERE sid=? AND state=? ORDER BY id', (sid, state))
        return [dict(record) for record in records]

    def queue_take(self, sid: str) -> Row | None:
        """Oldest waiting job of a chat, flagged as started in the same transaction (never given twice)."""
        with self._lock:
            oldest = self._db.execute(
                "SELECT * FROM queue WHERE sid=? AND state='waiting' ORDER BY id LIMIT 1", (sid,)
            ).fetchone()
            if oldest is None:
                return None
            claimed = self._db.execute(
                "UPDATE queue SET state='started', started_at=? WHERE id=? AND state='waiting'",
                (time.time(), oldest['id']),
            )
            self._db.commit()
            if claimed.rowcount != 1:
                return None
            return dict(oldest)

    def queue_cancel(self, sid: str, qid: int) -> bool:
        cursor = self._write(
            "UPDATE queue SET state='cancelled' WHERE sid=? AND id=? AND state='waiting'",
            (sid, int(qid)),
        )
        return cursor.rowcount == 1

    # Metrics (phase G5)

    def add_metric(self, **m) -> None:
        values = (
            m.get('sid', ''),
            m.get('full_name', ''),
            m.get('engine', ''),
            m.get('model', ''),
            int(bool(m.get('first_push_green'))),
            int(m.get('fix_rounds') or 0),
            int(m.get('review_findings') or 0),
            float(m.get('seconds') or 0),
            m.get('outcome', ''),
            time.time(),
        )
        self._write(
            'INSERT INTO metrics (sid, full_name, engine, model, first_push_green, fix_rounds,'
            ' review_findings, seconds, outcome, at) VALUES (?,?,?,?,?,?,?,?,?,?)',
            values,
        )

    def metrics(self, full_name: str = '') -> list[Row]:
        if full_name:
            sql = 'SELECT * FROM metrics WHERE lower(full_name)=lower(?) ORDER BY at DESC LIMIT 500'
            params = (full_name,)
        else:
            sql, params = 'SELECT * FROM metrics ORDER BY at DESC LIMIT 500', ()
        return [dict(record) for record in self._all(sql, params)]


_STORE: Store | None = None
_STORE_LOCK = threading.Lock()


def store() -> Store:
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = Store()
        return _STORE


def waits_on_ci(r: Row) -> bool:
    """Whether the row's commit is still waiting for CI.

    A merged PR waits for nothing: if it was merged while Naota could not reach GitHub, its CI mark
    keeps the old "pending", and that must not look like work in progress.
    """
    return r.get('integ') != 'merged' and r.get('ci') in ('pending', 'running')


def _matters(row: Row) -> bool:
    """A repo attached to the chat but never pushed and idle says nothing about the chat's GitHub work.

    Without this filter, one merged repo next to an untouched one read as "working" forever.
    """
    if row.get('head_sha') or row['exec'] in ('running', 'stuck'):
        return True
    return waits_on_ci(row) or row['integ'] not in ('', 'no_pr')


def _overall_state(rows: list[Row], running: int, blocked: bool) -> str:
    if blocked:
        # A person must step in: never mask this as "ready" or "working".
        return 'broken'
    if running:
        return 'working'
    integrations = [row['integ'] for row in rows]
    if all(state == 'merged' for state in integrations):
        return 'merged'
    if all(state in ('ready', 'merged') for state in integrations):
        return 'ready'
    return 'working' if any(row['head_sha'] for row in rows) else ''


def icon(rows: list[Row]) -> Row:
    """The conversation's icon from its rows (spec 12.1): the worst state wins, running work is counted.

    Returns {state, running, sub, merged_warning}. state is "" (no GitHub work), working, ready,
    merged or broken; `sub` adds waiting_ci, waiting_review or stuck.
    """
    relevant = [row for row in rows if _matters(row)]
    if not relevant:
        return {'state': '', 'running': 0, 'sub': '', 'merged_warning': False}
    running = sum(1 for row in relevant if row['exec'] == 'running' or waits_on_ci(row))
    has_stuck = any(row['exec'] == 'stuck' for row in relevant)
    has_conflict = any(row['integ'] in ('conflict', 'merge_failed') for row in relevant)
    if has_stuck:
        sub = 'stuck'
    elif any(waits_on_ci(row) for row in relevant):
        sub = 'waiting_ci'
    elif any(row['integ'] == 'ready' for row in relevant):
        sub = 'waiting_review'
    else:
        sub = ''
    merged_but_red = any(
        row['integ'] == 'merged' and row.get('post_merge') == 'red' for row in relevant
    )
    return {
        'state': _overall_state(relevant, running, has_conflict or has_stuck),
        'running': running,
        'sub': sub,
        'merged_warning': merged_but_red,
    }
