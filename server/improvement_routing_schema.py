"""Version13 (M4): ứng viên định tuyến và lớp phủ mô tả. Chỉ thêm, không sửa gì của version12.

- improvement_routing_candidates: một ứng viên mô tả bất biến đã chấm, kèm báo cáo định tuyến.
- improvement_routing_overlays: mô tả chủ áp cho chat chính của bộ não trên các engine API.
  Cột nội dung không bao giờ đổi; trạng thái đi active -> reverted|suspended, mỗi lần một thế hệ."""

from __future__ import annotations

import re

_IMMUTABLE = "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"
# Cột của lớp phủ không được đổi sau khi tạo, theo thứ tự trigger cũ kiểm.
_OVERLAY_FROZEN = (
    'id',
    'brain_id',
    'target_id',
    'candidate_id',
    'canonical_ref',
    'base_hash',
    'description',
    'scope_hash',
    'actor',
    'created_at',
)


def _guard(timing: str, table: str, trigger: str) -> str:
    return f'CREATE TRIGGER {trigger} {timing} ON {table} {_IMMUTABLE}'


_CANDIDATES = (
    'CREATE TABLE improvement_routing_candidates('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,target_id TEXT NOT NULL,'
    'base_hash TEXT NOT NULL,description TEXT NOT NULL,'
    'content_hash TEXT NOT NULL,report_hash TEXT NOT NULL,report_blob TEXT NOT NULL,'
    "verdict TEXT NOT NULL CHECK(verdict IN ('eligible','inconclusive','rejected')),"
    'actor TEXT NOT NULL,created_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),CHECK(content_hash<>base_hash),'
    'FOREIGN KEY(target_id,brain_id) REFERENCES improvement_targets(id,brain_id))'
)
_OVERLAYS = (
    'CREATE TABLE improvement_routing_overlays('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,target_id TEXT NOT NULL,'
    'candidate_id TEXT NOT NULL,canonical_ref TEXT NOT NULL,'
    'base_hash TEXT NOT NULL,description TEXT NOT NULL,scope_hash TEXT NOT NULL,'
    "state TEXT NOT NULL CHECK(state IN ('active','reverted','suspended')),reason TEXT NOT NULL,"
    'generation INTEGER NOT NULL CHECK(generation>0),actor TEXT NOT NULL,'
    'created_at REAL NOT NULL,updated_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),'
    'FOREIGN KEY(target_id,brain_id) REFERENCES improvement_targets(id,brain_id),'
    'FOREIGN KEY(candidate_id,brain_id) REFERENCES improvement_routing_candidates(id,brain_id))'
)
_OVERLAY_UPDATE = (
    'CREATE TRIGGER improvement_routing_overlay_update BEFORE UPDATE ON improvement_routing_overlays '
    "WHEN OLD.state<>'active' OR NEW.state NOT IN ('reverted','suspended') "
    'OR NEW.generation<>OLD.generation+1 '
    + ''.join(f'OR NEW.{column} IS NOT OLD.{column} ' for column in _OVERLAY_FROZEN)
    + "BEGIN SELECT RAISE(ABORT,'routing_overlay_transition_invalid'); END"
)

SCHEMA = (
    _CANDIDATES,
    _guard(
        'BEFORE UPDATE', 'improvement_routing_candidates', 'improvement_routing_candidate_update'
    ),
    _guard(
        'BEFORE DELETE', 'improvement_routing_candidates', 'improvement_routing_candidate_delete'
    ),
    _OVERLAYS,
    'CREATE UNIQUE INDEX improvement_routing_overlay_live ON '
    "improvement_routing_overlays(brain_id,target_id,scope_hash) WHERE state='active'",
    'CREATE TRIGGER improvement_routing_overlay_insert BEFORE INSERT ON improvement_routing_overlays '
    "WHEN NEW.state<>'active' OR NEW.generation<>1 "
    "BEGIN SELECT RAISE(ABORT,'routing_overlay_must_start_active'); END",
    _OVERLAY_UPDATE,
    _guard('BEFORE DELETE', 'improvement_routing_overlays', 'improvement_routing_overlay_delete'),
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
        raise SchemaError('unexpected_routing_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    expected = dict(zip(_NAMES, SCHEMA))
    if _installed(connection) != expected:
        raise SchemaError('routing_schema_changed')


def migrate(connection) -> None:
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not (connection.in_transaction and row and row[0] == 12):
        raise SchemaError('routing_migration_requires_owned_twelve_transaction')
    assert_absent(connection)
    for sql in SCHEMA:
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('routing_migration_foreign_key_violation')
