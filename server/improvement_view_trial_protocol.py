"""Hình dạng và danh tính đóng của Trial v4; không mang quyền về nguồn, cấp phép, SQL hay native."""

from improvement_cases import _fields
from improvement_store import _hash, _json
from improvement_experiment_protocol import _freeze, _id, _digest, validate_request_v2

_V4_KEYS = frozenset(
    {
        'version',
        'pins',
        'case_set_id',
        'case_id',
        'variant',
        'repeat',
        'engine_config',
        'baseline_context_hash',
        'target_generations',
        'deadline_at',
        'lineage',
        'view',
    }
)
# Request v4 được phép có thêm đúng một khoá này (trial của comparison 'final').
_V4_KEYS_QUALIFIED = _V4_KEYS | {'qualification_id'}
_MAX_REQUEST_BYTES = 64 * 1024

# Thứ tự các phần tạo nên khoá logic của một trial v4: (nhóm trong request, tên trường).
_IDENTITY = (
    ('pins', 'experiment_id'),
    ('lineage', 'comparison_id'),
    ('lineage', 'comparison_hash'),
    ('lineage', 'arm_hash'),
    ('lineage', 'pair_id'),
    ('lineage', 'cell_position'),
    (None, 'case_set_id'),
    (None, 'case_id'),
    (None, 'repeat'),
    (None, 'variant'),
    ('view', 'view_id'),
    ('view', 'view_hash'),
    ('view', 'binding_hash'),
)


def _is_v4_shape(request) -> bool:
    if type(request) is not dict:
        return False
    if set(request) not in (_V4_KEYS, _V4_KEYS_QUALIFIED):
        return False
    version = request.get('version')
    return type(version) is int and version == 4


def _check_view(descriptor) -> None:
    _fields(descriptor, {'view_id', 'view_hash', 'binding_hash'})
    _id(descriptor['view_id'])
    _digest(descriptor['view_hash'])
    _digest(descriptor['binding_hash'])


def validate_request_v4(value):
    request = _freeze(value)
    if not _is_v4_shape(request):
        raise ValueError('invalid_view_trial_request')
    descriptor = request['view']
    _check_view(descriptor)
    # Chỉ mượn phần kiểm hình dạng thuần của v2. Bản sao này không bao giờ đi tới hash của request,
    # ô logic, cơ sở dữ liệu, quyền của host hay nơi dùng lúc chạy.
    as_v2 = {key: part for key, part in request.items() if key != 'view'}
    as_v2['version'] = 2
    checked = validate_request_v2(as_v2)
    checked.update(version=4, view=descriptor)
    if len(_json(checked).encode('utf-8')) > _MAX_REQUEST_BYTES:
        raise ValueError('view_trial_request_too_large')
    return checked


def logical_key_v4(value):
    request = validate_request_v4(value)
    parts = ['improvement-trial-v4']
    for group, field in _IDENTITY:
        source = request if group is None else request[group]
        parts.append(source[field])
    return _hash(parts)
