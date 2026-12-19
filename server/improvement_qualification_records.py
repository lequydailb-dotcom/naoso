"""Authenticated history of the engineering (qualification) domain, kept in the encrypted M0 owner.

The run anchor a store expects is handed over by a trusted store factory, never read from model
or report JSON. In an anchored store a missing record fails closed. None of these records are
native provenance, permission to launch, production readiness or account authority.
"""

import contextlib
import hashlib
import importlib
import json
import math
import pathlib

import improvement_blobs as blobs
import improvement_native_protocol as protocol
import improvement_qualification_environment as environment
import improvement_store as IM

_RUN = 'native_qualification_session'
_ATTEMPT = 'native_qualification_attempt'
_RUN_KEY_PREFIX = 'native-qualification:'
_ATTEMPT_KEY_PREFIX = 'qualification-attempt:'
_SUBJECT_KINDS = ('trial', 'operation')
_MAX_QUERIES = 32
_MAX_RUN_SECONDS = 3600
_ROOT_CHARS = 4000
_SUBJECT_ID_CHARS = 160
_SCOPE_FIELDS = {
    'version',
    'domain',
    'account_ready',
    'run_nonce',
    'root',
    'brain_id',
    'pin_hash',
    'release_fingerprint',
    'review_hash',
    'endpoint',
    'maximum_queries',
    'created_at',
    'deadline_at',
}
_SCOPE_DIGESTS = ('run_nonce', 'pin_hash', 'release_fingerprint', 'review_hash')
_SCOPE_TIMES = ('created_at', 'deadline_at')
# Per subject kind: (subject table, attempts table, id column in the attempts table). Only these
# fixed names are ever placed into SQL text.
_TABLES = {
    'trial': ('improvement_trials', 'improvement_trial_attempts', 'trial_id'),
    'operation': ('improvement_operations', 'improvement_operation_attempts', 'operation_id'),
}


def _unavailable(ok, code):
    """AssetUnavailable(code) unless `ok`."""
    if not ok:
        raise blobs.AssetUnavailable(code)


def _invalid(ok, code):
    """ValueError(code) unless `ok`: the caller passed a malformed argument."""
    if not ok:
        raise ValueError(code)


def _is_version_one(value) -> bool:
    return type(value) is int and value == 1


def _read_record(assets, brain, envelope, *, expected_hash):
    """The canonical JSON stored at envelope['blob_hash'], checked against `expected_hash`."""
    protocol._digest(envelope['blob_hash'])
    data = assets.blobs.read(brain, envelope['blob_hash'])
    _unavailable(hashlib.sha256(data).hexdigest() == expected_hash, 'qualification_record_changed')
    decoded = protocol._parse(data)
    _unavailable(protocol._canonical(decoded) == data, 'qualification_record_changed')
    return decoded


def _has_events_table(connection) -> bool:
    found = connection.execute("SELECT 1 FROM sqlite_master WHERE name='improvement_events'")
    return found.fetchone() is not None


def _check_scope(assets, scope, brain):
    """Every field of a decoded run scope, including that the store lives under its root."""
    protocol._fields(scope, _SCOPE_FIELDS)
    queries = scope['maximum_queries']
    sound = (
        _is_version_one(scope['version'])
        and scope['domain'] == 'qualification'
        and scope['account_ready'] is False
        and scope['brain_id'] == brain
        and type(queries) is int
        and 1 <= queries <= _MAX_QUERIES
    )
    _unavailable(sound, 'qualification_run_changed')
    for field in _SCOPE_DIGESTS:
        protocol._digest(scope[field])
    environment._endpoint(scope['endpoint'])
    protocol._text(scope['root'], _ROOT_CHARS)
    for field in _SCOPE_TIMES:
        moment = scope[field]
        _unavailable(
            type(moment) in (int, float) and math.isfinite(moment), 'qualification_run_changed'
        )
    window = scope['deadline_at'] - scope['created_at']
    _unavailable(0 < window <= _MAX_RUN_SECONDS, 'qualification_run_changed')
    base = pathlib.Path(scope['root'])
    contained = (
        base.is_absolute()
        and '..' not in base.parts
        and str(base) == scope['root']
        and assets.store.path.is_relative_to(base)
        and assets.blobs.root.is_relative_to(base)
    )
    _unavailable(contained, 'qualification_store_changed')


def _unanchored(connection, brain, run_rows):
    """A store without an anchor must hold no qualification history at all."""
    attempts = connection.execute(
        'SELECT 1 FROM improvement_events WHERE brain_id=? AND '
        "(operation=? OR event_key LIKE 'qualification-attempt:%')",
        (brain, _ATTEMPT),
    ).fetchone()
    if run_rows or attempts:
        raise PermissionError('qualification_store_anchor_required')


def read_run(assets, principal, *, connection=None):
    """Authenticate cold history; a store with no such history stays an ordinary one (None)."""
    if type(assets) is not IM.ImprovementStore:
        raise TypeError('concrete_qualification_store_required')
    brain_id = IM._brain(principal)
    if connection is None:
        with contextlib.closing(assets.store._conn()) as reader:
            return read_run(assets, principal, connection=reader)
    anchor = assets.qualification_anchor
    if not _has_events_table(connection):
        _unavailable(anchor is None, 'qualification_run_unavailable')
        return None
    run_rows = list(
        connection.execute(
            'SELECT * FROM improvement_events WHERE brain_id=? AND '
            "(operation=? OR event_key LIKE 'native-qualification:%')",
            (brain_id, _RUN),
        )
    )
    if anchor is None:
        _unanchored(connection, brain_id, run_rows)
        return None
    protocol._digest(anchor)
    run_key = _RUN_KEY_PREFIX + anchor
    _unavailable(
        len(run_rows) == 1 and run_rows[0]['event_key'] == run_key,
        'qualification_run_unavailable',
    )
    envelope = assets._replay(connection, brain_id, run_key, _RUN, {'run_hash': anchor})
    protocol._fields(envelope, {'version', 'run_hash', 'blob_hash'})
    _unavailable(
        _is_version_one(envelope['version']) and envelope['run_hash'] == anchor,
        'qualification_run_changed',
    )
    scope = _read_record(assets, brain_id, envelope, expected_hash=anchor)
    _check_scope(assets, scope, brain_id)
    return scope


def require_product_store(assets, principal, *, connection=None):
    """Refuse an authenticated engineering store, even one that carries no report label."""
    engineering = read_run(assets, principal, connection=connection)
    if engineering is not None:
        raise PermissionError('non_product_execution_domain')


def _key(kind, subject_id, attempt):
    """The event key that links one attempt of one trial or operation into the run."""
    _invalid(type(kind) is str and kind in _SUBJECT_KINDS, 'invalid_qualification_subject')
    protocol._text(subject_id, _SUBJECT_ID_CHARS)
    _invalid(type(attempt) is int and 1 <= attempt < 2**63, 'invalid_qualification_attempt')
    return _ATTEMPT_KEY_PREFIX + IM._hash([kind, subject_id, attempt])


def _engine_pin(assets, connection, brain, kind, subject, request):
    """(engine config, experiment id, call purpose) for the subject of the attempt."""
    if kind != 'operation':
        return request['engine_config'], request['pins']['experiment_id'], 'improve_probe'
    # Imported only on this path, which is the only one that needs it.
    trial_records = importlib.import_module('improvement_trial_records')
    context = connection.execute(
        'SELECT * FROM improvement_trial_contexts WHERE id=? AND brain_id=?',
        (subject['context_id'], brain),
    ).fetchone()
    _unavailable(context is not None, 'qualification_context_unavailable')
    config = trial_records.HostContextRecords(assets)._decode(context)['engine_config']
    return config, subject['experiment_id'], subject['purpose']


def _check_workspace(workspace, attempt_row, id_column, subject_id, attempt, scope):
    names_this_attempt = (
        workspace.get(id_column) == subject_id
        and type(workspace.get('attempt')) is int
        and workspace['attempt'] == attempt
    )
    _unavailable(names_this_attempt, 'qualification_workspace_changed')
    materialized = attempt_row['materialization_hash']
    protocol._digest(materialized)
    _unavailable(
        materialized == workspace.get('input_hash'), 'qualification_materialization_changed'
    )
    location = pathlib.Path(workspace['path'])
    inside_run = (
        '..' not in location.parts
        and location.is_absolute()
        and location.is_relative_to(pathlib.Path(scope['root']))
    )
    _unavailable(inside_run, 'qualification_workspace_foreign')


def actual_binding(
    assets, principal, *, kind, subject_id, attempt, capability_hash, run_hash, connection
):
    """Authenticate the immutable joins against the SQL rows as they are, touching no live files."""
    _key(kind, subject_id, attempt)
    protocol._digest(capability_hash)
    protocol._digest(run_hash)
    brain = IM._brain(principal)
    subjects, attempts, id_column = _TABLES[kind]
    subject = connection.execute(
        f'SELECT * FROM {subjects} WHERE id=? AND brain_id=?', (subject_id, brain)
    ).fetchone()
    attempt_row = connection.execute(
        f'SELECT * FROM {attempts} WHERE {id_column}=? AND brain_id=? AND attempt=?',
        (subject_id, brain, attempt),
    ).fetchone()
    present = subject is not None and attempt_row is not None and attempt_row['workspace_json']
    _unavailable(present, 'qualification_attempt_unavailable')
    request = json.loads(subject['request_json'])
    _unavailable(IM._hash(request) == subject['request_hash'], 'qualification_request_changed')
    pin, experiment, purpose = _engine_pin(assets, connection, brain, kind, subject, request)
    run_scope = read_run(assets, principal, connection=connection)
    configured = (
        run_scope is not None
        and IM._hash(run_scope) == run_hash
        and IM._hash(pin) == run_scope['pin_hash']
    )
    _unavailable(configured, 'qualification_configuration_changed')
    recorded_workspace = json.loads(attempt_row['workspace_json'])
    _check_workspace(recorded_workspace, attempt_row, id_column, subject_id, attempt, run_scope)
    call = connection.execute(
        'SELECT * FROM agent_calls WHERE id=?', (attempt_row['call_id'],)
    ).fetchone()
    mirror = 'improvement_' + kind + ':' + subject_id
    call_binding = {
        'brain_id': brain,
        'purpose': purpose,
        'context_ref': 'improvement:' + experiment,
        'mirror_ref': mirror,
        'reason_ref': mirror + ':attempt:' + str(attempt),
        'attempt': attempt,
    }
    bound = (
        call is not None
        and all(call[column] == wanted for column, wanted in call_binding.items())
        and call['engine_at'] == attempt_row['engine_at']
    )
    if not bound:
        raise IM.ConflictError('qualification_call_binding_changed')
    return {
        'version': 1,
        'domain': 'qualification',
        'run_hash': run_hash,
        'brain_id': brain,
        'kind': kind,
        'subject_id': subject_id,
        'attempt': attempt,
        'request_hash': subject['request_hash'],
        'workspace_hash': IM._hash(recorded_workspace),
        'materialization_hash': attempt_row['materialization_hash'],
        'engine_config_hash': IM._hash(pin),
        'capability_hash': capability_hash,
        'call_id': call['id'],
        'call_binding': call_binding,
    }


def read_attempt(assets, principal, *, kind, subject_id, attempt, capability_hash, connection=None):
    """The authenticated attempt link, read cold; a missing engineering link never reads as product."""
    link_key = _key(kind, subject_id, attempt)
    protocol._digest(capability_hash)
    subject = {'kind': kind, 'subject_id': subject_id, 'attempt': attempt}
    if connection is None:
        with contextlib.closing(assets.store._conn()) as reader:
            return read_attempt(
                assets, principal, capability_hash=capability_hash, connection=reader, **subject
            )
    run_scope = read_run(assets, principal, connection=connection)
    if run_scope is None:
        return None
    run_hash = IM._hash(run_scope)
    brain = IM._brain(principal)
    envelope = assets._replay(connection, brain, link_key, _ATTEMPT, {'run_hash': run_hash})
    _unavailable(envelope is not None, 'qualification_attempt_link_unavailable')
    protocol._fields(envelope, {'version', 'run_hash', 'link_hash', 'blob_hash'})
    _unavailable(
        _is_version_one(envelope['version']) and envelope['run_hash'] == run_hash,
        'qualification_attempt_link_changed',
    )
    protocol._digest(envelope['link_hash'])
    stored = _read_record(assets, brain, envelope, expected_hash=envelope['link_hash'])
    current = actual_binding(
        assets,
        principal,
        capability_hash=capability_hash,
        run_hash=run_hash,
        connection=connection,
        **subject,
    )
    _unavailable(stored == current, 'qualification_attempt_link_changed')
    return stored
