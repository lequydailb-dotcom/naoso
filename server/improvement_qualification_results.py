"""Evidence and results of a qualification query.

This module stores what one qualification query produced (staged evidence, cleanup facts, the
final result) as immutable blobs, and re-authenticates them later from the database alone. It
never runs anything itself: execution belongs to the trial runner and the native parent.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import time

import improvement_store as IM
from improvement_blobs import AssetUnavailable, MAX_ASSET_BYTES
from improvement_native_protocol import _canonical, _digest, _fields, _parse
from improvement_qualification_records import read_attempt, read_run

# Private capability tokens: only code in this module can build the frozen records below.
_COMPLETION_TOKEN = object()
_STAGE_TOKEN = object()
_CLEANUP_TOKEN = object()
_RESULT_TOKEN = object()

_EVIDENCE = 'native_qualification_query_evidence'
_FINAL = 'native_qualification_query_result'
_CLEANUP_DIAGNOSTIC = 'native_qualification_query_cleanup_diagnostic'

# Binding hashes copied verbatim into a result.
_BINDING_HASHES = (
    'request_hash',
    'materialization_hash',
    'workspace_hash',
    'engine_config_hash',
    'preflight_hash',
)
# Stage fields copied verbatim into a result.
_STAGE_COPIES = (
    'trace_hashes',
    'native_decisions',
    'installation_hash',
    'input_delivery_hash',
    'checks',
    'execution_status',
)
_RESULT_DIGESTS = (
    'run_hash',
    'request_hash',
    'materialization_hash',
    'workspace_hash',
    'engine_config_hash',
    'query_authority_hash',
    'attempt_link_hash',
    'preflight_hash',
    'release_fingerprint',
    'review_hash',
    'launch_nonce',
    'environment_hash',
    'installation_hash',
    'input_delivery_hash',
    'cleanup_evidence_hash',
)
_STAGE_KEYS = frozenset(
    {
        'version',
        'identity',
        'binding',
        'preflight',
        'link',
        'request',
        'manifest',
        'workspace',
        'contract',
        'ack',
        'trace_hashes',
        'native_decisions',
        'installation_hash',
        'input_delivery_hash',
        'checks',
        'execution_status',
        'launch_nonce',
        'environment_hash',
        'usage_completion',
    }
)
_ACK_KEYS = frozenset(
    {
        'call_id',
        'engine_at',
        'engine_start_request_sequence',
        'ack_identity_hash',
        'ack_send_complete',
    }
)
_CLEANUP_FLAGS = ('workspace_removed', 'lifetime_released', 'native_drained')
# Checks that must pass before a stage may be recorded at all.
_REQUIRED_PASSES = (
    'native_input_delivery',
    'materialization',
    'workspace_binding',
    'worker_protocol',
)
_NO_CLAIMS = ('supported', 'account_ready', 'business_proof')
_PREFLIGHT_PURPOSES = ('adapter_version', 'auth_status')
_WORKER_IDENTITY = ('launch_nonce', 'worker_pid', 'worker_birth')
_DISPATCH_IDENTITY = ('nonce', 'native_pid', 'native_birth', 'dispatch_hash')
_USAGE_SOURCE = 'improvement-native-v1'


def _hashable(value):
    """Turn nested dicts and lists into tuples so a frozen dataclass can hold them."""
    if type(value) is dict:
        return tuple((name, _hashable(value[name])) for name in sorted(value))
    if type(value) is list:
        return tuple(_hashable(item) for item in value)
    return value


def _is_version_one(value) -> bool:
    return type(value) is int and value == 1


def _counts_from_one(value) -> bool:
    return type(value) is int and value >= 1


def _engine_events(bodies, event_type):
    return [
        body['event']
        for body in bodies
        if body['type'] == 'engine_event' and body['event'].get('type') == event_type
    ]


def _packet_bodies(packets):
    return [packet['body'] for packet in packets]


@dataclass(frozen=True, slots=True, init=False)
class QualificationQueryResult:
    version: int
    domain: str
    supported: bool
    account_ready: bool
    business_proof: bool
    run_hash: str
    kind: str
    subject_id: str
    attempt: int
    request_hash: str
    materialization_hash: str
    workspace_hash: str
    engine_config_hash: str
    query_authority_hash: str
    attempt_link_hash: str
    preflight_hash: str
    release_fingerprint: str
    review_hash: str
    launch_nonce: str
    environment_hash: str
    call_id: int
    engine_at: float
    trace_hashes: tuple[str, ...]
    native_decisions: tuple[tuple, ...]
    installation_hash: str
    input_delivery_hash: str
    checks: tuple[tuple, ...]
    execution_status: str
    cleanup: str
    cleanup_evidence_hash: str

    def __init__(self, token, values):
        if token is not _RESULT_TOKEN:
            raise TypeError('authenticated_qualification_result_required')
        _validate_result(values)
        for field_name in self.__dataclass_fields__:
            object.__setattr__(self, field_name, _hashable(values[field_name]))


def _result_header_ok(value) -> bool:
    engine_at = value['engine_at']
    return (
        _is_version_one(value['version'])
        and value['domain'] == 'qualification'
        and all(value[claim] is False for claim in _NO_CLAIMS)
        and value['kind'] == 'trial'
        and _counts_from_one(value['attempt'])
        and value['cleanup'] == 'proven'
        and value['execution_status'] in ('completed', 'failed')
        and _counts_from_one(value['call_id'])
        and type(engine_at) in (int, float)
        and engine_at > 0
    )


def _validate_result(value):
    _fields(value, set(QualificationQueryResult.__dataclass_fields__))
    if not _result_header_ok(value):
        raise AssetUnavailable('qualification_result_invalid')
    for field_name in _RESULT_DIGESTS:
        _digest(value[field_name])
    traces = value['trace_hashes']
    if type(traces) is not list or not traces:
        raise AssetUnavailable('qualification_trace_missing')
    for trace in traces:
        _digest(trace)
    decisions = value['native_decisions']
    if type(decisions) is not list or len(decisions) != 4:
        raise AssetUnavailable('qualification_decisions_missing')
    for entry in decisions:
        _fields(entry, {'decision', 'durable_evidence_hash'})
        if entry['decision'] != 'allow':
            raise AssetUnavailable('qualification_decisions_missing')
        _digest(entry['durable_evidence_hash'])
    checks = value['checks']
    if type(checks) is not list or not checks:
        raise AssetUnavailable('qualification_checks_missing')
    for entry in checks:
        _fields(entry, {'id', 'verdict', 'reason', 'evidence'})
        if entry['verdict'] not in ('pass', 'fail', 'unknown'):
            raise AssetUnavailable('qualification_checks_invalid')


def _owner_completed(boundary, owner) -> bool:
    """Every native owner of the query has finished cleanly and been accounted for."""
    return (
        boundary._qualification_complete
        and boundary._owner_state == 'DETACHED'
        and boundary._evidence_settled
        and owner.closed is True
        and owner.native_drained
        and owner._worker_complete
        and owner._allowed == {'adapter_version', 'auth_status', 'sdk_version', 'query'}
        and owner._accounting_acknowledged
        and boundary._ack_witness is not None
        and all(
            type(code) is int and code == 0
            for code in (owner._worker_exit_code, owner._guardian_exit_code)
        )
    )


@dataclass(frozen=True, slots=True, init=False)
class _NativeCompletion:
    boundary: object
    ack: bytes
    input_delivery_hash: str

    def __init__(self, token, boundary, ack, delivery):
        if token is not _COMPLETION_TOKEN:
            raise TypeError('completed_native_owner_required')
        object.__setattr__(self, 'boundary', boundary)
        object.__setattr__(self, 'ack', _canonical(ack))
        object.__setattr__(self, 'input_delivery_hash', delivery)

    @classmethod
    def _from_boundary(cls, boundary):
        from improvement_native_parent import NativeParentBoundary

        if type(boundary) is not NativeParentBoundary or not hasattr(boundary, '_query_binding'):
            raise TypeError('completed_native_owner_required')
        query = boundary._qualification._query_context(boundary._query_binding)
        guardian = boundary._guardian
        if query['boundary'] is not boundary or not _owner_completed(boundary, guardian):
            raise PermissionError('qualification_native_completion_unproven')
        bodies = _packet_bodies(boundary._qualification_packets.values())
        installs = _engine_events(bodies, 'installation_receipt')
        if len(installs) != 1:
            raise PermissionError('qualification_input_delivery_unproven')
        delivery = installs[0]['receipt'].get('native_input_delivery')
        if not delivery:
            raise PermissionError('qualification_input_delivery_unproven')
        return cls(_COMPLETION_TOKEN, boundary, boundary._ack_witness, IM._hash(delivery))


@dataclass(frozen=True, slots=True, init=False)
class _StagedEvidence:
    session: object
    context: object
    raw: bytes
    digest: str
    envelope: bytes

    def __init__(self, token, session, context, value, envelope):
        if token is not _STAGE_TOKEN:
            raise TypeError('owned_staged_evidence_required')
        object.__setattr__(self, 'session', session)
        object.__setattr__(self, 'context', context)
        object.__setattr__(self, 'raw', _canonical(value))
        object.__setattr__(self, 'digest', IM._hash(value))
        object.__setattr__(self, 'envelope', _canonical(envelope))


@dataclass(frozen=True, slots=True, init=False)
class _CleanupReceipt:
    session: object
    context: object
    raw: bytes

    def __init__(self, token, session, context, values):
        if token is not _CLEANUP_TOKEN:
            raise TypeError('owned_cleanup_required')
        object.__setattr__(self, 'session', session)
        object.__setattr__(self, 'context', context)
        object.__setattr__(self, 'raw', _canonical(values))

    @classmethod
    def _from_runner(cls, runner, context, handles):
        from improvement_trial_runner import TrialRunner

        owned = (
            type(runner) is TrialRunner
            and runner._qualification is not None
            and context['owner'] is runner.trials
            and handles is not None
            and all(handle.closed for handle in handles)
            and context['boundary']._owner_state == 'DETACHED'
        )
        binding = context['binding']
        # The workspace is asked about only once the runner is known to own the attempt.
        if not owned or not runner.trials.workspace.cleanup_proven(
            binding.subject_id, binding.attempt, context['receipt']
        ):
            raise PermissionError('qualification_cleanup_unproven')
        staged = context['stage']
        if staged is not None:
            evidence_hash = staged.digest
        else:
            evidence_hash = IM._hash({'incomplete': binding.authority_hash})
        facts = {
            'version': 1,
            'run_hash': binding.run_hash,
            'kind': binding.kind,
            'subject_id': binding.subject_id,
            'attempt': binding.attempt,
            'workspace_hash': binding.workspace_hash,
            'evidence_hash': evidence_hash,
            'workspace_removed': True,
            'lifetime_released': True,
            'native_drained': True,
        }
        return cls(_CLEANUP_TOKEN, runner._qualification, context, facts)


def _identity(run_hash, kind, identifier, attempt):
    return {'run_hash': run_hash, 'kind': kind, 'subject_id': identifier, 'attempt': attempt}


def _key(operation, identity):
    return f'{operation}:{IM._hash(identity)}'


def _write(assets, principal, value):
    """Store `value` canonically, split in blob-sized chunks; returns the envelope that finds it."""
    raw = _canonical(value)
    chunks = [raw[start : start + MAX_ASSET_BYTES] for start in range(0, len(raw), MAX_ASSET_BYTES)]
    return {
        'version': 1,
        'content_hash': hashlib.sha256(raw).hexdigest(),
        'blob_hashes': [assets.blobs.write(principal.brain_id, chunk) for chunk in chunks],
    }


def _read(assets, principal, envelope):
    """Read back what `_write` stored, refusing anything changed or not canonical."""
    _fields(envelope, {'version', 'content_hash', 'blob_hashes'})
    parts = envelope['blob_hashes']
    if not _is_version_one(envelope['version']) or type(parts) is not list or not parts:
        raise AssetUnavailable('qualification_evidence_unavailable')
    _digest(envelope['content_hash'])
    for part in parts:
        _digest(part)
    raw = b''.join(assets.blobs.read(principal.brain_id, part) for part in parts)
    intact = hashlib.sha256(raw).hexdigest() == envelope['content_hash']
    if not intact or _canonical(_parse(raw)) != raw:
        raise AssetUnavailable('qualification_evidence_changed')
    return _parse(raw)


def _stored(assets, principal, connection, operation, identity):
    """(value, envelope) of the single event recorded for `operation` on `identity`."""
    expected_key = _key(operation, identity)
    matches = connection.execute(
        'SELECT event_key FROM improvement_events WHERE brain_id=? AND operation=? AND request_hash=?',
        (principal.brain_id, operation, IM._hash(identity)),
    ).fetchall()
    if len(matches) != 1 or matches[0]['event_key'] != expected_key:
        raise AssetUnavailable('qualification_evidence_unavailable')
    envelope = assets._replay(connection, principal.brain_id, expected_key, operation, identity)
    return _read(assets, principal, envelope), envelope


def _stage_inputs_match(stage, binding) -> bool:
    request, workspace, manifest = stage['request'], stage['workspace'], stage['manifest']
    return (
        IM._hash(request) == binding['request_hash']
        and IM._hash(workspace) == binding['workspace_hash']
        and IM._hash(manifest) == binding['materialization_hash']
        and workspace['input_hash'] == IM._hash(manifest)
        and IM._hash(request['engine_config']) == binding['engine_config_hash']
        and IM._hash(stage['contract']) == request['pins']['contract_hash']
    )


def _accounting_matches(attempt_row, call, ack, stage, binding) -> bool:
    if attempt_row is None or call is None:
        return False
    return (
        attempt_row['call_id'] == call['id']
        and ack['call_id'] == call['id']
        and call['engine_at'] is not None
        and ack['engine_at'] == call['engine_at']
        and attempt_row['engine_at'] == call['engine_at']
        and ack['ack_send_complete'] is True
        and json.loads(attempt_row['workspace_json']) == stage['workspace']
        and attempt_row['materialization_hash'] == binding['materialization_hash']
        and attempt_row['result_json'] is None
    )


def _settled(attempt_row, call, status) -> bool:
    call_status = 'ok' if status == 'completed' else 'error'
    return (
        attempt_row['status'] == status
        and call['status'] == call_status
        and attempt_row['lease_token'] is None
        and attempt_row['lease_until'] is None
    )


def _usage_matches(stage, identity) -> bool:
    usage = stage['usage_completion']
    request = stage['request']
    execution = usage.get('execution', {}) if type(usage) is dict else {}
    wanted = {
        'experiment_id': request['pins']['experiment_id'],
        'trial_id': identity['subject_id'],
        'attempt': identity['attempt'],
        'execution_id': 'improvement_trial:' + identity['subject_id'],
        'role': 'solver',
        'purpose': 'improve_probe',
    }
    return (
        usage.get('event_kind') == 'execution'
        and usage.get('source_id') == _USAGE_SOURCE
        and usage.get('status') == stage['execution_status']
        and usage.get('provider') == request['engine_config']['provider']
        and usage.get('model') == request['engine_config']['model']
        and all(execution.get(name) == expected for name, expected in wanted.items())
    )


def _delivery_matches(packets, stage, ack) -> bool:
    bodies = _packet_bodies(packets)
    starts = [packet for packet in packets if packet['body']['type'] == 'engine_start_requested']
    installs = _engine_events(bodies, 'installation_receipt')
    if len(starts) != 1 or starts[0]['sequence'] != ack['engine_start_request_sequence']:
        return False
    if len(installs) != 1:
        return False
    install = installs[0]
    return (
        IM._hash(install['receipt']) == install['hash']
        and install['hash'] == stage['installation_hash']
        and IM._hash(install['receipt'].get('native_input_delivery'))
        == stage['input_delivery_hash']
        and all(packet['launch_nonce'] == stage['launch_nonce'] for packet in packets)
    )


def _authenticate(assets, principal, connection, stage, *, terminal):
    """Re-check a stage against what the database holds, and return its trace packets.

    Only immutable records are joined here: no workspace, runtime or source is looked at, so
    the check can run cold, long after the attempt ended."""
    from improvement_qualification_protocol import validate_query_binding
    from improvement_trial_evidence import decode_trace
    from improvement_native_trace_checks import validated_history, reread_native_decisions
    from improvement_native_decisions import NativeImageDecisionStore, attempt_scope

    _fields(stage, _STAGE_KEYS)
    if not _is_version_one(stage['version']):
        raise AssetUnavailable('qualification_stage_version')
    binding = stage['binding']
    identity = stage['identity']
    subject, attempt = identity['subject_id'], identity['attempt']
    run = read_run(assets, principal, connection=connection)
    if run is None or IM._hash(run) != identity['run_hash']:
        raise AssetUnavailable('qualification_run_changed')
    _authenticate_preflight(assets, principal, connection, stage['preflight'], run)
    link = read_attempt(
        assets,
        principal,
        kind=identity['kind'],
        subject_id=subject,
        attempt=attempt,
        capability_hash=binding['authority_hash'],
        connection=connection,
    )
    if link != stage['link']:
        raise AssetUnavailable('qualification_link_changed')
    validate_query_binding(binding, link=link, preflight_hash=IM._hash(stage['preflight']))
    if not _stage_inputs_match(stage, binding):
        raise AssetUnavailable('qualification_stage_changed')
    attempt_row = connection.execute(
        'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND brain_id=? AND attempt=?',
        (subject, principal.brain_id, attempt),
    ).fetchone()
    call = connection.execute('SELECT * FROM agent_calls WHERE id=?', (link['call_id'],)).fetchone()
    ack = stage['ack']
    _fields(ack, _ACK_KEYS)
    if not _accounting_matches(attempt_row, call, ack, stage, binding):
        raise AssetUnavailable('qualification_accounting_changed')
    _digest(ack['ack_identity_hash'])
    if terminal and not _settled(attempt_row, call, stage['execution_status']):
        raise AssetUnavailable('qualification_settlement_changed')
    if not _usage_matches(stage, identity):
        raise AssetUnavailable('qualification_usage_completion_changed')
    observations = connection.execute(
        'SELECT * FROM improvement_trial_observations WHERE trial_id=? AND brain_id=? AND attempt=? ORDER BY sequence',
        (subject, principal.brain_id, attempt),
    ).fetchall()
    packets = validated_history(
        observations,
        lambda stored: decode_trace(assets.blobs, principal.brain_id, stored),
        kind='trial',
        receipt=stage['workspace'],
    )
    if [stored['payload_hash'] for stored in observations] != stage['trace_hashes']:
        raise AssetUnavailable('qualification_trace_changed')
    decision_scope = attempt_scope(
        kind='trial',
        brain_id=principal.brain_id,
        receipt=stage['workspace'],
        config_pin=stage['request']['engine_config'],
        capability_hash=binding['authority_hash'],
    )
    decision_store = NativeImageDecisionStore(assets)
    reread = reread_native_decisions(
        packets,
        kind='trial',
        receipt=stage['workspace'],
        read_decision=lambda joined: decision_store.read(
            principal, joined, scope_hash=decision_scope, connection=connection
        ),
    )
    if (
        reread != stage['native_decisions']
        or len(reread) != 4
        or not all(entry['decision'] == 'allow' for entry in reread)
    ):
        raise AssetUnavailable('qualification_decisions_changed')
    if not _delivery_matches(packets, stage, ack):
        raise AssetUnavailable('qualification_delivery_changed')
    from improvement_native_transport import _control_json

    ack_identity = {
        'type': 'engine_start_ack',
        'trial_id': subject,
        'attempt': attempt,
        'input_hash': stage['workspace']['input_hash'],
    }
    if hashlib.sha256(_control_json(ack_identity)).hexdigest() != ack['ack_identity_hash']:
        raise AssetUnavailable('qualification_ack_changed')
    return packets


def _preflight_header_ok(proof, run) -> bool:
    return (
        proof['version'] == 1
        and type(proof['version']) is int
        and proof['domain'] == 'qualification'
        and proof['supported'] is False
        and proof['account_ready'] is False
        and proof['technical_ready'] is True
        and proof['cleanup'] == 'proven'
        and proof['run_hash'] == IM._hash(run)
        and proof['pin_hash'] == run['pin_hash']
        and proof['release_fingerprint'] == run['release_fingerprint']
        and proof['review_hash'] == run['review_hash']
    )


def _preflight_decision_input(packets, purpose):
    """The joined record a preflight decision was taken on, rebuilt from its trace, or None when
    the trace does not hold exactly one dispatch and one image for `purpose`."""
    dispatches = []
    images = []
    for packet in packets:
        body = packet['body']
        if body['type'] == 'dispatch_observed' and body['purpose'] == purpose:
            dispatches.append(packet)
        elif body['type'] == 'image_observed' and body['purpose'] == purpose:
            images.append(packet)
    if len(dispatches) != 1 or len(images) != 1:
        return None
    dispatch_packet, image_packet = dispatches[0], images[0]
    dispatch = dispatch_packet['body']
    worker = {name: dispatch_packet[name] for name in _WORKER_IDENTITY}
    # Built with keyword expansion on purpose: a repeated key is an error, not an overwrite.
    image = dict(
        version=2, sequence=image_packet['source_sequence'], **worker, **image_packet['body']
    )
    joined = dict(
        version=2,
        **worker,
        purpose=purpose,
        **{name: dispatch[name] for name in _DISPATCH_IDENTITY},
        observation_hash=image['observation_hash'],
        dispatch=dispatch['dispatch'],
        image=image,
    )
    return joined, dispatch


def _authenticate_preflight(assets, principal, connection, proof, run):
    from improvement_qualification_session import QualificationPreflight
    from improvement_native_decisions import NativeImageDecisionStore

    _fields(proof, set(QualificationPreflight.__dataclass_fields__))
    if not _preflight_header_ok(proof, run):
        raise AssetUnavailable('qualification_preflight_changed')
    scope_hash = IM._hash(
        {
            'version': 1,
            'domain': 'qualification',
            'run_hash': proof['run_hash'],
            'phase': 'preflight',
        }
    )
    expected = {
        'scope_hash': scope_hash,
        'launch_nonce': proof['launch_nonce'],
        'trace_hash': proof['trace_hash'],
        'engine_config_hash': run['pin_hash'],
    }
    event_key = 'native-preflight:' + IM._hash(
        [scope_hash, proof['launch_nonce'], proof['trace_hash']]
    )
    record = assets._replay(
        connection, principal.brain_id, event_key, 'native_preflight_evidence', expected
    )
    if record is None:
        raise AssetUnavailable('qualification_preflight_unavailable')
    _fields(record, {'version', *expected, 'blob_hashes'})

    def read_decision(joined):
        return NativeImageDecisionStore(assets).read(
            principal, joined, scope_hash=scope_hash, connection=connection
        )

    if not _preflight_trace_intact(assets, principal, record, expected, proof, read_decision):
        raise AssetUnavailable('qualification_preflight_changed')


def _preflight_trace_intact(assets, principal, record, expected, proof, read_decision) -> bool:
    """The stored preflight trace still yields the proof's observation and allow decisions.

    Stops at the first mismatch, so no later blob or decision is read once one is found."""
    if record['version'] != 1 or any(record[name] != want for name, want in expected.items()):
        return False
    raw = b''.join(assets.blobs.read(principal.brain_id, part) for part in record['blob_hashes'])
    if hashlib.sha256(raw).hexdigest() != proof['trace_hash']:
        return False
    packets = _parse(raw)
    runtimes = [
        packet['body']['runtime']
        for packet in packets
        if packet['body']['type'] == 'preflight_complete'
    ]
    if len(runtimes) != 1 or IM._hash(runtimes[0]) != proof['observation_hash']:
        return False
    durable = []
    for purpose in _PREFLIGHT_PURPOSES:
        rebuilt = _preflight_decision_input(packets, purpose)
        if rebuilt is None:
            return False
        joined, dispatch = rebuilt
        decision = read_decision(joined)
        same_environment = dispatch['dispatch']['environment_hash'] == proof['environment_hash']
        if decision['decision'] != 'allow' or not same_environment:
            return False
        durable.append(decision['durable_evidence_hash'])
    return durable == proof['decision_hashes']


def _cleanup_settled_for(context) -> bool:
    """The owners of the attempt are gone and the workspace folder no longer exists."""
    return (
        context['boundary']._owner_state == 'DETACHED'
        and not Path(context['receipt']['path']).exists()
    )


class QualificationQueryResults:
    def __init__(self, session):
        from improvement_qualification_session import QualificationSession

        if type(session) is not QualificationSession:
            raise TypeError('concrete_qualification_session_required')
        self.session = session

    def stage(
        self,
        owner,
        principal,
        identifier,
        *,
        expected_generation,
        lease_token,
        binding,
        native_completion,
    ):
        """Check a finished native query, record its evidence and commit the stage.

        Returns the evidence digest. The proof is kept on the session as soon as the commit has
        returned, so a later cancellation cannot skip cleanup and publication."""
        from improvement_native_trace_checks import (
            validated_history,
            validate_native_trace,
            require_durable_allow,
        )
        from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
        from improvement_trial_evidence import decode_trace
        from improvement_trial_checks import execution_invariants
        from improvement_sandbox import trial_system_prompt

        session = self.session
        query = session._query_current(binding)
        ours = (
            query['owner'] is owner
            and principal is session.principal
            and identifier == binding.subject_id
            and lease_token == query['lease_token']
            and type(native_completion) is _NativeCompletion
            and query['completion'] is native_completion
            and native_completion.boundary is query['boundary']
        )
        if not ours:
            raise PermissionError('qualification_completion_foreign')
        boundary = query['boundary']
        receipt = query['receipt']
        request = query['request']
        manifest = query['manifest']
        with closing(session.assets.store._conn()) as connection:
            _leased_row, _leased_attempt = owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            observations = connection.execute(
                'SELECT * FROM improvement_trial_observations WHERE trial_id=? AND attempt=? ORDER BY sequence',
                (identifier, binding.attempt),
            ).fetchall()
            packets = validated_history(
                observations,
                lambda stored: decode_trace(owner.blobs, principal.brain_id, stored),
                kind='trial',
                receipt=receipt,
            )
            seen = boundary._qualification_packets
            if packets != [seen[number] for number in sorted(seen)]:
                raise PermissionError('qualification_completion_trace_changed')
            contract_row = connection.execute(
                'SELECT contract_json FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?',
                (principal.brain_id, request['pins']['contract_hash']),
            ).fetchone()
            contract = json.loads(contract_row[0])
            decision_scope = attempt_scope(
                kind='trial',
                brain_id=principal.brain_id,
                receipt=receipt,
                config_pin=session._pin,
                capability_hash=binding.authority_hash,
            )
            decision_store = NativeImageDecisionStore(session.assets)

            def read_decision(joined):
                return decision_store.read(
                    principal, joined, scope_hash=decision_scope, connection=connection
                )

            case = manifest['case']
            user_prompt = IM._json(
                {
                    'task': case['task'],
                    'fixtures': [
                        {'snapshot_id': fixture['snapshot_id'], 'source': fixture['source']}
                        for fixture in case['fixtures']
                    ],
                }
            )
            native = validate_native_trace(
                packets,
                kind='trial',
                receipt=receipt,
                pin=session._pin,
                capability_hash=binding.authority_hash,
                system_prompt=trial_system_prompt(manifest),
                user_prompt=user_prompt,
                data_hash=binding.materialization_hash,
                read_decision=read_decision,
                tool_policy='baseline_inline',
            )
            require_durable_allow(native)
            checks = execution_invariants(
                request,
                manifest,
                receipt,
                packets,
                binding.authority_hash,
                contract=contract,
                read_decision=read_decision,
            )
        installs = _engine_events(native['worker_bodies'], 'installation_receipt')
        terminals = _engine_events(native['worker_bodies'], 'terminal')
        complete = (
            len(installs) == 1
            and len(terminals) == 1
            and type(terminals[0]['is_error']) is bool
            and all(
                check['verdict'] == 'pass' for check in checks if check['id'] in _REQUIRED_PASSES
            )
        )
        if not complete:
            raise PermissionError('qualification_execution_incomplete')
        failed = terminals[0]['is_error']
        identity = _identity(session.run_hash, 'trial', identifier, binding.attempt)
        import usage_index

        events, _ = usage_index.improvement_events(request['pins']['experiment_id'], identifier)
        completions = [
            event
            for event in events
            if event.get('event_kind') == 'execution'
            and event.get('source_id') == _USAGE_SOURCE
            and event.get('execution', {}).get('attempt') == binding.attempt
        ]
        if len(completions) != 1:
            raise PermissionError('qualification_usage_completion_required')
        preflight = json.loads(IM._json(asdict(session._require_preflight())))
        evidence_value = {
            'version': 1,
            'identity': identity,
            'binding': asdict(binding),
            'preflight': preflight,
            'link': query['link'],
            'request': request,
            'manifest': manifest,
            'workspace': receipt,
            'contract': contract,
            'ack': _parse(native_completion.ack),
            'trace_hashes': [stored['payload_hash'] for stored in observations],
            'native_decisions': native['decisions'],
            'installation_hash': installs[0]['hash'],
            'input_delivery_hash': native_completion.input_delivery_hash,
            'checks': checks,
            'execution_status': 'failed' if failed else 'completed',
            'launch_nonce': boundary._guardian._nonce,
            'environment_hash': IM._hash(boundary._qualification_seed['environment']),
            'usage_completion': completions[0],
        }
        envelope = _write(session.assets, principal, evidence_value)
        staged = _StagedEvidence(_STAGE_TOKEN, session, query, evidence_value, envelope)
        query['stage'] = staged
        owner.finish_qualification(
            session,
            principal,
            identifier,
            expected_generation=expected_generation,
            lease_token=lease_token,
            evidence=staged,
        )
        # The stage is committed only once that call returns; keep the proof right away so a
        # cancellation cannot skip the cleanup and publication that follow.
        session._pending_proofs[(identifier, binding.attempt)] = query
        return staged.digest

    def _publishable(self, query, owner, principal, identifier, attempt, evidence_hash, receipt):
        session = self.session
        return (
            query is not None
            and query['owner'] is owner
            and principal is session.principal
            and type(receipt) is _CleanupReceipt
            and receipt is query['cleanup']
            and receipt.context is query
            and receipt.session is session
            and type(query['stage']) is _StagedEvidence
            and query['stage'].digest == evidence_hash
            and session._pending_proofs.get((identifier, attempt)) is query
        )

    def _held_elsewhere(self, query, identifier, attempt) -> bool:
        """Some host task other than this query's publisher still works on the attempt."""
        publisher = query.get('publisher')
        return any(
            held == (identifier, attempt) and task is not publisher
            for task, held in self.session._host_operations.items()
        )

    def publish(self, owner, principal, identifier, *, attempt, evidence_hash, cleanup_receipt):
        """Turn a committed stage plus its proven cleanup into the final, stored result."""
        session = self.session
        query = session._queries.get((identifier, attempt))
        if not self._publishable(
            query, owner, principal, identifier, attempt, evidence_hash, cleanup_receipt
        ):
            raise PermissionError('qualification_cleanup_foreign')
        binding = query['binding']
        identity = _identity(session.run_hash, 'trial', identifier, attempt)
        stage = _parse(query['stage'].raw)
        cleanup = _parse(cleanup_receipt.raw)
        cleanup_envelope = _write(session.assets, principal, cleanup)
        result = {
            'version': 1,
            'domain': 'qualification',
            'supported': False,
            'account_ready': False,
            'business_proof': False,
        }
        result.update(identity)
        result.update({name: stage['binding'][name] for name in _BINDING_HASHES})
        result['query_authority_hash'] = binding.authority_hash
        result['attempt_link_hash'] = IM._hash(stage['link'])
        result['release_fingerprint'] = session._scope['release_fingerprint']
        result['review_hash'] = session._scope['review_hash']
        result['launch_nonce'] = stage['launch_nonce']
        result['environment_hash'] = stage['environment_hash']
        result['call_id'] = stage['ack']['call_id']
        result['engine_at'] = stage['ack']['engine_at']
        result.update({name: stage[name] for name in _STAGE_COPIES})
        result['cleanup'] = 'proven'
        result['cleanup_evidence_hash'] = IM._hash(cleanup)
        final_value = {
            'version': 1,
            'result': result,
            'evidence_hash': evidence_hash,
            'cleanup': cleanup_envelope,
        }
        envelope = _write(session.assets, principal, final_value)
        assets = session.assets
        with assets.store._Tx(assets.store) as connection:
            session._query_current(binding, connection=connection, workspace=False, leased=False)
            recorded, _ = _stored(assets, principal, connection, _EVIDENCE, identity)
            if recorded != stage:
                raise AssetUnavailable('qualification_stage_changed')
            _authenticate(assets, principal, connection, stage, terminal=True)
            if (
                query['boundary']._owner_state != 'DETACHED'
                or self._held_elsewhere(query, identifier, attempt)
                or Path(query['receipt']['path']).exists()
            ):
                raise PermissionError('qualification_attempt_owners_unsettled')
            assets._event(connection, principal, _key(_FINAL, identity), _FINAL, identity, envelope)
            session._query_current(binding, connection=connection, workspace=False, leased=False)
            _authenticate(assets, principal, connection, stage, terminal=True)
            session._assert_native_current(connection=connection)
        session._pending_proofs.pop((identifier, attempt), None)
        session._assert_native_current()
        return QualificationQueryResult(_RESULT_TOKEN, result)

    def _save_cleanup_diagnostic(self, context):
        """On close or expiry, record the owned cleanup facts only, never a success."""
        session = self.session
        binding = context['binding']
        receipt = context['cleanup']
        owned = (
            session._queries.get((binding.subject_id, binding.attempt)) is context
            and type(context['stage']) is _StagedEvidence
            and type(receipt) is _CleanupReceipt
            and receipt.context is context
            and receipt.session is session
            and _cleanup_settled_for(context)
        )
        if not owned:
            raise PermissionError('qualification_cleanup_unproven')
        identity = _identity(session.run_hash, binding.kind, binding.subject_id, binding.attempt)
        facts = _parse(receipt.raw)
        assets, principal = session.assets, session.principal
        envelope = _write(assets, principal, facts)
        with assets.store._Tx(assets.store) as connection:
            recorded, _ = _stored(assets, principal, connection, _EVIDENCE, identity)
            if IM._hash(recorded) != context['stage'].digest:
                raise AssetUnavailable('qualification_stage_changed')
            _authenticate(assets, principal, connection, recorded, terminal=True)
            assets._event(
                connection,
                principal,
                _key(_CLEANUP_DIAGNOSTIC, identity),
                _CLEANUP_DIAGNOSTIC,
                identity,
                envelope,
            )
        session._pending_proofs.pop((binding.subject_id, binding.attempt), None)

    @staticmethod
    def read_stored(assets, principal, *, kind, subject_id, attempt, expected_run_hash):
        """Load and fully re-authenticate a published result from storage."""
        _digest(expected_run_hash)
        if assets.qualification_anchor != expected_run_hash or kind != 'trial':
            raise PermissionError('qualification_run_anchor_required')
        identity = _identity(expected_run_hash, kind, subject_id, attempt)
        with closing(assets.store._conn()) as connection:
            run = read_run(assets, principal, connection=connection)
            if run is None or IM._hash(run) != expected_run_hash:
                raise AssetUnavailable('qualification_run_changed')
            stage, stage_envelope = _stored(assets, principal, connection, _EVIDENCE, identity)
            final, _ = _stored(assets, principal, connection, _FINAL, identity)
            _fields(final, {'version', 'result', 'evidence_hash', 'cleanup'})
            if (
                not _is_version_one(final['version'])
                or final['evidence_hash'] != stage_envelope['content_hash']
            ):
                raise AssetUnavailable('qualification_final_changed')
            _authenticate(assets, principal, connection, stage, terminal=True)
            cleanup = _read(assets, principal, final['cleanup'])
            _fields(
                cleanup,
                {*identity, 'version', 'workspace_hash', 'evidence_hash', *_CLEANUP_FLAGS},
            )
            result = final['result']
            _validate_result(result)
            if not _final_consistent(identity, cleanup, result, final, stage, run):
                raise AssetUnavailable('qualification_final_changed')
            return QualificationQueryResult(_RESULT_TOKEN, result)


def _final_consistent(identity, cleanup, result, final, stage, run) -> bool:
    """A published result agrees with its cleanup facts, its stage and the run, field by field."""
    binding = stage['binding']
    for name, value in identity.items():
        if cleanup[name] != value or result[name] != value:
            return False
    if not _is_version_one(cleanup['version']):
        return False
    if any(cleanup[flag] is not True for flag in _CLEANUP_FLAGS):
        return False
    if cleanup['evidence_hash'] != final['evidence_hash']:
        return False
    if cleanup['workspace_hash'] != binding['workspace_hash']:
        return False
    expected = {
        'cleanup_evidence_hash': IM._hash(cleanup),
        'query_authority_hash': binding['authority_hash'],
        'attempt_link_hash': IM._hash(stage['link']),
        'call_id': stage['ack']['call_id'],
        'engine_at': stage['ack']['engine_at'],
        'release_fingerprint': run['release_fingerprint'],
        'review_hash': run['review_hash'],
    }
    expected.update({name: binding[name] for name in _BINDING_HASHES})
    carried = _STAGE_COPIES + ('launch_nonce', 'environment_hash')
    expected.update({name: stage[name] for name in carried})
    return all(result[name] == value for name, value in expected.items())
