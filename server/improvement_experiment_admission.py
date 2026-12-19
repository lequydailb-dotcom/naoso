"""Admit one comparison cell picked by the host: native check first, then an atomic reservation.

Which cell runs is decided by the scheduler inside Naota; an owner request over HTTP never names
it. This step covers the baseline side only. The owner service is responsible for handing over
the next frozen cell and must not jump past candidates that are unavailable. Running a changed
arm is not possible from here.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_store as IM
from improvement_comparison_plans import ExperimentPlans
from improvement_experiments import _generation, _identifier
from improvement_experiment_lineage import load_lineage
from improvement_experiment_protocol import (
    comparison_hash,
    comparison_matrix,
    definition,
    matrix_cell,
    validate_request_v2,
)
from improvement_trial_admission import AdmittedTrial
from improvement_trial_host import _brain
from improvement_trials import _request
from improvement_claude import ClaudeTrialAdapter

_SLOT_EVENT = 'experiment_admit_slot'
_CELL_LIMIT = 4000
_OPEN_PHASES = ('probing', 'comparing')
# Experiment fields copied into the trial pins as they are.
_PINNED_FIELDS = (
    'experiment_id',
    'base_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)
_LINK_SQL = (
    'SELECT {} FROM improvement_experiment_trial_links '
    'WHERE comparison_id=? AND brain_id=? AND cell_position=?'
)


def _reservation_key(owner_brain, event_key) -> str:
    return 'experiment-reserve-' + IM._hash([owner_brain, event_key])


def _cell_link(connection, comparison_id, owner_brain, position, columns='*'):
    return connection.execute(
        _LINK_SQL.format(columns), (comparison_id, owner_brain, position)
    ).fetchone()


def _changed():
    return IM.ConflictError('experiment_admission_authority_changed')


class ExperimentAdmission:
    def __init__(self, plans):
        if type(plans) is not ExperimentPlans:
            raise TypeError('concrete_experiment_admission_required')
        self.plans = plans
        self.host = plans.host
        self.assets = plans.assets
        self.store = plans.store
        self.trials = plans.admission.trials

    # ---- replay of an admission already recorded under the same event key ----

    def _replayed(self, connection, principal, payload, event_key):
        """The AdmittedTrial recorded for `event_key`, None when nothing was recorded yet.

        Anything that no longer matches the stored record is a conflict, never a fresh admission."""
        owner_brain = _brain(principal)
        record = self.assets._replay(connection, owner_brain, event_key, _SLOT_EVENT, payload)
        if record is None:
            return None
        trial_row = self.trials._row(connection, owner_brain, record['trial_id'])
        request = _request(json.loads(trial_row['request_json']))
        reserve = _reservation_key(owner_brain, event_key)
        expected = {
            'trial_id': trial_row['id'],
            'request_hash': IM._hash(request),
            'reserve_event_key': reserve,
        }
        same_record = (
            record == expected
            and trial_row['request_hash'] == record['request_hash']
            and request['pins']['experiment_id'] == payload['experiment_id']
            and request['lineage']['comparison_id'] == payload['comparison_id']
            and request['lineage']['cell_position'] == payload['cell_position']
        )
        if not same_record:
            raise IM.ConflictError('experiment_admission_replay_changed')
        link = _cell_link(
            connection, payload['comparison_id'], owner_brain, payload['cell_position']
        )
        linked = (
            link is not None
            and link['trial_id'] == trial_row['id']
            and link['request_hash'] == record['request_hash']
            and self.assets._replay(connection, owner_brain, reserve, 'trial_reserve', request)
            is not None
        )
        if not linked:
            raise IM.ConflictError('experiment_admission_replay_changed')
        return AdmittedTrial(trial_row['id'], request, reserve)

    # ---- authority: what the cell may run, checked before anything is decrypted ----

    def _scheduled_cell(self, connection, owner_brain, payload):
        """(comparison row, matrix cell) for a baseline tuning cell, from closed schedule data only.

        A blocked cell is refused here, before any context, proposal, fixture or answer is opened."""
        experiment = self.plans.records._row(connection, owner_brain, payload['experiment_id'])
        self.plans.records._public(experiment)
        fresh = experiment['generation'] == payload['expected_generation']
        if not fresh or experiment['phase'] not in _OPEN_PHASES:
            raise IM.ConflictError('experiment_state_stale')
        comparison = connection.execute(
            'SELECT * FROM improvement_comparisons WHERE id=? AND brain_id=? AND experiment_id=?',
            (payload['comparison_id'], owner_brain, experiment['id']),
        ).fetchone()
        if comparison is None:
            raise PermissionError('experiment_comparison_unavailable')
        from improvement_comparison_links import require_legacy_comparison

        require_legacy_comparison(connection, owner_brain, comparison['id'])
        if comparison['kind'] != 'tuning':
            raise PermissionError('experiment_final_execution_unavailable')
        spec = definition(json.loads(experiment['definition_json']))
        from improvement_experiment_qualification import require_tuning_families

        require_tuning_families(connection, owner_brain, spec['case_set_id'])
        arm_row = connection.execute(
            'SELECT * FROM improvement_experiment_arms WHERE experiment_id=? AND brain_id=? AND ordinal=?',
            (experiment['id'], owner_brain, comparison['ordinal']),
        ).fetchone()
        arm_ok = (
            arm_row is not None
            and arm_row['envelope_hash'] == comparison['arm_hash']
            and comparison['definition_hash'] == experiment['definition_hash']
        )
        if not arm_ok:
            raise PermissionError('experiment_arm_unavailable')
        case_set = connection.execute(
            'SELECT manifest_json FROM improvement_case_sets WHERE id=? AND brain_id=?',
            (spec['case_set_id'], owner_brain),
        ).fetchone()
        if case_set is None:
            raise PermissionError('experiment_case_set_unavailable')
        manifest = json.loads(case_set[0])
        tuning_ids = [item['id'] for item in manifest['cases'] if item['split'] == 'tuning']
        matrix = comparison_matrix(
            spec,
            arm_row['envelope_hash'],
            comparison['ordinal'],
            'tuning',
            tuning_ids,
            manifest['seed'],
        )
        intact = IM._hash(matrix) == comparison['matrix_hash']
        if not intact or comparison['cell_count'] != len(matrix['pairs']) * 2:
            raise IM.ConflictError('experiment_matrix_changed')
        cell = matrix_cell(matrix, payload['cell_position'])
        if cell['variant'] != 'baseline':
            raise PermissionError('experiment_candidate_execution_unavailable')
        return comparison, cell

    @staticmethod
    def _cell_request(state, binding, frozen, comparison, cell, definition_hash, position):
        pins = {name: state[name] for name in _PINNED_FIELDS}
        pins['candidate_bundle_hash'] = frozen['envelope_hash']
        lineage = {
            'version': 1,
            'context_id': state['context_id'],
            'definition_hash': definition_hash,
            'comparison_id': comparison['id'],
            'comparison_hash': comparison_hash(comparison),
            'matrix_hash': comparison['matrix_hash'],
            'arm_ordinal': frozen['ordinal'],
            'arm_hash': frozen['envelope_hash'],
            'candidate_id': frozen['candidate_id'],
            'pair_id': cell['pair_id'],
            'cell_position': position,
        }
        return validate_request_v2(
            {
                'version': 2,
                'pins': pins,
                'case_set_id': state['case_set_id'],
                'case_id': cell['case_id'],
                'repeat': cell['repeat'],
                'variant': cell['variant'],
                'engine_config': binding['engine_config'],
                'baseline_context_hash': state['baseline_context_hash'],
                'target_generations': {state['target_id']: state['base_generation']},
                'deadline_at': 1,
                'lineage': lineage,
            }
        )

    def _authorize(self, conn, principal, payload):
        """(trial request, prepared experiment state) for the cell, or an error saying why not."""
        owner_brain = _brain(principal)
        comparison, cell = self._scheduled_cell(conn, owner_brain, payload)
        experiment, prepared = self.plans._state(
            conn,
            principal,
            payload['experiment_id'],
            payload['expected_generation'],
            unsealed=True,
        )
        frozen = self.plans._frozen_arm(
            conn, principal, experiment, prepared, comparison['ordinal']
        )
        taken = _cell_link(
            conn, comparison['id'], owner_brain, payload['cell_position'], columns='1'
        )
        if taken:
            raise IM.ConflictError('experiment_cell_already_admitted')
        state, binding = prepared[:2]
        request = self._cell_request(
            state,
            binding,
            frozen,
            comparison,
            cell,
            experiment['definition_hash'],
            payload['cell_position'],
        )
        self.host._bound(conn, principal, request, allow_unlinked=True)
        return request, prepared

    # ---- native preflight ----

    def _native_scope(self, owner_brain, event_key, payload, request) -> str:
        return IM._hash(
            {
                'version': 1,
                'kind': 'experiment_cell_admission',
                'brain_id': owner_brain,
                'event_key_hash': IM._hash(event_key),
                'request_hash': IM._hash(payload),
                'authority_hash': IM._hash(request),
            }
        )

    def _probe_native(self, principal, owner_brain, event_key, payload, prepared):
        """Ask the Claude adapter whether a native trial can run; the authority is re-read twice
        while it checks. Any failure on the way is reported as trial_native_unavailable."""
        snapshot = prepared[1][1]

        def still_current(connection, joined):
            for _attempt in range(2):
                if self._authorize(connection, principal, payload) != prepared:
                    raise _changed()
                self.host._snapshot_observe(principal, snapshot)
            return 'allow'

        request = prepared[0]
        try:
            adapter = ClaudeTrialAdapter(request['engine_config'])
            adapter.bind_native_authority(
                self.assets,
                principal,
                scope_hash=self._native_scope(owner_brain, event_key, payload, request),
                current=still_current,
            )
            support = adapter.verify()
            if type(support) is not dict or support.get('supported') is not True:
                raise ValueError('trial_native_unavailable')
            from improvement_experiment_protocol import _digest

            _digest(support.get('capability_hash'))
        except (ValueError, OSError, RuntimeError):
            raise ValueError('trial_native_unavailable') from None

    # ---- the reservation itself ----

    def _reserve(self, tx, principal, owner_brain, payload, prepared, event_key, ids):
        experiment_id, expected_generation = ids
        reserve = _reservation_key(owner_brain, event_key)
        request = dict(prepared[0])
        request['deadline_at'] = time.time() + prepared[1][0]['timeout_seconds']
        trial = self.trials._reserve_in(tx, principal, request, event_key=reserve)
        trial_id = trial['trial_id']
        # The link check sees the whole request, not a v1 projection of it.
        load_lineage(
            tx,
            owner_brain,
            request,
            blobs=self.plans.blobs,
            current=True,
            require_link=True,
            trial_id=trial_id,
        )
        self.host._bound(tx, principal, request)
        latest, latest_prepared = self.plans._state(
            tx, principal, experiment_id, expected_generation, unsealed=True
        )
        if latest_prepared != prepared[1]:
            raise _changed()
        lineage = request['lineage']
        frozen = self.plans._frozen_arm(
            tx, principal, latest, latest_prepared, lineage['arm_ordinal']
        )
        if dict(frozen)['envelope_hash'] != lineage['arm_hash']:
            raise _changed()
        self.host._snapshot_observe(principal, prepared[1][1])
        receipt = {
            'trial_id': trial_id,
            'request_hash': IM._hash(request),
            'reserve_event_key': reserve,
        }
        self.assets._event(tx, principal, event_key, _SLOT_EVENT, payload, receipt)
        return AdmittedTrial(trial_id, request, reserve)

    def admit(
        self,
        principal,
        experiment_id,
        comparison_id,
        cell_position,
        *,
        expected_generation,
        event_key,
    ):
        owner_brain = _brain(principal)
        _identifier(experiment_id)
        _identifier(comparison_id)
        _generation(expected_generation)
        if type(cell_position) is not int or not 0 <= cell_position < _CELL_LIMIT:
            raise ValueError('invalid_experiment_cell')
        self.plans.records._available()
        payload = {
            'experiment_id': experiment_id,
            'comparison_id': comparison_id,
            'cell_position': cell_position,
            'expected_generation': expected_generation,
        }
        with closing(self.store._conn()) as reader:
            earlier = self._replayed(reader, principal, payload, event_key)
            if earlier is not None:
                return earlier
            prepared = self._authorize(reader, principal, payload)
        snapshot = prepared[1][1]
        self.host._snapshot_observe(principal, snapshot)
        self._probe_native(principal, owner_brain, event_key, payload, prepared)
        self.host._snapshot_observe(principal, snapshot)
        with self.store._Tx(self.store) as writer:
            earlier = self._replayed(writer, principal, payload, event_key)
            if earlier is not None:
                return earlier
            if self._authorize(writer, principal, payload) != prepared:
                raise _changed()
            return self._reserve(
                writer,
                principal,
                owner_brain,
                payload,
                prepared,
                event_key,
                (experiment_id, expected_generation),
            )
