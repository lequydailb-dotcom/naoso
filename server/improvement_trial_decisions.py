"""Append-only owner confirmations of exact, immutable trial products.

Storing a confirmation never settles a call, never changes an execution verdict and never
activates a bundle. The evaluator reads these typed records apart from untrusted answers.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_cases as IC
import improvement_evaluation as IE
import improvement_store as IM
from improvement_trial_products import TrialProducts
from improvement_trials import TERMINAL
from resonance_store import Principal

_VERDICTS = frozenset({'pass', 'fail', 'unknown'})
_EVENT_KIND = 'trial_owner_decision'
_MIN_SCHEMA = 3
_INSERT_DECISION = (
    'INSERT INTO improvement_trial_owner_decisions(trial_id,brain_id,attempt,criterion_id,'
    'output_hash,contract_hash,verdict,actor,created_at) VALUES(?,?,?,?,?,?,?,?,?)'
)
_BUMP_GENERATION = (
    'UPDATE improvement_trials SET generation=generation+1,updated_at=? '
    'WHERE id=? AND brain_id=? AND generation=?'
)
_SELECT_DECISIONS = (
    'SELECT criterion_id,output_hash,contract_hash,verdict FROM improvement_trial_owner_decisions '
    'WHERE trial_id=? AND brain_id=? AND attempt=? ORDER BY id'
)


def _brain(principal):
    """The brain id of an owner principal; anything else is refused."""
    if isinstance(principal, Principal):
        return IM._brain(principal)
    raise PermissionError('owner_required')


def _attempt(value):
    """Attempts are positive 63-bit integers (bool excluded)."""
    if type(value) is int and 1 <= value < 2**63:
        return
    raise ValueError('invalid_trial_attempt')


def _check_decision_input(criterion_id, verdict, output_hash, contract_hash, generation):
    shape_ok = (
        isinstance(criterion_id, str)
        and IC._ID.fullmatch(criterion_id)
        and isinstance(verdict, str)
        and verdict in _VERDICTS
    )
    if not shape_ok:
        raise ValueError('invalid_owner_decision')
    IC._digest(output_hash)
    IC._digest(contract_hash)
    if type(generation) is not int or generation < 1:
        raise IM.ConflictError('owner_decision_stale')


class OwnerDecisionStore:
    def __init__(self, trials):
        self.trials = trials

    def _readable(self):
        if IM._schema_version(self.trials.store) < _MIN_SCHEMA:
            raise PermissionError('trial_record_unavailable')

    def _lineage_loader(self, version):
        """The loader that re-checks the lineage a request of `version` was built from, if any.

        Imported lazily, only when such a request is met.
        """
        if version == 4:
            from improvement_view_lineage import load_view_lineage

            return load_view_lineage
        if version == 3:
            from improvement_preparation_lineage import load_preparation_lineage

            return load_preparation_lineage
        if version == 2:
            from improvement_experiment_lineage import load_lineage

            return load_lineage
        return None

    def _verify_lineage(self, connection, brain, request, identifier):
        loader = self._lineage_loader(request.get('version'))
        if loader is None:
            return
        loader(
            connection,
            brain,
            request,
            blobs=self.trials.blobs,
            current=False,
            require_link=True,
            trial_id=identifier,
        )

    def _pinned_contract(self, connection, brain, pins):
        found = connection.execute(
            'SELECT contract_json FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?',
            (brain, pins['contract_hash']),
        ).fetchone()
        if found is None:
            raise PermissionError('trial_record_unavailable')
        return json.loads(found['contract_json'])

    def _context(self, connection, brain, identifier, attempt):
        """Load and re-verify everything a decision about one attempt depends on.

        Returns (trial row, attempt row, case, contract, pinned contract hash).
        """
        trial = self.trials._row(connection, brain, identifier)
        attempt_row = connection.execute(
            'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND brain_id=? AND attempt=?',
            (identifier, brain, attempt),
        ).fetchone()
        if attempt_row is None:
            raise PermissionError('trial_record_unavailable')
        request = json.loads(trial['request_json'])
        if IM._hash(request) != trial['request_hash']:
            raise IM.ConflictError('trial_request_drift')
        self._verify_lineage(connection, brain, request, identifier)
        pins = request['pins']
        cases = self.trials.cases
        case_set = cases._row(connection, 'improvement_case_sets', brain, request['case_set_id'])
        if case_set['manifest_hash'] != pins['case_set_hash']:
            raise IM.ConflictError('stale_trial_case_set')
        case = cases._case(connection, brain, request['case_set_id'], request['case_id'])
        contract = self._pinned_contract(connection, brain, pins)
        if IM._hash(contract) != pins['contract_hash'] or case['id'] != request['case_id']:
            raise IM.ConflictError('trial_contract_drift')
        return trial, attempt_row, case, contract, pins['contract_hash']

    def _check_output(self, connection, brain, trial_id, attempt, contract, criterion, output_hash):
        """The confirmed output must be exactly the stored artifact the contract points at."""
        artifact = TrialProducts(self.trials)._row(
            connection, 'improvement_trial_artifacts', brain, trial_id, attempt
        )
        stored = self.trials.blobs.read(brain, artifact['content_hash'])
        expected_path = artifact['path']
        matches = (
            artifact['content_hash'] == output_hash
            and len(stored) == artifact['byte_size']
            and expected_path == contract['output']['path']
            and criterion['config'].get('path', expected_path) == expected_path
        )
        if not matches:
            raise IM.ConflictError('owner_decision_output_stale')

    def record(
        self,
        principal,
        trial_id,
        attempt,
        criterion_id,
        verdict,
        *,
        output_hash,
        contract_hash,
        expected_generation,
        event_key,
    ) -> dict:
        """Store one owner confirmation (idempotent per `event_key`) and bump the trial generation."""
        brain = _brain(principal)
        _attempt(attempt)
        _check_decision_input(
            criterion_id, verdict, output_hash, contract_hash, expected_generation
        )
        self._readable()
        payload = {
            'trial_id': trial_id,
            'attempt': attempt,
            'criterion_id': criterion_id,
            'verdict': verdict,
            'output_hash': output_hash,
            'contract_hash': contract_hash,
            'expected_generation': expected_generation,
        }
        assets = self.trials.assets
        store = self.trials.store
        with store._Tx(store) as connection:
            earlier = assets._replay(connection, brain, event_key, _EVENT_KIND, payload)
            if earlier is not None:
                return earlier
            trial, attempt_row, case, contract, pinned_hash = self._context(
                connection, brain, trial_id, attempt
            )
            settled = trial['status'] in TERMINAL and attempt_row['status'] in TERMINAL
            if trial['generation'] != expected_generation or not settled:
                raise IM.ConflictError('owner_decision_stale')
            criterion = next(
                (entry for entry in contract['criteria'] if entry['id'] == criterion_id), None
            )
            if criterion is None or criterion['kind'] != 'owner_confirm':
                raise ValueError('owner_confirmation_criterion_required')
            if pinned_hash != contract_hash:
                raise IM.ConflictError('owner_decision_contract_stale')
            self._check_output(
                connection, brain, trial_id, attempt, contract, criterion, output_hash
            )
            stamp = time.time()
            row_values = (
                trial_id,
                brain,
                attempt,
                criterion_id,
                output_hash,
                contract_hash,
                verdict,
                principal.by,
                stamp,
            )
            inserted = connection.execute(_INSERT_DECISION, row_values)
            bumped = connection.execute(
                _BUMP_GENERATION, (stamp, trial_id, brain, expected_generation)
            )
            if bumped.rowcount != 1:
                raise IM.ConflictError('owner_decision_stale')
            outcome = {
                'decision_id': inserted.lastrowid,
                'trial_id': trial_id,
                'attempt': attempt,
                'case_id': case['id'],
                'criterion_id': criterion_id,
                'output_hash': output_hash,
                'contract_hash': contract_hash,
                'verdict': verdict,
                'actor': principal.by,
                'generation': expected_generation + 1,
            }
            assets._event(connection, principal, event_key, _EVENT_KIND, payload, outcome)
            return outcome

    def decisions(self, principal, trial_id, attempt) -> tuple[IE.OwnerDecision, ...]:
        """Every stored owner decision for one attempt, oldest first."""
        brain = _brain(principal)
        _attempt(attempt)
        self._readable()
        with closing(self.trials.store._conn()) as connection:
            case = self._context(connection, brain, trial_id, attempt)[2]
            stored = connection.execute(_SELECT_DECISIONS, (trial_id, brain, attempt)).fetchall()
            return tuple(
                IE.OwnerDecision(
                    case['id'],
                    entry['criterion_id'],
                    entry['output_hash'],
                    entry['contract_hash'],
                    entry['verdict'],
                )
                for entry in stored
            )
