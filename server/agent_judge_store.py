"""Storage behind the per-agent judge (T3 part J; design of 2026-10-15 section 7.1, team-chat T3 contract).

Everything lives in its own file, `agent_judge.sqlite3`. It is internal data and deliberately apart from the
Zalo customer reply-policy store (`chatbot_reply_policy_store`). The file is created the first time a host
opens it, and every table uses CREATE TABLE IF NOT EXISTS, so an older build that does not know the file simply
ignores it and a downgrade needs no repair. The restore tool sets this file aside the same way it treats
`team.sqlite3`, which did not exist before the upgrade either.

Tables (section 7.1, plus a few provenance columns; nothing in the design was narrowed):
- `profiles`: one row per agent with its role text, eagerness and where that eagerness came from.
- `decisions`: every speak / wait / silent call, including silences with no message, with the address
  (certain or none), the source event, the ledger reference and any label given later.
- `offsets`: threshold offset per (agent, context), clamped to +-0.25 and fading with a 14 day half-life.
- `cases`: learned examples per (agent, context). A case is only ever read inside its own context.
- `waits`: wait decisions with what releases them; each (agent, root message) is re-judged at most once.
- `changes`: before and after of every policy change (threshold labels, `offset_set`, `eagerness_set`).
- `review_state`: when each agent last reviewed itself (used by part L).
- `chains`: message chains inside a group, used to cap depth and stop A->B->A ping-pong.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, Optional

STORE_NAME = 'agent_judge.sqlite3'
OFFSET_LIMIT = 0.25
OFFSET_HALF_LIFE_S = 14 * 86400.0
EAGERNESS = ('low', 'medium', 'high')
DEFAULT_EAGERNESS = 'medium'
VERDICTS = ('speak', 'wait', 'silent')
KINDS = ('direct', 'message', 'related', 'wait', 'proactive', 'clarify')
LABELS = ('should_speak', 'should_silent')
WAIT_KINDS = ('owner_message', 'speaker_done', 'job_change')
WAIT_STATUSES = ('waiting', 'released', 'expired', 'rejudged', 'cancelled')

# Kinds of decision that may exist only once per (agent, context, source event); a repeat returns the old row.
_ONE_PER_EVENT = ('direct', 'message', 'related')

# The exact DDL. SQLite keeps this text in sqlite_master, so it stays word for word as it always was.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles(
  agent_key TEXT PRIMARY KEY, role_text TEXT NOT NULL DEFAULT '', eagerness TEXT NOT NULL DEFAULT 'medium',
  role_hash TEXT NOT NULL DEFAULT '', eagerness_source TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_key TEXT NOT NULL, context_ref TEXT NOT NULL,
  source_event TEXT NOT NULL, root_ref TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'message',
  verdict TEXT NOT NULL, address TEXT NOT NULL DEFAULT 'none', score REAL, threshold REAL,
  reason TEXT NOT NULL DEFAULT '', silence_code TEXT NOT NULL DEFAULT '', wait_until_json TEXT NOT NULL DEFAULT '{}',
  ask_clarify TEXT NOT NULL DEFAULT '', volunteer INTEGER NOT NULL DEFAULT 0, ledger_ref TEXT NOT NULL DEFAULT '',
  message_ref TEXT NOT NULL DEFAULT '', features_json TEXT NOT NULL DEFAULT '{}', excerpt TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '', label_source TEXT NOT NULL DEFAULT '', label_at REAL,
  label_effect TEXT NOT NULL DEFAULT '', label_delta REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS decisions_agent ON decisions(agent_key, context_ref, id);
CREATE INDEX IF NOT EXISTS decisions_root ON decisions(context_ref, root_ref, kind);
CREATE INDEX IF NOT EXISTS decisions_msg ON decisions(message_ref);
CREATE UNIQUE INDEX IF NOT EXISTS decisions_once ON decisions(agent_key, context_ref, source_event, kind)
  WHERE kind IN ('direct', 'message', 'related');
CREATE TABLE IF NOT EXISTS offsets(
  agent_key TEXT NOT NULL, context_ref TEXT NOT NULL, offset REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
  PRIMARY KEY(agent_key, context_ref));
CREATE TABLE IF NOT EXISTS cases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_key TEXT NOT NULL, context_ref TEXT NOT NULL,
  text_sha TEXT NOT NULL DEFAULT '', features_json TEXT NOT NULL DEFAULT '{}', label TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1, decision_id INTEGER, source TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS cases_ctx ON cases(agent_key, context_ref, id);
CREATE TABLE IF NOT EXISTS waits(
  id INTEGER PRIMARY KEY AUTOINCREMENT, decision_id INTEGER NOT NULL UNIQUE, agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL, root_ref TEXT NOT NULL DEFAULT '', source_event TEXT NOT NULL DEFAULT '',
  until_kinds TEXT NOT NULL DEFAULT '[]', until_ts REAL NOT NULL, job_refs_json TEXT NOT NULL DEFAULT '[]',
  payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'waiting', rejudged INTEGER NOT NULL DEFAULT 0,
  reason_id INTEGER, release_event TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS waits_open ON waits(status, context_ref);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_key TEXT NOT NULL, context_ref TEXT NOT NULL DEFAULT '*',
  kind TEXT NOT NULL, before_json TEXT NOT NULL DEFAULT '{}', after_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT '', source_ref TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS changes_agent ON changes(agent_key, id);
CREATE TABLE IF NOT EXISTS review_state(agent_key TEXT PRIMARY KEY, last_review_at REAL);
CREATE TABLE IF NOT EXISTS chains(
  context_ref TEXT NOT NULL, message_id INTEGER NOT NULL, root_ref TEXT NOT NULL, depth INTEGER NOT NULL,
  author_key TEXT NOT NULL DEFAULT '', via_key TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
  PRIMARY KEY(context_ref, message_id));
"""

_OFFSET_ROW_SQL = 'SELECT offset, updated_at FROM offsets WHERE agent_key=? AND context_ref=?'
_OFFSET_WRITE_SQL = (
    'INSERT INTO offsets(agent_key,context_ref,offset,updated_at) VALUES(?,?,?,?) '
    'ON CONFLICT(agent_key,context_ref) DO UPDATE SET '
    'offset=excluded.offset, updated_at=excluded.updated_at'
)


def _j(v: Any) -> str:
    """JSON for a stored column: None becomes {}, keys sorted, non-ASCII kept readable."""
    payload = {} if v is None else v
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _now(now: Optional[float]) -> float:
    if now is None:
        return time.time()
    return float(now)


def _parsed(text, fallback_text: str, fallback):
    """Decode a JSON column; an empty value reads as `fallback_text`, broken JSON gives `fallback`."""
    try:
        return json.loads(text or fallback_text)
    except ValueError:
        return fallback


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


def decay(value: float, updated_at: float, now: float) -> float:
    """Shrink an offset toward zero with a 14 day half-life measured from its last update.

    A negative age (the clock went backwards) counts as zero.
    """
    elapsed = float(now) - float(updated_at)
    if elapsed < 0.0:
        elapsed = 0.0
    return float(value) * (0.5 ** (elapsed / OFFSET_HALF_LIFE_S))


def clamp_offset(v: float) -> float:
    return min(OFFSET_LIMIT, max(-OFFSET_LIMIT, float(v)))


def _row_offset(row, now: float) -> float:
    return decay(float(row['offset']), float(row['updated_at']), now)


class JudgeStore:
    """Reads and writes `agent_judge.sqlite3`. Every write runs inside `_Tx` (BEGIN IMMEDIATE)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with closing(self._conn()) as conn:
            conn.executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        """A fresh autocommit connection in WAL mode, rows readable by column name."""
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    class _Tx:
        """One write transaction on its own connection: COMMIT on success, ROLLBACK on error."""

        def __init__(self, store: 'JudgeStore'):
            self.c = store._conn()

        def __enter__(self):
            self.c.execute('BEGIN IMMEDIATE')
            return self.c

        def __exit__(self, et, ev, tb):
            ending = 'ROLLBACK' if et else 'COMMIT'
            try:
                self.c.execute(ending)
            finally:
                self.c.close()
            return False

    def _fetch_one(self, sql: str, params):
        with closing(self._conn()) as conn:
            return conn.execute(sql, params).fetchone()

    def _fetch_all(self, sql: str, params) -> list:
        with closing(self._conn()) as conn:
            return conn.execute(sql, params).fetchall()

    # Agent profiles

    def profile(self, agent_key: str) -> dict:
        """The agent's profile, or the defaults when it has none yet (nothing is written)."""
        key = str(agent_key)
        row = self._fetch_one('SELECT * FROM profiles WHERE agent_key=?', (key,))
        if row is not None:
            return dict(row)
        return {
            'agent_key': key,
            'role_text': '',
            'eagerness': DEFAULT_EAGERNESS,
            'role_hash': '',
            'eagerness_source': '',
            'updated_at': None,
        }

    def upsert_profile(
        self,
        agent_key: str,
        *,
        role_text: Optional[str] = None,
        role_hash: Optional[str] = None,
        eagerness: Optional[str] = None,
        source: str = '',
        now: Optional[float] = None,
    ) -> dict:
        """Change only the fields given; the rest keep their stored (or default) values."""
        stamp = _now(now)
        current = self.profile(agent_key)
        new_role = current['role_text'] if role_text is None else str(role_text)[:2000]
        new_hash = current['role_hash'] if role_hash is None else str(role_hash)
        new_eagerness = current['eagerness'] if eagerness is None else str(eagerness)
        if new_eagerness not in EAGERNESS:
            raise ValueError('eagerness không hợp lệ')
        # The source only changes together with the eagerness it explains.
        new_source = current['eagerness_source'] if eagerness is None else str(source or '')
        with self._Tx(self) as conn:
            conn.execute(
                'INSERT INTO profiles(agent_key,role_text,eagerness,role_hash,eagerness_source,updated_at) '
                'VALUES(?,?,?,?,?,?) ON CONFLICT(agent_key) DO UPDATE SET '
                'role_text=excluded.role_text, eagerness=excluded.eagerness, role_hash=excluded.role_hash, '
                'eagerness_source=excluded.eagerness_source, updated_at=excluded.updated_at',
                (str(agent_key), new_role, new_eagerness, new_hash, new_source, stamp),
            )
        return self.profile(agent_key)

    # Decisions

    @staticmethod
    def _decision(r) -> Optional[dict]:
        """A decisions row as a dict, with its JSON columns decoded and `volunteer` as a bool."""
        if r is None:
            return None
        record = dict(r)
        for column in ('wait_until_json', 'features_json'):
            stored = record.pop(column)
            record[column[: -len('_json')]] = _parsed(stored, '{}', {})
        record['volunteer'] = bool(record.get('volunteer'))
        return record

    def add_decision(self, d: dict, now: Optional[float] = None) -> int:
        """Record one decision and return its id.

        `direct`, `message` and `related` decisions exist at most once per (agent, context, source event,
        kind): recording one again returns the existing row, so a replay is harmless.
        """
        if d.get('verdict') not in VERDICTS:
            raise ValueError('verdict không hợp lệ')
        kind = str(d.get('kind') or 'message')
        if kind not in KINDS:
            raise ValueError('loại quyết định không hợp lệ')
        stamp = _now(d.get('created_at') if now is None else now)
        with self._Tx(self) as conn:
            if kind in _ONE_PER_EVENT:
                existing = conn.execute(
                    'SELECT id FROM decisions WHERE agent_key=? AND context_ref=? AND source_event=? AND kind=?',
                    (d['agent_key'], d['context_ref'], d['source_event'], kind),
                ).fetchone()
                if existing is not None:
                    return int(existing['id'])
            columns = (
                ('agent_key', str(d['agent_key'])),
                ('context_ref', str(d['context_ref'])),
                ('source_event', str(d['source_event'])),
                ('root_ref', str(d.get('root_ref') or '')),
                ('kind', kind),
                ('verdict', d['verdict']),
                ('address', str(d.get('address') or 'none')),
                ('score', d.get('score')),
                ('threshold', d.get('threshold')),
                ('reason', str(d.get('reason') or '')[:300]),
                ('silence_code', str(d.get('silence_code') or '')[:40]),
                ('wait_until_json', _j(d.get('wait_until') or {})),
                ('ask_clarify', str(d.get('ask_clarify') or '')[:300]),
                ('volunteer', 1 if d.get('volunteer') else 0),
                ('ledger_ref', str(d.get('ledger_ref') or '')),
                ('message_ref', str(d.get('message_ref') or '')),
                ('features_json', _j(d.get('features') or {})),
                ('excerpt', str(d.get('excerpt') or '')[:240]),
                ('created_at', stamp),
            )
            names = ','.join(name for name, _ in columns)
            inserted = conn.execute(
                f'INSERT INTO decisions({names}) VALUES({_placeholders(len(columns))})',
                tuple(value for _, value in columns),
            )
            return int(inserted.lastrowid)

    def get_decision(self, decision_id: int) -> Optional[dict]:
        row = self._fetch_one('SELECT * FROM decisions WHERE id=?', (int(decision_id),))
        return self._decision(row)

    def decision_by_message(self, message_ref: str) -> Optional[dict]:
        """The newest decision that produced message `message_ref`."""
        row = self._fetch_one(
            'SELECT * FROM decisions WHERE message_ref=? ORDER BY id DESC LIMIT 1',
            (str(message_ref),),
        )
        return self._decision(row)

    def find_decision(
        self, agent_key: str, context_ref: str, source_event: str, kind: str
    ) -> Optional[dict]:
        row = self._fetch_one(
            'SELECT * FROM decisions WHERE agent_key=? AND context_ref=? AND source_event=? AND kind=? '
            'ORDER BY id DESC LIMIT 1',
            (agent_key, context_ref, source_event, kind),
        )
        return self._decision(row)

    def decisions(
        self,
        agent_key: Optional[str] = None,
        context_ref: Optional[str] = None,
        limit: int = 50,
        kinds: Optional[Iterable[str]] = None,
    ) -> list:
        """Newest decisions first, optionally narrowed by agent, context and kinds (1 to 500 rows)."""
        conditions = ['1=1']
        params = []
        if agent_key is not None:
            conditions.append('agent_key=?')
            params.append(str(agent_key))
        if context_ref is not None:
            conditions.append('context_ref=?')
            params.append(str(context_ref))
        if kinds:
            wanted = list(kinds)
            conditions.append(f'kind IN ({_placeholders(len(wanted))})')
            params.extend(wanted)
        params.append(max(1, min(500, int(limit))))
        sql = f'SELECT * FROM decisions WHERE {" AND ".join(conditions)} ORDER BY id DESC LIMIT ?'
        return [self._decision(row) for row in self._fetch_all(sql, params)]

    def root_decisions(self, context_ref: str, root_ref: str, kinds: Iterable[str]) -> list:
        wanted = list(kinds)
        sql = (
            'SELECT * FROM decisions WHERE context_ref=? AND root_ref=? '
            f'AND kind IN ({_placeholders(len(wanted))}) ORDER BY id'
        )
        rows = self._fetch_all(sql, [context_ref, root_ref, *wanted])
        return [self._decision(row) for row in rows]

    def latest_silent(
        self, context_ref: str, agent_key: Optional[str] = None, since: float = 0.0
    ) -> Optional[dict]:
        """The newest unaddressed silent or wait decision in a context since `since`."""
        sql = (
            "SELECT * FROM decisions WHERE context_ref=? AND verdict IN ('silent','wait') "
            "AND address='none' AND created_at>=?"
        )
        params: list = [context_ref, float(since)]
        if agent_key:
            sql += ' AND agent_key=?'
            params.append(agent_key)
        sql += ' ORDER BY id DESC LIMIT 1'
        return self._decision(self._fetch_one(sql, params))

    def set_message(self, decision_id: int, message_ref: str) -> None:
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE decisions SET message_ref=? WHERE id=?',
                (str(message_ref), int(decision_id)),
            )

    def set_outcome(
        self,
        decision_id: int,
        verdict: str,
        silence_code: str = '',
        reason: Optional[str] = None,
        volunteer: Optional[bool] = None,
    ) -> None:
        """Downgrade a decision to what really happened (say a volunteer turn that got blocked).

        The row is updated, never deleted. `reason` and `volunteer` stay as they were when None.
        """
        if verdict not in VERDICTS:
            raise ValueError('verdict không hợp lệ')
        new_reason = None if reason is None else str(reason)[:300]
        if volunteer is None:
            new_volunteer = None
        else:
            new_volunteer = 1 if volunteer else 0
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE decisions SET verdict=?, silence_code=?, reason=COALESCE(?, reason), '
                'volunteer=COALESCE(?, volunteer) WHERE id=?',
                (
                    verdict,
                    str(silence_code or '')[:40],
                    new_reason,
                    new_volunteer,
                    int(decision_id),
                ),
            )

    def merge_features(self, decision_id: int, extra: dict) -> None:
        """Add keys to a decision's `features`, for instance `volunteer_origin` when a volunteer turn is
        downgraded. A missing decision is left alone."""
        with self._Tx(self) as conn:
            row = conn.execute(
                'SELECT features_json FROM decisions WHERE id=?', (int(decision_id),)
            ).fetchone()
            if row is None:
                return
            features = _parsed(row['features_json'], '{}', {})
            features.update(extra or {})
            conn.execute(
                'UPDATE decisions SET features_json=? WHERE id=?', (_j(features), int(decision_id))
            )

    def set_label(
        self, decision_id: int, label: str, source: str, at: float, effect: str, delta: float
    ) -> None:
        values = (
            str(label or ''),
            str(source or ''),
            float(at),
            str(effect or ''),
            float(delta),
            int(decision_id),
        )
        with self._Tx(self) as conn:
            conn.execute(
                'UPDATE decisions SET label=?, label_source=?, label_at=?, label_effect=?, label_delta=? '
                'WHERE id=?',
                values,
            )

    def count_labels_after(self, agent_key: str, since: float) -> int:
        """How many labels on this agent's decisions took effect at or after `since`."""
        row = self._fetch_one(
            "SELECT COUNT(*) FROM decisions WHERE agent_key=? AND label<>'' AND label_at>=? "
            "AND label_effect='applied'",
            (agent_key, float(since)),
        )
        return int(row[0])

    def prune(self, max_age_s: float = 90 * 86400.0, now: Optional[float] = None) -> int:
        """Delete old silent decisions that carry nothing worth keeping.

        A row survives when it has a label, produced a message, or still backs an open wait.
        Returns how many rows went.
        """
        cutoff = _now(now) - float(max_age_s)
        with self._Tx(self) as conn:
            deleted = conn.execute(
                "DELETE FROM decisions WHERE created_at<? AND label='' AND message_ref='' "
                "AND id NOT IN (SELECT decision_id FROM waits WHERE status='waiting')",
                (cutoff,),
            )
            return deleted.rowcount

    # Threshold offsets

    def get_offset(self, agent_key: str, context_ref: str, now: Optional[float] = None) -> float:
        row = self._fetch_one(_OFFSET_ROW_SQL, (str(agent_key), str(context_ref)))
        if row is None:
            return 0.0
        return _row_offset(row, _now(now))

    def adjust_offset(
        self, agent_key: str, context_ref: str, delta: float, now: Optional[float] = None
    ) -> tuple:
        """Add `delta` to the offset after letting it fade, clamp to +-0.25, return (before, after)."""
        stamp = _now(now)
        key = (str(agent_key), str(context_ref))
        with self._Tx(self) as conn:
            row = conn.execute(_OFFSET_ROW_SQL, key).fetchone()
            before = _row_offset(row, stamp) if row else 0.0
            after = clamp_offset(before + float(delta))
            conn.execute(_OFFSET_WRITE_SQL, (*key, after, stamp))
        return before, after

    def set_offset(
        self, agent_key: str, context_ref: str, value: float, now: Optional[float] = None
    ) -> tuple:
        """Overwrite the offset (clamped). Returns (faded value before, value now)."""
        stamp = _now(now)
        before = self.get_offset(agent_key, context_ref, stamp)
        after = clamp_offset(value)
        with self._Tx(self) as conn:
            conn.execute(_OFFSET_WRITE_SQL, (str(agent_key), str(context_ref), after, stamp))
        return before, after

    def offsets(self, agent_key: str, now: Optional[float] = None) -> dict:
        """context_ref -> faded offset, for every context this agent has one in."""
        stamp = _now(now)
        rows = self._fetch_all(
            'SELECT context_ref, offset, updated_at FROM offsets WHERE agent_key=?',
            (str(agent_key),),
        )
        result = {}
        for row in rows:
            result[row['context_ref']] = _row_offset(row, stamp)
        return result

    # Learned cases

    def add_case(
        self,
        agent_key: str,
        context_ref: str,
        *,
        text_sha: str,
        features: dict,
        label: str,
        weight: float,
        decision_id: Optional[int],
        source: str,
        now: Optional[float] = None,
    ) -> int:
        with self._Tx(self) as conn:
            inserted = conn.execute(
                'INSERT INTO cases(agent_key,context_ref,text_sha,features_json,label,weight,decision_id,'
                'source,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    str(agent_key),
                    str(context_ref),
                    str(text_sha),
                    _j(features),
                    str(label),
                    float(weight),
                    decision_id,
                    str(source or ''),
                    _now(now),
                ),
            )
            return int(inserted.lastrowid)

    def delete_cases_by_decision(self, decision_id: int) -> int:
        with self._Tx(self) as conn:
            deleted = conn.execute('DELETE FROM cases WHERE decision_id=?', (int(decision_id),))
            return deleted.rowcount

    def cases(self, agent_key: str, context_ref: str, limit: int = 3) -> list:
        """Cases of exactly this (agent, context), newest first. Other contexts are never read."""
        rows = self._fetch_all(
            'SELECT * FROM cases WHERE agent_key=? AND context_ref=? ORDER BY id DESC LIMIT ?',
            (str(agent_key), str(context_ref), max(1, int(limit))),
        )
        found = []
        for row in rows:
            record = dict(row)
            record['features'] = _parsed(record.pop('features_json'), '{}', {})
            found.append(record)
        return found

    # Waits

    @staticmethod
    def _wait(r) -> Optional[dict]:
        """A waits row as a dict with `until_kinds`, `job_refs` and `payload` decoded."""
        if r is None:
            return None
        record = dict(r)
        # until_kinds is decoded where it stands; the *_json columns move to their short name.
        record['until_kinds'] = _parsed(record.get('until_kinds'), '[]', [])
        for column, empty_text, empty in (('job_refs_json', '[]', []), ('payload_json', '{}', {})):
            decoded = _parsed(record.get(column), empty_text, empty)
            record[column[: -len('_json')]] = decoded
            record.pop(column, None)
        return record

    def add_wait(
        self,
        *,
        decision_id: int,
        agent_key: str,
        context_ref: str,
        root_ref: str,
        source_event: str,
        until_kinds: list,
        until_ts: float,
        job_refs: list,
        payload: dict,
        rejudged: bool = False,
        now: Optional[float] = None,
    ) -> int:
        """Open a wait for a decision and return its id; a decision that already has one gets that id."""
        stamp = _now(now)
        with self._Tx(self) as conn:
            existing = conn.execute(
                'SELECT id FROM waits WHERE decision_id=?', (int(decision_id),)
            ).fetchone()
            if existing is not None:
                return int(existing['id'])
            inserted = conn.execute(
                'INSERT INTO waits(decision_id,agent_key,context_ref,root_ref,source_event,until_kinds,'
                'until_ts,job_refs_json,payload_json,status,rejudged,created_at,updated_at) '
                "VALUES(?,?,?,?,?,?,?,?,?,'waiting',?,?,?)",
                (
                    int(decision_id),
                    agent_key,
                    context_ref,
                    root_ref,
                    source_event,
                    json.dumps(list(until_kinds)),
                    float(until_ts),
                    json.dumps(list(job_refs)),
                    _j(payload),
                    1 if rejudged else 0,
                    stamp,
                    stamp,
                ),
            )
            return int(inserted.lastrowid)

    def get_wait(self, wait_id: int) -> Optional[dict]:
        return self._wait(self._fetch_one('SELECT * FROM waits WHERE id=?', (int(wait_id),)))

    def open_waits(self, context_ref: Optional[str] = None) -> list:
        """Waits still pending, oldest first; '*' or nothing means every context."""
        sql = "SELECT * FROM waits WHERE status='waiting'"
        params = []
        if context_ref and context_ref != '*':
            sql += ' AND context_ref=?'
            params.append(context_ref)
        return [self._wait(row) for row in self._fetch_all(sql + ' ORDER BY id', params)]

    def stale_released(self, before: float) -> list:
        """Waits released before `before` that were never re-judged."""
        rows = self._fetch_all(
            "SELECT * FROM waits WHERE status='released' AND updated_at<? ORDER BY id",
            (float(before),),
        )
        return [self._wait(row) for row in rows]

    def waits_of(self, agent_key: str, context_ref: Optional[str] = None) -> list:
        sql = 'SELECT * FROM waits WHERE agent_key=?'
        params = [agent_key]
        if context_ref:
            sql += ' AND context_ref=?'
            params.append(context_ref)
        return [self._wait(row) for row in self._fetch_all(sql + ' ORDER BY id', params)]

    def move_wait(
        self,
        wait_id: int,
        status: str,
        *,
        frm: str = 'waiting',
        release_event: str = '',
        reason_id: Optional[int] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Compare-and-set a wait's status from `frm`. True only for the one caller that made the move.

        An empty `release_event` and a None `reason_id` keep the stored values.
        """
        if status not in WAIT_STATUSES:
            raise ValueError('trạng thái chờ không hợp lệ')
        with self._Tx(self) as conn:
            moved = conn.execute(
                'UPDATE waits SET status=?, '
                "release_event=CASE WHEN ?='' THEN release_event ELSE ? END, "
                'reason_id=COALESCE(?, reason_id), updated_at=? WHERE id=? AND status=?',
                (status, release_event, release_event, reason_id, _now(now), int(wait_id), frm),
            )
            return moved.rowcount == 1

    def wait_by_reason(self, reason_id: int) -> Optional[dict]:
        row = self._fetch_one(
            'SELECT * FROM waits WHERE reason_id=? ORDER BY id DESC LIMIT 1', (int(reason_id),)
        )
        return self._wait(row)

    # Policy change log

    def add_change(
        self,
        agent_key: str,
        context_ref: str,
        kind: str,
        before: Any,
        after: Any,
        source: str,
        source_ref: str = '',
        now: Optional[float] = None,
    ) -> int:
        record = (
            agent_key,
            context_ref or '*',
            kind,
            _j(before),
            _j(after),
            str(source or ''),
            str(source_ref or ''),
        )
        with self._Tx(self) as conn:
            inserted = conn.execute(
                'INSERT INTO changes(agent_key,context_ref,kind,before_json,after_json,source,source_ref,'
                'created_at) VALUES(?,?,?,?,?,?,?,?)',
                (*record, _now(now)),
            )
            return int(inserted.lastrowid)

    def changes(self, agent_key: str, limit: int = 20) -> list:
        """The agent's newest policy changes, with `before` and `after` decoded."""
        rows = self._fetch_all(
            'SELECT * FROM changes WHERE agent_key=? ORDER BY id DESC LIMIT ?',
            (agent_key, max(1, int(limit))),
        )
        history = []
        for row in rows:
            record = dict(row)
            for column in ('before_json', 'after_json'):
                record[column[: -len('_json')]] = _parsed(record.pop(column), '{}', {})
            history.append(record)
        return history

    # Self-review bookkeeping (part L)

    def last_review_at(self, agent_key: str) -> Optional[float]:
        row = self._fetch_one(
            'SELECT last_review_at FROM review_state WHERE agent_key=?', (agent_key,)
        )
        if not row or row['last_review_at'] is None:
            return None
        return float(row['last_review_at'])

    def set_review_at(self, agent_key: str, at: Optional[float] = None) -> None:
        with self._Tx(self) as conn:
            conn.execute(
                'INSERT INTO review_state(agent_key,last_review_at) VALUES(?,?) '
                'ON CONFLICT(agent_key) DO UPDATE SET last_review_at=excluded.last_review_at',
                (agent_key, _now(at)),
            )

    # Message chains inside a group

    def set_chain(
        self,
        context_ref: str,
        message_id: int,
        root_ref: str,
        depth: int,
        author_key: str = '',
        via_key: str = '',
        now: Optional[float] = None,
    ) -> None:
        """Remember where a group message sits in its chain; the first record of a message wins."""
        link = (context_ref, int(message_id), root_ref, int(depth), author_key, via_key)
        with self._Tx(self) as conn:
            conn.execute(
                'INSERT OR IGNORE INTO chains'
                '(context_ref,message_id,root_ref,depth,author_key,via_key,created_at) '
                'VALUES(?,?,?,?,?,?,?)',
                (*link, _now(now)),
            )

    def chain(self, context_ref: str, message_id: int) -> Optional[dict]:
        row = self._fetch_one(
            'SELECT * FROM chains WHERE context_ref=? AND message_id=?',
            (context_ref, int(message_id)),
        )
        return dict(row) if row else None
