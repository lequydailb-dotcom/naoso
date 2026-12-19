"""Closed metadata of a role request the host issued; never authority taken from a model or HTTP."""

import improvement_experiment_protocol as experiment
import improvement_store as store
from improvement_blobs import MAX_ASSET_BYTES

_FIELDS = frozenset(
    'version experiment_id context_id definition_hash kind role purpose candidate_id parent_id'
    ' input_hash'.split()
)
# Each operation kind maps to the one (role, purpose) pair allowed to run it.
_ROLES = dict(
    propose=('improver', 'improve_propose'),
    repair=('improver', 'improve_propose'),
    semantic=('semantic_reviewer', 'improve_evaluate'),
    compose=('composer', 'improve_compose'),
)
_MATERIALIZATION_KEYS = frozenset(
    'version brain_id operation_id request engine_config_hash data learning_origin'.split()
)
_PACKET_BASE = frozenset(
    'version sequence type operation_id attempt role purpose input_hash'.split()
)
_ERROR_KEYS = frozenset(('version', 'sequence', 'type', 'reason', 'error_type'))
# The fields each non-error packet type carries on top of _PACKET_BASE.
_PACKET_EXTRAS = dict(
    worker_ready={'capability_hash'},
    engine_start_requested=set(),
    engine_event={'event'},
    worker_complete={'tool_denials'},
)


def _bounded_text(value, longest) -> bool:
    return type(value) is str and 0 < len(value) <= longest


def operation_request(value):
    request = experiment._freeze(value)
    if type(request) is not dict:
        raise ValueError('invalid_operation_request')
    compose = request.get('kind') == 'compose'
    expected = _FIELDS | {'compose_authorization_id'} if compose else _FIELDS
    if set(request) != expected:
        raise ValueError('invalid_operation_request')
    kind = request['kind']
    paired = (
        type(request['version']) is int
        and request['version'] == (2 if compose else 1)
        and type(kind) is str
        and kind in _ROLES
        and _ROLES[kind] == (request['role'], request['purpose'])
    )
    if not paired:
        raise ValueError('invalid_operation_role')
    experiment._id(request['experiment_id'])
    experiment._id(request['context_id'])
    experiment._digest(request['definition_hash'])
    experiment._digest(request['input_hash'])
    if compose:
        experiment._id(request['compose_authorization_id'])
    # A semantic review names its candidate and a repair names its parent; nothing else may.
    for name, needed in (('candidate_id', kind == 'semantic'), ('parent_id', kind == 'repair')):
        if needed:
            experiment._id(request[name])
        elif request[name] is not None:
            raise ValueError('invalid_operation_identity')
    return request


def operation_materialization(value):
    """The real input of an operation, kept apart from solver bundles and Trial manifests."""
    built = experiment._freeze(value)
    if type(built) is not dict or set(built) != _MATERIALIZATION_KEYS:
        raise ValueError('invalid_operation_materialization')
    brain = built['brain_id']
    sound = (
        type(built['version']) is int
        and built['version'] in (1, 2)
        and built['learning_origin'] == 'compose'
        and _bounded_text(brain, 1000)
        and '\x00' not in brain
        and type(built['data']) is dict
    )
    if not sound:
        raise ValueError('invalid_operation_materialization')
    experiment._id(built['operation_id'])
    experiment._digest(built['engine_config_hash'])
    request = operation_request(built['request'])
    if request['kind'] == 'compose' and built['version'] != 2:
        raise ValueError('compose_native_input2_required')
    payload = built['data']
    if store._hash(payload) != request['input_hash']:
        raise ValueError('operation_input_changed')
    if MAX_ASSET_BYTES < len(store._json(payload).encode('utf-8')):
        raise ValueError('operation_input_too_large')
    import evidence_store

    if evidence_store.redact(built) != built:
        raise ValueError('operation_input_contains_credentials')
    return built


def _error_fields(packet):
    for name in ('reason', 'error_type'):
        if not _bounded_text(packet.get(name), 1000):
            raise ValueError('invalid_operation_worker_packet')
    return _ERROR_KEYS


def _event_fields(packet, kind):
    """The field set of a non-error packet, after checking its identity and its own extras."""
    if type(kind) is not str or kind not in _PACKET_EXTRAS:
        raise ValueError('invalid_operation_worker_packet')
    experiment._id(packet.get('operation_id'))
    experiment._digest(packet.get('input_hash'))
    attempt = packet.get('attempt')
    known = (
        type(attempt) is int
        and attempt in (1, 2)
        and (packet.get('role'), packet.get('purpose')) in _ROLES.values()
    )
    if not known:
        raise ValueError('invalid_operation_worker_identity')
    if kind == 'worker_ready':
        experiment._digest(packet.get('capability_hash'))
    elif kind == 'engine_event':
        event = packet.get('event')
        named = type(event) is dict and _bounded_text(event.get('type'), 128)
        if not named:
            raise ValueError('invalid_operation_engine_event')
    elif kind == 'worker_complete' and type(packet.get('tool_denials')) is not list:
        raise ValueError('invalid_operation_worker_packet')
    return _PACKET_BASE | _PACKET_EXTRAS[kind]


def operation_packet(value):
    """A bounded envelope from the real worker; native event payloads stay raw evidence."""
    packet = experiment._freeze(value)
    if type(packet) is not dict:
        raise ValueError('invalid_operation_worker_packet')
    kind = packet.get('type')
    if kind == 'worker_error':
        fields = _error_fields(packet)
    else:
        fields = _event_fields(packet, kind)
    version = packet.get('version')
    sequence = packet.get('sequence')
    framed = (
        set(packet) == fields
        and type(version) is int
        and version == 1
        and type(sequence) is int
        and 0 < sequence < 2**63
    )
    if not framed:
        raise ValueError('invalid_operation_worker_packet')
    encoded = store._json(packet).encode('utf-8')
    if 8 * MAX_ASSET_BYTES < len(encoded):
        raise ValueError('operation_worker_packet_too_large')
    return packet, encoded
