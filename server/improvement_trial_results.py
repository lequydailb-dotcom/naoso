"""Trial results written by the host: publishing a result and settling its engine call happen in
the same durable transaction, and every later read re-proves what the result points at."""

from __future__ import annotations

import json
import secrets
import tempfile
import time
from contextlib import closing
from functools import partial
from pathlib import Path

import improvement_cases as IC
import improvement_evaluation as EVAL
import improvement_store as IM
import improvement_usage as IU
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from improvement_qualification_records import require_product_store
from improvement_trial_checks import execution_invariants
from improvement_trial_evidence import TrialEvidence
from improvement_trial_products import TrialProducts

_OBSERVATIONS_SQL = (
    'SELECT * FROM improvement_trial_observations '
    'WHERE trial_id=? AND attempt=? ORDER BY sequence'
)
_INSERT_RESULT_SQL = 'INSERT INTO improvement_trial_results VALUES(?,?,?,?,?,?,?)'

# Per request version: which stored report fields must still equal which request fields.
# Checked in this order, stopping at the first mismatch.
_REPORT_LINEAGE = {
    4: (('experiment_lineage', 'lineage'), ('effective_view', 'view')),
    2: (('experiment_lineage', 'lineage'),),
    3: (('preparation_lineage', 'preparation'),),
}
_REPORT_CHANGED = {
    4: 'view_trial_result_changed',
    2: 'experiment_trial_result_changed',
    3: 'preparation_trial_result_changed',
}


def _guard(callback, request):
    """Ask the live authority callback again and refuse if it drifted from what the request pinned."""
    if not callable(callback):
        raise ValueError('trial_live_guard_required')
    current = IC._frozen(callback())
    pinned = {
        'baseline_context_hash': request['baseline_context_hash'],
        'target_generations': request['target_generations'],
    }
    for name in ('scope_hash', 'grant_hash', 'engine_config_hash'):
        pinned[name] = request['pins'][name]
    if current != pinned:
        raise IM.ConflictError('trial_live_authority_changed')
    return current


def _verdict(values):
    verdicts = list(values)
    if 'fail' in verdicts:
        return 'fail'
    if not verdicts or 'unknown' in verdicts:
        return 'unknown'
    return 'pass'


def _trace_summary(records):
    return {
        'count': len(records),
        'last_sequence': records[-1]['sequence'],
        'hash': IM._hash([[record['sequence'], record['payload_hash']] for record in records]),
    }


def _private_case(blobs, brain, case):
    """The evaluator-only half of a case: its id, its decoded answer and its evaluator refs."""
    return {
        'id': case['id'],
        'answer': json.loads(blobs.read(brain, case['answer_hash'])),
        'evaluator_refs': case['evaluator_refs'],
    }


def _new_result_id():
    return 'ir_' + secrets.token_hex(12)


def _lineage_check(version):
    """(loader, error) proving the lineage of a versioned request, or None for plain requests."""
    if version == 4:
        from improvement_view_lineage import load_view_lineage

        return load_view_lineage, 'view_trial_request_changed'
    if version == 3:
        from improvement_preparation_lineage import load_preparation_lineage

        return load_preparation_lineage, 'preparation_trial_request_changed'
    if version == 2:
        from improvement_experiment_lineage import load_lineage

        return load_lineage, 'experiment_trial_request_changed'
    return None


def _report_matches_request(report, request, trial, identifier, attempt):
    version = request.get('version')
    if report.get('version') != version:
        return False
    if report.get('trial_id') != identifier or report.get('attempt') != attempt:
        return False
    if report.get('request_hash') != trial['request_hash']:
        return False
    for report_key, request_key in _REPORT_LINEAGE[version]:
        if report.get(report_key) != request[request_key]:
            return False
    return True


def _stamp_lineage(report, request):
    version = request.get('version')
    if version == 4:
        report.update(
            version=4,
            request_hash=IM._hash(request),
            experiment_lineage=request['lineage'],
            effective_view=request['view'],
        )
    elif version == 2:
        report.update(
            version=2, request_hash=IM._hash(request), experiment_lineage=request['lineage']
        )
    elif version == 3:
        report.update(
            version=3, request_hash=IM._hash(request), preparation_lineage=request['preparation']
        )


def _encoded_report(report):
    encoded = IM._json(report).encode('utf-8')
    if len(encoded) > MAX_ASSET_BYTES:
        raise ValueError('trial_result_too_large')
    return encoded


class TrialResults:
    def __init__(self, trials):
        self.trials = trials

    # ---------------------------------------------------------------- reading

    def _prove_lineage(self, connection, brain, request, trial, identifier):
        check = _lineage_check(request.get('version'))
        if check is None:
            return
        loader, failure = check
        if IM._hash(request) != trial['request_hash']:
            raise AssetUnavailable(failure)
        loader(
            connection,
            brain,
            request,
            blobs=self.trials.blobs,
            current=False,
            require_link=True,
            trial_id=identifier,
        )

    def _stored_report(self, connection, brain, identifier, attempt, result_id):
        attempt_row = connection.execute(
            'SELECT result_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=?',
            (identifier, attempt),
        ).fetchone()
        if not attempt_row or not attempt_row[0]:
            raise PermissionError('trial_result_unavailable')
        pointer = json.loads(attempt_row[0])
        stored = connection.execute(
            'SELECT * FROM improvement_trial_results '
            'WHERE id=? AND trial_id=? AND brain_id=? AND attempt=?',
            (result_id or pointer['result_id'], identifier, brain, attempt),
        ).fetchone()
        if stored is None:
            raise PermissionError('trial_result_unavailable')
        if result_id is None:
            same_target = (
                stored['result_hash'] == pointer['result_hash']
                and stored['blob_hash'] == pointer['blob_hash']
            )
            if not same_target:
                raise AssetUnavailable('trial_result_reference_changed')
        report = json.loads(self.trials.blobs.read(brain, stored['blob_hash']))
        if IM._hash(report) != stored['result_hash']:
            raise AssetUnavailable('trial_result_hash_mismatch')
        return report

    def _recheck_native(self, connection, principal, brain, identifier, attempt, request, report):
        """Prove a stored native report still matches its observation trace and the image
        decisions that were durably recorded for it."""
        records = list(connection.execute(_OBSERVATIONS_SQL, (identifier, attempt)))
        from improvement_native_trace_checks import reread_native_decisions, validated_history
        from improvement_native_decisions import NativeImageDecisionStore, attempt_scope

        saved_attempt = connection.execute(
            'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=?',
            (identifier, attempt),
        ).fetchone()
        receipt = json.loads(saved_attempt['workspace_json'])
        evidence = TrialEvidence(self.trials)
        packets = validated_history(
            records,
            lambda record: evidence._decode(brain, record),
            kind='trial',
            receipt=receipt,
        )
        if _trace_summary(records) != report['trace']:
            raise AssetUnavailable('trial_result_trace_changed')
        scope = attempt_scope(
            kind='trial',
            brain_id=brain,
            receipt=receipt,
            config_pin=request['engine_config'],
            capability_hash=report['capability_hash'],
        )
        image_store = NativeImageDecisionStore(self.trials.assets)

        def recorded_decision(joined):
            return image_store.read(principal, joined, scope_hash=scope, connection=connection)

        reread = reread_native_decisions(
            packets, kind='trial', receipt=receipt, read_decision=recorded_decision
        )
        if reread != report['native_decisions']:
            raise AssetUnavailable('native_result_decisions_changed')

    def read(self, principal, identifier, attempt, *, result_id=None):
        brain = IM._brain(principal)
        if type(attempt) is not int or not 1 <= attempt < 2**63:
            raise ValueError('invalid_trial_attempt')
        if IM._schema_version(self.trials.store) < 3:
            raise PermissionError('trial_result_unavailable')
        with closing(self.trials.store._conn()) as connection:
            require_product_store(self.trials.assets, principal, connection=connection)
            trial = self.trials._row(connection, brain, identifier)
            request = json.loads(trial['request_json'])
            self._prove_lineage(connection, brain, request, trial, identifier)
            report = self._stored_report(connection, brain, identifier, attempt, result_id)
            version = request.get('version')
            if version in _REPORT_CHANGED and not _report_matches_request(
                report, request, trial, identifier, attempt
            ):
                raise AssetUnavailable(_REPORT_CHANGED[version])
            if 'native_decisions' in report:
                self._recheck_native(
                    connection, principal, brain, identifier, attempt, request, report
                )
            return report

    # ---------------------------------------------------------------- owner recheck

    def reevaluate(
        self, principal, identifier, attempt, *, expected_generation, event_key, checker_registry
    ):
        """Add a new evaluation of a finished trial's stored product. The execution itself is
        never reopened and nothing is queried again."""
        from improvement_trial_decisions import OwnerDecisionStore
        from improvement_trials import TERMINAL

        brain = IM._brain(principal)
        valid_numbers = (
            type(expected_generation) is int
            and expected_generation >= 1
            and type(attempt) is int
            and attempt >= 1
        )
        if not valid_numbers:
            raise IM.ConflictError('trial_reevaluation_stale')
        event_payload = {
            'trial_id': identifier,
            'attempt': attempt,
            'expected_generation': expected_generation,
        }
        owners = OwnerDecisionStore(self.trials)
        store = self.trials.store
        with store._Tx(store) as connection:
            require_product_store(self.trials.assets, principal, connection=connection)
            earlier = self.trials.assets._replay(
                connection, brain, event_key, 'trial_reevaluate', event_payload
            )
            if earlier is not None:
                return earlier
            trial_row, attempt_row, case, contract, contract_hash = owners._context(
                connection, brain, identifier, attempt
            )
            finished = (
                trial_row['generation'] == expected_generation
                and trial_row['status'] in TERMINAL
                and attempt_row['status'] in TERMINAL
                and attempt_row['result_json']
            )
            if not finished:
                raise IM.ConflictError('trial_reevaluation_stale')
            old_pointer = json.loads(attempt_row['result_json'])
            previous = self.read(principal, identifier, attempt)
            artifact = TrialProducts(self.trials)._row(
                connection, 'improvement_trial_artifacts', brain, identifier, attempt
            )
            content = self.trials.blobs.read(brain, artifact['content_hash'])
            unchanged = (
                artifact['path'] == contract['output']['path']
                and len(content) == artifact['byte_size']
                and artifact['content_hash'] == previous['artifact_hash']
                and contract_hash == previous['contract_hash']
            )
            if not unchanged:
                raise IM.ConflictError('trial_product_changed')
            private = _private_case(self.trials.blobs, brain, case)
            owner_decisions = owners.decisions(principal, identifier, attempt)
            decision_ids = [
                found[0]
                for found in connection.execute(
                    'SELECT id FROM improvement_trial_owner_decisions '
                    'WHERE trial_id=? AND attempt=? ORDER BY id',
                    (identifier, attempt),
                )
            ]
        # Evaluate the stored artifact bytes, not the workspace: the workspace may already be
        # cleaned up, and an owner editing some other file must not change what is checked.
        with tempfile.TemporaryDirectory(prefix='trial-recheck-') as scratch:
            staged = Path(scratch) / IC.output_path(artifact['path'])
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(content)
            evaluation = EVAL.evaluate_trial(
                contract, scratch, private, checker_registry, owner_decisions=owner_decisions
            )
        report = dict(previous)
        report['evaluation'] = evaluation
        report['previous_result_id'] = old_pointer['result_id']
        report['evaluation_origin'] = 'owner_recheck'
        report['owner_decision_ids'] = decision_ids
        mandatory_verdicts = [item['verdict'] for item in previous['mandatory']]
        report['verdict'] = _verdict([evaluation['verdict'], *mandatory_verdicts])
        encoded = _encoded_report(report)
        with store._Tx(store) as connection:
            require_product_store(self.trials.assets, principal, connection=connection)
            earlier = self.trials.assets._replay(
                connection, brain, event_key, 'trial_reevaluate', event_payload
            )
            if earlier is not None:
                return earlier
            trial_row, latest_attempt, _case, _contract, _hash = owners._context(
                connection, brain, identifier, attempt
            )
            still_same = (
                trial_row['generation'] == expected_generation
                and trial_row['status'] in TERMINAL
                and latest_attempt['result_json'] == attempt_row['result_json']
            )
            if not still_same:
                raise IM.ConflictError('trial_reevaluation_stale')
            checked_output = evaluation['output_hash']
            if checked_output is not None and checked_output != previous['artifact_hash']:
                raise IM.ConflictError('trial_evaluation_output_mismatch')
            blob = self.trials.blobs.write(brain, encoded)
            result_id, written_at = _new_result_id(), time.time()
            report_hash = IM._hash(report)
            connection.execute(
                _INSERT_RESULT_SQL,
                (result_id, identifier, brain, attempt, report_hash, blob, written_at),
            )
            replacement = {'result_id': result_id, 'result_hash': report_hash, 'blob_hash': blob}
            connection.execute(
                'UPDATE improvement_trial_attempts SET result_json=?,updated_at=? '
                'WHERE trial_id=? AND attempt=?',
                (IM._json(replacement), written_at, identifier, attempt),
            )
            connection.execute(
                'UPDATE improvement_trials SET generation=generation+1,updated_at=? WHERE id=?',
                (written_at, identifier),
            )
            public = self.trials._public(
                connection, self.trials._row(connection, brain, identifier)
            )
            self.trials.assets._event(
                connection, principal, event_key, 'trial_reevaluate', event_payload, public
            )
            return public

    # ---------------------------------------------------------------- finishing a run

    def _artifact_hash(self, connection, row, workspace, contract):
        saved = connection.execute(
            'SELECT * FROM improvement_trial_artifacts WHERE trial_id=? AND attempt=?',
            (row['id'], row['attempt']),
        ).fetchone()
        if not saved:
            return None
        if saved['path'] != contract['output']['path']:
            raise IM.ConflictError('trial_output_changed')
        kept = self.trials.blobs.read(row['brain_id'], saved['content_hash'])
        try:
            on_disk = EVAL._artifact(workspace['output_root'], saved['path'])
        except EVAL._Unavailable as error:
            raise IM.ConflictError('trial_output_changed') from error
        if len(kept) != saved['byte_size'] or on_disk.content != kept:
            raise IM.ConflictError('trial_output_changed')
        return saved['content_hash']

    def _native_trace(self, principal, brain, connection, request, manifest, workspace, run):
        """Validate a native (manifest v4/v5) trace inside the first transaction.

        Fills `run` with what the publishing transaction needs to look at it again."""
        from improvement_native_trace_checks import (
            require_durable_allow,
            validate_native_trace,
            validated_history,
        )
        from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
        from improvement_sandbox import trial_system_prompt

        records, packets = run['records'], run['packets']
        by_sequence = {record['sequence']: packet for record, packet in zip(records, packets)}
        validated_history(
            records,
            lambda record: by_sequence[record['sequence']],
            kind='trial',
            receipt=workspace,
        )
        scope = attempt_scope(
            kind='trial',
            brain_id=brain,
            receipt=workspace,
            config_pin=request['engine_config'],
            capability_hash=run['capability_hash'],
        )
        image_store = NativeImageDecisionStore(self.trials.assets)
        run['validated_history'] = validated_history
        run['image_store'] = image_store
        run['scope'] = scope
        run['decision_reader'] = lambda joined: image_store.read(
            principal, joined, scope_hash=scope
        )
        user_prompt = IM._json(
            {
                'task': manifest['case']['task'],
                'fixtures': [
                    {'snapshot_id': fixture['snapshot_id'], 'source': fixture['source']}
                    for fixture in manifest['case']['fixtures']
                ],
            }
        )
        native = validate_native_trace(
            packets,
            kind='trial',
            receipt=workspace,
            pin=request['engine_config'],
            capability_hash=run['capability_hash'],
            system_prompt=trial_system_prompt(manifest),
            user_prompt=user_prompt,
            data_hash=workspace['input_hash'],
            read_decision=lambda joined: image_store.read(
                principal, joined, scope_hash=scope, connection=connection
            ),
            tool_policy='baseline_inline' if manifest['version'] == 5 else 'pinned_skill',
        )
        require_durable_allow(native)
        run['require_durable_allow'] = require_durable_allow
        return native

    def _prepare_finish(self, principal, brain, identifier, request, lease, capability_hash):
        """First transaction of `finish`: everything the checkers need, read under the lease."""
        expected_generation, lease_token = lease
        store = self.trials.store
        with store._Tx(store) as connection:
            require_product_store(self.trials.assets, principal, connection=connection)
            row, attempt = self.trials._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            if row['status'] != 'evaluating' or attempt['engine_at'] is None:
                raise IM.ConflictError('trial_evaluation_stale')
            case = self.trials._current(
                connection, brain, request, trial_id=row['id'], principal=principal
            )
            workspace = json.loads(attempt['workspace_json'])
            manifest = self.trials.workspace.validate(workspace)
            if IM._hash(manifest) != attempt['materialization_hash']:
                raise IM.ConflictError('trial_materialization_drift')
            contract_hash = request['pins']['contract_hash']
            contract = json.loads(
                connection.execute(
                    'SELECT contract_json FROM improvement_contracts '
                    'WHERE brain_id=? AND manifest_hash=?',
                    (brain, contract_hash),
                ).fetchone()[0]
            )
            if IM._hash(contract) != request['pins']['contract_hash']:
                raise IM.ConflictError('trial_contract_drift')
            TrialProducts(self.trials)._products(
                connection, row, principal=principal, capability_hash=capability_hash
            )
            records = list(connection.execute(_OBSERVATIONS_SQL, (identifier, row['attempt'])))
            evidence = TrialEvidence(self.trials)
            run = {
                'capability_hash': capability_hash,
                'records': records,
                'packets': [evidence._decode(brain, record) for record in records],
                'evidence': evidence,
                'native': None,
                'decision_reader': None,
                'workspace': workspace,
                'manifest': manifest,
                'contract': contract,
            }
            if manifest['version'] in (4, 5):
                run['native'] = self._native_trace(
                    principal, brain, connection, request, manifest, workspace, run
                )
            run['artifact_hash'] = self._artifact_hash(connection, row, workspace, contract)
            run['private'] = _private_case(self.trials.blobs, brain, case)
            run['number'] = row['attempt']
        return run

    def _build_report(self, identifier, request, run, evaluation, mandatory, guard_value):
        native = run['native']
        bodies = run['packets'] if native is None else native['worker_bodies']
        terminal = next(
            packet['event']
            for packet in bodies
            if packet['type'] == 'engine_event' and packet['event'].get('type') == 'terminal'
        )
        status = 'failed' if terminal['is_error'] else 'completed'
        all_verdicts = [evaluation['verdict'], *(item['verdict'] for item in mandatory)]
        report = {
            'version': 1,
            'trial_id': identifier,
            'attempt': run['number'],
            'execution_status': status,
            'artifact_hash': run['artifact_hash'],
            'contract_hash': request['pins']['contract_hash'],
            'evaluation': evaluation,
            'mandatory': mandatory,
            'usage': run['usage'],
            'verdict': _verdict(all_verdicts),
            'capability_hash': run['capability_hash'],
            'live_guard': guard_value,
            'trace': _trace_summary(run['records']),
        }
        if native is not None:
            report['native_decisions'] = native['decisions']
        _stamp_lineage(report, request)
        return report, status

    def _recheck_native_before_publish(self, connection, principal, brain, identifier, run):
        number, records = run['number'], run['records']
        latest = list(connection.execute(_OBSERVATIONS_SQL, (identifier, number)))
        if [dict(item) for item in latest] != [dict(item) for item in records]:
            raise IM.ConflictError('trial_result_trace_changed')
        evidence = run['evidence']
        latest_packets = run['validated_history'](
            latest,
            lambda record: evidence._decode(brain, record),
            kind='trial',
            receipt=run['workspace'],
        )
        if latest_packets != run['packets']:
            raise IM.ConflictError('trial_result_trace_changed')
        image_store, scope = run['image_store'], run['scope']
        current_decisions = [
            image_store.read(principal, joined, scope_hash=scope, connection=connection)
            for joined in run['native']['joins']
        ]
        if current_decisions != run['native']['decisions']:
            raise IM.ConflictError('native_result_decisions_changed')
        run['require_durable_allow']({'decisions': current_decisions})

    def finish(
        self,
        principal,
        identifier,
        *,
        expected_generation,
        lease_token,
        capability_hash,
        live_guard,
        checker_registry,
    ):
        """The runner's internal entry point. No report, verdict or actor is ever taken from JSON.

        The live guard and the checker registry are trusted host objects; the worker never sees
        this lease or these callables. Checkers run outside any SQLite write transaction, and
        authority and the exact output are proven again right before the result is published
        and its existing engine call is settled."""
        brain = IM._brain(principal)
        IC._digest(capability_hash)
        require_product_store(self.trials.assets, principal)
        request = self.trials.get(principal, identifier)['request']
        confirm_authority = partial(_guard, live_guard, request)
        guard_value = confirm_authority()
        lease = (expected_generation, lease_token)
        run = self._prepare_finish(principal, brain, identifier, request, lease, capability_hash)
        workspace, contract, number = run['workspace'], run['contract'], run['number']
        # Host checkers can do slow isolated work, so no write lock is held across them; a
        # checker that fails is never read as permission to query again.
        mandatory = execution_invariants(
            request,
            run['manifest'],
            workspace,
            run['packets'],
            capability_hash,
            contract=contract,
            read_decision=run['decision_reader'],
        )
        from improvement_trial_decisions import OwnerDecisionStore

        owner_decisions = OwnerDecisionStore(self.trials).decisions(principal, identifier, number)
        evaluation = EVAL.evaluate_trial(
            contract,
            workspace['output_root'],
            run['private'],
            checker_registry,
            owner_decisions=owner_decisions,
        )
        run['usage'] = IU.trial_usage(request['pins']['experiment_id'], identifier)
        confirm_authority()
        report, status = self._build_report(
            identifier, request, run, evaluation, mandatory, guard_value
        )
        encoded = _encoded_report(report)
        report_hash = IM._hash(report)
        store = self.trials.store
        with store._Tx(store) as connection:
            require_product_store(self.trials.assets, principal, connection=connection)
            row, attempt = self.trials._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            if row['status'] != 'evaluating' or row['attempt'] != number:
                raise IM.ConflictError('trial_evaluation_stale')
            self.trials._current(
                connection, brain, request, trial_id=row['id'], principal=principal
            )
            self.trials.workspace.validate(workspace)
            if run['native'] is not None:
                self._recheck_native_before_publish(connection, principal, brain, identifier, run)
            artifact_hash = run['artifact_hash']
            if self._artifact_hash(connection, row, workspace, contract) != artifact_hash:
                raise IM.ConflictError('trial_output_changed')
            checked_output = evaluation['output_hash']
            if checked_output is not None and checked_output != artifact_hash:
                raise IM.ConflictError('trial_evaluation_output_mismatch')
            blob = self.trials.blobs.write(brain, encoded)
            confirm_authority()
            result_id = _new_result_id()
            published_at = time.time()
            self.trials._leased(
                connection, principal, identifier, expected_generation, lease_token, published_at
            )
            connection.execute(
                _INSERT_RESULT_SQL,
                (result_id, identifier, brain, number, report_hash, blob, published_at),
            )
            pointer = {'result_id': result_id, 'result_hash': report_hash, 'blob_hash': blob}
            call_outcome = 'error' if status == 'failed' else 'ok'
            settled = self.trials.ledger._settle_in(
                connection, attempt['call_id'], call_outcome, None, None, None, published_at
            )
            if not settled:
                raise IM.ConflictError('trial_call_state_stale')
            connection.execute(
                'UPDATE improvement_trial_attempts SET status=?,result_json=?,lease_token=NULL,'
                'lease_until=NULL,updated_at=? WHERE trial_id=? AND attempt=?',
                (status, IM._json(pointer), published_at, identifier, number),
            )
            connection.execute(
                'UPDATE improvement_trials SET status=?,generation=generation+1,updated_at=? '
                'WHERE id=?',
                (status, published_at, identifier),
            )
            public = self.trials._public(
                connection, self.trials._row(connection, brain, identifier)
            )
        self.trials.cleanup_terminal(principal, identifier)
        return public
