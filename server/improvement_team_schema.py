"""Version16 (M7): ghim trial của Team, báo cáo trial Team và chuyển công thức. Chỉ thêm, không sửa
gì của version15.

- improvement_team_pins: ảnh chụp bất biến những gì một nhánh Team chạy cùng (danh sách thành viên,
  vai trò, trưởng nhóm, prompt từng thành viên kể cả lớp phủ trên bề mặt team, model, hợp đồng nghiệm thu).
- improvement_team_trials: một báo cáo bất biến so hai bản ghim; không bao giờ đụng việc thật của team.
- improvement_transfers: một công thức đề xuất cho trợ lý, team hay engine khác; ở nơi mới luôn là
  chưa thử."""

from __future__ import annotations

import re

_HISTORY_TABLES = ('improvement_team_pins', 'improvement_team_trials', 'improvement_transfers')
_VERDICTS = ('win', 'tie', 'loss', 'unknown', 'incomparable')


def _frozen_triggers():
    """Hai trigger chặn sửa và xoá cho mỗi bảng lịch sử."""
    for table in _HISTORY_TABLES:
        for action in ('UPDATE', 'DELETE'):
            yield (
                f'CREATE TRIGGER {table}_{action.lower()} BEFORE {action} ON {table} '
                "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"
            )


_PINS = (
    'CREATE TABLE improvement_team_pins('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,team_id TEXT NOT NULL,'
    'manifest_json TEXT NOT NULL,manifest_hash TEXT NOT NULL,'
    'actor TEXT NOT NULL,created_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),UNIQUE(brain_id,manifest_hash))'
)
_TRIALS = (
    'CREATE TABLE improvement_team_trials('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,'
    'baseline_pin_id TEXT NOT NULL,candidate_pin_id TEXT NOT NULL,'
    'change_json TEXT NOT NULL,report_json TEXT NOT NULL,'
    'verdict TEXT NOT NULL CHECK(verdict IN (' + ','.join(f"'{v}'" for v in _VERDICTS) + ')),'
    'actor TEXT NOT NULL,created_at REAL NOT NULL,UNIQUE(id,brain_id),'
    'FOREIGN KEY(baseline_pin_id,brain_id) REFERENCES improvement_team_pins(id,brain_id),'
    'FOREIGN KEY(candidate_pin_id,brain_id) REFERENCES improvement_team_pins(id,brain_id))'
)
_TRANSFERS = (
    'CREATE TABLE improvement_transfers('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,recipe_id TEXT NOT NULL,'
    'source_scope_hash TEXT NOT NULL,target_json TEXT NOT NULL,target_hash TEXT NOT NULL,'
    'actor TEXT NOT NULL,created_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),UNIQUE(brain_id,recipe_id,target_hash),'
    'FOREIGN KEY(recipe_id,brain_id) REFERENCES improvement_recipes(id,brain_id))'
)

SCHEMA = (
    _PINS,
    _TRIALS,
    _TRANSFERS,
    'CREATE INDEX improvement_transfer_scope ON improvement_transfers(brain_id,target_hash)',
    *_frozen_triggers(),
)

_OBJECT_NAME = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|TRIGGER|INDEX) ([^\s(]+)')
_NAMES = tuple(_OBJECT_NAME.match(sql).group(1) for sql in SCHEMA)


def _installed(connection) -> dict:
    marks = ','.join('?' for _ in _NAMES)
    rows = connection.execute(f'SELECT name,sql FROM sqlite_master WHERE name IN ({marks})', _NAMES)
    return {name: sql for name, sql in rows}


def assert_absent(connection) -> None:
    from improvement_store import SchemaError

    if _installed(connection):
        raise SchemaError('unexpected_team_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    expected = dict(zip(_NAMES, SCHEMA))
    if _installed(connection) != expected:
        raise SchemaError('team_schema_changed')


def migrate(connection) -> None:
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not (connection.in_transaction and row and row[0] == 15):
        raise SchemaError('team_migration_requires_owned_fifteen_transaction')
    assert_absent(connection)
    for sql in SCHEMA:
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('team_migration_foreign_key_violation')
