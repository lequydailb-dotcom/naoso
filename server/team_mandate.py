"""A Team's department mandate, and the opportunities it spots in the sources it was granted.

Design note: team-duyet-muc-tieu-nghiem-thu, part 2.

Only the owner writes a mandate (team_api HTTP routes; a NAOTA_TEAM directive can never set one). A team has at most
one, made of:

    outcome        what the department exists for, in the owner's words
    metrics        lines of text saying how the owner judges it (shown to members)
    sources        what the team may look at, each one a granted reference:
                     folder:<path inside the brain>   the files of that folder (size and mtime)
                     kanban                            Kanban jobs of the brain that failed or got blocked
                     mcp:<connection id>               whether that connection is healthy (absent = reported, never guessed)
                     test:<check command>              exit code of a command written by the OWNER (it runs at the `auto`
                                                      level, so it may run code such as pytest; a timeout is a failure)
    scope          the edge of what the team may pick up
    budget         observations per day, and jobs per day the mandate may open
    cadence_min    minutes between two looks at the sources
    autonomy       per opportunity kind: `act` opens the job, `approve` opens it behind an approval card, `propose` puts a
                   card in the chat for the owner; a kind in no list is only watched
    stop           {"max_open_jobs": N}: past N open jobs, new ones are proposed instead of opened

Status is off (no row, or switched off), active, paused or revoked. Teams without a mandate behave exactly as before.
Each edit stores a new version and keeps the old ones; revoking cancels the mandate's jobs that have not started and
closes its pending opportunities and approval requests.

Watching uses no model. Every granted source is read and the reading is stored with a version key; when the key moves
compared with the previous reading of the same source, that change becomes an opportunity which carries the source,
the reference, the data version, why it matters to the outcome and what it should bring. An unreadable source is
stored as missing and shown, and never produces an opportunity. Opportunities are unique per (team, source, ref,
version): a rejected one stays closed until the data moves again. Each (source, ref) rests for a cooldown after it
produced one, and an opportunity nobody acts on expires. The decision (none, watch, propose, ask, enqueue) comes from
the autonomy table, the budget and the stop rule. A job opened by the mandate records the chain mandate@version ->
observation -> opportunity in its source reference and in its brief, and any approval it needs goes through the same
approval gate as every other job.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

STATUSES = ('off', 'active', 'paused', 'revoked')
SOURCE_TYPES = ('folder', 'kanban', 'mcp', 'test')
KINDS = ('file_changed', 'job_failed', 'test_failing', 'connection_down')
DECISIONS = ('none', 'watch', 'propose', 'ask', 'enqueue')
OPEN_OPP = ('open', 'proposed')
DEFAULT_BUDGET = {'observe_per_day': 48, 'jobs_per_day': 3}
DEFAULT_CADENCE_MIN = 60
DEFAULT_COOLDOWN_MIN = 60
DEFAULT_EXPIRE_H = 48
FOLDER_MAX_FILES = 300
TEXT_MAX = 2000

KIND_LABEL = {
    'file_changed': 'tài liệu trong thư mục được giao thay đổi',
    'job_failed': 'việc Kanban của bộ não bị lỗi hay bị chặn',
    'test_failing': 'lệnh kiểm tra đang báo lỗi',
    'connection_down': 'kết nối được giao đang lỗi',
}
KIND_BENEFIT = {
    'file_changed': 'cập nhật kịp theo dữ liệu mới',
    'job_failed': 'gỡ việc đang kẹt trước khi ảnh hưởng tiếp',
    'test_failing': 'sửa lỗi trước khi tới tay khách',
    'connection_down': 'khôi phục nguồn dữ liệu của nhóm',
}

# Autonomy levels from the most to the least free, with the decision each one asks for.
_LEVEL_DECISION = (('act', 'enqueue'), ('approve', 'ask'), ('propose', 'propose'))
# Columns stored as JSON on a mandate row, with the value an empty column stands for.
_MANDATE_JSON_COLUMNS = {
    'metrics': '[]',
    'sources': '[]',
    'budget': '{}',
    'autonomy': '{}',
    'stop': '{}',
}
_EDITABLE_OPP_FIELDS = frozenset(
    {'decision', 'status', 'task_id', 'approval_id', 'message_id', 'decided_by'}
)
_VIEW_FIELDS = (
    'opp_id',
    'team_id',
    'mandate_version',
    'source',
    'ref',
    'version_key',
    'kind',
    'reason',
    'benefit',
    'evidence',
    'decision',
    'status',
    'task_id',
    'approval_id',
    'created_at',
    'expires_at',
    'decided_by',
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_mandates(
  team_id TEXT PRIMARY KEY,
  version INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'off',
  outcome TEXT NOT NULL DEFAULT '',
  metrics_json TEXT NOT NULL DEFAULT '[]',
  sources_json TEXT NOT NULL DEFAULT '[]',
  scope TEXT NOT NULL DEFAULT '',
  budget_json TEXT NOT NULL DEFAULT '{}',
  cadence_min INTEGER NOT NULL DEFAULT 60,
  autonomy_json TEXT NOT NULL DEFAULT '{}',
  stop_json TEXT NOT NULL DEFAULT '{}',
  updated_by TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  last_observed_at REAL
);
CREATE TABLE IF NOT EXISTS team_mandate_versions(
  team_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  snapshot_json TEXT NOT NULL,
  by TEXT NOT NULL DEFAULT '',
  at REAL NOT NULL,
  PRIMARY KEY(team_id, version)
);
CREATE TABLE IF NOT EXISTS team_mandate_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  by TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}',
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS team_mandate_events_team ON team_mandate_events(team_id, id);
CREATE TABLE IF NOT EXISTS mandate_observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id TEXT NOT NULL,
  mandate_version INTEGER NOT NULL,
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  version_key TEXT NOT NULL,
  ok INTEGER NOT NULL,
  summary_json TEXT NOT NULL DEFAULT '{}',
  observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS mandate_observations_src ON mandate_observations(team_id, source, ref, id);
CREATE INDEX IF NOT EXISTS mandate_observations_day ON mandate_observations(team_id, observed_at);
CREATE TABLE IF NOT EXISTS mandate_opportunities(
  opp_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL,
  mandate_version INTEGER NOT NULL,
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  version_key TEXT NOT NULL,
  kind TEXT NOT NULL,
  reason TEXT NOT NULL,
  benefit TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  observation_id INTEGER,
  decision TEXT NOT NULL DEFAULT 'none',
  status TEXT NOT NULL DEFAULT 'open',
  task_id TEXT,
  approval_id TEXT,
  message_id INTEGER,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  decided_by TEXT NOT NULL DEFAULT '',
  UNIQUE(team_id, source, ref, version_key)
);
CREATE INDEX IF NOT EXISTS mandate_opps_team ON mandate_opportunities(team_id, status, created_at);
"""


def _dumps(value: Any) -> str:
    """Stable JSON: sorted keys, so equal data always hashes and compares the same."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _trim(value: Any, limit: int = TEXT_MAX) -> str:
    return str(value or '').strip()[:limit]


def _digest(value: Any) -> str:
    return hashlib.sha256(_dumps(value).encode('utf-8')).hexdigest()[:24]


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


class MandateError(ValueError):
    pass


# Everything that changes what a mandate may do (status, revoke) and everything that acts in its name (opening a job,
# the owner accepting a card) takes the team's lock, so a revoke that lands during a long observation pass stops
# whatever that pass would have done next.
_locks_by_team: dict = {}
_locks_guard = threading.Lock()


def team_lock(team_id: str) -> threading.RLock:
    with _locks_guard:
        return _locks_by_team.setdefault(team_id, threading.RLock())


def parse_source(raw: Any) -> Optional[dict]:
    """Read a granted source ("folder:<rel>", "kanban", "mcp:<id>", "test:<cmd>") into {type, ref, raw}.

    None means it is not something a mandate may be granted."""
    text = str(raw or '').strip()
    if not text:
        return None
    head, _, tail = text.partition(':')
    kind = head.strip().lower()
    ref = tail.strip()
    if kind not in SOURCE_TYPES:
        return None
    if kind == 'kanban':
        return {'type': 'kanban', 'ref': 'kanban', 'raw': 'kanban'}
    if not ref:
        return None
    if kind == 'folder':
        rel = Path(ref)
        # Only a relative path that stays inside the brain.
        if rel.is_absolute() or '..' in rel.parts:
            return None
    short = ref[:400]
    return {'type': kind, 'ref': short, 'raw': kind + ':' + short}


def _clean_sources(given: Any) -> list:
    parsed, rejected = [], []
    for raw in (given or [])[:20]:
        source = parse_source(raw)
        if source is None:
            rejected.append(str(raw)[:80])
            continue
        if all(seen['raw'] != source['raw'] for seen in parsed):
            parsed.append(source)
    if rejected:
        raise MandateError('nguồn không hợp lệ: ' + ', '.join(rejected))
    if not parsed:
        raise MandateError('cần ít nhất một nguồn được giao')
    return [source['raw'] for source in parsed]


def _clean_budget(given: Any) -> dict:
    budget = dict(DEFAULT_BUDGET)
    for name in DEFAULT_BUDGET:
        if name not in (given or {}):
            continue
        try:
            budget[name] = min(1000, max(0, int(given[name])))
        except (TypeError, ValueError):
            raise MandateError(f'ngân sách {name} phải là số')
    return budget


def _clean_autonomy(given: Any) -> dict:
    """Keep known kinds only, and put each kind at one level: the first (freest) level that lists it."""
    placed: set = set()
    autonomy = {}
    wanted = {
        level: [k for k in (given.get(level) or []) if k in KINDS] for level, _ in _LEVEL_DECISION
    }
    for level, _ in _LEVEL_DECISION:
        kept = []
        for kind in wanted[level]:
            if kind not in placed:
                placed.add(kind)
                kept.append(kind)
        autonomy[level] = kept
    return autonomy


def clean(body: dict) -> dict:
    """Check an owner's mandate and return it normalised; MandateError says what to fix."""
    outcome = _trim(body.get('outcome'), 1000)
    if not outcome:
        raise MandateError('thiếu mục tiêu (outcome)')
    metrics = [_trim(line, 300) for line in (body.get('metrics') or []) if str(line or '').strip()]
    sources = _clean_sources(body.get('sources'))
    budget = _clean_budget(body.get('budget'))
    try:
        minutes = int(body.get('cadence_min') or DEFAULT_CADENCE_MIN)
    except (TypeError, ValueError):
        raise MandateError('chu kỳ quan sát phải là số phút')
    autonomy = _clean_autonomy(body.get('autonomy') or {})
    stop = {}
    limit = (body.get('stop') or {}).get('max_open_jobs')
    if limit not in (None, ''):
        try:
            stop['max_open_jobs'] = max(0, int(body['stop']['max_open_jobs']))
        except (TypeError, ValueError):
            raise MandateError('giới hạn việc mở phải là số')
    return {
        'outcome': outcome,
        'metrics': metrics[:12],
        'sources': sources,
        'scope': _trim(body.get('scope'), 1000),
        'budget': budget,
        'cadence_min': min(7 * 24 * 60, max(5, minutes)),
        'autonomy': autonomy,
        'stop': stop,
    }


def _with_json(row, column: str, key: str) -> Optional[dict]:
    if row is None:
        return None
    return dict(row, **{key: json.loads(row[column])})


class MandateStore:
    """SQLite storage for mandates, their versions and events, observations and opportunities."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    @contextmanager
    def _write(self):
        """One IMMEDIATE transaction: committed when the block ends, rolled back when it raises."""
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            conn.execute('COMMIT')
        finally:
            conn.close()

    def _read(self, sql: str, args=()) -> list:
        with closing(self._connect()) as conn:
            return conn.execute(sql, args).fetchall()

    @staticmethod
    def _mandate(row) -> Optional[dict]:
        if row is None:
            return None
        out = dict(row)
        for name, empty in _MANDATE_JSON_COLUMNS.items():
            out[name] = json.loads(out.pop(name + '_json') or empty)
        return out

    @staticmethod
    def _opp(row) -> Optional[dict]:
        if row is None:
            return None
        out = dict(row)
        out['evidence'] = json.loads(out.pop('evidence_json') or '[]')
        return out

    def _log(self, conn, team_id: str, kind: str, by: str, detail: Optional[dict] = None) -> None:
        conn.execute(
            'INSERT INTO team_mandate_events(team_id, kind, by, detail_json, at) VALUES(?,?,?,?,?)',
            (team_id, kind, by, _dumps(detail or {}), self.clock()),
        )

    # ---- the mandate itself ----
    def get(self, team_id: str) -> Optional[dict]:
        rows = self._read('SELECT * FROM team_mandates WHERE team_id=?', (team_id,))
        return self._mandate(rows[0] if rows else None)

    def active(self) -> list:
        rows = self._read("SELECT * FROM team_mandates WHERE status='active'")
        return [self._mandate(row) for row in rows]

    def put(
        self, team_id: str, body: dict, by: str = 'owner', status: Optional[str] = None
    ) -> dict:
        """Write the mandate as a new version. A first mandate starts `off` unless `status` is given."""
        mandate = clean(body)
        if status not in (None, 'off', 'active', 'paused'):
            raise MandateError(
                'sửa mục tiêu chỉ đặt được trạng thái tắt, bật hay tạm dừng; thu hồi dùng nút Thu hồi'
            )
        now = self.clock()
        with team_lock(team_id), self._write() as conn:
            previous = conn.execute(
                'SELECT version, status, created_at FROM team_mandates WHERE team_id=?', (team_id,)
            ).fetchone()
            if previous is None:
                version, kept_status, created = 1, 'off', now
            else:
                version = int(previous['version']) + 1
                # A revoked mandate does not come back to life by being edited.
                kept_status = previous['status'] if previous['status'] != 'revoked' else 'off'
                created = previous['created_at']
            new_status = status or kept_status
            if new_status not in STATUSES:
                raise MandateError('trạng thái không hợp lệ')
            row = {
                'team_id': team_id,
                'version': version,
                'status': new_status,
                'outcome': mandate['outcome'],
                'metrics_json': _dumps(mandate['metrics']),
                'sources_json': _dumps(mandate['sources']),
                'scope': mandate['scope'],
                'budget_json': _dumps(mandate['budget']),
                'cadence_min': mandate['cadence_min'],
                'autonomy_json': _dumps(mandate['autonomy']),
                'stop_json': _dumps(mandate['stop']),
                'updated_by': by,
                'created_at': created,
                'updated_at': now,
                'last_observed_at': None,
            }
            conn.execute(
                f'INSERT OR REPLACE INTO team_mandates({", ".join(row)}) '
                f'VALUES({_placeholders(len(row))})',
                tuple(row.values()),
            )
            conn.execute(
                'INSERT INTO team_mandate_versions(team_id, version, snapshot_json, by, at) VALUES(?,?,?,?,?)',
                (team_id, version, _dumps(dict(mandate, status=new_status)), by, now),
            )
            self._log(
                conn,
                team_id,
                'created' if previous is None else 'edited',
                by,
                {'version': version, 'status': new_status},
            )
        return self.get(team_id)

    def set_status(self, team_id: str, status: str, by: str = 'owner') -> Optional[dict]:
        if status not in STATUSES:
            raise MandateError('trạng thái không hợp lệ')
        with team_lock(team_id), self._write() as conn:
            row = conn.execute(
                'SELECT status FROM team_mandates WHERE team_id=?', (team_id,)
            ).fetchone()
            if row is None:
                raise MandateError('nhóm chưa có mục tiêu')
            if row['status'] == 'revoked':
                raise MandateError('mục tiêu đã thu hồi; viết lại mục tiêu mới để dùng tiếp')
            conn.execute(
                'UPDATE team_mandates SET status=?, updated_at=? WHERE team_id=?',
                (status, self.clock(), team_id),
            )
            self._log(conn, team_id, 'status', by, {'from': row['status'], 'to': status})
        return self.get(team_id)

    def versions(self, team_id: str) -> list:
        rows = self._read(
            'SELECT team_id, version, snapshot_json, by, at FROM team_mandate_versions '
            'WHERE team_id=? ORDER BY version',
            (team_id,),
        )
        return [_with_json(row, 'snapshot_json', 'snapshot') for row in rows]

    def events(self, team_id: str) -> list:
        rows = self._read(
            'SELECT * FROM team_mandate_events WHERE team_id=? ORDER BY id', (team_id,)
        )
        return [_with_json(row, 'detail_json', 'detail') for row in rows]

    def mark_observed(self, team_id: str, at: float) -> None:
        with self._write() as conn:
            conn.execute(
                'UPDATE team_mandates SET last_observed_at=? WHERE team_id=?', (at, team_id)
            )

    # ---- observations ----
    def last_observation(self, team_id: str, source: str, ref: str) -> Optional[dict]:
        """The reading the next one is compared with. Readings whose change was held back by a cooldown are skipped,
        so that change still surfaces once the cooldown ends."""
        rows = self._read(
            'SELECT * FROM mandate_observations '
            'WHERE team_id=? AND source=? AND ref=? '
            "AND json_extract(summary_json, '$.suppressed') IS NULL "
            'ORDER BY id DESC LIMIT 1',
            (team_id, source, ref),
        )
        return _with_json(rows[0], 'summary_json', 'summary') if rows else None

    def observation(self, obs_id: int) -> Optional[dict]:
        rows = self._read('SELECT * FROM mandate_observations WHERE id=?', (int(obs_id or 0),))
        return _with_json(rows[0], 'summary_json', 'summary') if rows else None

    def suppress_observation(self, obs_id: int) -> None:
        with self._write() as conn:
            row = conn.execute(
                'SELECT summary_json FROM mandate_observations WHERE id=?', (int(obs_id),)
            ).fetchone()
            if row is None:
                return
            summary = json.loads(row['summary_json'] or '{}')
            summary['suppressed'] = True
            conn.execute(
                'UPDATE mandate_observations SET summary_json=? WHERE id=?',
                (_dumps(summary), int(obs_id)),
            )

    def add_observation(
        self,
        team_id: str,
        version: int,
        source: str,
        ref: str,
        version_key: str,
        ok: bool,
        summary: dict,
        at: float,
    ) -> int:
        with self._write() as conn:
            cursor = conn.execute(
                'INSERT INTO mandate_observations'
                '(team_id, mandate_version, source, ref, version_key, ok, summary_json, observed_at) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (
                    team_id,
                    int(version),
                    source,
                    ref,
                    version_key,
                    int(bool(ok)),
                    _dumps(summary),
                    at,
                ),
            )
            return int(cursor.lastrowid)

    def observations(self, team_id: str, limit: int = 50) -> list:
        rows = self._read(
            'SELECT * FROM mandate_observations WHERE team_id=? ORDER BY id DESC LIMIT ?',
            (team_id, int(limit)),
        )
        return [_with_json(row, 'summary_json', 'summary') for row in rows]

    def observations_since(self, team_id: str, since: float) -> int:
        # One pass stores every source with the same timestamp, so distinct timestamps count passes.
        rows = self._read(
            'SELECT COUNT(DISTINCT observed_at) FROM mandate_observations '
            'WHERE team_id=? AND observed_at>=?',
            (team_id, since),
        )
        return int(rows[0][0])

    # ---- opportunities ----
    def opportunity(self, opp_id: str) -> Optional[dict]:
        rows = self._read('SELECT * FROM mandate_opportunities WHERE opp_id=?', (opp_id,))
        return self._opp(rows[0] if rows else None)

    def opportunities(
        self, team_id: str, statuses: Optional[tuple] = None, limit: int = 50
    ) -> list:
        where, args = 'team_id=?', [team_id]
        if statuses:
            where += f' AND status IN ({_placeholders(len(statuses))})'
            args.extend(statuses)
        args.append(int(limit))
        rows = self._read(
            f'SELECT * FROM mandate_opportunities WHERE {where} ORDER BY created_at DESC LIMIT ?',
            args,
        )
        return [self._opp(row) for row in rows]

    def add_opportunity(
        self,
        *,
        team_id: str,
        version: int,
        source: str,
        ref: str,
        version_key: str,
        kind: str,
        reason: str,
        benefit: str,
        evidence: list,
        observation_id: int,
        at: float,
        expire_h: float,
        cooldown_min: float,
    ) -> Any:
        """Store a new opportunity and return it. Instead returns "dup" when this data version was already turned
        into one (rejected ones count), or "cooldown" while the source rests after its previous one."""
        key = (team_id, source, ref)
        with self._write() as conn:
            seen = conn.execute(
                'SELECT 1 FROM mandate_opportunities '
                'WHERE team_id=? AND source=? AND ref=? AND version_key=?',
                key + (version_key,),
            ).fetchone()
            if seen:
                return 'dup'
            latest = conn.execute(
                'SELECT MAX(created_at) AS at FROM mandate_opportunities '
                'WHERE team_id=? AND source=? AND ref=?',
                key,
            ).fetchone()
            if latest['at'] is not None and at - float(latest['at']) < cooldown_min * 60:
                return 'cooldown'
            opp_id = 'op_' + secrets.token_hex(8)
            row = {
                'opp_id': opp_id,
                'team_id': team_id,
                'mandate_version': int(version),
                'source': source,
                'ref': ref,
                'version_key': version_key,
                'kind': kind,
                'reason': _trim(reason, 600),
                'benefit': _trim(benefit, 300),
                'evidence_json': _dumps(list(evidence)[:10]),
                'observation_id': observation_id,
                'created_at': at,
                'updated_at': at,
                'expires_at': at + expire_h * 3600,
            }
            conn.execute(
                f'INSERT INTO mandate_opportunities({", ".join(row)}) '
                f'VALUES({_placeholders(len(row))})',
                tuple(row.values()),
            )
            self._log(
                conn,
                team_id,
                'opportunity',
                'host',
                {
                    'opp_id': opp_id,
                    'source': source,
                    'ref': ref,
                    'version_key': version_key,
                    'kind': kind,
                },
            )
            stored = conn.execute(
                'SELECT * FROM mandate_opportunities WHERE opp_id=?', (opp_id,)
            ).fetchone()
            return self._opp(stored)

    def update_opportunity(self, opp_id: str, *, expect: Optional[tuple] = None, **fields) -> bool:
        """Change some fields; with `expect`, only while the status is one of those (compare-and-set)."""
        if not set(fields) <= _EDITABLE_OPP_FIELDS:
            raise MandateError('trường không đổi được')
        assignments = ', '.join(f'{name}=?' for name in fields)
        sql = f'UPDATE mandate_opportunities SET {assignments}, updated_at=? WHERE opp_id=?'
        args = [*fields.values(), self.clock(), opp_id]
        if expect:
            sql += f' AND status IN ({_placeholders(len(expect))})'
            args.extend(expect)
        with self._write() as conn:
            changed = conn.execute(sql, args).rowcount
            if changed and 'status' in fields:
                owner = conn.execute(
                    'SELECT team_id FROM mandate_opportunities WHERE opp_id=?', (opp_id,)
                ).fetchone()
                self._log(
                    conn,
                    owner['team_id'],
                    f'opportunity_{fields["status"]}',
                    fields.get('decided_by') or 'host',
                    {'opp_id': opp_id},
                )
            return changed == 1

    def jobs_opened_since(self, team_id: str, since: float) -> int:
        rows = self._read(
            'SELECT COUNT(*) FROM mandate_opportunities '
            "WHERE team_id=? AND task_id IS NOT NULL AND decided_by='mandate' AND updated_at>=?",
            (team_id, since),
        )
        return int(rows[0][0])

    def expire_due(self, at: float) -> list:
        with self._write() as conn:
            overdue = conn.execute(
                'SELECT * FROM mandate_opportunities '
                "WHERE status IN ('open','proposed','accepting') AND expires_at<?",
                (at,),
            ).fetchall()
            for row in overdue:
                conn.execute(
                    "UPDATE mandate_opportunities SET status='expired', updated_at=? WHERE opp_id=?",
                    (at, row['opp_id']),
                )
                self._log(
                    conn, row['team_id'], 'opportunity_expired', 'host', {'opp_id': row['opp_id']}
                )
            return [self._opp(row) for row in overdue]


# ---------------------------------------------------------------------------
# Reading the sources (plain code, no model)
# ---------------------------------------------------------------------------


def folder_listing(root: Path, rel: str, limit: int = FOLDER_MAX_FILES) -> Optional[dict]:
    """Map each file under `root/rel` to [size, int(mtime)]; None when that folder does not exist inside `root`.

    Hidden entries and symlinks are left out. Past `limit` files the walk stops and adds a "__truncated__" entry."""
    folder = (Path(root) / rel).resolve()
    try:
        folder.relative_to(Path(root).resolve())
    except ValueError:
        return None
    if not folder.is_dir():
        return None
    listing: dict = {}
    for here, subdirs, names in os.walk(folder):
        subdirs[:] = sorted(name for name in subdirs if not name.startswith('.'))
        for name in sorted(names):
            if name.startswith('.'):
                continue
            path = Path(here) / name
            if path.is_symlink():
                continue  # a link could lead outside the brain
            try:
                info = path.lstat()
            except OSError:
                continue
            listing[path.relative_to(folder).as_posix()] = [int(info.st_size), int(info.st_mtime)]
            if len(listing) >= limit:
                listing['__truncated__'] = [limit, 0]
                return listing
    return listing


def _change(
    source: str, ref: str, key: str, kind: str, obs_id: int, evidence: list, detail: str
) -> dict:
    return {
        'source': source,
        'ref': ref,
        'version_key': key,
        'kind': kind,
        'obs': obs_id,
        'evidence': evidence,
        'detail': detail,
    }


class MandateEngine:
    """Runs one observation pass over every mandate that is due (`tick`) and applies the owner's decisions on
    proposals. `deps` provides:

        brain_root(team) -> Path          folder sources are resolved inside the team's brain
        kanban_failures(brain, since) -> [{"ref", "title", "error", "at"}]
        mcp_status(conn_id) -> {"known": bool, "ok": bool, "label": str, "error": str}
        run_test(command, cwd) -> {"ran": bool, "exit": int, "output": str, "error": str}
        open_job(team, title, intent, source_ref) -> (task_id, created)
        clock() -> float
    Posting, approvals and blocking (the approval gate) come from the TeamRunner."""

    def __init__(
        self,
        store: MandateStore,
        runner: Any,
        deps: Any,
        cooldown_min: float = DEFAULT_COOLDOWN_MIN,
        expire_h: float = DEFAULT_EXPIRE_H,
    ):
        self.store = store
        self.runner = runner
        self.deps = deps
        self.cooldown_min = cooldown_min
        self.expire_h = expire_h

    def _clock_now(self) -> float:
        return float(self.deps.clock())

    @staticmethod
    def _midnight(now: float) -> float:
        """Local midnight of the day `now` falls in: daily budgets reset there."""
        day = time.localtime(now)
        return time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))

    def due(self, m: dict, now: float) -> bool:
        if m['status'] != 'active':
            return False
        last = m.get('last_observed_at')
        if last is not None and now - float(last) < int(m['cadence_min']) * 60:
            return False
        per_day = (m.get('budget') or {}).get('observe_per_day', DEFAULT_BUDGET['observe_per_day'])
        return self.store.observations_since(m['team_id'], self._midnight(now)) < int(per_day)

    def tick(self) -> list:
        """Look once at every due mandate and act on what changed; returns what happened (for logs and tests)."""
        now = self._clock_now()
        for expired in self.store.expire_due(now):
            self._redraw_card(expired['team_id'], expired['opp_id'])
        results = []
        for mandate in self.store.active():
            try:
                self._pass(mandate, now, results)
            except Exception as ex:  # noqa: BLE001 - a broken mandate must not stop the rest
                print(
                    f'[team mandate] {mandate.get("team_id")}: {type(ex).__name__}: {ex}',
                    file=sys.stderr,
                )
        return [outcome for outcome in results if outcome]

    def _pass(self, mandate: dict, now: float, results: list) -> None:
        """Observe one mandate if it is due, appending each outcome to `results` as it happens (so a failure halfway
        still reports what was already done)."""
        team = self.runner.teams.get(mandate['team_id'])
        if not team or team.get('status') != 'active' or not self.due(mandate, now):
            return
        self.store.mark_observed(mandate['team_id'], now)
        for raw in mandate['sources']:
            source = parse_source(raw)
            if source is None:
                continue
            for change in self._read_source(team, mandate, source, now):
                results.append(self._handle_change(team, mandate, change, now))

    def _current(self, m: dict) -> Optional[dict]:
        """The stored mandate, but only if it is still active at the same version. Call it under team_lock."""
        stored = self.store.get(m['team_id'])
        if not stored or stored['status'] != 'active':
            return None
        if int(stored['version']) != int(m['version']):
            return None
        return stored

    # ---- observing ----
    def _read_source(self, team: dict, m: dict, src: dict, now: float) -> list:
        """Store a reading of one source and return the changes that deserve an opportunity."""
        readers = {
            'folder': self._read_folder,
            'kanban': self._read_kanban,
            'mcp': self._read_mcp,
            'test': self._read_test,
        }
        reader = readers.get(src['type'])
        if reader is None:
            return []
        return reader(team['team_id'], int(m['version']), team, src['ref'], now)

    def _record_missing(self, team_id, version, source, ref, why, now) -> None:
        self.store.add_observation(
            team_id, version, source, ref, 'missing', False, {'missing': why}, now
        )

    def _read_folder(self, team_id, version, team, ref, now) -> list:
        brain = self.deps.brain_root(team)
        listing = folder_listing(brain, ref)
        if listing is None:
            self._record_missing(
                team_id, version, 'folder', ref, f"không có thư mục '{ref}' trong bộ não", now
            )
            return []
        key = _digest(listing)  # the truncation marker is part of the version on purpose
        previous = self.store.last_observation(team_id, 'folder', ref)
        truncated = listing.pop('__truncated__', None) is not None
        summary = {'files': len(listing), 'listing': listing, 'truncated': truncated}
        obs_id = self.store.add_observation(
            team_id, version, 'folder', ref, key, True, summary, now
        )
        # The first good reading is the baseline, not news.
        if previous is None or not previous['ok'] or previous['version_key'] == key:
            return []
        before = (previous.get('summary') or {}).get('listing') or {}
        touched = sorted(
            path for path in set(listing) | set(before) if listing.get(path) != before.get(path)
        )
        evidence = [
            f'{ref}/{path}' + ('' if path in listing else ' (đã xoá)') for path in touched[:10]
        ]
        detail = f"{len(touched)} tệp trong '{ref}' thay đổi"
        return [_change('folder', ref, key, 'file_changed', obs_id, evidence, detail)]

    def _read_kanban(self, team_id, version, team, ref, now) -> list:
        previous = self.store.last_observation(team_id, 'kanban', ref)
        since = float(previous['observed_at']) if previous else now - 24 * 3600
        failures = self.deps.kanban_failures(team['brain_id'], since) or []
        key = _digest([(item['ref'], item.get('at')) for item in failures])
        obs_id = self.store.add_observation(
            team_id, version, 'kanban', ref, key, True, {'failed': len(failures)}, now
        )
        changes = []
        for item in failures[:20]:
            title = _trim(item.get('title'), 120)
            error = _trim(item.get('error'), 200)
            changes.append(
                _change(
                    'kanban',
                    str(item['ref']),
                    str(item.get('at') or ''),
                    'job_failed',
                    obs_id,
                    [f"kanban:{item['ref']} {item.get('error') or ''}"[:300]],
                    f'việc "{title}" đang lỗi: {error}',
                )
            )
        return changes

    def _read_mcp(self, team_id, version, team, ref, now) -> list:
        status = self.deps.mcp_status(ref) or {}
        if not status.get('known'):
            self._record_missing(team_id, version, 'mcp', ref, f"chưa có kết nối '{ref}'", now)
            return []
        healthy = bool(status.get('ok'))
        key = 'ok' if healthy else 'down:' + _trim(status.get('error'), 80)
        previous = self.store.last_observation(team_id, 'mcp', ref)
        summary = {'label': status.get('label'), 'ok': healthy}
        obs_id = self.store.add_observation(team_id, version, 'mcp', ref, key, True, summary, now)
        if healthy or (previous is not None and previous['version_key'] == key):
            return []
        evidence = [f"mcp:{ref} {status.get('error') or ''}"[:300]]
        detail = f"kết nối {status.get('label') or ref} đang lỗi"
        return [_change('mcp', ref, key, 'connection_down', obs_id, evidence, detail)]

    def _read_test(self, team_id, version, team, ref, now) -> list:
        result = self.deps.run_test(ref, self.deps.brain_root(team)) or {}
        if not result.get('ran'):
            why = _trim(result.get('error') or 'lệnh không chạy được', 300)
            self._record_missing(team_id, version, 'test', ref, why, now)
            return []
        exit_code = int(result.get('exit') or 0)
        key = f"exit:{exit_code}:{_digest(_trim(result.get('output'), 4000))}"
        previous = self.store.last_observation(team_id, 'test', ref)
        obs_id = self.store.add_observation(
            team_id, version, 'test', ref, key, True, {'exit': exit_code}, now
        )
        if exit_code == 0 or (previous is not None and previous['version_key'] == key):
            return []
        evidence = [f'test:{ref} exit {exit_code}', _trim(result.get('output'), 280)]
        detail = f'lệnh kiểm tra `{ref}` trả mã {exit_code}'
        return [_change('test', ref, key, 'test_failing', obs_id, evidence, detail)]

    # ---- deciding and acting ----
    def classify(self, m: dict, kind: str, now: float) -> str:
        autonomy = m.get('autonomy') or {}
        wanted = next(
            (
                decision
                for level, decision in _LEVEL_DECISION
                if kind in (autonomy.get(level) or [])
            ),
            None,
        )
        if wanted is None:
            return 'watch'
        if wanted == 'propose':
            return wanted
        # Opening a job (directly or behind approval) is limited by the daily budget and the stop rule.
        per_day = (m.get('budget') or {}).get('jobs_per_day', DEFAULT_BUDGET['jobs_per_day'])
        if self.store.jobs_opened_since(m['team_id'], self._midnight(now)) >= int(per_day):
            return 'propose'
        ceiling = (m.get('stop') or {}).get('max_open_jobs')
        if ceiling is not None and self._live_job_count(m['team_id']) >= int(ceiling):
            return 'propose'
        return wanted

    def _live_job_count(self, team_id: str) -> int:
        """Jobs the mandate opened that are still alive (not finished, cancelled or rejected)."""
        live = 0
        for opp in self.store.opportunities(team_id, ('enqueued', 'asked'), limit=200):
            task = self.runner.tasks.get_task(opp['task_id']) if opp.get('task_id') else None
            if not task or task['status'] in ('done', 'cancelled'):
                continue
            if task.get('block_kind') != 'rejected':
                live += 1
        return live

    def _handle_change(self, team: dict, m: dict, ev: dict, now: float) -> Optional[dict]:
        with team_lock(team['team_id']):
            # Paused, revoked or edited while the sources were being read: do nothing in its name.
            if self._current(m) is None:
                return None
            return self._turn_into_opportunity(team, m, ev, now)

    def _turn_into_opportunity(self, team: dict, m: dict, ev: dict, now: float) -> Optional[dict]:
        kind = ev['kind']
        opp = self.store.add_opportunity(
            team_id=team['team_id'],
            version=int(m['version']),
            source=ev['source'],
            ref=ev['ref'],
            version_key=ev['version_key'],
            kind=kind,
            reason=f"{KIND_LABEL[kind]}: {ev['detail']}. Gắn với mục tiêu: {m['outcome'][:200]}",
            benefit=KIND_BENEFIT[kind],
            evidence=ev['evidence'],
            observation_id=ev['obs'],
            at=now,
            expire_h=self.expire_h,
            cooldown_min=self.cooldown_min,
        )
        if opp == 'cooldown':
            # Keep the previous reading as the baseline so this change comes back after the cooldown.
            self.store.suppress_observation(ev['obs'])
            return None
        if not isinstance(opp, dict):
            return None
        opp_id = opp['opp_id']
        decision = self.classify(m, kind, now)
        self.store.update_opportunity(opp_id, decision=decision)
        if decision == 'watch':
            self.store.update_opportunity(opp_id, status='watched')
        elif decision in ('enqueue', 'ask'):
            self._open_job(
                team, m, self.store.opportunity(opp_id), by='mandate', ask=decision == 'ask'
            )
        elif decision == 'propose':
            self._post_proposal(team, self.store.opportunity(opp_id))
        return {'opp_id': opp_id, 'decision': decision, 'kind': kind, 'ref': ev['ref']}

    @staticmethod
    def _job_brief(m: dict, opp: dict) -> str:
        """What the job is told: why, what for, the limits, the evidence, and the trace back to the mandate."""
        evidence = '\n'.join(f'- {item}' for item in opp['evidence']) or '- (không có)'
        trace = (
            f"Dấu vết: mục tiêu v{m['version']} -> quan sát #{opp['observation_id']} -> cơ hội "
            f"{opp['opp_id']} ({opp['source']}:{opp['ref']} @ {opp['version_key']})."
        )
        return '\n'.join(
            [
                opp['reason'],
                '',
                f"Lợi ích dự kiến: {opp['benefit']}.",
                f"Phạm vi được giao: {m['scope'] or '(theo mục tiêu)'}",
                'Bằng chứng:',
                evidence,
                '',
                trace,
            ]
        )

    def _open_job(self, team: dict, m: dict, opp: dict, *, by: str, ask: bool) -> Optional[str]:
        title = f"[Mục tiêu] {KIND_LABEL[opp['kind']].capitalize()}: {opp['ref']}"[:160]
        # The host creates the job and, for the approve level, blocks it in the same step under the runner's pool lock:
        # the dispatcher can never grab it before the owner decides, and a crash before the approval card exists
        # cannot leave a runnable job behind.
        task_id, created = self.deps.open_job(
            team,
            title,
            self._job_brief(m, opp),
            f"mandate:{opp['opp_id']}",
            blocked_kind='waiting_user' if ask else '',
        )
        if not created:
            # The job already existed: just link it.
            self.store.update_opportunity(
                opp['opp_id'], status='enqueued', task_id=task_id, decided_by=by
            )
            return task_id
        approval_id = None
        if ask:
            try:
                approval_id = self.runner.mandate_job_needs_approval(team, task_id, title, opp, m)
            except Exception:
                self.runner.cancel_job(task_id, 'không tạo được thẻ duyệt cho việc của mục tiêu')
                raise
        self.store.update_opportunity(
            opp['opp_id'],
            status='asked' if ask else 'enqueued',
            task_id=task_id,
            approval_id=approval_id,
            decided_by=by,
        )
        note = f'Mục tiêu phòng ban mở việc "{title}"'
        if ask:
            note += ' (chờ bạn duyệt)'
        note += f". Lý do: {opp['reason'][:240]}"
        self.runner._system(team, note, 'mandate_job')
        self.runner._state(team['team_id'])
        return task_id

    def _post_proposal(self, team: dict, opp: dict) -> None:
        message_id = self.runner._post(
            team,
            f"Cơ hội theo mục tiêu: {opp['reason'][:300]}",
            author_kind='system',
            meta={'kind': 'mandate_opportunity', 'opportunity': view(opp)},
        )
        self.store.update_opportunity(opp['opp_id'], status='proposed', message_id=message_id)

    def _redraw_card(self, team_id: str, opp_id: str) -> None:
        """Push the opportunity's new state into its chat card, if it has one."""
        opp = self.store.opportunity(opp_id)
        team = self.runner.teams.get(team_id)
        if not opp or not team or not opp.get('message_id'):
            return
        sessions = self.runner.sessions
        message_id = int(opp['message_id'])
        sessions.update_team_message_meta(
            team['session_id'], message_id, {'opportunity': view(opp)}
        )
        message = sessions.team_message(team['session_id'], message_id)
        if not message:
            return
        self.runner._publish(
            {
                'type': 'team_message',
                'team_id': team_id,
                'message': self.runner.message_view(team, message),
            }
        )

    def decide(self, team_id: str, opp_id: str, decision: str, by: str = 'owner') -> dict:
        """The owner answers a proposal card. `accept` opens the job as the owner's own (it does not use the mandate's
        budget); `reject` closes it for good, at least until the data version changes. Only open cards can be decided."""
        opp = self.store.opportunity(opp_id)
        if not opp or opp['team_id'] != team_id:
            return {'ok': False, 'error': 'not_found'}
        with team_lock(team_id):
            mandate = self.store.get(team_id)
            team = self.runner.teams.get(team_id)
            if decision == 'reject':
                ok = self.store.update_opportunity(
                    opp_id, expect=OPEN_OPP, status='rejected', decided_by=by
                )
            elif decision != 'accept':
                return {'ok': False, 'error': 'bad_decision'}
            else:
                if not mandate or mandate['status'] in ('revoked', 'off'):
                    return {'ok': False, 'error': 'mandate_off'}
                if not team or team.get('status') != 'active':
                    return {'ok': False, 'error': 'team_inactive'}
                ok = self.store.update_opportunity(
                    opp_id, expect=OPEN_OPP, status='accepting', decided_by=by
                )
                if ok:
                    try:
                        self._open_job(
                            team, mandate, self.store.opportunity(opp_id), by=by, ask=False
                        )
                    except Exception:
                        # Never leave it stuck in `accepting`: the card goes back to the owner.
                        self.store.update_opportunity(
                            opp_id, expect=('accepting',), status='proposed', decided_by=''
                        )
                        raise
        self._redraw_card(team_id, opp_id)
        return {
            'ok': ok,
            'error': '' if ok else 'already_decided',
            'opportunity': view(self.store.opportunity(opp_id)),
        }

    def revoke(self, team_id: str, by: str = 'owner') -> dict:
        """Withdraw the mandate: it opens nothing more, its jobs that never started are cancelled, its pending
        opportunities close, and its waiting approval cards close with the cancelled jobs."""
        with team_lock(team_id):
            mandate = self.store.set_status(team_id, 'revoked', by)
            cancelled, closed = [], []
            for opp in self.store.opportunities(team_id, limit=500):
                if opp['status'] in OPEN_OPP + ('accepting',):
                    self.store.update_opportunity(opp['opp_id'], status='dismissed', decided_by=by)
                    closed.append(opp['opp_id'])
                    self._redraw_card(team_id, opp['opp_id'])
                task_id = opp.get('task_id')
                if not task_id:
                    continue
                task = self.runner.tasks.get_task(task_id)
                if not task or task['status'] not in ('team_queued', 'team_blocked'):
                    continue
                if self.runner.cancel_job(task_id, 'mục tiêu phòng ban đã thu hồi') is not None:
                    cancelled.append(task_id)
            return {'ok': True, 'mandate': mandate, 'cancelled': cancelled, 'closed': closed}

    def trace(self, team_id: str, opp_id: str) -> Optional[dict]:
        """Follow one opportunity end to end: mandate version, observation, opportunity, decision, approvals, job,
        steps, and the product acceptance of the job."""
        opp = self.store.opportunity(opp_id)
        if not opp or opp['team_id'] != team_id:
            return None
        by_version = {entry['version']: entry for entry in self.store.versions(team_id)}
        observation = (
            self.store.observation(opp['observation_id']) if opp.get('observation_id') else None
        )
        task_id = opp.get('task_id')
        task = self.runner.tasks.get_task(task_id) if task_id else None
        approvals = self.runner.approvals_view(team_id, task_id) if task_id else []
        steps = self.runner.teams.steps(task_id) if task_id else []
        acceptance = None
        if task_id and getattr(self.runner, 'acceptance', None) is not None:
            # None as well when the owner set no acceptance criteria.
            acceptance = self.runner.acceptance_view(self.runner.teams.get(team_id), task_id)
        job = None
        if task:
            job = {
                field: task.get(field)
                for field in ('id', 'title', 'status', 'block_kind', 'result', 'team_rev')
            }
        return {
            'mandate': by_version.get(opp['mandate_version']),
            'observation': observation,
            'opportunity': view(opp),
            'decision': opp['decision'],
            'approvals': approvals,
            'job': job,
            'steps': [
                {
                    field: step.get(field)
                    for field in ('step_id', 'kind', 'agent_key', 'status', 'note')
                }
                for step in steps
            ],
            'acceptance': acceptance,
        }


def view(opp: Optional[dict]) -> Optional[dict]:
    """The public face of an opportunity (API and chat cards)."""
    if not opp:
        return None
    return {field: opp.get(field) for field in _VIEW_FIELDS}


def sources_view(store: MandateStore, m: Optional[dict]) -> list:
    """Every granted source with how its last reading went: ok, missing (and what), or never read."""
    if not m:
        return []
    rows = []
    for raw in m.get('sources') or []:
        source = parse_source(raw)
        if not source:
            continue
        last = store.last_observation(m['team_id'], source['type'], source['ref'])
        if last is None:
            state, missing = 'never', ''
        elif last['ok']:
            state, missing = 'ok', ''
        else:
            state, missing = 'missing', last.get('summary', {}).get('missing', '')
        rows.append(
            {
                'source': raw,
                'state': state,
                'missing': missing,
                'observed_at': (last or {}).get('observed_at'),
            }
        )
    return rows
