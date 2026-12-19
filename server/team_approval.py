"""Owner approval for Team jobs, enforced as a gate rather than a flag on a chat message.

The problem it fixes: an agent could write "@Chủ nhóm anh duyệt phương án này trước khi em thực
hiện nhé?", the message got flagged `asks_owner`, and the job still finished as `done` because a
plan with no assignment became the job's result. Design notes: team-duyet-muc-tieu-nghiem-thu,
part 1.

Each request is one row of `team_approvals` in team.sqlite3 (new tables only, so an older build
simply ignores them). A row records:

- what it belongs to: the team, the job (`task_id`), the step that asked, the job revision
  (`team_rev`) and the asking agent;
- what is being asked (`title`, `action`, `scope`, `impact`, `evidence`, an optional
  `deadline_at`) and, when the tool gate stopped an action or the agent named one, that action's
  fingerprints (tool plus exact arguments);
- `held_ops`: what the step will do once approved (a plan's assignments). Nothing in it runs
  before the approval.

States: pending, then approved, then consumed; or it ends rejected, changes_requested, expired,
superseded, cancelled or revoked. A job has at most one pending request. Deciding is a
compare-and-set on "still pending, same job revision" with an idempotency key per click: the same
key gets the first answer again (a retry after a dropped connection), a different key after the
decision gets `already_decided` (a second tab). Only the signed-in owner decides, through the HTTP
route; neither a team directive nor chat text can approve. An approved fingerprint is spent inside
the same transaction that lets its tool call through, so restarting or rerunning a step can never
repeat the effect without a fresh approval.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from collections.abc import Callable
from typing import Any

KINDS = ('action', 'plan', 'question')
OPEN = ('pending',)
LIVE = ('pending', 'approved')
STATUSES = OPEN + (
    'approved',
    'consumed',
    'rejected',
    'changes_requested',
    'expired',
    'superseded',
    'cancelled',
    'revoked',
)
DECISIONS = {'approve': 'approved', 'reject': 'rejected', 'changes': 'changes_requested'}
TEXT_MAX = 2000  # characters kept of any free-text field
EVIDENCE_MAX = 10  # evidence lines one card may show
# Most calls one card may carry after sibling steps of a wave joined it: 3 steps of 5 calls.
JOIN_MAX_CALLS = 15
# How often one read approved for the whole job may be reused by the job's other steps.
JOB_WIDE_MAX_REUSES = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_approvals(
  approval_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  step_id TEXT NOT NULL DEFAULT '',
  team_rev INTEGER NOT NULL,
  requested_by TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  impact TEXT NOT NULL DEFAULT '',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  deadline_at REAL,
  fingerprints_json TEXT NOT NULL DEFAULT '[]',
  held_ops_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  decided_by TEXT NOT NULL DEFAULT '',
  decision_note TEXT NOT NULL DEFAULT '',
  decision_key TEXT,
  decided_at REAL,
  consumed_at REAL,
  close_reason TEXT NOT NULL DEFAULT '',
  message_id INTEGER,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS team_approvals_one_pending
  ON team_approvals(task_id) WHERE status='pending';
CREATE UNIQUE INDEX IF NOT EXISTS team_approvals_decision_key
  ON team_approvals(decision_key) WHERE decision_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS team_approvals_team
  ON team_approvals(team_id, status, created_at);
CREATE INDEX IF NOT EXISTS team_approvals_task
  ON team_approvals(task_id, created_at);
CREATE TABLE IF NOT EXISTS team_approval_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  approval_id TEXT NOT NULL,
  at REAL NOT NULL,
  kind TEXT NOT NULL,
  by TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS team_approval_events_ap
  ON team_approval_events(approval_id, id);
"""

_JSON_COLUMNS = (
    ('evidence_json', 'evidence'),
    ('fingerprints_json', 'fingerprints'),
    ('held_ops_json', 'held_ops'),
)
_SELECT_ONE = 'SELECT * FROM team_approvals WHERE approval_id=?'
_SELECT_PENDING_ONE = "SELECT * FROM team_approvals WHERE approval_id=? AND status='pending'"
_SELECT_JOB_READS = (
    'SELECT approval_id, fingerprints_json FROM team_approvals WHERE team_id=? AND task_id=? '
    "AND status IN ('approved', 'consumed') ORDER BY created_at DESC"
)
_SELECT_PENDING_OF_TASK = "SELECT * FROM team_approvals WHERE task_id=? AND status='pending'"


def fingerprint(kind: str, name: str, args: Any) -> str:
    """A stable id for one exact action, the tool plus its arguments. Change one argument and it
    is another action."""
    digest = hashlib.sha256(f'{kind}|{name}|{_canonical(args)}'.encode('utf-8'))
    return digest.hexdigest()[:32]


def _canonical(args: Any) -> str:
    """Arguments as sorted compact JSON, or their plain text when they cannot be encoded."""
    with contextlib.suppress(TypeError, ValueError):
        return json.dumps(
            args, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str
        )
    return str(args)


def _clip(value: Any, limit: int = TEXT_MAX) -> str:
    return str(value or '').strip()[:limit]


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


def _with_calls(rows):
    """Each row together with its decoded list of calls."""
    for row in rows:
        yield row, json.loads(row['fingerprints_json'] or '[]')


def _call_entry(raw: dict) -> dict:
    """One fingerprint as stored on a card: id, readable label and call, not used yet."""
    entry = {
        'fp': str(raw.get('fp')),
        'label': _clip(raw.get('label'), 300),
        'call': _clip(raw.get('call'), 1500),
        'used_at': None,
    }
    if raw.get('job_wide') is True:
        entry['job_wide'] = True
    return entry


# How an agent asks the owner to decide in plain prose. This is only a safety net, never the
# protocol: it is checked on a step's result when no structured request came with it.
_OWNER_TAG = r'@(?:chủ nhóm|chủ team|chu nhom|owner)(?![\w])'
_ADDRESSED_QUESTION = (
    r'(?:anh|chị|chủ nhóm|bạn)\s+(?:có\s+)?'
    r'(?:duyệt|phê duyệt|đồng ý|xác nhận|chốt|quyết định|cho phép)[^.\n?]{0,160}\?'
)
_WAITING_ON_OWNER = (
    r'(?:cần|xin|chờ)\s+(?:anh|chị|chủ nhóm|bạn)\s+'
    r'(?:duyệt|phê duyệt|xác nhận|quyết định|cho phép)'
)
_ENGLISH_ASK = (
    r'\b(?:need\s+your\s+approval|awaiting\s+your\s+approval|should\s+i\s+proceed'
    r'|can\s+you\s+approve|do\s+you\s+approve)\b'
)
ASKS_DECISION_RE: re.Pattern[str] = re.compile(
    '|'.join((_OWNER_TAG, _ADDRESSED_QUESTION, _WAITING_ON_OWNER, _ENGLISH_ASK)), re.IGNORECASE
)

_CODE_SPANS = re.compile(r'```.*?```|`[^`\n]*`', re.S)


def _own_words(reply: str) -> str:
    """What the agent itself wrote: code blocks, inline code and quoted lines removed. A
    deliverable quoting a customer's "Chị có đồng ý không?" is not the agent asking the owner."""
    without_code = _CODE_SPANS.sub(' ', str(reply or ''))
    kept = [line for line in without_code.splitlines() if not line.lstrip().startswith('>')]
    return '\n'.join(kept)


def asks_decision(reply: str) -> bool:
    """True when the agent's own prose (not code or quotes) asks the owner to decide."""
    return bool(ASKS_DECISION_RE.search(_own_words(reply)))


def excerpt(text: str, limit: int = 600) -> str:
    """The piece of a prose request worth showing the owner: the asking sentence and a little of
    what leads up to it."""
    body = str(text or '').strip()
    found = ASKS_DECISION_RE.search(body)
    if found is None:
        return body[:limit]
    # Begin with the line holding the point 200 characters ahead of the ask.
    line_start = body.rfind('\n', 0, max(0, found.start() - 200)) + 1
    return body[line_start : line_start + limit].strip()


def _deadline(raw: Any) -> float | None:
    if raw in (None, ''):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return float(raw)
    return None


def _named_call(call: Any) -> dict | None:
    """One proposed tool call of a directive, or None when it does not name a tool."""
    if not isinstance(call, dict) or not str(call.get('tool') or '').strip():
        return None
    arguments = call.get('args')
    return {
        'tool': _clip(call.get('tool'), 120),
        'args': arguments if isinstance(arguments, dict) else {},
    }


def parse_request(directive: dict) -> dict | None:
    """Check an `ask_approval` directive. None when it gives the owner nothing to decide."""
    op = directive if isinstance(directive, dict) else {}
    title = _clip(op.get('title'), 200)
    action = _clip(op.get('action'))
    if not (title or action):
        return None
    raw_evidence = op.get('evidence') or []
    lines = [raw_evidence] if isinstance(raw_evidence, str) else raw_evidence
    kept_evidence = [_clip(item, 400) for item in lines if str(item or '').strip()]
    proposed = (_named_call(call) for call in (op.get('actions') or [])[:5])
    listed = [call for call in proposed if call is not None]
    return {
        'title': title or action[:200],
        'action': action or title,
        'scope': _clip(op.get('scope'), 600),
        'impact': _clip(op.get('impact'), 600),
        'evidence': kept_evidence[:EVIDENCE_MAX],
        'deadline_at': _deadline(op.get('deadline_at')),
        'actions': listed,
    }


def _require_member(value: str, allowed: tuple, field: str) -> None:
    if value not in allowed:
        raise ValueError(field)


class _Transaction:
    """BEGIN IMMEDIATE on a fresh connection; commit on success, roll back on any exception."""

    def __init__(self, store: 'ApprovalStore') -> None:
        self.connection = store._conn()

    def __enter__(self) -> sqlite3.Connection:
        self.connection.execute('BEGIN IMMEDIATE')
        return self.connection

    def __exit__(self, failure_type, failure, trace) -> None:
        with closing(self.connection):
            self.connection.execute('ROLLBACK' if failure_type else 'COMMIT')


class ApprovalStore:
    """Approval cards of team jobs and their event log, in one SQLite file."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path, self.clock = Path(path), clock
        os.makedirs(self.path.parent, exist_ok=True)
        with closing(self._conn()) as connection:
            connection.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA journal_mode=WAL')
        return connection

    def _write(self) -> _Transaction:
        return _Transaction(self)

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict | None:
        """A stored row as a dict, with its JSON columns unpacked under their short names."""
        record = None if row is None else dict(row)
        if record is not None:
            for column, name in _JSON_COLUMNS:
                record[name] = json.loads(record.pop(column) or '[]')
        return record

    def _fetch(self, connection, approval_id: str) -> dict | None:
        return self._decode(connection.execute(_SELECT_ONE, (approval_id,)).fetchone())

    def _log(self, connection, card_id: str, kind: str, by: str = '', detail=None) -> None:
        connection.execute(
            'INSERT INTO team_approval_events(approval_id, at, kind, by, detail_json) '
            'VALUES(?,?,?,?,?)',
            (card_id, self.clock(), kind, by, _encode(detail or {})),
        )

    # ------------------------------------------------------------------ opening a request

    def create(
        self,
        *,
        team_id: str,
        task_id: str,
        step_id: str,
        team_rev: int,
        requested_by: str,
        kind: str,
        title: str,
        action: str,
        scope: str = '',
        impact: str = '',
        evidence: list | None = None,
        deadline_at: float | None = None,
        fingerprints: list | None = None,
        held_ops: list | None = None,
    ) -> dict:
        """Open a pending request. A job already waiting keeps its one card: a second ask is
        answered with the existing pending request instead of a new one."""
        _require_member(kind, KINDS, 'kind')
        moment = self.clock()
        approval_id = 'ap_' + secrets.token_hex(8)
        calls = [
            _call_entry(item)
            for item in (fingerprints or [])
            if isinstance(item, dict) and item.get('fp')
        ]
        with self._write() as connection:
            waiting = connection.execute(_SELECT_PENDING_OF_TASK, (task_id,)).fetchone()
            if waiting is not None:
                return self._decode(waiting)
            values = (
                approval_id,
                team_id,
                task_id,
                step_id or '',
                int(team_rev),
                requested_by or '',
                kind,
                _clip(title, 200),
                _clip(action),
                _clip(scope, 600),
                _clip(impact, 600),
                _encode(list(evidence or [])[:EVIDENCE_MAX]),
                deadline_at,
                _encode(calls),
                _encode(list(held_ops or [])),
                moment,
                moment,
            )
            connection.execute(
                'INSERT INTO team_approvals(approval_id, team_id, task_id, step_id, team_rev, '
                'requested_by, kind, title, action, scope, impact, evidence_json, deadline_at, '
                'fingerprints_json, held_ops_json, status, created_at, updated_at) '
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                values,
            )
            detail = {'kind': kind, 'team_rev': int(team_rev), 'step_id': step_id}
            self._log(connection, approval_id, 'requested', requested_by, detail)
            return self._fetch(connection, approval_id)

    def join(
        self,
        card_id: str,
        *,
        step_id: str,
        requested_by: str,
        who: str,
        action: str,
        fingerprints: list | None = None,
    ) -> dict | None:
        """Fold another step of the same job into this pending request; a job shows one card at a
        time.

        Before this, a sibling step of the same wave that also needed approval was parked and its
        request lost: the member said it had filed one, yet no card ever showed it. The joined
        step is logged (`joined` event) so approving the card opens it as well. None when the
        request is no longer pending.
        """
        moment = self.clock()
        with self._write() as connection:
            row = connection.execute(_SELECT_PENDING_ONE, (card_id,)).fetchone()
            if row is None:
                return row
            calls = json.loads(row['fingerprints_json'] or '[]')
            present = {call.get('fp') for call in calls}
            offered = (i for i in fingerprints or [] if isinstance(i, dict) and i.get('fp'))
            for item in offered:
                if item['fp'] not in present and len(calls) < JOIN_MAX_CALLS:
                    calls.append(_call_entry(item))
                    present.add(item['fp'])
            asker = _clip(who, 80) or requested_by
            combined = _clip(f"{row['action']}\n\n{asker}: {_clip(action, 800)}")
            kind = 'action' if calls and row['kind'] == 'question' else row['kind']
            connection.execute(
                'UPDATE team_approvals SET fingerprints_json=?, action=?, kind=?, updated_at=? '
                'WHERE approval_id=?',
                (_encode(calls), combined, kind, moment, card_id),
            )
            self._log(connection, card_id, 'joined', requested_by, {'step_id': step_id})
            return self._fetch(connection, card_id)

    def joined_steps(self, card_id: str) -> list:
        """Ids of the steps folded in with `join`, oldest first, each once."""
        steps = []
        for event in self.events(card_id):
            step = (event.get('detail') or {}).get('step_id')
            if event['kind'] == 'joined' and step and step not in steps:
                steps.append(step)
        return steps

    def set_message(self, card_id: str, message_id: int) -> None:
        with self._write() as connection:
            connection.execute(
                'UPDATE team_approvals SET message_id=? WHERE approval_id=?',
                (int(message_id), card_id),
            )

    # ------------------------------------------------------------------ reading

    def get(self, card_id: str) -> dict | None:
        with closing(self._conn()) as connection:
            return self._fetch(connection, card_id)

    def pending_for_task(self, task_id: str) -> dict | None:
        with closing(self._conn()) as connection:
            return self._decode(connection.execute(_SELECT_PENDING_OF_TASK, (task_id,)).fetchone())

    def for_task(self, task_id: str) -> list:
        with closing(self._conn()) as connection:
            rows = connection.execute(
                'SELECT * FROM team_approvals WHERE task_id=? ORDER BY created_at', (task_id,)
            ).fetchall()
        return [self._decode(row) for row in rows]

    def for_team(self, team_id: str, statuses: tuple | None = None, limit: int = 50) -> list:
        sql = 'SELECT * FROM team_approvals WHERE team_id=?'
        params: list = [team_id]
        if statuses:
            sql += f' AND status IN ({_placeholders(len(statuses))})'
            params.extend(statuses)
        sql += ' ORDER BY created_at DESC LIMIT ?'
        params.append(max(1, int(limit)))
        with closing(self._conn()) as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._decode(row) for row in rows]

    def events(self, card_id: str) -> list:
        with closing(self._conn()) as connection:
            rows = connection.execute(
                'SELECT id, approval_id, at, kind, by, detail_json FROM team_approval_events '
                'WHERE approval_id=? ORDER BY id',
                (card_id,),
            ).fetchall()
        return [dict(row, detail=json.loads(row['detail_json'] or '{}')) for row in rows]

    def approved_for_step(self, step_id: str) -> dict | None:
        with closing(self._conn()) as connection:
            row = connection.execute(
                "SELECT * FROM team_approvals WHERE status='approved' AND approval_id IN ("
                "SELECT approval_id FROM team_approval_events WHERE kind='granted_step' AND "
                "json_extract(detail_json,'$.step_id')=?) ORDER BY decided_at DESC LIMIT 1",
                (step_id,),
            ).fetchone()
            return self._decode(row)

    # ------------------------------------------------------------------ deciding

    def _set_closed(self, connection, card_id, status, reason, moment, event_detail) -> None:
        connection.execute(
            'UPDATE team_approvals SET status=?, close_reason=?, updated_at=? WHERE approval_id=?',
            (status, reason, moment, card_id),
        )
        self._log(connection, card_id, status, 'host', event_detail)

    def decide(
        self,
        card_id: str,
        decision: str,
        *,
        by: str,
        note: str = '',
        decision_key: str,
        current_rev: int | None = None,
    ) -> dict:
        """Returns {"ok", "status", "approval", "replay", "error"}. Compare-and-set on pending and
        the job revision; a repeated `decision_key` gets the first answer back."""
        new_status = DECISIONS.get(str(decision or '').strip().lower())
        click_key = str(decision_key or '').strip()[:80]
        if not new_status:
            return {'ok': False, 'error': 'bad_decision'}
        if not click_key:
            return {'ok': False, 'error': 'no_decision_key'}
        moment = self.clock()
        with self._write() as connection:
            earlier = connection.execute(
                'SELECT * FROM team_approvals WHERE decision_key=?', (click_key,)
            ).fetchone()
            if earlier is not None:
                answered = self._decode(earlier)
                same_card = answered['approval_id'] == card_id
                return {
                    'ok': same_card,
                    'replay': True,
                    'status': answered['status'],
                    'approval': answered,
                    'error': '' if same_card else 'key_reused',
                }
            card = self._fetch(connection, card_id)
            if card is None:
                return {'ok': False, 'error': 'not_found'}
            if card['status'] != 'pending':
                return {
                    'ok': False,
                    'error': 'already_decided',
                    'status': card['status'],
                    'approval': card,
                }
            if card['deadline_at'] and moment > float(card['deadline_at']):
                self._set_closed(connection, card_id, 'expired', 'deadline', moment, {})
                return {'ok': False, 'error': 'expired', 'status': 'expired'}
            if current_rev is not None and int(current_rev) != int(card['team_rev']):
                moved = {'reason': 'revision', 'current_rev': int(current_rev)}
                self._set_closed(connection, card_id, 'superseded', 'revision', moment, moved)
                return {'ok': False, 'error': 'stale', 'status': 'superseded'}
            connection.execute(
                'UPDATE team_approvals SET status=?, decided_by=?, decision_note=?, '
                'decision_key=?, decided_at=?, updated_at=? '
                "WHERE approval_id=? AND status='pending'",
                (
                    new_status,
                    str(by or 'owner')[:80],
                    _clip(note),
                    click_key,
                    moment,
                    moment,
                    card_id,
                ),
            )
            self._log(connection, card_id, new_status, by, {'note': _clip(note, 400)})
            decided = self._fetch(connection, card_id)
        return {'ok': True, 'replay': False, 'status': new_status, 'approval': decided}

    def granted_step(self, card_id: str, step_id: str) -> None:
        """Remember which step this approval opened, so only that step's tool gate may use it."""
        with self._write() as connection:
            self._log(connection, card_id, 'granted_step', 'host', {'step_id': step_id})

    # ------------------------------------------------------------------ spending an approval

    def consume_fingerprint(self, step_id: str, fp: str) -> str | None:
        """Let ONE approved action through. The approval granted to this step must list this
        fingerprint unused; it is marked used in the same transaction, before the tool runs.
        Returns the approval id, or None."""
        moment = self.clock()
        with self._write() as connection:
            granted = connection.execute(
                'SELECT a.* FROM team_approvals a '
                'JOIN team_approval_events e ON e.approval_id=a.approval_id '
                "WHERE a.status='approved' AND e.kind='granted_step' "
                "AND json_extract(e.detail_json,'$.step_id')=?",
                (step_id,),
            ).fetchall()
            hit = next(
                (
                    (row, calls, call)
                    for row, calls in _with_calls(granted)
                    for call in calls
                    if call.get('fp') == fp and not call.get('used_at')
                ),
                None,
            )
            if hit is None:
                return None
            row, calls, call = hit
            call['used_at'] = moment
            spent = all(entry.get('used_at') for entry in calls)
            connection.execute(
                'UPDATE team_approvals SET fingerprints_json=?, status=?, consumed_at=?, '
                'updated_at=? WHERE approval_id=?',
                (
                    _encode(calls),
                    'consumed' if spent else 'approved',
                    moment if spent else None,
                    moment,
                    row['approval_id'],
                ),
            )
            self._log(
                connection, row['approval_id'], 'used', 'host', {'fp': fp, 'step_id': step_id}
            )
            return row['approval_id']

    def reuse_job_read(self, team_id: str, task_id: str, fp: str, step_id: str = '') -> str | None:
        """A read the owner approved once for the whole job (the card marked it `job_wide`, see
        team_gate.job_wide_read) stays valid for every step of that job, used or not. Never for
        another job or team, and never from a request that was rejected, revoked, cancelled,
        superseded or expired. Returns the approval id, or None."""
        if not (team_id and task_id and fp):
            return None
        with self._write() as connection:
            usable = connection.execute(_SELECT_JOB_READS, (team_id, task_id)).fetchall()
            holder = next(
                (
                    row['approval_id']
                    for row, calls in _with_calls(usable)
                    if any(c.get('fp') == fp and c.get('job_wide') is True for c in calls)
                ),
                None,
            )
            # Capped, so one approval cannot keep fetching the same address all job long.
            if holder is None or self._reuse_count(connection, holder) >= JOB_WIDE_MAX_REUSES:
                return None
            self._log(connection, holder, 'reused', 'host', {'fp': fp, 'step_id': step_id})
            return holder

    @staticmethod
    def _reuse_count(connection: sqlite3.Connection, card_id: str) -> int:
        return connection.execute(
            "SELECT COUNT(*) FROM team_approval_events WHERE approval_id=? AND kind='reused'",
            (card_id,),
        ).fetchone()[0]

    def consume(self, card_id: str, reason: str = 'step_done') -> bool:
        moment = self.clock()
        with self._write() as connection:
            changed = connection.execute(
                "UPDATE team_approvals SET status='consumed', consumed_at=?, close_reason=?, "
                "updated_at=? WHERE approval_id=? AND status='approved'",
                (moment, reason, moment, card_id),
            ).rowcount
            if changed:
                self._log(connection, card_id, 'consumed', 'host', {'reason': reason})
            return changed == 1

    # ------------------------------------------------------------------ invalidating

    def close_task(
        self, task_id: str, status: str, reason: str, from_statuses: tuple = LIVE
    ) -> list:
        """Close the job's requests that no longer apply (job edited, cancelled, permission
        revoked). Returns the ids it closed."""
        _require_member(status, STATUSES, 'status')
        moment = self.clock()
        why = _clip(reason, 200)
        with self._write() as connection:
            rows = connection.execute(
                'SELECT approval_id FROM team_approvals WHERE task_id=? AND status IN '
                f'({_placeholders(len(from_statuses))})',
                (task_id, *from_statuses),
            ).fetchall()
            closed = [row['approval_id'] for row in rows]
            for approval_id in closed:
                self._set_closed(connection, approval_id, status, why, moment, {'reason': why})
        return closed

    def close_one(
        self, card_id: str, status: str, reason: str, from_statuses: tuple = LIVE
    ) -> bool:
        _require_member(status, STATUSES, 'status')
        moment = self.clock()
        why = _clip(reason, 200)
        with self._write() as connection:
            changed = connection.execute(
                'UPDATE team_approvals SET status=?, close_reason=?, updated_at=? '
                f'WHERE approval_id=? AND status IN ({_placeholders(len(from_statuses))})',
                (status, why, moment, card_id, *from_statuses),
            ).rowcount
            if changed:
                self._log(connection, card_id, status, 'host', {'reason': why})
            return changed == 1

    def expire_due(self) -> list:
        moment = self.clock()
        with self._write() as connection:
            overdue = connection.execute(
                "SELECT * FROM team_approvals WHERE status='pending' "
                'AND deadline_at IS NOT NULL AND deadline_at < ?',
                (moment,),
            ).fetchall()
            expired = []
            for row in overdue:
                connection.execute(
                    "UPDATE team_approvals SET status='expired', close_reason='deadline', "
                    "updated_at=? WHERE approval_id=? AND status='pending'",
                    (moment, row['approval_id']),
                )
                self._log(connection, row['approval_id'], 'expired', 'host', {})
                expired.append(self._decode(row))
            return expired


# Fields the dashboard gets as they are; fingerprints are shown only as labels and a used flag.
_VIEW_FIELDS = (
    'approval_id',
    'team_id',
    'task_id',
    'step_id',
    'team_rev',
    'requested_by',
    'kind',
    'title',
    'action',
    'scope',
    'impact',
    'evidence',
    'deadline_at',
    'status',
    'decided_by',
    'decision_note',
    'decided_at',
    'consumed_at',
    'close_reason',
    'message_id',
    'created_at',
)


def view(card: dict | None) -> dict | None:
    """The dashboard's copy of a request: no raw fingerprints, only their labels and use."""
    if not card:
        return None
    shown = {field: card.get(field) for field in _VIEW_FIELDS}
    shown['actions'] = [
        {
            'label': call.get('label'),
            'call': call.get('call') or '',
            'used': bool(call.get('used_at')),
            'job_wide': call.get('job_wide') is True,
        }
        for call in card.get('fingerprints') or []
    ]
    shown['held_steps'] = len(card.get('held_ops') or [])
    return shown
