"""The closed grammar of the private startup message and wire packets. No I/O, no execution rights.

The host is the one that authenticates the source, runtime, environment and retained incarnations.
This module only checks that values are serialised within bounds and bound to the right worker.
What a dispatch proof means, where a socket really came from, phase order and durable ACK
authority stay the consumers' job. Guardian metadata never travels over this private channel.

Every rejection is the same `ValueError('invalid_private_native_protocol')`, so a caller learns
that a message is invalid but never which rule it broke.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import struct

MAX_PRIVATE_BYTES = 8 * 1024 * 1024
_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
_ENV_PATHS = frozenset(
    (
        'PATH',
        'HOME',
        'USERPROFILE',
        'TEMP',
        'TMP',
        'NAOTA_STATE_DIR',
        'BRAINS_DIR',
        'OBSIDIAN_VAULT_PATH',
        'BRAIN_PATH',
        'SOURCES_PATH',
        'APPDATA',
        'LOCALAPPDATA',
    )
)
_ENV_FIXED = {
    'ENABLE_TOOL_SEARCH': 'false',
    'DISABLE_TELEMETRY': '1',
    'DISABLE_ERROR_REPORTING': '1',
    'DISABLE_NON_ESSENTIAL_MODEL_CALLS': '1',
    'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
    'PYTHONIOENCODING': 'utf-8',
}
_ENV_OPTIONAL = frozenset(('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT'))
_ENV_REQUIRED = _ENV_PATHS | _ENV_FIXED.keys()
_ENV_ALLOWED = _ENV_REQUIRED | _ENV_OPTIONAL

_KINDS = ('trial', 'operation', 'preflight')
_HEX64 = re.compile('[0-9a-f]{64}')
_SAFE_ID = re.compile('[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}')
_ERROR_TYPE = re.compile('[A-Za-z_][A-Za-z0-9_]{0,127}')
_OPERATION_ROLES = (
    ('improver', 'improve_propose'),
    ('semantic_reviewer', 'improve_evaluate'),
    ('composer', 'improve_compose'),
)
_STARTUP_FIELDS = {
    'version',
    'type',
    'kind',
    'launch_nonce',
    'worker_pid',
    'worker_birth',
    'private_share',
    'images',
    'request',
    'environment',
}
_BINDING_FIELDS = {'kind', 'launch_nonce', 'worker_pid', 'worker_birth', 'identity', 'invocations'}
_WORKER_STAMP = ('launch_nonce', 'worker_pid', 'worker_birth')
_PACKET_FIELDS = {'version', 'sequence', *_WORKER_STAMP, 'body'}
_RUNTIME_FIELDS = {
    'platform',
    'cli_hash',
    'sdk_version',
    'profile_hash',
    'managed_policy',
    'cli_version',
    'auth',
}
_MAX_NODES = 131072
_MAX_DEPTH = 32
_INT_BOUND = 1 << 64
_OPEN, _CLOSE, _QUOTE, _BACKSLASH = (123, 91), (125, 93), 34, 92


def _invalid():
    raise ValueError('invalid_private_native_protocol')


def _require(condition) -> None:
    if not condition:
        _invalid()


def _is(value, kind, expected) -> bool:
    """Exactly of builtin type `kind` (never a subclass) and equal to `expected`."""
    return type(value) is kind and value == expected


# ---------------------------------------------------------------- scalar rules


def _fields(value, fields):
    """`value` is a plain dict with exactly these string keys."""
    _require(
        type(value) is dict and all(type(key) is str for key in value) and set(value) == set(fields)
    )


def _text(value, maximum=32768):
    _require(type(value) is str and 0 < len(value) <= maximum and '\x00' not in value)


def _digest(value):
    _require(type(value) is str and _HEX64.fullmatch(value) is not None)


def _uint(value, bits=64):
    _require(type(value) is int and 0 < value < (1 << bits))


def _tree(value, depth=0, budget=None):
    """Only plain JSON builtins, bounded in depth, size and node count.

    The exact `type()` checks matter: a builtin subclass could carry equality hooks that a copy
    would silently drop, so it is refused before anything is copied.
    """
    if budget is None:
        budget = [_MAX_NODES]
    budget[0] -= 1
    _require(depth <= _MAX_DEPTH and budget[0] >= 0)
    kind = type(value)
    if kind is dict:
        _require(all(type(key) is str for key in value))
        for key, item in value.items():
            _require(len(key) <= 32768)
            _tree(item, depth + 1, budget)
    elif kind is list:
        for item in value:
            _tree(item, depth + 1, budget)
    elif kind is str:
        _require(len(value) <= MAX_PRIVATE_BYTES)
    elif kind is int:
        _require(-_INT_BOUND < value < _INT_BOUND)
    elif kind is float:
        _require(math.isfinite(value))
    else:
        _require(value is None or kind is bool)


# ---------------------------------------------------------------- canonical JSON


def _canonical(value):
    """The one accepted byte form: sorted keys, no spaces, UTF-8, no NaN."""
    _tree(value)
    try:
        text = json.dumps(
            value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False
        )
        raw = text.encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _invalid()
    _require(0 < len(raw) <= MAX_PRIVATE_BYTES)
    return raw


def _check_nesting(raw: bytes) -> None:
    """Bound the structural depth BEFORE the recursive JSON decoder sees the bytes."""
    in_string = after_backslash = False
    depth = 0
    for byte in raw:
        if in_string:
            if after_backslash:
                after_backslash = False
            elif byte == _BACKSLASH:
                after_backslash = True
            elif byte == _QUOTE:
                in_string = False
            continue
        if byte == _QUOTE:
            in_string = True
        elif byte in _OPEN:
            depth += 1
            _require(depth <= _MAX_DEPTH + 1)
        elif byte in _CLOSE:
            depth -= 1
            _require(depth >= 0)
    _require(not in_string and not depth)


def _unique_object(items):
    result = {}
    for key, value in items:
        _require(key not in result)
        result[key] = value
    return result


def _bounded_int(text):
    _require(len(text.lstrip('-')) <= 20)
    return int(text)


def _no_constant(_name):
    _invalid()


def _parse(raw):
    """Decode canonical bytes; anything that would not re-encode to the same bytes is refused."""
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_PRIVATE_BYTES)
    _check_nesting(raw)
    try:
        result = json.loads(
            raw.decode('utf-8'),
            object_pairs_hook=_unique_object,
            parse_int=_bounded_int,
            parse_constant=_no_constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        _invalid()
    _require(_canonical(result) == raw)
    return result


# ---------------------------------------------------------------- shared pieces


def _share(value):
    """A canonical, non-empty base64 string."""
    _text(value, 4096)
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        _invalid()
    _require(decoded and base64.b64encode(decoded).decode('ascii') == value)


def _identity(kind, receipt):
    """The identity fields of a trial or operation receipt, checked."""
    if kind == 'trial':
        keys = ('trial_id', 'attempt', 'input_hash')
    else:
        keys = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
    _require(type(receipt) is dict and all(key in receipt for key in keys))
    identity = {key: receipt[key] for key in keys}
    _digest(identity['input_hash'])
    subject = identity['trial_id' if kind == 'trial' else 'operation_id']
    _require(type(subject) is str and _SAFE_ID.fullmatch(subject) is not None)
    attempt = identity['attempt']
    _require(type(attempt) is int and 1 <= attempt < (1 << 63))
    if kind == 'operation':
        role_pair = (identity['role'], identity['purpose'])
        _require(attempt in (1, 2) and role_pair in _OPERATION_ROLES)
    return identity


def _invocations(kind, values, *, shares):
    """One entry per expected purpose, in order, each with its own nonce (and share when sent)."""
    purposes = _PURPOSES[:2] if kind == 'preflight' else _PURPOSES
    _require(type(values) is list and len(values) == len(purposes))
    expected_fields = {'purpose', 'nonce', 'share'} if shares else {'purpose', 'nonce'}
    seen = set()
    for purpose, item in zip(purposes, values):
        _fields(item, expected_fields)
        _require(_is(item['purpose'], str, purpose))
        _digest(item['nonce'])
        _require(item['nonce'] not in seen)
        seen.add(item['nonce'])
        if shares:
            _share(item['share'])


# ---------------------------------------------------------------- startup2


def _startup_request(kind, request):
    if kind == 'preflight':
        _fields(request, {'version', 'config_pin'})
    else:
        _fields(request, {'version', 'config_pin', 'workspace_root', 'receipt', 'capability_hash'})
    _require(_is(request['version'], int, 1) and type(request['config_pin']) is dict)
    if kind != 'preflight':
        _text(request['workspace_root'])
        _digest(request['capability_hash'])
        _identity(kind, request['receipt'])


def _startup_environment(environment):
    """Every required variable, nothing outside the allowed set, fixed values unchanged."""
    _require(
        type(environment) is dict
        and _ENV_REQUIRED <= environment.keys()
        and environment.keys() <= _ENV_ALLOWED
    )
    for key, item in environment.items():
        _text(item)
        _require(key not in _ENV_FIXED or item == _ENV_FIXED[key])


def validate_startup2(value):
    _tree(value)
    _fields(value, _STARTUP_FIELDS)
    kind = value['kind']
    _require(
        _is(value['version'], int, 2)
        and _is(value['type'], str, 'startup2')
        and type(kind) is str
        and kind in _KINDS
    )
    _digest(value['launch_nonce'])
    _uint(value['worker_pid'], 32)
    _uint(value['worker_birth'])
    _share(value['private_share'])
    _invocations(kind, value['images'], shares=True)
    _startup_request(kind, value['request'])
    _startup_environment(value['environment'])
    return _parse(_canonical(value))


def encode_startup2(value):
    raw = _canonical(validate_startup2(value)) + b'\n'
    _require(len(raw) <= MAX_PRIVATE_BYTES)
    return raw


def decode_startup2(raw):
    _require(type(raw) is bytes and raw.endswith(b'\n') and len(raw) <= MAX_PRIVATE_BYTES)
    return validate_startup2(_parse(raw[:-1]))


def worker_binding(startup):
    """What every later packet must match: the worker stamp, its identity and its invocations."""
    value = validate_startup2(startup)
    kind = value['kind']
    binding = {key: value[key] for key in ('kind', *_WORKER_STAMP)}
    binding['identity'] = (
        {} if kind == 'preflight' else _identity(kind, value['request']['receipt'])
    )
    binding['invocations'] = [
        {'purpose': item['purpose'], 'nonce': item['nonce']} for item in value['images']
    ]
    return binding


def _binding(value):
    _tree(value)
    _fields(value, _BINDING_FIELDS)
    kind = value['kind']
    _require(type(kind) is str and kind in _KINDS)
    _digest(value['launch_nonce'])
    _uint(value['worker_pid'], 32)
    _uint(value['worker_birth'])
    _invocations(kind, value['invocations'], shares=False)
    if kind == 'preflight':
        _fields(value['identity'], set())
        return
    identity = _identity(kind, value['identity'])
    _fields(value['identity'], identity.keys())


# ---------------------------------------------------------------- packet bodies


def _worker_error(body, kind):
    _fields(body, {'type', 'reason', 'error_type'})
    error_type = body['error_type']
    _require(
        _is(body['reason'], str, kind + '_worker_failed')
        and type(error_type) is str
        and _ERROR_TYPE.fullmatch(error_type) is not None
    )


def _dispatch_observed(body, binding):
    _fields(
        body,
        {'type', 'purpose', 'nonce', 'native_pid', 'native_birth', 'dispatch_hash', 'dispatch'},
    )
    purpose, nonce = body['purpose'], body['nonce']
    _require(type(purpose) is str and type(nonce) is str)
    _require(
        any(
            item['purpose'] == purpose and item['nonce'] == nonce for item in binding['invocations']
        )
    )
    _uint(body['native_pid'], 32)
    _uint(body['native_birth'])
    _digest(body['dispatch_hash'])
    dispatch = body['dispatch']
    _require(type(dispatch) is dict)
    _require(body['dispatch_hash'] == hashlib.sha256(_canonical(dispatch)).hexdigest())


def _preflight_complete(body, kind):
    _require(kind == 'preflight')
    _fields(body, {'type', 'runtime'})
    runtime = body['runtime']
    _fields(runtime, _RUNTIME_FIELDS)
    _require(_is(runtime['platform'], str, 'win32'))
    _digest(runtime['cli_hash'])
    _digest(runtime['profile_hash'])
    _text(runtime['sdk_version'], 128)
    _text(runtime['cli_version'], 128)
    policy = runtime['managed_policy']
    _require(type(policy) is str and policy in ('absent', 'present', 'unknown'))
    auth = runtime['auth']
    _fields(auth, {'logged_in', 'method', 'provider', 'plan'})
    _require(type(auth['logged_in']) is bool)
    for key in ('method', 'provider', 'plan'):
        if auth[key] is not None:
            _text(auth[key], 128)


def _role_event(body, kind, identity, purpose):
    """A worker packet that carries the attempt identity (ready, start, events, completion)."""
    extras = {
        'worker_ready': {'capability_hash'},
        'engine_start_requested': set(),
        'engine_event': {'event'},
        'worker_complete': {'fixture_events', 'tool_denials'}
        if kind == 'trial'
        else {'tool_denials'},
    }
    if kind == 'trial':
        extras['fixture_event'] = {'event'}
    _require(kind != 'preflight' and purpose in extras)
    _fields(body, {'type', *identity, *extras[purpose]})
    if purpose == 'worker_ready':
        _digest(body['capability_hash'])
    elif purpose in ('engine_event', 'fixture_event'):
        event = body['event']
        _require(type(event) is dict)
        _require(purpose != 'engine_event' or type(event.get('type')) is str)
    elif purpose == 'worker_complete':
        _require(type(body['tool_denials']) is list)
        _require(kind != 'trial' or type(body['fixture_events']) is list)


def _body(body, binding, direction):
    _require(type(body) is dict and type(body.get('type')) is str)
    kind, identity, purpose = binding['kind'], binding['identity'], body['type']
    if direction == 'host':
        _require(purpose == 'engine_start_ack' and kind != 'preflight')
        _fields(body, {'type', *identity})
    elif purpose == 'endpoints_adopted':
        _fields(body, {'type'})
        return
    elif purpose == 'worker_error':
        _worker_error(body, kind)
        return
    elif purpose == 'dispatch_observed':
        _dispatch_observed(body, binding)
        return
    elif purpose == 'preflight_complete':
        _preflight_complete(body, kind)
        return
    else:
        _role_event(body, kind, identity, purpose)
    # Packets that carry the identity must repeat it exactly, type included.
    for key, expected in identity.items():
        _require(type(body[key]) is type(expected) and body[key] == expected)


# ---------------------------------------------------------------- packet2


def validate_private_packet2(value, *, binding, direction, expected_sequence):
    _binding(binding)
    _tree(value)
    _require(type(direction) is str and direction in ('worker', 'host'))
    _uint(expected_sequence, 63)
    _fields(value, _PACKET_FIELDS)
    _require(_is(value['version'], int, 2))
    _uint(value['sequence'], 63)
    _require(value['sequence'] == expected_sequence)
    for key in _WORKER_STAMP:
        _require(type(value[key]) is type(binding[key]) and value[key] == binding[key])
    _body(value['body'], binding, direction)
    return _parse(_canonical(value))


def encode_private_packet2(value, *, binding, direction, expected_sequence):
    checked = validate_private_packet2(
        value, binding=binding, direction=direction, expected_sequence=expected_sequence
    )
    raw = _canonical(checked)
    return struct.pack('!I', len(raw)) + raw


def decode_private_packet2(frame, *, binding, direction, expected_sequence):
    _require(type(frame) is bytes and len(frame) >= 4)
    (size,) = struct.unpack('!I', frame[:4])
    _require(0 < size <= MAX_PRIVATE_BYTES and len(frame) == size + 4)
    return validate_private_packet2(
        _parse(frame[4:]), binding=binding, direction=direction, expected_sequence=expected_sequence
    )
