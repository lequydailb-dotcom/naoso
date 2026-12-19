"""Stores what a trial's native run actually produced (output file and install receipt).

Products are kept exactly as produced, separately from whether the host later accepts
them."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import closing
from pathlib import Path

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable, check_ancestry
from improvement_trial_evidence import TrialEvidence

# Schema version that added the product tables.
_PRODUCTS_SCHEMA = 3
_FINAL_KINDS = ('worker_complete', 'drained')
_NATIVE_MANIFESTS = (4, 5)
_BASELINE_MANIFEST = 5


def _same_published(target, content) -> bool:
    from improvement_evaluation import _artifact

    return _artifact(target.parent, target.name).content == content


def _publish_output(target, content):
    """Place the finished output at `target` unless something else is already there.

    An existing file (for example the owner's own edit) is never overwritten: if it holds
    other bytes the stage is refused."""
    check_ancestry(target)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    check_ancestry(target)
    if target.exists():
        _require_same(target, content)
    else:
        _link_new(target, content)


def _require_same(target, content):
    if not _same_published(target, content):
        raise IM.ConflictError('trial_output_changed')


def _link_new(target, content):
    handle, scratch = tempfile.mkstemp(prefix='.trial-output-', dir=target.parent)
    try:
        with os.fdopen(handle, 'wb') as sink:
            sink.write(content)
            sink.flush()
            os.fsync(sink.fileno())
        # A hard link appears atomically and refuses a name someone else took first.
        try:
            os.link(scratch, target)
        except FileExistsError:
            _require_same(target, content)
    finally:
        os.unlink(scratch)


def _checked_artifact(event):
    text = event.get('content')
    if not isinstance(text, str):
        raise IM.ConflictError('invalid_trial_artifact')
    encoded = text.encode('utf-8')
    oversized = len(encoded) > MAX_ASSET_BYTES
    if oversized or hashlib.sha256(encoded).hexdigest() != event.get('hash'):
        raise IM.ConflictError('trial_artifact_hash_mismatch')
    return encoded


def _checked_receipt(event):
    document = event.get('receipt')
    if not isinstance(document, dict) or IM._hash(document) != event.get('hash'):
        raise IM.ConflictError('trial_receipt_hash_mismatch')
    return document


class TrialProducts:
    def __init__(self, trials) -> None:
        self.trials = trials

    def _row(self, connection, table, brain_id, trial_id, attempt):
        """Product row of one attempt; the trial itself must be visible to `brain_id`."""
        if type(attempt) is not int or not 1 <= attempt < 2**63:
            raise ValueError('invalid_trial_attempt')
        self.trials._row(connection, brain_id, trial_id)
        sql = f'SELECT * FROM {table} WHERE trial_id=? AND brain_id=? AND attempt=?'
        found = connection.execute(sql, (trial_id, brain_id, attempt)).fetchone()
        if not found:
            raise PermissionError('trial_product_unavailable')
        return found

    def _read_product(self, principal, table, trial_id, attempt):
        brain_id = IM._brain(principal)
        if IM._schema_version(self.trials.store) < _PRODUCTS_SCHEMA:
            raise PermissionError('trial_product_unavailable')
        with closing(self.trials.store._conn()) as db:
            stored = self._row(db, table, brain_id, trial_id, attempt)
            return stored, self.trials.blobs.read(brain_id, stored['content_hash'])

    def artifact(self, principal, trial_id, attempt) -> bytes:
        stored, content = self._read_product(
            principal, 'improvement_trial_artifacts', trial_id, attempt
        )
        if len(content) != stored['byte_size']:
            raise AssetUnavailable('trial_artifact_size_mismatch')
        return content

    def receipt(self, principal, trial_id, attempt):
        _, content = self._read_product(principal, 'improvement_trial_receipts', trial_id, attempt)
        return json.loads(content)

    @staticmethod
    def _complete_trace(connection, trial):
        """Observations of the attempt, required to be gap-free, on time and finished."""
        observations = connection.execute(
            'SELECT * FROM improvement_trial_observations WHERE trial_id=? AND attempt=? '
            'ORDER BY sequence',
            (trial['id'], trial['attempt']),
        ).fetchall()
        finished = bool(observations) and observations[-1]['kind'] in _FINAL_KINDS
        in_order = all(
            not item['late'] and item['sequence'] == position
            for position, item in enumerate(observations, 1)
        )
        if not (finished and in_order):
            raise IM.ConflictError('trial_trace_incomplete')
        return observations

    def _native_bodies(self, connection, trial, observations, decoded, principal, capability_hash):
        """Validate a version 2 (native) trace end to end and return its worker bodies."""
        from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
        from improvement_native_trace_checks import (
            require_durable_allow,
            validate_native_trace,
            validated_history,
        )
        from improvement_sandbox import trial_system_prompt

        attempt_row = connection.execute(
            'SELECT workspace_json,materialization_hash FROM improvement_trial_attempts '
            'WHERE trial_id=? AND attempt=?',
            (trial['id'], trial['attempt']),
        ).fetchone()
        workspace = json.loads(attempt_row['workspace_json'])
        materialized = self.trials.workspace.validate(workspace)
        if (
            materialized['version'] not in _NATIVE_MANIFESTS
            or IM._hash(materialized) != attempt_row['materialization_hash']
        ):
            raise IM.ConflictError('trial_native_materialization_mismatch')
        by_sequence = {
            observation['sequence']: body for observation, body in zip(observations, decoded)
        }
        validated_history(
            observations,
            lambda observation: by_sequence[observation['sequence']],
            kind='trial',
            receipt=workspace,
        )
        request = json.loads(trial['request_json'])
        config_pin = request['engine_config']
        baseline = materialized['version'] == _BASELINE_MANIFEST
        if baseline and (request['version'] == 4 or request['variant'] != 'baseline'):
            raise IM.ConflictError('trial_native_baseline_request_mismatch')
        ready_bodies = [
            packet['body'] for packet in decoded if packet['body']['type'] == 'worker_ready'
        ]
        if principal is None or len(ready_bodies) != 1:
            raise IM.ConflictError('trial_native_product_boundary_missing')
        if capability_hash is None:
            capability_hash = ready_bodies[0]['capability_hash']
        scope_hash = attempt_scope(
            kind='trial',
            brain_id=trial['brain_id'],
            receipt=workspace,
            config_pin=config_pin,
            capability_hash=capability_hash,
        )
        decision_store = NativeImageDecisionStore(self.trials.assets)
        case = materialized['case']
        fixtures = [
            {'snapshot_id': fixture['snapshot_id'], 'source': fixture['source']}
            for fixture in case['fixtures']
        ]
        user_prompt = IM._json({'task': case['task'], 'fixtures': fixtures})
        verified = validate_native_trace(
            decoded,
            kind='trial',
            receipt=workspace,
            pin=config_pin,
            capability_hash=capability_hash,
            system_prompt=trial_system_prompt(materialized),
            user_prompt=user_prompt,
            data_hash=workspace['input_hash'],
            read_decision=lambda joined: decision_store.read(
                principal, joined, scope_hash=scope_hash, connection=connection
            ),
            tool_policy='baseline_inline' if baseline else 'pinned_skill',
        )
        require_durable_allow(verified)
        return verified['worker_bodies']

    def _products(self, connection, trial, *, principal=None, capability_hash=None):
        """Read the attempt's trace and return its artifacts and receipts by hash.

        Exactly one terminal event and at most one artifact and one receipt are allowed."""
        from improvement_qualification_records import require_product_store
        from resonance_store import Principal

        # Older internal callers pass no principal. The fallback only picks the durable
        # domain to check; it grants no execution or product authority.
        domain = (
            principal if principal is not None else Principal('owner', 'owner', trial['brain_id'])
        )
        require_product_store(self.trials.assets, domain, connection=connection)
        observations = self._complete_trace(connection, trial)
        evidence = TrialEvidence(self.trials)
        brain_id = trial['brain_id']
        opening = evidence._decode(brain_id, observations[0])
        native = opening.get('version') == 2
        if native:
            decoded = [opening]
            decoded.extend(evidence._decode(brain_id, item) for item in observations[1:])
            bodies = self._native_bodies(
                connection, trial, observations, decoded, principal, capability_hash
            )
        else:
            if observations[-1]['kind'] != 'worker_complete':
                raise IM.ConflictError('trial_trace_incomplete')
            # Older traces are checked one packet at a time, in order, so later engine
            # events are never decrypted and held once an earlier one fails.
            bodies = (
                opening if position == 0 else evidence._decode(brain_id, item)
                for position, item in enumerate(observations)
            )

        artifacts = {}
        receipts = {}
        terminals = []
        for body in bodies:
            if not native and body.get('version') == 2:
                raise IM.ConflictError('native_trace_version_mixed')
            if body['type'] == 'worker_error':
                raise IM.ConflictError('trial_worker_failed')
            if body['type'] == 'engine_event':
                self._collect_event(body['event'], artifacts, receipts, terminals)
        single = len(artifacts) <= 1 and len(receipts) <= 1 and len(terminals) == 1
        if not single or type(terminals[0].get('is_error')) is not bool:
            raise IM.ConflictError('trial_product_ambiguous')
        return artifacts, receipts

    @staticmethod
    def _collect_event(event, artifacts, receipts, terminals):
        if not isinstance(event, dict):
            raise IM.ConflictError('invalid_trial_engine_event')
        kind = event.get('type')
        if kind == 'artifact':
            artifacts[event['hash']] = _checked_artifact(event)
        elif kind == 'installation_receipt':
            receipts[event['hash']] = _checked_receipt(event)
        elif kind == 'terminal':
            terminals.append(event)

    @staticmethod
    def _record_once(connection, table, trial_id, attempt, digest, insert_sql, values):
        """Insert the product row, or confirm the one already there has the same hash."""
        existing = connection.execute(
            f'SELECT content_hash FROM {table} WHERE trial_id=? AND attempt=?',
            (trial_id, attempt),
        ).fetchone()
        if existing is None:
            connection.execute(insert_sql, values)
        elif existing[0] != digest:
            raise IM.ConflictError('trial_product_changed')

    def stage(self, principal, trial_id, *, expected_generation, lease_token):
        """Save the products of a finished run and move the trial to `evaluating`."""
        trials = self.trials
        with trials.store._Tx(trials.store) as connection:
            trial, attempt_row = trials._leased(
                connection, principal, trial_id, expected_generation, lease_token, time.time()
            )
            if trial['status'] not in {'running', 'evaluating'} or attempt_row['engine_at'] is None:
                raise IM.ConflictError('trial_evaluation_stale')
            brain_id = trial['brain_id']
            attempt = trial['attempt']
            request = json.loads(trial['request_json'])
            trials._current(
                connection, brain_id, request, trial_id=trial['id'], principal=principal
            )
            workspace = json.loads(attempt_row['workspace_json'])
            materialized = trials.workspace.validate(workspace)
            if IM._hash(materialized) != attempt_row['materialization_hash']:
                raise IM.ConflictError('trial_materialization_drift')
            artifacts, receipts = self._products(connection, trial, principal=principal)
            contract_row = connection.execute(
                'SELECT contract_json FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?',
                (brain_id, request['pins']['contract_hash']),
            ).fetchone()
            output_rel = IC.output_path(json.loads(contract_row[0])['output']['path'])
            stamp = time.time()
            for digest, content in artifacts.items():
                trials.blobs.write(brain_id, content)
                _publish_output(Path(workspace['output_root']) / output_rel, content)
                self._record_once(
                    connection,
                    'improvement_trial_artifacts',
                    trial_id,
                    attempt,
                    digest,
                    'INSERT INTO improvement_trial_artifacts VALUES(?,?,?,?,?,?,?)',
                    (trial_id, brain_id, attempt, output_rel, digest, len(content), stamp),
                )
            for digest, document in receipts.items():
                trials.blobs.write(brain_id, IM._json(document).encode())
                self._record_once(
                    connection,
                    'improvement_trial_receipts',
                    trial_id,
                    attempt,
                    digest,
                    'INSERT INTO improvement_trial_receipts VALUES(?,?,?,?,?)',
                    (trial_id, brain_id, attempt, digest, stamp),
                )
            # The lease must still be ours after the writes above.
            trials._leased(
                connection, principal, trial_id, expected_generation, lease_token, time.time()
            )
            if trial['status'] == 'running':
                connection.execute(
                    "UPDATE improvement_trial_attempts SET status='evaluating',updated_at=? "
                    'WHERE trial_id=? AND attempt=?',
                    (stamp, trial_id, attempt),
                )
                connection.execute(
                    "UPDATE improvement_trials SET status='evaluating',generation=generation+1,"
                    'updated_at=? WHERE id=?',
                    (stamp, trial_id),
                )
            return trials._public(connection, trials._row(connection, brain_id, trial_id))
