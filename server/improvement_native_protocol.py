"""Grammar check for the private startup message and the wire packets. Pure: no I/O, no rights.

Authenticating the source, runtime, environment and retained incarnations is the host's job.
Here we only make sure each value is serialised within bounds and tied to the right worker; what
a dispatch proof means, where a socket came from, phase order and durable ACK authority are left
to the callers. Guardian metadata is never sent over this private channel.

Any failure raises the single `ValueError('invalid_private_native_protocol')`: a caller can tell a
message is bad, never which rule it broke.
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
_ENV_OPTIONAL = frozenset({'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT'})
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
_WORKER_STAMP = ('launch_nonce', 'worker_pid', 'worker_birth')
_STARTUP_FIELDS = {
    'version',
    'type',
    'kind',
    *_WORKER_STAMP,
    'private_share',
    'images',
    'request',
    'environment',
}
_BINDING_FIELDS = {'kind', *_WORKER_STAMP, 'identity', 'invocations'}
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
_IDENTITY_KEYS = {
    'trial': ('trial_id', 'attempt', 'input_hash'),
    'operation': ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
}
_POLICY_STATES = ('absent', 'present', 'unknown')
_AUTH_TEXT_KEYS = ('method', 'provider', 'plan')
_MAX_NODES = 131072
_MAX_DEPTH = 32
_MAX_KEY = 32768
_INT_BOUND = 1 << 64
# Raw byte values the nesting scan looks for: '{' '[' open, '}' ']' close, '"' and '\'.
_OPENERS = frozenset(b'{[')
_CLOSERS = frozenset(b'}]')
_QUOTE_BYTE = ord('"')
_ESCAPE_BYTE = ord('\\')


def _invalid():
    raise ValueError('invalid_private_native_protocol')


def _require(condition) -> None:
    if condition:
        return
    _invalid()


def _is(value, kind, expected) -> bool:
    """True only for an exact builtin `kind` (subclasses refused) equal to `expected`."""
    return type(value) is kind and value == expected


# ==== Scalars ====


def _fields(value, fields):
    """`value` must be a plain dict whose string keys are exactly `fields`."""
    _require(
        type(value) is dict
        and all(type(name) is str for name in value)
        and set(value) == set(fields)
    )


def _text(value, maximum=32768):
    _require(type(value) is str and '\x00' not in value and 0 < len(value) <= maximum)


def _digest(value):
    _require(type(value) is str and bool(_HEX64.fullmatch(value)))


def _uint(value, bits=64):
    _require(type(value) is int and 0 < value < 2**bits)


def _scalar_fits(value, shape) -> bool:
    if shape is str:
        return len(value) <= MAX_PRIVATE_BYTES
    if shape is int:
        return -_INT_BOUND < value < _INT_BOUND
    if shape is float:
        return math.isfinite(value)
    return value is None or shape is bool


def _tree(value, depth=0, budget=None):
    """Accept plain JSON builtins only, with bounded depth, string size and node count.

    `type()` is compared exactly on purpose: a subclass of a builtin may override equality, and
    that behaviour would vanish in a copy, so such values are refused up front.
    """
    remaining = [_MAX_NODES] if budget is None else budget
    remaining[0] -= 1
    _require(remaining[0] >= 0 and depth <= _MAX_DEPTH)
    shape = type(value)
    if shape is dict:
        _require(all(type(name) is str and len(name) <= _MAX_KEY for name in value))
        children = value.values()
    elif shape is list:
        children = value
    else:
        _require(_scalar_fits(value, shape))
        return
    for child in children:
        _tree(child, depth + 1, remaining)


# ==== Canonical JSON ====


def _canonical(value):
    """The single accepted encoding: sorted keys, compact separators, UTF-8, no NaN."""
    _tree(value)
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')
        ).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _invalid()
    _require(0 < len(encoded) <= MAX_PRIVATE_BYTES)
    return encoded


def _check_nesting(raw: bytes) -> None:
    """Measure bracket depth with a byte scan, before the recursive decoder ever runs."""
    quoted = escaped = False
    level = 0
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == _ESCAPE_BYTE:
                escaped = True
            elif byte == _QUOTE_BYTE:
                quoted = False
        elif byte == _QUOTE_BYTE:
            quoted = True
        elif byte in _OPENERS:
            level += 1
            _require(level <= _MAX_DEPTH + 1)
        elif byte in _CLOSERS:
            level -= 1
            _require(level >= 0)
    _require(level == 0 and not quoted)


def _unique_object(items):
    built = {}
    for name, member in items:
        _require(name not in built)
        built[name] = member
    return built


def _bounded_int(text):
    magnitude = text.lstrip('-')
    _require(len(magnitude) <= 20)
    return int(text)


def _no_constant(_name):
    _invalid()


def _parse(raw):
    """Decode bytes that must already be canonical: a value that re-encodes differently fails."""
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_PRIVATE_BYTES)
    _check_nesting(raw)
    try:
        decoded = json.loads(
            raw.decode('utf-8'),
            parse_int=_bounded_int,
            parse_constant=_no_constant,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, UnicodeError, RecursionError):
        _invalid()
    _require(raw == _canonical(decoded))
    return decoded


# ==== Pieces shared by startup and packets ====


def _share(value):
    """A non-empty base64 string in its canonical spelling."""
    _text(value, 4096)
    try:
        blob = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        _invalid()
    _require(bool(blob) and value == base64.b64encode(blob).decode('ascii'))


def _identity(kind, receipt):
    """Pick and check the identity fields of a trial or operation receipt."""
    keys = _IDENTITY_KEYS['trial' if kind == 'trial' else 'operation']
    _require(type(receipt) is dict and all(name in receipt for name in keys))
    picked = {name: receipt[name] for name in keys}
    _digest(picked['input_hash'])
    owner_id = picked[keys[0]]
    _require(type(owner_id) is str and _SAFE_ID.fullmatch(owner_id) is not None)
    attempt = picked['attempt']
    _require(type(attempt) is int and 1 <= attempt < 2**63)
    if kind == 'operation':
        _require(attempt in (1, 2) and (picked['role'], picked['purpose']) in _OPERATION_ROLES)
    return picked


def _invocations(kind, values, *, shares):
    """Exactly one entry per expected purpose, in order, nonces all distinct, shares when sent."""
    expected = _PURPOSES[:2] if kind == 'preflight' else _PURPOSES
    _require(type(values) is list and len(values) == len(expected))
    shape = {'purpose', 'nonce', 'share'} if shares else {'purpose', 'nonce'}
    used_nonces = set()
    for position, entry in enumerate(values):
        _fields(entry, shape)
        _require(_is(entry['purpose'], str, expected[position]))
        nonce = entry['nonce']
        _digest(nonce)
        _require(nonce not in used_nonces)
        used_nonces.add(nonce)
        if shares:
            _share(entry['share'])


def _worker_stamp(value) -> None:
    _digest(value['launch_nonce'])
    _uint(value['worker_pid'], 32)
    _uint(value['worker_birth'])


# ==== startup2 ====


def _startup_request(kind, request):
    preflight = kind == 'preflight'
    shape = {'version', 'config_pin'}
    if not preflight:
        shape |= {'workspace_root', 'receipt', 'capability_hash'}
    _fields(request, shape)
    _require(_is(request['version'], int, 1) and type(request['config_pin']) is dict)
    if preflight:
        return
    _text(request['workspace_root'])
    _digest(request['capability_hash'])
    _identity(kind, request['receipt'])


def _startup_environment(environment):
    """All required names present, none beyond the allowed set, fixed values untouched."""
    _require(type(environment) is dict)
    names = environment.keys()
    _require(names >= _ENV_REQUIRED and names <= _ENV_ALLOWED)
    for name, setting in environment.items():
        _text(setting)
        _require(_ENV_FIXED.get(name, setting) == setting)


def validate_startup2(value):
    _tree(value)
    _fields(value, _STARTUP_FIELDS)
    kind = value['kind']
    _require(_is(value['version'], int, 2) and _is(value['type'], str, 'startup2'))
    _require(type(kind) is str and kind in _KINDS)
    _worker_stamp(value)
    _share(value['private_share'])
    _invocations(kind, value['images'], shares=True)
    _startup_request(kind, value['request'])
    _startup_environment(value['environment'])
    return _parse(_canonical(value))


def encode_startup2(value):
    line = _canonical(validate_startup2(value)) + b'\n'
    _require(len(line) <= MAX_PRIVATE_BYTES)
    return line


def decode_startup2(raw):
    _require(type(raw) is bytes and len(raw) <= MAX_PRIVATE_BYTES and raw[-1:] == b'\n')
    return validate_startup2(_parse(raw[:-1]))


def worker_binding(startup):
    """The fixed facts every later packet is checked against: stamp, identity, invocations."""
    checked = validate_startup2(startup)
    kind = checked['kind']
    if kind == 'preflight':
        identity = {}
    else:
        identity = _identity(kind, checked['request']['receipt'])
    bound = {'kind': kind}
    bound.update((name, checked[name]) for name in _WORKER_STAMP)
    bound['identity'] = identity
    bound['invocations'] = [
        {'purpose': entry['purpose'], 'nonce': entry['nonce']} for entry in checked['images']
    ]
    return bound


def _binding(value):
    _tree(value)
    _fields(value, _BINDING_FIELDS)
    kind = value['kind']
    _require(type(kind) is str and kind in _KINDS)
    _worker_stamp(value)
    _invocations(kind, value['invocations'], shares=False)
    if kind == 'preflight':
        expected_keys = set()
    else:
        expected_keys = _identity(kind, value['identity']).keys()
    _fields(value['identity'], expected_keys)


# ==== Packet bodies ====


def _worker_error(body, kind):
    _fields(body, {'type', 'reason', 'error_type'})
    _require(_is(body['reason'], str, f'{kind}_worker_failed'))
    error_name = body['error_type']
    _require(type(error_name) is str and _ERROR_TYPE.fullmatch(error_name) is not None)


def _dispatch_observed(body, binding):
    _fields(
        body,
        {'type', 'purpose', 'nonce', 'native_pid', 'native_birth', 'dispatch_hash', 'dispatch'},
    )
    pair = (body['purpose'], body['nonce'])
    _require(type(pair[0]) is str and type(pair[1]) is str)
    known = {(entry['purpose'], entry['nonce']) for entry in binding['invocations']}
    _require(pair in known)
    _uint(body['native_pid'], 32)
    _uint(body['native_birth'])
    claimed = body['dispatch_hash']
    _digest(claimed)
    proof = body['dispatch']
    _require(type(proof) is dict)
    _require(hashlib.sha256(_canonical(proof)).hexdigest() == claimed)


def _preflight_complete(body, kind):
    _require(kind == 'preflight')
    _fields(body, {'type', 'runtime'})
    facts = body['runtime']
    _fields(facts, _RUNTIME_FIELDS)
    _require(_is(facts['platform'], str, 'win32'))
    for hashed in ('cli_hash', 'profile_hash'):
        _digest(facts[hashed])
    for versioned in ('sdk_version', 'cli_version'):
        _text(facts[versioned], 128)
    _require(type(facts['managed_policy']) is str and facts['managed_policy'] in _POLICY_STATES)
    login = facts['auth']
    _fields(login, {'logged_in', *_AUTH_TEXT_KEYS})
    _require(type(login['logged_in']) is bool)
    for name in _AUTH_TEXT_KEYS:
        if login[name] is not None:
            _text(login[name], 128)


def _role_extras(kind) -> dict:
    """Body fields, beyond type and identity, of each attempt-bound worker packet."""
    trial = kind == 'trial'
    extras = {
        'worker_ready': {'capability_hash'},
        'engine_start_requested': set(),
        'engine_event': {'event'},
        'worker_complete': {'fixture_events', 'tool_denials'} if trial else {'tool_denials'},
    }
    if trial:
        extras['fixture_event'] = {'event'}
    return extras


def _role_event(body, kind, identity, purpose):
    """Worker packets carrying the attempt identity: ready, start request, events, completion."""
    extras = _role_extras(kind)
    _require(kind != 'preflight' and purpose in extras)
    _fields(body, {'type', *identity, *extras[purpose]})
    if purpose == 'worker_ready':
        _digest(body['capability_hash'])
    elif purpose == 'worker_complete':
        _require(type(body['tool_denials']) is list)
        _require(kind != 'trial' or type(body['fixture_events']) is list)
    elif purpose in ('engine_event', 'fixture_event'):
        event = body['event']
        _require(type(event) is dict)
        _require(purpose == 'fixture_event' or type(event.get('type')) is str)


def _same_identity(body, identity) -> None:
    # An identity-bearing packet repeats every identity value exactly, type included.
    for name, expected in identity.items():
        _require(type(body[name]) is type(expected) and body[name] == expected)


def _body(body, binding, direction):
    _require(type(body) is dict and type(body.get('type')) is str)
    kind = binding['kind']
    identity = binding['identity']
    purpose = body['type']
    if direction == 'host':
        _require(purpose == 'engine_start_ack' and kind != 'preflight')
        _fields(body, {'type', *identity})
        _same_identity(body, identity)
        return
    if purpose == 'endpoints_adopted':
        _fields(body, {'type'})
    elif purpose == 'worker_error':
        _worker_error(body, kind)
    elif purpose == 'dispatch_observed':
        _dispatch_observed(body, binding)
    elif purpose == 'preflight_complete':
        _preflight_complete(body, kind)
    else:
        _role_event(body, kind, identity, purpose)
        _same_identity(body, identity)


# ==== packet2 ====


def validate_private_packet2(value, *, binding, direction, expected_sequence):
    _binding(binding)
    _tree(value)
    _require(type(direction) is str and direction in ('worker', 'host'))
    _uint(expected_sequence, 63)
    _fields(value, _PACKET_FIELDS)
    _require(_is(value['version'], int, 2))
    _uint(value['sequence'], 63)
    _require(value['sequence'] == expected_sequence)
    for name in _WORKER_STAMP:
        mine, bound = value[name], binding[name]
        _require(type(mine) is type(bound) and mine == bound)
    _body(value['body'], binding, direction)
    return _parse(_canonical(value))


def encode_private_packet2(value, *, binding, direction, expected_sequence):
    payload = _canonical(
        validate_private_packet2(
            value, binding=binding, direction=direction, expected_sequence=expected_sequence
        )
    )
    return struct.pack('!I', len(payload)) + payload


def decode_private_packet2(frame, *, binding, direction, expected_sequence):
    _require(type(frame) is bytes and len(frame) >= 4)
    declared = struct.unpack('!I', frame[:4])[0]
    _require(0 < declared <= MAX_PRIVATE_BYTES and len(frame) - 4 == declared)
    payload = _parse(frame[4:])
    return validate_private_packet2(
        payload, binding=binding, direction=direction, expected_sequence=expected_sequence
    )
