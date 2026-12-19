"""Shape checks for the owner's trial API bodies: pure data, no authority, storage or engine.

The HTTP layer authenticates and authorizes first, then hands bodies here. The 300 second
timeout bounds one technical attempt; it is not a money or quality budget. Private answers are
data, so no error raised here ever quotes them.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from contextlib import contextmanager

from starlette.requests import Request

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES

MAX_BODY_BYTES = 2 * MAX_ASSET_BYTES
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 100_000
MAX_TIMEOUT_SECONDS = 300
_INT64_LIMIT = 2**63
_LARGEST_INT = _INT64_LIMIT - 1

_CONTRACT_FIELDS = {'objective', 'output', 'criteria', 'primary_metric', 'unknown_conditions'}
_TRIAL_IDS = (
    'experiment_id',
    'contract_id',
    'case_set_id',
    'case_id',
    'base_bundle_id',
    'candidate_bundle_id',
)
# The fields each operation accepts besides `event_key`.
_FIELDS_BY_OPERATION = {
    'create_context': frozenset({'surface', 'target_ids', 'source_selections'}),
    'revoke_context': frozenset({'expected_generation'}),
    'capture_snapshot': frozenset({'source_ref'}),
    'create_contract': _CONTRACT_FIELDS,
    'create_case_set': frozenset({'contract_id', 'seed', 'cases'}),
    'create_bundle': frozenset({'revision_ids'}),
    'start_trial': frozenset(
        {*_TRIAL_IDS, 'variant', 'repeat', 'timeout_seconds', 'expected_context_generation'}
    ),
    'cancel_trial': frozenset({'expected_generation'}),
    'recover_trials': frozenset(),
    'record_owner_decision': frozenset(
        {'criterion_id', 'verdict', 'output_hash', 'contract_hash', 'expected_generation'}
    ),
    'reevaluate': frozenset({'expected_generation'}),
}

_PUBLIC_CODES = frozenset(
    {
        'invalid_trial_request',
        'trial_request_too_large',
        'trial_request_unavailable',
        'trial_checker_unavailable',
    }
)
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')
_CHECKER_KINDS = ('host_checker', 'command_ok')
_CHECKER_ENTRY_KEYS = {'version', 'hash', 'check'}
_SPLITS = ('tuning', 'qualification', 'regression')

# Byte values the depth scan cares about.
_QUOTE, _BACKSLASH = 34, 92
_OPENERS, _CLOSERS = (91, 123), (93, 125)

# Errors a malformed body can raise while being checked, and errors that mean the host itself
# could not answer.
_SHAPE_ERRORS = (ValueError, TypeError, KeyError, OverflowError, UnicodeError, RecursionError)
_HOST_ERRORS = (OSError, RuntimeError)
# What json decoding can raise on a malformed body (KeyError cannot happen there).
_DECODE_ERRORS = (ValueError, TypeError, OverflowError, UnicodeError, RecursionError)


class TrialRequestError(ValueError):
    """The only errors allowed to cross the HTTP boundary, each with a fixed public code."""

    def __init__(self, code='invalid_trial_request'):
        self.code = code if code in _PUBLIC_CODES else 'invalid_trial_request'
        self.status_code = {'trial_request_too_large': 413}.get(self.code, 400)
        super().__init__(self.code)


def _reject():
    raise TrialRequestError()


@contextmanager
def _public_errors(malformed, unavailable=_HOST_ERRORS):
    """Turn whatever the block raises into a TrialRequestError with a public code only.

    `malformed` errors become invalid_trial_request, `unavailable` ones
    trial_request_unavailable; a TrialRequestError passes through untouched."""
    try:
        yield
    except TrialRequestError:
        raise
    except malformed:
        raise TrialRequestError() from None
    except unavailable:
        raise TrialRequestError('trial_request_unavailable') from None


def _unique_pairs(pairs):
    """object_pairs_hook: an object that repeats a key is rejected."""
    seen = {}
    for name, item in pairs:
        if name in seen:
            _reject()
        seen[name] = item
    return seen


def _finite_float(text):
    number = float(text)
    if math.isfinite(number):
        return number
    _reject()


def _depth(body):
    """Refuse nesting past MAX_JSON_DEPTH before the recursive decoder ever sees the bytes.

    Brackets inside strings do not count; a backslash escapes the next byte of a string."""
    nesting = 0
    in_string = escaping = False
    for byte in body:
        if in_string:
            if escaping:
                escaping = False
            elif byte == _BACKSLASH:
                escaping = True
            elif byte == _QUOTE:
                in_string = False
            continue
        if byte == _QUOTE:
            in_string = True
        elif byte in _OPENERS:
            nesting += 1
            if nesting > MAX_JSON_DEPTH:
                _reject()
        elif byte in _CLOSERS:
            nesting -= 1


def _json_tree(tree):
    """Refuse a decoded tree that is too deep or too large, or holds anything but plain JSON."""
    remaining = [MAX_JSON_NODES]

    def walk(node, level):
        remaining[0] -= 1
        if level > MAX_JSON_DEPTH or remaining[0] < 0:
            _reject()
        kind = type(node)
        if kind is dict:
            for name, child in node.items():
                if type(name) is not str:
                    _reject()
                walk(name, level + 1)
                walk(child, level + 1)
        elif kind is list:
            for child in node:
                walk(child, level + 1)
        elif kind is str:
            node.encode('utf-8', errors='strict')
        elif kind is float:
            if not math.isfinite(node):
                _reject()
        elif node is not None and kind not in (bool, int):
            _reject()

    walk(tree, 0)


def _integer(value, low=1, high=_LARGEST_INT):
    if type(value) is int and low <= value <= high:
        return
    _reject()


def _id(candidate):
    if type(candidate) is str and IC._ID.fullmatch(candidate):
        return
    _reject()


def _bounded_list(candidate, maximum):
    """`candidate` itself, when it is a list of 1 to `maximum` items."""
    if type(candidate) is list and 1 <= len(candidate) <= maximum:
        return candidate
    _reject()


def _ids(candidate, maximum):
    identifiers = _bounded_list(candidate, maximum)
    for identifier in identifiers:
        _id(identifier)
    if len(identifiers) != len(set(identifiers)):
        _reject()


def _source_ref(ref):
    import improvement_trial_file_sources as file_sources

    IC._text(ref, 256)
    # Only the portable path and deny-policy check runs here; no source is read.
    file_sources._relative(ref)


def _surface(surface):
    IC._fields(surface, {'kind', 'session_id', 'language'})
    session = surface['session_id']
    well_formed = (
        surface['kind'] == 'dashboard'
        and type(session) is str
        and _SESSION_ID.fullmatch(session)
        and type(surface['language']) is str
    )
    if not well_formed:
        _reject()
    from lang_registry import LANGS

    if surface['language'] not in LANGS:
        _reject()


def _context(body):
    _surface(body['surface'])
    _ids(body['target_ids'], 20)
    selections = _bounded_list(body['source_selections'], 1000)
    import improvement_trial_file_sources as file_sources

    refs = set()
    for selection in selections:
        IC._fields(selection, {'source_ref', 'timezone', 'data_period', 'cutoff', 'schema'})
        ref = selection['source_ref']
        _source_ref(ref)
        if ref in refs:
            _reject()
        refs.add(ref)
        metadata = {name: item for name, item in selection.items() if name != 'source_ref'}
        metadata['freshness_policy'] = 'require_current_version'
        file_sources._metadata(metadata)


def _registry_pin(registry, checker_id):
    """(version, hash) for a checker the host registered; never runs the checker."""
    entry = registry.get(checker_id)
    usable = (
        isinstance(entry, Mapping)
        and set(entry) == _CHECKER_ENTRY_KEYS
        and callable(entry['check'])
    )
    if not usable:
        raise TrialRequestError('trial_checker_unavailable')
    version, digest = entry['version'], entry['hash']
    try:
        IC._text(version, 128)
        IC._digest(digest)
    except (TypeError, ValueError):
        raise TrialRequestError('trial_checker_unavailable') from None
    return version, digest


def _criterion(criterion, registry):
    IC._fields(criterion, {'id', 'category', 'critical', 'description', 'kind', 'config'})
    kind, config = criterion['kind'], criterion['config']
    if type(kind) is not str:
        _reject()
    if kind in _CHECKER_KINDS:
        IC._fields(config, {'checker_id'})
        checker_id = config['checker_id']
        IC._text(checker_id, 128)
        unpinned = registry is None
        pin = ('request-shape-only', '0' * 64) if unpinned else _registry_pin(registry, checker_id)
        criterion['config'] = {'checker_id': checker_id, 'version': pin[0], 'hash': pin[1]}
    elif type(config) is dict and 'path' in config:
        IC.output_path(config['path'])


def _contract(body, registry=None):
    """Check the public fields, then run the real full-contract validator on the result."""
    projected = IC._frozen({name: body[name] for name in _CONTRACT_FIELDS})
    for criterion in _bounded_list(projected['criteria'], 12):
        _criterion(criterion, registry)
    # The pin always comes from the host, never from the public JSON.
    import improvement_evaluation as evaluation

    projected.update(
        version=1, evaluator=dict(evaluation.EVALUATOR_PIN), output_hash_policy='raw_sha256'
    )
    # The full validator raises unless the projection is a complete, valid contract.
    IC._contract(projected)
    return projected


def _cases(body):
    _id(body['contract_id'])
    _integer(body['seed'], -_INT64_LIMIT, _LARGEST_INT)
    case_ids, family_keys = set(), set()
    for case in _bounded_list(body['cases'], 1000):
        IC._fields(case, {'id', 'family_key', 'split', 'task', 'snapshot_ids', 'answer'})
        _id(case['id'])
        IC._text(case['family_key'], 500)
        IC._text(case['task'], MAX_ASSET_BYTES)
        repeated = case['id'] in case_ids or case['family_key'] in family_keys
        if repeated or case['split'] not in _SPLITS:
            _reject()
        case_ids.add(case['id'])
        family_keys.add(case['family_key'])
        _ids(case['snapshot_ids'], 100)
        if len(IM._json(case['answer']).encode('utf-8')) > MAX_ASSET_BYTES:
            _reject()


def _trial_start(value):
    for name in _TRIAL_IDS:
        _id(value[name])
    if value['variant'] not in ('baseline', 'candidate'):
        _reject()
    _integer(value['repeat'], 1, 1_000_000)
    _integer(value['timeout_seconds'], 1, MAX_TIMEOUT_SECONDS)
    _integer(value['expected_context_generation'])


def _owner_decision(value):
    _id(value['criterion_id'])
    if value['verdict'] not in ('pass', 'fail', 'unknown'):
        _reject()
    IC._digest(value['output_hash'])
    IC._digest(value['contract_hash'])


_CHECKS_BY_OPERATION = {
    'create_context': _context,
    'capture_snapshot': lambda value: _source_ref(value['source_ref']),
    'create_contract': _contract,
    'create_case_set': _cases,
    'create_bundle': lambda value: _ids(value['revision_ids'], 100),
    'start_trial': _trial_start,
    'record_owner_decision': _owner_decision,
}


def _known_operation(operation) -> bool:
    return type(operation) is str and operation in _FIELDS_BY_OPERATION


def _valid_event_key(event_key) -> bool:
    return type(event_key) is str and 8 <= len(event_key) <= 160


def validate_body(value, operation):
    """Project a body onto the closed public schema of `operation`. Authorization is the
    caller's job, not this function's."""
    with _public_errors((*_SHAPE_ERRORS, PermissionError)):
        if not _known_operation(operation):
            _reject()
        _json_tree(value)
        IC._fields(value, {'event_key'} | _FIELDS_BY_OPERATION[operation])
        body = IC._frozen(value)
        if not _valid_event_key(body['event_key']):
            _reject()
        if 'expected_generation' in body:
            _integer(body['expected_generation'])
        check = _CHECKS_BY_OPERATION.get(operation)
        if check is not None:
            check(body)
        return body


def project_contract(value, *, checker_registry):
    """Pin each checker to what the trusted registry holds. Nothing is run, no command taken."""
    with _public_errors(_SHAPE_ERRORS):
        public = validate_body(value, 'create_contract')
        if isinstance(checker_registry, Mapping):
            return _contract(public, checker_registry)
        raise TrialRequestError('trial_checker_unavailable')


def _declared_too_large(length: str) -> bool:
    if not (length.isascii() and length.isdecimal()):
        _reject()
    return len(length.lstrip('0')) > 10 or int(length) > MAX_BODY_BYTES


async def _bounded_bytes(request) -> bytearray:
    """The body, refused as soon as it is known to pass MAX_BODY_BYTES, chunked or not."""
    body = bytearray()
    # Any ordinary failure while reading means the body is unavailable. Cancellation is a
    # BaseException, not an Exception, so it still propagates unchanged.
    with _public_errors((), unavailable=Exception):
        declared = request.headers.get('content-length')
        if declared is not None and _declared_too_large(declared):
            raise TrialRequestError('trial_request_too_large')
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise TrialRequestError('trial_request_too_large')
            body.extend(chunk)
    return body


async def read_json(request):
    """Decode a JSON body only after its size and nesting are known to be within bounds."""
    if not isinstance(request, Request):
        _reject()
    body = await _bounded_bytes(request)
    with _public_errors(_DECODE_ERRORS, unavailable=()):
        _depth(body)
        return json.loads(
            body.decode('utf-8', errors='strict'),
            object_pairs_hook=_unique_pairs,
            parse_constant=lambda _: _reject(),
            parse_float=_finite_float,
        )


async def parse_body(request, operation):
    if not _known_operation(operation):
        _reject()
    decoded = await read_json(request)
    return validate_body(decoded, operation)
