"""Stored history of improvement role operations.

Rows are written inside the caller's transaction and only describe work; nothing in this
module ever dispatches a native engine call."""

from __future__ import annotations

import json
import secrets
import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_experiment_protocol import definition
from improvement_experiments import ExperimentRecords, _generation, _identifier
from improvement_operation_protocol import operation_request
from improvement_trial_records import _brain

# Request fields that must agree with their dedicated columns.
_MIRRORED_FIELDS = (
    'experiment_id',
    'context_id',
    'kind',
    'role',
    'purpose',
    'candidate_id',
    'parent_id',
    'input_hash',
)
# Columns returned to callers, after the operation id.
_PUBLIC_COLUMNS = (
    'experiment_id',
    'context_id',
    'kind',
    'role',
    'purpose',
    'candidate_id',
    'parent_id',
    'request_hash',
    'input_hash',
    'status',
    'generation',
    'attempt',
    'created_at',
)
# Experiment phases in which each operation kind may be created or started.
_PHASES_BY_KIND = {
    'semantic': ('proposing', 'probing', 'comparing'),
    'compose': ('probing', 'comparing'),
}
_DEFAULT_PHASES = ('proposing',)
# Schema version that introduced the operations table.
_OPERATIONS_SCHEMA = 6

_SELECT_OPERATION = 'SELECT * FROM improvement_operations WHERE id=? AND brain_id=?'


def _phases_for(kind) -> tuple:
    return _PHASES_BY_KIND.get(kind, _DEFAULT_PHASES)


def _fetch(connection, sql, params):
    return connection.execute(sql, params).fetchone()


def _compose_permission(*args, **kwargs):
    # Imported lazily: the permissions module imports this one.
    from improvement_compose_permissions import operation_permission

    return operation_permission(*args, **kwargs)


class OperationRecords:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_operation_store_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.experiments = ExperimentRecords(assets)

    @staticmethod
    def _public(row):
        """Public view of a row, after proving the stored request still matches it."""
        stored = operation_request(json.loads(row['request_json']))
        intact = IM._hash(stored) == row['request_hash'] and (
            stored['input_hash'] == row['input_blob_hash']
        )
        if not intact or any(stored[field] != row[field] for field in _MIRRORED_FIELDS):
            raise IM.ConflictError('operation_request_changed')
        view = {'operation_id': row['id']}
        view.update((column, row[column]) for column in _PUBLIC_COLUMNS)
        return view

    def _open(self):
        return closing(self.store._conn())

    def _require_own_transaction(self, connection) -> None:
        IC.CaseStore(self.assets)._own_transaction(connection)

    def _tables_ready(self) -> bool:
        return IM._schema_version(self.store) >= _OPERATIONS_SCHEMA

    def get(self, principal, operation_id):
        brain_id = _brain(principal)
        _identifier(operation_id)
        if not self._tables_ready():
            raise PermissionError('operation_unavailable')
        with self._open() as connection:
            found = _fetch(connection, _SELECT_OPERATION, (operation_id, brain_id))
            if found is None:
                raise PermissionError('operation_unavailable')
            return self._public(found)

    def list(self, principal, experiment_id):
        brain_id = _brain(principal)
        _identifier(experiment_id)
        if not self._tables_ready():
            return []
        query = (
            'SELECT * FROM improvement_operations WHERE experiment_id=? AND brain_id=? ORDER BY id'
        )
        with self._open() as connection:
            # Raises when the experiment is not visible to this brain.
            self.experiments._row(connection, brain_id, experiment_id)
            rows = connection.execute(query, (experiment_id, brain_id)).fetchall()
            return [self._public(found) for found in rows]

    @staticmethod
    def _refuse_if_sealed(connection, experiment_id, brain_id):
        selection = _fetch(
            connection,
            'SELECT 1 FROM improvement_experiment_selections WHERE experiment_id=? AND brain_id=?',
            (experiment_id, brain_id),
        )
        if selection:
            raise IM.ConflictError('experiment_sealed')

    @staticmethod
    def _require_dependency(connection, request, brain_id, experiment):
        """Semantic reviews need their candidate and repairs their parent proposal."""
        kind = request['kind']
        if kind == 'semantic':
            sql = (
                'SELECT 1 FROM improvement_skill_candidates WHERE id=? AND brain_id=? '
                'AND experiment_id=? AND context_id=?'
            )
            params = (request['candidate_id'], brain_id, experiment['id'], experiment['context_id'])
            if _fetch(connection, sql, params) is None:
                raise PermissionError('operation_candidate_unavailable')
        elif kind == 'repair':
            sql = (
                'SELECT 1 FROM improvement_operations WHERE id=? AND brain_id=? '
                "AND experiment_id=? AND kind='propose'"
            )
            params = (request['parent_id'], brain_id, experiment['id'])
            if _fetch(connection, sql, params) is None:
                raise PermissionError('operation_parent_unavailable')

    def _create_in(
        self, connection, principal, request, input_blob_hash, *, expected_generation, event_key
    ):
        """Store the exact input the host prepared. Creating a row never reserves a call."""
        self._require_own_transaction(connection)
        brain_id = _brain(principal)
        spec = operation_request(request)
        _generation(expected_generation)
        IC._digest(input_blob_hash)
        if spec['input_hash'] != input_blob_hash:
            raise IM.ConflictError('operation_input_changed')
        payload = {
            'request': spec,
            'input_blob_hash': input_blob_hash,
            'expected_generation': expected_generation,
        }
        earlier = self.assets._replay(connection, brain_id, event_key, 'operation_create', payload)
        if earlier is not None:
            return earlier

        experiment = self.experiments._row(connection, brain_id, spec['experiment_id'])
        self.experiments._public(experiment)
        current_state = (
            experiment['generation'] == expected_generation
            and experiment['phase'] in _phases_for(spec['kind'])
            and experiment['context_id'] == spec['context_id']
            and experiment['definition_hash'] == spec['definition_hash']
        )
        if not current_state:
            raise IM.ConflictError('experiment_state_stale')
        self._refuse_if_sealed(connection, experiment['id'], brain_id)
        bound = definition(json.loads(experiment['definition_json']))
        self.experiments._bound_in(connection, brain_id, bound, bound['context_generation'])

        composing = spec['kind'] == 'compose'
        if composing:
            _compose_permission(connection, self.assets, principal, spec)
        else:
            self._require_dependency(connection, spec, brain_id, experiment)

        clash = _fetch(
            connection,
            'SELECT 1 FROM improvement_operations WHERE experiment_id=? AND brain_id=? '
            'AND kind=? AND candidate_id IS ?',
            (experiment['id'], brain_id, spec['kind'], spec['candidate_id']),
        )
        if clash:
            raise IM.ConflictError('operation_already_created')

        new_id = 'io_' + secrets.token_hex(12)
        now = time.time()
        values = (
            new_id,
            brain_id,
            experiment['id'],
            experiment['context_id'],
            spec['kind'],
            spec['role'],
            spec['purpose'],
            spec['candidate_id'],
            spec['parent_id'],
            IM._hash(spec),
            IM._json(spec),
            spec['input_hash'],
            input_blob_hash,
            now,
            now,
        )
        connection.execute(
            'INSERT INTO improvement_operations '
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',1,0,?,?)",
            values,
        )
        connection.execute(
            'UPDATE improvement_experiments SET generation=generation+1,updated_at=? '
            'WHERE id=? AND brain_id=?',
            (now, experiment['id'], brain_id),
        )
        stored = _fetch(connection, _SELECT_OPERATION, (new_id, brain_id))
        created = self._public(stored)
        self.assets._event(connection, principal, event_key, 'operation_create', payload, created)
        if composing:
            # The permission is bound to the stored operation once it exists.
            _compose_permission(connection, self.assets, principal, spec, operation=stored)
        return created

    def _reserve_attempt_in(
        self, connection, principal, operation_id, *, expected_generation, event_key
    ):
        """Reserve the single real role call for an operation in one transaction. Starting
        the engine is someone else's job."""
        from agent_ledger import CallLedger

        self._require_own_transaction(connection)
        brain_id = _brain(principal)
        _identifier(operation_id)
        _generation(expected_generation)
        payload = {'operation_id': operation_id, 'expected_generation': expected_generation}
        earlier = self.assets._replay(connection, brain_id, event_key, 'operation_reserve', payload)
        if earlier is not None:
            return earlier

        operation = _fetch(connection, _SELECT_OPERATION, (operation_id, brain_id))
        if operation is None:
            raise PermissionError('operation_unavailable')
        self._public(operation)
        untouched = (
            operation['generation'] == expected_generation
            and operation['status'] == 'pending'
            and operation['attempt'] == 0
        )
        if not untouched:
            raise IM.ConflictError('operation_state_stale')

        experiment = self.experiments._row(connection, brain_id, operation['experiment_id'])
        self.experiments._public(experiment)
        bound = definition(json.loads(experiment['definition_json']))
        request = operation_request(json.loads(operation['request_json']))
        current_state = (
            experiment['phase'] in _phases_for(operation['kind'])
            and experiment['context_id'] == operation['context_id']
            and experiment['definition_hash'] == request['definition_hash']
        )
        if not current_state:
            raise IM.ConflictError('experiment_state_stale')
        self._refuse_if_sealed(connection, experiment['id'], brain_id)
        self.experiments._bound_in(connection, brain_id, bound, bound['context_generation'])
        if operation['kind'] == 'compose':
            _compose_permission(connection, self.assets, principal, request, operation=operation)

        execution_ref = 'improvement_operation:' + operation_id
        now = time.time()
        call_id = CallLedger(self.store).reserve(
            purpose=operation['purpose'],
            reason_ref=f'{execution_ref}:attempt:1',
            brain_id=brain_id,
            context_ref='improvement:' + operation['experiment_id'],
            mirror_ref=execution_ref,
            obligation=True,
            attempt=1,
            now=now,
            c=connection,
        )
        if call_id is None:
            raise IM.ConflictError('operation_call_capacity_unavailable')
        connection.execute(
            'INSERT INTO improvement_operation_attempts '
            '(operation_id,brain_id,attempt,status,call_id,created_at,updated_at) '
            "VALUES(?,?,1,'reserved',?,?,?)",
            (operation_id, brain_id, call_id, now, now),
        )
        connection.execute(
            'UPDATE improvement_operations '
            "SET status='reserved',generation=generation+1,attempt=1,updated_at=? "
            'WHERE id=? AND brain_id=?',
            (now, operation_id, brain_id),
        )
        reserved = self._public(_fetch(connection, _SELECT_OPERATION, (operation_id, brain_id)))
        self.assets._event(connection, principal, event_key, 'operation_reserve', payload, reserved)
        return reserved
