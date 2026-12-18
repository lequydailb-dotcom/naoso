"""SQLite home of the Kanban job queue and of the team lanes.

The file sits in NAOTA_STATE_DIR because it is runtime state, never inside a brain that Git may sync.
``tasks.py`` still writes a JSON mirror of each board, for portability and for older builds.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from heapq import merge as merge_sorted
from itertools import islice
from operator import itemgetter
from json import dumps as json_dumps, loads as json_loads
from pathlib import Path
from threading import RLock
from time import time as wall_clock
from typing import Any, Iterable, Iterator
from unicodedata import category as char_category, normalize as unicode_normalize
from uuid import uuid4

import team_migration

# One job, run or event as handed to callers: a plain dict decoded from its row.
Job = dict[str, Any]
# Optional free-form fields a caller may attach (metadata, Q&A extras) and optional artifact lists.
Extra = dict[str, Any] | None
Files = list[Any] | None

VALID_STATUS = set('triage todo ready running review blocked done cancelled archived'.split())
TERMINAL_STATUS = {'done', 'cancelled', 'archived'}
ACTIVE_STATUS = VALID_STATUS - TERMINAL_STATUS

# The Q&A log of a job (`metadata.qa`): how many entries are kept, and how long a question/answer and the
# "work so far" excerpt may be. Enough for the next run to follow the thread, small enough for the prompt.
QA_KEEP, QA_TEXT_MAX, QA_PROGRESS_MAX = 8, 1000, 1500

# ACCEPTANCE_FAILED: block_kind of a finished job whose acceptance check failed; the owner picks "fix and
# rerun" or "accept as is" (not `needs_input`, since no question was asked). ACCEPTANCE_AUTO_FIXES: how many
# failed checks go straight back to the worker before the owner is brought in.
ACCEPTANCE_FAILED, ACCEPTANCE_AUTO_FIXES = 'acceptance_failed', 1

# Statuses of the team (group chat) lane. Kept out of VALID_STATUS on purpose, so the board's drag-and-drop
# (`move`) can never push a Kanban job into a team lane or the other way round.
TEAM_OPEN_STATUS = ('team_queued', 'team_running', 'team_blocked')
_TEAM_BUCKETS = {'team_running': 'running', 'team_queued': 'waiting', 'team_blocked': 'blocked'}

_EMPTY_TEXT = "TEXT NOT NULL DEFAULT ''"
_ZERO_INT = 'INTEGER NOT NULL DEFAULT 0'
# Columns added for the team lane and its acceptance gate, in the order they were introduced.
_TEAM_COLUMNS = [
    ('lane', _EMPTY_TEXT),
    ('team_id', _EMPTY_TEXT),
    ('team_seq', _ZERO_INT),
    ('team_prio', 'INTEGER'),
    ('team_rev', _ZERO_INT),
    ('assignee_key', _EMPTY_TEXT),
    ('coordinator_key', _EMPTY_TEXT),
    ('source_ref', _EMPTY_TEXT),
    ('acceptance_ready', _ZERO_INT),
    ('acceptance_revision', _ZERO_INT),
    ('acceptance_contract_version', _ZERO_INT),
]
_TEAM_ORDER = '(team_prio IS NULL), team_prio, team_seq'
_TEAM_OPEN_SQL = "('team_queued','team_running','team_blocked')"

# SQL pieces shared by many statements.
_RELEASE = "claimed_by='', claim_expires_at=0, current_run_id=''"
_REFUND = 'attempts=CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END'
_NO_BLOCK = "block_kind='', block_reason=''"
_PRE_ACCEPTANCE = '.pre-acceptance'
_SET_BOARD_MODE = 'UPDATE boards SET orchestration=?, updated_at=? WHERE brain_root=?'
_BOARD_SETTINGS = 'SELECT orchestration, updated_at FROM boards WHERE brain_root=?'
_BEAT_SQL = 'UPDATE tasks SET last_heartbeat_at=?, claim_expires_at=?, updated_at=? WHERE id=?'
_KANBAN_STATE_SQL = "SELECT status, metadata_json FROM tasks WHERE id=? AND lane<>'team'"
_SAVE_META_SQL = 'UPDATE tasks SET metadata_json=?, updated_at=? WHERE id=?'
_MIGRATION_ROW = 'INTO task_migrations(migration_key, migrated_at) VALUES (?, ?)'
_BY_KEY_SQL = 'SELECT id FROM tasks WHERE brain_root=? AND idempotency_key=? LIMIT 1'
_TEAM_IN_STATUS = "SELECT * FROM tasks WHERE lane='team' AND status=? ORDER BY updated_at"
_RUNNING_RUN_SQL = "SELECT current_run_id FROM tasks WHERE id=? AND status='running'"
_CODEX_RETRY_NOTE = 'retry after Codex global flag ordering fix'
_BLOCKED_ONLY = ('team_blocked',)
_RUNNING_ONLY = ('team_running',)
_STATUSES_OF_BOARD = 'SELECT status FROM board_counts WHERE brain_root=?'
_COUNTS_OF_BOARD = 'SELECT status, n FROM board_counts WHERE brain_root=?'

_TASKS_TABLE = [
    'id TEXT PRIMARY KEY',
    'brain_root TEXT NOT NULL',
    'title TEXT NOT NULL',
    'normalized_title TEXT NOT NULL',
    "intent TEXT NOT NULL DEFAULT ''",
    "route TEXT NOT NULL DEFAULT 'auto'",
    "capability TEXT NOT NULL DEFAULT 'auto'",
    "execution_mode TEXT NOT NULL DEFAULT 'auto'",
    'priority INTEGER NOT NULL DEFAULT 2',
    "status TEXT NOT NULL DEFAULT 'triage'",
    'needs_approval INTEGER NOT NULL DEFAULT 0',
    "block_kind TEXT NOT NULL DEFAULT ''",
    "block_reason TEXT NOT NULL DEFAULT ''",
    "created_by TEXT NOT NULL DEFAULT 'user'",
    "chat_id TEXT NOT NULL DEFAULT ''",
    "idempotency_key TEXT NOT NULL DEFAULT ''",
    'attempts INTEGER NOT NULL DEFAULT 0',
    'max_attempts INTEGER NOT NULL DEFAULT 3',
    "claimed_by TEXT NOT NULL DEFAULT ''",
    'claim_expires_at REAL NOT NULL DEFAULT 0',
    'not_before REAL NOT NULL DEFAULT 0',
    'last_heartbeat_at REAL NOT NULL DEFAULT 0',
    "current_run_id TEXT NOT NULL DEFAULT ''",
    "result TEXT NOT NULL DEFAULT ''",
    "metadata_json TEXT NOT NULL DEFAULT '{}'",
    "artifacts_json TEXT NOT NULL DEFAULT '[]'",
    'created_at REAL NOT NULL',
    'updated_at REAL NOT NULL',
]
_BASE_SCHEMA = [
    'CREATE TABLE IF NOT EXISTS boards (brain_root TEXT PRIMARY KEY, '
    "orchestration TEXT NOT NULL DEFAULT 'off', paused_reason TEXT NOT NULL DEFAULT '', "
    'created_at REAL NOT NULL, updated_at REAL NOT NULL)',
    'CREATE TABLE IF NOT EXISTS tasks (' + ', '.join(_TASKS_TABLE) + ')',
    'CREATE INDEX IF NOT EXISTS idx_tasks_board_status ON tasks(brain_root, status, priority, created_at)',
    'CREATE INDEX IF NOT EXISTS idx_tasks_claim ON tasks(status, claim_expires_at)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_idempotency ON tasks(brain_root, idempotency_key) '
    "WHERE idempotency_key <> ''",
    'CREATE TABLE IF NOT EXISTS task_dependencies (task_id TEXT NOT NULL, '
    'depends_on_id TEXT NOT NULL, PRIMARY KEY(task_id, depends_on_id))',
    'CREATE TABLE IF NOT EXISTS task_runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, '
    "brain_root TEXT NOT NULL, worker_id TEXT NOT NULL, engine_provider TEXT NOT NULL DEFAULT '', "
    'status TEXT NOT NULL, started_at REAL NOT NULL, heartbeat_at REAL NOT NULL, '
    "finished_at REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', "
    "result TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}')",
    'CREATE INDEX IF NOT EXISTS idx_runs_task ON task_runs(task_id, started_at DESC)',
    'CREATE TABLE IF NOT EXISTS task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, '
    "task_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL, "
    "message TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}', "
    'created_at REAL NOT NULL)',
    'CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, created_at DESC)',
    # The stats of the Tasks page read finished events by type and time (task_stats.kanban_events); without
    # this index that was a scan of every event ever stored, under the store lock.
    'CREATE INDEX IF NOT EXISTS idx_events_type_time ON task_events(event_type, created_at)',
    'CREATE TABLE IF NOT EXISTS task_migrations (migration_key TEXT PRIMARY KEY, migrated_at REAL NOT NULL)',
]
_LATER_SCHEMA = [
    'CREATE INDEX IF NOT EXISTS idx_tasks_team_queue ON tasks(team_id, status, team_prio, team_seq) '
    "WHERE lane='team'",
    'CREATE TABLE IF NOT EXISTS team_queues (team_id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0)',
    'CREATE TABLE IF NOT EXISTS team_quality_required(team_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL)',
    'CREATE TABLE IF NOT EXISTS team_acceptance_applied(task_id TEXT NOT NULL, decision_key TEXT NOT NULL, '
    'revision INTEGER NOT NULL, PRIMARY KEY(task_id,decision_key))',
    # Repeat-job hints the owner waved away, per brain.
    'CREATE TABLE IF NOT EXISTS board_hints_dismissed(brain_root TEXT NOT NULL, hint_key TEXT NOT NULL, '
    'created_at REAL NOT NULL, PRIMARY KEY(brain_root, hint_key))',
    # Newest-first reads of a board by seeks, team lane excluded. `..._updated`: newest finished jobs, jobs
    # done in the last day, jobs due for archiving, the board's latest change. `..._created`: repeat_hints.
    'CREATE INDEX IF NOT EXISTS idx_tasks_board_updated ON tasks(brain_root, status, updated_at) '
    "WHERE lane<>'team'",
    'CREATE INDEX IF NOT EXISTS idx_tasks_board_created ON tasks(brain_root, created_at, created_by) '
    "WHERE lane<>'team'",
    # Finished team jobs only: a team's newest results and the ones since a time, in one walk. A read of the
    # open queue can never be planned onto it, since a query must name both conditions to use it.
    'CREATE INDEX IF NOT EXISTS idx_tasks_team_done ON tasks(team_id, updated_at) '
    "WHERE lane='team' AND status IN ('done','cancelled')",
]


class QueueConflict(Exception):
    """A queue command carried a stale `queue_version` (two tabs, or the dispatcher took a job meanwhile).
    `queue` is the current queue so the page can redraw from the truth (HTTP 409)."""

    def __init__(self, queue: Job):
        super().__init__('queue_version_conflict')
        self.queue: Job = queue


# The Work page polls these every few seconds, so they are kept up to date instead of counted on each read.
# A brain with 200,000 jobs used to pay a quarter of a second per count, under the store lock.
#   board_counts       jobs per brain and status, team lane excluded (as every board read excludes it)
#   board_done_events  `completed` events of those jobs per brain (all-time "time saved", task_stats)
# Triggers keep both right for every writer: this module, an older build after a downgrade, a script. A trigger
# body sticks to plain INSERT/UPDATE: a conflict clause inside it would be overridden by the outer statement.
_PER_STATUS_COLUMNS = 'brain_root TEXT NOT NULL, status TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0'
_PER_BRAIN_COLUMNS = 'brain_root TEXT PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0'
_COUNTS_DDL = f'CREATE TABLE board_counts({_PER_STATUS_COLUMNS}, PRIMARY KEY(brain_root, status))'
_DONE_DDL = f'CREATE TABLE board_done_events({_PER_BRAIN_COLUMNS})'
_BOARD_COUNT_TABLES = {'board_counts': _COUNTS_DDL, 'board_done_events': _DONE_DDL}
_DONE_EVENT = 'completed'


def _changed(*columns: str) -> str:
    """`OLD.a IS NOT NEW.a OR ...`: the WHEN clause of an update trigger."""
    return ' OR '.join(f'OLD.{col} IS NOT NEW.{col}' for col in columns)


def _trigger(event: str, when: str, *steps: str) -> str:
    """`<event> [WHEN <when>] BEGIN <steps> END`."""
    guard = f' WHEN {when}' if when else ''
    return f'{event}{guard} BEGIN {" ".join(steps)} END'


def _board_count_triggers() -> Job:
    """{trigger name: CREATE TRIGGER statement} for the triggers that maintain the two count tables."""
    done = f"'{_DONE_EVENT}'"

    def kanban(ref: str) -> str:
        return f"{ref}.lane<>'team'"

    def slot(ref: str) -> str:
        return f'brain_root={ref}.brain_root AND status={ref}.status'

    def count_in(ref: str) -> str:
        head = f'INSERT INTO board_counts(brain_root, status, n) SELECT {ref}.brain_root, {ref}.status, 0'
        absent = f'NOT EXISTS (SELECT 1 FROM board_counts WHERE {slot(ref)});'
        return f'{head} WHERE {kanban(ref)} AND {absent} UPDATE board_counts SET n=n+1 WHERE {slot(ref)} AND {kanban(ref)};'

    def count_out(ref: str) -> str:
        lower = f'UPDATE board_counts SET n=n-1 WHERE {slot(ref)} AND {kanban(ref)};'
        return f'{lower} DELETE FROM board_counts WHERE {slot(ref)} AND n<=0;'

    def stored_done(ref: str) -> str:
        # The unary plus pins the planner to idx_events_task; a bare `event_type=` made it walk every
        # completed event in the store for each new job.
        return f'(SELECT COUNT(*) FROM task_events WHERE task_id={ref}.id AND +event_type={done})'

    def same_brain(ref: str) -> str:
        return f'brain_root={ref}.brain_root AND {kanban(ref)};'

    def job_added(ref: str) -> str:
        head = f'INSERT INTO board_done_events(brain_root, n) SELECT {ref}.brain_root, 0'
        missing = f'NOT EXISTS (SELECT 1 FROM board_done_events WHERE brain_root={ref}.brain_root);'
        bump = f'UPDATE board_done_events SET n=n+{stored_done(ref)} WHERE {same_brain(ref)}'
        return f'{head} WHERE {kanban(ref)} AND {missing} {bump}'

    def job_removed(ref: str) -> str:
        return f'UPDATE board_done_events SET n=n-{stored_done(ref)} WHERE {same_brain(ref)}'

    def event_brain(ref: str) -> str:
        # Brain of the event's job; no row when the job is gone or belongs to a team.
        return f"(SELECT brain_root FROM tasks WHERE id={ref}.task_id AND lane<>'team')"

    def event_added(ref: str) -> str:
        head = 'INSERT INTO board_done_events(brain_root, n) SELECT t.brain_root, 0 FROM tasks t'
        match = f"t.id={ref}.task_id AND t.lane<>'team' AND {ref}.event_type={done}"
        missing = 'NOT EXISTS (SELECT 1 FROM board_done_events WHERE brain_root=t.brain_root);'
        bump = f'UPDATE board_done_events SET n=n+1 WHERE {ref}.event_type={done}'
        return f'{head} WHERE {match} AND {missing} {bump} AND brain_root={event_brain(ref)};'

    def event_removed(ref: str) -> str:
        lower = f'UPDATE board_done_events SET n=n-1 WHERE {ref}.event_type={done}'
        return f'{lower} AND brain_root={event_brain(ref)};'

    new_done, old_done = f'NEW.event_type={done}', f'OLD.event_type={done}'
    moved = _changed('brain_root', 'status', 'lane')
    relinked = _changed('id', 'brain_root', 'lane')
    retyped = _changed('task_id', 'event_type')
    job_in, job_out = 'AFTER INSERT ON tasks', 'AFTER DELETE ON tasks'
    ev_in, ev_out = 'AFTER INSERT ON task_events', 'AFTER DELETE ON task_events'
    status_upd = 'AFTER UPDATE OF brain_root, status, lane ON tasks'
    link_upd = 'AFTER UPDATE OF id, brain_root, lane ON tasks'
    ev_upd = 'AFTER UPDATE OF task_id, event_type ON task_events'
    tg = {}
    tg['board_counts_ins'] = _trigger(job_in, '', count_in('NEW'), job_added('NEW'))
    tg['board_counts_del'] = _trigger(job_out, '', count_out('OLD'), job_removed('OLD'))
    tg['board_counts_upd'] = _trigger(status_upd, moved, count_out('OLD'), count_in('NEW'))
    tg['board_done_job_upd'] = _trigger(link_upd, relinked, job_removed('OLD'), job_added('NEW'))
    tg['board_done_event_ins'] = _trigger(ev_in, new_done, event_added('NEW'))
    tg['board_done_event_del'] = _trigger(ev_out, old_done, event_removed('OLD'))
    tg['board_done_event_upd'] = _trigger(ev_upd, retyped, event_removed('OLD'), event_added('NEW'))
    return {name: f'CREATE TRIGGER {name} {body}' for name, body in tg.items()}


class QueueError(ValueError):
    """A queue command does not apply to this job (not a team job, already finished...)."""


def now() -> float:
    return wall_clock()


def norm_title(text: str) -> str:
    """Lower case, accents and punctuation dropped, single spaces: the key duplicate titles are matched on."""
    decomposed = unicode_normalize('NFD', (text or '').lower())
    bare = ''.join(ch for ch in decomposed if char_category(ch) != 'Mn')
    spaced = re.sub(r'[^\w\s]', ' ', bare)
    return re.sub(r'\s+', ' ', spaced).strip()


def _json(value: Any) -> str:
    return json_dumps(value, ensure_ascii=False, separators=(',', ':'))


def _marks(count: int) -> str:
    return ','.join('?' * count)


def agent_prefix(idempotency_key: Any) -> str:
    """`agent:<id>:` for a job handed straight to one assistant (key `agent:<id>:<slug>:...`), else ''.

    An assistant works on one such job at a time, so a pile of direct jobs never opens several model turns
    for the same assistant at once. Other assistants and plain Kanban jobs still run in parallel up to
    NAOTA_KANBAN_MAX_WORKERS."""
    key = str(idempotency_key or '')
    if not key.startswith('agent:'):
        return ''
    agent, colon, _rest = key[6:].partition(':')
    if agent and colon:
        return f'agent:{agent}:'
    return ''


def _loads(value: Any, fallback: Any) -> Any:
    """Parsed JSON, or `fallback` when the text is empty or broken."""
    parsed = fallback
    with contextlib.suppress(Exception):
        parsed = json_loads(value or '')
    return parsed


def _with_metadata(row: Any) -> Job:
    """A row as a dict with `metadata_json` parsed into `metadata`."""
    record = dict(row)
    record['metadata'] = _loads(record.pop('metadata_json', '{}'), {})
    return record


def _decoded_task(row: Any) -> Job:
    """A `tasks` row as a dict with its two JSON columns parsed."""
    record = _with_metadata(row)
    record['artifacts'] = _loads(record.pop('artifacts_json', '[]'), [])
    return record


def _qa_entries(meta: dict) -> list:
    return [entry for entry in (meta.get('qa') or []) if isinstance(entry, dict)]


def _empty_team_queue(team_id: str, version: int) -> Job:
    return {'team_id': team_id, 'version': version, 'running': [], 'waiting': [], 'blocked': []}


class TaskStore:
    """A small transactional job database.

    Every write runs inside ``BEGIN IMMEDIATE`` and moves a job only from the status it was read in, so the
    API and the dispatcher can race for the same job without both winning.
    """

    def __init__(self, path: Path):
        self.path = store_file = Path(path)
        store_file.parent.mkdir(parents=True, exist_ok=True)
        # An existing store is copied once before the team-lane columns are added (restore on downgrade).
        team_migration.snapshot_once(self.path, 'tasks', 'lane')
        team_migration.snapshot_once(self.path, 'tasks', 'acceptance_ready', suffix=_PRE_ACCEPTANCE)
        self.quality_prepare = self.quality_prepare_task = None
        self._lock = RLock()
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        for pragma in ('journal_mode=WAL', 'synchronous=NORMAL', 'busy_timeout=5000'):
            connection.execute(f'PRAGMA {pragma}')
        self._db = connection
        self._schema()

    def close(self) -> None:
        with self._locked() as db:
            db.close()

    # ---- connection helpers ----

    @contextlib.contextmanager
    def _locked(self) -> Iterator[sqlite3.Connection]:
        """The connection, held under the store lock (writes made here commit themselves)."""
        with self._lock:
            yield self._db

    @contextlib.contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        """The connection inside one BEGIN IMMEDIATE transaction: committed when the block ends normally,
        rolled back when it raises. An early exit that wrote nothing commits an empty transaction."""
        # sqlite3's own connection context commits on a clean exit and rolls back on any exception.
        with self._lock, self._db:
            self._tx()
            yield self._db

    def _tx(self) -> None:
        self._db.execute('BEGIN IMMEDIATE')

    def _one(self, sql: str, *params: Any) -> sqlite3.Row | None:
        """First row of a query. The caller holds the lock."""
        return self._db.execute(sql, params).fetchone()

    def _rows(self, sql: str, *params: Any) -> list:
        """Every row of a query. The caller holds the lock."""
        return self._db.execute(sql, params).fetchall()

    def _exec(self, sql: str, *params: Any) -> int:
        """Run one statement and return how many rows it changed. The caller holds the lock."""
        return self._db.execute(sql, params).rowcount

    def _jobs(self, sql: str, *params: Any) -> list[Job]:
        """Run a `SELECT * FROM tasks ...` under the lock and decode every job, dependencies included."""
        with self._locked():
            found = self._rows(sql, *params)
        return [self._task_from_row(job) for job in found]

    def _schema(self) -> None:
        with self._locked() as db:
            db.executescript(';\n'.join(_BASE_SCHEMA) + ';')
            # Columns added after stores already existed on users' machines. `not_before` parks a job that hit
            # a plan's usage limit until the reset time, instead of burning every attempt within seconds.
            present = {col['name'] for col in self._rows('PRAGMA table_info(tasks)')}
            if 'not_before' not in present:
                self._exec('ALTER TABLE tasks ADD COLUMN not_before REAL NOT NULL DEFAULT 0')
            # The team lane: team jobs are `tasks` rows with lane='team' and their own `team_*` statuses, so
            # the Kanban pickers (an older build after a downgrade included) never take one. A null
            # `team_prio` means an ordinary, unprioritised job.
            for column, declaration in _TEAM_COLUMNS:
                if column not in present:
                    self._exec(f'ALTER TABLE tasks ADD COLUMN {column} {declaration}')
            db.executescript(';\n'.join(_LATER_SCHEMA) + ';')
            self._board_count_schema()
            # Older builds parked a failed acceptance check as a question with no question in it. Those cards
            # move to the dedicated state, which offers the two buttons instead of an empty reply box.
            sql = """
                UPDATE tasks SET block_kind=?
                WHERE status='blocked' AND block_kind='needs_input' AND lane<>'team'
                    AND block_reason LIKE 'Chưa đạt điều kiện hoàn thành:%'"""
            self._exec(sql, ACCEPTANCE_FAILED)
            db.commit()

    def _board_count_schema(self) -> bool:
        """Create or repair the two count tables and their triggers. Nothing happens when the stored
        definitions equal this module's and `board_counts` still sums to the real number of Kanban jobs;
        otherwise (first start after an update, a changed definition, rows written while the triggers were
        missing) everything is dropped and refilled from the jobs, in one transaction. True after a rebuild."""
        wanted = _board_count_triggers()
        sql = "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'board!_%' ESCAPE '!'"
        trigger_sql = dict(self._rows(sql))
        sql = """
            SELECT name, sql FROM sqlite_master
            WHERE type='table' AND name IN ('board_counts', 'board_done_events')"""
        table_sql = dict(self._rows(sql))
        if trigger_sql == wanted and table_sql == _BOARD_COUNT_TABLES:
            counted = self._one('SELECT COALESCE(SUM(n), 0) FROM board_counts')[0]
            sql = "SELECT COUNT(*) FROM tasks INDEXED BY idx_tasks_board_updated WHERE lane<>'team'"
            if int(counted or 0) == int(self._one(sql)[0] or 0):
                return False
        # A single transaction: no job can slip in between the refill and the new triggers.
        self._tx()
        for trigger in trigger_sql:
            self._exec(f'DROP TRIGGER IF EXISTS "{trigger}"')
        for table, create in _BOARD_COUNT_TABLES.items():
            self._exec(f'DROP TABLE IF EXISTS {table}')
            self._exec(create)
        self._exec("""
            INSERT INTO board_counts(brain_root, status, n)
            SELECT brain_root, status, COUNT(*) FROM tasks
            WHERE lane<>'team' GROUP BY brain_root, status
        """)
        sql = """
            INSERT INTO board_done_events(brain_root, n)
            SELECT t.brain_root, COUNT(*) FROM task_events e JOIN tasks t ON t.id=e.task_id
            WHERE e.event_type=? AND t.lane<>'team' GROUP BY t.brain_root"""
        self._exec(sql, _DONE_EVENT)
        for create in wanted.values():
            self._exec(create)
        self._db.commit()
        return True

    # ---- boards ----

    def ensure_board(self, brain_root: str, orchestration: str = 'off') -> None:
        stamp = now()
        sql = 'INSERT OR IGNORE INTO boards (brain_root, orchestration, created_at, updated_at) VALUES (?, ?, ?, ?)'
        with self._locked() as db:
            self._exec(sql, brain_root, orchestration, stamp, stamp)
            db.commit()

    def set_orchestration(self, brain_root: str, mode: str) -> None:
        self.ensure_board(brain_root, mode)
        with self._locked() as db:
            self._exec(_SET_BOARD_MODE, mode, now(), brain_root)
            db.commit()

    def board_mode(self, brain_root: str) -> str:
        """The board's orchestration mode; reading it creates the board (mode 'off') when missing."""
        self.ensure_board(brain_root, 'off')
        with self._locked():
            found = self._one('SELECT orchestration FROM boards WHERE brain_root=?', brain_root)
        return str(found['orchestration']) if found else 'off'

    def board_roots(self) -> list[str]:
        with self._locked():
            found = self._rows('SELECT brain_root FROM boards ORDER BY brain_root')
        return [str(board['brain_root']) for board in found]

    def _event(
        self,
        task_id: str,
        event_type: str,
        message: str = '',
        run_id: str = '',
        metadata: Extra = None,
    ) -> None:
        sql = """
            INSERT INTO task_events (task_id, run_id, event_type, message, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)"""
        self._exec(sql, task_id, run_id, event_type, message, _json(metadata or {}), now())

    # ---- Kanban jobs: create and read ----

    def enqueue(
        self,
        brain_root: str,
        title: str,
        intent: str,
        route: str = 'auto',
        priority: int = 2,
        deps: Iterable[str] | None = None,
        needs_approval: bool = False,
        created_by: str = 'user',
        chat_id: str = '',
        capability: str = 'auto',
        execution_mode: str = 'auto',
        idempotency_key: str = '',
        status: str = 'triage',
        max_attempts: int = 3,
        task_id: str = '',
        dedupe_title: bool = True,
        metadata: Extra = None,
    ) -> str:
        board = str(brain_root)
        self.ensure_board(board)
        title = (title or intent or 'Task')[:160]
        title_key = norm_title(title)
        stamp = now()
        with self._writing():
            existing = self._existing_job(board, idempotency_key, title_key if dedupe_title else '')
            if existing:
                return existing
            new_id = task_id or f't_{uuid4().hex[:12]}'
            self._insert_task(
                id=new_id,
                brain_root=board,
                title=title,
                normalized_title=title_key,
                intent=intent or title,
                route=route or 'auto',
                capability=capability or 'auto',
                execution_mode=execution_mode or 'auto',
                priority=min(3, max(1, int(priority or 2))),
                status=status if status in VALID_STATUS else 'triage',
                needs_approval=int(bool(needs_approval)),
                created_by=created_by or 'user',
                chat_id=str(chat_id or ''),
                idempotency_key=idempotency_key or '',
                max_attempts=max(1, int(max_attempts or 3)),
                created_at=stamp,
                updated_at=stamp,
                metadata_json=_json(metadata or {}),
            )
            link = 'INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)'
            for parent in dict.fromkeys(str(parent) for parent in (deps or []) if str(parent)):
                self._exec(link, new_id, parent)
            self._event(new_id, 'created', f'created by {created_by or "user"}')
            return new_id

    def _insert_task(self, **columns: Any) -> None:
        """INSERT one `tasks` row from column=value pairs. Inside a write transaction."""
        names, holders = ', '.join(columns), _marks(len(columns))
        self._exec(f'INSERT INTO tasks ({names}) VALUES ({holders})', *columns.values())

    def _existing_job(self, board: str, idempotency_key: str, title_key: str) -> str:
        """Id of a job this enqueue would duplicate: same idempotency key, or (when `title_key` is given)
        an unfinished Kanban job with the same normalised title. '' when there is none."""
        same_key = self._one(_BY_KEY_SQL, board, idempotency_key) if idempotency_key else None
        if same_key:
            return str(same_key['id'])
        if not title_key:
            return ''
        # The index is forced: given `idx_tasks_board_created` the planner walked every job of the brain by
        # age looking for the title, instead of the few unfinished ones.
        open_states = sorted(ACTIVE_STATUS)
        sql = f"""
            SELECT id FROM tasks INDEXED BY idx_tasks_board_status
            WHERE brain_root=? AND normalized_title=? AND lane<>'team'
                AND status IN ({_marks(len(open_states))})
            ORDER BY created_at LIMIT 1"""
        same_title = self._one(sql, board, title_key, *open_states)
        return str(same_title['id']) if same_title else ''

    def _task_from_row(self, row: sqlite3.Row, deps: Files = None) -> Job:
        job = _decoded_task(row)
        job['needs_approval'] = bool(job.get('needs_approval'))
        if deps is None:
            with self._locked():
                deps = self._parents_of([job['id']])[job['id']]
        job['deps'] = deps
        return job

    def get_task(self, task_id: str) -> Job | None:
        with self._locked():
            found = self._one('SELECT * FROM tasks WHERE id=?', task_id)
        return self._task_from_row(found) if found else None

    def open_task_texts(self) -> list[str]:
        """Title, intent and metadata of every unfinished job in every brain (deleting a chat keeps a sent
        file that one of these still mentions)."""
        with self._locked():
            # Distinct statuses come off the status index one seek at a time, then only unfinished jobs are
            # read. The former `NOT IN` filter read every job ever stored.
            in_use = self._rows("""
                WITH RECURSIVE s(v) AS (SELECT MIN(status) FROM tasks UNION ALL
                    SELECT (SELECT MIN(status) FROM tasks WHERE status > s.v) FROM s WHERE s.v IS NOT NULL)
                SELECT v FROM s WHERE v IS NOT NULL""")
            pending = [state[0] for state in in_use if state[0] not in TERMINAL_STATUS]
            found = []
            if pending:
                sql = 'SELECT title, intent, metadata_json FROM tasks INDEXED BY idx_tasks_claim WHERE status IN '
                found = self._rows(f'{sql}({_marks(len(pending))})', *pending)
        return [' '.join(str(cell or '') for cell in job) for job in found]

    def list_tasks(
        self, brain_root: str, include_archived: bool = False, limit: int = 500
    ) -> list[Job]:
        """Jobs of a brain ordered by priority then age, at most `limit`.

        Each status is walked separately along `idx_tasks_board_status` (already priority-then-age inside a
        status) and the walks are merged until `limit`. A single sorted query over the whole brain, plus one
        dependency query per job, cost far more on a long history."""
        board = str(brain_root)
        cap = max(1, min(5000, int(limit)))
        walk = """
            SELECT * FROM tasks INDEXED BY idx_tasks_board_status
            WHERE brain_root=? AND status=? AND lane<>'team'
            ORDER BY priority, created_at LIMIT ?"""
        with self._locked() as db:
            states = [entry[0] for entry in self._rows(_STATUSES_OF_BOARD, board)]
            wanted = [state for state in states if include_archived or state != 'archived']
            with contextlib.ExitStack() as cleanup:
                cursors = [db.execute(walk, (board, state, cap)) for state in wanted]
                for cursor in cursors:
                    cleanup.callback(cursor.close)
                merged = merge_sorted(*cursors, key=itemgetter('priority', 'created_at'))
                picked = list(islice(merged, cap))
            parents = self._parents_of([job['id'] for job in picked])
        return [self._task_from_row(job, parents[job['id']]) for job in picked]

    def _parents_of(self, ids: list) -> Job:
        """{job id: [ids it waits on]} for many jobs, 500 ids per query. Caller holds the lock."""
        waits: dict[str, list] = {job_id: [] for job_id in ids}
        for offset in range(0, len(ids), 500):
            batch = ids[offset : offset + 500]
            sql = f"""
                SELECT task_id, depends_on_id FROM task_dependencies
                WHERE task_id IN ({_marks(len(batch))}) ORDER BY depends_on_id"""
            for link in self._rows(sql, *batch):
                waits[link['task_id']].append(str(link['depends_on_id']))
        return waits

    def live_tasks(
        self, brain_root: str, done_since: float, marker: str, limit: int = 5000
    ) -> list[Job]:
        """The part of `list_tasks(brain_root, False, limit)` that still counts as work in hand: unfinished
        jobs, finished ones whose result contains `marker` (a question left for the owner) and jobs done
        since `done_since`. Same jobs, order and fields as filtering that list.

        Built for the badge on each assistant's card, which used to build (and JSON-parse) thousands of jobs
        to keep a handful. A board holding more than `limit` non-archived jobs still goes through the list,
        so the cut at `limit` lands on the same jobs."""
        board = str(brain_root)
        cap = max(1, min(5000, int(limit)))
        with self._locked():
            per_status = {entry[0]: int(entry[1]) for entry in self._rows(_COUNTS_OF_BOARD, board)}
            states = [state for state in per_status if state != 'archived']
            if sum(per_status[state] for state in states) <= cap:
                picked = []
                if states:
                    sql = f"""
                        SELECT * FROM tasks INDEXED BY idx_tasks_board_status
                        WHERE brain_root=? AND lane<>'team' AND status IN ({_marks(len(states))})
                            AND (status NOT IN ('done', 'cancelled')
                                OR instr(COALESCE(result, ''), ?) > 0 OR (status='done' AND updated_at >= ?))
                        ORDER BY priority, created_at"""
                    picked = self._rows(sql, board, *states, str(marker), float(done_since))
                parents = self._parents_of([job['id'] for job in picked])
                return [self._task_from_row(job, parents[job['id']]) for job in picked]

        def still_live(job: dict) -> bool:
            state = job.get('status')
            unfinished = state not in ('done', 'cancelled', 'archived')
            marked = marker in str(job.get('result') or '')
            fresh = state == 'done' and float(job.get('updated_at') or 0) >= done_since
            return unfinished or marked or fresh

        return [
            job
            for job in self.list_tasks(board, include_archived=False, limit=cap)
            if still_live(job)
        ]

    def mirror_tasks(self, brain_root: str, limit: int = 5000) -> list[Job]:
        """Jobs for the JSON mirror of a board, by priority then age, at most `limit`. While the board holds
        no more than that, it is everything, as `list_tasks(brain_root, True, limit)` returns it.

        Beyond `limit` that list would be the board's OLDEST jobs, so a long-lived brain mirrored thousands
        of archived jobs and none of the current work. A large board therefore mirrors the non-archived jobs
        first and fills the rest with the most recently archived."""
        board = str(brain_root)
        cap = max(1, min(5000, int(limit)))
        with self._locked():
            total = self._one(
                'SELECT COALESCE(SUM(n), 0) FROM board_counts WHERE brain_root=?', board
            )[0]
        if int(total or 0) <= cap:
            return self.list_tasks(board, include_archived=True, limit=cap)
        jobs = self.list_tasks(board, include_archived=False, limit=cap)
        room = cap - len(jobs)
        if room <= 0:
            return jobs
        sql = """
            SELECT * FROM tasks INDEXED BY idx_tasks_board_updated
            WHERE brain_root=? AND status='archived' AND lane<>'team'
            ORDER BY updated_at DESC LIMIT ?"""
        with self._locked():
            archived = self._rows(sql, board, room)
            parents = self._parents_of([job['id'] for job in archived])
        jobs.extend(self._task_from_row(job, parents[job['id']]) for job in archived)
        jobs.sort(key=lambda job: (job['priority'], job['created_at']))
        return jobs

    def board_lists(self, brain_root: str, history_limit: int = 20, cap: int = 500) -> Job:
        """Everything the Work page shows, in a handful of queries.

        Open jobs and history are read separately: history newest first with its own limit, dependencies of
        all of them in one go. Sorting the whole board and cutting at 500 used to hide new jobs behind old
        finished ones, show the 20 oldest results as History and cost 500 queries per poll."""
        board = str(brain_root)
        open_states = sorted(ACTIVE_STATUS)
        keep = max(1, min(500, int(history_limit or 20)))
        open_sql = f"""
            SELECT * FROM tasks WHERE brain_root=? AND lane<>'team'
                AND status IN ({_marks(len(open_states))})
            ORDER BY priority, created_at LIMIT ?"""
        newest_sql = """
            SELECT * FROM tasks INDEXED BY idx_tasks_board_updated
            WHERE brain_root=? AND status=? AND lane<>'team'
            ORDER BY updated_at DESC LIMIT ?"""
        with self._locked():
            open_jobs = self._rows(open_sql, board, *open_states, max(1, int(cap)))
            # The newest results of both finished statuses come straight off idx_tasks_board_updated and
            # the totals off board_counts; the rest of the board is never read.
            finished = []
            for state in ('done', 'cancelled'):
                finished.extend(self._rows(newest_sql, board, state, keep + 1))
            finished = sorted(finished, key=lambda job: -float(job['updated_at']))[: keep + 1]
            per_status = self._rows(_COUNTS_OF_BOARD, board)
            totals = {entry['status']: int(entry['n']) for entry in per_status}
            shown = finished[:keep]
            parents = self._parents_of([job['id'] for job in [*open_jobs, *shown]])
        view = {'open': [self._task_from_row(job, parents[job['id']]) for job in open_jobs]}
        view['history'] = [self._task_from_row(job, parents[job['id']]) for job in shown]
        view.update(history_more=len(finished) > keep, counts=totals)
        return view

    def board_rev(self, brain_root: str) -> str:
        """Cheap fingerprint of a board: adding, removing or changing a job, or a mode switch, alters it."""
        board = str(brain_root)
        # Polled every three seconds. Job count from board_counts, latest change from one seek per status in
        # use, instead of a pass over every job of the brain.
        sql = """
            SELECT COALESCE(SUM(c.n), 0) AS n,
                   COALESCE(MAX((
                       SELECT MAX(updated_at) FROM tasks INDEXED BY idx_tasks_board_updated
                       WHERE brain_root=c.brain_root AND status=c.status AND lane<>'team'
                   )), 0) AS u
            FROM board_counts c WHERE c.brain_root=?"""
        with self._locked():
            summary = self._one(sql, board)
            settings = self._one(_BOARD_SETTINGS, board)
        mode_part = f'{settings["orchestration"]}:{settings["updated_at"]}' if settings else ''
        return f'{int(summary["n"])}:{float(summary["u"]):.6f}:{mode_part}'

    # ---- events and runs ----

    def list_events(self, task_id: str, limit: int = 100) -> list[Job]:
        sql = 'SELECT * FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT ?'
        with self._locked():
            newest = self._rows(sql, task_id, max(1, min(500, int(limit))))
        return [_with_metadata(event) for event in newest[::-1]]

    def _newest_events(self, columns: str, task_ids: list[str], limit: int) -> Iterator[Any]:
        """Rows of the newest `limit` events per job, per job oldest first, 500 jobs per query. The rows
        carry `columns` plus the helper `_rn`. Caller holds the lock."""
        for offset in range(0, len(task_ids), 500):
            batch = task_ids[offset : offset + 500]
            sql = f"""
                SELECT {columns}
                FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY id DESC) AS _rn
                      FROM task_events WHERE task_id IN ({_marks(len(batch))}))
                WHERE _rn <= ? ORDER BY task_id, id ASC"""
            yield from self._rows(sql, *batch, limit)

    def event_lines_bulk(self, task_ids: list[str], limit: int = 20) -> dict[str, list[tuple]]:
        """{task_id: [(created_at, message, event_type), ...]}: the newest `limit` events per job, oldest
        first like `list_events_bulk`, minus the rest of the row. The JSON mirror prints one line per event
        from these fields; parsing every event's metadata for 5,000 jobs was a third of each write."""
        lines: dict[str, list[tuple]] = {job_id: [] for job_id in task_ids}
        if task_ids:
            cap = max(1, min(500, int(limit)))
            with self._locked():
                picked = 'task_id, created_at, message, event_type'
                for event in self._newest_events(picked, task_ids, cap):
                    lines.setdefault(event[0], []).append((event[1], event[2], event[3]))
        return lines

    def list_events_bulk(self, task_ids: list[str], limit: int = 20) -> dict[str, list[Job]]:
        """{task_id: [event, ...]} for many jobs at once instead of one query per job.

        The Kanban snapshot used to call `list_events` for every job of `list_tasks(limit=5000)` after each
        enqueue, each finished worker and each housekeeping pass: cost grew with the board. Batches of 500
        ids, because older SQLite builds allow only 999 parameters and this runs both on users' machines and
        in the Docker image. Per job the order matches `list_events`: oldest to newest."""
        events: dict[str, list[dict]] = {job_id: [] for job_id in task_ids}
        if task_ids:
            cap = max(1, min(500, int(limit)))
            with self._locked():
                for row in self._newest_events('*', task_ids, cap):
                    event = _with_metadata(row)
                    event.pop('_rn', None)
                    events.setdefault(event['task_id'], []).append(event)
        return events

    def list_runs(self, task_id: str, limit: int = 20) -> list[Job]:
        sql = 'SELECT * FROM task_runs WHERE task_id=? ORDER BY started_at DESC LIMIT ?'
        with self._locked():
            newest = self._rows(sql, task_id, max(1, min(100, int(limit))))
        return [_with_metadata(run) for run in newest]

    # ---- dependencies and housekeeping ----

    def promote_dependencies(self, brain_root: str) -> int:
        """Jobs waiting in `todo` whose parents all finished well move on to `ready`."""
        sql = """
            SELECT t.id FROM tasks t WHERE t.brain_root=? AND t.status='todo'
                AND EXISTS (SELECT 1 FROM task_dependencies d WHERE d.task_id=t.id)
                AND NOT EXISTS (SELECT 1 FROM task_dependencies d LEFT JOIN tasks p ON p.id=d.depends_on_id
                    WHERE d.task_id=t.id AND (p.id IS NULL OR p.status NOT IN ('done','archived')))"""
        promote_sql = "UPDATE tasks SET status='ready', updated_at=? WHERE id=? AND status='todo'"
        with self._writing():
            ready_ids = [str(job['id']) for job in self._rows(sql, brain_root)]
            stamp = now()
            for job_id in ready_ids:
                self._exec(promote_sql, stamp, job_id)
                self._event(job_id, 'dependency_ready', 'all dependencies completed')
            return len(ready_ids)

    def waiting_on(self, task_id: str) -> list[Job]:
        """Jobs stuck in `todo` because they depend on `task_id`.

        A blocked parent never reaches `done`, so its children wait silently forever. The blocked-job report
        lists them so the owner sees that fixing this job also frees those."""
        sql = """
            SELECT t.id, t.title FROM task_dependencies d JOIN tasks t ON t.id=d.task_id
            WHERE d.depends_on_id=? AND t.status='todo' ORDER BY t.created_at"""
        with self._locked():
            children = self._rows(sql, task_id)
        return [{'id': str(child['id']), 'title': str(child['title'])} for child in children]

    # How often a job that is running when the server dies gets its attempt back. Past that a cut costs an
    # attempt like any failure, so a job that crashes the server cannot loop forever.
    BOOT_REFUNDS = 2

    def reclaim_boot(self, brain_root: str) -> int:
        """At process start no worker is alive, so every `running` job of the brain was cut by the restart
        (owner, 16/11/2026: work in flight resumes by itself after an update). Each goes back to `ready` at
        once rather than after its lease (`reclaim_stale`, up to 90 s) and gets back the attempt the dead run
        used: a restart is not the job's fault, and on Windows each update is a hard kill, so three updates
        during a long job used to fail it. once_ledger.py still guards the dead run's outside actions. Team
        jobs (`team_running`) are left to the team runner."""
        why = 'server restarted'
        stamp = now()
        cut_sql = """
            SELECT id, attempts, current_run_id FROM tasks WHERE brain_root=? AND status='running'"""
        earlier_sql = """
            SELECT COUNT(*) AS n FROM task_runs WHERE task_id=? AND status='stale' AND error=?"""
        back_sql = f"""
            UPDATE tasks SET status='ready', {_RELEASE}, attempts=MAX(attempts-?, 0), updated_at=?
            WHERE id=? AND status='running'"""
        with self._writing():
            cut = self._rows(cut_sql, brain_root)
            for job in cut:
                job_id = str(job['id'])
                run_id = str(job['current_run_id'] or '')
                earlier = self._one(earlier_sql, job_id, why)['n']
                refund = 0 if int(earlier) >= self.BOOT_REFUNDS else 1
                self._exec(back_sql, refund, stamp, job_id)
                self._close_run(run_id, stamp, why)
                self._event(job_id, 'reclaimed', why, run_id)
            return len(cut)

    def _close_run(self, run_id: str, stamp: float, why: str) -> None:
        """Mark a still-running run stale with `why`; nothing when there is no run id."""
        if run_id:
            sql = "UPDATE task_runs SET status='stale', finished_at=?, error=? WHERE id=? AND status='running'"
            self._exec(sql, stamp, why, run_id)

    def reclaim_stale(self, brain_root: str, active_worker_ids: set[str]) -> int:
        stamp = now()
        why = 'worker heartbeat expired'
        expired_sql = """
            SELECT id, claimed_by, current_run_id FROM tasks
            WHERE brain_root=? AND status='running' AND claim_expires_at > 0 AND claim_expires_at < ?"""
        back_sql = f"UPDATE tasks SET status='ready', {_RELEASE}, updated_at=? WHERE id=? AND status='running'"
        with self._writing():
            expired = self._rows(expired_sql, brain_root, stamp)
            orphans = [job for job in expired if str(job['claimed_by']) not in active_worker_ids]
            for job in orphans:
                job_id = str(job['id'])
                run_id = str(job['current_run_id'] or '')
                self._exec(back_sql, stamp, job_id)
                self._close_run(run_id, stamp, why)
                self._event(job_id, 'reclaimed', why, run_id)
            return len(orphans)

    def archive_old_terminal(self, brain_root: str, age_days: float = 3.0) -> int:
        """Tidy the board: jobs finished (done/cancelled) more than `age_days` ago become `archived`.

        A one-off job does not stay on the Work page forever. Archived jobs are only hidden (`list_tasks`
        skips them by default) and still readable with include_archived=True. Runs on every dispatch pass,
        so it must be idempotent and cheap: only the jobs past the cutoff are read (idx_tasks_board_updated)."""
        stamp = now()
        cutoff = stamp - age_days * 86400
        sql = """
            SELECT id, status FROM tasks INDEXED BY idx_tasks_board_updated
            WHERE brain_root=? AND status IN ('done','cancelled') AND updated_at < ? AND lane<>'team'"""
        archive_sql = "UPDATE tasks SET status='archived', updated_at=? WHERE id=?"
        with self._writing():
            stale = self._rows(sql, brain_root, cutoff)
            for job in stale:
                job_id = str(job['id'])
                self._exec(archive_sql, stamp, job_id)
                note = f'{job["status"]} -> archived: đã kết thúc quá {age_days:g} ngày'
                self._event(job_id, 'auto_archive', note)
            return len(stale)

    # Only FINISHED statuses may ever be deleted. A fixed allow-list, so a bad argument cannot wipe jobs
    # that are waiting or running.
    _PURGEABLE = ('archived', 'cancelled', 'done')

    def _delete_jobs(self, sql: str, *params: Any) -> int:
        """Delete the Kanban jobs a `SELECT id ...` finds, with their events, runs and dependency links, in
        one write transaction. Returns how many."""
        unlink_sql = 'DELETE FROM task_dependencies WHERE task_id=? OR depends_on_id=?'
        with self._writing():
            ids = [str(job['id']) for job in self._rows(sql, *params)]
            for job_id in ids:
                self._exec('DELETE FROM task_events WHERE task_id=?', job_id)
                self._exec('DELETE FROM task_runs WHERE task_id=?', job_id)
                self._exec(unlink_sql, job_id, job_id)
                self._exec('DELETE FROM tasks WHERE id=?', job_id)
            return len(ids)

    def purge_terminal(self, brain_root: str, statuses: tuple = ('archived', 'cancelled')) -> int:
        """Delete finished jobs for good (events, runs and links too). Returns how many.

        Unlike archive_old_terminal (hide, still searchable) this really clears out junk. `done` is kept by
        default because it is the record of what Naota achieved; pass it in `statuses` to clear it as well."""
        kinds = tuple(state for state in statuses if state in self._PURGEABLE)
        if not kinds:
            return 0
        sql = f"SELECT id FROM tasks WHERE brain_root=? AND status IN ({_marks(len(kinds))}) AND lane<>'team'"
        return self._delete_jobs(sql, brain_root, *kinds)

    def clear_board(self, brain_root: str) -> int:
        """Empty the board: every job of the brain EXCEPT the ones a worker is holding.

        Unlike purge_terminal (finished jobs only) this is the owner's decisive wipe. Running jobs stay,
        since deleting one under a live worker leaves an orphan writing to a job that no longer exists."""
        sql = "SELECT id FROM tasks WHERE brain_root=? AND status<>'running' AND lane<>'team'"
        return self._delete_jobs(sql, brain_root)

    # Stopped jobs only the owner can move on (a question, a permission, a result to approve), as opposed to
    # those Naota handles itself (a technical hitch, a usage limit). The Work page and notices split on this.
    OWNER_BLOCK_KINDS = ('needs_input', 'capability', ACCEPTANCE_FAILED)

    @classmethod
    def waits_for_owner(cls, task: Job) -> bool:
        state = str(task.get('status') or '')
        if state == 'review':
            return True
        return state == 'blocked' and str(task.get('block_kind') or '') in cls.OWNER_BLOCK_KINDS

    def _archive_ids(self, ids: list[str], extra_where: str = '') -> None:
        """Archive the given jobs as the owner's "clear all" does. Inside a write transaction."""
        stamp = now()
        sql = f"UPDATE tasks SET status='archived', {_NO_BLOCK}, {_RELEASE}, updated_at=? WHERE id=?{extra_where}"
        for job_id in ids:
            self._exec(sql, stamp, job_id)
            self._event(job_id, 'operator_move', '-> archived: xoá tất cả')

    def archive_attention(self, brain_root: str, owner: bool) -> int:
        """Clear one of the two stopped-job areas: `owner=True` is "Naota is asking you" (review plus the
        owner kinds), False is "Naota is handling it" (every other blocked job). Same rules as
        archive_by_status."""
        stopped_only = " AND status IN ('blocked', 'review')"
        sql = f"SELECT id, status, block_kind FROM tasks WHERE brain_root=? AND lane<>'team'{stopped_only}"
        with self._locked():
            stopped = self._rows(sql, brain_root)
        ids = [str(job['id']) for job in stopped if self.waits_for_owner(dict(job)) == bool(owner)]
        if ids:
            with self._writing():
                self._archive_ids(ids, stopped_only)
        return len(ids)

    def archive_by_status(self, brain_root: str, statuses: tuple) -> int:
        """Archive EVERY job in these statuses and return how many (the "clear all" button of the needs-you
        area). Archived, not deleted, exactly like a row's own remove button, so both paths have the same
        effect and the jobs stay searchable. Running jobs are never touched: removing one under a live
        worker leaves an orphan writing to a record that is gone."""
        kinds = tuple(state for state in statuses if state in VALID_STATUS and state != 'running')
        if not kinds:
            return 0
        sql = f"SELECT id FROM tasks WHERE brain_root=? AND status IN ({_marks(len(kinds))}) AND lane<>'team'"
        with self._writing():
            ids = [str(job['id']) for job in self._rows(sql, brain_root, *kinds)]
            self._archive_ids(ids)
            return len(ids)

    def grant_full(self, task_id: str, reason: str = 'operator grant') -> bool:
        """The owner grants a job full permission and sends it back to run. False when that cannot apply.

        The specifier is told to let the kernel stop outside actions and ask for permission; this is the
        way that request gets answered. Without it the job sat in the needs-you column with a machine
        message, and Retry ran the same blocked path again. A separate `operator_grant` event (not
        `operator_move`) marks in the lifecycle log the moment a person unlocked irreversible outside
        actions for this job."""
        sql = f"""
            UPDATE tasks SET status='ready', execution_mode='full', {_NO_BLOCK}, attempts=0,
                {_RELEASE}, updated_at=?
            WHERE id=?"""
        with self._writing():
            current = self._kanban_row(task_id)
            if not current or current['status'] == 'running':
                return False
            self._exec(sql, now(), task_id)
            note = f'{current["status"]} -> ready, mức quyền = full: {reason}'
            self._event(task_id, 'operator_grant', note)
            return True

    # ---- Kanban jobs: the worker cycle ----

    def next_candidate(self, brain_root: str) -> Job | None:
        busy_sql = """
            SELECT idempotency_key FROM tasks
            WHERE brain_root=? AND status='running' AND idempotency_key LIKE 'agent:%'"""
        # A job parked until a plan's limit resets (`not_before` in the future) is not a candidate, although
        # its status is ready.
        queue_sql = """
            SELECT * FROM tasks
            WHERE brain_root=? AND status IN ('triage','ready') AND not_before <= ?
            ORDER BY CASE status WHEN 'triage' THEN 0 ELSE 1 END, priority, created_at"""
        with self._locked() as db:
            # While an assistant runs one direct job its next one waits; everyone else keeps moving (nobody
            # starves) and that assistant's jobs keep FIFO order within a priority.
            running = self._rows(busy_sql, brain_root)
            busy_agents = {agent_prefix(job['idempotency_key']) for job in running} - {''}
            chosen = None
            for job in db.execute(queue_sql, (brain_root, now())):
                if not busy_agents or agent_prefix(job['idempotency_key']) not in busy_agents:
                    chosen = job
                    break
        return self._task_from_row(chosen) if chosen else None

    def claim(
        self, task_id: str, worker_id: str, lease_seconds: int = 90, engine_provider: str = ''
    ) -> Job | None:
        """Take one chosen job for a worker, atomically."""
        stamp = now()
        run_id = f'run_{uuid4().hex[:14]}'
        take_sql = f"""
            UPDATE tasks SET status='running', attempts=attempts+1, claimed_by=?, claim_expires_at=?,
                not_before=0, last_heartbeat_at=?, current_run_id=?, {_NO_BLOCK}, updated_at=?
            WHERE id=? AND status IN ('triage','ready')"""
        taken = False
        with self._writing():
            job = self._one('SELECT * FROM tasks WHERE id=?', task_id)
            if job and self._may_start(job, stamp):
                expires = stamp + lease_seconds
                taken = self._exec(take_sql, worker_id, expires, stamp, run_id, stamp, task_id) == 1
            if taken:
                board, engine = str(job['brain_root']), engine_provider or ''
                self._open_run(run_id, task_id, board, worker_id, engine, stamp)
                self._event(task_id, 'claimed', f'claimed by {worker_id}', run_id)
        return self.get_task(task_id) if taken else None

    def _may_start(self, job: sqlite3.Row, stamp: float) -> bool:
        """Whether a waiting job can start now. A `ready` job with unfinished parents is parked in `todo`."""
        if job['status'] not in ('triage', 'ready'):
            return False
        task_id, agent = job['id'], agent_prefix(job['idempotency_key'])
        if agent and self._agent_busy(str(job['brain_root']), task_id, agent):
            # The same assistant already runs a direct job, so this one waits its turn. Checked inside
            # the claim transaction: two parallel claims can never start two turns for one assistant.
            return False
        if job['status'] == 'ready' and self._open_parents(task_id):
            self._exec("UPDATE tasks SET status='todo', updated_at=? WHERE id=?", stamp, task_id)
            self._event(task_id, 'waiting_dependency', 'unfinished dependency')
            return False
        return True

    def _agent_busy(self, board: str, task_id: str, agent: str) -> bool:
        sql = """
            SELECT 1 FROM tasks WHERE brain_root=? AND status='running' AND id<>?
                AND substr(idempotency_key, 1, ?)=? LIMIT 1"""
        return self._one(sql, board, task_id, len(agent), agent) is not None

    def _open_parents(self, task_id: str) -> int:
        """How many jobs `task_id` still waits on (missing or not finished well)."""
        sql = """
            SELECT COUNT(*) AS n FROM task_dependencies d LEFT JOIN tasks p ON p.id=d.depends_on_id
            WHERE d.task_id=? AND (p.id IS NULL OR p.status NOT IN ('done','archived'))"""
        return self._one(sql, task_id)['n']

    def _open_run(
        self, run_id: str, task_id: str, board: str, worker_id: str, engine: str, stamp: float
    ) -> None:
        sql = """
            INSERT INTO task_runs
                (id, task_id, brain_root, worker_id, engine_provider, status, started_at, heartbeat_at)
            VALUES (?, ?, ?, ?, ?, 'running', ?, ?)"""
        self._exec(sql, run_id, task_id, board, worker_id, engine, stamp, stamp)

    def _held_run(self, task_id: str, worker_id: str) -> sqlite3.Row | None:
        """The `current_run_id` row of a job `worker_id` is running, or None."""
        sql = "SELECT current_run_id FROM tasks WHERE id=? AND status='running' AND claimed_by=?"
        return self._one(sql, task_id, worker_id)

    def heartbeat(self, task_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
        stamp = now()
        with self._writing():
            held = self._held_run(task_id, worker_id)
            if not held:
                return False
            self._exec(_BEAT_SQL, stamp, stamp + lease_seconds, stamp, task_id)
            run_id = held['current_run_id']
            if run_id:
                self._exec('UPDATE task_runs SET heartbeat_at=? WHERE id=?', stamp, run_id)
            return True

    def _finish(
        self,
        task_id: str,
        worker_id: str,
        status: str,
        result: str = '',
        error: str = '',
        block_kind: str = '',
        block_reason: str = '',
        metadata: Extra = None,
        artifacts: Files = None,
        event_type: str = 'completed',
        not_before: float = 0.0,
        keep_attempt: bool = False,
    ) -> Job | None:
        """End the worker's run with `status`. `not_before`: epoch time before which the dispatcher leaves
        the job alone (parked for a usage limit). `keep_attempt`: give back the attempt `claim` counted,
        because hitting a limit is not the job's failure and three hits in one window would kill it."""
        if status not in VALID_STATUS:
            raise ValueError('invalid task status')
        stamp = now()
        meta_text = _json(metadata or {})
        output = (result or '')[:20000]
        job_sql = """
            UPDATE tasks SET status=?, result=?, block_kind=?, block_reason=?, metadata_json=?,
                artifacts_json=?, claimed_by='', claim_expires_at=0, not_before=?,
                last_heartbeat_at=?, current_run_id='', updated_at=?
            WHERE id=?"""
        run_sql = """
            UPDATE task_runs SET status=?, finished_at=?, heartbeat_at=?, error=?, result=?, metadata_json=?
            WHERE id=?"""
        with self._writing():
            held = self._held_run(task_id, worker_id)
            if not held:
                return None
            run_id = str(held['current_run_id'] or '')
            kind, reason = block_kind or '', (block_reason or '')[:2000]
            later_cols = (_json(artifacts or []), float(not_before or 0.0), stamp, stamp, task_id)
            self._exec(job_sql, status, output, kind, reason, meta_text, *later_cols)
            if keep_attempt:
                self._exec(f'UPDATE tasks SET {_REFUND} WHERE id=?', task_id)
            if run_id:
                outcome = 'completed' if status in ('done', 'review', 'ready') else status
                failure = (error or block_reason or '')[:4000]
                self._exec(run_sql, outcome, stamp, stamp, failure, output, meta_text, run_id)
            self._event(task_id, event_type, block_reason or error or status, run_id, metadata)
        return self.get_task(task_id)

    def complete(
        self,
        task_id: str,
        worker_id: str,
        result: str,
        needs_approval: bool = False,
        metadata: Extra = None,
        artifacts: Files = None,
    ) -> Job | None:
        final = 'review' if needs_approval else 'done'
        payload = {'result': result, 'metadata': metadata, 'artifacts': artifacts}
        return self._finish(task_id, worker_id, final, event_type='completed', **payload)

    def prepared(
        self,
        task_id: str,
        worker_id: str,
        intent: str,
        capability: str,
        execution_mode: str,
        metadata: Extra = None,
    ) -> Job | None:
        stamp = now()
        meta_text = _json(metadata or {})
        job_sql = f"""
            UPDATE tasks SET status='ready', {_REFUND}, intent=?, capability=?, execution_mode=?,
                metadata_json=?, {_RELEASE}, updated_at=?
            WHERE id=?"""
        run_sql = """
            UPDATE task_runs SET status='specified', finished_at=?, heartbeat_at=?, result=?, metadata_json=?
            WHERE id=?"""
        with self._writing():
            held = self._held_run(task_id, worker_id)
            if not held:
                return None
            run_id = str(held['current_run_id'] or '')
            how = (capability or 'files', execution_mode or 'auto')
            self._exec(job_sql, intent, *how, meta_text, stamp, task_id)
            if run_id:
                self._exec(run_sql, stamp, stamp, intent[:20000], meta_text, run_id)
            self._event(task_id, 'specified', f'capability={capability}', run_id, metadata)
        return self.get_task(task_id)

    def block(
        self,
        task_id: str,
        worker_id: str,
        kind: str,
        reason: str,
        result: str = '',
        transient: bool = False,
        not_before: float = 0.0,
        keep_attempt: bool = False,
        metadata: Extra = None,
    ) -> Job | None:
        """Stop a run. `transient=True` sends the job back to ready while attempts remain; `not_before`
        delays that retry, and `keep_attempt` does not count this stop (a plan limit with a known reset
        time: waiting for it is the sure path, there is no reason to spend an attempt)."""
        job = self.get_task(task_id)
        if not job:
            return None
        attempts_left = keep_attempt or int(job['attempts']) < int(job['max_attempts'])
        retry = bool(transient and attempts_left)
        # The job's metadata (the specifier's acceptance criteria) and artifacts are carried over:
        # `_finish` overwrites both columns, and passing nothing used to rerun the job with no criteria.
        kept_meta = (job.get('metadata') or {}) if metadata is None else metadata
        fields = dict(result=result, error=reason, block_kind=kind, block_reason=reason)
        fields['event_type'] = 'retry_scheduled' if retry else 'blocked'
        fields.update(metadata=kept_meta, artifacts=job.get('artifacts') or [])
        fields['not_before'] = float(not_before or 0.0) if retry else 0.0
        fields['keep_attempt'] = bool(keep_attempt and retry)
        return self._finish(task_id, worker_id, 'ready' if retry else 'blocked', **fields)

    def ask(
        self,
        task_id: str,
        worker_id: str,
        question: str,
        result: str = '',
        extra_meta: Extra = None,
        qa_extra: Extra = None,
        clear_keys: tuple[str, ...] = (),
    ) -> Job | None:
        """Block the job as `needs_input` AND log the question in `metadata.qa`.

        `qa_extra` lands on THIS question's entry (e.g. `wf_wait` of a workflow approval step), so the
        answer attaches to the exact place that stopped and not to the whole job.

        Each question is a `{q, asked_at, progress}` entry; `answer` fills in its `a` and the next run reads
        the whole log (the `ask_user` idea of OpenMuse). `progress` is the head of the stopped run's report,
        so the next run knows what was already done. Before this, Retry reran the job from scratch without
        the answer and it asked the same thing again."""
        job = self.get_task(task_id)
        if not job:
            return None
        old_meta = job.get('metadata') or {}
        meta = {key: value for key, value in old_meta.items() if key not in clear_keys}
        entry = {'q': (question or '').strip()[:QA_TEXT_MAX], 'asked_at': now()}
        entry['progress'] = (result or '').strip()[:QA_PROGRESS_MAX]
        entry.update(qa_extra or {})
        meta['qa'] = [*_qa_entries(meta), entry][-QA_KEEP:]
        meta |= extra_meta or {}
        fields = dict(result=result, error=question, block_reason=question, metadata=meta)
        files = job.get('artifacts') or []
        fields.update(block_kind='needs_input', event_type='blocked', artifacts=files)
        return self._finish(task_id, worker_id, 'blocked', **fields)

    def _kanban_row(self, task_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM tasks WHERE id=? AND lane<>'team'", task_id)

    def _requeue_with(self, task_id: str, meta: dict, attempts_sql: str) -> None:
        """Back to `ready` with new metadata, unblocked and released. Inside a write transaction."""
        sql = f"""
            UPDATE tasks SET status='ready', {_NO_BLOCK}, {attempts_sql}, metadata_json=?, {_RELEASE},
                not_before=0, updated_at=?
            WHERE id=?"""
        self._exec(sql, _json(meta), now(), task_id)

    def answer(self, task_id: str, text: str, by: str = 'owner') -> tuple[dict | None, str]:
        """The owner answers a job waiting in `needs_input`: the answer is logged and the job goes to `ready`.

        Returns (task, "") on success, (None, code) otherwise: "not_found", "empty", "not_waiting". The
        attempt spent by the run that asked is given back: asking a person is not a failure, and counting
        it would kill a job after three questions without a single error."""
        text = (text or '').strip()
        if not text:
            return None, 'empty'
        with self._writing():
            job = self._kanban_row(task_id)
            if not job:
                return None, 'not_found'
            if job['status'] != 'blocked' or job['block_kind'] != 'needs_input':
                return None, 'not_waiting'
            meta = _loads(job['metadata_json'], {})
            log = _qa_entries(meta)
            if not log or log[-1].get('a'):
                # Stuck since before the Q&A log existed: the question only lives in block_reason.
                asked = float(job['updated_at'] or now())
                log.append({'q': str(job['block_reason'] or '')[:QA_TEXT_MAX], 'asked_at': asked})
            log[-1].update({'a': text[:QA_TEXT_MAX], 'answered_at': now(), 'by': by})
            meta['qa'] = log[-QA_KEEP:]
            meta.pop('once_pending', None)  # the "was it sent?" question now has its answer
            self._requeue_with(task_id, meta, _REFUND)
            self._event(task_id, 'answered', text[:500], metadata={'by': by})
        return self.get_task(task_id), ''

    # A follow-up goes to any job that is neither running nor waiting for an answer (that one uses `answer`).
    # Finished jobs included: "shorten paragraph 2" on a done job is the usual case.
    FOLLOWUP_STATUS = ('blocked', 'review', 'done', 'cancelled', 'triage', 'todo', 'ready')

    @staticmethod
    def _owner_note_entry(text: str, by: str, progress: str) -> Job:
        """One owner follow-up in the Q&A log. `TasksFeature._hoi_dap` gives it to the next run as the latest
        instruction, which overrides the original goal where they disagree."""
        entry = {'q': 'Chủ nhắn thêm cho việc này', 'a': text[:QA_TEXT_MAX], 'kind': 'followup'}
        entry.update(by=by, asked_at=now(), answered_at=now())
        entry['progress'] = progress.strip()[:QA_PROGRESS_MAX]
        return entry

    @staticmethod
    def _fix_entry(reason: str, by: str, progress: str) -> Job:
        """A Q&A entry carrying the acceptance checker's reason back to the worker."""
        entry = {'kind': 'acceptance_fix', 'q': reason, 'a': reason, 'by': by}
        entry.update(asked_at=now(), answered_at=now())
        entry['progress'] = progress.strip()[:QA_PROGRESS_MAX]
        return entry

    def followup(self, task_id: str, text: str, by: str = 'owner') -> tuple[dict | None, str]:
        """An extra instruction from the owner, then the job goes back to the queue.

        The note joins the Q&A log as an answered entry, with the last report as `progress`, so the next run
        (`TasksFeature._hoi_dap`) builds on what was done instead of starting over and resending things.
        Attempts reset: this is a new instruction, not another try at the old one. Previously Retry was the
        only way to change a stopped or finished job and it ran it unchanged.
        Result: (task, '') on success, otherwise (None, one of empty / not_found / running / waiting)."""
        text = (text or '').strip()
        if not text:
            return None, 'empty'
        with self._writing():
            job = self._kanban_row(task_id)
            if not job:
                return None, 'not_found'
            state = job['status']
            if state == 'running':
                return None, 'running'
            if state == 'blocked' and job['block_kind'] == 'needs_input':
                return None, 'waiting'
            if state not in self.FOLLOWUP_STATUS:
                return None, 'not_found'
            meta = _loads(job['metadata_json'], {})
            note = self._owner_note_entry(text, by, str(job['result'] or ''))
            meta['qa'] = [*_qa_entries(meta), note][-QA_KEEP:]
            meta.pop('once_pending', None)
            if meta.get('acceptance_check') in ('unverified', 'checking', 'failed'):
                meta.pop('acceptance_check', None)
            # New instruction, new piece of work: it earns its own automatic fix round.
            meta.pop('acceptance_fixes', None)
            meta.pop('acceptance_from', None)
            self._requeue_with(task_id, meta, 'attempts=0')
            self._event(task_id, 'followup', text[:500], metadata={'by': by, 'from': state})
        return self.get_task(task_id), ''

    def acceptance_failed(
        self,
        task_id: str,
        worker_id: str,
        why: str,
        result: str = '',
        metadata: Extra = None,
        artifacts: Files = None,
        needs_approval: bool = False,
        auto_fix: bool = True,
    ) -> Job | None:
        """A run finished but failed its acceptance check. For the first `ACCEPTANCE_AUTO_FIXES` failures the
        job returns to its worker with the checker's reason (an `acceptance_fix` Q&A entry the next run
        reads); after that it waits for the owner as `acceptance_failed`. Never a question to the owner,
        who has nothing to answer. A fix round costs no attempt, so even `max_attempts=1` gets one fix.
        `auto_fix=False` (the worker itself said it could not finish, a rerun would stop in the same
        place) skips the fix round."""
        meta = {**(metadata or {})}
        reason = (why or '').strip()[:QA_TEXT_MAX]
        fixes_done = int(meta.get('acceptance_fixes') or 0)
        meta['acceptance_from'] = 'review' if needs_approval else 'done'
        fields = {'result': result, 'error': reason, 'metadata': meta, 'artifacts': artifacts}
        if not auto_fix or fixes_done >= ACCEPTANCE_AUTO_FIXES:
            meta['acceptance_check'] = 'failed'
            fields.update(block_kind=ACCEPTANCE_FAILED, block_reason=reason)
            fields['event_type'] = 'acceptance_failed'
            return self._finish(task_id, worker_id, 'blocked', **fields)
        fix = self._fix_entry(reason, 'checker', result or '')
        meta['qa'] = [*_qa_entries(meta), fix][-QA_KEEP:]
        meta['acceptance_fixes'] = fixes_done + 1
        meta.pop('acceptance_check', None)
        fields.update(event_type='acceptance_retry', keep_attempt=True)
        return self._finish(task_id, worker_id, 'ready', **fields)

    def resolve_acceptance(
        self, task_id: str, decision: str, by: str = 'owner', note: str = ''
    ) -> tuple[dict | None, str]:
        """The owner's choice on an `acceptance_failed` job. "fix" returns it to the worker with the checker's
        reason and fresh attempts; "accept" closes it as done (or back to review when it was waiting for
        approval) with `acceptance_check: accepted`. Returns (task, "") or (None, "bad_decision" |
        "not_found" | "not_waiting").

        `note` (fix only) is the owner's extra instruction for the redo, logged as a follow-up right after the
        checker's reason in the same transaction. A separate `followup` call afterwards would race the
        dispatcher, which may grab the job as soon as it is ready and run it without the note."""
        if decision not in ('fix', 'accept'):
            return None, 'bad_decision'
        note = (note or '').strip()
        with self._writing():
            job = self._kanban_row(task_id)
            if not job:
                return None, 'not_found'
            if job['status'] != 'blocked' or job['block_kind'] != ACCEPTANCE_FAILED:
                return None, 'not_waiting'
            meta = _loads(job['metadata_json'], {})
            reason = str(job['block_reason'] or '').strip()[:QA_TEXT_MAX]
            if decision == 'accept':
                final = 'review' if meta.pop('acceptance_from', '') == 'review' else 'done'
                meta['acceptance_check'] = 'accepted'
                sql = f'UPDATE tasks SET status=?, {_NO_BLOCK}, metadata_json=?, {_RELEASE}, updated_at=? WHERE id=?'
                self._exec(sql, final, _json(meta), now(), task_id)
                self._event(task_id, 'acceptance_accepted', reason[:500], metadata={'by': by})
            else:
                earlier = str(job['result'] or '')
                added = [self._fix_entry(reason, by, earlier)]
                added += [self._owner_note_entry(note, by, earlier)] if note else []
                meta['qa'] = [*_qa_entries(meta), *added][-QA_KEEP:]
                meta.pop('acceptance_check', None)
                meta.pop('acceptance_from', None)
                self._requeue_with(task_id, meta, 'attempts=0')
                self._event(task_id, 'acceptance_fix', reason[:500], metadata={'by': by})
                if note:
                    origin = {'by': by, 'from': job['status']}
                    self._event(task_id, 'followup', note[:500], metadata=origin)
        return self.get_task(task_id), ''

    def set_acceptance(
        self, task_id: str, state: str, why: str = '', handoff: Files = None
    ) -> Job | None:
        """Record a re-check of a finished job. `state`: "checking" while it runs, "ai" when it passed,
        "failed" when it did not, "unverified" when the checker could not run. Only done or review jobs are
        touched. A failed re-check goes straight to the owner as `acceptance_failed` (fix and rerun, or
        accept as is): the owner asked for the check, so nothing is rerun behind their back."""
        with self._writing():
            job = self._one(_KANBAN_STATE_SQL, task_id)
            if not job or job['status'] not in ('done', 'review'):
                return None
            meta = _loads(job['metadata_json'], {})
            if state == 'failed':
                reason = (why or '').strip()[:QA_TEXT_MAX]
                meta.update(acceptance_check='failed', acceptance_from=job['status'])
                sql = """
                    UPDATE tasks SET status='blocked', block_kind=?, block_reason=?, metadata_json=?, updated_at=?
                    WHERE id=?"""
                self._exec(sql, ACCEPTANCE_FAILED, reason, _json(meta), now(), task_id)
                self._event(task_id, 'acceptance_failed', reason[:500])
            else:
                meta['acceptance_check'] = state
                if handoff:
                    # Steps the checker left for the owner ("Left for you") on a passing re-check.
                    meta['handoff'] = self._merged_handoff(meta.get('handoff'), handoff)
                self._exec(_SAVE_META_SQL, _json(meta), now(), task_id)
                if state != 'checking':
                    self._event(task_id, 'acceptance_' + state, why[:500])
        return self.get_task(task_id)

    @staticmethod
    def _merged_handoff(previous: Any, added: list) -> list:
        """Earlier handoff steps plus the new ones not already there, at most ten."""
        kept = [str(step) for step in (previous or []) if str(step).strip()]
        fresh = [str(step).strip() for step in added]
        return (kept + [step for step in fresh if step and step not in kept])[:10]

    # Repeat-job hints: a job the owner keeps asking for by hand is a reminder or workflow waiting to be
    # made. Only jobs a person asked for count; assistants, teams and schedules already run by themselves.
    HINT_SOURCES = ('user', 'chat', 'voice')
    HINT_MIN_COUNT, HINT_WINDOW_DAYS, HINT_SCAN = 3, 60, 300

    @staticmethod
    def hint_words(title: str) -> frozenset:
        """Title words without numbers: "Báo cáo doanh thu 28/10" and "... 4/11" are the same job."""
        kept = (word for word in norm_title(title).split() if len(word) > 1)
        return frozenset(word for word in kept if not any(ch.isdigit() for ch in word))

    def repeat_hints(self, brain_root: str, limit: int = 3) -> list[Job]:
        board = str(brain_root)
        window_start = now() - self.HINT_WINDOW_DAYS * 86400
        sources = self.HINT_SOURCES
        sql = f"""
            SELECT id, title, intent, created_at FROM tasks INDEXED BY idx_tasks_board_created
            WHERE lane<>'team' AND brain_root=? AND created_at>=?
                AND (created_by IN ({_marks(len(sources))}) OR created_by LIKE 'bot:%')
            ORDER BY created_at DESC LIMIT ?"""
        with self._locked():
            recent = self._rows(sql, board, window_start, *sources, self.HINT_SCAN)
            dismissed_sql = 'SELECT hint_key FROM board_hints_dismissed WHERE brain_root=?'
            hidden = {entry['hint_key'] for entry in self._rows(dismissed_sql, board)}
        clusters: list[dict] = []
        for job in recent:
            words = self.hint_words(job['title'])
            if len(words) >= 2:
                alike = (group for group in clusters if self._similar(words, group['words']))
                home = next(alike, None)
                if home is None:
                    home = dict(words=words, count=0, title=job['title'], intent=job['intent'])
                    home.update(task_id=job['id'], last_at=float(job['created_at']))
                    clusters.append(home)
                home['count'] += 1
        hints = []
        keyed = ((' '.join(sorted(group['words'])), group) for group in clusters)
        for key, group in keyed:
            if key in hidden or group['count'] < self.HINT_MIN_COUNT:
                continue
            hint = {'key': key, 'count': group['count'], 'title': group['title']}
            hint['intent'] = str(group['intent'] or '')[:600]
            hint.update(task_id=group['task_id'], last_at=group['last_at'])
            hints.append(hint)
        hints.sort(key=lambda hint: (-hint['count'], -hint['last_at']))
        return hints[:limit]

    @staticmethod
    def _similar(words: frozenset, other: frozenset) -> bool:
        """Two title word sets overlap by at least 70% (Jaccard)."""
        shared = len(words & other)
        return bool(shared) and shared / len(words | other) >= 0.7

    def dismiss_hint(self, brain_root: str, hint_key: str) -> None:
        sql = 'INSERT OR REPLACE INTO board_hints_dismissed(brain_root, hint_key, created_at) VALUES (?, ?, ?)'
        with self._locked() as db:
            self._exec(sql, str(brain_root), str(hint_key)[:500], now())
            db.commit()

    def move(self, task_id: str, status: str, reason: str = 'operator') -> bool:
        if status not in VALID_STATUS:
            return False
        # A manual move also drops any parking time: the owner wants it NOW, even while Naota waits for a
        # plan's limit to reset.
        sql = f'UPDATE tasks SET status=?, {_NO_BLOCK}, {_RELEASE}, not_before=0, updated_at=? WHERE id=?'
        with self._writing():
            current = self._kanban_row(task_id)
            if not current or current['status'] == 'running':
                return False
            self._exec(sql, status, now(), task_id)
            self._event(task_id, 'operator_move', f'{current["status"]} -> {status}: {reason}')
            return True

    def recover_codex_global_flag_blocks(self, brain_root: str) -> int:
        """Retry, once, the jobs blocked by the old Codex argument-order regression.

        Matches only that exact error, so input/operator blocks and other Codex failures stay put."""
        marker = f'recovery:codex-global-flags-v1:{brain_root}'
        find_sql = """
            SELECT id FROM tasks WHERE brain_root=? AND status='blocked'
                AND block_reason LIKE '%unexpected argument%' AND block_reason LIKE '%--ask-for-approval%'"""
        retry_sql = f"""
            UPDATE tasks SET status='ready', {_REFUND}, {_NO_BLOCK}, {_RELEASE}, updated_at=?
            WHERE id=? AND status='blocked'"""
        with self._writing():
            if self._migrated(marker):
                return 0
            hit = self._rows(find_sql, brain_root)
            stamp = now()
            for job in hit:
                job_id = str(job['id'])
                self._exec(retry_sql, stamp, job_id)
                self._event(job_id, 'system_recovered', _CODEX_RETRY_NOTE)
            self._exec(f'INSERT {_MIGRATION_ROW}', marker, stamp)
            return len(hit)

    def _migrated(self, marker: str) -> bool:
        return self._one('SELECT 1 FROM task_migrations WHERE migration_key=?', marker) is not None

    def cancel_running(self, task_id: str, reason: str = 'operator cancel') -> bool:
        stamp = now()
        job_sql = f"""
            UPDATE tasks SET status='cancelled', block_kind='cancelled', block_reason=?, {_RELEASE}, updated_at=?
            WHERE id=?"""
        with self._writing():
            current = self._one(_RUNNING_RUN_SQL, task_id)
            if not current:
                return False
            run_id = current['current_run_id']
            self._exec(job_sql, reason, stamp, task_id)
            if run_id:
                sql = "UPDATE task_runs SET status='cancelled', finished_at=?, error=? WHERE id=?"
                self._exec(sql, stamp, reason, run_id)
            self._event(task_id, 'cancelled', reason, str(run_id or ''))
            return True

    # ---- The team lane (group chats, spec team-chat-design sections 5.4 and 8) ----
    # Every queue change bumps `team_queues.version` in the SAME transaction, the coordinator's claim
    # included. Owner commands carry `expected_version`; a mismatch answers 409 with the fresh queue, so two
    # tabs clicking at once or a claim in between never leave an odd state.

    def _touch_queue(self, team_id: str) -> None:
        sql = """
            INSERT INTO team_queues(team_id, version) VALUES (?, 1)
            ON CONFLICT(team_id) DO UPDATE SET version=version+1"""
        self._exec(sql, team_id)

    def _queue_rev(self, team_id: str) -> int:
        found = self._one('SELECT version FROM team_queues WHERE team_id=?', team_id)
        return int(found['version']) if found else 0

    def _team_row(self, task_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM tasks WHERE id=? AND lane='team'", task_id)

    def enqueue_team(
        self,
        brain_root: str,
        team_id: str,
        title: str,
        intent: str,
        source_ref: str,
        assignee_key: str = '',
        coordinator_key: str = '',
        chat_id: str = '',
        created_by: str = 'owner',
        blocked_kind: str = '',
        blocked_reason: str = '',
    ) -> tuple[str, bool]:
        people = (assignee_key, coordinator_key, chat_id, created_by)
        request = (brain_root, team_id, title, intent, source_ref)
        made = self._insert_team_job(*request, *people, blocked_kind, blocked_reason)
        prepare = self.quality_prepare_task
        if prepare:
            prepare(made[0])
        return made

    def _insert_team_job(
        self,
        brain_root: str,
        team_id: str,
        title: str,
        intent: str,
        source_ref: str,
        assignee_key: str = '',
        coordinator_key: str = '',
        chat_id: str = '',
        created_by: str = 'owner',
        blocked_kind: str = '',
        blocked_reason: str = '',
    ) -> tuple[str, bool]:
        """Append a team job to the end of its queue. Returns (task_id, created).

        `blocked_kind` creates the job already stopped (e.g. `waiting_user` for a job the department mandate
        opens at the approve level) in the same transaction, so no crash can leave it runnable. The
        idempotency key is `source_ref` (the message that gave the job): sending it again returns the
        existing job. Unlike Kanban, titles are never merged: two jobs with one name are two jobs."""
        board = str(brain_root)
        team_id = str(team_id or '').strip()
        source_ref = str(source_ref or '').strip()
        if not (team_id and source_ref):
            raise QueueError('team_id_and_source_ref_required')
        self.ensure_board(board)
        title = (title or intent or 'Việc nhóm')[:160]
        key = f'team:{team_id}:{source_ref}'
        stamp = now()
        with self._writing():
            existing = self._one(_BY_KEY_SQL, board, key)
            if existing:
                return str(existing['id']), False
            last_sql = """
                SELECT COALESCE(MAX(team_seq), 0) AS m FROM tasks WHERE lane='team' AND team_id=?"""
            seq = int(self._one(last_sql, team_id)['m']) + 1
            new_id = f't_{uuid4().hex[:12]}'
            self._insert_task(
                id=new_id,
                brain_root=board,
                title=title,
                normalized_title=norm_title(title),
                intent=intent or title,
                route='team',
                capability='auto',
                execution_mode='auto',
                priority=2,
                status='team_blocked' if blocked_kind else 'team_queued',
                created_by=created_by or 'owner',
                chat_id=str(chat_id or ''),
                idempotency_key=key,
                max_attempts=1,
                created_at=stamp,
                updated_at=stamp,
                lane='team',
                team_id=team_id,
                team_seq=seq,
                team_prio=None,
                team_rev=1,
                assignee_key=assignee_key or '',
                coordinator_key=coordinator_key or '',
                source_ref=source_ref,
                block_kind=str(blocked_kind or ''),
                block_reason=str(blocked_reason or '')[:2000],
            )
            origin = {'source_ref': source_ref}
            self._event(new_id, 'team_queued', f'team {team_id} #{seq}', metadata=origin)
            self._touch_queue(team_id)
            return new_id, True

    def _queue_snapshot(self, team_id: str) -> Job:
        sql = f"""
            SELECT * FROM tasks WHERE lane='team' AND team_id=?
                AND status IN {_TEAM_OPEN_SQL}
            ORDER BY {_TEAM_ORDER}"""
        open_jobs = self._rows(sql, team_id)
        queue: dict[str, Any] = _empty_team_queue(team_id, self._queue_rev(team_id))
        for job in open_jobs:
            queue[_TEAM_BUCKETS[str(job['status'])]].append(_decoded_task(job))
        return queue

    def team_queue(self, team_id: str) -> Job:
        """A team's queue: {version, running, waiting, blocked}, `waiting` in run order."""
        with self._locked():
            return self._queue_snapshot(str(team_id))

    def team_priority(self, task_id: str, prioritize: bool, expected_version: int) -> Job:
        """Prioritise or unprioritise a waiting (or blocked) job and return the new queue.

        Prioritising sets `team_prio = max + 1`, so several prioritised jobs run in the order they were
        clicked; clicking an already prioritised job changes nothing (version unchanged). Unprioritising
        sets null and the job falls back to its `team_seq` place. Never interrupts a running job, never
        calls a model."""
        with self._writing():
            job = self._team_row(task_id)
            if not job:
                raise QueueError('not_team_task')
            team_id = str(job['team_id'])
            if int(expected_version) != self._queue_rev(team_id):
                raise QueueConflict(self._queue_snapshot(team_id))
            if job['status'] not in ('team_queued', 'team_blocked'):
                raise QueueError('not_waiting')
            if bool(prioritize) != (job['team_prio'] is not None):
                rank: int | None = None
                if prioritize:
                    top_sql = """
                        SELECT COALESCE(MAX(team_prio), 0) AS m FROM tasks WHERE lane='team' AND team_id=?"""
                    rank = int(self._one(top_sql, team_id)['m']) + 1
                rank_sql = 'UPDATE tasks SET team_prio=?, updated_at=? WHERE id=?'
                self._exec(rank_sql, rank, now(), task_id)
                kind = 'team_priority' if prioritize else 'team_unpriority'
                self._event(task_id, kind, '' if rank is None else f'prio {rank}')
                self._touch_queue(team_id)
            return self._queue_snapshot(team_id)

    def set_quality_required(self, team_id: str, enabled: bool) -> None:
        sql = """
            INSERT INTO team_quality_required VALUES(?,?)
            ON CONFLICT(team_id) DO UPDATE SET enabled=excluded.enabled"""
        with self._locked() as db:
            self._exec(sql, team_id, int(enabled))
            db.commit()

    def set_acceptance_ready(self, task_id: str, revision: int, contract_version: int) -> None:
        sql = """
            UPDATE tasks SET acceptance_ready=1, acceptance_revision=?, acceptance_contract_version=?
            WHERE id=? AND team_rev=?"""
        with self._locked() as db:
            self._exec(sql, revision, contract_version, task_id, revision)
            db.commit()

    def claim_team_next(
        self,
        team_id: str,
        worker_id: str,
        lease_s: int = 90,
        max_running: int | None = 1,
        task_id: str | None = None,
    ) -> Job | None:
        """Take the head of a team's queue when the team has a free slot (one running job by default).

        Slot check, choice, `team_running`, the `task_runs` row and the version bump share ONE
        `BEGIN IMMEDIATE` transaction, so a team never runs two jobs it should not.

        2026-11-12: `task_id` picks a specific waiting job instead of the head. The team runner uses it when
        a team may run several jobs at once (`max_running` > 1) and the head belongs to a busy assistant. A
        job no longer waiting, or of another team, gives None."""
        team_id = f'{team_id}'
        # Preparation in another store happens before the claim on purpose: a crash leaves the job unready.
        prepare = self.quality_prepare
        if prepare:
            prepare(team_id)
        stamp = now()
        run_id = f'run_{uuid4().hex[:14]}'
        busy_sql = "SELECT COUNT(*) AS n FROM tasks WHERE lane='team' AND team_id=? AND status='team_running'"
        take_sql = f"""
            UPDATE tasks SET status='team_running', attempts=attempts+1, claimed_by=?, claim_expires_at=?,
                last_heartbeat_at=?, current_run_id=?, {_NO_BLOCK}, updated_at=?
            WHERE id=? AND status='team_queued'"""
        with self._writing():
            busy = self._one(busy_sql, team_id)['n']
            # `max_running=None` lifts the cap on a team's parallel jobs (team_runner, 17/11/2026).
            full = max_running is not None and int(busy) >= max(1, int(max_running))
            job = None if full else self._team_pick(team_id, task_id)
            if job is None or not self._quality_ready(team_id, job):
                return None
            picked = str(job['id'])
            self._exec(take_sql, worker_id, stamp + lease_s, stamp, run_id, stamp, picked)
            self._open_run(run_id, picked, str(job['brain_root']), worker_id, '', stamp)
            self._event(picked, 'team_claimed', f'claimed by {worker_id}', run_id)
            self._touch_queue(team_id)
        return self.get_task(picked)

    def _team_pick(self, team_id: str, task_id: str | None) -> sqlite3.Row | None:
        """The named waiting job of the team, or the head of its queue."""
        if task_id:
            sql = "SELECT * FROM tasks WHERE id=? AND lane='team' AND team_id=? AND status='team_queued'"
            return self._one(sql, str(task_id), team_id)
        sql = f"SELECT * FROM tasks WHERE lane='team' AND team_id=? AND status='team_queued' ORDER BY {_TEAM_ORDER} LIMIT 1"
        return self._one(sql, team_id)

    def _quality_ready(self, team_id: str, job: sqlite3.Row) -> bool:
        """False when the team (or the job's contract) requires acceptance criteria that are not prepared
        for the job's current revision yet."""
        flag = self._one('SELECT enabled FROM team_quality_required WHERE team_id=?', team_id)
        if not ((flag and flag[0]) or job['acceptance_contract_version']):
            return True
        return bool(job['acceptance_ready']) and job['acceptance_revision'] == job['team_rev']

    def team_heartbeat(self, task_id: str, worker_id: str, lease_s: int = 90) -> bool:
        stamp = now()
        sql = """
            UPDATE tasks SET last_heartbeat_at=?, claim_expires_at=?
            WHERE id=? AND lane='team' AND status='team_running' AND claimed_by=?"""
        with self._locked() as db:
            touched = self._exec(sql, stamp, stamp + lease_s, task_id, worker_id)
            db.commit()
            return touched == 1

    def _move_team_job(
        self,
        task_id: str,
        allowed_from: tuple,
        status: str,
        event_type: str,
        message: str = '',
        *,
        block_kind: str = '',
        block_reason: str = '',
        result: str | None = None,
        run_status: str = '',
        expected_rev: int | None = None,
        acceptance_decision: str | None = None,
    ) -> str | None:
        """Change a team job's status. Returns the status BEFORE the change, None when it did not apply,
        'applied' when `acceptance_decision` was already recorded. `expected_rev`: apply only while
        `team_rev` is still that revision (compare-and-set in the same transaction, review T1 R7)."""
        stamp = now()
        job_sql = f"""
            UPDATE tasks SET status=?, block_kind=?, block_reason=?, {_RELEASE},
                result=COALESCE(?, result), updated_at=?
            WHERE id=?"""
        run_sql = """
            UPDATE task_runs SET status=?, finished_at=?, heartbeat_at=?, error=?
            WHERE id=? AND status='running'"""
        with self._writing():
            if acceptance_decision and self._decision_recorded(task_id, acceptance_decision):
                return 'applied'
            job = self._team_row(task_id)
            if not job or job['status'] not in allowed_from:
                return None
            if expected_rev is not None and int(job['team_rev'] or 1) != int(expected_rev):
                return None
            stored = None if result is None else str(result)[:20000]
            reason = (block_reason or '')[:2000]
            self._exec(job_sql, status, block_kind, reason, stored, stamp, task_id)
            run_id = str(job['current_run_id'] or '')
            if run_id and run_status:
                self._exec(run_sql, run_status, stamp, stamp, (block_reason or '')[:4000], run_id)
            note = message or block_reason or status
            self._event(task_id, event_type, note, run_id)
            if acceptance_decision:
                record = (task_id, acceptance_decision, int(job['team_rev']))
                self._exec('INSERT INTO team_acceptance_applied VALUES(?,?,?)', *record)
            self._touch_queue(str(job['team_id']))
            return str(job['status'])

    def _decision_recorded(self, task_id, decision_key) -> bool:
        sql = 'SELECT 1 FROM team_acceptance_applied WHERE task_id=? AND decision_key=?'
        return self._one(sql, task_id, decision_key) is not None

    def team_block(self, task_id: str, kind: str, reason: str = '') -> str | None:
        """A blocked job LEAVES its running slot (the queue moves on). `team_seq`/`team_prio` stay, so an
        unblock puts it back where it was."""
        origin = ('team_running', 'team_queued')
        fields = dict(block_kind=str(kind or 'failed'), block_reason=reason, run_status='blocked')
        return self._move_team_job(task_id, origin, 'team_blocked', 'team_blocked', **fields)

    def team_reblock(
        self, task_id: str, kind: str, reason: str = '', *, decision_key=None, expected_rev=None
    ) -> str | None:
        """A blocked job stays blocked for a new reason (approval rejected or revoked, request expired).
        Same queue position; the new kind decides which buttons the owner sees."""
        fields = dict(block_kind=str(kind or 'failed'), block_reason=reason)
        fields.update(acceptance_decision=decision_key, expected_rev=expected_rev)
        move = self._move_team_job
        return move(task_id, _BLOCKED_ONLY, 'team_blocked', 'team_reblocked', **fields)

    def team_unblock(self, task_id: str, *, decision_key=None, expected_rev=None) -> str | None:
        fields = {'acceptance_decision': decision_key, 'expected_rev': expected_rev}
        move = self._move_team_job
        return move(task_id, _BLOCKED_ONLY, 'team_queued', 'team_unblocked', **fields)

    def acceptance_decision_applied(self, task_id: str, decision_key: str) -> bool:
        with self._locked():
            return self._decision_recorded(task_id, decision_key)

    def team_requeue(self, task_id: str, reason: str = '') -> str | None:
        """A running job returns to the queue at its old place (restart before the engine was called)."""
        back = ('team_queued', 'team_requeued', reason)
        return self._move_team_job(task_id, _RUNNING_ONLY, *back, run_status='stale')

    def team_finish(
        self, task_id: str, result: str = '', expected_rev: int | None = None
    ) -> str | None:
        """Close a job as done. With `expected_rev` only while the request was not amended meanwhile: the
        result of an old revision never becomes the result of a newer one (review T1 R7)."""
        fields = {'result': result, 'run_status': 'completed', 'expected_rev': expected_rev}
        return self._move_team_job(task_id, _RUNNING_ONLY, 'done', 'team_done', 'done', **fields)

    def team_finish_reviewed(
        self, task_id: str, result: str = '', expected_rev: int | None = None, *, decision_key=None
    ) -> str | None:
        """The owner accepted the product of a job waiting for acceptance (blocked) -> done, same CAS."""
        fields = dict(result=result, run_status='completed', expected_rev=expected_rev)
        fields['acceptance_decision'] = decision_key
        closing = ('done', 'team_done', 'done (owner accepted)')
        return self._move_team_job(task_id, _BLOCKED_ONLY, *closing, **fields)

    def team_cancel(self, task_id: str, reason: str = 'owner cancel') -> str | None:
        fields = {'block_kind': 'cancelled', 'block_reason': reason, 'run_status': 'cancelled'}
        closing = ('cancelled', 'team_cancelled', reason)
        return self._move_team_job(task_id, TEAM_OPEN_STATUS, *closing, **fields)

    # ---- Naota Core handing jobs to teams ----
    # Team jobs use `metadata_json` for nothing else, so the hand-off lives there: `core` (correlation id,
    # where to report, channel), `core_said` (last status reported), `core_closed` (final report sent).

    def _team_meta_update(self, task_id: str, change) -> None:
        """Apply `change(meta) -> bool` to a team job's metadata and save it when it returns True."""
        with self._locked() as db:
            found = self._one("SELECT metadata_json FROM tasks WHERE id=? AND lane='team'", task_id)
            if not found:
                return
            meta = _loads(found['metadata_json'], {}) or {}
            if change(meta):
                self._exec('UPDATE tasks SET metadata_json=? WHERE id=?', _json(meta), task_id)
                db.commit()

    def team_core_mark(self, task_id: str, info: Job) -> None:
        """Record where a Core-opened team job reports. First write wins: resending the same correlation
        id does not move the report target."""

        def first_mark(meta: dict) -> bool:
            if isinstance(meta.get('core'), dict):
                return False
            meta['core'] = dict(info or {})
            return True

        self._team_meta_update(task_id, first_mark)

    def team_core_watch(self, limit: int = 200) -> list[Job]:
        """Core-opened team jobs whose final report is not out yet, oldest first."""
        sql = """
            SELECT * FROM tasks WHERE lane='team' AND metadata_json LIKE '%"core":{%'
                AND metadata_json NOT LIKE '%"core_closed":true%'
            ORDER BY updated_at LIMIT ?"""
        return self._jobs(sql, int(limit))

    def team_core_find(self, team_id: str, correlation_id: str) -> Job | None:
        """A Core-opened team job by correlation id (the newest on duplicates)."""
        wanted = str(correlation_id or '').strip()
        if not wanted:
            return None
        sql = """
            SELECT * FROM tasks WHERE lane='team' AND team_id=? AND metadata_json LIKE ?
            ORDER BY created_at DESC LIMIT 20"""
        found = self._jobs(sql, team_id, f'%"correlation_id":{_json(wanted)}%')

        def opened_for(job: Job) -> Any:
            return ((job.get('metadata') or {}).get('core') or {}).get('correlation_id')

        return next((job for job in found if opened_for(job) == wanted), None)

    def team_core_said(self, task_id: str, said: str, closed: bool = False) -> None:
        def note_said(meta: dict) -> bool:
            meta['core_said'] = str(said or '')
            if closed:
                meta['core_closed'] = True
            return True

        self._team_meta_update(task_id, note_said)

    def team_amend(self, task_id: str, addition: str) -> int | None:
        """The owner changes the request of an unfinished job: the addition is appended to `intent` and
        `team_rev` goes up."""
        addition = str(addition or '').strip()
        with self._writing():
            job = self._team_row(task_id) if addition else None
            if not job or job['status'] not in TEAM_OPEN_STATUS:
                return None
            revision = int(job['team_rev'] or 1) + 1
            amended = f'{job["intent"] or ""}\n\n[Sửa yêu cầu, bản {revision}] {addition}'[:20000]
            sql = 'UPDATE tasks SET intent=?, team_rev=?, updated_at=? WHERE id=?'
            self._exec(sql, amended, revision, now(), task_id)
            self._event(task_id, 'team_amended', f'rev {revision}')
            self._touch_queue(str(job['team_id']))
            return revision

    def team_set_coordinator(self, task_id: str, coordinator_key: str) -> bool:
        """Switch the coordinating lead of an unfinished job (lead changed midway, spec 6.3)."""
        lead = str(coordinator_key or '')
        sql = f"""
            UPDATE tasks SET coordinator_key=?, updated_at=?
            WHERE id=? AND lane='team' AND status IN ({_marks(len(TEAM_OPEN_STATUS))})"""
        with self._locked() as db:
            changed = self._exec(sql, lead, now(), task_id, *TEAM_OPEN_STATUS) == 1
            if changed:
                self._event(task_id, 'coordinator_changed', lead)
            db.commit()
            return changed

    def team_tasks_by_status(self, status: str) -> list[Job]:
        """Team jobs of every team in one `team_*` status (long-block reminders, recovery)."""
        if status in TEAM_OPEN_STATUS:
            return self._jobs(_TEAM_IN_STATUS, status)
        return []

    def team_running_tasks(self) -> list[Job]:
        """Every `team_running` job of every team, for the team runner's recovery after a restart."""
        return self._jobs("""
            SELECT * FROM tasks WHERE lane='team' AND status='team_running' ORDER BY updated_at
        """)

    def team_take_over(self, task_id: str, worker_id: str, lease_s: int = 90) -> bool:
        """A new process adopts a running job after a restart, keeping its current run."""
        stamp = now()
        sql = """
            UPDATE tasks SET claimed_by=?, claim_expires_at=?, last_heartbeat_at=?, updated_at=?
            WHERE id=? AND lane='team' AND status='team_running'"""
        with self._locked() as db:
            changed = self._exec(sql, worker_id, stamp + lease_s, stamp, stamp, task_id) == 1
            if changed:
                self._event(task_id, 'team_taken_over', f'taken over by {worker_id}')
            db.commit()
            return changed

    def team_set_retry_at(self, task_id: str, at: float) -> None:
        """When a job blocked by a temporary error runs again by itself (`team_retry`). The team lane borrows
        the Kanban `not_before` column; 0 clears it. The team claim ignores it: only the retry tick reads it,
        and only for jobs blocked with `team_retry.BLOCK_KIND`."""
        with self._locked() as db:
            sql = "UPDATE tasks SET not_before=? WHERE id=? AND lane='team'"
            self._exec(sql, float(at or 0.0), str(task_id))
            db.commit()

    def team_retry_due(self, kind: str, at: float, limit: int = 50) -> list[Job]:
        """Jobs blocked with `kind` whose retry time has arrived, oldest first."""
        sql = """
            SELECT * FROM tasks WHERE lane='team' AND status='team_blocked' AND block_kind=?
                AND not_before > 0 AND not_before <= ?
            ORDER BY not_before LIMIT ?"""
        return self._jobs(sql, str(kind), float(at), max(1, min(500, int(limit))))

    def teams_with_waiting(self) -> list[str]:
        sql = "SELECT DISTINCT team_id FROM tasks WHERE lane='team' AND status='team_queued' ORDER BY team_id"
        with self._locked():
            found = self._rows(sql)
        return [str(team['team_id']) for team in found]

    def team_history(self, team_id: str, limit: int = 50) -> list[Job]:
        with self._locked():
            finished = self._team_history_rows(str(team_id), max(1, min(500, int(limit))))
        return [self._task_from_row(job) for job in finished]

    def _team_history_rows(self, team_id: str, limit: int, since: float | None = None) -> list:
        """A team's newest finished jobs, newest first, at most `limit`; with `since` only those finished
        from then on. Read straight off idx_tasks_team_done (otherwise every finished job of the team was
        read and sorted). Caller holds the lock."""
        window, bound = ('', ()) if since is None else (' AND updated_at >= ?', (float(since),))
        sql = f"""
            SELECT * FROM tasks INDEXED BY idx_tasks_team_done
            WHERE lane='team' AND team_id=? AND status IN ('done','cancelled'){window}
            ORDER BY updated_at DESC LIMIT ?"""
        return self._rows(sql, team_id, *bound, limit)

    def team_live_rows(
        self, team_ids: Iterable[str], done_since: float, per_team: int
    ) -> dict[str, Job]:
        """{team_id: {"queue": <like team_queue>, "history": [job, ...]}} for the teams in `team_ids` with an
        open job or one finished since `done_since`; teams with neither are left out. "history" is the
        team's newest `per_team` results cut to those since `done_since`, as `team_history` returns them.

        For counting work in hand across many teams (the badges on assistant cards), which ignores older
        results anyway. Reading each team's queue and history separately grew with the number of teams,
        most of them idle."""
        wanted = list(dict.fromkeys(str(team) for team in team_ids if team))
        live: dict[str, dict] = {}
        per = max(1, min(500, int(per_team)))

        def slot(team_id: str) -> Job:
            if team_id not in live:
                live[team_id] = {'queue': _empty_team_queue(team_id, 0), 'history': []}
            return live[team_id]

        with self._locked():
            for offset in range(0, len(wanted), 300):
                batch = wanted[offset : offset + 300]
                holders = _marks(len(batch))
                open_sql = f"""
                    SELECT * FROM tasks INDEXED BY idx_tasks_team_queue
                    WHERE lane='team' AND team_id IN ({holders})
                        AND status IN {_TEAM_OPEN_SQL}
                    ORDER BY {_TEAM_ORDER}"""
                for job in self._rows(open_sql, *batch):
                    lane = slot(str(job['team_id']))['queue']
                    lane[_TEAM_BUCKETS[str(job['status'])]].append(_decoded_task(job))
                recent_sql = f"""
                    SELECT DISTINCT team_id FROM tasks INDEXED BY idx_tasks_team_done
                    WHERE lane='team' AND team_id IN ({holders}) AND status IN ('done','cancelled')
                        AND updated_at >= ?"""
                for entry in self._rows(recent_sql, *batch, float(done_since)):
                    team = str(entry[0])
                    finished = self._team_history_rows(team, per, done_since)
                    slot(team)['history'] = [self._task_from_row(job) for job in finished]
            present = list(live)
            for offset in range(0, len(present), 300):
                batch = present[offset : offset + 300]
                sql = f'SELECT team_id, version FROM team_queues WHERE team_id IN ({_marks(len(batch))})'
                for entry in self._rows(sql, *batch):
                    live[str(entry['team_id'])]['queue']['version'] = int(entry['version'])
        return live

    def team_open_brief(self, team_id: str, limit: int = 8) -> list[Job]:
        """A team's open jobs for the long-history block (T4): only the needed columns, one query on
        idx_tasks_team_queue, capped. Running first, then prioritised, then queue order."""
        sql = f"""
            SELECT id, title, intent, status, team_rev, team_prio, team_seq, block_kind, block_reason, updated_at
            FROM tasks WHERE lane='team' AND team_id=? AND status IN ({_marks(len(TEAM_OPEN_STATUS))})
            ORDER BY CASE WHEN status='team_running' THEN 0 WHEN status='team_queued' THEN 1 ELSE 2 END,
                team_prio IS NULL, team_prio DESC, team_seq
            LIMIT ?"""
        with self._locked():
            found = self._rows(sql, str(team_id), *TEAM_OPEN_STATUS, max(1, min(100, int(limit))))
        return [dict(job) for job in found]

    def team_last_done(self, team_id: str) -> Job | None:
        """A team's most recently finished job (source of its latest result, T4). Dependencies not read."""
        sql = """
            SELECT id, title, status, result, updated_at FROM tasks
            WHERE lane='team' AND team_id=? AND status='done'
            ORDER BY updated_at DESC LIMIT 1"""
        with self._locked():
            found = self._one(sql, str(team_id))
        return dict(found) if found else None

    # ---- totals ----

    def health(self, brain_root: str | None = None) -> Job:
        """Jobs per status plus how many finished in the last day, for one brain or all of them. Read from
        board_counts and a short range of idx_tasks_board_updated instead of counting every job."""
        scope, args = (' WHERE brain_root=?', (str(brain_root),)) if brain_root else ('', ())
        today_sql = """
            SELECT COUNT(*) FROM tasks INDEXED BY idx_tasks_board_updated
            WHERE brain_root=? AND status='done' AND lane<>'team' AND updated_at>=?"""
        with self._locked():
            sql = f'SELECT status, SUM(n) AS n FROM board_counts{scope} GROUP BY status'
            per_status = self._rows(sql, *args)
            if brain_root:
                boards = [str(brain_root)]
            else:
                sql = "SELECT brain_root FROM board_counts WHERE status='done'"
                boards = [entry[0] for entry in self._rows(sql)]
            day_ago = now() - 86400
            recent = sum(int(self._one(today_sql, board, day_ago)[0] or 0) for board in boards)
        counts = dict.fromkeys(VALID_STATUS, 0)
        for entry in per_status:
            counts[str(entry['status'])] = int(entry['n'])
        return {'counts': counts, 'completed_24h': recent}

    def done_event_count(self, brain_root: str) -> int:
        """`completed` events of the brain's Kanban jobs (board_done_events)."""
        with self._locked():
            found = self._one('SELECT n FROM board_done_events WHERE brain_root=?', str(brain_root))
        return int(found[0] or 0) if found else 0

    # ---- legacy import ----

    def import_legacy(self, brain_root: str, json_path: Path) -> int:
        """Import an old JSON board once, keeping ids and finished states."""
        marker = f'legacy-json:{Path(json_path).resolve()}'
        with self._locked():
            if self._migrated(marker):
                return 0
        legacy: dict = {}
        # An unreadable or malformed file imports as an empty board.
        with contextlib.suppress(Exception):
            if json_path.is_file():
                parsed = json_loads(json_path.read_text(encoding='utf-8'))
                legacy = parsed if isinstance(parsed, dict) else {}
        mode = str(legacy.get('orchestration') or 'off')
        self.ensure_board(brain_root, mode)
        old_jobs = legacy.get('tasks', [])
        count = 0
        for old in old_jobs if isinstance(old_jobs, list) else []:
            # A broken entry is skipped; the rest of the board still comes over.
            with contextlib.suppress(Exception):
                self._import_one(brain_root, old)
                count += 1
        with self._locked() as db:
            self._exec(f'INSERT OR REPLACE {_MIGRATION_ROW}', marker, now())
            self._exec(_SET_BOARD_MODE, mode, now(), brain_root)
            db.commit()
        return count

    def _import_one(self, brain_root: str, old: dict) -> None:
        state = str(old.get('status') or 'triage')
        if state not in VALID_STATUS:
            state = 'triage'
        # No process of the old in-memory dispatcher survives a migration or restart, so a job is never
        # imported as running.
        if state == 'running':
            state = 'ready'
        author = str(old.get('created_by') or 'legacy')
        old_id = str(old.get('id') or '')
        title, intent = old.get('title'), old.get('intent')
        fields = {'title': str(title or intent or 'Task'), 'intent': str(intent or title or '')}
        fields['route'] = str(old.get('route') or 'auto')
        fields['priority'] = int(old.get('priority') or 2)
        fields['deps'] = old.get('deps') or []
        # Every old Learn job forced a review; the autonomous queue now stops only for typed outside writes
        # and for input.
        fields['needs_approval'] = bool(old.get('needs_approval', False)) and author != 'learn'
        fields['chat_id'] = str(old.get('chat_id') or '')
        for key in ('capability', 'execution_mode'):
            fields[key] = str(old.get(key) or 'auto')
        self.enqueue(brain_root, created_by=author, status=state, task_id=old_id, **fields)
        job = self.get_task(old_id)
        if not job or not (old.get('result') or old.get('block_reason')):
            return
        why = old.get('block_reason') or ''
        texts = [
            str(old.get('result') or '')[:20000],
            str(old.get('block_kind') or why),
            str(why)[:2000],
        ]
        times = [float(old.get(key) or now()) for key in ('created_at', 'updated_at')]
        restored = (*texts, *times)
        sql = """
            UPDATE tasks SET result=?, block_kind=?, block_reason=?, created_at=?, updated_at=? WHERE id=?"""
        with self._locked() as db:
            self._exec(sql, *restored, job['id'])
            db.commit()
