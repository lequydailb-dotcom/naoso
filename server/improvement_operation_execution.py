"""Who owns a role attempt while it runs, enforced on top of the existing host, SQL store and
call ledger: reserve a call, claim a lease, materialize inputs, start the engine, stop."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
from contextlib import closing

from agent_ledger import CallLedger
import improvement_store as IM
from improvement_comparison_plans import ExperimentPlans
from improvement_experiment_protocol import _id as _check_id, definition
from improvement_experiments import _generation as _check_generation
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_protocol import operation_materialization
from improvement_operation_records import OperationRecords
from improvement_operation_schema import TERMINAL, assert_installed
from improvement_operation_workspace import OperationWorkspace
from improvement_trial_records import _brain
from improvement_trial_service import OwnerTrialService

FAILURE_REASONS = {
    'cancelled',
    'timeout',
    'authority_changed',
    'worker_failed',
    'runner_failed',
    'telemetry_failed',
    'evidence_failed',
    'capacity_unavailable',
    'unsupported_configuration',
    'native_transient_error',
}

_ATTEMPT_COLUMNS = (
    'attempt,status,call_id,lease_until,engine_at,materialization_hash,workspace_json,'
    'failure_reason,created_at'
)
_THIS_ATTEMPT = 'WHERE operation_id=? AND brain_id=? AND attempt=?'
_RESERVE_ACTION = 'operation_native_reserve'
_CANCEL_ACTION = 'operation_owner_cancel'


def _check_lease_length(lease_seconds):
    if type(lease_seconds) not in (int, float) or not 1 <= lease_seconds <= 300:
        raise ValueError('invalid_operation_lease')


def _check_reason(reason):
    if type(reason) is not str or reason not in FAILURE_REASONS:
        raise ValueError('invalid_operation_failure_reason')


def _writer_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _call_matches(call, record, attempt_row) -> bool:
    """Whether a ledger call is exactly the one reserved for this operation attempt."""
    operation_ref = 'improvement_operation:' + record['id']
    engine_at = attempt_row['engine_at']
    return (
        (engine_at is None or engine_at == call['engine_at'])
        and call['brain_id'] == record['brain_id']
        and call['purpose'] == record['purpose']
        and call['mirror_ref'] == operation_ref
        and call['reason_ref'] == operation_ref + ':attempt:' + str(attempt_row['attempt'])
        and call['context_ref'] == 'improvement:' + record['experiment_id']
        and call['attempt'] == attempt_row['attempt']
    )


def _native_ready(capability) -> bool:
    return (
        type(capability) is dict
        and capability.get('supported') is True
        and capability.get('account_ready') is not False
        and capability.get('domain') != 'qualification'
    )


class OperationExecution:
    def __init__(self, plans, trial_service):
        wired_together = (
            type(plans) is ExperimentPlans
            and type(trial_service) is OwnerTrialService
            and trial_service.host is plans.host
            and trial_service.trials.assets is plans.assets
            and trial_service.trials.store is plans.store
        )
        if not wired_together:
            raise TypeError('concrete_operation_execution_dependencies_required')
        self.plans = plans
        self.host = plans.host
        self.trial_service = trial_service
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.records = OperationRecords(self.assets)
        self.ledger = CallLedger(self.store)
        brain_barrier = trial_service.trials.workspace
        self.workspace = OperationWorkspace(
            brain_barrier.root.parent / 'operations', brain_barrier=brain_barrier
        )

    # ---------------------------------------------------------------- reading state

    def _row(self, connection, principal, identifier):
        brain_id = _brain(principal)
        _check_id(identifier)
        found = connection.execute(
            'SELECT * FROM improvement_operations WHERE id=? AND brain_id=?', (identifier, brain_id)
        ).fetchone()
        if found is None:
            raise PermissionError('operation_unavailable')
        # Run the public projection once so a malformed row fails here, not later.
        self.records._public(found)
        return found

    def _fresh(self, connection, principal, identifier):
        return self._public(connection, self._row(connection, principal, identifier))

    def _public(self, connection, record):
        attempts = [
            dict(record)
            for record in connection.execute(
                f'SELECT {_ATTEMPT_COLUMNS} FROM improvement_operation_attempts '
                'WHERE operation_id=? AND brain_id=? ORDER BY attempt',
                (record['id'], record['brain_id']),
            )
        ]
        experiment = self.plans.records._row(
            connection, record['brain_id'], record['experiment_id']
        )
        timeout = definition(json.loads(experiment['definition_json']))['timeout_seconds']
        view = dict(self.records._public(record))
        view['brain_id'] = record['brain_id']
        view['request'] = json.loads(record['request_json'])
        view['attempts'] = attempts
        view['deadline_at'] = attempts[0]['created_at'] + timeout if attempts else None
        return view

    @staticmethod
    def deadline(connection, record, timeout_seconds):
        earliest = connection.execute(
            'SELECT created_at FROM improvement_operation_attempts '
            'WHERE operation_id=? AND brain_id=? ORDER BY attempt LIMIT 1',
            (record['id'], record['brain_id']),
        ).fetchone()
        if earliest is None:
            raise IM.ConflictError('operation_attempt_unavailable')
        return earliest['created_at'] + timeout_seconds

    def get(self, principal, identifier):
        self.records.get(principal, identifier)
        with self._reading() as connection:
            return self._fresh(connection, principal, identifier)

    def _current(self, connection, principal, record):
        """The prepared authority this operation still runs under, or a conflict if the
        experiment (or compose permission) it belongs to has moved on."""
        assert_installed(connection)
        if record['kind'] == 'compose':
            from improvement_compose_permissions import ComposePermissions

            request = json.loads(record['request_json'])
            permission = ComposePermissions(self.plans).current(
                connection, principal, request['compose_authorization_id'], operation=record
            )
            return permission['prepared']
        stored = self.plans.records._row(connection, record['brain_id'], record['experiment_id'])
        experiment, pinned = self.plans._state(
            connection, principal, record['experiment_id'], stored['generation'], unsealed=True
        )
        if record['kind'] == 'semantic':
            allowed_phases = ('proposing', 'probing', 'comparing')
        else:
            allowed_phases = ('proposing',)
        still_valid = (
            experiment['phase'] in allowed_phases
            and experiment['context_id'] == record['context_id']
            and experiment['definition_hash']
            == json.loads(record['request_json'])['definition_hash']
        )
        if not still_valid:
            raise IM.ConflictError('operation_authority_changed')
        return pinned

    def _observe(self, principal, pinned):
        self.host._snapshot_observe(principal, pinned[1])

    def _reconfirm(self, connection, principal, pinned, *, record=None, identifier=None):
        # Let the host record that this authority was used, then prove it still holds. With
        # only an identifier the row is reloaded after the host call, never before it.
        self._observe(principal, pinned)
        if record is None:
            record = self._row(connection, principal, identifier)
        self._current(connection, principal, record)

    def _reading(self):
        return closing(self.store._conn())

    def _writing(self):
        return self.store._Tx(self.store)

    def guard(self, principal, identifier):
        with self._reading() as connection:
            pinned = self._current(
                connection, principal, self._row(connection, principal, identifier)
            )
        self._observe(principal, pinned)
        return pinned

    # ---------------------------------------------------------------- reserving a native call

    def _verify_native(self, principal, identifier, payload, original, pinned):
        """Ask the native adapter whether this engine can run here, with a live authority check
        bound to it so a decision cannot outlive the operation state it was made for."""

        def still_current(connection, joined):
            for _ in range(2):
                latest = self._row(connection, principal, identifier)
                if dict(latest) != original:
                    raise IM.ConflictError('operation_authority_changed')
                if self._current(connection, principal, latest) != pinned:
                    raise IM.ConflictError('operation_authority_changed')
                self._observe(principal, pinned)
            return 'allow'

        adapter = ClaudeOperationAdapter(pinned[1]['engine_config'])
        scope = IM._hash(
            {
                'version': 1,
                'kind': 'operation_reserve',
                'brain_id': _brain(principal),
                'request_hash': IM._hash(payload),
                'authority_hash': IM._hash([original, pinned]),
            }
        )
        adapter.bind_native_authority(
            self.assets, principal, scope_hash=scope, current=still_current
        )
        capability = adapter.verify()
        if not _native_ready(capability):
            raise ValueError('operation_native_unavailable')
        from improvement_experiment_protocol import _digest

        _digest(capability.get('capability_hash'))

    def reserve(self, principal, identifier, *, expected_generation, event_key):
        _check_generation(expected_generation)
        payload = {'operation_id': identifier, 'expected_generation': expected_generation}
        with self._reading() as connection:
            earlier = self.assets._replay(
                connection, _brain(principal), event_key, _RESERVE_ACTION, payload
            )
            if earlier is not None:
                return earlier
            record = self._row(connection, principal, identifier)
            untouched = (
                record['generation'] == expected_generation
                and record['status'] == 'pending'
                and record['attempt'] == 0
            )
            if not untouched:
                raise IM.ConflictError('operation_state_stale')
            pinned = self._current(connection, principal, record)
            original = dict(record)
        self._observe(principal, pinned)
        self._verify_native(principal, identifier, payload, original, pinned)
        self._observe(principal, pinned)
        with self._writing() as connection:
            earlier = self.assets._replay(
                connection, _brain(principal), event_key, _RESERVE_ACTION, payload
            )
            if earlier is not None:
                return earlier
            record = self._row(connection, principal, identifier)
            if self._current(connection, principal, record) != pinned:
                raise IM.ConflictError('operation_authority_changed')
            self.records._reserve_attempt_in(
                connection,
                principal,
                identifier,
                expected_generation=expected_generation,
                event_key='native-operation-reserve-' + IM._hash([record['brain_id'], event_key]),
            )
            self._reconfirm(connection, principal, pinned, identifier=identifier)
            public = self._fresh(connection, principal, identifier)
            self.assets._event(connection, principal, event_key, _RESERVE_ACTION, payload, public)
            return public

    # ---------------------------------------------------------------- leases

    @staticmethod
    def _attempt(connection, record):
        found = connection.execute(
            f'SELECT * FROM improvement_operation_attempts {_THIS_ATTEMPT}',
            (record['id'], record['brain_id'], record['attempt']),
        ).fetchone()
        if found is None:
            raise IM.ConflictError('operation_attempt_unavailable')
        return found

    def _leased(self, connection, principal, identifier, generation, token, now):
        _check_generation(generation)
        record = self._row(connection, principal, identifier)
        attempt_row = self._attempt(connection, record)
        holds_lease = (
            record['generation'] == generation
            and record['status'] not in TERMINAL
            and type(token) is str
            and bool(token)
            and attempt_row['lease_token'] == token
            and attempt_row['lease_until'] is not None
            and attempt_row['lease_until'] > now
        )
        if not holds_lease:
            raise IM.ConflictError('operation_lease_stale')
        return record, attempt_row

    @staticmethod
    def _advance(connection, record, status, now):
        connection.execute(
            'UPDATE improvement_operations SET status=?,generation=generation+1,updated_at=? '
            'WHERE id=? AND brain_id=?',
            (status, now, record['id'], record['brain_id']),
        )

    def claim(self, principal, identifier, *, expected_generation, lease_seconds=60):
        _check_lease_length(lease_seconds)
        self.guard(principal, identifier)
        with self._writing() as connection:
            record = self._row(connection, principal, identifier)
            pinned = self._current(connection, principal, record)
            attempt_row = self._attempt(connection, record)
            _check_generation(expected_generation)
            stamp = time.time()
            deadline = self.deadline(connection, record, pinned[0]['timeout_seconds'])
            claimable = (
                record['generation'] == expected_generation
                and record['status'] == 'reserved'
                and attempt_row['lease_token'] is None
                and deadline > stamp
            )
            if not claimable:
                raise IM.ConflictError('operation_claim_stale')
            token = secrets.token_urlsafe(32)
            connection.execute(
                'UPDATE improvement_operation_attempts '
                f'SET lease_token=?,lease_until=?,writer_hash=?,updated_at=? {_THIS_ATTEMPT}',
                (
                    token,
                    min(stamp + lease_seconds, deadline),
                    _writer_hash(token),
                    stamp,
                    identifier,
                    record['brain_id'],
                    record['attempt'],
                ),
            )
            self._advance(connection, record, record['status'], stamp)
            self._reconfirm(connection, principal, pinned, identifier=identifier)
            claimed = self._fresh(connection, principal, identifier)
            claimed['lease_token'] = token
            return claimed

    def heartbeat(
        self, principal, identifier, *, expected_generation, lease_token, lease_seconds=60
    ):
        _check_lease_length(lease_seconds)
        self.guard(principal, identifier)
        lease = (identifier, expected_generation, lease_token)
        with self._writing() as connection:
            record, _attempt = self._leased(connection, principal, *lease, time.time())
            pinned = self._current(connection, principal, record)
            self._reconfirm(connection, principal, pinned, record=record)
            beat = time.time()
            self._leased(connection, principal, *lease, beat)
            deadline = self.deadline(connection, record, pinned[0]['timeout_seconds'])
            if deadline <= beat:
                raise IM.ConflictError('operation_lease_stale')
            connection.execute(
                f'UPDATE improvement_operation_attempts SET lease_until=?,updated_at=? {_THIS_ATTEMPT}',
                (
                    min(beat + lease_seconds, deadline),
                    beat,
                    identifier,
                    record['brain_id'],
                    record['attempt'],
                ),
            )
            return self._public(connection, record)

    # ---------------------------------------------------------------- preparing and starting

    def materialize(self, principal, identifier, *, expected_generation, lease_token):
        lease = (identifier, expected_generation, lease_token)
        with self._reading() as connection:
            record, _attempt = self._leased(connection, principal, *lease, time.time())
            pinned = self._current(connection, principal, record)
            input_hash = record['input_blob_hash']
            request = json.loads(record['request_json'])
        self._observe(principal, pinned)
        brain_id = _brain(principal)
        data = json.loads(self.blobs.read(brain_id, input_hash))
        from improvement_native_formats import input_version

        manifest = operation_materialization(
            {
                'version': input_version(pinned[1]['engine_config'], 'operation'),
                'brain_id': brain_id,
                'operation_id': identifier,
                'request': request,
                'engine_config_hash': pinned[0]['engine_config_hash'],
                'data': data,
                'learning_origin': 'compose',
            }
        )
        with self._writing() as connection:
            record, _attempt = self._leased(connection, principal, *lease, time.time())
            if self._current(connection, principal, record) != pinned:
                raise IM.ConflictError('operation_authority_changed')
            self._reconfirm(connection, principal, pinned, record=record)
            self._leased(connection, principal, *lease, time.time())
        return manifest

    def prepared(self, principal, identifier, *, expected_generation, lease_token, receipt):
        manifest = self.materialize(
            principal, identifier, expected_generation=expected_generation, lease_token=lease_token
        )
        if self.workspace.validate(receipt) != manifest or receipt['operation_id'] != identifier:
            raise IM.ConflictError('operation_materialization_changed')
        with self._writing() as connection:
            record, _attempt = self._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            pinned = self._current(connection, principal, record)
            if record['status'] != 'reserved' or receipt['attempt'] != record['attempt']:
                raise IM.ConflictError('operation_state_stale')
            stamp = time.time()
            connection.execute(
                "UPDATE improvement_operation_attempts SET status='prepared',"
                f'materialization_hash=?,workspace_json=?,updated_at=? {_THIS_ATTEMPT}',
                (
                    IM._hash(manifest),
                    IM._json(receipt),
                    stamp,
                    identifier,
                    record['brain_id'],
                    record['attempt'],
                ),
            )
            self._advance(connection, record, 'prepared', stamp)
            self._reconfirm(connection, principal, pinned, identifier=identifier)
            return self._fresh(connection, principal, identifier)

    @staticmethod
    def _manifest_matches(manifest, identifier, record, attempt_row, pinned) -> bool:
        return (
            manifest['operation_id'] == identifier
            and manifest['brain_id'] == record['brain_id']
            and IM._hash(manifest) == attempt_row['materialization_hash']
            and IM._hash(manifest['request']) == record['request_hash']
            and manifest['request']['input_hash'] == record['input_hash']
            and manifest['engine_config_hash'] == pinned[0]['engine_config_hash']
        )

    def start_engine(self, principal, identifier, *, expected_generation, lease_token, now=None):
        # Each start is re-checked against the host's current sources and SQL grants.
        if now is not None and (type(now) not in (int, float) or not math.isfinite(now)):
            raise ValueError('invalid_operation_clock')

        def clock():
            return time.time() if now is None else now

        self.guard(principal, identifier)
        lease = (identifier, expected_generation, lease_token)
        with self._writing() as connection:
            record, attempt_row = self._leased(connection, principal, *lease, clock())
            pinned = self._current(connection, principal, record)
            ready = (
                record['status'] == 'prepared'
                and attempt_row['engine_at'] is None
                and attempt_row['workspace_json'] is not None
            )
            if not ready:
                raise IM.ConflictError('operation_state_stale')
            manifest = self.workspace.validate(json.loads(attempt_row['workspace_json']))
            if not self._manifest_matches(manifest, identifier, record, attempt_row, pinned):
                raise IM.ConflictError('operation_materialization_changed')
            self._reconfirm(connection, principal, pinned, record=record)
            started = clock()
            self._leased(connection, principal, *lease, started)
            engine = pinned[1]['engine_config']
            marked = self.ledger._mark_engine_in(
                connection, attempt_row['call_id'], engine['provider'], engine['model'], started
            )
            if not marked:
                raise IM.ConflictError('operation_call_state_stale')
            connection.execute(
                "UPDATE improvement_operation_attempts SET status='running',engine_at=?,"
                f'updated_at=? {_THIS_ATTEMPT}',
                (started, started, identifier, record['brain_id'], record['attempt']),
            )
            self._advance(connection, record, 'running', started)
            return self._fresh(connection, principal, identifier)

    # ---------------------------------------------------------------- stopping

    def _record_stop(self, connection, principal, identifier, record, action, reason, kind):
        public = self._fresh(connection, principal, identifier)
        self.assets._event(
            connection,
            principal,
            f'{kind}:{identifier}:{record["attempt"]}',
            action,
            {'operation_id': identifier, 'attempt': record['attempt'], 'reason': reason},
            public,
        )
        return public

    def abort(self, principal, identifier, *, expected_generation, lease_token, reason):
        _check_reason(reason)
        if type(lease_token) is not str or not lease_token:
            raise IM.ConflictError('operation_abort_writer_unbound')
        with self._writing() as connection:
            record = self._row(connection, principal, identifier)
            attempt_row = self._attempt(connection, record)
            recorded_writer = attempt_row['writer_hash']
            if not recorded_writer or not secrets.compare_digest(
                _writer_hash(lease_token), recorded_writer
            ):
                raise IM.ConflictError('operation_abort_writer_unbound')
            if record['status'] in TERMINAL:
                return self._public(connection, record)
            _check_generation(expected_generation)
            if (
                record['generation'] != expected_generation
                or attempt_row['lease_token'] != lease_token
            ):
                raise IM.ConflictError('operation_abort_stale')
            self._stop_in(connection, record, attempt_row, time.time(), reason)
            return self._record_stop(
                connection,
                principal,
                identifier,
                record,
                'operation_abort',
                reason,
                'operation-abort',
            )

    def _stop_in(self, connection, record, attempt_row, now, reason, status=None):
        call = self.bound_call(connection, record, attempt_row)
        engine_at = call['engine_at']
        if not status:
            status = 'not_run' if engine_at is None else 'interrupted'
        if engine_at is None:
            # The engine never started, so the reserved call is handed back in full.
            if not self.ledger._refund_in(connection, attempt_row['call_id'], now):
                raise IM.ConflictError('operation_call_state_stale')
        else:
            self.ledger._settle_in(
                connection, attempt_row['call_id'], 'interrupted', None, None, None, now
            )
        connection.execute(
            'UPDATE improvement_operation_attempts SET status=?,engine_at=?,failure_reason=?,'
            f'lease_token=NULL,lease_until=NULL,updated_at=? {_THIS_ATTEMPT}',
            (status, engine_at, reason, now, record['id'], record['brain_id'], record['attempt']),
        )
        self._advance(connection, record, status, now)

    @staticmethod
    def bound_call(connection, record, attempt_row):
        call = connection.execute(
            'SELECT * FROM agent_calls WHERE id=?', (attempt_row['call_id'],)
        ).fetchone()
        if call is None or not _call_matches(call, record, attempt_row):
            raise IM.ConflictError('operation_call_state_stale')
        return call

    def reject_unclaimed(self, principal, identifier, *, expected_generation, reason):
        _check_reason(reason)
        _check_generation(expected_generation)
        with self._writing() as connection:
            record = self._row(connection, principal, identifier)
            if record['status'] in TERMINAL:
                return self._public(connection, record)
            attempt_row = self._attempt(connection, record)
            never_claimed = (
                record['generation'] == expected_generation
                and record['status'] == 'reserved'
                and attempt_row['writer_hash'] is None
                and attempt_row['lease_token'] is None
                and attempt_row['engine_at'] is None
            )
            if not never_claimed:
                raise IM.ConflictError('operation_claim_stale')
            stamp = time.time()
            if not self.ledger._refund_in(connection, attempt_row['call_id'], stamp):
                raise IM.ConflictError('operation_call_state_stale')
            connection.execute(
                "UPDATE improvement_operation_attempts SET status='not_run',failure_reason=?,"
                f'updated_at=? {_THIS_ATTEMPT}',
                (reason, stamp, identifier, record['brain_id'], record['attempt']),
            )
            self._advance(connection, record, 'not_run', stamp)
            return self._record_stop(
                connection,
                principal,
                identifier,
                record,
                'operation_unclaimed',
                reason,
                'operation-unclaimed',
            )

    def cancel(self, principal, identifier, *, expected_generation, event_key):
        brain_id = _brain(principal)
        _check_generation(expected_generation)
        _check_id(identifier)
        payload = {'operation_id': identifier, 'expected_generation': expected_generation}
        with self._writing() as connection:
            earlier = self.assets._replay(connection, brain_id, event_key, _CANCEL_ACTION, payload)
            if earlier is not None:
                return earlier
            record = self._row(connection, principal, identifier)
            if record['generation'] != expected_generation:
                raise IM.ConflictError('operation_state_stale')
            status = record['status']
            if status in ('not_run', 'interrupted'):
                # The finished attempt keeps its outcome; this only fences a retry that has not
                # reserved its next call yet. The SQL fence demands this real owner event in the
                # same transaction, so the event is written before the status moves.
                expected_view = self._public(
                    connection,
                    {**dict(record), 'status': 'cancelled', 'generation': record['generation'] + 1},
                )
                self.assets._event(
                    connection, principal, event_key, _CANCEL_ACTION, payload, expected_view
                )
                self._advance(connection, record, 'cancelled', time.time())
                return self._fresh(connection, principal, identifier)
            if status not in TERMINAL:
                if not record['attempt']:
                    self._advance(connection, record, 'cancelled', time.time())
                else:
                    attempt_row = self._attempt(connection, record)
                    self._stop_in(
                        connection, record, attempt_row, time.time(), 'cancelled', 'cancelled'
                    )
            public = self._fresh(connection, principal, identifier)
            self.assets._event(connection, principal, event_key, _CANCEL_ACTION, payload, public)
            return public

    def retry(self, principal, identifier, *, expected_generation, event_key):
        from improvement_operation_retry import OperationRetry

        return OperationRetry(self).reserve(
            principal, identifier, expected_generation=expected_generation, event_key=event_key
        )
