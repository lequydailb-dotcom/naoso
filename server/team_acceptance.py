"""Acceptance checks (nghiệm thu) that decide when a Team job is really finished.

Design note: team-duyet-muc-tieu-nghiem-thu, part 3.

A Team job used to count as `done` the moment a step returned some text, with nobody checking
that the promised product exists, contains what it should, or is still the thing that was
checked. Now the owner can attach acceptance criteria to a job and the runner checks them
against the product itself before the job closes.

Criteria (set by the owner, tied to the job; each check records the job revision it ran on):

    file_exists    {"path"}                                    the file exists inside the brain
    file_contains  {"path", "min_chars", "must_contain": [..]} long enough, has the phrases
    json_keys      {"path", "keys": [..]}                      a JSON object with those keys
    command_ok     {"command"}                                 a check command exits with 0
    owner_confirm  {"path"?}                                   the owner confirms, pinned by sha256

Every check yields pass, fail or unknown plus evidence (path, sha256, size, mtime, detail).
What a model says is never a verdict. The job closes `done` only when every criterion passes
under the owner's policy:

* objective criteria all pass and there is no owner_confirm: done;
* anything fails: a limited fix loop gives the member who produced the result a fix step with
  the failed checks; after `fix_rounds` the job stops as `acceptance_failed`;
* unknown, or owner_confirm present: the job waits for the owner (`acceptance_review`), who
  either confirms (pinning the product hashes) or sends it back with a note.

History is kept per round. The reward signal (pulse) is written once per job and revision, and
only from a passed objective acceptance or the owner's confirmation, never from an agent's
words. If a checked product is edited later, its acceptance shows as stale because the sha256
no longer matches.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Optional
import localefmt
import team_migration

KINDS = ('file_exists', 'file_contains', 'json_keys', 'command_ok', 'owner_confirm')
VERDICTS = ('pass', 'fail', 'unknown')
DEFAULT_FIX_ROUNDS = 2
MAX_CRITERIA = 12
READ_MAX = 2_000_000
# Products larger than this are recorded by size and mtime only: no sha256, so never more
# than "unknown".
HASH_MAX = 200_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_acceptance(
  task_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL,
  criteria_json TEXT NOT NULL,
  fix_rounds INTEGER NOT NULL DEFAULT 2,
  rounds_used INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  revision INTEGER,
  confirmed_by TEXT NOT NULL DEFAULT '',
  confirmed_at REAL,
  confirmed_hashes_json TEXT NOT NULL DEFAULT '{}',
  set_by TEXT NOT NULL DEFAULT 'owner',
  result_msg_id INTEGER,
  message_id INTEGER,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS team_acceptance_checks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  round INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  kind TEXT NOT NULL,
  verdict TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '{}',
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS team_acceptance_checks_task
  ON team_acceptance_checks(task_id, id);
"""

# Columns added after the first release, in the order they were introduced.
_LATER_ACCEPTANCE_COLUMNS = (
    ('contract_version', 'INTEGER NOT NULL DEFAULT 1'),
    ('contract_hash', "TEXT NOT NULL DEFAULT ''"),
    ('origin', "TEXT NOT NULL DEFAULT 'owner'"),
    ('template_id', "TEXT NOT NULL DEFAULT ''"),
    ('template_version', 'INTEGER'),
    ('job_revision', 'INTEGER NOT NULL DEFAULT 1'),
    ('expected_outputs_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('source_refs_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('source_snapshot_hash', "TEXT NOT NULL DEFAULT ''"),
    ('output_manifest_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('output_manifest_hash', "TEXT NOT NULL DEFAULT ''"),
)
_LATER_CHECK_COLUMNS = (
    ('contract_version', 'INTEGER NOT NULL DEFAULT 1'),
    ('output_manifest_hash', "TEXT NOT NULL DEFAULT ''"),
    ('source_snapshot_hash', "TEXT NOT NULL DEFAULT ''"),
)
_LATER_TABLES = """
CREATE TABLE IF NOT EXISTS team_acceptance_versions(
  task_id TEXT NOT NULL,
  contract_version INTEGER NOT NULL,
  snapshot TEXT NOT NULL,
  PRIMARY KEY(task_id, contract_version)
);
CREATE TABLE IF NOT EXISTS team_acceptance_decisions(
  task_id TEXT NOT NULL,
  decision_key TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  result TEXT NOT NULL,
  PRIMARY KEY(task_id, decision_key)
);
CREATE TABLE IF NOT EXISTS team_acceptance_intents(
  task_id TEXT NOT NULL,
  decision_key TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  team_applied INTEGER NOT NULL DEFAULT 0,
  signal_claimed INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  PRIMARY KEY(task_id, decision_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS team_acceptance_one_intent
  ON team_acceptance_intents(task_id) WHERE status='pending';
"""

# JSON-encoded columns of team_acceptance and the empty value each one decodes from.
_JSON_COLUMNS = (
    ('criteria', '[]'),
    ('confirmed_hashes', '{}'),
    ('expected_outputs', '[]'),
    ('source_refs', '[]'),
    ('output_manifest', '[]'),
)
_SETTABLE = frozenset(
    {
        'status',
        'rounds_used',
        'revision',
        'confirmed_by',
        'confirmed_at',
        'confirmed_hashes',
        'result_msg_id',
        'message_id',
        'output_manifest',
        'output_manifest_hash',
        'job_revision',
    }
)
_JSON_SETTABLE = ('confirmed_hashes', 'output_manifest')

_CHECKER_CHANGED = ('Bộ kiểm đã thay đổi', 'Checker changed')
_WAITING_OWNER = 'chờ chủ nhóm xác nhận'


class AcceptanceError(ValueError):
    pass


def _canon(value: Any) -> str:
    """Canonical JSON: the same value always gives the same text (and so the same hash)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _stays_inside(path_text) -> bool:
    """True for a non-empty relative path that cannot climb out, read as Windows and as POSIX."""
    raw = str(path_text or '').strip()
    if not raw or '\x00' in raw:
        return False
    as_windows = PureWindowsPath(raw)
    as_posix = PurePosixPath(raw)
    if as_windows.drive or as_windows.root or as_posix.root:
        return False
    return '..' not in as_windows.parts and '..' not in as_posix.parts


def digest(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode('utf-8')).hexdigest()


def clean_fix_rounds(value):
    try:
        chosen = DEFAULT_FIX_ROUNDS if value in (None, '') else value
        return max(0, min(5, int(chosen)))
    except (TypeError, ValueError, OverflowError):
        raise AcceptanceError(localefmt.chu('Số vòng sửa không hợp lệ', 'Invalid fix round count'))


def clean_outputs(value):
    if not isinstance(value, list) or len(value) > MAX_CRITERIA:
        raise AcceptanceError(
            localefmt.chu('Danh sách sản phẩm không hợp lệ', 'Invalid output list')
        )
    kept_keys = ('target', 'path', 'sha256', 'version', 'required', 'label')
    cleaned = []
    for item in value:
        valid = isinstance(item, dict) and (
            item.get('target') == 'message' or _stays_inside(item.get('path'))
        )
        if not valid:
            raise AcceptanceError(
                localefmt.chu('Đường dẫn sản phẩm không hợp lệ', 'Invalid product path')
            )
        cleaned.append({key: item[key] for key in kept_keys if key in item})
    return cleaned


def _non_blank_texts(values, width: int, limit: int) -> list:
    texts = [str(value)[:width] for value in (values or []) if str(value or '').strip()]
    return texts[:limit]


def _clean_criterion(raw: Any) -> dict:
    if not isinstance(raw, dict) or raw.get('kind') not in KINDS:
        raise AcceptanceError(f'tiêu chí không hợp lệ: {str(raw)[:80]}')
    kind = raw['kind']
    item = {'kind': kind, 'label': str(raw.get('label') or '').strip()[:200]}
    if kind == 'owner_confirm':
        target = raw.get('target') or ('file' if raw.get('path') else 'message')
        if target not in ('file', 'message') or (target == 'file' and not raw.get('path')):
            raise AcceptanceError(
                localefmt.chu('Loại sản phẩm không hợp lệ', 'Invalid confirmation target')
            )
        item['target'] = target
    if kind == 'command_ok':
        if raw.get('checker_sha256'):
            item['checker_sha256'] = str(raw['checker_sha256'])
        if raw.get('requires_isolated_checker'):
            item['requires_isolated_checker'] = True
    reads_file = kind in ('file_exists', 'file_contains', 'json_keys')
    if reads_file or (kind == 'owner_confirm' and raw.get('path')):
        if not _stays_inside(raw.get('path')):
            raise AcceptanceError(
                "đường dẫn sản phẩm phải nằm trong bộ não (tương đối, không '..')"
            )
        item['path'] = str(raw['path']).strip()[:400]
    if kind == 'file_contains':
        try:
            item['min_chars'] = max(0, int(raw.get('min_chars') or 0))
        except (TypeError, ValueError):
            raise AcceptanceError('min_chars phải là số')
        item['must_contain'] = _non_blank_texts(raw.get('must_contain'), 200, 10)
    elif kind == 'json_keys':
        item['keys'] = _non_blank_texts(raw.get('keys'), 100, 20)
        if not item['keys']:
            raise AcceptanceError('json_keys cần danh sách khoá')
    elif kind == 'command_ok':
        item['command'] = str(raw.get('command') or '').strip()[:400]
        if not item['command']:
            raise AcceptanceError('command_ok cần lệnh')
    return item


def clean_criteria(raw: Any) -> list:
    if not isinstance(raw, list) or not raw:
        raise AcceptanceError('cần ít nhất một tiêu chí')
    return [_clean_criterion(entry) for entry in raw[:MAX_CRITERIA]]


def sha256_file(p: Path) -> Optional[str]:
    hasher = hashlib.sha256()
    try:
        with open(p, 'rb') as handle:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                hasher.update(block)
    except OSError:
        return None
    return hasher.hexdigest()


def resolve_in(root: Path, rel: str) -> Optional[Path]:
    """Where `rel` really points (symlinks followed) if that is still inside `root`, else None."""
    if not _stays_inside(rel):
        return None
    try:
        base = Path(root).resolve()
        target = (base / rel).resolve()
        target.relative_to(base)
    except (ValueError, OSError):
        return None
    return target


def _file_evidence(root: Path, rel: str, since: float = 0.0) -> tuple:
    """(evidence, bytes or None). The file is read once and hashed from those same bytes, so the
    evidence describes exactly what was checked. Above HASH_MAX only size and mtime are kept."""
    target = resolve_in(root, rel)
    if target is None:
        return {'path': rel, 'error': 'ngoài bộ não'}, None
    if not target.is_file():
        return {'path': rel, 'exists': False}, None
    try:
        info = target.stat()
    except OSError:
        return {'path': rel, 'error': localefmt.chu('Không đọc được', 'Cannot read product')}, None
    evidence = {'path': rel, 'exists': True, 'size': info.st_size, 'mtime': info.st_mtime}
    if since and info.st_mtime < since:
        evidence['older_than_job'] = True
    if info.st_size > HASH_MAX:
        evidence['too_big'] = True
        return evidence, None
    try:
        content = target.read_bytes()
    except OSError:
        return dict(evidence, error='không đọc được'), None
    evidence['sha256'] = hashlib.sha256(content).hexdigest()
    return evidence, content


def _script_sha(root: Path, command: str) -> dict:
    """Hash of the script a check command runs (`python x.py`, `node y.js`...). Agents can write
    files in the brain, so the evidence must say WHICH checker passed; a swapped checker shows."""
    import shlex

    try:
        words = shlex.split(command)
    except ValueError:
        return {}
    for word in words[1:]:
        script = resolve_in(root, word) if _stays_inside(word) else None
        if script is not None and script.is_file():
            return {'script': word, 'script_sha256': sha256_file(script)}
    return {}


def _check_command(criterion: dict, root: Path, run_command: Optional[Callable]) -> tuple:
    command = criterion['command']
    if criterion.get('requires_isolated_checker'):
        detail = localefmt.chu(
            'Chưa có môi trường kiểm độc lập bảo vệ bộ kiểm và dữ liệu mẫu; cần chủ xem kết quả',
            'An isolated checker and fixture environment is unavailable; owner review is required',
        )
        evidence = dict(_script_sha(root, command), command=command)
        evidence.update(reason='checker_isolation_unavailable', detail=detail)
        return 'unknown', evidence
    if run_command is None:
        return 'unknown', {'command': command, 'detail': 'máy chủ không chạy được lệnh kiểm tra'}
    pinned = criterion.get('checker_sha256')
    script = _script_sha(root, command)

    def checker_changed():
        return 'unknown', dict(script, detail=localefmt.chu(*_CHECKER_CHANGED))

    if pinned and script.get('script_sha256') != pinned:
        return checker_changed()
    outcome = run_command(command, root) or {}
    # The command may have rewritten its own checker while it ran: look again afterwards.
    if pinned and _script_sha(root, command).get('script_sha256') != pinned:
        return checker_changed()
    if not outcome.get('ran'):
        reason = str(outcome.get('error') or 'lệnh không chạy')[:300]
        return 'unknown', dict(script, command=command, detail=reason)
    exit_code = int(outcome.get('exit') or 0)
    tail = str(outcome.get('output') or '')[-600:]
    verdict = 'fail' if exit_code else 'pass'
    return verdict, dict(script, command=command, exit=exit_code, output=tail)


def _check_owner_file(criterion: dict, root: Path, since: float) -> tuple:
    if not criterion.get('path'):
        return 'unknown', {'detail': _WAITING_OWNER}
    evidence, _content = _file_evidence(root, criterion['path'], since)
    if evidence.get('error') or not evidence.get('exists'):
        return 'fail', dict(evidence, detail='chưa có file để xác nhận')
    return 'unknown', dict(evidence, detail=_WAITING_OWNER)


def _check_text(criterion: dict, evidence: dict, text: str) -> tuple:
    body = text.strip()
    lowered = text.lower()
    missing = [
        phrase for phrase in criterion.get('must_contain') or [] if phrase.lower() not in lowered
    ]
    wanted = int(criterion.get('min_chars') or 0)
    reasons = []
    if len(body) < wanted:
        reasons.append(f"chỉ có {len(body)} ký tự, cần {criterion.get('min_chars')}")
    if missing:
        reasons.append('thiếu: ' + ', '.join(missing))
    if reasons:
        return 'fail', dict(evidence, detail='; '.join(reasons))
    return 'pass', dict(evidence, chars=len(body))


def _check_json(criterion: dict, evidence: dict, text: str) -> tuple:
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return 'fail', dict(evidence, detail=f'không phải JSON hợp lệ: {str(exc)[:120]}')
    if not isinstance(parsed, dict):
        return 'fail', dict(evidence, detail='JSON không phải object')
    absent = [key for key in criterion['keys'] if key not in parsed]
    if absent:
        return 'fail', dict(evidence, detail='thiếu khoá: ' + ', '.join(absent))
    return 'pass', evidence


def check_one(
    c: dict, root: Path, run_command: Optional[Callable] = None, since: float = 0.0
) -> tuple:
    """(verdict, evidence) for one criterion against the product as it is right now.

    `since` is when the job started: a product file untouched since then did not come from this
    job, so it can only be "unknown" and the owner decides."""
    kind = c['kind']
    if kind == 'command_ok':
        return _check_command(c, root, run_command)
    if kind == 'owner_confirm':
        return _check_owner_file(c, root, since)
    evidence, content = _file_evidence(root, c['path'], since)
    if evidence.get('error'):
        return 'fail', evidence
    if not evidence.get('exists'):
        return 'fail', dict(evidence, detail='chưa có file')
    if evidence.get('older_than_job'):
        return 'unknown', dict(
            evidence, detail='file có từ trước khi giao việc, không phải sản phẩm của việc này'
        )
    if kind == 'file_exists':
        if evidence.get('too_big'):
            return 'unknown', dict(evidence, detail='file quá lớn để băm')
        return 'pass', evidence
    if content is None or evidence['size'] > READ_MAX:
        return 'unknown', dict(evidence, detail='file quá lớn để đọc kiểm')
    try:
        text = content.decode('utf-8')
    except UnicodeDecodeError:
        return 'unknown', dict(evidence, detail='không đọc được nội dung dạng chữ')
    if kind == 'file_contains':
        return _check_text(c, evidence, text)
    if kind == 'json_keys':
        return _check_json(c, evidence, text)
    return 'unknown', evidence


class AcceptanceStore:
    """SQLite store for criteria, check history and owner decisions of Team jobs."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        team_migration.snapshot_once(
            self.path, 'team_acceptance', 'contract_version', suffix='.pre-acceptance'
        )
        with closing(self._conn()) as db:
            db.executescript(SCHEMA)
            self._add_missing(db, 'team_acceptance', _LATER_ACCEPTANCE_COLUMNS)
            self._add_missing(db, 'team_acceptance_checks', _LATER_CHECK_COLUMNS)
            db.executescript(_LATER_TABLES)

    @staticmethod
    def _add_missing(db, table: str, columns) -> None:
        present = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
        for name, declaration in columns:
            if name not in present:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')

    def _conn(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        return db

    @staticmethod
    def _decode(row) -> Optional[dict]:
        if row is None:
            return None
        record = dict(row)
        for name, empty in _JSON_COLUMNS:
            record[name] = json.loads(record.pop(name + '_json') or empty)
        return record

    @classmethod
    def _fetch(cls, db, task_id: str) -> Optional[dict]:
        row = db.execute('SELECT * FROM team_acceptance WHERE task_id=?', (task_id,)).fetchone()
        return cls._decode(row)

    def get(self, task_id: str) -> Optional[dict]:
        with closing(self._conn()) as db:
            return self._fetch(db, task_id)

    def restore_contract(self, task_id):
        """Bring back the latest saved contract version when the live row is missing."""
        with closing(self._conn()) as db:
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute(
                'SELECT snapshot FROM team_acceptance_versions WHERE task_id=? '
                'ORDER BY contract_version DESC LIMIT 1',
                (task_id,),
            ).fetchone()
            if latest is None:
                return None
            row = json.loads(latest['snapshot'])
            for name, _empty in _JSON_COLUMNS:
                row[name + '_json'] = _canon(row.pop(name))
            names = list(row)
            placeholders = ','.join('?' * len(names))
            db.execute(
                f'INSERT OR IGNORE INTO team_acceptance({",".join(names)}) VALUES({placeholders})',
                tuple(row.values()),
            )
            db.commit()
        return self.get(task_id)

    def put(
        self,
        task_id: str,
        team_id: str,
        criteria: Any,
        fix_rounds: Any = None,
        by: str = 'owner',
        *,
        origin='owner',
        template_id='',
        template_version=None,
        job_revision=1,
        expected_outputs=None,
        source_refs=None,
        only_if_absent=False,
    ) -> dict:
        checked = clean_criteria(criteria)
        rounds = clean_fix_rounds(fix_rounds)
        outputs = clean_outputs(expected_outputs or [])
        sources = clean_outputs(source_refs or [])
        stamp = self.clock()
        with closing(self._conn()) as db:
            db.execute('BEGIN IMMEDIATE')
            previous = self._fetch(db, task_id)
            if previous and only_if_absent:
                return previous
            version = 1
            if previous:
                version = int(previous.get('contract_version') or 0) + 1
                # Keep the contract being replaced, so it can be restored later.
                db.execute(
                    'INSERT OR IGNORE INTO team_acceptance_versions VALUES(?,?,?)',
                    (task_id, previous['contract_version'], _canon(previous)),
                )
            db.execute(
                """
                INSERT INTO team_acceptance(
                  task_id, team_id, criteria_json, fix_rounds, status, set_by, created_at, updated_at)
                VALUES(?, ?, ?, ?, 'pending', ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                  criteria_json=excluded.criteria_json,
                  fix_rounds=excluded.fix_rounds,
                  status='pending',
                  rounds_used=0,
                  revision=NULL,
                  confirmed_by='',
                  confirmed_at=NULL,
                  confirmed_hashes_json='{}',
                  set_by=excluded.set_by,
                  updated_at=excluded.updated_at
                """,
                (task_id, team_id, _canon(checked), rounds, by, stamp, stamp),
            )
            contract = {
                'contract_version': version,
                'contract_hash': digest([checked, outputs, sources, rounds]),
                'origin': origin,
                'template_id': template_id,
                'template_version': template_version,
                'job_revision': job_revision,
                'expected_outputs_json': _canon(outputs),
                'source_refs_json': _canon(sources),
                'source_snapshot_hash': digest(sources),
            }
            assignments = ', '.join(f'{name}=?' for name in contract)
            db.execute(
                f'UPDATE team_acceptance SET {assignments}, '
                "output_manifest_json='[]', output_manifest_hash='', result_msg_id=NULL "
                'WHERE task_id=?',
                (*contract.values(), task_id),
            )
            db.execute(
                'INSERT OR REPLACE INTO team_acceptance_versions VALUES(?,?,?)',
                (task_id, version, _canon(self._fetch(db, task_id))),
            )
            db.commit()
        return self.get(task_id)

    def set_state(self, task_id: str, **fields) -> None:
        if not set(fields) <= _SETTABLE:
            raise AcceptanceError('trường không đổi được')
        updates = {}
        for name, value in fields.items():
            if name in _JSON_SETTABLE:
                updates[name + '_json'] = _canon(value)
            else:
                updates[name] = value
        assignments = ', '.join(f'{column}=?' for column in updates)
        with closing(self._conn()) as db:
            db.execute(
                f'UPDATE team_acceptance SET {assignments}, updated_at=? WHERE task_id=?',
                (*updates.values(), self.clock(), task_id),
            )

    def decision(self, task_id, key, payload_hash):
        """The stored result of an earlier decision with this key, a conflict marker when the
        key was used for a different payload, or None when it is new."""
        with closing(self._conn()) as db:
            row = db.execute(
                'SELECT payload_hash, result FROM team_acceptance_decisions '
                'WHERE task_id=? AND decision_key=?',
                (task_id, key),
            ).fetchone()
        if not row:
            return None
        if row['payload_hash'] != payload_hash:
            return {'ok': False, 'error': 'decision_key_conflict'}
        return json.loads(row['result'])

    def save_decision(self, task_id, key, payload_hash, result):
        with closing(self._conn()) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                'INSERT OR IGNORE INTO team_acceptance_decisions VALUES(?,?,?,?)',
                (task_id, key, payload_hash, _canon(result)),
            )
            db.execute(
                "UPDATE team_acceptance_intents SET status='complete' "
                'WHERE task_id=? AND decision_key=? AND payload_hash=?',
                (task_id, key, payload_hash),
            )
            db.commit()

    def begin_decision(self, task_id, key, payload_hash, body):
        with closing(self._conn()) as db:
            db.execute(
                'INSERT INTO team_acceptance_intents'
                '(task_id, decision_key, payload_hash, body, created_at) VALUES(?,?,?,?,?)',
                (task_id, key, payload_hash, _canon(body), self.clock()),
            )

    def pending_decisions(self, task_id=None):
        query = "SELECT * FROM team_acceptance_intents WHERE status='pending'"
        params: tuple = ()
        if task_id:
            query += ' AND task_id=?'
            params = (task_id,)
        query += ' ORDER BY created_at,task_id'
        with closing(self._conn()) as db:
            rows = db.execute(query, params).fetchall()
        return [dict(row, body=json.loads(row['body'])) for row in rows]

    def claim_decision_signal(self, task_id, key):
        """True for exactly one caller per decision: the one allowed to write the reward signal."""
        with closing(self._conn()) as db:
            claimed = db.execute(
                'UPDATE team_acceptance_intents SET signal_claimed=1 '
                'WHERE task_id=? AND decision_key=? AND signal_claimed=0',
                (task_id, key),
            ).rowcount
        return claimed == 1

    def apply_rejection(self, intent):
        """Queue exactly one repair step before the task database may let the job run again."""
        body = intent['body']
        task_id = intent['task_id']
        key = intent['decision_key']
        with closing(self._conn()) as db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute(
                'SELECT team_applied FROM team_acceptance_intents WHERE task_id=? AND decision_key=?',
                (task_id, key),
            ).fetchone()
            if state['team_applied']:
                return
            repair = body.get('repair')
            if repair:
                self._queue_repair(db, task_id, key, body, repair)
            db.execute(
                "UPDATE team_acceptance SET status='fixing', updated_at=? WHERE task_id=?",
                (self.clock(), task_id),
            )
            db.execute(
                'UPDATE team_acceptance_intents SET team_applied=1 WHERE task_id=? AND decision_key=?',
                (task_id, key),
            )
            db.commit()

    def _queue_repair(self, db, task_id, key, body, repair) -> None:
        if body.get('old_step_id'):
            db.execute(
                "UPDATE team_steps SET status='continued', note='acceptance_rejected', updated_at=? "
                'WHERE step_id=?',
                (self.clock(), body['old_step_id']),
            )
        if body.get('cap_blocked'):
            # The job hit its step cap: record why instead of adding a step.
            blocked = {
                'task_id': task_id,
                'cap': 'task_steps',
                'specs': [repair],
                'continues': None,
                'decision_key': key,
            }
            db.execute(
                'INSERT INTO team_events(team_id, kind, by, before_json, after_json, created_at) '
                'VALUES(?,?,?,?,?,?)',
                (body['team_id'], 'cap_blocked', 'host', 'null', _canon(blocked), self.clock()),
            )
            return
        next_seq = db.execute(
            'SELECT COALESCE(MAX(seq),0)+1 FROM team_steps WHERE task_id=?', (task_id,)
        ).fetchone()[0]
        step = {
            'step_id': body['repair_id'],
            'task_id': task_id,
            'team_id': body['team_id'],
            'seq': next_seq,
            'kind': repair['kind'],
            'agent_key': repair['agent'],
            'job_revision': body['revision'],
            'brief': repair['brief'][:8000],
            'input_refs_json': _canon(repair['inputs']),
            'parent_step': repair.get('parent'),
            'status': 'queued',
            'created_at': self.clock(),
            'updated_at': self.clock(),
        }
        marks = ','.join('?' * len(step))
        db.execute(
            f'INSERT OR IGNORE INTO team_steps({",".join(step)}) VALUES({marks})',
            tuple(step.values()),
        )

    def record(self, task_id: str, revision: int, rnd: int, results: list) -> None:
        stamp = self.clock()
        with closing(self._conn()) as db:
            contract = self.get(task_id) or {}
            manifest_hash = digest(output_manifest(results))
            rows = [
                (
                    task_id,
                    int(revision),
                    int(rnd),
                    position,
                    criterion['kind'],
                    verdict,
                    _canon(evidence),
                    stamp,
                    contract.get('contract_version', 1),
                    manifest_hash,
                    contract.get('source_snapshot_hash', ''),
                )
                for position, (criterion, verdict, evidence) in enumerate(results)
            ]
            for row in rows:
                db.execute(
                    'INSERT INTO team_acceptance_checks(task_id, revision, round, idx, kind, '
                    'verdict, evidence_json, at, contract_version, output_manifest_hash, '
                    'source_snapshot_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    row,
                )

    def history(self, task_id: str) -> list:
        with closing(self._conn()) as db:
            rows = db.execute(
                'SELECT * FROM team_acceptance_checks WHERE task_id=? ORDER BY id', (task_id,)
            ).fetchall()
            return [dict(row, evidence=json.loads(row['evidence_json'])) for row in rows]


def _source_result(root: Path, source: dict) -> tuple:
    """A source the job was given must still be the version it was given."""
    evidence, _content = _file_evidence(root, source['path'])
    criterion = {'kind': 'source_snapshot', 'path': source['path']}
    if evidence.get('sha256') == source['sha256']:
        return criterion, 'pass', evidence
    changed = dict(
        evidence,
        sha256=source['sha256'],
        detail=localefmt.chu('Nguồn đã thay đổi', 'Source snapshot changed'),
    )
    return criterion, 'unknown', changed


def run_checks(
    acc: dict, root: Path, run_command: Optional[Callable] = None, since: float = 0.0, message=None
) -> list:
    results = []
    for criterion in acc['criteria']:
        if criterion['kind'] == 'owner_confirm' and criterion.get('target') == 'message':
            results.append((criterion, 'unknown', message_evidence(message)))
            continue
        results.append((criterion, *check_one(criterion, root, run_command, since)))
    for output in acc.get('expected_outputs') or []:
        if output.get('target') != 'message':
            as_file = dict(output, kind='file_exists')
            results.append((as_file, *check_one(as_file, root, run_command, since)))
            continue
        evidence = message_evidence(message)
        verdict = 'pass' if evidence.get('sha256') else 'unknown'
        results.append(({'kind': 'expected_message'}, verdict, evidence))
    for source in acc.get('source_refs') or []:
        if source.get('path') and source.get('sha256'):
            results.append(_source_result(root, source))
    return results


def message_evidence(message):
    if not message:
        missing = localefmt.chu('Thiếu tin kết quả đã lưu', 'Stored result message is missing')
        return {'target': 'message', 'error': missing}
    content = str(message.get('content') or '')
    return {
        'target': 'message',
        'message_id': message['id'],
        'sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
    }


def output_manifest(results):
    """Everything the verdict rests on (files, the result message, checker scripts), one entry
    each, in a stable order."""
    entries = {}
    for _criterion, _verdict, evidence in results:
        path = evidence.get('path')
        if path:
            entries['file:' + path] = {
                'target': 'file',
                'path': path,
                'sha256': evidence.get('sha256'),
            }
        elif evidence.get('target') == 'message':
            entries['message'] = {
                'target': evidence.get('target'),
                'message_id': evidence.get('message_id'),
                'sha256': evidence.get('sha256'),
            }
        script = evidence.get('script')
        if script:
            entries['checker:' + script] = {
                'target': 'file',
                'path': script,
                'sha256': evidence.get('script_sha256'),
            }
    return [entries[name] for name in sorted(entries)]


def _message_moved(item, message) -> bool:
    now = message_evidence(message)
    if not item.get('sha256'):
        return True
    return now.get('sha256') != item.get('sha256') or now.get('message_id') != item.get(
        'message_id'
    )


def _file_moved(item, root) -> bool:
    if not item.get('sha256'):
        return True
    target = resolve_in(root, item.get('path', ''))
    if target is None or not target.is_file():
        return True
    return sha256_file(target) != item['sha256']


def manifest_changes(manifest, root, message=None):
    changed = []
    for item in manifest or []:
        if item.get('target') == 'message':
            if _message_moved(item, message):
                changed.append('message')
        elif _file_moved(item, root):
            changed.append(item.get('path', ''))
    return changed


def summarize(results: list) -> str:
    """'fail' if any objective check failed, else 'review' if anything is still unknown (or
    waits for the owner), else 'pass'."""
    verdicts = {verdict for _criterion, verdict, _evidence in results}
    for outcome, label in (('fail', 'fail'), ('unknown', 'review')):
        if outcome in verdicts:
            return label
    return 'pass'


def _last_round(history: list) -> int:
    return max((entry['round'] for entry in history), default=0)


def stale(acc: Optional[dict], history: list, root: Path) -> list:
    """Product files whose sha256 changed since the last passing round or the owner's
    confirmation."""
    if not acc or acc.get('status') not in ('passed', 'accepted'):
        return []
    confirmed = acc.get('confirmed_hashes')
    expected = dict(confirmed or {})
    if not confirmed:
        # Nothing confirmed by hand: compare against what the last round checked.
        final_round = _last_round(history)
        for entry in history:
            evidence = entry['evidence']
            if entry['round'] == final_round and evidence.get('path') and evidence.get('sha256'):
                expected[evidence['path']] = evidence['sha256']
    changed = []
    for rel, sha in expected.items():
        target = resolve_in(root, rel)
        if target is None or not target.is_file():
            changed.append(rel)
        elif target.stat().st_size > HASH_MAX or sha256_file(target) != sha:
            changed.append(rel)
    return changed


def view(
    acc: Optional[dict], history: Optional[list] = None, root: Optional[Path] = None
) -> Optional[dict]:
    if not acc:
        return None
    entries = history or []
    final_round = _last_round(entries)
    latest = [
        {
            'idx': entry['idx'],
            'kind': entry['kind'],
            'verdict': entry['verdict'],
            'evidence': entry['evidence'],
        }
        for entry in entries
        if entry['round'] == final_round
    ]
    summary = {
        name: acc[name]
        for name in (
            'task_id',
            'criteria',
            'fix_rounds',
            'rounds_used',
            'status',
            'revision',
            'confirmed_by',
            'confirmed_at',
        )
    }
    summary['message_id'] = acc.get('message_id')
    summary['last'] = latest
    summary['rounds'] = final_round
    summary['stale'] = stale(acc, entries, root) if root is not None else []
    return summary
