"""Version15 (M6): gói kỹ năng cho agent. Chỉ thêm, không sửa gì của version14.

- improvement_bundle_activations: một con trỏ chủ áp lên một nhóm lớp phủ có sẵn của một trợ lý.
  Cột nội dung không bao giờ đổi; trạng thái đi applying -> active|failed và active -> reverted|suspended.
- improvement_bundle_members: con trỏ lớp phủ nào thuộc gói nào; mỗi thành viên ghi đúng một lần."""

from __future__ import annotations

import re

_IMMUTABLE = "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"
_STATES = ('applying', 'active', 'failed', 'reverted', 'suspended')
# Cột của gói không được đổi sau khi tạo, theo thứ tự trigger cũ kiểm.
_FROZEN = (
    'id',
    'brain_id',
    'agent_key',
    'agent_slug',
    'manifest_json',
    'manifest_hash',
    'actor',
    'created_at',
)


def _guard(timing: str, table: str, trigger: str) -> str:
    return f'CREATE TRIGGER {trigger} {timing} ON {table} {_IMMUTABLE}'


_ACTIVATIONS = (
    'CREATE TABLE improvement_bundle_activations('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,agent_key TEXT NOT NULL,agent_slug TEXT NOT NULL,'
    'manifest_json TEXT NOT NULL,manifest_hash TEXT NOT NULL,'
    'state TEXT NOT NULL CHECK(state IN (' + ','.join(f"'{s}'" for s in _STATES) + ')),'
    'reason TEXT NOT NULL,generation INTEGER NOT NULL CHECK(generation>0),actor TEXT NOT NULL,'
    'created_at REAL NOT NULL,updated_at REAL NOT NULL,'
    'UNIQUE(id,brain_id))'
)
# Chỉ hai đường đi: applying -> applying|active|failed, và active -> reverted|suspended.
_MOVE_ALLOWED = (
    "(OLD.state='applying' AND NEW.state IN ('applying','active','failed')) "
    "OR (OLD.state='active' AND NEW.state IN ('reverted','suspended'))"
)
_ACTIVATION_UPDATE = (
    'CREATE TRIGGER improvement_bundle_update BEFORE UPDATE ON improvement_bundle_activations '
    f'WHEN NOT ({_MOVE_ALLOWED}) '
    'OR NEW.generation<>OLD.generation+1 '
    + ''.join(f'OR NEW.{column} IS NOT OLD.{column} ' for column in _FROZEN)
    + "BEGIN SELECT RAISE(ABORT,'bundle_transition_invalid'); END"
)
_MEMBERS = (
    'CREATE TABLE improvement_bundle_members('
    'bundle_id TEXT NOT NULL,brain_id TEXT NOT NULL,member_key TEXT NOT NULL,'
    "kind TEXT NOT NULL CHECK(kind IN ('skill','procedure')),pointer_id TEXT NOT NULL,"
    'PRIMARY KEY(bundle_id,member_key),UNIQUE(brain_id,kind,pointer_id),'
    'FOREIGN KEY(bundle_id,brain_id) REFERENCES improvement_bundle_activations(id,brain_id))'
)

SCHEMA = (
    _ACTIVATIONS,
    # Mỗi trợ lý chỉ một gói đang áp hoặc đang sống.
    'CREATE UNIQUE INDEX improvement_bundle_live ON '
    "improvement_bundle_activations(brain_id,agent_key) WHERE state IN ('applying','active')",
    'CREATE TRIGGER improvement_bundle_insert BEFORE INSERT ON improvement_bundle_activations '
    "WHEN NEW.state<>'applying' OR NEW.generation<>1 "
    "BEGIN SELECT RAISE(ABORT,'bundle_must_start_applying'); END",
    _ACTIVATION_UPDATE,
    _guard('BEFORE DELETE', 'improvement_bundle_activations', 'improvement_bundle_delete'),
    _MEMBERS,
    _guard('BEFORE UPDATE', 'improvement_bundle_members', 'improvement_bundle_member_update'),
    _guard('BEFORE DELETE', 'improvement_bundle_members', 'improvement_bundle_member_delete'),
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
        raise SchemaError('unexpected_bundle_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    expected = dict(zip(_NAMES, SCHEMA))
    if _installed(connection) != expected:
        raise SchemaError('bundle_schema_changed')


def migrate(connection) -> None:
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not (connection.in_transaction and row and row[0] == 14):
        raise SchemaError('bundle_migration_requires_owned_fourteen_transaction')
    assert_absent(connection)
    for sql in SCHEMA:
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('bundle_migration_foreign_key_violation')
