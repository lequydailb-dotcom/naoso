"""Admit the next technical-view cell of an experiment as an owned trial.

Reuses the brain execution barrier and the improvement ledger that ordinary trials already use:
the cell is planned outside any write transaction, native authority is bound against that plan,
and the reservation is written only after the plan is confirmed unchanged inside one transaction.
"""

import json
import time
from contextlib import closing

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_comparison_plans import ExperimentPlans
from improvement_comparison_schedule import ComparisonSchedule
from improvement_experiment_protocol import (
    _digest,
    comparison_hash,
    comparison_matrix,
    definition,
    matrix_cell,
)
from improvement_experiments import _generation, _identifier
from improvement_trial_admission import AdmittedTrial
from improvement_trial_records import _brain
from improvement_trials import _request
from improvement_view_trial_protocol import validate_request_v4
from improvement_views import EffectiveViews

_OPERATION = 'experiment_admit_view_slot'
_REPLAY_CHANGED = 'view_admission_replay_changed'
_NATIVE_UNAVAILABLE = 'trial_native_unavailable'
# Errors from binding or probing native authority; all of them mean "not available".
_NATIVE_FAILURES = (ValueError, OSError, RuntimeError)
_RESERVE_PREFIX = 'experiment-view-reserve-'
# Experiment definition fields copied unchanged into the request pins.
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
_CELL_FIELDS = ('case_id', 'repeat', 'variant')
_FINAL_SPLITS = ('qualification', 'regression')

_COMPARISON_SQL = (
    'SELECT * FROM improvement_comparisons WHERE id=? AND brain_id=? AND experiment_id=?'
)
_CASE_SET_SQL = 'SELECT manifest_json FROM improvement_case_sets WHERE id=? AND brain_id=?'
_LINK_SQL = (
    'SELECT * FROM improvement_view_trial_links'
    ' WHERE comparison_id=? AND brain_id=? AND cell_position=?'
)
_KIND_SQL = 'SELECT kind FROM improvement_comparisons WHERE id=? AND brain_id=?'


def _require(ok, error):
    """Raise `error` unless `ok`."""
    if not ok:
        raise error


def _reserve_key(brain, event_key):
    return _RESERVE_PREFIX + IM._hash([brain, event_key])


def _any_drift(*checks):
    """True as soon as one check (a no-argument callable) reports drift; later ones never run."""
    return any(check() for check in checks)


def _same_store(plans, views, schedule):
    """The three collaborators are the concrete classes and all share one plans object."""
    return (
        type(plans) is ExperimentPlans
        and type(views) is EffectiveViews
        and views.plans is plans
        and type(schedule) is ComparisonSchedule
        and schedule.plans is plans
    )


class ViewExperimentAdmission:
    def __init__(self, plans, views, schedule):
        _require(
            _same_store(plans, views, schedule),
            TypeError('concrete_same_store_view_admission_required'),
        )
        self.plans = plans
        self.views = views
        self.schedule = schedule
        self.host = plans.host
        self.assets = plans.assets
        self.store = plans.store
        self.trials = plans.admission.trials
        from improvement_view_qualification import ViewQualification

        self.qualification = ViewQualification(plans, views)
        self.host.bind_views(views)
        self.trials.bind_views(views)

    # ----- replay of an admission already recorded under this event key -----

    def _replay(self, db, actor, payload, event_key):
        brain = _brain(actor)
        recorded = self.assets._replay(db, brain, event_key, _OPERATION, payload)
        if recorded is None:
            return None
        trial_row = self.trials._row(db, brain, recorded['trial_id'])
        request = _request(json.loads(trial_row['request_json']))
        reserve_key = _reserve_key(brain, event_key)

        def expected():
            return {
                'trial_id': trial_row['id'],
                'request_hash': IM._hash(request),
                'reserve_event_key': reserve_key,
            }

        if _any_drift(
            lambda: request['version'] != 4,
            lambda: request['pins']['experiment_id'] != payload['experiment_id'],
            lambda: request['lineage']['comparison_id'] != payload['comparison_id'],
            lambda: recorded != expected(),
            lambda: trial_row['request_hash'] != recorded['request_hash'],
        ):
            raise IM.ConflictError(_REPLAY_CHANGED)
        place = (payload['comparison_id'], brain, request['lineage']['cell_position'])
        link = db.execute(_LINK_SQL, place).fetchone()
        if _any_drift(
            lambda: link is None,
            lambda: link['trial_id'] != trial_row['id'],
            lambda: link['request_hash'] != recorded['request_hash'],
            lambda: any(link[field] != wanted for field, wanted in request['view'].items()),
            lambda: self.assets._replay(db, brain, reserve_key, 'trial_reserve', request) is None,
        ):
            raise IM.ConflictError(_REPLAY_CHANGED)
        return AdmittedTrial(trial_row['id'], request, reserve_key)

    # ----- planning one cell (read only, repeated to confirm nothing moved) -----

    def _matrix(self, db, brain, comparison, value, arm):
        """The comparison's case matrix rebuilt from the frozen case set; must match the stored one."""
        found = db.execute(_CASE_SET_SQL, (value['case_set_id'], brain)).fetchone()
        _require(found is not None, PermissionError('experiment_case_set_unavailable'))
        manifest = json.loads(found[0])
        tuning = comparison['kind'] == 'tuning'
        splits = ('tuning',) if tuning else _FINAL_SPLITS
        case_ids = [case['id'] for case in manifest['cases'] if case['split'] in splits]
        matrix = comparison_matrix(
            value,
            arm['envelope_hash'],
            comparison['ordinal'],
            comparison['kind'],
            case_ids,
            manifest['seed'],
        )
        unchanged = comparison['matrix_hash'] == IM._hash(matrix)
        _require(
            unchanged and comparison['cell_count'] == len(matrix['pairs']) * 2,
            IM.ConflictError('experiment_matrix_changed'),
        )
        return matrix

    @staticmethod
    def _cell_request(value, row, comparison, arm, prepared, cell, position, metadata):
        descriptor = metadata['views'][cell['variant']]  # the view this variant runs under
        pins = {field: value[field] for field in _PINNED_FIELDS}
        pins |= {'candidate_bundle_hash': arm['envelope_hash']}
        lineage = {
            'version': 1,
            'context_id': value['context_id'],
            'definition_hash': row['definition_hash'],
            'comparison_id': comparison['id'],
            'comparison_hash': comparison_hash(comparison),
            'matrix_hash': comparison['matrix_hash'],
            'arm_ordinal': arm['ordinal'],
            'arm_hash': arm['envelope_hash'],
            'candidate_id': arm['candidate_id'],
            'pair_id': cell['pair_id'],
            'cell_position': position,
        }
        draft = {'version': 4, 'pins': pins, 'case_set_id': value['case_set_id']}
        draft.update((field, cell[field]) for field in _CELL_FIELDS)
        draft['engine_config'] = prepared[1]['engine_config']
        draft['baseline_context_hash'] = value['baseline_context_hash']
        draft['target_generations'] = {value['target_id']: value['base_generation']}
        draft['deadline_at'] = 1
        draft['lineage'] = lineage
        draft['view'] = {
            'view_id': descriptor['view_id'],
            'view_hash': descriptor['manifest_hash'],
            'binding_hash': metadata['binding_hash'],
        }
        return validate_request_v4(draft)

    def _prepare(self, db, actor, payload, position):
        brain = _brain(actor)
        key = (payload['comparison_id'], brain, payload['experiment_id'])
        comparison = db.execute(_COMPARISON_SQL, key).fetchone()
        _require(comparison is not None, PermissionError('experiment_comparison_unavailable'))
        tuning = comparison['kind'] == 'tuning'
        if comparison['kind'] == 'final':
            self.qualification.preview(
                db,
                actor,
                comparison['id'],
                expected_generation=payload['expected_generation'],
            )
        row, prepared = self.plans._state(
            db,
            actor,
            payload['experiment_id'],
            payload['expected_generation'],
            unsealed=tuning,
            source_split='tuning',
        )
        stored = json.loads(row['definition_json'])
        value = definition(stored)
        arm = self.plans._frozen_arm(db, actor, row, prepared, comparison['ordinal'])
        same_definition = comparison['definition_hash'] == row['definition_hash']
        _require(
            same_definition and comparison['arm_hash'] == arm['envelope_hash'],
            IM.ConflictError('view_admission_comparison_changed'),
        )
        matrix = self._matrix(db, brain, comparison, value, arm)
        cell = matrix_cell(matrix, position)  # this slot's case, repeat and variant
        metadata = self.views._metadata(db, brain, comparison['id'])
        _require(metadata is not None, PermissionError('comparison_views_unavailable'))
        request = self._cell_request(
            value, row, comparison, arm, prepared, cell, position, metadata
        )
        if tuning:
            self.host._bound(db, actor, request, allow_unlinked=True)
        return request, prepared

    # ----- admission -----

    def _slot(self, actor, payload, event_key):
        return self.schedule.next_slot(
            actor,
            payload['experiment_id'],
            payload['comparison_id'],
            payload['expected_generation'],
            event_key,
        )

    def _confirm(self, db, actor, payload, event_key, position, prepared):
        """The experiment is idle and the same slot still plans to exactly the same cell."""
        self.schedule.require_idle(db, _brain(actor), payload['experiment_id'])
        moved = self._slot(actor, payload, event_key) != position
        replanned = moved or self._prepare(db, actor, payload, position) != prepared
        _require(not replanned, IM.ConflictError('view_admission_authority_changed'))

    def admit_next(self, actor, experiment_id, comparison_id, *, expected_generation, event_key):
        brain = _brain(actor)
        for name in (experiment_id, comparison_id):
            _identifier(name)
        _generation(expected_generation)
        payload = dict(
            experiment_id=experiment_id,
            comparison_id=comparison_id,
            expected_generation=expected_generation,
        )
        self.plans.records._available()
        with closing(self.store._conn()) as db:
            earlier = self._replay(db, actor, payload, event_key)
            if earlier is not None:
                return earlier
            self._slot(actor, payload, event_key)
            self.schedule.require_idle(db, brain, experiment_id)
        barrier = self.trials.workspace.acquire_brain_execution(brain)
        _require(barrier is not None, IM.ConflictError('view_execution_busy'))
        try:
            return self._admit_owned(actor, payload, event_key)
        finally:
            barrier.close()

    def _bind_native(self, actor, payload, event_key, prepared, current):
        """Bind native authority to this exact cell plan; any failure reads as unavailable."""
        brain = _brain(actor)
        authority = prepared[0]
        try:
            adapter = ClaudeTrialAdapter(authority['engine_config'])
            scope = {
                'version': 1,
                'kind': 'view_cell_admission',
                'brain_id': brain,
                'event_key_hash': IM._hash(event_key),
                'request_hash': IM._hash(payload),
                'authority_hash': IM._hash(authority),
            }
            adapter.bind_native_authority(
                self.assets, actor, scope_hash=IM._hash(scope), current=current
            )
            report = adapter.verify()
            supported = type(report) is dict and report.get('supported') is True
            _require(supported, ValueError(_NATIVE_UNAVAILABLE))
            _digest(report.get('capability_hash'))
        except _NATIVE_FAILURES:
            raise ValueError(_NATIVE_UNAVAILABLE) from None

    def _admit_owned(self, actor, payload, event_key):
        brain = _brain(actor)
        position = self._slot(actor, payload, event_key)
        with closing(self.store._conn()) as db:
            self.schedule.require_idle(db, brain, payload['experiment_id'])
            prepared = self._prepare(db, actor, payload, position)
        observed_sources = prepared[1][1]
        self.host._snapshot_observe(actor, observed_sources)

        def native_current(db, joined):
            for _attempt in range(2):
                self._confirm(db, actor, payload, event_key, position, prepared)
                self.host._snapshot_observe(actor, observed_sources)
            return 'allow'

        self._bind_native(actor, payload, event_key, prepared, native_current)
        reserve_key = _reserve_key(brain, event_key)
        with self.store._Tx(self.store) as db:
            earlier = self._replay(db, actor, payload, event_key)
            if earlier is not None:
                return earlier
            self._confirm(db, actor, payload, event_key, position, prepared)
            return self._reserve(db, actor, payload, event_key, reserve_key, prepared)

    def _reserve(self, db, actor, payload, event_key, reserve_key, prepared):
        """Write the reservation, the view link and the ledger event inside the open transaction."""
        brain = _brain(actor)
        timeout = prepared[1][0]['timeout_seconds']
        request = dict(prepared[0], deadline_at=time.time() + timeout)
        kind_row = db.execute(_KIND_SQL, (payload['comparison_id'], brain)).fetchone()
        if kind_row[0] == 'final':
            claim = self.qualification._reserve_in(
                db,
                actor,
                payload['comparison_id'],
                expected_generation=payload['expected_generation'],
            )
            case = self.trials.cases._case(db, brain, request['case_set_id'], request['case_id'])
            if case['split'] == 'qualification':
                request = validate_request_v4({**request, 'qualification_id': claim})
            self.host._bound(db, actor, request, allow_unlinked=True)
        trial = self.trials._reserve_in(db, actor, request, event_key=reserve_key)
        trial_id = trial['trial_id']
        self.host._bound(db, actor, request)
        # The last real source/grant capture comes after every slow linked blob read.
        self.views.resolve_request(
            actor, request, connection=db, require_link=True, trial_id=trial_id
        )
        outcome = {
            'trial_id': trial_id,
            'request_hash': IM._hash(request),
            'reserve_event_key': reserve_key,
        }
        self.assets._event(db, actor, event_key, _OPERATION, payload, outcome)
        return AdmittedTrial(trial_id, request, reserve_key)
