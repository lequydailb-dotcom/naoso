"""A second attempt for an operation whose first attempt hit an infrastructure failure.

The host watches the whole thing, and the retry keeps the input and the deadline of attempt one.
Only two failures qualify: no capacity before the engine ever ran, or a native transient error
(rate limit, 5xx, dropped connection) that the recorded engine trace actually shows.
"""

import json
import time
from contextlib import closing

import improvement_store as store_mod
from improvement_experiment_protocol import _digest as _require_digest
from improvement_experiments import _generation as _require_generation
from improvement_observation_history import is_observation2, validate_history
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_execution import OperationExecution
from improvement_operation_protocol import operation_packet
from improvement_trial_evidence import decode_trace
from improvement_trial_records import _brain as _brain_of

_RETRYABLE_HTTP = frozenset((429, 500, 502, 503, 504))
_NETWORK_ERRORS = frozenset(
    (
        'ConnectionError',
        'ConnectionResetError',
        'APITimeoutError',
        'ConnectError',
        'ReadTimeout',
        'ConnectTimeout',
    )
)
_RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
_RETRY_EVENT = 'operation_infra_retry'
_FIRST_ATTEMPT_TRACE = (
    'SELECT * FROM improvement_operation_observations'
    ' WHERE operation_id=? AND brain_id=? AND attempt=1 ORDER BY sequence'
)
_INSERT_SECOND_ATTEMPT = (
    'INSERT INTO improvement_operation_attempts'
    ' (operation_id,brain_id,attempt,status,call_id,created_at,updated_at)'
    " VALUES(?,?,2,'reserved',?,?,?)"
)
_MARK_RESERVED = (
    "UPDATE improvement_operations SET status='reserved',attempt=2,"
    'generation=generation+1,updated_at=? WHERE id=? AND brain_id=?'
)


def _code_in(value, allowed):
    return type(value) is int and value in allowed


def native_transient(event):
    """True when an engine event reports a failure worth one infrastructure retry."""
    kind = event.get('type') if type(event) is dict else None
    if kind == 'error':
        error_name = event.get('error_type')
        named = type(error_name) is str and error_name in _NETWORK_ERRORS
        return _code_in(event.get('status_code'), _RETRYABLE_HTTP) or named
    failed_terminal = kind == 'terminal' and event.get('is_error') is True
    return failed_terminal and _code_in(event.get('api_error_status'), _RETRYABLE_HTTP)


def _receipt_of(attempt):
    raw = attempt['workspace_json']
    return json.loads(raw) if raw else None


def _first_attempt_qualifies(row, attempt, call, trace):
    reason = attempt['failure_reason']
    if reason == 'capacity_unavailable':
        # The engine never started: the call was refunded and no engine event was recorded.
        return (
            row['status'] == 'not_run'
            and call['engine_at'] is None
            and call['status'] == 'refunded'
            and attempt['engine_at'] is None
            and all(item['kind'] != 'engine_event' for item in trace)
        )
    if reason == 'native_transient_error':
        # The engine ran and was cut off; call and attempt agree on when it started.
        return (
            row['status'] == 'interrupted'
            and call['engine_at'] is not None
            and call['status'] == 'interrupted'
            and attempt['engine_at'] == call['engine_at']
        )
    return False


def _unavailable():
    return store_mod.ConflictError('operation_retry_unavailable')


def _proof_changed():
    return store_mod.ConflictError('operation_retry_proof_changed')


class OperationRetry:
    def __init__(self, execution):
        if type(execution) is not OperationExecution:
            raise TypeError('concrete_operation_retry_required')
        self.execution = execution

    def _snapshot(self, connection, principal, identifier, generation):
        """Re-read attempt one and confirm it may still be retried; return row, attempt, trace."""
        runner = self.execution
        row = runner._row(connection, principal, identifier)
        attempt = runner._attempt(connection, row)
        still_first = row['generation'] == generation and row['attempt'] == 1
        if not still_first or row['status'] not in ('not_run', 'interrupted'):
            raise _unavailable()
        call = runner.bound_call(connection, row, attempt)
        cursor = connection.execute(_FIRST_ATTEMPT_TRACE, (identifier, row['brain_id']))
        trace = [dict(record) for record in cursor]
        if not _first_attempt_qualifies(row, attempt, call, trace):
            raise _unavailable()
        if runner._public(connection, row)['deadline_at'] <= time.time():
            raise _unavailable()
        return dict(row), dict(attempt), trace

    def _native_proof(self, row, attempt, trace):
        """Payload hashes of the transient engine events that justify the retry."""
        if attempt['failure_reason'] == 'capacity_unavailable':
            return []
        receipt = _receipt_of(attempt)
        brain = row['brain_id']
        blobs = self.execution.blobs

        def decode(item):
            return decode_trace(blobs, brain, item)

        engine_events = (
            record for record in trace if not record['late'] and record['kind'] == 'engine_event'
        )
        history_checked = False
        hashes = []
        for record in engine_events:
            decoded = decode(record)
            modern = is_observation2(decoded)
            # The newer observation format carries a chained history; verify it once.
            if modern and not history_checked:
                validate_history(trace, decode, kind='operation', receipt=receipt)
                history_checked = True
            packet = decoded['body'] if modern else operation_packet(decoded)[0]
            if receipt is None:
                raise _proof_changed()
            if any(packet[field] != receipt[field] for field in _RECEIPT_FIELDS):
                raise _proof_changed()
            if native_transient(packet['event']):
                hashes.append(record['payload_hash'])
        if not hashes:
            raise _unavailable()
        return hashes

    def _authority_holds(self, connection, principal, identifier, prepared):
        runner = self.execution
        latest = runner._row(connection, principal, identifier)
        if runner._current(connection, principal, latest) != prepared:
            raise store_mod.ConflictError('operation_authority_changed')
        return latest

    def reserve(self, principal, identifier, *, expected_generation, event_key):
        runner = self.execution
        brain = _brain_of(principal)
        _require_generation(expected_generation)
        runner.records.get(principal, identifier)
        payload = {'operation_id': identifier, 'expected_generation': expected_generation}
        with closing(runner.store._conn()) as connection:
            earlier = runner.assets._replay(connection, brain, event_key, _RETRY_EVENT, payload)
            if earlier is not None:
                return earlier
            snapshot = self._snapshot(connection, principal, identifier, expected_generation)
        handles = runner.workspace.acquire_execution(brain, identifier, 1)
        if handles is None:
            raise store_mod.ConflictError('operation_retry_busy')
        try:
            return self._reserve_held(
                principal,
                identifier,
                expected_generation,
                event_key,
                brain,
                payload,
                snapshot,
                handles,
            )
        finally:
            runner.workspace.release_execution(handles)

    def _reserve_held(
        self, principal, identifier, generation, event_key, brain, payload, snapshot, handles
    ):
        runner = self.execution
        attempt = snapshot[1]
        proof = self._native_proof(*snapshot)
        prepared = runner.guard(principal, identifier)
        runner.workspace.cleanup_owned(identifier, 1, _receipt_of(attempt), handles)

        def unchanged(connection):
            return self._snapshot(connection, principal, identifier, generation) == snapshot

        def recheck_before_allow(connection, joined):
            for _round in range(2):
                fresh = self._snapshot(connection, principal, identifier, generation)
                if fresh != snapshot or self._native_proof(*fresh) != proof:
                    raise _proof_changed()
                self._authority_holds(connection, principal, identifier, prepared)
                runner.host._snapshot_observe(principal, prepared[1])
            # Decrypting the proof and observing sources can take long enough to pass the
            # original deadline, so close with the cheap database and clock check.
            if not unchanged(connection):
                raise _proof_changed()
            return 'allow'

        scope = {
            'version': 1,
            'kind': _RETRY_EVENT,
            'brain_id': brain,
            'event_key_hash': store_mod._hash(event_key),
            'request_hash': store_mod._hash(payload),
            'authority_hash': store_mod._hash(snapshot),
        }
        adapter = ClaudeOperationAdapter(prepared[1]['engine_config'])
        adapter.bind_native_authority(
            runner.assets,
            principal,
            scope_hash=store_mod._hash(scope),
            current=recheck_before_allow,
        )
        capability = adapter.verify()
        if type(capability) is not dict or capability.get('supported') is not True:
            raise ValueError('operation_native_unavailable')
        _require_digest(capability.get('capability_hash'))
        runner.host._snapshot_observe(principal, prepared[1])
        with runner.store._Tx(runner.store) as connection:
            earlier = runner.assets._replay(connection, brain, event_key, _RETRY_EVENT, payload)
            if earlier is not None:
                return earlier
            if not unchanged(connection):
                raise _proof_changed()
            latest = self._authority_holds(connection, principal, identifier, prepared)
            call = self._open_second_attempt(connection, identifier, brain, latest)
            runner.host._snapshot_observe(principal, prepared[1])
            latest = runner._row(connection, principal, identifier)
            runner._current(connection, principal, latest)
            if runner._public(connection, latest)['deadline_at'] <= time.time():
                raise store_mod.ConflictError('operation_retry_deadline_expired')
            outcome = runner._public(connection, latest)
            basis = {
                'operation_id': identifier,
                'previous_call_id': attempt['call_id'],
                'next_call_id': call,
                'reason': attempt['failure_reason'],
                'evidence_hashes': proof,
                'deadline_at': outcome['deadline_at'],
            }
            runner.assets._event(
                connection,
                principal,
                'operation-retry-proof:' + identifier,
                'operation_retry_basis',
                basis,
                {'operation_id': identifier, 'attempt': 2},
            )
            runner.assets._event(connection, principal, event_key, _RETRY_EVENT, payload, outcome)
            return outcome

    def _open_second_attempt(self, connection, identifier, brain, operation):
        """Reserve a ledger call for attempt two and move the operation onto it."""
        opened_at = time.time()
        execution_ref = 'improvement_operation:' + identifier
        call_id = self.execution.ledger.reserve(
            purpose=operation['purpose'],
            reason_ref=execution_ref + ':attempt:2',
            brain_id=brain,
            context_ref='improvement:' + operation['experiment_id'],
            mirror_ref=execution_ref,
            obligation=True,
            attempt=2,
            now=opened_at,
            c=connection,
        )
        if call_id is None:
            raise store_mod.ConflictError('operation_call_capacity_unavailable')
        connection.execute(
            _INSERT_SECOND_ATTEMPT, (identifier, brain, call_id, opened_at, opened_at)
        )
        connection.execute(_MARK_RESERVED, (opened_at, identifier, brain))
        return call_id
