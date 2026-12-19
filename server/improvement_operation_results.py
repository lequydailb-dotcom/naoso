"""Stored raw results of a role operation (product, checks), kept apart from proposal acceptance.

A finished operation leaves one immutable report per attempt. Reading it back later is a cold
read: it re-proves every binding (hashes, request, engine pin, native decisions) and never
refreshes a source or starts new work.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import closing
from typing import Any, Callable, NamedTuple

import improvement_store as IM
import improvement_usage as IU
from improvement_blobs import AssetUnavailable
from improvement_operation_checks import execution_checks
from improvement_operation_execution import OperationExecution
from improvement_trial_evidence import decode_trace
from improvement_trial_records import _brain
from improvement_qualification_records import require_product_store

_ATTEMPT_KEY = 'operation_id=? AND brain_id=? AND attempt=?'
_SELECT_OPERATION = 'SELECT * FROM improvement_operations WHERE id=? AND brain_id=?'
_SELECT_RESULTS = 'SELECT * FROM improvement_operation_results WHERE ' + _ATTEMPT_KEY
_SELECT_WORKSPACE = (
    'SELECT workspace_json FROM improvement_operation_attempts WHERE ' + _ATTEMPT_KEY
)
_SELECT_CONTEXT = 'SELECT * FROM improvement_trial_contexts WHERE id=? AND brain_id=?'
_SELECT_TRACE = (
    'SELECT * FROM improvement_operation_observations WHERE ' + _ATTEMPT_KEY + ' ORDER BY sequence'
)
_INSERT_RESULT = 'INSERT INTO improvement_operation_results VALUES(?,?,?,?,?,?,?)'
_CLOSE_ATTEMPT = (
    'UPDATE improvement_operation_attempts '
    'SET status=?,result_json=?,lease_token=NULL,lease_until=NULL,updated_at=? '
    'WHERE ' + _ATTEMPT_KEY
)
_TRACE_ENDINGS = ('worker_complete', 'drained')
_KIND = 'operation'


class _NativeProof(NamedTuple):
    """What the native (version 2) check established, reused inside the final transaction."""

    packets: list
    native: dict
    decisions: Any
    scope: Any
    read_decision: Callable


def _payload_hashes(observations) -> list:
    return [item['payload_hash'] for item in observations]


def _report_bound(value, record, identifier, attempt, request_hash) -> bool:
    """Does a stored report still belong to this record, operation, attempt and request?"""
    return (
        IM._hash(value) == record['result_hash']
        and value.get('operation_id') == identifier
        and type(value.get('attempt')) is int
        and value['attempt'] == attempt
        and value.get('request_hash') == request_hash
    )


def _trace_whole(trace) -> bool:
    """A trace ends with the worker's last word, has no late packet and no gap in its numbering."""
    if not trace or trace[-1]['kind'] not in _TRACE_ENDINGS:
        return False
    return all(
        not item['late'] and item['sequence'] == position for position, item in enumerate(trace, 1)
    )


def _manifest_matches(manifest, materialization_hash, identifier, brain, request_hash) -> bool:
    return (
        IM._hash(manifest) == materialization_hash
        and manifest['operation_id'] == identifier
        and manifest['brain_id'] == brain
        and IM._hash(manifest['request']) == request_hash
    )


def _overall_verdict(checks) -> str:
    verdicts = {item['verdict'] for item in checks}
    if 'fail' in verdicts:
        return 'fail'
    return 'unknown' if 'unknown' in verdicts else 'pass'


def _call_status(checks) -> str:
    """How the engine call is settled, from the completion check alone."""
    completion = next((item['verdict'] for item in checks if item['id'] == 'completion'), 'unknown')
    return {'pass': 'ok', 'fail': 'error'}.get(completion, 'interrupted')


def _recheck_stored_native(assets, principal, operation, value, key) -> None:
    """Re-authenticate a version 2 report: engine pin, encrypted trace and durable decisions."""
    import improvement_native_decisions as ND
    import improvement_native_trace_checks as NT
    import improvement_trial_records as TR

    brain = key[1]
    with closing(assets.store._conn()) as db:
        stored = db.execute(_SELECT_WORKSPACE, key).fetchone()
        workspace = json.loads(stored['workspace_json'])
        context = db.execute(_SELECT_CONTEXT, (operation['context_id'], brain)).fetchone()
        pin = TR.HostContextRecords(assets)._decode(context)['engine_config']
        if IM._hash(pin) != value['engine_config_hash']:
            raise AssetUnavailable('operation_result_binding_mismatch')
        observations = list(db.execute(_SELECT_TRACE, key))
        packets = NT.validated_history(
            observations,
            lambda item: decode_trace(assets.blobs, brain, item),
            kind=_KIND,
            receipt=workspace,
        )
        if _payload_hashes(observations) != value['trace_hashes']:
            raise AssetUnavailable('operation_result_trace_changed')
        scope = ND.attempt_scope(
            kind=_KIND,
            brain_id=brain,
            receipt=workspace,
            config_pin=pin,
            capability_hash=value['capability_hash'],
        )
        store = ND.NativeImageDecisionStore(assets)

        def decision_in_connection(joined):
            return store.read(principal, joined, scope_hash=scope, connection=db)

        reread = NT.reread_native_decisions(
            packets, kind=_KIND, receipt=workspace, read_decision=decision_in_connection
        )
        if reread != value.get('native_decisions'):
            raise AssetUnavailable('native_result_decisions_changed')


def _observations(db, row) -> list:
    key = (row['id'], row['brain_id'], row['attempt'])
    return [dict(item) for item in db.execute(_SELECT_TRACE, key)]


def _require_cold_read(assets, attempt) -> None:
    if type(assets) is not IM.ImprovementStore:
        raise TypeError('concrete_operation_result_store_required')
    if type(attempt) is not int or attempt not in (1, 2):
        raise ValueError('invalid_operation_result_attempt')


class OperationResults:
    """Writes an operation attempt's final report and reads stored reports back."""

    def __init__(self, execution: OperationExecution):
        if execution.__class__ is not OperationExecution:
            raise TypeError('concrete_operation_results_required')
        self.execution = execution

    def read(self, principal, identifier: str, attempt: int) -> dict:
        assets = self.execution.assets
        return self.read_stored(assets, principal, identifier, attempt)

    @staticmethod
    def read_stored(assets, principal, identifier: str, attempt: int) -> dict:
        """The one cold reader, shared by role owners and the proposals derived from them.

        Reading history authorizes no source refresh and no new execution. The native
        observations and the durable decisions are still required and re-checked.
        """
        from improvement_operation_records import OperationRecords

        _require_cold_read(assets, attempt)
        require_product_store(assets, principal)
        operations = OperationRecords(assets)
        operations.get(principal, identifier)
        key = (identifier, _brain(principal), attempt)
        brain = key[1]
        with closing(assets.store._conn()) as db:
            operation = db.execute(_SELECT_OPERATION, key[:2]).fetchone()
            if operation is None:
                raise PermissionError('operation_unavailable')
            operations._public(operation)
            records = list(db.execute(_SELECT_RESULTS, key))
        if not records:
            raise PermissionError('operation_result_unavailable')
        if len(records) > 1:
            raise AssetUnavailable('operation_result_ambiguous')
        record = records[0]
        value = json.loads(assets.blobs.read(brain, record['blob_hash']))
        if not _report_bound(value, record, identifier, attempt, operation['request_hash']):
            raise AssetUnavailable('operation_result_binding_mismatch')
        if value.get('version') != 2:
            return value
        _recheck_stored_native(assets, principal, operation, value, key)
        return value

    def artifact(self, principal, identifier: str, attempt: int) -> bytes:
        reference = self.read(principal, identifier, attempt)['artifact']
        if reference is None:
            raise PermissionError('operation_artifact_unavailable')
        content = self.execution.blobs.read(_brain(principal), reference['blob_hash'])
        intact = (
            hashlib.sha256(content).hexdigest() == reference['hash']
            and len(content) == reference['byte_size']
        )
        if not intact:
            raise AssetUnavailable('operation_artifact_changed')
        return content

    def _decoder(self, brain):
        return lambda item: decode_trace(self.execution.blobs, brain, item)

    def _prove_native(self, principal, brain, trace, workspace, manifest, pin, capability_hash):
        import improvement_native_decisions as ND
        import improvement_native_trace_checks as NT
        import improvement_operation_profile as OP

        packets = NT.validated_history(trace, self._decoder(brain), kind=_KIND, receipt=workspace)
        scope = ND.attempt_scope(
            kind=_KIND,
            brain_id=brain,
            receipt=workspace,
            config_pin=pin,
            capability_hash=capability_hash,
        )
        decisions = ND.NativeImageDecisionStore(self.execution.assets)

        def read_decision(joined):
            return decisions.read(principal, joined, scope_hash=scope)

        native = NT.validate_native_trace(
            packets,
            kind=_KIND,
            receipt=workspace,
            pin=pin,
            capability_hash=capability_hash,
            system_prompt=OP.operation_system_prompt(manifest),
            user_prompt=OP.operation_user_prompt(manifest),
            data_hash=manifest['request']['input_hash'],
            read_decision=read_decision,
        )
        NT.require_durable_allow(native)
        return _NativeProof(packets, native, decisions, scope, read_decision)

    def _store_outputs(self, brain, bodies):
        """Keep the single artifact and the single installation receipt the engine reported, if
        each one's content still matches its own hash."""
        events = [packet['event'] for packet in bodies if packet['type'] == 'engine_event']
        produced = [event for event in events if event.get('type') == 'artifact']
        receipts = [
            event for event in events if event.get('type') == 'operation_installation_receipt'
        ]
        artifact, installation = None, None
        if len(produced) == 1 and type(produced[0].get('content')) is str:
            content = produced[0]['content'].encode()
            if hashlib.sha256(content).hexdigest() == produced[0].get('hash'):
                stored = self.execution.blobs.write(brain, content)
                artifact = {'hash': stored, 'blob_hash': stored, 'byte_size': len(content)}
        if len(receipts) == 1:
            receipt = receipts[0].get('receipt')
            if type(receipt) is dict and IM._hash(receipt) == receipts[0].get('hash'):
                stored = self.execution.blobs.write(brain, IM._json(receipt).encode())
                installation = {'hash': stored, 'blob_hash': stored}
        return artifact, installation

    def _reprove_in(self, connection, principal, brain, row, workspace, proof):
        """Re-authenticate the encrypted bytes and durable decisions inside the final
        transaction itself, not through an earlier checker's view."""
        import improvement_native_trace_checks as NT

        current = NT.validated_history(
            _observations(connection, row), self._decoder(brain), kind=_KIND, receipt=workspace
        )
        if current != proof.packets:
            raise IM.ConflictError('operation_result_state_stale')
        reread = [
            proof.decisions.read(principal, joined, scope_hash=proof.scope, connection=connection)
            for joined in proof.native['joins']
        ]
        if reread != proof.native['decisions']:
            raise IM.ConflictError('native_result_decisions_changed')
        NT.require_durable_allow({'decisions': reread})

    def finish(
        self, principal, identifier: str, *, expected_generation, lease_token, capability_hash
    ) -> dict:
        import improvement_experiment_protocol as EP

        EP._digest(capability_hash)
        run = self.execution
        brain = _brain(principal)
        lease = (principal, identifier, expected_generation, lease_token)

        # Phase 1: read the leased attempt and its complete trace.
        with closing(run.store._conn()) as connection:
            require_product_store(run.assets, principal, connection=connection)
            row, attempt = run._leased(connection, *lease, time.time())
            prepared = run._current(connection, principal, row)
            ready = (
                row['status'] == 'running'
                and attempt['engine_at'] is not None
                and attempt['workspace_json'] is not None
            )
            if not ready:
                raise IM.ConflictError('operation_result_state_stale')
            trace = _observations(connection, row)
            if not _trace_whole(trace):
                raise IM.ConflictError('operation_trace_incomplete')
            workspace = json.loads(attempt['workspace_json'])
            materialization_hash = attempt['materialization_hash']
            request_hash, number = row['request_hash'], row['attempt']
        host_context = prepared[1]

        # Phase 2: check the workspace and the trace outside any transaction.
        run.host._snapshot_observe(principal, host_context)
        manifest = run.workspace.validate(workspace)
        if not _manifest_matches(manifest, materialization_hash, identifier, brain, request_hash):
            raise IM.ConflictError('operation_materialization_changed')
        proof = None
        if manifest['version'] == 2:  # native engine trace
            proof = self._prove_native(
                principal,
                brain,
                trace,
                workspace,
                manifest,
                host_context['engine_config'],
                capability_hash,
            )
            packets, bodies = proof.packets, proof.native['worker_bodies']
        else:
            if trace[-1]['kind'] != 'worker_complete':
                raise IM.ConflictError('operation_trace_incomplete')
            packets = list(map(self._decoder(brain), trace))
            bodies = packets  # a legacy trace is its own worker body list
        checks = execution_checks(
            host_context['engine_config'],
            manifest,
            workspace,
            packets,
            capability_hash,
            read_decision=proof.read_decision if proof else None,
        )
        artifact, installation = self._store_outputs(brain, bodies)
        report = {
            'version': 1 if proof is None else 2,
            'operation_id': identifier,
            'attempt': number,
            'request_hash': request_hash,
            'input_hash': workspace['input_hash'],
            'materialization_hash': materialization_hash,
            'engine_config_hash': manifest['engine_config_hash'],
            'capability_hash': capability_hash,
            'artifact': artifact,
            'installation': installation,
            'checks': checks,
            'verdict': _overall_verdict(checks),
            'usage': IU.operation_usage(manifest['request']['experiment_id'], identifier),
            'trace_hashes': _payload_hashes(trace),
            'business_proof': False,
        }
        if proof is not None:
            report['native_decisions'] = proof.native['decisions']
        report_blob = run.blobs.write(brain, IM._json(report).encode())
        call_status = _call_status(checks)
        passed = call_status == 'ok' and report['verdict'] != 'fail'
        status = 'completed' if passed else 'failed'
        run.host._snapshot_observe(principal, host_context)

        # Phase 3: publish, after proving nothing moved since phase 1.
        with run.store._Tx(run.store) as connection:
            require_product_store(run.assets, principal, connection=connection)
            row, attempt = run._leased(connection, *lease, time.time())
            unchanged = (
                row['status'] == 'running'
                and _observations(connection, row) == trace
                and attempt['materialization_hash'] == materialization_hash
                and attempt['workspace_json'] == IM._json(workspace)
                and run._current(connection, principal, row) == prepared
            )
            if not unchanged:
                raise IM.ConflictError('operation_result_state_stale')
            run.host._snapshot_observe(principal, host_context)
            run._current(connection, principal, row)
            if proof is not None:
                self._reprove_in(connection, principal, brain, row, workspace, proof)
            stamp = time.time()  # one clock reading for lease, ledger and rows
            run._leased(connection, *lease, stamp)
            call = run.bound_call(connection, row, attempt)
            pin = host_context['engine_config']
            call_matches = (
                call['engine_at'] == attempt['engine_at']
                and call['status'] in ('running', call_status)
                and call['engine'] == pin['provider']
                and call['model'] == pin['model']
            )
            if not call_matches:
                raise IM.ConflictError('operation_call_state_stale')
            if call['status'] == 'running':
                run.ledger._settle_in(
                    connection, attempt['call_id'], call_status, None, None, None, stamp
                )
            result_hash = IM._hash(report)
            record_id = 'ior_' + secrets.token_hex(12)
            connection.execute(
                _INSERT_RESULT,
                (record_id, identifier, brain, number, result_hash, report_blob, stamp),
            )
            connection.execute(
                _CLOSE_ATTEMPT, (status, IM._json(report), stamp, identifier, brain, number)
            )
            run._advance(connection, row, status, stamp)
            public = run._public(connection, run._row(connection, principal, identifier))
            outcome = {**public, 'result': report}
            subject = {'operation_id': identifier, 'attempt': number, 'result_hash': result_hash}
            run.assets._event(
                connection,
                principal,
                f'operation-result:{identifier}:{number}',
                'operation_result',
                subject,
                {**subject, 'status': status},
            )
            return outcome
