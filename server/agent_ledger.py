"""Shared per-agent call ledger and the lifecycle of per-agent wake reasons (T2).

Design: team-adaptive sections 3.1 to 3.4 and 9.1. The tables live in `resonance.sqlite3`
(created by `resonance_store.GoalStore`); this module only operates on them.

- `CallLedger` books a call (the ceiling check and the insert share ONE BEGIN IMMEDIATE
  transaction), records the engine mark, settles, refunds and reconciles. A partial unique index
  `UNIQUE(reason_ref) WHERE status IN ('reserved','running','ok')` lets one reason own at most one
  call that is running or has succeeded; `refunded`, `interrupted` and `error` rows release it, so
  the reason can be retried with attempt + 1.
- `TeamCeiling` is the `ceiling` dependency of `TeamRunner`. Each team turn books one
  `counted = 1` row with `mirror_ref = team_turn:<id>` right after `team_turns` is booked, BEFORE
  the busy lock and the engine, and every refund or settlement of the team turn is mirrored here.
  It is reconciled at startup and on a timer.
- `WakeReasons` keeps wake reasons per agent and context
  (pending/claimed/served/superseded/failed) with their sources in `agent_wake_sources`. T2 only
  CREATES reasons (the feedback projector); serving them is T3's job. The lifecycle API is
  complete and tested."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, suppress
from typing import Any, Callable, Iterable, Optional

import resonance_store as RS

CALL_STATUSES = ('reserved', 'running', 'ok', 'error', 'refunded', 'interrupted')
LIVE_STATUSES = ('reserved', 'running', 'ok')
OPEN_STATUSES = ('reserved', 'running')
PURPOSES = (
    'reply',
    'step',
    'judge_batch',
    'review',
    'proactive',
    'scan',
    'reaction_review',
    'goal',
    'improve_probe',
    'improve_propose',
    'improve_evaluate',
    'improve_compose',
)
# One call lasts at most 10 minutes (design 3.4 and 9.1). Applies only to rows with mirror_ref ''.
STALE_RESERVED_S = 600.0
# Grace window of reconciliation (design 9.1, changed after the second T1 review): ledger rows and
# team turns younger than this are skipped, so a pass never catches a team turn halfway between
# booking in the team store and booking here.
RECONCILE_GRACE_S = 120.0
REASON_CODES = ('reaction_review', 'related_review', 'proactive_due', 'scan_due', 'wait_unblocked')
REASON_STATUSES = ('pending', 'claimed', 'served', 'superseded', 'failed')
# After three attempts a reason becomes `failed`; it is shown and the owner can press retry.
MAX_ATTEMPTS = 3
# Ledger purpose of a team turn by role. Team turns are obligations (answering a team message,
# a team work step).
TEAM_PURPOSE = {
    'leader_reply': 'reply',
    'member_reply': 'reply',
    'plan': 'step',
    'work': 'step',
    'help': 'step',
    'synthesize': 'step',
    'member_volunteer': 'reply',
}
# T3 part J: a member speaking up unasked (`member_volunteer`) is SPONTANEOUS and may only use up
# to 80% of the shared ceiling.
SPONTANEOUS_ROLES = ('member_volunteer',)

# SQL fragments shared by the statements below.
_OPEN_SQL = "status IN ('reserved','running')"
_LIVE_SQL = "status IN ('reserved','running','ok')"
_NEXT_ATTEMPT_SQL = 'SELECT COALESCE(MAX(attempt),0) FROM agent_calls WHERE reason_ref=?'
_SOURCE_WITH_REASON_SQL = (
    'SELECT s.*, r.status AS reason_status, r.attempt AS reason_attempt, r.code AS code, '
    'r.context_ref AS context_ref, r.agent_key AS agent_key FROM agent_wake_sources s '
    'JOIN agent_wake_reasons r ON r.id = s.reason_id WHERE '
)
_UNUSED_SOURCE_SQL = 'removed_at IS NULL AND consumed_at IS NULL'
_TEAM_PREFIX = 'team_turn:'
# SQLite caps bound parameters per statement, so long IN lists go in slices of this size.
_IN_SLICE = 500


class ReasonBusy(Exception):
    """The reason already has a running or successful call (the partial unique index refuses a
    second one)."""


def _now(now: Optional[float]) -> float:
    if now is None:
        return time.time()
    return float(now)


def _text(value) -> str:
    return str(value or '')


def _insert(conn, table: str, fields: dict):
    columns = ','.join(fields)
    marks = ','.join('?' for _ in fields)
    return conn.execute(f'INSERT INTO {table}({columns}) VALUES({marks})', tuple(fields.values()))


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


def _slices(items: list):
    for start in range(0, len(items), _IN_SLICE):
        yield items[start : start + _IN_SLICE]


def _next_attempt(conn, reason_ref: str) -> int:
    highest = conn.execute(_NEXT_ATTEMPT_SQL, (reason_ref,)).fetchone()[0]
    return int(highest) + 1


def _interrupt_open(conn, call_id, now) -> int:
    return conn.execute(
        f'UPDATE agent_calls SET status=?, settled_at=? WHERE id=? AND {_OPEN_SQL}',
        ('interrupted', now, call_id),
    ).rowcount


class CallLedger:
    """The `agent_calls` ledger in one `GoalStore`'s database. Every write goes through
    `GoalStore._Tx` (BEGIN IMMEDIATE)."""

    def __init__(self, store: 'RS.GoalStore'):
        self.store = store

    def _tx(self):
        return self.store._Tx(self.store)

    def _read(self):
        return closing(self.store._conn())

    # ---- booking, engine mark, settlement, refund ----

    def reserve(
        self,
        *,
        purpose: str,
        reason_ref: str,
        agent_key: str = '',
        brain_id: str = '',
        context_ref: str = '',
        obligation: bool = False,
        counted: bool = True,
        mirror_ref: str = '',
        attempt: Optional[int] = None,
        now: Optional[float] = None,
        c=None,
    ) -> Optional[int]:
        """Book ONE call BEFORE the engine is called. Returns the row id, or None when the shared
        ceiling is full (nothing is written).

        The ceiling check and the insert sit in the SAME BEGIN IMMEDIATE transaction; SQLite runs
        write transactions one at a time, even across processes, so concurrent callers cannot all
        squeeze through the last free slot. With `obligation=False` only floor(ceiling * 0.8) is
        usable. A reason that already has a live call raises `ReasonBusy`. `c` is a transaction
        the caller already holds."""
        if purpose not in PURPOSES:
            raise ValueError(f'purpose không hợp lệ: {purpose}')
        ref = _text(reason_ref).strip()
        if not ref:
            raise ValueError('thiếu reason_ref')
        booking = dict(
            purpose=purpose,
            ref=ref,
            agent_key=agent_key,
            brain_id=brain_id,
            context_ref=context_ref,
            obligation=obligation,
            counted=counted,
            mirror_ref=mirror_ref,
            attempt=attempt,
            now=now,
        )
        if c is not None:
            return self._reserve_in(c, **booking)
        with self._tx() as own:
            return self._reserve_in(own, **booking)

    def _reserve_in(
        self,
        conn,
        *,
        purpose,
        ref,
        agent_key,
        brain_id,
        context_ref,
        obligation,
        counted,
        mirror_ref,
        attempt,
        now,
    ):
        if counted and not RS._under_ceiling(conn, 1, obligation=bool(obligation)):
            return None
        holder = conn.execute(
            f'SELECT 1 FROM agent_calls WHERE reason_ref=? AND {_LIVE_SQL}', (ref,)
        )
        if holder.fetchone():
            raise ReasonBusy(ref)
        if attempt is None:
            attempt = _next_attempt(conn, ref)
        row = dict(
            agent_key=_text(agent_key),
            brain_id=_text(brain_id),
            context_ref=_text(context_ref),
            purpose=purpose,
            reason_ref=ref,
            attempt=int(attempt),
            status='reserved',
            counted=int(bool(counted)),
            obligation=int(bool(obligation)),
            mirror_ref=_text(mirror_ref),
            created_at=_now(now),
        )
        try:
            cursor = _insert(conn, 'agent_calls', row)
        except sqlite3.IntegrityError as clash:
            raise ReasonBusy(ref) from clash
        return int(cursor.lastrowid)

    def mark_engine(
        self, call_id: int, engine: str = '', model: str = '', now: Optional[float] = None
    ) -> bool:
        """Record that the engine is being called; from here on the call always counts and cannot
        be refunded. Only a `reserved` row moves to `running`."""
        with self._tx() as conn:
            return self._mark_engine_in(conn, call_id, engine, model, _now(now))

    @staticmethod
    def _mark_engine_in(conn, call_id, engine, model, now):
        changed = conn.execute(
            'UPDATE agent_calls SET status=?, engine=?, model=?, engine_at=? '
            "WHERE id=? AND status='reserved' AND engine_at IS NULL",
            ('running', _text(engine), _text(model), now, int(call_id)),
        )
        return changed.rowcount == 1

    def settle(
        self,
        call_id: int,
        status: str,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        cost_usd: Optional[float] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Close a call as `ok`, `error` or `interrupted`, all of which count. A row already
        closed or refunded stays as it is."""
        if status not in ('ok', 'error', 'interrupted'):
            raise ValueError('kết cục lượt không hợp lệ')
        with self._tx() as conn:
            return self._settle_in(
                conn, call_id, status, tokens_in, tokens_out, cost_usd, _now(now)
            )

    @staticmethod
    def _settle_in(conn, call_id, status, tokens_in, tokens_out, cost_usd, now):
        changed = conn.execute(
            'UPDATE agent_calls SET status=?, tokens_in=?, tokens_out=?, cost_usd=?, settled_at=? '
            f'WHERE id=? AND {_OPEN_SQL}',
            (status, tokens_in, tokens_out, cost_usd, now, int(call_id)),
        )
        return changed.rowcount == 1

    def refund(self, call_id: int, now: Optional[float] = None) -> bool:
        """Refund a call that SURELY never reached a model (no engine mark yet). A row past the
        mark cannot be refunded and gives False."""
        with self._tx() as conn:
            return self._refund_in(conn, int(call_id), _now(now))

    @staticmethod
    def _refund_in(conn, call_id: int, now: float) -> bool:
        changed = conn.execute(
            'UPDATE agent_calls SET status=?, settled_at=? '
            "WHERE id=? AND status='reserved' AND engine_at IS NULL",
            ('refunded', now, int(call_id)),
        )
        return changed.rowcount == 1

    def get(self, call_id: int) -> Optional[dict]:
        with self._read() as conn:
            found = conn.execute('SELECT * FROM agent_calls WHERE id=?', (int(call_id),)).fetchone()
            return None if found is None else dict(found)

    def rows(self, reason_ref: Optional[str] = None, mirror_ref: Optional[str] = None) -> list:
        filters, params = [], []
        for column, wanted in (('reason_ref', reason_ref), ('mirror_ref', mirror_ref)):
            if wanted is not None:
                filters.append(f' AND {column}=?')
                params.append(str(wanted))
        query = 'SELECT * FROM agent_calls WHERE 1=1' + ''.join(filters) + ' ORDER BY id'
        with self._read() as conn:
            return [dict(found) for found in conn.execute(query, params).fetchall()]

    def used(self) -> int:
        """Calls currently counted against the shared ceiling (the same count every booking path
        uses)."""
        with self._read() as conn:
            return RS._ceiling_used(conn)

    # ---- reconciling calls that mirror no team turn ----

    def reconcile_stale(
        self, now: Optional[float] = None, stale_s: float = STALE_RESERVED_S
    ) -> dict:
        """Rows that mirror nothing (`mirror_ref = ''`: batch judging, review, proactive, scan)
        and stayed open longer than one call (10 minutes) are closed: without an engine mark they
        become `refunded` (surely no model call), with one `interrupted` (still counted).
        Idempotent. `team_turn:*` rows are NEVER aged out, because a team turn may wait on the busy
        lock for up to busy_wait_s and a step may run up to STEP_TIMEOUT_S; `TeamCeiling.reconcile`
        handles them from the real state of `team_turns`."""
        stamp = _now(now)
        tally = {'refunded': 0, 'interrupted': 0}
        with self._tx() as conn:
            stale = conn.execute(
                f'SELECT id, engine_at FROM agent_calls WHERE {_OPEN_SQL} '
                "AND created_at < ? AND mirror_ref = ''",
                (stamp - stale_s,),
            ).fetchall()
            for row in stale:
                if row['engine_at'] is not None:
                    tally['interrupted'] += _interrupt_open(conn, row['id'], stamp)
                else:
                    tally['refunded'] += self._refund_in(conn, row['id'], stamp)
        return tally


class TeamCeiling:
    """The `ceiling` dependency of `TeamRunner` (design 3.1 and 9.1). Everything is keyed by the
    team turn id.

    Order between the two stores: `team_turns` (team store) is booked first, then the shared
    ledger; if the ledger refuses, the caller refunds `team_turns` at once. A ledger failure while
    settling must not break the team turn (the runner swallows it); reconciliation repairs it
    later."""

    def __init__(self, store: 'RS.GoalStore'):
        self.store = store
        self.ledger = CallLedger(store)

    @staticmethod
    def mirror(turn_id: str) -> str:
        return _TEAM_PREFIX + f'{turn_id}'

    def enabled(self) -> bool:
        return RS.call_ceiling() is not None

    def _live(self, conn, turn_id: str):
        return conn.execute(
            'SELECT * FROM agent_calls WHERE mirror_ref=? ORDER BY id DESC LIMIT 1',
            (self.mirror(turn_id),),
        ).fetchone()

    def reserve(self, turn: dict, now: Optional[float] = None) -> bool:
        """Book the mirror row of team turn `turn` ({turn_id, team_id, agent_key, role,
        brain_id?}). False when the shared ceiling is full (nothing written). Team turns are
        obligations and may use the whole ceiling, except a member speaking up unasked (T3 J)."""
        ref = self.mirror(str(turn['turn_id']))
        role = _text(turn.get('role'))
        call_id = self.ledger.reserve(
            purpose=TEAM_PURPOSE.get(role, 'reply'),
            reason_ref=ref,
            agent_key=_text(turn.get('agent_key')),
            brain_id=_text(turn.get('brain_id')),
            context_ref=f'team:{turn.get("team_id") or ""}',
            obligation=role not in SPONTANEOUS_ROLES,
            counted=True,
            mirror_ref=ref,
            now=now,
        )
        return call_id is not None

    def mark(
        self, turn_id: str, engine: str = '', model: str = '', now: Optional[float] = None
    ) -> None:
        """Engine mark of a team turn. When the mirror row was refunded (by reconciliation) or is
        missing, a running `counted = 1` row is BUILT AGAIN; that may overshoot the ceiling for a
        moment, but a call that reached the model must never go unrecorded."""
        stamp = _now(now)
        ref = self.mirror(turn_id)
        with self.ledger._tx() as conn:
            current = self._live(conn, turn_id)
            state = None if current is None else current['status']
            if state == 'reserved':
                conn.execute(
                    'UPDATE agent_calls SET status=?, engine=?, model=?, engine_at=? WHERE id=?',
                    ('running', _text(engine), _text(model), stamp, current['id']),
                )
                return
            if state in ('running', 'ok', 'error', 'interrupted'):
                return
            _insert(
                conn,
                'agent_calls',
                dict(
                    purpose='reply',
                    reason_ref=ref,
                    attempt=_next_attempt(conn, ref),
                    engine=_text(engine),
                    model=_text(model),
                    status='running',
                    counted=1,
                    obligation=1,
                    mirror_ref=ref,
                    engine_at=stamp,
                    created_at=stamp,
                ),
            )

    def settle(
        self,
        turn_id: str,
        status: str,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        cost_usd: Optional[float] = None,
        now: Optional[float] = None,
    ) -> None:
        stamp = _now(now)
        ref = self.mirror(turn_id)
        with self.ledger._tx() as conn:
            current = self._live(conn, turn_id)
            if current is not None and current['status'] in OPEN_STATUSES:
                conn.execute(
                    'UPDATE agent_calls SET status=?, tokens_in=?, tokens_out=?, cost_usd=?, '
                    'settled_at=? WHERE id=?',
                    (status, tokens_in, tokens_out, cost_usd, stamp, current['id']),
                )
                return
            if current is not None and current['status'] != 'refunded':
                return
            # The team turn settled after its engine mark while its row is missing (or was
            # refunded by mistake): rebuild it, counted.
            _insert(
                conn,
                'agent_calls',
                dict(
                    purpose='reply',
                    reason_ref=ref,
                    attempt=_next_attempt(conn, ref),
                    status=status,
                    counted=1,
                    obligation=1,
                    mirror_ref=ref,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd,
                    created_at=stamp,
                    settled_at=stamp,
                ),
            )

    def refund(self, turn_id: str, now: Optional[float] = None) -> None:
        """A refunded team turn (before its engine mark) refunds its mirror row too."""
        with self.ledger._tx() as conn:
            current = self._live(conn, turn_id)
            if current is None:
                return
            self.ledger._refund_in(conn, current['id'], _now(now))

    # ---- reconciliation with the team store ----

    def _follow_turn(self, conn, row_id, turn, stamp, tally) -> None:
        """Bring one open mirror row in line with the state of its team turn."""
        current = conn.execute(
            'SELECT status, engine_at FROM agent_calls WHERE id=?', (row_id,)
        ).fetchone()
        if current is None or current['status'] not in OPEN_STATUSES:
            return
        turn_state = None if turn is None else turn.get('status')
        if turn is None or turn_state == 'refunded':
            if current['engine_at'] is None:
                tally['refunded'] += self.ledger._refund_in(conn, row_id, stamp)
            else:
                tally['settled'] += conn.execute(
                    'UPDATE agent_calls SET status=?, settled_at=? WHERE id=?',
                    ('interrupted', stamp, row_id),
                ).rowcount
            return
        if turn_state in ('ok', 'error', 'interrupted'):
            tally['settled'] += conn.execute(
                'UPDATE agent_calls SET status=?, tokens_in=?, tokens_out=?, cost_usd=?, '
                'engine_at=COALESCE(engine_at, ?), settled_at=? WHERE id=?',
                (
                    turn['status'],
                    turn.get('tokens_in'),
                    turn.get('tokens_out'),
                    turn.get('cost_usd'),
                    turn.get('engine_at') or stamp,
                    stamp,
                    row_id,
                ),
            ).rowcount
            return
        if turn.get('engine_at') is not None and current['status'] == 'reserved':
            tally['marked'] += conn.execute(
                'UPDATE agent_calls SET status=?, engine=?, model=?, engine_at=? WHERE id=?',
                (
                    'running',
                    turn.get('engine') or '',
                    turn.get('model') or '',
                    turn['engine_at'],
                    row_id,
                ),
            ).rowcount
        # A team turn still reserved or running (waiting for the busy lock, or working) is left
        # alone, however long it has been.

    def _mirrored_refs(self, refs: list) -> set:
        found = set()
        with closing(self.store._conn()) as conn:
            for chunk in _slices(refs):
                query = (
                    'SELECT DISTINCT mirror_ref FROM agent_calls '
                    f'WHERE mirror_ref IN ({_placeholders(len(chunk))})'
                )
                found.update(row[0] for row in conn.execute(query, chunk).fetchall())
        return found

    def reconcile(
        self,
        teams: Any,
        startup: bool = False,
        now: Optional[float] = None,
        stale_s: float = STALE_RESERVED_S,
        grace_s: float = RECONCILE_GRACE_S,
        batch: int = 2000,
    ) -> dict:
        """Reconcile the two stores (design 9.1 as revised after the second T1 review);
        idempotent. A `team_turn:*` row follows only the state of ITS OWN team turn and is NEVER
        aged out: a team turn can sit `reserved` without an engine mark while it waits for the
        busy lock (busy_wait_s, 1800 seconds by default), and a step can run up to
        STEP_TIMEOUT_S.
        - team turn refunded or gone: the row becomes `refunded` (`interrupted`, still counted,
          when it has an engine mark);
        - team turn settled: the row settles the same way; team turn past its engine mark: the
          row becomes `running`;
        - team turn still `reserved` or `running`: untouched;
        - team turn past its engine mark but WITHOUT a ledger row: a `counted = 1` row is rebuilt
          from its outcome (it may overshoot the ceiling for a while), ONLY for turns created
          after the T2 upgrade mark (`t2_migrated_at`) or still open at the upgrade. History
          settled before the upgrade never counts against the ceiling (owner decision, T2 review
          P1).
        Ledger rows and team turns younger than `grace_s` (120 seconds) are skipped, so a turn
        halfway between its two bookings is never caught. At `startup`, `TeamRunner.recover` has
        already refunded or interrupted every turn of the previous process, so their rows take
        that path. Rows with `mirror_ref = ''` follow the 10-minute rule (`reconcile_stale`)."""
        stamp = _now(now)
        grace = float(grace_s)
        cutoff = stamp - grace
        tally = {'refunded': 0, 'settled': 0, 'marked': 0, 'rebuilt': 0, 'stale': {}}
        with closing(self.store._conn()) as conn:
            open_rows = [
                dict(found)
                for found in conn.execute(
                    f'SELECT * FROM agent_calls WHERE {_OPEN_SQL} '
                    f"AND mirror_ref LIKE '{_TEAM_PREFIX}%' AND created_at <= ?",
                    (cutoff,),
                ).fetchall()
            ]
            state_sql = 'SELECT value FROM ceiling_state WHERE name=?'
            last_scan = conn.execute(state_sql, ('team_scan_at',)).fetchone()
            upgrade = conn.execute(state_sql, ('t2_migrated_at',)).fetchone()
            saved_cursor = conn.execute(
                "SELECT at, turn_id FROM ceiling_cursor WHERE name='team_turns'"
            ).fetchone()
        # The T2 upgrade mark, written by GoalStore when it created the tables. A store without it
        # (should not exist) uses now, so no history is counted.
        migrated = stamp if upgrade is None else float(upgrade['value'])
        floor = migrated - grace
        # Durable cursor (created_at, turn_id): the first pass starts at the upgrade mark, later
        # passes continue exactly where the previous one stopped.
        if saved_cursor is None:
            cursor_at, cursor_id = floor, ''
        else:
            cursor_at, cursor_id = float(saved_cursor['at']), str(saved_cursor['turn_id'])
        scanned_at = migrated if last_scan is None else float(last_scan['value'])
        settled_since = scanned_at - 2 * grace - 60.0

        for row in open_rows:
            turn = teams.turn(row['mirror_ref'][len(_TEAM_PREFIX) :])
            with self.ledger._tx() as conn:
                self._follow_turn(conn, row['id'], turn, stamp, tally)

        # Team turns that lack a ledger row (T2 review P1, owner decision): history from before
        # the T2 upgrade is NEVER counted. Only turns created after `t2_migrated_at` (less the
        # grace) and turns still open at the upgrade (settled or running after the mark) are
        # considered. The scan window resumes from the previous pass instead of rereading the
        # table, and has a row cap per pass.
        window, special = teams.turns_for_reconcile(
            cursor_at, cursor_id, cutoff, floor, settled_since, limit=batch
        )
        in_window = {entry['turn_id'] for entry in window}
        candidates = window + [entry for entry in special if entry['turn_id'] not in in_window]
        mirrored = self._mirrored_refs([self.mirror(entry['turn_id']) for entry in candidates])
        for turn in candidates:
            if self._rebuild_missing(turn, mirrored, cutoff, migrated - grace, stamp):
                tally['rebuilt'] += 1

        # Move the cursor to the window's last row; a full window means the next pass continues.
        tally['truncated'] = len(window) >= int(batch)
        with self.ledger._tx() as conn:
            if window:
                newest = window[-1]
                conn.execute(
                    'INSERT INTO ceiling_cursor(name, at, turn_id) VALUES(?, ?, ?) '
                    'ON CONFLICT(name) DO UPDATE SET at=excluded.at, turn_id=excluded.turn_id',
                    ('team_turns', float(newest.get('created_at') or 0), str(newest['turn_id'])),
                )
            conn.execute(
                'INSERT INTO ceiling_state(name, value) VALUES(?, ?) '
                'ON CONFLICT(name) DO UPDATE SET value=excluded.value',
                ('team_scan_at', stamp),
            )
        tally['stale'] = self.ledger.reconcile_stale(now=stamp, stale_s=stale_s)
        return tally

    def _rebuild_missing(self, turn, mirrored, cutoff, history_line, stamp) -> bool:
        """Write the missing ledger row of one team turn when the rules allow; True if written."""
        ref = self.mirror(turn['turn_id'])
        created = float(turn.get('created_at') or 0)
        if ref in mirrored or turn.get('engine_at') is None or created > cutoff:
            return False
        settled_at = turn.get('settled_at')
        open_at_upgrade = turn.get('status') in ('reserved', 'running') or (
            settled_at is not None and float(settled_at) >= history_line
        )
        if created < history_line and not open_at_upgrade:
            # Settled before the upgrade: history, never counted.
            return False
        status = turn['status']
        if status not in ('running', 'ok', 'error', 'interrupted'):
            status = 'running'
        with self.ledger._tx() as conn:
            if conn.execute('SELECT 1 FROM agent_calls WHERE mirror_ref=?', (ref,)).fetchone():
                return False
            _insert(
                conn,
                'agent_calls',
                dict(
                    agent_key=turn.get('agent_key') or '',
                    context_ref=f'team:{turn.get("team_id") or ""}',
                    purpose=TEAM_PURPOSE.get(turn.get('role') or '', 'reply'),
                    reason_ref=ref,
                    attempt=1,
                    engine=turn.get('engine') or '',
                    model=turn.get('model') or '',
                    status=status,
                    counted=1,
                    obligation=1,
                    mirror_ref=ref,
                    tokens_in=turn.get('tokens_in'),
                    tokens_out=turn.get('tokens_out'),
                    cost_usd=turn.get('cost_usd'),
                    engine_at=turn['engine_at'],
                    created_at=float(turn.get('created_at') or stamp),
                    settled_at=None if status == 'running' else (turn.get('settled_at') or stamp),
                ),
            )
        return True


class WakeReasons:
    """Wake reasons per agent and context (design 3.2). There is one `pending` reason per
    (agent, context, code) and new sources gather into it; a new `pending` reason may exist next
    to one that is `claimed` (a source arriving while its review call runs joins the next waiting
    reason, not the one being served)."""

    def __init__(self, store: 'RS.GoalStore', ledger: Optional[CallLedger] = None):
        self.store = store
        self.ledger = ledger or CallLedger(store)

    def _tx(self):
        return self.store._Tx(self.store)

    @staticmethod
    def _reason(r) -> dict:
        if r is None:
            return None
        return dict(r)

    @staticmethod
    def _pending_in(
        conn, agent_key: str, context_ref: str, code: str, now: float, create: bool = True
    ):
        found = conn.execute(
            'SELECT * FROM agent_wake_reasons WHERE agent_key=? AND context_ref=? AND code=? '
            "AND status='pending'",
            (agent_key, context_ref, code),
        ).fetchone()
        if found is not None or not create:
            return found
        new_id = _insert(
            conn,
            'agent_wake_reasons',
            dict(
                agent_key=agent_key,
                context_ref=context_ref,
                code=code,
                status='pending',
                attempt=0,
                created_at=now,
                updated_at=now,
            ),
        ).lastrowid
        return conn.execute('SELECT * FROM agent_wake_reasons WHERE id=?', (new_id,)).fetchone()

    @staticmethod
    def _touch(conn, reason_id, now) -> None:
        conn.execute('UPDATE agent_wake_reasons SET updated_at=? WHERE id=?', (now, reason_id))

    @staticmethod
    def _supersede(conn, reason_id, now, only_pending: bool = False) -> None:
        guard = " AND status='pending'" if only_pending else ''
        conn.execute(
            f'UPDATE agent_wake_reasons SET status=?, updated_at=? WHERE id=?{guard}',
            ('superseded', now, reason_id),
        )

    def _fetch_reason(self, conn, reason_id):
        return conn.execute(
            'SELECT * FROM agent_wake_reasons WHERE id=?', (int(reason_id),)
        ).fetchone()

    # ---- sources ----

    def add_source(
        self,
        agent_key: str,
        context_ref: str,
        code: str,
        source_ref: str,
        group_ref: str = '',
        now: Optional[float] = None,
    ) -> int:
        """Gather one source into the `pending` reason, creating it when missing. Idempotent per
        `source_ref`: calling again returns the same reason and adds no row, so the projector can
        rerun safely. Returns the reason id."""
        if code not in REASON_CODES:
            raise ValueError(f'loại lý do không hợp lệ: {code}')
        stamp = _now(now)
        with self._tx() as conn:
            known = conn.execute(
                'SELECT reason_id FROM agent_wake_sources WHERE source_ref=?', (str(source_ref),)
            ).fetchone()
            if known is not None:
                return int(known['reason_id'])
            reason = self._pending_in(conn, str(agent_key), str(context_ref), code, stamp)
            _insert(
                conn,
                'agent_wake_sources',
                dict(
                    reason_id=reason['id'],
                    source_ref=str(source_ref),
                    group_ref=_text(group_ref),
                    added_at=stamp,
                ),
            )
            self._touch(conn, reason['id'], stamp)
            return int(reason['id'])

    def _remove_in(self, conn, rows, t: float) -> list:
        touched = []
        for source in rows:
            holder = conn.execute(
                'SELECT status FROM agent_wake_reasons WHERE id=?', (source['reason_id'],)
            ).fetchone()
            # A reason being served (`claimed`) also gets `removed_at` (T2 review P2-1): its call
            # fixed the source list when it claimed, but settle(ok) only carries live sources
            # forward, so a removed source never travels to the next waiting reason.
            removable = (
                holder is not None
                and holder['status'] in ('pending', 'claimed')
                and source['removed_at'] is None
                and source['consumed_at'] is None
            )
            if not removable:
                continue
            conn.execute(
                'UPDATE agent_wake_sources SET removed_at=? WHERE source_ref=?',
                (t, source['source_ref']),
            )
            touched.append(int(source['reason_id']))
        for reason_id in set(touched):
            remaining = conn.execute(
                'SELECT COUNT(*) FROM agent_wake_sources WHERE reason_id=? AND removed_at IS NULL',
                (reason_id,),
            ).fetchone()[0]
            if remaining:
                self._touch(conn, reason_id, t)
            else:
                self._supersede(conn, reason_id, t, only_pending=True)
        return [source['source_ref'] for source in rows if int(source['reason_id']) in touched]

    def remove_source(self, source_ref: str, now: Optional[float] = None) -> bool:
        """A source was withdrawn (reaction removed or changed): set `removed_at` while its
        reason is `pending` or `claimed`; a waiting reason left without sources becomes
        `superseded` (a running one stays, its call settles it). Settled reasons are evidence and
        are left alone. Returns whether anything was removed."""
        stamp = _now(now)
        with self._tx() as conn:
            matching = conn.execute(
                'SELECT * FROM agent_wake_sources WHERE source_ref=?', (str(source_ref),)
            ).fetchall()
            return len(self._remove_in(conn, matching, stamp)) > 0

    def remove_group(
        self, group_ref: str, keep: Iterable[str] = (), now: Optional[float] = None
    ) -> list:
        """Remove every waiting source of the same (message, responder) pair except `keep`.
        Returns the `source_ref`s removed."""
        if not group_ref:
            return []
        kept = set(map(str, keep))
        stamp = _now(now)
        with self._tx() as conn:
            grouped = conn.execute(
                'SELECT * FROM agent_wake_sources WHERE group_ref=?', (str(group_ref),)
            ).fetchall()
            return self._remove_in(conn, [s for s in grouped if s['source_ref'] not in kept], stamp)

    # ---- claiming (compare-and-set) and settling ----

    def _claim_in(self, conn, reason_id, purpose, brain_id, obligation, stamp) -> dict:
        reason = self._fetch_reason(conn, reason_id)
        if reason is None or reason['status'] != 'pending':
            raise _Abort('gone')
        sources = [
            found['source_ref']
            for found in conn.execute(
                'SELECT source_ref FROM agent_wake_sources WHERE reason_id=? AND '
                f'{_UNUSED_SOURCE_SQL} ORDER BY added_at, source_ref',
                (reason['id'],),
            ).fetchall()
        ]
        if not sources:
            raise _Abort('empty')
        attempt = int(reason['attempt']) + 1
        code = reason['code']
        try:
            call_id = self.ledger.reserve(
                purpose=purpose or (code if code in PURPOSES else 'review'),
                reason_ref=f'wr:{reason["id"]}',
                agent_key=reason['agent_key'],
                brain_id=brain_id,
                context_ref=reason['context_ref'],
                obligation=obligation,
                counted=True,
                attempt=attempt,
                now=stamp,
                c=conn,
            )
        except ReasonBusy:
            raise _Abort('conflict')
        if call_id is None:
            raise _Abort('quota')
        swapped = conn.execute(
            'UPDATE agent_wake_reasons SET status=?, attempt=?, ledger_ref=?, updated_at=? '
            "WHERE id=? AND status='pending'",
            ('claimed', attempt, f'call:{call_id}', stamp, reason['id']),
        ).rowcount
        if swapped != 1:
            raise _Abort('gone')
        return {'outcome': 'claimed', 'sources': sources, 'call_id': call_id}

    def claim(
        self,
        reason_id: int,
        *,
        try_busy: Optional[Callable[[], bool]] = None,
        release_busy: Optional[Callable[[], Any]] = None,
        purpose: Optional[str] = None,
        brain_id: str = '',
        obligation: bool = False,
        now: Optional[float] = None,
    ) -> dict:
        """Claim a reason to serve it (design 3.2 and 3.4). The busy lock is TRIED FIRST without
        waiting; when busy nothing is claimed, the reason stays `pending` and `attempt` does not
        grow. Then, in ONE transaction: compare-and-set `pending -> claimed`, `attempt + 1`, freeze
        the list of live sources, and book an `agent_calls` row (`reason_ref = wr:<id>`, ceiling
        checked). With the ceiling full nothing is claimed (the reason is untouched, `attempt`
        included) and the busy lock is released.

        Returns {"outcome": "claimed"|"busy"|"quota"|"gone"|"conflict", "reason", "sources",
        "call_id"}."""
        stamp = _now(now)
        if try_busy is not None and not try_busy():
            return {
                'outcome': 'busy',
                'reason': self.get(reason_id),
                'sources': [],
                'call_id': None,
            }
        claimed = False
        try:
            with self._tx() as conn:
                result = self._claim_in(conn, reason_id, purpose, brain_id, obligation, stamp)
            claimed = True
        except _Abort as stop:
            outcome = stop.outcome
            if outcome == 'empty':
                # No sources left: mark it `superseded` in a SEPARATE transaction (T2 review P3:
                # raising inside the same transaction rolled that update back).
                self._retire_empty(reason_id, stamp)
                outcome = 'gone'
            return {
                'outcome': outcome,
                'reason': self.get(reason_id),
                'sources': [],
                'call_id': None,
            }
        finally:
            # Nothing claimed, whatever the cause (an unexpected store error too, not only
            # _Abort): release the busy lock we took instead of leaking it until it expires.
            if not claimed and release_busy is not None:
                with suppress(Exception):
                    release_busy()
        result['reason'] = self.get(reason_id)
        return result

    def _retire_empty(self, reason_id, stamp) -> None:
        with self._tx() as conn:
            still_fed = conn.execute(
                f'SELECT 1 FROM agent_wake_sources WHERE reason_id=? AND {_UNUSED_SOURCE_SQL}',
                (int(reason_id),),
            ).fetchone()
            if not still_fed:
                self._supersede(conn, int(reason_id), stamp, only_pending=True)

    @staticmethod
    def _close_call(conn, ledger_ref, call_status, tokens_in, tokens_out, cost_usd, stamp) -> str:
        """Settle the ledger row a claimed reason points to; returns the status that applied
        (a refund that is no longer possible turns into `interrupted`)."""
        text = str(ledger_ref)
        if not text.startswith('call:'):
            return call_status
        call_id = int(ledger_ref.split(':', 1)[1])
        if call_status != 'refunded':
            conn.execute(
                'UPDATE agent_calls SET status=?, tokens_in=?, tokens_out=?, cost_usd=?, '
                f'settled_at=? WHERE id=? AND {_OPEN_SQL}',
                (call_status, tokens_in, tokens_out, cost_usd, stamp, call_id),
            )
            return call_status
        if CallLedger._refund_in(conn, call_id, stamp):
            return call_status
        _interrupt_open(conn, call_id, stamp)
        return 'interrupted'

    def _move_sources(self, conn, reason_id, refs, *, also_unconsume: bool = False) -> None:
        extra = ', consumed_at=NULL' if also_unconsume else ''
        conn.executemany(
            f'UPDATE agent_wake_sources SET reason_id=?{extra} WHERE source_ref=?',
            [(reason_id, ref) for ref in refs],
        )

    def settle(
        self,
        reason_id: int,
        call_status: str,
        consumed: Iterable[str] = (),
        *,
        tokens_in=None,
        tokens_out=None,
        cost_usd=None,
        now: Optional[float] = None,
    ) -> dict:
        """Settle the call serving a `claimed` reason.

        - `ok`: the reason is `served`; sources listed in `consumed` get `consumed_at`; sources
          NOT consumed move to a `pending` reason of the same code (created if needed), so the
          next call sees them exactly once.
        - `error`/`interrupted`/`refunded`: if a `pending` reason of the same code already exists
          (created while this one ran) the sources move there, the larger `attempt` is kept and
          this reason becomes `superseded`; otherwise it returns to `pending`, or `failed` after
          MAX_ATTEMPTS tries. The ledger row settles along (`refunded` only before the engine
          mark)."""
        if call_status not in ('ok', 'error', 'interrupted', 'refunded'):
            raise ValueError('kết cục không hợp lệ')
        stamp = _now(now)
        consumed = set(map(str, consumed))
        with self._tx() as conn:
            reason = self._fetch_reason(conn, reason_id)
            if reason is None or reason['status'] != 'claimed':
                return {'status': None if reason is None else reason['status'], 'moved_to': None}
            call_status = self._close_call(
                conn, reason['ledger_ref'], call_status, tokens_in, tokens_out, cost_usd, stamp
            )
            live = [
                found['source_ref']
                for found in conn.execute(
                    f'SELECT source_ref FROM agent_wake_sources WHERE reason_id=? AND {_UNUSED_SOURCE_SQL}',
                    (reason['id'],),
                ).fetchall()
            ]
            key = (reason['agent_key'], reason['context_ref'], reason['code'])
            if call_status == 'ok':
                return self._settle_served(conn, reason, live, consumed, key, stamp)
            waiting = self._pending_in(conn, *key, stamp, create=False)
            if waiting is not None:
                self._move_sources(conn, waiting['id'], live)
                conn.execute(
                    'UPDATE agent_wake_reasons SET attempt=MAX(attempt, ?), updated_at=? WHERE id=?',
                    (int(reason['attempt']), stamp, waiting['id']),
                )
                self._supersede(conn, reason['id'], stamp)
                return {'status': 'superseded', 'moved_to': int(waiting['id'])}
            if not live:
                self._supersede(conn, reason['id'], stamp)
                return {'status': 'superseded', 'moved_to': None}
            # A refunded call (surely no model call) does not count as a failed try.
            attempts = int(reason['attempt'])
            if call_status == 'refunded':
                attempts -= 1
            new_status = 'pending' if attempts < MAX_ATTEMPTS else 'failed'
            conn.execute(
                "UPDATE agent_wake_reasons SET status=?, attempt=?, ledger_ref='', updated_at=? "
                'WHERE id=?',
                (new_status, max(0, attempts), stamp, reason['id']),
            )
            return {'status': new_status, 'moved_to': None}

    def _settle_served(self, conn, reason, live, consumed, key, stamp) -> dict:
        for ref in live:
            if ref in consumed:
                conn.execute(
                    'UPDATE agent_wake_sources SET consumed_at=? WHERE source_ref=?', (stamp, ref)
                )
        leftovers = [ref for ref in live if ref not in consumed]
        moved_to = None
        if leftovers:
            moved_to = int(self._pending_in(conn, *key, stamp)['id'])
            self._move_sources(conn, moved_to, leftovers)
        conn.execute(
            'UPDATE agent_wake_reasons SET status=?, updated_at=? WHERE id=?',
            ('served', stamp, reason['id']),
        )
        return {'status': 'served', 'moved_to': moved_to}

    def requeue(
        self, reason_id: int, source_refs: Iterable[str], now: Optional[float] = None
    ) -> Optional[int]:
        """Return the CONSUMED sources of a `served` reason to a `pending` reason of the same code
        (created if needed) and clear their consumed mark. Used when the call ran but its effect
        was blocked because the quota ran out before judging (T3 review L P2-1: running out must
        not lose feedback). The old reason stays `served`, since the model really was called.
        Returns the waiting reason's id, or None when there is nothing to return."""
        wanted = [str(ref) for ref in source_refs or [] if ref]
        if not wanted:
            return None
        stamp = _now(now)
        with self._tx() as conn:
            reason = self._fetch_reason(conn, reason_id)
            if reason is None or reason['status'] != 'served':
                return None
            returning = [
                found['source_ref']
                for found in conn.execute(
                    'SELECT source_ref FROM agent_wake_sources WHERE reason_id=? AND removed_at IS '
                    'NULL AND consumed_at IS NOT NULL AND source_ref IN '
                    f'({_placeholders(len(wanted))})',
                    [reason['id'], *wanted],
                ).fetchall()
            ]
            if not returning:
                return None
            waiting = self._pending_in(
                conn, reason['agent_key'], reason['context_ref'], reason['code'], stamp
            )
            self._move_sources(conn, waiting['id'], returning, also_unconsume=True)
            self._touch(conn, waiting['id'], stamp)
            return int(waiting['id'])

    def retry_failed(self, reason_id: int, now: Optional[float] = None) -> Optional[int]:
        """The owner pressed retry on a `failed` reason: back to `pending` with attempt 0. If a
        waiting reason of the same code exists, the sources merge into it. Returns the id of the
        waiting reason, or None when the reason is not `failed`."""
        stamp = _now(now)
        with self._tx() as conn:
            reason = self._fetch_reason(conn, reason_id)
            if reason is None or reason['status'] != 'failed':
                return None
            waiting = self._pending_in(
                conn,
                reason['agent_key'],
                reason['context_ref'],
                reason['code'],
                stamp,
                create=False,
            )
            if waiting is None:
                conn.execute(
                    'UPDATE agent_wake_reasons SET status=?, attempt=0, updated_at=? WHERE id=?',
                    ('pending', stamp, reason['id']),
                )
                return int(reason['id'])
            conn.execute(
                'UPDATE agent_wake_sources SET reason_id=? WHERE reason_id=? AND '
                + _UNUSED_SOURCE_SQL,
                (waiting['id'], reason['id']),
            )
            self._supersede(conn, reason['id'], stamp)
            return int(waiting['id'])

    # ---- reading ----

    def get(self, reason_id: int) -> Optional[dict]:
        with closing(self.store._conn()) as conn:
            found = self._fetch_reason(conn, reason_id)
            return None if found is None else dict(found)

    def reasons(
        self,
        agent_key: Optional[str] = None,
        context_ref: Optional[str] = None,
        status: Optional[str] = None,
        code: Optional[str] = None,
    ) -> list:
        wanted = {
            'agent_key': agent_key,
            'context_ref': context_ref,
            'status': status,
            'code': code,
        }
        given = [(column, str(value)) for column, value in wanted.items() if value is not None]
        query = 'SELECT * FROM agent_wake_reasons WHERE 1=1'
        query += ''.join(f' AND {column}=?' for column, _value in given) + ' ORDER BY id'
        with closing(self.store._conn()) as conn:
            fetched = conn.execute(query, [value for _column, value in given]).fetchall()
            return [dict(found) for found in fetched]

    def sources(self, reason_id: int, live_only: bool = False) -> list:
        query = 'SELECT * FROM agent_wake_sources WHERE reason_id=?'
        if live_only:
            query = f'{query} AND {_UNUSED_SOURCE_SQL}'
        with closing(self.store._conn()) as conn:
            fetched = conn.execute(
                query + ' ORDER BY added_at, source_ref', (int(reason_id),)
            ).fetchall()
            return [dict(found) for found in fetched]

    def source(self, source_ref: str) -> Optional[dict]:
        """A source plus the state of the reason holding it ({..., reason_status,
        reason_attempt, code, context_ref})."""
        with closing(self.store._conn()) as conn:
            found = conn.execute(
                _SOURCE_WITH_REASON_SQL + 's.source_ref=?', (str(source_ref),)
            ).fetchone()
            return None if found is None else dict(found)

    def sources_by_ref(self, source_refs: Iterable[str]) -> dict:
        """{source_ref: source plus reason state} for many sources in one read (the projector
        reconciles in batches)."""
        wanted = sorted({str(ref) for ref in source_refs or [] if ref})
        by_ref: dict = {}
        if not wanted:
            return by_ref
        with closing(self.store._conn()) as conn:
            for chunk in _slices(wanted):
                query = _SOURCE_WITH_REASON_SQL + f's.source_ref IN ({_placeholders(len(chunk))})'
                for found in conn.execute(query, chunk).fetchall():
                    by_ref[str(found['source_ref'])] = dict(found)
        return by_ref


class _Abort(Exception):
    """Internal: stops a claim with the given outcome."""

    def __init__(self, outcome: str):
        Exception.__init__(self, outcome)
        self.outcome = outcome


def dumps(v: Any) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False)
