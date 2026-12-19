"""History of workflow runs, kept in SQLite under NAOTA_STATE_DIR.

Before this store, pressing Run on the Workflows page streamed the result into a temporary
drawer that vanished on close, and Naota had nowhere to look up how a workflow last went. Every
run is recorded now, whether it started from the Partners page, Kanban, a reminder or a loop,
because the recording wraps `execute_workflow` in main.py rather than each caller.

It is a separate file from kanban.sqlite3 on purpose: the task store is a queue with its own
state transition rules, while run history is an append-only log. Keeping them apart means
neither drags the other along.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import STATE_DIR
import localefmt

TRANG_THAI = ('running', 'done', 'error', 'waiting')
NHAN_TRANG_THAI = {'running': 'đang chạy', 'done': 'xong', 'error': 'lỗi', 'waiting': 'chờ duyệt'}
NHAN_TRANG_THAI_EN = {
    'running': 'running',
    'done': 'done',
    'error': 'error',
    'waiting': 'awaiting review',
}

# Character caps. Tool results go straight into the chat context (API engines cut at 8000), so
# the store keeps enough to read back, not the full text.
TRAN_INPUT = 4000
TRAN_TASK = 2000
TRAN_OUT_BUOC = 4000  # per-step output and every error text
TRAN_OUT_CUOI = 20000  # final output
TRAN_TOM_TAT = 200  # output preview in lists

_TABLE = 'workflow_runs'
# Kept as one literal: tests execute it directly to build a matching database.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY, brain TEXT NOT NULL, slug TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'other', input TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    started_at REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0,
    steps_json TEXT NOT NULL DEFAULT '[]', output TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_wfruns_brain_started ON workflow_runs(brain, started_at DESC);
CREATE INDEX IF NOT EXISTS ix_wfruns_session ON workflow_runs(session_id);
CREATE INDEX IF NOT EXISTS ix_wfruns_task ON workflow_runs(task_id);
"""
_COLUMNS = (
    'id',
    'brain',
    'slug',
    'name',
    'session_id',
    'source',
    'input',
    'status',
    'started_at',
    'finished_at',
    'steps_json',
    'output',
    'error',
    'task_id',
)

# Step fields ghi_buoc understands, with the cap applied to each (None = stored as given).
_STEP_TEXT_CAPS = {'task': TRAN_TASK, 'output': TRAN_OUT_BUOC, 'error': TRAN_OUT_BUOC}
_STEP_IDENTITY_KEYS = ('agent_slug', 'agent_key')
_OPEN_STATUSES = ('running', 'waiting')
_FINISHED_STATUSES = ('done', 'error')


def _clip(value: Any, limit: int) -> str:
    return str(value or '')[:limit]


def _blank_step(index: int) -> Dict[str, Any]:
    return {'i': index, 'agent': '', 'task': '', 'output': '', 'verified': None, 'error': ''}


def _like_literal(text: str) -> str:
    """Escape LIKE wildcards so `text` matches only itself (with ESCAPE '\\')."""
    for special in ('\\', '%', '_'):
        text = text.replace(special, '\\' + special)
    return text


class WorkflowRunStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        for pragma in ('journal_mode=WAL', 'busy_timeout=5000'):
            connection.execute(f'PRAGMA {pragma}')
        self._db = connection
        with self._lock:
            connection.executescript(_SCHEMA)

    def _write(self, sql: str, params) -> None:
        with self._lock:
            self._db.execute(sql, params)
            self._db.commit()

    def _fetch_one(self, sql: str, params):
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    def _fetch_all(self, sql: str, params) -> list:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- writing ----

    def bat_dau(
        self, *, brain: str, slug: str, name: str, input: str, source: str, session_id: str = ''
    ) -> str:
        """Open a new run in state `running`; returns its id."""
        run_id = uuid.uuid4().hex
        values = (
            run_id,
            str(brain),
            str(slug),
            str(name or slug),
            str(session_id or ''),
            str(source or 'other'),
            _clip(input, TRAN_INPUT),
            'running',
            time.time(),
        )
        self._write(
            f'INSERT INTO {_TABLE} (id, brain, slug, name, session_id, source, input, status, '
            'started_at) VALUES (?,?,?,?,?,?,?,?,?)',
            values,
        )
        return run_id

    def ghi_buoc(self, run_id: str, i: int, **fields: Any) -> None:
        """Merge `fields` into step `i`, creating missing steps first.

        Accepted fields: agent, agent_slug, agent_key, task, output, verified, error. `agent` is
        the display name; `agent_slug` and `agent_key` identify WHICH assistant ran the step so
        its Jobs tab on the Partners page can list the run (older runs only have the name).
        """
        index = int(i)
        with self._lock:
            row = self._db.execute(
                f'SELECT steps_json FROM {_TABLE} WHERE id=?', (run_id,)
            ).fetchone()
            if not row:
                return
            steps = json.loads(row['steps_json'] or '[]')
            steps.extend(_blank_step(n) for n in range(len(steps), index + 1))
            step = steps[index]
            if 'agent' in fields:
                step['agent'] = str(fields['agent'] or '')
            for key in _STEP_IDENTITY_KEYS:
                if fields.get(key):
                    step[key] = str(fields[key])
            for key, limit in _STEP_TEXT_CAPS.items():
                if key in fields:
                    step[key] = _clip(fields[key], limit)
            if 'verified' in fields:
                step['verified'] = fields['verified']
            self._db.execute(
                f'UPDATE {_TABLE} SET steps_json=? WHERE id=?',
                (json.dumps(steps, ensure_ascii=False), run_id),
            )
            self._db.commit()

    def ket_thuc(
        self, run_id: str, status: str, *, output: str = '', error: str = '', task_id: str = ''
    ) -> None:
        """Close a run. An empty `output` or `task_id` leaves the stored value untouched."""
        final_status = status if status in TRANG_THAI else 'error'
        final_output = _clip(output, TRAN_OUT_CUOI)
        linked_task = str(task_id or '')
        self._write(
            f'UPDATE {_TABLE} SET status=?, finished_at=?, '
            "output=CASE WHEN ?<>'' THEN ? ELSE output END, error=?, "
            "task_id=CASE WHEN ?<>'' THEN ? ELSE task_id END WHERE id=?",
            (
                final_status,
                time.time(),
                final_output,
                final_output,
                _clip(error, TRAN_OUT_BUOC),
                linked_task,
                linked_task,
                run_id,
            ),
        )

    def close_cut(self, before: float, error: str) -> List[Dict[str, Any]]:
        """Close as `error` every run still `running` that started before `before`.

        `before` is this process's start time: whoever ran those runs is gone, so instead of
        showing "running" forever they get `error` with the reason. The closed rows come back
        (full form) so the host can tell the owner. `waiting` runs (awaiting approval) are not
        running and are left alone.
        """
        cutoff = float(before)
        with self._lock:
            stale = self._db.execute(
                f"SELECT * FROM {_TABLE} WHERE status='running' AND started_at<? "
                'ORDER BY started_at',
                (cutoff,),
            ).fetchall()
            closed = [self._row(row, True) for row in stale]
            if closed:
                self._db.execute(
                    f"UPDATE {_TABLE} SET status='error', finished_at=?, error=? "
                    "WHERE status='running' AND started_at<?",
                    (time.time(), _clip(error, TRAN_OUT_BUOC), cutoff),
                )
                self._db.commit()
        return closed

    # ---- reading ----

    @staticmethod
    def _row(r: sqlite3.Row, day_du: bool) -> Dict[str, Any]:
        """A row as a dict: full (`day_du`) or the short list form with an output preview."""
        record = {column: r[column] for column in _COLUMNS}
        steps = json.loads(record.pop('steps_json') or '[]')
        status = record['status']
        record['steps'] = steps
        record['nhan'] = localefmt.chu(
            NHAN_TRANG_THAI.get(status, status), NHAN_TRANG_THAI_EN.get(status, status)
        )
        if day_du:
            return record
        record['output_tom_tat'] = _clip(record.pop('output'), TRAN_TOM_TAT)
        record['steps'] = [
            {
                'i': step.get('i'),
                'agent': step.get('agent'),
                'verified': step.get('verified'),
                'error': bool(step.get('error')),
            }
            for step in steps
        ]
        return record

    def lay(self, run_id: str) -> Optional[Dict[str, Any]]:
        """One run in full form, or None."""
        found = self._fetch_one(f'SELECT * FROM {_TABLE} WHERE id=?', (run_id,))
        return None if found is None else self._row(found, True)

    def gan_nhat(
        self,
        brain: str,
        *,
        slug: Optional[str] = None,
        session_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Latest runs of a brain (short form), optionally filtered by slug, session or status."""
        optional = (('slug', slug), ('session_id', session_id), ('status', status))
        active = [('brain', str(brain))] + [(column, value) for column, value in optional if value]
        clause = ' AND '.join(f'{column}=?' for column, _ in active)
        params = [value for _, value in active] + [int(limit)]
        found = self._fetch_all(
            f'SELECT * FROM {_TABLE} WHERE {clause} ORDER BY started_at DESC, rowid DESC LIMIT ?',
            params,
        )
        return [self._row(row, False) for row in found]

    def dem_theo_phien(self, session_id: str) -> int:
        """How many runs a chat session started."""
        found = self._fetch_one(f'SELECT COUNT(*) FROM {_TABLE} WHERE session_id=?', (session_id,))
        return int(found[0]) if found else 0

    def tim_theo_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """The newest run linked to a Kanban task (full form), or None."""
        if not task_id:
            return None
        found = self._fetch_one(
            f'SELECT * FROM {_TABLE} WHERE task_id=? ORDER BY started_at DESC LIMIT 1', (task_id,)
        )
        return None if found is None else self._row(found, True)

    def runs_of_agent(
        self, brain: str, agent_slug: str, *, finished_limit: int = 30, open_limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Runs in which `agent_slug` ran at least one step, full form, newest first.

        Open runs (running, waiting) come first, up to `open_limit`, then at most
        `finished_limit` finished ones (done, error). Used by the assistant's Jobs tab.
        """
        slug = str(agent_slug or '')
        if not slug:
            return []
        pattern = f'%"agent_slug": "{_like_literal(slug)}"%'
        batches = ((_OPEN_STATUSES, open_limit), (_FINISHED_STATUSES, finished_limit))
        collected: List[Dict[str, Any]] = []
        with self._lock:
            for (first, second), cap in batches:
                if cap <= 0:
                    continue
                found = self._db.execute(
                    f'SELECT * FROM {_TABLE} WHERE brain=? AND status IN (?,?) '
                    "AND steps_json LIKE ? ESCAPE '\\' "
                    'ORDER BY started_at DESC, rowid DESC LIMIT ?',
                    (str(brain), first, second, pattern, int(cap)),
                ).fetchall()
                collected.extend(self._row(row, True) for row in found)
        return collected

    def moc_moi_nhat_theo_slug(self, brain: str) -> Dict[str, float]:
        """Start time of the latest run of each workflow slug in a brain."""
        found = self._fetch_all(
            f'SELECT slug, MAX(started_at) AS m FROM {_TABLE} WHERE brain=? GROUP BY slug',
            (str(brain),),
        )
        return {row['slug']: float(row['m'] or 0) for row in found}


_STORE: Optional[WorkflowRunStore] = None
_STORE_LOCK = threading.Lock()


def get_store() -> WorkflowRunStore:
    """The process-wide store, opened on first use."""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = WorkflowRunStore(Path(STATE_DIR) / 'workflow_runs.sqlite3')
        return _STORE
