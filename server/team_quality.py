"""Team job quality settings: an opt-in policy plus owner templates saved as immutable versions."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import localefmt
import team_acceptance
import team_migration

_TABLES = """
    CREATE TABLE IF NOT EXISTS team_quality_policy(
        team_id TEXT PRIMARY KEY, body TEXT NOT NULL, updated_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS team_quality_templates(
        team_id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
        created_at REAL NOT NULL, PRIMARY KEY(team_id, version));
    CREATE TABLE IF NOT EXISTS team_quality_policy_history(
        id INTEGER PRIMARY KEY, team_id TEXT NOT NULL, body TEXT NOT NULL, at REAL NOT NULL);
"""

_MIGRATIONS = ('retain', 'observe')
_EDITABLE = ('enabled', 'limit_migration', 'reference_usd')


class QualityError(ValueError):
    """A rejected change; `code` is stable, the message follows the UI language."""

    def __init__(self, code, vi, en):
        self.code = code
        super().__init__(localefmt.chu(vi, en))


def _default_policy():
    return {
        'enabled': False,
        'cost_behavior': 'observe_only',
        'limit_migration': 'retain',
        'reference_usd': None,
        'limit_migration_selected': False,
    }


def _is_reference(value):
    """None or a finite, non-negative real number (booleans refused)."""
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _check_change(current, change):
    """Raise QualityError for the first problem in `change`, in the order the UI expects."""
    if 'enabled' in change and not isinstance(change['enabled'], bool):
        raise QualityError(
            'invalid_enabled', 'Trạng thái phải là bật hoặc tắt', 'Enabled must be a boolean'
        )
    switching_on = change.get('enabled') and not current['enabled']
    if switching_on and 'limit_migration' not in change:
        raise QualityError(
            'limit_migration_required',
            'Chọn giữ hoặc chuyển các giới hạn cũ một lần',
            'Choose whether to retain or observe legacy limits once',
        )
    if change.get('cost_behavior', 'observe_only') != 'observe_only':
        raise QualityError(
            'invalid_cost_behavior',
            'Chi phí chỉ dùng để theo dõi',
            'Cost behavior must be observe_only',
        )
    if change.get('limit_migration', current['limit_migration']) not in _MIGRATIONS:
        raise QualityError(
            'invalid_limit_migration',
            'Cách chuyển giới hạn không hợp lệ',
            'Invalid limit migration',
        )
    if 'reference_usd' in change and not _is_reference(change['reference_usd']):
        raise QualityError(
            'invalid_reference',
            'Mức tham khảo phải là số hữu hạn không âm',
            'Reference must be a finite non-negative number',
        )


def _last_event_id(db, team_id):
    """Newest team event id, or 0 when the events table does not exist yet."""
    has_events = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_events'"
    ).fetchone()
    if not has_events:
        return 0
    query = 'SELECT COALESCE(MAX(id),0) FROM team_events WHERE team_id=?'
    return db.execute(query, (team_id,)).fetchone()[0]


class QualityStore:
    def __init__(self, path, clock=time.time, changed=None):
        self.path = Path(path)
        self.clock = clock
        self.changed = changed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        team_migration.snapshot_before_table(
            self.path, 'teams', 'team_quality_policy', '.pre-acceptance'
        )
        with closing(self._open()) as db:
            db.executescript(_TABLES)

    def _open(self):
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _stored_policy(db, team_id):
        found = db.execute(
            'SELECT body FROM team_quality_policy WHERE team_id=?', (team_id,)
        ).fetchone()
        return json.loads(found['body']) if found else None

    def policy(self, team_id):
        with closing(self._open()) as db:
            stored = self._stored_policy(db, team_id)
        if stored is None:
            return _default_policy()
        stored.setdefault('limit_migration_selected', True)
        return stored

    def set_policy(self, team_id, body):
        if not isinstance(body, dict):
            raise QualityError(
                'invalid_policy', 'Chính sách không hợp lệ', 'Invalid quality policy'
            )
        with closing(self._open()) as db:
            db.execute('BEGIN IMMEDIATE')
            current = self._stored_policy(db, team_id)
            if current is None:
                current = _default_policy()
            _check_change(current, body)
            result = dict(current)
            result.update({name: body[name] for name in _EDITABLE if name in body})
            result['limit_migration_selected'] = bool(
                current.get('limit_migration_selected') or 'limit_migration' in body
            )
            migration_moved = result['limit_migration'] != current['limit_migration']
            if result['enabled'] and (not current['enabled'] or migration_moved):
                result['limit_migrated_at'] = self.clock()
                result['limit_migrated_event'] = _last_event_id(db, team_id)
            result['cost_behavior'] = 'observe_only'
            encoded = json.dumps(result, sort_keys=True)
            db.execute(
                'INSERT INTO team_quality_policy VALUES(?,?,?) ON CONFLICT(team_id) DO UPDATE SET '
                'body=excluded.body, updated_at=excluded.updated_at',
                (team_id, encoded, self.clock()),
            )
            db.execute(
                'INSERT INTO team_quality_policy_history(team_id,body,at) VALUES(?,?,?)',
                (team_id, encoded, self.clock()),
            )
            db.commit()
        if self.changed:
            self.changed(team_id, result)
        return result

    def template(self, team_id):
        with closing(self._open()) as db:
            newest = db.execute(
                'SELECT version,body FROM team_quality_templates WHERE team_id=? '
                'ORDER BY version DESC LIMIT 1',
                (team_id,),
            ).fetchone()
        if not newest:
            return None
        return dict(json.loads(newest['body']), version=newest['version'], template_id=team_id)

    def set_template(self, team_id, body):
        expected = body.get('expected_version') if isinstance(body, dict) else None
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise QualityError(
                'expected_version_required',
                'Cần phiên bản mẫu đang xem',
                'Expected template version is required',
            )
        cleaned = {
            'criteria': team_acceptance.clean_criteria(body.get('criteria')),
            'expected_outputs': team_acceptance.clean_outputs(body.get('expected_outputs', [])),
            'source_refs': team_acceptance.clean_outputs(body.get('source_refs', [])),
            'fix_rounds': team_acceptance.clean_fix_rounds(body.get('fix_rounds')),
        }
        with closing(self._open()) as db:
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute(
                'SELECT COALESCE(MAX(version),0) FROM team_quality_templates WHERE team_id=?',
                (team_id,),
            ).fetchone()[0]
            if expected != latest:
                raise QualityError(
                    'version_conflict',
                    'Mẫu đã thay đổi, hãy tải lại',
                    'Template changed, reload it',
                )
            db.execute(
                'INSERT INTO team_quality_templates VALUES(?,?,?,?)',
                (team_id, latest + 1, json.dumps(cleaned, ensure_ascii=False), self.clock()),
            )
            db.commit()
        return self.template(team_id)
