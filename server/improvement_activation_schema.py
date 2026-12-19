"""Version11: kích hoạt kỹ năng bằng tay, mỗi con trỏ đang sống ứng với một phạm vi chủ chọn.

Một lần kích hoạt trỏ một context (chat riêng của một trợ lý) vào đúng các byte của một ứng viên
kỹ năng đã được duyệt. Các cột nội dung không đổi được; chỉ trạng thái được đi tiếp, mỗi lần một thế
hệ, và trạng thái cuối thì không đi đâu nữa. Định nghĩa version10 giữ nguyên, bước này chỉ thêm bảng."""

from __future__ import annotations

STATES = ('active', 'reverted', 'suspended')
EVIDENCE_LEVELS = ('manual_trial', 'qualified')

# Các cột cố định sau khi tạo: trigger cập nhật từ chối mọi thay đổi ở đây (theo thứ tự cũ).
_FROZEN_COLUMNS = (
    'id',
    'brain_id',
    'target_id',
    'candidate_id',
    'experiment_id',
    'canonical_ref',
    'base_hash',
    'content_hash',
    'frontmatter_hash',
    'selector_json',
    'scope_hash',
    'evidence_level',
    'evidence_json',
    'actor',
    'created_at',
)


def _quoted_list(values) -> str:
    return ','.join(f"'{value}'" for value in values)


def _reject(code: str) -> str:
    return f"BEGIN SELECT RAISE(ABORT,'{code}'); END"


_TABLE = (
    'CREATE TABLE improvement_activations('
    'id TEXT PRIMARY KEY,brain_id TEXT NOT NULL,target_id TEXT NOT NULL,candidate_id TEXT NOT NULL,'
    'experiment_id TEXT NOT NULL,canonical_ref TEXT NOT NULL,base_hash TEXT NOT NULL,'
    'content_hash TEXT NOT NULL,frontmatter_hash TEXT NOT NULL,selector_json TEXT NOT NULL,'
    'scope_hash TEXT NOT NULL,'
    f'evidence_level TEXT NOT NULL CHECK(evidence_level IN ({_quoted_list(EVIDENCE_LEVELS)})),'
    'evidence_json TEXT NOT NULL,'
    f'state TEXT NOT NULL CHECK(state IN ({_quoted_list(STATES)})),reason TEXT NOT NULL,'
    'generation INTEGER NOT NULL CHECK(generation>0),actor TEXT NOT NULL,'
    'created_at REAL NOT NULL,updated_at REAL NOT NULL,'
    'UNIQUE(id,brain_id),CHECK(content_hash<>base_hash),'
    'FOREIGN KEY(target_id,brain_id) REFERENCES improvement_targets(id,brain_id),'
    'FOREIGN KEY(candidate_id,brain_id) REFERENCES improvement_skill_candidates(id,brain_id))'
)

_UPDATE_GUARD = (
    'CREATE TRIGGER improvement_activation_update BEFORE UPDATE ON improvement_activations '
    "WHEN OLD.state<>'active' OR NEW.state NOT IN ('reverted','suspended') "
    'OR NEW.generation<>OLD.generation+1 '
    + ''.join(f'OR NEW.{column} IS NOT OLD.{column} ' for column in _FROZEN_COLUMNS)
    + _reject('activation_transition_invalid')
)

# Tên đối tượng sqlite đi cặp với câu lệnh tạo ra nó, theo đúng thứ tự cài.
_OBJECTS = (
    ('improvement_activations', _TABLE),
    # Mỗi mục tiêu và phạm vi chỉ có tối đa một con trỏ sống: muốn áp lần hai phải gỡ lần đầu.
    (
        'improvement_activation_live',
        'CREATE UNIQUE INDEX improvement_activation_live ON '
        "improvement_activations(brain_id,target_id,scope_hash) WHERE state='active'",
    ),
    (
        'improvement_activation_lookup',
        'CREATE INDEX improvement_activation_lookup ON '
        'improvement_activations(brain_id,canonical_ref,scope_hash,state)',
    ),
    (
        'improvement_activation_insert',
        'CREATE TRIGGER improvement_activation_insert BEFORE INSERT ON improvement_activations '
        "WHEN NEW.state<>'active' OR NEW.generation<>1 " + _reject('activation_must_start_active'),
    ),
    ('improvement_activation_update', _UPDATE_GUARD),
    (
        'improvement_activation_delete',
        'CREATE TRIGGER improvement_activation_delete BEFORE DELETE ON improvement_activations '
        + _reject('immutable_improvement_history'),
    ),
)

SCHEMA = tuple(sql for _name, sql in _OBJECTS)
_NAMES = tuple(name for name, _sql in _OBJECTS)


def _installed(connection) -> dict:
    marks = ','.join('?' for _ in _NAMES)
    rows = connection.execute(f'SELECT name,sql FROM sqlite_master WHERE name IN ({marks})', _NAMES)
    return {name: sql for name, sql in rows}


def assert_absent(connection) -> None:
    from improvement_store import SchemaError

    if _installed(connection):
        raise SchemaError('unexpected_activation_schema')


def assert_installed(connection) -> None:
    from improvement_store import SchemaError

    if _installed(connection) != dict(_OBJECTS):
        raise SchemaError('activation_schema_changed')


def migrate(connection) -> None:
    from improvement_store import SchemaError

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    if not (connection.in_transaction and row and row[0] == 10):
        raise SchemaError('activation_migration_requires_owned_ten_transaction')
    assert_absent(connection)
    for _name, sql in _OBJECTS:
        connection.execute(sql)
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('activation_migration_foreign_key_violation')
