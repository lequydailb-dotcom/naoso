"""Grammar for the host's stored packet2 observations. It checks shape only and runs nothing.

- observation_binding(first_packet, *, kind, receipt) builds a lexical binding from the first
  guardian launch offer and the receipt identity.
- validate_observation2 returns a defensive copy of a valid observation.
- encode_observation2 / decode_observation2 store canonical UTF-8 JSON (no wire length prefix)
  and take the same binding and expected_sequence / expected_source_sequence keywords.

Left to the caller: authenticating the source, validating the stored workspace and receipt,
keeping per-source and global counters, tracking real peers and incarnations, and holding the
current lease. offer_hash is lexical; the raw capability offer is never kept. An image_observed
record is not an allow ACK, and nothing here infers phase order across sources, image
authorization, which section was loaded, or that anything ran natively.
"""

from __future__ import annotations

import hashlib
import json
import re

import improvement_native_protocol as _protocol

MAX_OBSERVATION_BYTES = _protocol.MAX_PRIVATE_BYTES

_KINDS = ('trial', 'operation')
_SOURCES = ('guardian', 'worker')
# Envelope fields that tie a packet to one launch of one worker.
_LAUNCH_FIELDS = ('launch_nonce', 'worker_pid', 'worker_birth')

_ENVELOPE_KEYS = frozenset(
    {
        'version',
        'sequence',
        'source',
        'source_sequence',
        'launch_nonce',
        'worker_pid',
        'worker_birth',
        'body',
    }
)
_OFFER_KEYS = frozenset(
    {
        'type',
        'worker_tid',
        'worker_thread_birth',
        'root_image',
        'bootstrap_count',
        'images',
        'offer_hash',
    }
)
_IMAGE_KEYS = frozenset(
    {
        'type',
        'purpose',
        'nonce',
        'native_pid',
        'native_birth',
        'native_tid',
        'native_thread_birth',
        'comparison',
        'source_worker_incarnation_verified',
        'exact_outer_job',
        'association_basis',
        'observation_hash',
    }
)
_UNKNOWN_FACETS = (
    'metadata_mutation_exclusion',
    'debug_event_origin',
    'loaded_image_identity',
    'comprehension',
)
_COMPARISON_KEYS = frozenset({'matches', 'selected', 'actual', 'proof_basis', *_UNKNOWN_FACETS})
_FILE_IDENTITY_KEYS = frozenset({'volume_serial_64', 'file_id_128', 'sha256', 'size'})
_FILE_ID = re.compile('[0-9a-f]{32}')
_MAX_IMAGE_SIZE = 512 * 1024 * 1024
_PROOF_BASIS = 'observed_borrowed_file_identity_and_reopened_sha256'
_ASSOCIATION_BASIS = 'qualified_worker_create_capture_and_guardian_object_checks'
_DRAIN_FLAGS = ('root_terminal', 'debug_exit', 'guards_closed')
_DRAIN_KEYS = frozenset({'type', 'job_active', 'reason', *_DRAIN_FLAGS})
_DRAIN_REASONS = ('completed', 'host_stop', 'image_denied', 'cancelled', 'refused')
_WIRE_FIELDS = ('version', *_LAUNCH_FIELDS, 'body')


def _invalid():
    raise ValueError('invalid_native_observation')


def _require(condition):
    if not condition:
        _invalid()


def _check_envelope(packet):
    _protocol._tree(packet)
    _protocol._fields(packet, _ENVELOPE_KEYS)
    version, source = packet['version'], packet['source']
    _require(type(version) is int and version == 2 and type(source) is str and source in _SOURCES)
    _protocol._uint(packet['sequence'], 63)
    _protocol._uint(packet['source_sequence'], 63)
    _protocol._digest(packet['launch_nonce'])
    _protocol._uint(packet['worker_pid'], 32)
    _protocol._uint(packet['worker_birth'])
    body = packet['body']
    _require(type(body) is dict and type(body.get('type')) is str)


def _check_binding(binding):
    _protocol._binding(binding)
    _require(binding['kind'] in _KINDS)
    nonce = binding['launch_nonce']
    _require(all(entry['nonce'] != nonce for entry in binding['invocations']))


def _check_file_identity(identity):
    _protocol._fields(identity, _FILE_IDENTITY_KEYS)
    _protocol._uint(identity['volume_serial_64'])
    _protocol._digest(identity['sha256'])
    file_id, size = identity['file_id_128'], identity['size']
    _require(
        type(file_id) is str
        and _FILE_ID.fullmatch(file_id) is not None
        and type(size) is int
        and 0 < size <= _MAX_IMAGE_SIZE
    )


def _check_comparison(record):
    _protocol._fields(record, _COMPARISON_KEYS)
    _require(type(record['matches']) is bool)
    _check_file_identity(record['selected'])
    _check_file_identity(record['actual'])
    _require(
        record['matches'] == (record['selected'] == record['actual'])
        and type(record['proof_basis']) is str
        and record['proof_basis'] == _PROOF_BASIS
        and all(
            type(record[facet]) is str and record[facet] == 'unknown' for facet in _UNKNOWN_FACETS
        )
    )


def _check_offer(body, *, kind, launch_nonce):
    _protocol._fields(body, _OFFER_KEYS)
    _protocol._uint(body['worker_tid'], 32)
    _protocol._uint(body['worker_thread_birth'])
    _protocol._digest(body['offer_hash'])
    _check_comparison(body['root_image'])
    _require(type(body['bootstrap_count']) is int and body['bootstrap_count'] == 1)
    _protocol._invocations(kind, body['images'], shares=False)
    _require(all(image['nonce'] != launch_nonce for image in body['images']))


def _launch_offer(packet, body, binding):
    _require(packet['sequence'] == 1 and packet['source_sequence'] == 1)
    _check_offer(body, kind=binding['kind'], launch_nonce=binding['launch_nonce'])
    _require(body['images'] == binding['invocations'])


def _stdio_sealed(packet, body, binding):
    _protocol._fields(body, {'type', 'all_data_pipes_closed'})
    _require(body['all_data_pipes_closed'] is True)


def _observation_hash(packet, body):
    """Hash of the guardian's own recipe: ASCII JSON of launch fields plus body, no sequences."""
    material = {name: packet[name] for name in _LAUNCH_FIELDS}
    for name, item in body.items():
        if name not in ('type', 'observation_hash'):
            material[name] = item
    # Storage uses UTF-8 JSON, but the guardian hashes ASCII-escaped JSON.
    encoded = json.dumps(
        material, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False
    ).encode('ascii')
    return hashlib.sha256(encoded).hexdigest()


def _image_observed(packet, body, binding):
    _protocol._fields(body, _IMAGE_KEYS)
    _check_comparison(body['comparison'])
    _protocol._digest(body['observation_hash'])
    purpose, nonce = body['purpose'], body['nonce']
    _require(
        type(purpose) is str
        and type(nonce) is str
        and any(
            entry['purpose'] == purpose and entry['nonce'] == nonce
            for entry in binding['invocations']
        )
        and body['source_worker_incarnation_verified'] is True
        and body['exact_outer_job'] is True
        and type(body['association_basis']) is str
        and body['association_basis'] == _ASSOCIATION_BASIS
    )
    _protocol._uint(body['native_pid'], 32)
    _protocol._uint(body['native_tid'], 32)
    _protocol._uint(body['native_birth'])
    _protocol._uint(body['native_thread_birth'])
    _require(_observation_hash(packet, body) == body['observation_hash'])


def _drained(packet, body, binding):
    _protocol._fields(body, _DRAIN_KEYS)
    _require(
        all(body[flag] is True for flag in _DRAIN_FLAGS)
        and type(body['job_active']) is int
        and body['job_active'] == 0
        and type(body['reason']) is str
        and body['reason'] in _DRAIN_REASONS
    )


_GUARDIAN_BODIES = {
    'launch_offer': _launch_offer,
    'stdio_sealed': _stdio_sealed,
    'image_observed': _image_observed,
    'drained': _drained,
}


def _check_guardian(packet, binding):
    body = packet['body']
    check = _GUARDIAN_BODIES.get(body['type'])
    if check is None:
        _invalid()
    check(packet, body, binding)


def observation_binding(first_packet, *, kind, receipt):
    """Binding (grammar and identity) taken from the first offer; it grants no peer authority."""
    _require(type(kind) is str and kind in _KINDS)
    _check_envelope(first_packet)
    _protocol._tree(receipt)
    _require(
        first_packet['sequence'] == 1
        and first_packet['source_sequence'] == 1
        and first_packet['source'] == 'guardian'
        and first_packet['body']['type'] == 'launch_offer'
    )
    _check_offer(first_packet['body'], kind=kind, launch_nonce=first_packet['launch_nonce'])
    binding = {name: first_packet[name] for name in _LAUNCH_FIELDS}
    binding['kind'] = kind
    binding['identity'] = _protocol._identity(kind, receipt)
    binding['invocations'] = first_packet['body']['images']
    validate_observation2(
        first_packet, binding=binding, expected_sequence=1, expected_source_sequence=1
    )
    return _protocol._parse(_protocol._canonical(binding))


def validate_observation2(value, *, binding, expected_sequence, expected_source_sequence):
    """Validate one observation against counters the caller tracks; phase order is not inferred."""
    _check_binding(binding)
    _check_envelope(value)
    _protocol._uint(expected_sequence, 63)
    _protocol._uint(expected_source_sequence, 63)
    _require(
        value['sequence'] == expected_sequence
        and value['source_sequence'] == expected_source_sequence
    )
    for name in _LAUNCH_FIELDS:
        _require(type(value[name]) is type(binding[name]) and value[name] == binding[name])
    if value['sequence'] == 1:
        _require(value['source'] == 'guardian' and value['body']['type'] == 'launch_offer')
    if value['source'] == 'guardian':
        _check_guardian(value, binding)
    else:
        wire = {name: value[name] for name in _WIRE_FIELDS}
        wire['sequence'] = value['source_sequence']
        _protocol.validate_private_packet2(
            wire, binding=binding, direction='worker', expected_sequence=expected_source_sequence
        )
    return _protocol._parse(_protocol._canonical(value))


def encode_observation2(value, *, binding, expected_sequence, expected_source_sequence):
    checked = validate_observation2(
        value,
        binding=binding,
        expected_sequence=expected_sequence,
        expected_source_sequence=expected_source_sequence,
    )
    return _protocol._canonical(checked)


def decode_observation2(raw, *, binding, expected_sequence, expected_source_sequence):
    return validate_observation2(
        _protocol._parse(raw),
        binding=binding,
        expected_sequence=expected_sequence,
        expected_source_sequence=expected_source_sequence,
    )
