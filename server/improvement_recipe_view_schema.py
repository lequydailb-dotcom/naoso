"""Lớp phủ version10 cho tham chiếu công thức, theo dòng dõi effective-view v4 thật.

Chỉ trigger kiểm thành viên của trial thay đổi. Định nghĩa version9 vẫn là bản gốc lịch sử chính xác;
việc kiểm dòng dõi mã hoá và kiểm trace vẫn thuộc các module chủ của chúng."""

from __future__ import annotations

from improvement_recipe_schema import (
    _assert_expected,
    assert_installed as assert_nine,
    statements as nine_statements,
)

_TRIGGER = 'CREATE TRIGGER improvement_recipe_trial_scope '
# Đoạn cuối của điều kiện trong trigger version9; được thay bằng điều kiện có thêm nhánh view.
_TAIL = 'AND e.context_id=p.context_id AND c.experiment_id=p.experiment_id))) '

# Mỗi cặp (đường dẫn JSON trong request của trial, biểu thức phải bằng), theo đúng thứ tự cũ.
_REQUEST_PINS = (
    ('version', '4'),
    ('pins.experiment_id', 'e.id'),
    ('pins.base_bundle_hash', "json_extract(e.definition_json,'$.base_bundle_hash')"),
    ('pins.candidate_bundle_hash', 'c.arm_hash'),
    ('pins.contract_hash', "json_extract(e.definition_json,'$.contract_hash')"),
    ('pins.case_set_hash', "json_extract(e.definition_json,'$.case_set_hash')"),
    ('pins.scope_hash', 'x.scope_hash'),
    ('pins.grant_hash', 'x.grant_hash'),
    ('pins.engine_config_hash', 'x.engine_config_hash'),
    ('pins.policy_version', 'x.policy_version'),
    ('lineage.comparison_id', 'c.id'),
    ('lineage.definition_hash', 'c.definition_hash'),
    ('lineage.matrix_hash', 'c.matrix_hash'),
    ('lineage.arm_hash', 'c.arm_hash'),
    ('lineage.arm_ordinal', 'c.ordinal'),
    ('lineage.context_id', 'v.context_id'),
    ('lineage.candidate_id', 'v.candidate_id'),
    ('lineage.cell_position', 'l.cell_position'),
    ('lineage.pair_id', 'l.pair_id'),
    ('case_id', 'l.case_id'),
    ('repeat', 'l.repeat'),
    ('variant', 'l.variant'),
    ('view.view_id', 'v.id'),
    ('view.view_hash', 'l.view_hash'),
    ('view.binding_hash', 'b.binding_hash'),
)

# Các bảng nối vào liên kết trial-view `l`, kèm điều kiện nối.
_VIEW_JOINS = (
    'improvement_comparisons c ON c.id=l.comparison_id AND c.brain_id=l.brain_id',
    'improvement_experiments e ON e.id=c.experiment_id AND e.brain_id=c.brain_id',
    'improvement_trial_contexts x ON x.id=e.context_id AND x.brain_id=e.brain_id',
    'improvement_comparison_views b ON b.comparison_id=c.id AND b.brain_id=c.brain_id',
    'improvement_effective_views v ON v.id=l.view_id AND v.brain_id=l.brain_id'
    ' AND v.comparison_id=c.id',
    'improvement_effective_view_assets z ON z.view_id=v.id AND z.brain_id=v.brain_id'
    ' AND z.position=0',
)

# Điều kiện cho chính hàng liên kết, trước phần so request.
_LINK_RULES = (
    "l.trial_id=t.id AND l.brain_id=p.brain_id AND l.experiment_id=p.experiment_id AND c.kind='tuning'",
    'e.id=p.experiment_id AND e.context_id=p.context_id AND x.experiment_id=e.id',
    'v.experiment_id=e.id AND v.context_id=x.id AND v.variant=l.variant AND v.manifest_hash=l.view_hash',
    'b.binding_hash=l.binding_hash AND l.cell_position<c.cell_count',
    "v.id=CASE l.variant WHEN 'baseline' THEN b.base_view_id ELSE b.candidate_view_id END",
    't.request_hash=l.request_hash',
)

# Bằng chứng view đã được đóng băng: một sự kiện comparison_views_freeze khớp đúng view này.
_FREEZE_EVENT = (
    'EXISTS(SELECT 1 FROM improvement_events ev WHERE ev.brain_id=b.brain_id'
    " AND ev.operation='comparison_views_freeze'"
    " AND json_extract(ev.result_json,'$.comparison_id')=c.id"
    " AND json_extract(ev.result_json,'$.binding_hash')=b.binding_hash"
    " AND json_extract(ev.result_json,'$.views.'||l.variant||'.view_id')=v.id"
    " AND json_extract(ev.result_json,'$.views.'||l.variant||'.manifest_hash')=l.view_hash)"
)


def _view_branch() -> str:
    joins = ''.join(f'JOIN {join} ' for join in _VIEW_JOINS)
    pins = ''.join(
        f"AND json_extract(t.request_json,'$.{path}')={expected} "
        for path, expected in _REQUEST_PINS
    )
    rules = ' AND '.join(_LINK_RULES)
    return (
        'AND e.context_id=p.context_id AND c.experiment_id=p.experiment_id) OR '
        f'EXISTS(SELECT 1 FROM improvement_view_trial_links l {joins}'
        f'WHERE {rules} {pins}AND {_FREEZE_EVENT}))) '
    )


_VIEW = _view_branch()


def statements() -> tuple[str, ...]:
    historical = nine_statements()
    guarded = next(sql for sql in historical if sql.startswith(_TRIGGER))
    if guarded.count(_TAIL) != 1:
        raise RuntimeError('recipe_nine_trial_guard_changed')
    return tuple(sql.replace(_TAIL, _VIEW) if sql == guarded else sql for sql in historical)


def _trial_trigger() -> str:
    return next(sql for sql in statements() if sql.startswith(_TRIGGER))


def assert_installed(connection) -> None:
    _assert_expected(connection, statements())


def migrate(connection) -> None:
    from improvement_store import SchemaError
    from improvement_compose_schema import assert_installed as assert_compose

    row = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
    owned_nine = connection.in_transaction and row and row[0] == 9
    if not owned_nine:
        raise SchemaError('recipe_view_migration_requires_owned_nine_transaction')
    assert_compose(connection)
    assert_nine(connection)
    connection.execute('DROP TRIGGER improvement_recipe_trial_scope')
    connection.execute(_trial_trigger())
    assert_installed(connection)
    if connection.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('recipe_view_migration_foreign_key_violation')
