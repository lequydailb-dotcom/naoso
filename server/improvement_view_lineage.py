"""Dòng dõi SQL/blob v4 khai báo rõ; việc quan sát host hiện tại vẫn là một cổng kiểm riêng."""

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_experiment_lineage import _comparison_proof, _row, _same, current_fences
from improvement_view_history import load_history
from improvement_view_trial_protocol import validate_request_v4

# Lỗi đọc dữ liệu hỏng (JSON, khoá thiếu, kiểu sai) được gộp thành một lỗi tài sản không dùng được.
_CORRUPTION = (TypeError, ValueError, KeyError, UnicodeError, RecursionError)


def _binding(connection, brain, comparison_id):
    found = connection.execute(
        'SELECT binding_hash FROM improvement_comparison_views WHERE comparison_id=? AND brain_id=?',
        (comparison_id, brain),
    ).fetchone()
    if found is None:
        raise PermissionError('comparison_views_unavailable')
    return found[0]


def _check_link(connection, brain, request, proof, trial_id):
    """Liên kết trial-view của ô này phải có, khớp request, và trỏ đúng trial đã ghi."""
    comparison_id = proof['comparison']['id']
    cell = request['lineage']['cell_position']
    link = connection.execute(
        'SELECT * FROM improvement_view_trial_links '
        'WHERE comparison_id=? AND brain_id=? AND cell_position=?',
        (comparison_id, brain, cell),
    ).fetchone()
    if link is None:
        raise PermissionError('view_trial_link_unavailable')
    expected = {
        'experiment_id': proof['definition']['experiment_id'],
        'request_hash': IM._hash(request),
    }
    expected.update(proof['cell'])
    expected.update(request['view'])
    _same(expected, link)
    trial = _row(connection, 'improvement_trials', brain, link['trial_id'])
    wrong_trial = trial_id is not None and trial['id'] != trial_id
    drifted = trial['request_hash'] != link['request_hash'] or trial['request_json'] != IM._json(
        request
    )
    if drifted or wrong_trial:
        raise IM.ConflictError('view_trial_link_changed')


def _qualification(connection, brain, request, proof, blobs):
    """Bằng chứng đạt chuẩn: chỉ comparison 'final' mới có; nơi khác mà request đòi thì từ chối."""
    if proof['comparison']['kind'] != 'final':
        if request.get('qualification_id'):
            raise PermissionError('unexpected_qualification_claim')
        return None
    from improvement_view_qualification_history import load_qualification

    return load_qualification(connection, brain, request, proof, blobs=blobs)


def _trace(connection, brain, request, *, blobs, current, require_link, trial_id):
    proof = _comparison_proof(connection, brain, request, blobs=blobs, current=current)
    view = load_history(connection, brain, proof, blobs=blobs)[request['variant']]
    claimed = {
        'view_id': view['view_id'],
        'view_hash': view['manifest_hash'],
        'binding_hash': _binding(connection, brain, proof['comparison']['id']),
    }
    _same(claimed, request['view'])
    if require_link:
        _check_link(connection, brain, request, proof, trial_id)
    qualification = _qualification(connection, brain, request, proof, blobs)
    if current:
        current_fences(connection, brain, proof)
    lineage = dict(proof, view=view)
    if qualification is not None:
        lineage['qualification'] = qualification
    return lineage


def load_view_lineage(connection, brain, value, *, blobs, current, require_link, trial_id=None):
    explicit = type(current) is bool and type(require_link) is bool
    if not explicit or (trial_id is not None and not require_link):
        raise ValueError('explicit_view_lineage_mode_required')
    request = validate_request_v4(value)
    try:
        return _trace(
            connection,
            brain,
            request,
            blobs=blobs,
            current=current,
            require_link=require_link,
            trial_id=trial_id,
        )
    except (IM.ConflictError, PermissionError):
        raise
    except _CORRUPTION as error:
        raise AssetUnavailable('view_lineage_corrupt') from error
