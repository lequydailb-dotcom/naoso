"""Chọn định dạng liên kết comparison chỉ bằng SQL; không đụng quyền, nguồn hay độ sẵn sàng native."""

from improvement_experiment_protocol import _id
import improvement_store as IM

_LEGACY_LINKS = 'improvement_experiment_trial_links'
_VIEW_LINKS = 'improvement_view_trial_links'
_PREPARATION_LINKS = 'improvement_preparation_trial_links'


def _installed(connection, table):
    """Bảng `table` đã có trong cơ sở dữ liệu chưa."""
    found = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return found is not None


def _has_row(connection, sql, params) -> bool:
    return connection.execute(sql, params).fetchone() is not None


def _links_comparison(connection, table, brain, comparison_id) -> bool:
    """Bảng liên kết `table` đã có hàng nào thuộc comparison này chưa."""
    sql = f'SELECT 1 FROM {table} WHERE comparison_id=? AND brain_id=? LIMIT 1'
    return _has_row(connection, sql, (comparison_id, brain))


def comparison_tables(connection):
    """Các định dạng liên kết đang được cài, dùng chung một giới hạn ô comparison."""
    return tuple(name for name in (_LEGACY_LINKS, _VIEW_LINKS) if _installed(connection, name))


def experiment_trial_scope(connection, brain, experiment_id):
    """Câu UNION có phạm vi SQL, chạy trước khi tính lượt thử; không bao giờ là danh sách id dài vô hạn."""
    sources = comparison_tables(connection)
    if _installed(connection, _PREPARATION_LINKS):
        sources += (_PREPARATION_LINKS,)
    if not sources:
        raise PermissionError('experiment_trial_scope_unavailable')
    selects = [
        f'SELECT trial_id,brain_id FROM {name} WHERE brain_id=? AND experiment_id=?'
        for name in sources
    ]
    params = (brain, experiment_id) * len(sources)
    return ' UNION ALL '.join(selects), params


def comparison_table(connection, brain, comparison_id):
    """Chọn đúng một định dạng đã đóng băng; đã gắn view thì không bao giờ lùi về kiểu cũ."""
    views_installed = _installed(connection, _VIEW_LINKS)
    if not has_view_binding(connection, brain, comparison_id):
        if views_installed and _links_comparison(connection, _VIEW_LINKS, brain, comparison_id):
            raise IM.ConflictError('comparison_runtime_changed')
        return _LEGACY_LINKS
    if not views_installed:
        raise IM.ConflictError('view_trial_links_unavailable')
    if _links_comparison(connection, _LEGACY_LINKS, brain, comparison_id):
        raise IM.ConflictError('comparison_runtime_changed')
    return _VIEW_LINKS


def has_view_binding(connection, brain, comparison_id):
    _id(comparison_id)
    if not _installed(connection, 'improvement_comparison_views'):
        return False
    return _has_row(
        connection,
        'SELECT 1 FROM improvement_comparison_views WHERE comparison_id=? AND brain_id=?',
        (comparison_id, brain),
    )


def require_legacy_comparison(connection, brain, comparison_id):
    bound = has_view_binding(connection, brain, comparison_id)
    # Nhánh ghép (ordinal 3) luôn cần view riêng đã duyệt, kể cả bản baseline đối ứng khi chưa có
    # view nào được công bố. Đường nhận baseline kiểu cũ không được biến việc thiếu kiểm tra độc
    # lập thành một lần dò hay gọi native.
    composed = (
        not bound
        and _installed(connection, 'improvement_comparisons')
        and _has_row(
            connection,
            'SELECT 1 FROM improvement_comparisons WHERE id=? AND brain_id=? AND ordinal=3',
            (comparison_id, brain),
        )
    )
    if bound or composed:
        raise PermissionError('view_trial_version_required')
