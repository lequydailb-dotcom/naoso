"""Storage for team chats (`team.sqlite3`).

It holds teams, members, the team event log, the internal steps of team jobs, the turn ledger, the
per-agent busy locks, reactions and reply outcomes. Team-level jobs (queue, order, priority) are
NOT here: they live in the `team` lane of `tasks` in `kanban.sqlite3` (task_store.py), because the
queue compare-and-set and claiming the job must share one transaction. Design: team-chat 5.2.

Rules this store keeps:

- A member is identified by the durable `agent_key` the host issues (resonance_store identity
  ledger, `agent_register`), never by slug, so a new agent that reuses a name is not a member and
  does not inherit old work.
- A step (`team_steps`) is an INTERNAL step of one team job (plan, work, help, synthesize,
  reply). Claiming is a compare-and-set `queued -> running`; a step runs at most once.
- The turn ledger (`team_turns`) has one row for EVERY model call: reserved before the engine is
  built, stamped right before the call. Before the stamp a turn can be refunded; after it the turn
  always counts (errors, timeouts, cancels and restarts included).
- The busy lock (`agent_busy`) lets an agent run at most one turn at a time inside ONE team (D3,
  relaxed from "on the whole machine"), with a lease so a dead process frees it. Proactive pulses
  and reviews still hold the whole agent.
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterable, Optional

import config as cfgmod
import team_migration

# One value table shared by direct chats and team chats (spec 14.1 and T2 design 4.1): six emoji
# stored exactly as given ("none" clears it), quality reasons (several allowed) as the review
# signal, an optional speak/silent axis, plus source kinds and statuses written by the host.
from reaction_values import (
    AXES as REACTION_AXES,
    COMMENT_MAX,
    REACTION_EMOJI,
    REACTIONS,
    REASONS as REACTION_REASONS,
    SOURCE_KINDS,
    STATUSES as REACTION_STATUSES,
)

# Public names, including the reaction values other modules import from here.
__all__ = [
    'CAP_MAX',
    'COMMENT_MAX',
    'DEFAULT_CAPS',
    'FIXED_CAPS',
    'GATE_SNAPSHOT_SUFFIX',
    'NonceConflict',
    'OWNER_CAPS',
    'REACTIONS',
    'REACTION_AXES',
    'REACTION_EMOJI',
    'REACTION_REASONS',
    'REACTION_STATUSES',
    'REPLY_OPEN',
    'REPLY_STATUS',
    'RETIRED_CAPS',
    'SOURCE_KINDS',
    'STEP_HELD',
    'STEP_KINDS',
    'STEP_OPEN',
    'STUCK_QUEUED_S',
    'T2_SNAPSHOT_SUFFIX',
    'TAGS_MAX',
    'TAG_CHARS',
    'TEAM_STATUS',
    'TURN_ROLES',
    'TeamError',
    'TeamStore',
    'TurnCapReached',
    'UNLIMITED_CAPS',
    'WORK_MODES',
    'clean_tags',
    'new_team_id',
]

# Limits in "limited authority" mode (spec 12.3, D7). Full authority (T3) may override per team.
DEFAULT_CAPS = {
    'task_turns': 12,  # model turns per job
    'task_steps': 8,  # steps per job
    'help_depth': 2,  # how deep "ask for help" may nest
    'no_progress': 2,  # consecutive turns of one step without progress
    'mentions': 3,  # @ per message
    'daily_turns': None,  # replies per team per day: unlimited since 17/11/2026 (FIXED_CAPS)
    'running_jobs': None,  # jobs at once per team: unlimited since 17/11/2026 (FIXED_CAPS)
    'busy_wait_s': 1800,  # how long to wait on a busy lock before reporting a block
    # T3 part J (design 9): judge batches per team per day (separate from daily_turns), how many
    # members may volunteer on one message (`K`, 0 = off), and how the judge works for an agent
    # whose Resonance is off (1 = code gate plus batch, 0 = code gate only).
    'judge_daily': 40,
    'volunteer_k': 1,
    'judge_off_batch': 1,
    # Members @-ed in one message answer together (1) or one by one in @ order (0, each later one
    # reads the earlier answers, as it used to be).
    'reply_parallel': 1,
    # Jobs a member answering the owner may open per day, coordinated by the leader like any job
    # (0 = off: the leader only proposes and the owner presses Create job).
    'auto_jobs': 5,
    # How many members at most may put an emoji on one message on their own, picked by the judge
    # batch that already runs (no extra model call); 0 = off.
    'react_k': 2,
}
# Caps the owner may change (POST /teams/{id}/caps). `running_jobs` and `no_progress` stay in
# DEFAULT_CAPS so they show and old rows still read, but the SERVER fixes them (GOAL T1 section 9):
# the dispatcher decides how many jobs run together, and the runner stops on two identical results
# in a row (compared by sha), so neither number was ever read.
OWNER_CAPS = (
    'task_turns',
    'task_steps',
    'help_depth',
    'mentions',
    'busy_wait_s',
    'judge_daily',
    'volunteer_k',
    'judge_off_batch',
    'reply_parallel',
    'auto_jobs',
    'react_k',
)
# Caps that offer "Unlimited", stored as None rather than a big number; the runner reads None as no
# limit at all.
UNLIMITED_CAPS = ('task_turns', 'task_steps', 'help_depth', 'judge_daily')
# Upper bounds of the settings that are not turn caps (T3 J): at most 5 volunteers, the judge mode is
# 0 or 1, and so on.
CAP_MAX = {
    'volunteer_k': 5,
    'judge_off_batch': 1,
    'reply_parallel': 1,
    'auto_jobs': 50,
    'react_k': 8,
}
# Server-side limits, not settings. Since 12/11/2026 a team may run several jobs at once, each led by
# a different assistant (team_runner._next_job); since 17/11/2026, at the owner's request, neither
# the number of jobs at once (NAOTA_TEAM_JOBS can still set one) nor the daily number of replies is
# capped. A number saved earlier (by the owner, by "Cho thêm lượt", in a Full authority grant) no
# longer applies; the per-job caps (task_turns, task_steps) still do.
FIXED_CAPS = {'running_jobs': None, 'no_progress': 2, 'daily_turns': None}
# Caps an older page may still send but that are no longer a choice: set_caps drops them quietly.
RETIRED_CAPS = ('daily_turns',)
TEAM_STATUS = ('active', 'paused', 'archived')
STEP_KINDS = ('plan', 'work', 'help', 'synthesize', 'reply')
# A step that waits for the steps before it (a sequential plan); see `TeamStore.add_step(held=...)`.
STEP_HELD = 'held'
# Step states that still have to run or finish: a job with any of them is not done.
STEP_OPEN = ('queued', STEP_HELD, 'running', 'waiting', 'waiting_owner')
TURN_ROLES = (
    'leader_reply',
    'member_reply',
    'plan',
    'work',
    'help',
    'synthesize',
    'member_volunteer',
)
# Life of one chat reply, kept on disk so a page reload or a server restart never loses it:
# queued -> running -> done | error (with a reason and a Retry button).
REPLY_STATUS = ('queued', 'running', 'done', 'error')
REPLY_OPEN = ('queued', 'running')
# A reply stuck in `queued` this long (its background task never started) may be retried.
STUCK_QUEUED_S = 600.0
T2_SNAPSHOT_SUFFIX = '.pre-t2'
GATE_SNAPSHOT_SUFFIX = '.pre-gate'
WORK_MODES = ('gated', 'full')

# Project labels on a team: trimmed, inner spaces squeezed, at most TAG_CHARS characters each, at
# most TAGS_MAX per team, duplicates dropped ignoring case (the first spelling wins).
TAGS_MAX = 8
TAG_CHARS = 40

_IN_CHUNK = 400  # ids per `IN (...)` query when reading many jobs or members at once
_NO_TEAM = 'không có nhóm này'
_LEADER_NOT_MEMBER = 'trưởng nhóm phải là thành viên đang hoạt động của nhóm'

_SCHEMA = """
CREATE TABLE IF NOT EXISTS teams(
  team_id TEXT PRIMARY KEY,
  brain_id TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL,
  leader_key TEXT,
  leader_mode TEXT NOT NULL DEFAULT 'limited',
  status TEXT NOT NULL DEFAULT 'active',
  caps_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS teams_brain ON teams(brain_id, updated_at);

CREATE TABLE IF NOT EXISTS team_members(
  team_id TEXT NOT NULL,
  agent_key TEXT NOT NULL,
  slug_at_join TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'member',
  status TEXT NOT NULL DEFAULT 'active',
  managed_by_team INTEGER NOT NULL DEFAULT 0,
  joined_at REAL NOT NULL,
  left_at REAL,
  PRIMARY KEY(team_id, agent_key)
);
CREATE INDEX IF NOT EXISTS team_members_agent ON team_members(agent_key, status);

CREATE TABLE IF NOT EXISTS team_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  by TEXT NOT NULL DEFAULT '',
  before_json TEXT NOT NULL DEFAULT '{}',
  after_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS team_events_team ON team_events(team_id, id);

CREATE TABLE IF NOT EXISTS team_steps(
  step_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  team_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  agent_key TEXT NOT NULL,
  job_revision INTEGER NOT NULL,
  brief TEXT NOT NULL DEFAULT '',
  input_refs_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'queued',
  parent_step TEXT,
  result_msg_id INTEGER,
  applied INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(task_id, seq)
);

CREATE TABLE IF NOT EXISTS team_turns(
  turn_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL,
  task_id TEXT,
  step_id TEXT,
  agent_key TEXT NOT NULL,
  role TEXT NOT NULL,
  engine TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'reserved',
  engine_at REAL,
  tokens_in INTEGER,
  tokens_out INTEGER,
  cost_usd REAL,
  created_at REAL NOT NULL,
  settled_at REAL
);
CREATE INDEX IF NOT EXISTS team_turns_team ON team_turns(team_id, created_at);
CREATE INDEX IF NOT EXISTS team_turns_task ON team_turns(task_id);
CREATE INDEX IF NOT EXISTS team_turns_created ON team_turns(created_at, turn_id);
CREATE INDEX IF NOT EXISTS team_turns_settled ON team_turns(settled_at);
CREATE INDEX IF NOT EXISTS team_turns_status ON team_turns(status);

CREATE TABLE IF NOT EXISTS agent_busy(
  agent_key TEXT PRIMARY KEY,
  team_id TEXT NOT NULL,
  turn_id TEXT NOT NULL,
  lease_until REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS team_reactions(
  session_id TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  reactor TEXT NOT NULL,
  team_id TEXT NOT NULL,
  agent_key TEXT NOT NULL,
  task_id TEXT,
  value TEXT,
  reasons_json TEXT NOT NULL DEFAULT '[]',
  comment TEXT NOT NULL DEFAULT '',
  content_sha TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY(session_id, message_id, reactor)
);
CREATE INDEX IF NOT EXISTS team_reactions_agent ON team_reactions(team_id, agent_key, updated_at);

CREATE TABLE IF NOT EXISTS team_authority(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id TEXT NOT NULL,
  leader_key TEXT NOT NULL,
  grant_json TEXT NOT NULL DEFAULT '{}',
  granted_by TEXT NOT NULL DEFAULT '',
  granted_at REAL NOT NULL,
  revoked_at REAL,
  revoke_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS team_authority_team ON team_authority(team_id, revoked_at);

CREATE TABLE IF NOT EXISTS team_replies(
  team_id TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  agent_key TEXT NOT NULL,
  seq INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'queued',
  reason TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  attempt INTEGER NOT NULL DEFAULT 1,
  turn_id TEXT,
  result_msg_id INTEGER,
  engine TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY(team_id, message_id, agent_key)
);
CREATE INDEX IF NOT EXISTS team_replies_open ON team_replies(status);

CREATE TABLE IF NOT EXISTS team_reaction_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  reactor TEXT NOT NULL,
  team_id TEXT NOT NULL,
  value TEXT,
  reasons_json TEXT NOT NULL DEFAULT '[]',
  comment TEXT NOT NULL DEFAULT '',
  content_sha TEXT NOT NULL DEFAULT '',
  nonce TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL
);
"""

# Columns added to stores that already exist (ALTER, run once). Every one has a default, so version
# 0.153.x still reads and writes an upgraded store. Old log rows count as already projected
# (`effect_state` defaults to 'done'; nothing is backfilled).
_T2_REACTION_COLS = (
    ('team_reactions', 'source_kind', "TEXT NOT NULL DEFAULT 'owner'"),
    ('team_reactions', 'axis', "TEXT NOT NULL DEFAULT ''"),
    ('team_reactions', 'status', "TEXT NOT NULL DEFAULT 'received'"),
    ('team_reactions', 'status_reason', "TEXT NOT NULL DEFAULT ''"),
    ('team_reactions', 'seen_sha', 'TEXT'),
    ('team_reactions', 'stale', 'INTEGER NOT NULL DEFAULT 0'),
    ('team_reactions', 'revision', 'INTEGER NOT NULL DEFAULT 0'),
    ('team_reactions', 'log_id', 'INTEGER'),
    ('team_reaction_log', 'agent_key', 'TEXT'),
    ('team_reaction_log', 'task_id', 'TEXT'),
    ('team_reaction_log', 'source_kind', "TEXT NOT NULL DEFAULT 'owner'"),
    ('team_reaction_log', 'axis', "TEXT NOT NULL DEFAULT ''"),
    ('team_reaction_log', 'prev_json', 'TEXT'),
    ('team_reaction_log', 'effect_state', "TEXT NOT NULL DEFAULT 'done'"),
    ('team_reaction_log', 'effect_refs_json', 'TEXT'),
)
# A plan part's label and the earlier parts it waits for (`after_json`; NULL keeps the pre-0.437
# meaning of a held step: wait for every step before it).
_PLAN_PART_COLS = (
    ('team_steps', 'part', "TEXT NOT NULL DEFAULT ''"),
    ('team_steps', 'after_json', 'TEXT'),
)
# Later additions, applied in this order after the indexes below.
_LATER_COLS = (
    # When the turn's lesson went into the agent's memory (once, only for accepted output).
    ('team_turns', 'committed_at', 'REAL'),
    # The Full authority row in force WHEN the turn was reserved (GOAL T1 section 9): an older turn
    # never benefits from a later grant. NULL means the turn started in limited mode.
    ('team_turns', 'authority_id', 'INTEGER'),
    # Name and picture of the member while the agent_key could still be resolved, so old messages
    # keep their author after the assistant is deleted and its slug reused.
    ('team_members', 'identity_json', 'TEXT'),
    # Pinned to the top of the list (T5); NULL means not pinned.
    ('teams', 'pinned_at', 'REAL'),
    # Who created the team, from the server's own session. Naota has one owner account, so older
    # teams belong to "owner".
    ('teams', 'created_by', "TEXT NOT NULL DEFAULT 'owner'"),
    # An uploaded team picture (a name in the avatar_upload store); empty = collage of members.
    ('teams', 'avatar_image', "TEXT NOT NULL DEFAULT ''"),
    # The client's create request id: a double click or a resend returns the team already made.
    ('teams', 'client_req_id', 'TEXT'),
    # Project tags shared by several teams for filtering.
    ('teams', 'tags_json', "TEXT NOT NULL DEFAULT '[]'"),
    # Last time the owner worked in the team, so the Team page opens it on every device.
    ('teams', 'owner_at', 'REAL'),
    # Last time the owner read the team; later messages are unread.
    ('teams', 'read_at', 'REAL'),
    # Notifications off: 1 = never notify the owner's devices, not even when called by name.
    ('teams', 'muted', 'INTEGER NOT NULL DEFAULT 0'),
    # Work permission (team_gate.py): `gated` (default, also for old teams) needs an approved
    # request for every outside action; `full` lets the team act without asking.
    ('teams', 'work_mode', "TEXT NOT NULL DEFAULT 'gated'"),
)
_INDEXES_AFTER_REACTIONS = (
    'CREATE INDEX IF NOT EXISTS team_reaction_log_effect ON team_reaction_log(effect_state)',
    # T4: a team's reactions not reviewed yet, for the long history block.
    'CREATE INDEX IF NOT EXISTS team_reactions_status ON team_reactions(team_id, status, updated_at)',
    'CREATE INDEX IF NOT EXISTS team_reaction_log_pair '
    'ON team_reaction_log(session_id, message_id, reactor, id)',
)
_CAP_SETTINGS_TABLE = (
    'CREATE TABLE IF NOT EXISTS team_cap_settings('
    'team_id TEXT NOT NULL, cap TEXT NOT NULL, set_at REAL NOT NULL, '
    'event_id INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(team_id,cap))'
)

# Tables tied to one team, wiped when the owner deletes the team for good. The team's events go
# too: without the team there is nowhere to show them. The shared ledger, judge decisions and
# lessons live in other stores and stay as evidence.
_TEAM_TABLES = (
    'team_members',
    'team_events',
    'team_steps',
    'team_turns',
    'team_reactions',
    'team_authority',
    'team_replies',
    'team_reaction_log',
    'agent_busy',
)


class TeamError(Exception):
    """The operation does not fit the team's current state (the route answers 409 or 400)."""


class NonceConflict(TeamError):
    """The `nonce` was already used for another message (409, never "saved" for an unchanged one)."""


class TurnCapReached(TeamError):
    """A turn reservation hit a cap (`cap` is "daily_turns" or "task_turns"); nothing was written."""

    def __init__(self, cap: str):
        super().__init__(cap)
        self.cap = cap


def _j(value: Any) -> str:
    """Stable JSON text for storage."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _marks(count: int) -> str:
    return ','.join('?' * count)


def _chunks(items: list, size: int = _IN_CHUNK):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _opt(row, name: str, default: Any = None) -> Any:
    """A column that older stores may lack."""
    return row[name] if name in row.keys() else default


def clean_tags(tags: Any) -> list:
    if isinstance(tags, str):
        tags = tags.split(',')
    if not isinstance(tags, (list, tuple)):
        raise TeamError('nhãn phải là một danh sách chữ')
    kept: list = []
    seen_lower = set()
    for raw in tags:
        tag = ' '.join(str(raw or '').split())[:TAG_CHARS].strip()
        if tag and tag.lower() not in seen_lower:
            seen_lower.add(tag.lower())
            kept.append(tag)
            if len(kept) >= TAGS_MAX:
                break
    return kept


def _tags_from_json(raw: Any) -> list:
    try:
        parsed = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(tag) for tag in parsed if str(tag).strip()]


def new_team_id() -> str:
    return 'tm_' + secrets.token_hex(8)


def _column_names(conn, table: str) -> set:
    return {info[1] for info in conn.execute(f'PRAGMA table_info({table})').fetchall()}


def _ensure_columns(conn, additions: Iterable[tuple]) -> list:
    """Add each missing (table, column, declaration); returns the columns that were added."""
    added = []
    for table, column, declaration in additions:
        if column not in _column_names(conn, table):
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
            added.append((table, column))
    return added


@contextmanager
def _immediate(store):
    """BEGIN IMMEDIATE ... COMMIT on a fresh connection, ROLLBACK when the block raises."""
    conn = store._conn()
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
    except BaseException:
        try:
            conn.execute('ROLLBACK')
        finally:
            conn.close()
        raise
    try:
        conn.execute('COMMIT')
    finally:
        conn.close()


class TeamStore:
    # Other stores and tests open transactions as `store._Tx(store)`.
    _Tx = staticmethod(_immediate)

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else Path(cfgmod.STATE_DIR) / 'team.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A store from an older version is copied once before each schema step that a downgrade
        # would need to undo: the T2 reaction columns, the approval gate column, the cap settings.
        team_migration.snapshot_once(self.path, 'team_reactions', 'axis', suffix=T2_SNAPSHOT_SUFFIX)
        team_migration.snapshot_once(self.path, 'teams', 'work_mode', suffix=GATE_SNAPSHOT_SUFFIX)
        team_migration.snapshot_before_table(
            self.path, 'teams', 'team_cap_settings', '.pre-acceptance'
        )
        with closing(self._conn()) as conn:
            self._migrate(conn)

    @staticmethod
    def _migrate(conn) -> None:
        conn.executescript(_SCHEMA)
        conn.execute(_CAP_SETTINGS_TABLE)
        _ensure_columns(conn, [('team_cap_settings', 'event_id', 'INTEGER NOT NULL DEFAULT 0')])
        _ensure_columns(conn, _T2_REACTION_COLS + _PLAN_PART_COLS)
        for statement in _INDEXES_AFTER_REACTIONS:
            conn.execute(statement)
        if ('teams', 'read_at') in _ensure_columns(conn, _LATER_COLS):
            # Teams that existed before unread counts count as fully read at upgrade time, so the
            # list does not light up with hundreds of old messages.
            conn.execute('UPDATE teams SET read_at=?', (time.time(),))
        conn.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS teams_client_req ON teams(brain_id, client_req_id) '
            'WHERE client_req_id IS NOT NULL'
        )

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    def _read(self, sql: str, args: Iterable = ()) -> list:
        with closing(self._conn()) as conn:
            return conn.execute(sql, tuple(args)).fetchall()

    def _read_one(self, sql: str, args: Iterable = ()):
        with closing(self._conn()) as conn:
            return conn.execute(sql, tuple(args)).fetchone()

    # ---- teams ----------------------------------------------------------------------------------

    @staticmethod
    def _team(row) -> dict:
        caps = dict(DEFAULT_CAPS)
        caps.update(json.loads(row['caps_json'] or '{}'))
        # An old row that saved another number still shows the value actually enforced.
        caps.update(FIXED_CAPS)
        team = {
            field: row[field]
            for field in (
                'team_id',
                'brain_id',
                'name',
                'description',
                'session_id',
                'leader_key',
                'leader_mode',
                'status',
            )
        }
        team['caps'] = caps
        for field in ('created_at', 'updated_at', 'pinned_at'):
            team[field] = row[field]
        team['created_by'] = _opt(row, 'created_by', 'owner')
        team['avatar_image'] = (row['avatar_image'] or '') if 'avatar_image' in row.keys() else ''
        team['tags'] = _tags_from_json(_opt(row, 'tags_json', '[]'))
        team['owner_at'] = _opt(row, 'owner_at')
        # A new team counts from its creation: nothing is unread until someone writes in it.
        team['read_at'] = _opt(row, 'read_at') or row['created_at']
        team['muted'] = bool(row['muted']) if 'muted' in row.keys() else False
        team['work_mode'] = _opt(row, 'work_mode', '') or 'gated'
        return team

    @staticmethod
    def _event(
        conn, team_id: str, kind: str, by: str, before: Any = None, after: Any = None
    ) -> None:
        conn.execute(
            'INSERT INTO team_events(team_id, kind, by, before_json, after_json, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (team_id, kind, by, _j(before or {}), _j(after or {}), time.time()),
        )

    @staticmethod
    def _team_row(conn, team_id: str, columns: str = '*'):
        row = conn.execute(f'SELECT {columns} FROM teams WHERE team_id=?', (team_id,)).fetchone()
        if row is None:
            raise TeamError(_NO_TEAM)
        return row

    def create_team(
        self,
        brain_id: str,
        name: str,
        description: str,
        session_id: str,
        by: str = 'owner',
        team_id: Optional[str] = None,
        members: Optional[list] = None,
        leader_key: Optional[str] = None,
        client_req_id: Optional[str] = None,
    ) -> dict:
        """Create a team. `team_id` is given when the chat session was already made with channel
        `team:<team_id>` (see `new_team_id`).

        `members` [(agent_key, slug)] and `leader_key` are written in the SAME transaction as the
        team, so a failure never leaves half a team. A repeated `client_req_id` (double click, a
        resend on a slow network) creates nothing and returns the earlier team."""
        name = str(name or '').strip()
        if not name:
            raise TeamError('thiếu tên nhóm')
        new_id = team_id or new_team_id()
        request = str(client_req_id or '').strip()[:80] or None
        now = time.time()
        with self._Tx(self) as conn:
            earlier = None
            if request:
                earlier = conn.execute(
                    'SELECT team_id FROM teams WHERE brain_id=? AND client_req_id=?',
                    (brain_id, request),
                ).fetchone()
            if earlier is not None:
                new_id = earlier['team_id']
            else:
                self._insert_team(
                    conn, new_id, brain_id, name, description, session_id, by, request, now
                )
                self._add_initial_members(conn, new_id, members or [], by, now)
                if leader_key:
                    self._set_initial_leader(conn, new_id, leader_key, by)
        return self.get(new_id)

    def _insert_team(
        self, conn, team_id, brain_id, name, description, session_id, by, request, now
    ):
        conn.execute(
            'INSERT INTO teams(team_id, brain_id, name, description, session_id, created_at, '
            'updated_at, created_by, client_req_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                team_id,
                brain_id,
                name[:120],
                str(description or '')[:2000],
                session_id,
                now,
                now,
                str(by or 'owner')[:80],
                request,
            ),
        )
        self._event(conn, team_id, 'created', by, None, {'name': name})

    def _add_initial_members(self, conn, team_id: str, members: list, by: str, now: float) -> None:
        unique_pairs = dict.fromkeys((str(key), str(slug)) for key, slug in members)
        for key, slug in unique_pairs:
            conn.execute(
                'INSERT OR IGNORE INTO team_members(team_id, agent_key, slug_at_join, role, status, '
                "joined_at) VALUES (?, ?, ?, 'member', 'active', ?)",
                (team_id, key, slug, now),
            )
            self._event(conn, team_id, 'member_added', by, None, {'agent_key': key, 'slug': slug})

    def _set_initial_leader(self, conn, team_id: str, leader_key: str, by: str) -> None:
        is_member = conn.execute(
            'SELECT 1 FROM team_members WHERE team_id=? AND agent_key=?', (team_id, leader_key)
        ).fetchone()
        if is_member is None:
            raise TeamError(_LEADER_NOT_MEMBER)
        conn.execute(
            "UPDATE team_members SET role='leader' WHERE team_id=? AND agent_key=?",
            (team_id, leader_key),
        )
        conn.execute('UPDATE teams SET leader_key=? WHERE team_id=?', (leader_key, team_id))
        self._event(
            conn, team_id, 'leader_set', by, {'leader_key': None}, {'leader_key': leader_key}
        )

    def find_by_request(self, brain_id: str, client_req_id: str) -> Optional[dict]:
        request = str(client_req_id or '').strip()[:80]
        if not request:
            return None
        row = self._read_one(
            'SELECT * FROM teams WHERE brain_id=? AND client_req_id=?', (brain_id, request)
        )
        return self._team(row) if row else None

    def open_teams(self) -> list:
        """Every team not archived, across all brains (startup reconciliation)."""
        return [
            self._team(row) for row in self._read("SELECT * FROM teams WHERE status != 'archived'")
        ]

    def get(self, team_id: str) -> Optional[dict]:
        row = self._read_one('SELECT * FROM teams WHERE team_id=?', (str(team_id or ''),))
        return self._team(row) if row else None

    def by_session(self, session_id: str) -> Optional[dict]:
        """The team whose chat is conversation `session_id` (GitHub news and fix rounds)."""
        session = str(session_id or '').strip()
        if not session:
            return None
        row = self._read_one('SELECT * FROM teams WHERE session_id=? LIMIT 1', (session,))
        return self._team(row) if row else None

    def list_teams(
        self,
        brain_id: str,
        limit: int = 50,
        before: Optional[float] = None,
        include_archived: bool = False,
    ) -> list:
        """A brain's teams, most recently updated first. The first page (`before` empty) starts
        with the pinned teams, latest pin first; the rest of it, and every later page (cursor on
        `updated_at`), holds only unpinned teams, so no team shows twice."""
        scope = 'SELECT * FROM teams WHERE brain_id=?'
        if not include_archived:
            scope += " AND status != 'archived'"
        page_sql = scope + ' AND pinned_at IS NULL'
        page_args: list = [brain_id]
        if before is not None:
            page_sql += ' AND updated_at < ?'
            page_args.append(float(before))
        page_sql += ' ORDER BY updated_at DESC LIMIT ?'
        page_args.append(max(1, min(int(limit), 200)))
        with closing(self._conn()) as conn:
            pinned = []
            if before is None:
                pinned_sql = scope + ' AND pinned_at IS NOT NULL ORDER BY pinned_at DESC'
                pinned = [self._team(row) for row in conn.execute(pinned_sql, (brain_id,))]
            rest = [self._team(row) for row in conn.execute(page_sql, page_args).fetchall()]
        return pinned + rest

    def set_pinned(self, team_id: str, on: bool, by: str = 'owner') -> Optional[dict]:
        """Pin the team to the top of the list, or unpin it. `updated_at` stays."""
        with self._Tx(self) as conn:
            row = self._team_row(conn, team_id, 'pinned_at')
            pinned_at = time.time() if on else None
            conn.execute('UPDATE teams SET pinned_at=? WHERE team_id=?', (pinned_at, team_id))
            self._event(
                conn,
                team_id,
                'pinned' if on else 'unpinned',
                by,
                {'pinned_at': row['pinned_at']},
                {'pinned_at': pinned_at},
            )
        return self.get(team_id)

    def mark_owner(self, team_id: str) -> None:
        """The owner just worked in this team (wrote, opened it, or read new messages): GET /teams
        opens it next time and everything in it so far counts as read. Not an edit of the team: no
        event, and `updated_at` (the list order) stays."""
        now = time.time()
        with closing(self._conn()) as conn:
            conn.execute(
                'UPDATE teams SET owner_at=?, read_at=? WHERE team_id=?',
                (now, now, str(team_id or '')),
            )

    def set_muted(self, team_id: str, on: bool, by: str = 'owner') -> Optional[dict]:
        """Turn the team's notifications off or back on. A muted team never notifies the owner's
        devices, even for a message that calls the owner; unread counts still show. `updated_at`
        stays."""
        with self._Tx(self) as conn:
            row = self._team_row(conn, team_id, 'muted')
            conn.execute('UPDATE teams SET muted=? WHERE team_id=?', (1 if on else 0, team_id))
            self._event(
                conn,
                team_id,
                'muted' if on else 'unmuted',
                by,
                {'muted': bool(row['muted'])},
                {'muted': bool(on)},
            )
        return self.get(team_id)

    def set_work_mode(self, team_id: str, mode: str, by: str = 'owner') -> Optional[dict]:
        """The owner's switch for outside actions: `gated` asks for approval, `full` lets the team
        act. Logged with the earlier value, so the history shows who changed it and when."""
        mode = str(mode or '').strip().lower()
        if mode not in WORK_MODES:
            raise TeamError('quyền làm việc không hợp lệ')
        with self._Tx(self) as conn:
            current = self._team_row(conn, team_id, 'work_mode')['work_mode']
            if current != mode:
                conn.execute('UPDATE teams SET work_mode=? WHERE team_id=?', (mode, team_id))
                self._event(
                    conn, team_id, 'work_mode', by, {'work_mode': current}, {'work_mode': mode}
                )
        return self.get(team_id)

    def update(self, team_id: str, by: str = 'owner', **fields) -> dict:
        editable = {'name', 'description', 'status', 'avatar_image', 'tags'}
        unknown = set(fields) - editable
        if unknown:
            raise TeamError(f'trường không đổi được: {sorted(unknown)}')
        if 'status' in fields and fields['status'] not in TEAM_STATUS:
            raise TeamError('trạng thái nhóm không hợp lệ')
        if 'name' in fields and not str(fields['name'] or '').strip():
            raise TeamError('thiếu tên nhóm')
        with self._Tx(self) as conn:
            row = self._team_row(conn, team_id)
            stored = {}
            for field, value in fields.items():
                if field == 'tags':
                    stored['tags_json'] = _j(clean_tags(value))
                else:
                    stored[field] = str(value)
            previous = {
                field: _tags_from_json(row['tags_json']) if field == 'tags' else row[field]
                for field in fields
            }
            assignments = ', '.join(f'{column}=?' for column in stored)
            conn.execute(
                f'UPDATE teams SET {assignments}, updated_at=? WHERE team_id=?',
                (*stored.values(), time.time(), team_id),
            )
            if 'tags' in fields:
                fields = dict(fields, tags=clean_tags(fields['tags']))
            self._event(conn, team_id, 'updated', by, previous, fields)
        return self.get(team_id)

    def delete_team(self, team_id: str) -> dict:
        """Delete ONE ARCHIVED team for good (archiving already cancelled its waiting work). A team
        that is not archived raises TeamError. One transaction: every row of the team goes, or
        none does. Returns the deleted `teams` row (the caller then deletes the chat session)."""
        with self._Tx(self) as conn:
            row = self._team_row(conn, team_id)
            if row['status'] != 'archived':
                raise TeamError('chỉ xoá được nhóm đã lưu trữ, hãy lưu trữ nhóm trước')
            running = conn.execute(
                'SELECT 1 FROM agent_busy WHERE team_id=? AND lease_until>?', (team_id, time.time())
            ).fetchone()
            if running:
                raise TeamError('nhóm còn lượt đang chạy, đợi lượt xong rồi xoá')
            for table in _TEAM_TABLES:
                conn.execute(f'DELETE FROM {table} WHERE team_id=?', (team_id,))
            conn.execute('DELETE FROM teams WHERE team_id=?', (team_id,))
        return dict(row)

    @staticmethod
    def _checked_cap(name: str, value: Any) -> Any:
        """One owner cap value, validated: None for Unlimited, else a non-negative finite number."""
        wants_unlimited = value is None or (
            isinstance(value, dict) and value.get('unlimited') is True
        )
        if wants_unlimited:
            if name not in UNLIMITED_CAPS:
                raise TeamError(f'trần {name} không có lựa chọn Không giới hạn')
            return None
        if isinstance(value, (bool, dict, list)):
            raise TeamError(f'trần {name} phải là số')
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise TeamError(f'trần {name} phải là số')
        # NaN and infinity (a browser's JSON can send them) are refused before writing: int() of
        # them is a 500, and a float busy_wait_s would break caps_json and the JSON reply.
        if not math.isfinite(number):
            raise TeamError(f'trần {name} phải là số hữu hạn')
        if number < 0:
            raise TeamError(f'trần {name} không được âm')
        ceiling = CAP_MAX.get(name)
        if ceiling is not None and number > ceiling:
            raise TeamError(f'trần {name} tối đa là {ceiling}')
        return number if name == 'busy_wait_s' else int(number)

    def set_caps(self, team_id: str, caps: dict, by: str = 'owner') -> dict:
        """The owner changes the team's caps (spec 12.3). Only keys of OWNER_CAPS, non-negative
        numbers; caps in UNLIMITED_CAPS also take None or {"unlimited": true} for Unlimited (GOAL
        T1 section 9). Server-fixed caps are refused."""
        if caps is not None and not isinstance(caps, dict):
            raise TeamError('trần phải là một bảng tên trần và giá trị')
        if isinstance(caps, dict):
            # The daily reply cap is gone (FIXED_CAPS); an older page or saved preset may still send
            # it, so it is dropped quietly and the rest of the save goes through.
            caps = {name: value for name, value in caps.items() if name not in RETIRED_CAPS}
        requested = caps or {}
        unknown = set(requested) - set(DEFAULT_CAPS)
        if unknown:
            raise TeamError(f'trần không có: {sorted(unknown)}')
        server_fixed = sorted(set(requested) & set(FIXED_CAPS))
        if server_fixed:
            raise TeamError(f'trần do máy chủ cố định, không đổi được: {server_fixed}')
        accepted = {name: self._checked_cap(name, value) for name, value in requested.items()}
        with self._Tx(self) as conn:
            row = self._team_row(conn, team_id, 'caps_json')
            previous = json.loads(row['caps_json'] or '{}')
            merged = dict(previous, **accepted)
            conn.execute(
                'UPDATE teams SET caps_json=?, updated_at=? WHERE team_id=?',
                (_j(merged), time.time(), team_id),
            )
            self._event(conn, team_id, 'caps_set', by, previous, merged)
            event_id = conn.execute(
                'SELECT MAX(id) FROM team_events WHERE team_id=?', (team_id,)
            ).fetchone()[0]
            if by == 'owner':
                for name in accepted:
                    conn.execute(
                        'INSERT INTO team_cap_settings(team_id, cap, set_at, event_id) '
                        'VALUES (?, ?, ?, ?) ON CONFLICT(team_id, cap) DO UPDATE SET '
                        'set_at=excluded.set_at, event_id=excluded.event_id',
                        (team_id, name, time.time(), event_id),
                    )
        return self.get(team_id)

    def owner_caps_after(self, team_id, event_id):
        rows = self._read(
            'SELECT cap FROM team_cap_settings WHERE team_id=? AND event_id>?',
            (team_id, int(event_id)),
        )
        return {row['cap'] for row in rows}

    def log_event(
        self, team_id: str, kind: str, by: str, before: Any = None, after: Any = None
    ) -> None:
        with self._Tx(self) as conn:
            self._event(conn, team_id, kind, by, before, after)

    def touch(self, team_id: str) -> None:
        with self._Tx(self) as conn:
            conn.execute('UPDATE teams SET updated_at=? WHERE team_id=?', (time.time(), team_id))

    # ---- members and leader ---------------------------------------------------------------------

    @staticmethod
    def _member(row) -> dict:
        member = {
            field: row[field]
            for field in ('team_id', 'agent_key', 'slug_at_join', 'role', 'status')
        }
        member['managed_by_team'] = bool(row['managed_by_team'])
        member['joined_at'] = row['joined_at']
        member['left_at'] = row['left_at']
        member['identity'] = json.loads(row['identity_json']) if row['identity_json'] else None
        return member

    @staticmethod
    def _member_row(conn, team_id: str, agent_key: str, active_only: bool = False):
        sql = 'SELECT * FROM team_members WHERE team_id=? AND agent_key=?'
        if active_only:
            sql += " AND status='active'"
        return conn.execute(sql, (team_id, agent_key)).fetchone()

    def set_identity(self, team_id: str, agent_key: str, identity: dict) -> None:
        """Store the member's {slug, name, avatar} snapshot (any status), only when it changed."""
        snapshot = _j(identity)
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_members SET identity_json=? WHERE team_id=? AND agent_key=? '
                'AND (identity_json IS NULL OR identity_json != ?)',
                (snapshot, team_id, agent_key, snapshot),
            )

    def add_member(self, team_id: str, agent_key: str, slug: str, by: str = 'owner') -> dict:
        now = time.time()
        with self._Tx(self) as conn:
            self._team_row(conn, team_id, '1')
            existing = self._member_row(conn, team_id, agent_key)
            if existing is not None and existing['status'] == 'active':
                return self._member(existing)
            if existing is None:
                conn.execute(
                    'INSERT INTO team_members(team_id, agent_key, slug_at_join, role, status, '
                    "joined_at) VALUES (?, ?, ?, 'member', 'active', ?)",
                    (team_id, agent_key, slug, now),
                )
            else:
                # Coming back means plain membership: "managed by the team" does not revive on its
                # own; the owner has to hand it over again.
                conn.execute(
                    "UPDATE team_members SET status='active', role='member', slug_at_join=?, "
                    'joined_at=?, left_at=NULL, managed_by_team=0 WHERE team_id=? AND agent_key=?',
                    (slug, now, team_id, agent_key),
                )
            conn.execute('UPDATE teams SET updated_at=? WHERE team_id=?', (now, team_id))
            self._event(
                conn, team_id, 'member_added', by, None, {'agent_key': agent_key, 'slug': slug}
            )
            return self._member(self._member_row(conn, team_id, agent_key))

    def _drop_member(
        self, conn, team_id: str, agent_key: str, status: str, by: str, now: float
    ) -> bool:
        if self._member_row(conn, team_id, agent_key, active_only=True) is None:
            return False
        conn.execute(
            "UPDATE team_members SET status=?, role='member', left_at=?, managed_by_team=0 "
            'WHERE team_id=? AND agent_key=?',
            (status, now, team_id, agent_key),
        )
        team = conn.execute('SELECT leader_key FROM teams WHERE team_id=?', (team_id,)).fetchone()
        if team is not None and team['leader_key'] == agent_key:
            # Coordination is never lost silently (spec 6.3): the team becomes leaderless, an
            # event is logged, and the page says so.
            self._revoke_in(conn, team_id, by, 'leader_removed')
            conn.execute(
                "UPDATE teams SET leader_key=NULL, leader_mode='limited', updated_at=? "
                'WHERE team_id=?',
                (now, team_id),
            )
            self._event(
                conn, team_id, 'leader_removed', by, {'leader_key': agent_key}, {'leader_key': None}
            )
        self._event(conn, team_id, f'member_{status}', by, {'agent_key': agent_key}, None)
        return True

    def remove_member(self, team_id: str, agent_key: str, by: str = 'owner') -> bool:
        with self._Tx(self) as conn:
            return self._drop_member(conn, team_id, agent_key, 'removed', by, time.time())

    def mark_agent_gone(self, brain_id: str, agent_key: str) -> list:
        """The agent was deleted from Naota (its key retired): every team of the brain marks it
        `agent_gone`. Returns the affected team ids."""
        affected = []
        now = time.time()
        with self._Tx(self) as conn:
            memberships = conn.execute(
                'SELECT m.team_id FROM team_members m JOIN teams t ON t.team_id=m.team_id '
                "WHERE t.brain_id=? AND m.agent_key=? AND m.status='active'",
                (brain_id, agent_key),
            ).fetchall()
            for membership in memberships:
                team_id = membership['team_id']
                if self._drop_member(conn, team_id, agent_key, 'agent_gone', 'host', now):
                    affected.append(team_id)
        return affected

    def set_leader(self, team_id: str, agent_key: Optional[str], by: str = 'owner') -> dict:
        now = time.time()
        with self._Tx(self) as conn:
            previous = self._team_row(conn, team_id)['leader_key']
            if (
                agent_key is not None
                and self._member_row(conn, team_id, agent_key, active_only=True) is None
            ):
                raise TeamError(_LEADER_NOT_MEMBER)
            conn.execute(
                "UPDATE team_members SET role='member' WHERE team_id=? AND role='leader'",
                (team_id,),
            )
            if agent_key is not None:
                conn.execute(
                    "UPDATE team_members SET role='leader' WHERE team_id=? AND agent_key=?",
                    (team_id, agent_key),
                )
            # A new leader puts the team back in limited mode: Full authority belongs to a person,
            # not to the title (spec 13.1, M11), so it is revoked in the same transaction.
            if previous != agent_key:
                self._revoke_in(conn, team_id, by, 'leader_changed')
            conn.execute(
                "UPDATE teams SET leader_key=?, leader_mode='limited', updated_at=? WHERE team_id=?",
                (agent_key, now, team_id),
            )
            self._event(
                conn, team_id, 'leader_set', by, {'leader_key': previous}, {'leader_key': agent_key}
            )
        return self.get(team_id)

    def members(self, team_id: str, include_removed: bool = False) -> list:
        sql = 'SELECT * FROM team_members WHERE team_id=?'
        if not include_removed:
            sql += " AND status='active'"
        return [self._member(row) for row in self._read(sql + ' ORDER BY joined_at', (team_id,))]

    def member(self, team_id: str, agent_key: str) -> Optional[dict]:
        with closing(self._conn()) as conn:
            row = self._member_row(conn, team_id, agent_key)
        return self._member(row) if row else None

    def is_active_member(self, team_id: str, agent_key: str) -> bool:
        found = self.member(team_id, agent_key)
        return bool(found and found['status'] == 'active')

    def active_team_ids(self, agent_key: str) -> set:
        """Teams where `agent_key` is an active member: `is_active_member` for all teams, one read."""
        rows = self._read(
            "SELECT team_id FROM team_members WHERE agent_key=? AND status='active'",
            (str(agent_key or ''),),
        )
        return {row['team_id'] for row in rows}

    def events(self, team_id: str, limit: int = 200) -> list:
        rows = self._read(
            'SELECT * FROM team_events WHERE team_id=? ORDER BY id DESC LIMIT ?',
            (team_id, int(limit)),
        )
        return [
            {
                'id': row['id'],
                'kind': row['kind'],
                'by': row['by'],
                'before': json.loads(row['before_json']),
                'after': json.loads(row['after_json']),
                'created_at': row['created_at'],
            }
            for row in rows
        ]

    def has_reminder(self, team_id: str, task_id: str, blocked_at: float) -> bool:
        """Whether this block (same job, same block time) was already reminded about. Looked up in
        the store directly, not in the tail of the team's events."""
        row = self._read_one(
            "SELECT 1 FROM team_events WHERE team_id=? AND kind='blocked_reminder' "
            "AND json_extract(after_json, '$.task_id')=? "
            "AND json_extract(after_json, '$.blocked_at')=? LIMIT 1",
            (team_id, str(task_id), float(blocked_at)),
        )
        return row is not None

    def cap_record(self, team_id: str, task_id: str) -> Optional[dict]:
        """Latest `cap_blocked` record of exactly job `task_id` (which cap, which steps were
        refused), looked up directly: a busy team can log hundreds of other events after the block.
        None when there is none."""
        row = self._read_one(
            "SELECT after_json FROM team_events WHERE team_id=? AND kind='cap_blocked' "
            "AND json_extract(after_json, '$.task_id')=? ORDER BY id DESC LIMIT 1",
            (team_id, str(task_id)),
        )
        return json.loads(row['after_json']) if row else None

    # ---- internal steps of team jobs ------------------------------------------------------------

    @staticmethod
    def _step(row) -> dict:
        step = {
            field: row[field]
            for field in (
                'step_id',
                'task_id',
                'team_id',
                'seq',
                'kind',
                'agent_key',
                'job_revision',
                'brief',
            )
        }
        step['input_refs'] = json.loads(row['input_refs_json'] or '[]')
        step['status'] = row['status']
        step['parent_step'] = row['parent_step']
        step['result_msg_id'] = row['result_msg_id']
        step['applied'] = bool(row['applied'])
        for field in ('note', 'created_at', 'updated_at'):
            step[field] = row[field]
        step['part'] = _opt(row, 'part', '')
        waits_for = _opt(row, 'after_json')
        step['after'] = json.loads(waits_for) if waits_for is not None else None
        return step

    @staticmethod
    def _step_by_id(conn, step_id: str):
        return conn.execute('SELECT * FROM team_steps WHERE step_id=?', (step_id,)).fetchone()

    def add_step(
        self,
        task_id: str,
        team_id: str,
        kind: str,
        agent_key: str,
        job_revision: int,
        brief: str,
        input_refs: list,
        parent_step: Optional[str] = None,
        held: bool = False,
        part: str = '',
        after: Optional[list] = None,
    ) -> dict:
        """Add a step. A `held` step waits for every step before it: it is not queued, so no wave
        or tick takes it, and `release_held_step` queues it once nothing else of the job is left.

        `part` labels a plan part (a retry or continuation keeps it). `after` names the parts this
        step waits for; a non-empty list holds it until `release_ready_steps` sees them all done."""
        if kind not in STEP_KINDS:
            raise TeamError('loại bước không hợp lệ')
        now = time.time()
        with self._Tx(self) as conn:
            next_seq = conn.execute(
                'SELECT COALESCE(MAX(seq), 0) + 1 FROM team_steps WHERE task_id=?', (task_id,)
            ).fetchone()[0]
            step_id = 'st_' + secrets.token_hex(8)
            waits_for = [str(label)[:40] for label in after or [] if str(label or '').strip()]
            conn.execute(
                'INSERT INTO team_steps(step_id, task_id, team_id, seq, kind, agent_key, '
                'job_revision, brief, input_refs_json, parent_step, status, created_at, updated_at, '
                'part, after_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    step_id,
                    task_id,
                    team_id,
                    int(next_seq),
                    kind,
                    agent_key,
                    int(job_revision),
                    str(brief or '')[:8000],
                    _j(list(input_refs or [])),
                    parent_step,
                    STEP_HELD if (held or waits_for) else 'queued',
                    now,
                    now,
                    str(part or '')[:40],
                    _j(waits_for) if waits_for else None,
                ),
            )
            return self._step(self._step_by_id(conn, step_id))

    def _steps_where(self, condition: str, args: tuple, order: str = 'seq') -> list:
        rows = self._read(f'SELECT * FROM team_steps WHERE {condition} ORDER BY {order}', args)
        return [self._step(row) for row in rows]

    def steps(self, task_id: str) -> list:
        return self._steps_where('task_id=?', (task_id,))

    def steps_between(self, team_id: str, since: float, until: float, limit: int = 400) -> list:
        """One team's steps created in [since, until), oldest first (the Office page draws who
        handed what to whom)."""
        bounded = max(1, min(int(limit), 2000))
        return self._steps_where(
            'team_id=? AND created_at>=? AND created_at<?',
            (team_id, float(since), float(until), bounded),
            'created_at, seq LIMIT ?',
        )

    def steps_running(self, team_id: str) -> list:
        """One team's steps running right now."""
        return self._steps_where("team_id=? AND status='running'", (team_id,), 'created_at')

    def steps_of(self, task_ids: list) -> dict:
        """{task_id: [step, ...]} in step order for many jobs, on one connection and one query per
        400 jobs (a job list used to call `steps` per job, each opening the store again)."""
        ids = list(dict.fromkeys(str(task) for task in task_ids if task))
        grouped: dict = {task: [] for task in ids}
        with closing(self._conn()) as conn:
            for batch in _chunks(ids):
                rows = conn.execute(
                    f'SELECT * FROM team_steps WHERE task_id IN ({_marks(len(batch))}) '
                    'ORDER BY task_id, seq',
                    batch,
                ).fetchall()
                for row in rows:
                    grouped[row['task_id']].append(self._step(row))
        return grouped

    def step_agents(self, task_ids: list) -> dict:
        """{task_id: [agent_key, ...]} in step order, each member once: who worked on each job. One
        query per 400 jobs, for lists that show many jobs without their steps (the archive)."""
        ids = [str(task) for task in task_ids if task]
        workers: dict = {}
        with closing(self._conn()) as conn:
            for batch in _chunks(ids):
                rows = conn.execute(
                    'SELECT task_id, agent_key FROM team_steps '
                    f'WHERE task_id IN ({_marks(len(batch))}) ORDER BY task_id, seq',
                    batch,
                ).fetchall()
                for row in rows:
                    names = workers.setdefault(row['task_id'], [])
                    if row['agent_key'] and row['agent_key'] not in names:
                        names.append(row['agent_key'])
        return workers

    def step(self, step_id: str) -> Optional[dict]:
        with closing(self._conn()) as conn:
            row = self._step_by_id(conn, step_id)
        return self._step(row) if row else None

    def next_queued_step(self, task_id: str) -> Optional[dict]:
        row = self._read_one(
            "SELECT * FROM team_steps WHERE task_id=? AND status='queued' ORDER BY seq LIMIT 1",
            (task_id,),
        )
        return self._step(row) if row else None

    def queued_steps(self, task_id: str) -> list:
        """Every waiting step of the job in order (the runner groups Work/Help steps into one wave
        that runs in parallel)."""
        return self._steps_where("task_id=? AND status='queued'", (task_id,))

    @staticmethod
    def _queue_held(conn, step_id: str, refs: list) -> None:
        conn.execute(
            "UPDATE team_steps SET status='queued', input_refs_json=?, updated_at=? "
            'WHERE step_id=? AND status=?',
            (_j(refs), time.time(), step_id, STEP_HELD),
        )

    def release_ready_steps(self, task_id: str, job_revision: int) -> list:
        """Queue every held step whose `after` parts are all done (a done, applied Work step of
        that part at this revision), adding those parts' results to its inputs. Held steps without
        `after` (the pre-0.437 meaning) are left to `release_held_step`. Returns released steps."""
        released = []
        with self._Tx(self) as conn:
            finished: dict = {}
            work_rows = conn.execute(
                "SELECT part, result_msg_id FROM team_steps WHERE task_id=? AND kind='work' "
                "AND status='done' AND applied=1 AND part!='' AND job_revision=? ORDER BY seq",
                (task_id, int(job_revision)),
            ).fetchall()
            for row in work_rows:
                # A later step of the same part (a retry) overrides the earlier one.
                finished[row['part']] = row['result_msg_id']
            held_rows = conn.execute(
                'SELECT * FROM team_steps WHERE task_id=? AND status=? AND after_json IS NOT NULL '
                'ORDER BY seq',
                (task_id, STEP_HELD),
            ).fetchall()
            for row in held_rows:
                needed = json.loads(row['after_json'] or '[]')
                if any(label not in finished for label in needed):
                    continue
                refs = list(json.loads(row['input_refs_json'] or '[]'))
                extra = [
                    finished[label]
                    for label in needed
                    if finished[label] is not None and finished[label] not in refs
                ]
                self._queue_held(conn, row['step_id'], refs + extra)
                released.append(self._step(self._step_by_id(conn, row['step_id'])))
        return released

    def release_held_step(
        self, task_id: str, extra_inputs: Optional[list] = None, legacy_only: bool = False
    ) -> Optional[dict]:
        """Queue the FIRST held step of the job (lowest seq), adding `extra_inputs` (the results of
        the steps before it) to its inputs. None when nothing is held. `legacy_only` limits it to a
        held step without `after` (one that waits for everything before it)."""
        sql = 'SELECT * FROM team_steps WHERE task_id=? AND status=? '
        if legacy_only:
            sql += 'AND after_json IS NULL '
        with self._Tx(self) as conn:
            row = conn.execute(sql + 'ORDER BY seq LIMIT 1', (task_id, STEP_HELD)).fetchone()
            if row is None:
                return None
            refs = list(json.loads(row['input_refs_json'] or '[]'))
            extra = [ref for ref in extra_inputs or [] if ref not in refs]
            self._queue_held(conn, row['step_id'], refs + extra)
            return self._step(self._step_by_id(conn, row['step_id']))

    def claim_step(self, step_id: str) -> bool:
        with self._Tx(self) as conn:
            changed = conn.execute(
                "UPDATE team_steps SET status='running', updated_at=? "
                "WHERE step_id=? AND status='queued'",
                (time.time(), step_id),
            ).rowcount
        return changed == 1

    def finish_step(
        self,
        step_id: str,
        status: str,
        result_msg_id: Optional[int] = None,
        applied: bool = False,
        note: str = '',
    ) -> None:
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_steps SET status=?, result_msg_id=?, applied=?, note=?, updated_at=? '
                'WHERE step_id=?',
                (
                    status,
                    result_msg_id,
                    int(bool(applied)),
                    str(note or '')[:500],
                    time.time(),
                    step_id,
                ),
            )

    def requeue_step(self, step_id: str) -> None:
        """A step that never reached the engine stamp (restart, busy lock) goes back to the queue
        without losing its place."""
        with self._Tx(self) as conn:
            conn.execute(
                "UPDATE team_steps SET status='queued', updated_at=? "
                "WHERE step_id=? AND status='running'",
                (time.time(), step_id),
            )

    def cancel_open_steps(self, task_id: str, note: str) -> int:
        with self._Tx(self) as conn:
            return conn.execute(
                "UPDATE team_steps SET status='cancelled', note=?, updated_at=? WHERE task_id=? "
                "AND status IN ('queued', 'held', 'waiting', 'waiting_owner')",
                (note, time.time(), task_id),
            ).rowcount

    def set_step_status(self, step_id: str, status: str, note: str = '') -> None:
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_steps SET status=?, note=?, updated_at=? WHERE step_id=?',
                (status, note, time.time(), step_id),
            )

    # ---- turn ledger ----------------------------------------------------------------------------

    @staticmethod
    def _counted_turns(conn, column: str, value: Any, since: Optional[float] = None) -> int:
        sql = f"SELECT COUNT(*) FROM team_turns WHERE {column}=? AND status != 'refunded'"
        args: list = [value]
        if since is not None:
            sql += ' AND created_at >= ?'
            args.append(float(since))
        return int(conn.execute(sql, args).fetchone()[0])

    def reserve_turn(
        self,
        team_id: str,
        task_id: Optional[str],
        step_id: Optional[str],
        agent_key: str,
        role: str,
        *,
        daily_cap: Optional[int] = None,
        day_start: float = 0.0,
        task_cap: Optional[int] = None,
    ) -> str:
        """Reserve one turn. With caps, counting and writing share ONE `BEGIN IMMEDIATE`
        transaction, so two reservations at once (threads or processes) cannot both slip into the
        last free place. Hitting a cap raises `TurnCapReached`."""
        if role not in TURN_ROLES:
            raise TeamError('vai lượt không hợp lệ')
        turn_id = 'tu_' + secrets.token_hex(8)
        with self._Tx(self) as conn:
            if daily_cap is not None:
                if self._counted_turns(conn, 'team_id', team_id, day_start) >= int(daily_cap):
                    raise TurnCapReached('daily_turns')
            if task_id and task_cap is not None:
                if self._counted_turns(conn, 'task_id', task_id) >= int(task_cap):
                    raise TurnCapReached('task_turns')
            authority_id = self._authority_for_turn(conn, team_id, agent_key)
            conn.execute(
                'INSERT INTO team_turns(turn_id, team_id, task_id, step_id, agent_key, role, '
                'created_at, authority_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (turn_id, team_id, task_id, step_id, agent_key, role, time.time(), authority_id),
            )
        return turn_id

    def _authority_for_turn(self, conn, team_id: str, agent_key: str) -> Optional[int]:
        """The Full authority row this turn runs under, fixed at reservation (GOAL T1 section 9):
        only a turn of the current, granted leader carries it. Granting again or revoking later
        never changes what an already reserved turn may do."""
        grant = self._active_authority_row(conn, team_id)
        if grant is None:
            return None
        team = conn.execute('SELECT leader_key FROM teams WHERE team_id=?', (team_id,)).fetchone()
        if team is None or team['leader_key'] != grant['leader_key']:
            return None
        return int(grant['id']) if grant['leader_key'] == agent_key else None

    def mark_engine(self, turn_id: str, engine: str, model: str) -> None:
        with self._Tx(self) as conn:
            conn.execute(
                "UPDATE team_turns SET status='running', engine=?, model=?, engine_at=? "
                "WHERE turn_id=? AND status='reserved'",
                (engine, model, time.time(), turn_id),
            )

    def settle_turn(
        self,
        turn_id: str,
        status: str,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        cost_usd: Optional[float] = None,
    ) -> None:
        if status not in ('ok', 'error', 'interrupted'):
            raise TeamError('kết cục lượt không hợp lệ')
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_turns SET status=?, tokens_in=?, tokens_out=?, cost_usd=?, settled_at=? '
                "WHERE turn_id=? AND status IN ('running', 'reserved')",
                (status, tokens_in, tokens_out, cost_usd, time.time(), turn_id),
            )

    def refund_turn(self, turn_id: str) -> None:
        """A turn that never reached the engine stamp is refunded and not counted; after the stamp
        it can no longer be refunded."""
        with self._Tx(self) as conn:
            row = conn.execute(
                'SELECT status, engine_at FROM team_turns WHERE turn_id=?', (turn_id,)
            ).fetchone()
            if row is None:
                raise TeamError('không có lượt này')
            if row['engine_at'] is not None:
                raise TeamError('lượt đã gọi engine, không hoàn được')
            conn.execute(
                "UPDATE team_turns SET status='refunded', settled_at=? WHERE turn_id=?",
                (time.time(), turn_id),
            )

    def claim_commit(self, turn_id: str) -> bool:
        """Win the right to write turn `turn_id`'s lesson into the agent's memory: True exactly once,
        and only for a turn settled `ok`. A turn handled again (retry, recovery) never writes twice."""
        with self._Tx(self) as conn:
            changed = conn.execute(
                "UPDATE team_turns SET committed_at=? WHERE turn_id=? AND status='ok' "
                'AND committed_at IS NULL',
                (time.time(), turn_id),
            ).rowcount
        return changed == 1

    def _turn_rows(self, sql: str, args: Iterable = ()) -> list:
        return [dict(row) for row in self._read(sql, args)]

    def turn(self, turn_id: str) -> Optional[dict]:
        row = self._read_one('SELECT * FROM team_turns WHERE turn_id=?', (turn_id,))
        return dict(row) if row else None

    def count_task_turns(self, task_id: str) -> int:
        with closing(self._conn()) as conn:
            return self._counted_turns(conn, 'task_id', task_id)

    def count_team_turns(self, team_id: str, since: float) -> int:
        with closing(self._conn()) as conn:
            return self._counted_turns(conn, 'team_id', team_id, since)

    def turns(self, team_id: str, since: float = 0, limit: int = 500) -> list:
        return self._turn_rows(
            'SELECT * FROM team_turns WHERE team_id=? AND created_at >= ? '
            'ORDER BY created_at DESC LIMIT ?',
            (team_id, float(since), int(limit)),
        )

    def turns_since(self, since: float) -> list:
        """Every turn written since `since` (reconciling the shared ledger, T2)."""
        return self._turn_rows(
            'SELECT * FROM team_turns WHERE created_at >= ? ORDER BY created_at', (float(since),)
        )

    def turns_for_reconcile(
        self,
        after_at: float,
        after_id: str,
        until: float,
        floor: float,
        settled_since: float,
        limit: int = 2000,
    ) -> tuple:
        """Turns for reconciling the shared ledger (T2). Returns (window, special):

        - window: turns created AFTER the cursor `(after_at, after_id)` in `(created_at, turn_id)`
          order, not newer than `until`, at most `limit` rows (the cursor moves to the last row, so
          many turns with the same timestamp still advance);
        - special (unbounded, always small): turns still open, turns created before the upgrade
          mark `floor` but settled after it, and turns settled since `settled_since` (passed by the
          cursor before their engine stamp, then run and settled)."""
        window = self._turn_rows(
            'SELECT * FROM team_turns '
            'WHERE (created_at > ? OR (created_at = ? AND turn_id > ?)) AND created_at <= ? '
            'ORDER BY created_at, turn_id LIMIT ?',
            (float(after_at), float(after_at), str(after_id), float(until), int(limit)),
        )
        special = self._turn_rows(
            "SELECT * FROM team_turns WHERE status IN ('reserved', 'running') "
            'OR (created_at < ? AND settled_at >= ?) OR settled_at >= ?',
            (float(floor), float(floor), float(settled_since)),
        )
        return window, special

    def active_turns(self, team_id: str) -> list:
        """Turns of one team running in an engine, oldest first: [{agent_key, role, engine_at}].
        The "answering" strip over the team chat box reads this. A fresh reservation (`reserved`,
        still waiting for the busy lock) does not count as answering yet."""
        return self._turn_rows(
            "SELECT agent_key, role, engine_at FROM team_turns WHERE team_id=? AND status='running' "
            'ORDER BY engine_at, turn_id',
            (team_id,),
        )

    def open_turns(self) -> list:
        """Turns still `reserved` or `running` (at restart they are settled `interrupted` or
        refunded)."""
        return self._turn_rows("SELECT * FROM team_turns WHERE status IN ('reserved', 'running')")

    # ---- Full authority (T3, spec 13) -----------------------------------------------------------

    @staticmethod
    def _authority(row) -> dict:
        return {
            'id': int(row['id']),
            'team_id': row['team_id'],
            'leader_key': row['leader_key'],
            'grant': json.loads(row['grant_json'] or '{}'),
            'granted_by': row['granted_by'],
            'granted_at': row['granted_at'],
            'revoked_at': row['revoked_at'],
            'revoke_reason': row['revoke_reason'],
        }

    @staticmethod
    def _active_authority_row(conn, team_id: str):
        return conn.execute(
            'SELECT * FROM team_authority WHERE team_id=? AND revoked_at IS NULL '
            'ORDER BY id DESC LIMIT 1',
            (team_id,),
        ).fetchone()

    def grant_authority(self, team_id: str, grant: dict, by: str = 'owner') -> dict:
        """The owner turns on (or edits) Full authority for the CURRENT leader. A row still in force
        is revoked in the same transaction (reason `regranted`), so a team has at most one live
        row. A team without a leader cannot get it."""
        now = time.time()
        with self._Tx(self) as conn:
            leader = self._team_row(conn, team_id, 'leader_key, status')['leader_key']
            if not leader:
                raise TeamError('nhóm chưa có trưởng nhóm, không bật được Toàn quyền')
            live = self._active_authority_row(conn, team_id)
            if live is not None:
                conn.execute(
                    "UPDATE team_authority SET revoked_at=?, revoke_reason='regranted' WHERE id=?",
                    (now, live['id']),
                )
            new_id = conn.execute(
                'INSERT INTO team_authority(team_id, leader_key, grant_json, granted_by, granted_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (team_id, leader, _j(grant), by, now),
            ).lastrowid
            conn.execute(
                "UPDATE teams SET leader_mode='full', updated_at=? WHERE team_id=?", (now, team_id)
            )
            self._event(
                conn, team_id, 'authority_granted', by, None, {'leader_key': leader, 'grant': grant}
            )
            row = conn.execute('SELECT * FROM team_authority WHERE id=?', (new_id,)).fetchone()
            return self._authority(row)

    def revoke_authority(self, team_id: str, by: str = 'owner', reason: str = '') -> bool:
        """Revoke Full authority (sets `revoked_at`). False when no row is in force."""
        with self._Tx(self) as conn:
            return self._revoke_in(conn, team_id, by, reason or 'owner')

    def _revoke_in(self, conn, team_id: str, by: str, reason: str) -> bool:
        live = self._active_authority_row(conn, team_id)
        if live is None:
            return False
        conn.execute(
            'UPDATE team_authority SET revoked_at=?, revoke_reason=? WHERE id=?',
            (time.time(), reason, live['id']),
        )
        conn.execute("UPDATE teams SET leader_mode='limited' WHERE team_id=?", (team_id,))
        self._event(
            conn,
            team_id,
            'authority_revoked',
            by,
            {'leader_key': live['leader_key']},
            {'reason': reason},
        )
        return True

    def active_authority(self, team_id: str) -> Optional[dict]:
        """The Full authority row in force for the CURRENT leader; None in limited mode."""
        with closing(self._conn()) as conn:
            live = self._active_authority_row(conn, team_id)
            if live is None:
                return None
            team = conn.execute(
                'SELECT leader_key FROM teams WHERE team_id=?', (team_id,)
            ).fetchone()
        if team is None or team['leader_key'] != live['leader_key']:
            return None
        return self._authority(live)

    def update_authority_caps(
        self, authority_id: int, caps: dict, by: str, ceilings: Optional[dict] = None
    ) -> bool:
        """The leader changes caps within the ceilings (the caller checked them). Compare and set on
        a row still in force: a revoked row changes nothing and gives False. `ceilings` is the
        owner's alone (the "Cho thêm lượt" button lifts the ceiling too when needed)."""
        with self._Tx(self) as conn:
            row = conn.execute(
                'SELECT * FROM team_authority WHERE id=? AND revoked_at IS NULL',
                (int(authority_id),),
            ).fetchone()
            if row is None:
                return False
            grant = json.loads(row['grant_json'] or '{}')
            previous = dict(grant.get('caps') or {})
            grant['caps'] = dict(previous, **caps)
            if ceilings:
                grant['ceilings'] = dict(grant.get('ceilings') or {}, **ceilings)
            conn.execute(
                'UPDATE team_authority SET grant_json=? WHERE id=?', (_j(grant), int(authority_id))
            )
            self._event(conn, row['team_id'], 'caps_changed', by, previous, grant['caps'])
            return True

    def set_managed(self, team_id: str, agent_key: str, on: bool, by: str = 'owner') -> None:
        """Mark the agent as managed by this team (spec 13.3); an agent has at most one."""
        with self._Tx(self) as conn:
            if self._member_row(conn, team_id, agent_key, active_only=True) is None:
                raise TeamError('không phải thành viên đang hoạt động')
            if on:
                elsewhere = conn.execute(
                    'SELECT team_id FROM team_members WHERE agent_key=? AND managed_by_team=1 '
                    "AND status='active' AND team_id != ?",
                    (agent_key, team_id),
                ).fetchone()
                if elsewhere is not None:
                    raise TeamError('agent này đã do một nhóm khác quản lý')
            conn.execute(
                'UPDATE team_members SET managed_by_team=? WHERE team_id=? AND agent_key=?',
                (int(bool(on)), team_id, agent_key),
            )
            kind = 'managed_set' if on else 'managed_unset'
            self._event(conn, team_id, kind, by, None, {'agent_key': agent_key})

    def teams_with_member(self, agent_key: str) -> list:
        """(id, name) of the teams the agent is an active member of, to name the teams affected
        when a shared setting changes."""
        rows = self._read(
            'SELECT t.team_id, t.name FROM team_members m JOIN teams t ON t.team_id=m.team_id '
            "WHERE m.agent_key=? AND m.status='active'",
            (agent_key,),
        )
        return [dict(row) for row in rows]

    # ---- reactions (T2, spec 14) ----------------------------------------------------------------

    @staticmethod
    def _reaction(row) -> dict:
        state = {
            'session_id': row['session_id'],
            'message_id': int(row['message_id']),
            'reactor': row['reactor'],
            'team_id': row['team_id'],
            'agent_key': row['agent_key'],
            'task_id': row['task_id'],
            'value': row['value'],
            'reasons': json.loads(row['reasons_json'] or '[]'),
            'comment': row['comment'],
            'content_sha': row['content_sha'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'axis': _opt(row, 'axis', ''),
            'source_kind': _opt(row, 'source_kind', 'owner'),
            'status': _opt(row, 'status', 'received'),
            'status_reason': _opt(row, 'status_reason', ''),
            'seen_sha': _opt(row, 'seen_sha'),
        }
        keys = row.keys()
        state['stale'] = bool(row['stale']) if 'stale' in keys else False
        state['revision'] = int(row['revision'] or 0) if 'revision' in keys else 0
        state['log_id'] = _opt(row, 'log_id')
        return state

    @staticmethod
    def _reaction_snapshot(row) -> Optional[dict]:
        """State recorded as `prev_json` in the reaction log."""
        if row is None:
            return None
        return {
            'value': row['value'],
            'reasons': json.loads(row['reasons_json'] or '[]'),
            'axis': row['axis'],
            'comment': row['comment'],
            'content_sha': row['content_sha'],
            'source_kind': row['source_kind'],
        }

    _PAIR = 'session_id=? AND message_id=? AND reactor=?'

    def set_reaction(self, **kw) -> Optional[dict]:
        """Set the reactor's full state on a message (see `set_reaction_ex`); returns that state."""
        return self.set_reaction_ex(**kw)['state']

    def set_reaction_ex(
        self,
        *,
        team_id: str,
        session_id: str,
        message_id: int,
        agent_key: str,
        task_id: Optional[str],
        content_sha: str,
        value: Optional[str],
        reasons: Optional[list] = None,
        comment: str = '',
        nonce: str,
        reactor: str = 'owner',
        axis: str = '',
        seen_sha: Optional[str] = None,
        source_kind: str = 'owner',
    ) -> dict:
        """Set the reactor's whole state on one message: emoji (or "none"), reasons, speak/silent
        axis and comment. Returns {"state": current state (None once everything is cleared),
        "log_id": this change's log row, "replayed": a resend}.

        - The same `nonce` for the SAME message and reactor changes nothing and returns the current
          state (a resend after a network drop); for another message it raises `NonceConflict`.
        - Each change is appended to `team_reaction_log` with the previous state (`prev_json`),
          agent, job, source and `effect_state = 'pending'` (an outbox the feedback projector
          applies later, design 3.5).
        - A `seen_sha` (content hash the page saw) that differs from `content_sha` sets
          `stale = 1`; the change is still accepted."""
        emoji = None if value in (None, '', 'none') else str(value)
        if emoji is not None and emoji not in REACTIONS:
            raise TeamError('reaction không hợp lệ')
        reasons = list(dict.fromkeys(str(reason) for reason in reasons or []))
        if any(reason not in REACTION_REASONS for reason in reasons):
            raise TeamError('lý do không hợp lệ')
        axis = str(axis or '').strip()
        if axis not in REACTION_AXES:
            raise TeamError('trục nói/im không hợp lệ')
        comment = str(comment or '').strip()
        if len(comment) > COMMENT_MAX:
            raise TeamError(f'góp ý tối đa {COMMENT_MAX} ký tự')
        nonce = str(nonce or '').strip()
        if not nonce or len(nonce) > 100:
            raise TeamError('nonce không hợp lệ')
        if source_kind not in SOURCE_KINDS:
            raise TeamError('nguồn phản hồi không hợp lệ')
        seen_sha = str(seen_sha).strip()[:128] if seen_sha else None
        stale = int(bool(seen_sha and seen_sha != content_sha))
        now = time.time()
        pair = (session_id, int(message_id), reactor)
        with self._Tx(self) as conn:
            earlier = conn.execute(
                'SELECT id, session_id, message_id, reactor FROM team_reaction_log WHERE nonce=?',
                (nonce,),
            ).fetchone()
            if earlier is not None:
                if (earlier['session_id'], int(earlier['message_id']), earlier['reactor']) != pair:
                    # A nonce from another send: never answer "saved" for a message that did not change.
                    raise NonceConflict('nonce đã dùng cho một tin khác')
                log_id = int(earlier['id'])
            else:
                previous = conn.execute(
                    f'SELECT * FROM team_reactions WHERE {self._PAIR}', pair
                ).fetchone()
                prev_json = _j(self._reaction_snapshot(previous)) if previous is not None else None
                log_id = int(
                    conn.execute(
                        'INSERT INTO team_reaction_log(session_id, message_id, reactor, team_id, '
                        'value, reasons_json, comment, content_sha, nonce, created_at, agent_key, '
                        'task_id, source_kind, axis, prev_json, effect_state) '
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                        (
                            *pair,
                            team_id,
                            emoji,
                            _j(reasons),
                            comment,
                            content_sha,
                            nonce,
                            now,
                            agent_key,
                            task_id,
                            source_kind,
                            axis,
                            prev_json,
                        ),
                    ).lastrowid
                )
                revision = int(
                    conn.execute(
                        f'SELECT COUNT(*) FROM team_reaction_log WHERE {self._PAIR}', pair
                    ).fetchone()[0]
                )
                if emoji is None and not reasons and not comment and not axis:
                    conn.execute(f'DELETE FROM team_reactions WHERE {self._PAIR}', pair)
                else:
                    self._upsert_reaction(
                        conn,
                        (*pair, team_id, agent_key, task_id, emoji, _j(reasons), comment),
                        (content_sha, now, now, source_kind, axis, 'received', ''),
                        (seen_sha, stale, revision, log_id),
                    )
            current = conn.execute(
                f'SELECT * FROM team_reactions WHERE {self._PAIR}', pair
            ).fetchone()
            return {
                'state': self._reaction(current) if current else None,
                'log_id': log_id,
                'replayed': earlier is not None,
            }

    @staticmethod
    def _upsert_reaction(conn, head: tuple, middle: tuple, tail: tuple) -> None:
        conn.execute(
            'INSERT INTO team_reactions(session_id, message_id, reactor, team_id, agent_key, '
            'task_id, value, reasons_json, comment, content_sha, created_at, updated_at, '
            'source_kind, axis, status, status_reason, seen_sha, stale, revision, log_id) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(session_id, message_id, reactor) DO UPDATE SET '
            'value=excluded.value, reasons_json=excluded.reasons_json, comment=excluded.comment, '
            'content_sha=excluded.content_sha, updated_at=excluded.updated_at, '
            'source_kind=excluded.source_kind, axis=excluded.axis, status=excluded.status, '
            'status_reason=excluded.status_reason, seen_sha=excluded.seen_sha, '
            'stale=excluded.stale, revision=excluded.revision, log_id=excluded.log_id',
            head + middle + tail,
        )

    # ---- reaction outbox (feedback projector, T2) -----------------------------------------------

    @staticmethod
    def _log(row) -> dict:
        entry = dict(row)
        entry['reasons'] = json.loads(entry.pop('reasons_json', None) or '[]')
        entry['prev'] = json.loads(entry['prev_json']) if entry.get('prev_json') else None
        refs = entry.get('effect_refs_json')
        entry['effect_refs'] = json.loads(refs) if refs else {}
        return entry

    def reaction_log_row(self, log_id: int) -> Optional[dict]:
        row = self._read_one('SELECT * FROM team_reaction_log WHERE id=?', (int(log_id),))
        return self._log(row) if row else None

    def pending_reaction_logs(self, limit: int = 200) -> list:
        """Log rows still `effect_state = 'pending'` (the projector has not applied them), oldest
        first."""
        rows = self._read(
            "SELECT * FROM team_reaction_log WHERE effect_state='pending' ORDER BY id LIMIT ?",
            (int(limit),),
        )
        return [self._log(row) for row in rows]

    def pair_logs(self, session_id: str, message_id: int, reactor: str) -> list:
        """Every log row of one (message, reactor) pair, in log id order."""
        rows = self._read(
            f'SELECT * FROM team_reaction_log WHERE {self._PAIR} ORDER BY id',
            (session_id, int(message_id), reactor),
        )
        return [self._log(row) for row in rows]

    def mark_reaction_effects(self, log_ids: list, state: str, refs: Optional[dict] = None) -> None:
        ids = [int(log_id) for log_id in log_ids or []]
        if not ids:
            return
        refs_json = _j(refs) if refs is not None else None
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_reaction_log SET effect_state=?, '
                'effect_refs_json=COALESCE(?, effect_refs_json) '
                f'WHERE id IN ({_marks(len(ids))})',
                [state, refs_json, *ids],
            )

    def set_reaction_status(
        self,
        session_id: str,
        message_id: int,
        reactor: str,
        log_id: Optional[int],
        status: str,
        reason: str = '',
    ) -> Optional[dict]:
        """The host records how a reaction is shown (projector, review turn). Written only while the
        reaction is still at change `log_id` (a newer change owns its own status). Returns the new
        state, or None when nothing was written."""
        if status not in REACTION_STATUSES:
            raise TeamError('trạng thái reaction không hợp lệ')
        pair = (session_id, int(message_id), reactor)
        sql = f'UPDATE team_reactions SET status=?, status_reason=? WHERE {self._PAIR}'
        args = [status, str(reason or '')[:300], *pair]
        if log_id is not None:
            sql += ' AND log_id=?'
            args.append(int(log_id))
        with self._Tx(self) as conn:
            if conn.execute(sql, args).rowcount != 1:
                return None
            row = conn.execute(f'SELECT * FROM team_reactions WHERE {self._PAIR}', pair).fetchone()
            return self._reaction(row) if row else None

    def _reactions_in_status(self, columns: str, statuses, limit: int) -> list:
        wanted = [str(status) for status in statuses or []]
        if not wanted:
            return []
        return self._read(
            f'SELECT {columns} FROM team_reactions WHERE log_id IS NOT NULL '
            f'AND status IN ({_marks(len(wanted))}) ORDER BY updated_at LIMIT ?',
            [*wanted, int(limit)],
        )

    def open_reaction_logs(self, statuses, limit: int = 200) -> list:
        """Change ids (`log_id`) of reactions in one of `statuses` (the projector writes status back)."""
        return [int(row[0]) for row in self._reactions_in_status('log_id', statuses, limit)]

    def open_reaction_rows(self, statuses, limit: int = 200) -> list:
        """Like `open_reaction_logs` but returns the reactions themselves in one read, so the
        projector's tick reconciles statuses in a batch instead of reading each one again."""
        return [self._reaction(row) for row in self._reactions_in_status('*', statuses, limit)]

    def reaction_log_rows(self, log_ids: list) -> dict:
        """{log_id: log row} for many ids in one read."""
        ids = sorted({int(log_id) for log_id in log_ids or []})
        if not ids:
            return {}
        rows = self._read(f'SELECT * FROM team_reaction_log WHERE id IN ({_marks(len(ids))})', ids)
        return {int(row['id']): self._log(row) for row in rows}

    def agent_reactions_for(self, session_id: str, message_ids: list) -> dict:
        """{message_id: [agent reactions]} (reactor `agent:<key>`, source leader/member) for a page
        of messages."""
        ids = [int(message_id) for message_id in message_ids or []]
        if not ids:
            return {}
        rows = self._read(
            "SELECT * FROM team_reactions WHERE session_id=? AND reactor LIKE 'agent:%' "
            f'AND message_id IN ({_marks(len(ids))}) ORDER BY updated_at',
            [session_id, *ids],
        )
        grouped: dict = {}
        for row in rows:
            grouped.setdefault(int(row['message_id']), []).append(self._reaction(row))
        return grouped

    def reaction_of(
        self, session_id: str, message_id: int, reactor: str = 'owner'
    ) -> Optional[dict]:
        row = self._read_one(
            f'SELECT * FROM team_reactions WHERE {self._PAIR}',
            (session_id, int(message_id), reactor),
        )
        return self._reaction(row) if row else None

    def reactions_for(self, session_id: str, message_ids: list, reactor: str = 'owner') -> dict:
        """{message_id: state} for a page of messages."""
        ids = [int(message_id) for message_id in message_ids or []]
        if not ids:
            return {}
        rows = self._read(
            'SELECT * FROM team_reactions WHERE session_id=? AND reactor=? '
            f'AND message_id IN ({_marks(len(ids))})',
            [session_id, reactor, *ids],
        )
        return {int(row['message_id']): self._reaction(row) for row in rows}

    def reaction_log(self, session_id: str, message_id: int) -> list:
        rows = self._read(
            'SELECT * FROM team_reaction_log WHERE session_id=? AND message_id=? ORDER BY id',
            (session_id, int(message_id)),
        )
        return [dict(row) for row in rows]

    def recent_feedback(
        self,
        team_id: str,
        agent_key: str,
        since: float,
        limit: int = 5,
        reactor: Optional[str] = 'owner',
        feedback_only: bool = False,
    ) -> list:
        """Feedback still in force on `agent_key`'s messages in exactly team `team_id`, newest first
        (spec 14.4 point 3). By default only the owner's; `reactor=None` takes everyone, and
        `reactor="agent:%"` (LIKE) only agents."""
        sql = 'SELECT * FROM team_reactions WHERE team_id=? AND agent_key=? AND updated_at >= ?'
        args: list = [team_id, agent_key, float(since)]
        if reactor is not None:
            sql += ' AND reactor LIKE ?' if '%' in reactor else ' AND reactor=?'
            args.append(reactor)
        if feedback_only:
            # Reasons or a comment, not a bare emoji, so frequent emoji never push a real review out.
            sql += " AND (reasons_json != '[]' OR comment != '')"
        sql += ' ORDER BY updated_at DESC, message_id DESC LIMIT ?'
        args.append(int(limit))
        return [self._reaction(row) for row in self._read(sql, args)]

    def unconsumed_feedback(self, team_id: str, statuses, limit: int = 12) -> list:
        """The OWNER's feedback in team `team_id` still in a not-yet-reviewed status (T4), newest
        first. One query on the `team_reactions_status` index, with a row cap."""
        wanted = [str(status) for status in statuses or ()]
        if not wanted:
            return []
        rows = self._read(
            f'SELECT * FROM team_reactions WHERE team_id=? AND status IN ({_marks(len(wanted))}) '
            "AND reactor='owner' ORDER BY updated_at DESC LIMIT ?",
            [str(team_id), *wanted, max(1, min(200, int(limit)))],
        )
        return [self._reaction(row) for row in rows]

    def _set_reaction_time(self, session_id: str, message_id: int, ts: float) -> None:
        """Tests only: move a reaction's update time back."""
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE team_reactions SET updated_at=? WHERE session_id=? AND message_id=?',
                (float(ts), session_id, int(message_id)),
            )

    # ---- per-agent busy locks (D3, relaxed) -----------------------------------------------------
    # `agent_busy` holds two kinds of rows under the same key column:
    # - the WHOLE-agent row `<agent_key>`: a proactive pulse, a review, or a row from an older
    #   version. It blocks every team turn of that agent and is blocked by any other row of it.
    # - a THREAD row `<agent_key>#<team_id>`: one team turn holding thread `teammate:<team>:<agent>`.
    #   Two different teams no longer block each other; inside one team an agent still runs one
    #   turn at a time (one CLI session must not run twice). The other old reasons for D3 are
    #   handled elsewhere now: lessons are written under `accept_lock`, threads are split per team.
    SLOT_SEP = '#'
    # Every row of one agent: its whole-agent row or any of its thread rows.
    _ANY_ROW_OF_AGENT = '(agent_key=? OR substr(agent_key, 1, ?)=?)'

    @classmethod
    def busy_slot(cls, agent_key: str, team_id: str) -> str:
        return f'{agent_key}{cls.SLOT_SEP}{team_id}'

    @classmethod
    def _bare_agent(cls, slot: str) -> str:
        return str(slot).split(cls.SLOT_SEP, 1)[0]

    @classmethod
    def _any_row_args(cls, agent_key: str) -> tuple:
        prefix = f'{agent_key}{cls.SLOT_SEP}'
        return (agent_key, len(prefix), prefix)

    @classmethod
    def _lock_row(cls, row: Any) -> dict:
        lock = dict(row)
        lock['slot'] = lock['agent_key']
        lock['agent_key'] = cls._bare_agent(lock['agent_key'])
        return lock

    @staticmethod
    def _at(now: Optional[float]) -> float:
        return time.time() if now is None else float(now)

    def acquire_busy(
        self,
        agent_key: str,
        team_id: str,
        turn_id: str,
        lease_s: float = 300,
        now: Optional[float] = None,
        per_team: bool = False,
    ) -> bool:
        """Take a busy lock. `per_team=False` (pulse, review): the whole-agent row, only while the
        agent has no live row at all. `per_team=True` (team turn): the thread row of `team_id`,
        blocked only by the whole-agent row and by another turn of THAT team."""
        at = self._at(now)
        slot = self.busy_slot(agent_key, team_id) if per_team else agent_key
        with self._Tx(self) as conn:
            if per_team:
                holders = conn.execute(
                    'SELECT * FROM agent_busy WHERE agent_key IN (?, ?)', (agent_key, slot)
                ).fetchall()
            else:
                holders = conn.execute(
                    f'SELECT * FROM agent_busy WHERE {self._ANY_ROW_OF_AGENT}',
                    self._any_row_args(agent_key),
                ).fetchall()
            for holder in holders:
                if holder['turn_id'] != turn_id and float(holder['lease_until']) > at:
                    return False
            conn.execute(
                'INSERT INTO agent_busy(agent_key, team_id, turn_id, lease_until) '
                'VALUES (?, ?, ?, ?) ON CONFLICT(agent_key) DO UPDATE SET '
                'team_id=excluded.team_id, turn_id=excluded.turn_id, lease_until=excluded.lease_until',
                (slot, team_id, turn_id, at + float(lease_s)),
            )
            return True

    def renew_busy(
        self, agent_key: str, turn_id: str, lease_s: float, now: Optional[float] = None
    ) -> bool:
        """Extend the lock of exactly turn `turn_id` while it still runs (GOAL T1, long turns up to
        STEP_TIMEOUT_S). UPDATE only: a released row (turn done) or one owned by another turn is
        left alone and never taken back. True when extended."""
        until = self._at(now) + float(lease_s)
        with self._Tx(self) as conn:
            changed = conn.execute(
                f'UPDATE agent_busy SET lease_until=? WHERE turn_id=? AND {self._ANY_ROW_OF_AGENT}',
                (until, turn_id, *self._any_row_args(agent_key)),
            ).rowcount
        return changed == 1

    def busy_turn(self, agent_key: str, team_id: Optional[str] = None) -> Optional[str]:
        """The turn written on the agent's lock row (even an expired one nobody took), None when
        there is no row. With `team_id`: that team's thread row (a team turn checking it still
        holds the lock)."""
        slot = agent_key if team_id is None else self.busy_slot(agent_key, team_id)
        row = self._read_one('SELECT turn_id FROM agent_busy WHERE agent_key=?', (slot,))
        return str(row['turn_id']) if row else None

    def release_busy(self, agent_key: str, turn_id: str) -> None:
        with self._Tx(self) as conn:
            conn.execute(
                f'DELETE FROM agent_busy WHERE turn_id=? AND {self._ANY_ROW_OF_AGENT}',
                (turn_id, *self._any_row_args(agent_key)),
            )

    def busy_of(self, agent_key: str, now: Optional[float] = None) -> Optional[dict]:
        """Any live row of the agent (whole or thread): it is busy with something. The returned
        `agent_key` is the bare agent key and `slot` the row's real key."""
        row = self._read_one(
            f'SELECT * FROM agent_busy WHERE {self._ANY_ROW_OF_AGENT} AND lease_until > ? '
            'ORDER BY lease_until DESC LIMIT 1',
            (*self._any_row_args(agent_key), self._at(now)),
        )
        return self._lock_row(row) if row else None

    def busy_blocking(
        self, agent_key: str, team_id: str, now: Optional[float] = None
    ) -> Optional[dict]:
        """The live row BLOCKING the agent's team turn in `team_id`: the whole-agent row or another
        turn of the same team. A turn in another team does not block, so it is not returned."""
        row = self._read_one(
            'SELECT * FROM agent_busy WHERE agent_key IN (?, ?) AND lease_until > ? '
            'ORDER BY lease_until DESC LIMIT 1',
            (agent_key, self.busy_slot(agent_key, team_id), self._at(now)),
        )
        return self._lock_row(row) if row else None

    def busy_keys(self, now: Optional[float] = None) -> set:
        """Every agent holding a live lock (one read for the whole layer 3 pulse)."""
        rows = self._read(
            'SELECT agent_key FROM agent_busy WHERE lease_until > ?', (self._at(now),)
        )
        return {self._bare_agent(row[0]) for row in rows}

    # ---- chat reply outcomes --------------------------------------------------------------------

    _REPLY_KEY = 'team_id=? AND message_id=? AND agent_key=?'

    def queue_replies(self, team_id: str, message_id: int, agent_keys: list) -> list:
        """Record a message's replies as `queued`, in @ order. Existing rows stay as they are (a
        resend never doubles them)."""
        now = time.time()
        with self._Tx(self) as conn:
            for position, key in enumerate(agent_keys):
                conn.execute(
                    'INSERT OR IGNORE INTO team_replies(team_id, message_id, agent_key, seq, status, '
                    "created_at, updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?)",
                    (team_id, int(message_id), key, position, now, now),
                )
        return self.replies_of(team_id, message_id)

    def replies_of(self, team_id: str, message_id: int) -> list:
        rows = self._read(
            'SELECT * FROM team_replies WHERE team_id=? AND message_id=? ORDER BY seq',
            (team_id, int(message_id)),
        )
        return [dict(row) for row in rows]

    def reply(self, team_id: str, message_id: int, agent_key: str) -> Optional[dict]:
        row = self._read_one(
            f'SELECT * FROM team_replies WHERE {self._REPLY_KEY}',
            (team_id, int(message_id), agent_key),
        )
        return dict(row) if row else None

    def replies_for(self, team_id: str, message_ids: list) -> dict:
        """{message_id: [replies in order]} for a page of messages."""
        ids = [int(message_id) for message_id in message_ids or []]
        grouped: dict = {}
        if not ids:
            return grouped
        rows = self._read(
            f'SELECT * FROM team_replies WHERE team_id=? AND message_id IN ({_marks(len(ids))}) '
            'ORDER BY seq',
            [team_id, *ids],
        )
        for row in rows:
            grouped.setdefault(int(row['message_id']), []).append(dict(row))
        return grouped

    def claim_reply(self, team_id: str, message_id: int, agent_key: str) -> Optional[int]:
        """Compare and set queued -> running: each attempt of a reply runs at most once. Returns
        the attempt number claimed (the caller passes it back when settling), None when not won."""
        key = (team_id, int(message_id), agent_key)
        with self._Tx(self) as conn:
            row = conn.execute(
                f"SELECT attempt FROM team_replies WHERE {self._REPLY_KEY} AND status='queued'", key
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE team_replies SET status='running', reason='', detail='', updated_at=? "
                f"WHERE {self._REPLY_KEY} AND status='queued'",
                (time.time(), *key),
            )
        return int(row['attempt'])

    def settle_reply(
        self,
        team_id: str,
        message_id: int,
        agent_key: str,
        status: str,
        *,
        attempt: int,
        reason: str = '',
        detail: str = '',
        turn_id: Optional[str] = None,
        result_msg_id: Optional[int] = None,
        engine: str = '',
        model: str = '',
    ) -> bool:
        """Record the outcome of exactly attempt `attempt` while the reply is still open: an old
        turn that comes back late (treated as unfinished at restart, then retried by the owner)
        cannot overwrite the newer attempt. True when written."""
        if status not in REPLY_STATUS:
            raise ValueError(status)
        with self._Tx(self) as conn:
            changed = conn.execute(
                'UPDATE team_replies SET status=?, reason=?, detail=?, '
                'turn_id=COALESCE(?, turn_id), result_msg_id=COALESCE(?, result_msg_id), '
                "engine=CASE WHEN ?='' THEN engine ELSE ? END, "
                "model=CASE WHEN ?='' THEN model ELSE ? END, updated_at=? "
                f"WHERE {self._REPLY_KEY} AND attempt=? AND status IN ('queued', 'running')",
                (
                    status,
                    str(reason or '')[:60],
                    str(detail or '')[:500],
                    turn_id,
                    result_msg_id,
                    engine,
                    engine,
                    model,
                    model,
                    time.time(),
                    team_id,
                    int(message_id),
                    agent_key,
                    int(attempt),
                ),
            ).rowcount
        return changed == 1

    def retry_reply(
        self, team_id: str, message_id: int, agent_key: str, stuck_after_s: float = STUCK_QUEUED_S
    ) -> Optional[dict]:
        """Retry a failed reply: compare and set error -> queued with `attempt` + 1. A double click,
        or a click while it runs or after it finished, does nothing (None): no second turn, no
        duplicate result. A reply stuck `queued` too long (its task never started) can be retried
        too; if the old attempt ever runs, it cannot overwrite the new outcome (attempt)."""
        now = time.time()
        with self._Tx(self) as conn:
            changed = conn.execute(
                "UPDATE team_replies SET status='queued', attempt=attempt+1, reason='', detail='', "
                f"updated_at=? WHERE {self._REPLY_KEY} AND (status='error' "
                "OR (status='queued' AND updated_at<?))",
                (now, team_id, int(message_id), agent_key, now - float(stuck_after_s)),
            ).rowcount
        if changed != 1:
            return None
        return self.reply(team_id, message_id, agent_key)

    def interrupt_open_replies(self, before: Optional[float] = None) -> list:
        """After a restart, replies left `queued`/`running` have no runner. They become `error` with
        reason `restart` (Retry available) instead of spinning forever or rerunning unasked.
        Returns the rows changed."""
        with self._Tx(self) as conn:
            # `before`: only replies of the PREVIOUS process (written before this one started). One
            # sent in this process before its first recovery tick is really running.
            cutoff = float(before) if before is not None else time.time() + 1
            stuck = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM team_replies WHERE status IN ('queued', 'running') "
                    'AND updated_at<?',
                    (cutoff,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE team_replies SET status='error', reason='restart', updated_at=? "
                "WHERE status IN ('queued', 'running') AND updated_at<?",
                (time.time(), cutoff),
            )
        return stuck

    # ---- teams of an agent ----------------------------------------------------------------------

    def teams_of_agent(self, agent_key: str) -> list:
        """Every team not archived that `agent_key` ever belonged to, including teams it left: its
        old jobs still show on the Work tab."""
        rows = self._read(
            'SELECT t.* FROM teams t JOIN team_members m ON m.team_id=t.team_id '
            "WHERE m.agent_key=? AND t.status != 'archived' ORDER BY t.updated_at DESC",
            (str(agent_key or ''),),
        )
        return [self._team(row) for row in rows]

    def teams_of_agents(self, agent_keys: list) -> dict:
        """{agent_key: teams_of_agent(agent_key)} for several members in one read, each team built
        once however many of them belong to it (job counts used to ask once per assistant)."""
        keys = list(dict.fromkeys(str(key) for key in agent_keys if key))
        by_agent: dict = {key: [] for key in keys}
        built: dict = {}
        with closing(self._conn()) as conn:
            for batch in _chunks(keys):
                rows = conn.execute(
                    'SELECT m.agent_key AS _member, t.* FROM teams t '
                    'JOIN team_members m ON m.team_id=t.team_id '
                    f"WHERE m.agent_key IN ({_marks(len(batch))}) AND t.status != 'archived' "
                    'ORDER BY t.updated_at DESC',
                    batch,
                ).fetchall()
                for row in rows:
                    team_id = row['team_id']
                    if team_id not in built:
                        built[team_id] = self._team(row)
                    by_agent[row['_member']].append(dict(built[team_id]))
        return by_agent
