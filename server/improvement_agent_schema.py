"""Version14 (M5): ứng viên quy trình cho agent và lớp phủ theo phạm vi. Chỉ thêm, không sửa gì của
version13.

- improvement_agent_procedures: một đoạn quy trình bất biến chủ đã duyệt, cho một danh tính trợ lý.
- improvement_agent_overlays: con trỏ chủ áp cho các bề mặt đã chọn (dm, team, kanban, workflow).
  Cột nội dung không bao giờ đổi; trạng thái đi active -> reverted|suspended, mỗi lần một thế hệ."""

from __future__ import annotations

import re

_IMMUTABLE = "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"
# Cột của lớp phủ không được đổi sau khi tạo, theo thứ tự trigger cũ kiểm.
_OVERLAY_FROZEN = (
    'id',
    'brain_id',
    'agent_key',
    'procedure_id',
    'surfaces_json',
    'owner_rules_hash',
    'actor',
    'created_at',
)


def _guard(timing: str, table: str, trigger: str) -> str:
    return f'CREATE TRIGGER {trigger} {timing} ON {table} {_IMMUTABLE}'


_PROCEDURES = (
    'CREATE TABLE improvement_agent_procedures('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,agent_key TEXT NOT NULL,agent_slug TEXT NOT NULL,'
    'text TEXT NOT NULL,text_hash TEXT NOT NULL,owner_rules_hash TEXT NOT NULL,'
    "source TEXT NOT NULL CHECK(source IN ('owner','learn','review')),"
    'actor TEXT NOT NULL,created_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),UNIQUE(brain_id,agent_key,text_hash,owner_rules_hash))'
)
_OVERLAYS = (
    'CREATE TABLE improvement_agent_overlays('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,agent_key TEXT NOT NULL,procedure_id TEXT NOT NULL,'
    'surfaces_json TEXT NOT NULL,owner_rules_hash TEXT NOT NULL,'
    "state TEXT NOT NULL CHECK(state IN ('active','reverted','suspended')),reason TEXT NOT NULL,"
    'generation INTEGER NOT NULL CHECK(generation>0),actor TEXT NOT NULL,'
    'created_at REAL NOT NULL,updated_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),'
    'FOREIGN KEY(procedure_id,brain_id) REFERENCES improvement_agent_procedures(id,brain_id))'
)
_OVERLAY_UPDATE = (
    'CREATE TRIGGER improvement_agent_overlay_update BEFORE UPDATE ON improvement_agent_overlays '
    "WHEN OLD.state<>'active' OR NEW.state NOT IN ('reverted','suspended') "
    'OR NEW.generation<>OLD.generation+1 '
    + ''.join(f'OR NEW.{column} IS NOT OLD.{column} ' for column in _OVERLAY_FROZEN)
    + "BEGIN SELECT RAISE(ABORT,'agent_overlay_transition_invalid'); END"
)

SCHEMA = (
    _PROCEDURES,
    _guard('BEFORE UPDATE', 'improvement_agent_procedures', 'improvement_agent_procedure_update'),
    _guard('BEFORE DELETE', 'improvement_agent_procedures', 'improvement_agent_procedure_delete'),
    _OVERLAYS,
    # Mỗi trợ lý chỉ một quy trình đang sống; đổi bề mặt hay đổi chữ thì gỡ rồi áp lại.
    'CREATE UNIQUE INDEX improvement_agent_overlay_live ON '
    "improvement_agent_overlays(brain_id,agent_key) WHERE state='active'",
    'CREATE TRIGGER improvement_agent_overlay_insert BEFORE INSERT ON improvement_agent_overlays '
    "WHEN NEW.state<>'active' OR NEW.generation<>1 "
    "BEGIN SELECT RAISE(ABORT,'agent_overlay_must_start_active'); END",
    _OVERLAY_UPDATE,
    _guard('BEFORE DELETE', 'improvement_agent_overlays', 'improvement_agent_overlay_delete'),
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
        raise SchemaError('unexpected_agent_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    expected = dict(zip(_NAMES, SCHEMA))
    if _installed(connection) != expected:
        raise SchemaError('agent_schema_changed')


def migrate(connection) -> None:
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not (connection.in_transaction and row and row[0] == 13):
        raise SchemaError('agent_migration_requires_owned_thirteen_transaction')
    assert_absent(connection)
    for sql in SCHEMA:
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('agent_migration_foreign_key_violation')
