"""Owner-requested baseline preparation, run through the real solver store that already exists."""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_comparison_plans import ExperimentPlans
from improvement_experiments import _identifier, _generation
from improvement_experiment_protocol import _digest
from improvement_preparation_lineage import load_preparation_lineage, current_preparation_fences
from improvement_preparation_protocol import (
    PINS,
    preparation_schedule,
    validate_preparation_request_v3,
)
from improvement_preparation_records import PreparationRecords
from improvement_trial_admission import AdmittedTrial
from improvement_trial_records import _brain
from improvement_trials import _request, TERMINAL
from improvement_execution_limits import MAX_PREPARATION_TRIALS, MAX_ATTEMPTS_PER_TRIAL

_FREEZE = 'preparation_owner_freeze'
_ADMIT = 'preparation_admit_next'
_COMPLETE = 'preparation_complete'
_POINTER_FIELDS = {'result_id', 'result_hash', 'blob_hash'}
_MAX_ATTEMPT_ROWS = MAX_PREPARATION_TRIALS * MAX_ATTEMPTS_PER_TRIAL

_CASE_SET_MANIFEST_SQL = 'SELECT manifest_json FROM improvement_case_sets WHERE id=? AND brain_id=?'
_PREPARATION_SQL = 'SELECT * FROM improvement_preparations WHERE experiment_id=? AND brain_id=?'
_TRIAL_LINK_SQL = (
    'SELECT * FROM improvement_preparation_trial_links WHERE trial_id=? AND brain_id=?'
)
# Admitted cells so far, with the trial status and the result of its current attempt.
_ADMITTED_CELLS_SQL = (
    'SELECT l.cell_position, t.status, a.result_json'
    ' FROM improvement_preparation_trial_links l'
    ' JOIN improvement_trials t ON t.id = l.trial_id AND t.brain_id = l.brain_id'
    ' LEFT JOIN improvement_trial_attempts a'
    ' ON a.trial_id = t.id AND a.brain_id = t.brain_id AND a.attempt = t.attempt'
    ' WHERE l.preparation_id = ? AND l.brain_id = ? ORDER BY l.cell_position LIMIT ?'
)
# Every link joined to its trial and current attempt, for the completion check.
_COMPLETION_LINKS_SQL = (
    'SELECT l.*, t.request_json, t.request_hash AS actual_request_hash,'
    ' t.status AS trial_status, t.generation AS trial_generation,'
    ' t.attempt AS current_attempt, a.status AS attempt_status, a.result_json'
    ' FROM improvement_preparation_trial_links l'
    ' JOIN improvement_trials t ON t.id = l.trial_id AND t.brain_id = l.brain_id'
    ' JOIN improvement_trial_attempts a'
    ' ON a.trial_id = t.id AND a.brain_id = t.brain_id AND a.attempt = t.attempt'
    ' WHERE l.preparation_id = ? AND l.brain_id = ? ORDER BY l.cell_position LIMIT ?'
)
# Every attempt of every linked trial, for the cleanup proof.
_COMPLETION_ATTEMPTS_SQL = (
    'SELECT a.trial_id, a.attempt, a.status, a.call_id, a.engine_at,'
    ' a.materialization_hash, a.workspace_json'
    ' FROM improvement_trial_attempts a'
    ' JOIN improvement_preparation_trial_links l'
    ' ON l.trial_id = a.trial_id AND l.brain_id = a.brain_id'
    ' WHERE l.preparation_id = ? AND l.brain_id = ?'
    ' ORDER BY a.trial_id, a.attempt LIMIT ?'
)
_ADVANCE_SQL = (
    "UPDATE improvement_experiments SET phase='proposing', generation=generation+1, updated_at=?"
    ' WHERE id=? AND brain_id=?'
)


def _check_target(experiment_id, expected_generation):
    _identifier(experiment_id)
    _generation(expected_generation)


def _reserve_key(brain, event_key):
    return f'preparation-reserve-{IM._hash([brain, event_key])}'


def _tuning_schedule(connection, brain, value):
    """The preparation schedule over the tuning cases of the experiment's case set."""
    stored = connection.execute(_CASE_SET_MANIFEST_SQL, (value['case_set_id'], brain)).fetchone()
    manifest = json.loads(stored[0])
    tuning = [case['id'] for case in manifest['cases'] if case['split'] == 'tuning']
    return preparation_schedule(value, tuning, manifest['seed'])


def _preparation_of(connection, experiment_id, brain):
    found = connection.execute(_PREPARATION_SQL, (experiment_id, brain)).fetchone()
    if found is None:
        raise PermissionError('preparation_unavailable')
    return found


def _all_terminal(rows, *fields):
    return all(row[name] in TERMINAL for row in rows for name in fields)


class PreparationService:
    def __init__(self, plans):
        if type(plans) is not ExperimentPlans:
            raise TypeError('concrete_preparation_plans_required')
        self.plans = plans
        self.host = plans.host
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.records = PreparationRecords(self.assets)
        self.trials = plans.admission.trials

    def _unsealed_state(self, connection, principal, experiment_id, expected_generation):
        return self.plans._state(
            connection, principal, experiment_id, expected_generation, unsealed=True
        )

    # Freezing the schedule

    def freeze(self, principal, experiment_id, *, expected_generation, event_key):
        brain = _brain(principal)
        _check_target(experiment_id, expected_generation)
        self.plans.records._available()
        payload = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _FREEZE, payload)
            if earlier is not None:
                return earlier
            experiment, prepared = self._unsealed_state(
                connection, principal, experiment_id, expected_generation
            )
            if experiment['phase'] != 'proposed':
                raise IM.ConflictError('experiment_state_stale')
            schedule = _tuning_schedule(connection, brain, prepared[0])
        snapshot = prepared[1]
        self.host._snapshot_observe(principal, snapshot)
        schedule_blob = self.blobs.write(brain, IM._json(schedule).encode('utf-8'))
        self.host._snapshot_observe(principal, snapshot)
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _FREEZE, payload)
            if earlier is not None:
                return earlier
            experiment, latest = self._unsealed_state(
                connection, principal, experiment_id, expected_generation
            )
            if experiment['phase'] != 'proposed' or latest != prepared:
                raise IM.ConflictError('preparation_authority_changed')
            frozen = self.records._freeze_in(
                connection,
                principal,
                schedule,
                schedule_blob,
                expected_generation=expected_generation,
                event_key=f'preparation-definition-{IM._hash([brain, event_key])}',
            )
            self.host._snapshot_observe(principal, snapshot)
            definition = prepared[0]
            self.plans.records._bound_in(
                connection, brain, definition, definition['context_generation']
            )
            self.assets._event(connection, principal, event_key, _FREEZE, payload, frozen)
            return frozen

    # Admitting the next cell

    def _replay(self, connection, principal, payload, event_key):
        brain = _brain(principal)
        stored = self.assets._replay(connection, brain, event_key, _ADMIT, payload)
        if stored is None:
            return None
        trial = self.trials._row(connection, brain, stored['trial_id'])
        request = _request(json.loads(trial['request_json']))
        reserve_key = _reserve_key(brain, event_key)
        expected = {
            'trial_id': trial['id'],
            'request_hash': IM._hash(request),
            'reserve_event_key': reserve_key,
        }
        if (
            stored != expected
            or trial['request_hash'] != stored['request_hash']
            or request['version'] != 3
            or request['pins']['experiment_id'] != payload['experiment_id']
        ):
            raise IM.ConflictError('preparation_admission_replay_changed')
        link = connection.execute(_TRIAL_LINK_SQL, (trial['id'], brain)).fetchone()
        if (
            link is None
            or link['preparation_id'] != request['preparation']['preparation_id']
            or link['cell_position'] != request['preparation']['cell_position']
            or link['request_hash'] != stored['request_hash']
            or self.assets._replay(connection, brain, reserve_key, 'trial_reserve', request) is None
        ):
            raise IM.ConflictError('preparation_admission_replay_changed')
        return AdmittedTrial(trial['id'], request, reserve_key)

    def _next(self, connection, principal, payload):
        brain = _brain(principal)
        experiment, prepared = self._unsealed_state(
            connection, principal, payload['experiment_id'], payload['expected_generation']
        )
        if experiment['phase'] != 'preparing':
            raise IM.ConflictError('experiment_state_stale')
        preparation = _preparation_of(connection, experiment['id'], brain)
        value, binding = prepared[:2]
        schedule = _tuning_schedule(connection, brain, value)
        admitted = list(
            connection.execute(
                _ADMITTED_CELLS_SQL, (preparation['id'], brain, MAX_PREPARATION_TRIALS + 1)
            )
        )
        positions = [entry['cell_position'] for entry in admitted]
        position = len(positions)
        if positions != list(range(position)):
            raise IM.ConflictError('preparation_schedule_gap')
        if position >= len(schedule['cells']):
            raise IM.ConflictError('preparation_all_cells_admitted')
        if not _all_terminal(admitted, 'status') or any(
            entry['result_json'] is None for entry in admitted
        ):
            raise IM.ConflictError('preparation_cell_pending_or_incomplete')
        draft = {
            'version': 3,
            'pins': {name: value[name] for name in PINS},
            'case_set_id': value['case_set_id'],
        }
        draft.update(schedule['cells'][position])
        draft.update(
            variant='baseline',
            engine_config=binding['engine_config'],
            baseline_context_hash=value['baseline_context_hash'],
            target_generations={value['target_id']: value['base_generation']},
            deadline_at=1,
            preparation={
                'version': 1,
                'context_id': value['context_id'],
                'definition_hash': experiment['definition_hash'],
                'preparation_id': preparation['id'],
                'schedule_hash': preparation['schedule_hash'],
                'cell_position': position,
            },
        )
        request = validate_preparation_request_v3(draft)
        self.host._bound(connection, principal, request, allow_unlinked=True)
        return request, prepared

    def admit_next(self, principal, experiment_id, *, expected_generation, event_key):
        brain = _brain(principal)
        _check_target(experiment_id, expected_generation)
        self.plans.records._available()
        payload = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as connection:
            earlier = self._replay(connection, principal, payload, event_key)
            if earlier is not None:
                return earlier
            prepared = self._next(connection, principal, payload)
        # The SQL side finishes before the runner drains its workspace and lifetime. Hold the
        # brain's execution so quick repeated admissions and that cleanup handoff are serialized
        # before a new immutable link or call is reserved. The replay above stays historical.
        handle = self.trials.workspace.acquire_brain_execution(brain)
        if handle is None:
            raise IM.ConflictError('preparation_execution_busy')
        try:
            return self._admit_owned(principal, payload, event_key, prepared)
        finally:
            handle.close()

    def _verify_native(self, principal, payload, event_key, prepared, current):
        request = prepared[0]
        try:
            adapter = ClaudeTrialAdapter(request['engine_config'])
            scope = {
                'version': 1,
                'kind': 'preparation_cell_admission',
                'brain_id': _brain(principal),
                'event_key_hash': IM._hash(event_key),
                'request_hash': IM._hash(payload),
                'authority_hash': IM._hash(request),
            }
            adapter.bind_native_authority(
                self.assets, principal, scope_hash=IM._hash(scope), current=current
            )
            report = adapter.verify()
            if type(report) is not dict or report.get('supported') is not True:
                raise ValueError('trial_native_unavailable')
            _digest(report.get('capability_hash'))
        except (ValueError, OSError, RuntimeError):
            raise ValueError('trial_native_unavailable') from None

    def _admit_owned(self, principal, payload, event_key, prepared):
        brain = _brain(principal)
        request, state = prepared
        snapshot = state[1]

        def same_authority(connection):
            if self._next(connection, principal, payload) != prepared:
                raise IM.ConflictError('preparation_admission_authority_changed')

        def native_current(connection, joined):
            for _ in range(2):
                same_authority(connection)
                self.host._snapshot_observe(principal, snapshot)
            return 'allow'

        self.host._snapshot_observe(principal, snapshot)
        self._verify_native(principal, payload, event_key, prepared, native_current)
        self.host._snapshot_observe(principal, snapshot)
        reserve_key = _reserve_key(brain, event_key)
        with self.store._Tx(self.store) as connection:
            earlier = self._replay(connection, principal, payload, event_key)
            if earlier is not None:
                return earlier
            same_authority(connection)
            timed = dict(request, deadline_at=time.time() + state[0]['timeout_seconds'])
            reserved = self.trials._reserve_in(connection, principal, timed, event_key=reserve_key)
            trial_id = reserved['trial_id']
            self.host._bound(connection, principal, timed)
            self.host._snapshot_observe(principal, snapshot)
            proof = load_preparation_lineage(
                connection,
                brain,
                timed,
                blobs=self.blobs,
                current=True,
                require_link=True,
                trial_id=trial_id,
            )
            self.host._snapshot_observe(principal, snapshot)
            current_preparation_fences(connection, brain, proof)
            summary = {
                'trial_id': trial_id,
                'request_hash': IM._hash(timed),
                'reserve_event_key': reserve_key,
            }
            self.assets._event(connection, principal, event_key, _ADMIT, payload, summary)
            return AdmittedTrial(trial_id, timed, reserve_key)

    # Completing the preparation

    def _completion_snapshot(self, connection, brain, preparation):
        scope = (preparation['id'], brain)
        links = [
            dict(record)
            for record in connection.execute(
                _COMPLETION_LINKS_SQL, (*scope, MAX_PREPARATION_TRIALS + 1)
            )
        ]
        attempts = [
            dict(record)
            for record in connection.execute(
                _COMPLETION_ATTEMPTS_SQL, (*scope, _MAX_ATTEMPT_ROWS + 1)
            )
        ]
        cell_count = preparation['cell_count']
        complete = (
            len(links) == cell_count
            and len(links) <= MAX_PREPARATION_TRIALS
            and len(attempts) <= _MAX_ATTEMPT_ROWS
            and [link['cell_position'] for link in links] == list(range(cell_count))
            and _all_terminal(links, 'trial_status', 'attempt_status')
            and all(
                link['result_json'] is not None
                and link['request_hash'] == link['actual_request_hash']
                for link in links
            )
            and _all_terminal(attempts, 'status')
        )
        if not complete:
            raise IM.ConflictError('preparation_results_incomplete')
        return links, attempts

    def _result_ref(self, principal, link):
        """The checked pointer to one cell's product report, as sealed into the result."""
        pointer = json.loads(link['result_json'])
        if type(pointer) is not dict or set(pointer) != _POINTER_FIELDS:
            raise IM.ConflictError('preparation_result_changed')
        report = self.trials.read_result(
            principal, link['trial_id'], link['current_attempt'], result_id=pointer['result_id']
        )
        from improvement_result_domain import require_product_report

        require_product_report(report)
        if IM._hash(report) != pointer['result_hash']:
            raise IM.ConflictError('preparation_result_changed')
        ref = {
            'trial_id': link['trial_id'],
            'attempt': link['current_attempt'],
            'request_hash': link['request_hash'],
        }
        ref.update(pointer)
        return ref

    def _require_cleaned(self, workspace, attempts):
        for attempt in attempts:
            raw = attempt['workspace_json']
            receipt = None if raw is None else json.loads(raw)
            if not workspace.cleanup_proven(attempt['trial_id'], attempt['attempt'], receipt):
                raise IM.ConflictError('preparation_execution_busy')

    def complete(self, principal, experiment_id, *, expected_generation, event_key):
        """Seal the real result references only once the solver's lifetime and cleanup are over."""
        brain = _brain(principal)
        _check_target(experiment_id, expected_generation)
        payload = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _COMPLETE, payload)
            if earlier is not None:
                return earlier
            records = self.plans.records
            experiment = records._row(connection, brain, experiment_id)
            records._public(experiment)
            if (
                experiment['phase'] != 'preparing'
                or experiment['generation'] != expected_generation
            ):
                raise IM.ConflictError('experiment_state_stale')
            preparation = _preparation_of(connection, experiment_id, brain)
            # Missing metadata has to be refused before any private lock directory is created.
            self._completion_snapshot(connection, brain, preparation)
        workspace = self.trials.workspace
        handle = workspace.acquire_brain_execution(brain)
        if handle is None:
            raise IM.ConflictError('preparation_execution_busy')
        try:
            return self._seal(
                principal, experiment_id, expected_generation, event_key, payload, workspace
            )
        finally:
            handle.close()

    def _seal(self, principal, experiment_id, expected_generation, event_key, payload, workspace):
        brain = _brain(principal)
        with closing(self.store._conn()) as connection:
            experiment, prepared = self._unsealed_state(
                connection, principal, experiment_id, expected_generation
            )
            if experiment['phase'] != 'preparing':
                raise IM.ConflictError('experiment_state_stale')
            preparation = _preparation_of(connection, experiment_id, brain)
            snapshot = self._completion_snapshot(connection, brain, preparation)
            refs, proofs = [], []
            for link in snapshot[0]:
                request = _request(json.loads(link['request_json']))
                proofs.append(
                    load_preparation_lineage(
                        connection,
                        brain,
                        request,
                        blobs=self.blobs,
                        current=True,
                        require_link=True,
                        trial_id=link['trial_id'],
                    )
                )
                refs.append(self._result_ref(principal, link))
        self._require_cleaned(workspace, snapshot[1])
        self.host._snapshot_observe(principal, prepared[1])
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _COMPLETE, payload)
            if earlier is not None:
                return earlier
            experiment, latest = self._unsealed_state(
                connection, principal, experiment_id, expected_generation
            )
            if (
                experiment['phase'] != 'preparing'
                or latest != prepared
                or self._completion_snapshot(connection, brain, preparation) != snapshot
            ):
                raise IM.ConflictError('preparation_completion_changed')
            self.host._snapshot_observe(principal, prepared[1])
            for proof in proofs:
                current_preparation_fences(connection, brain, proof)
            connection.execute(_ADVANCE_SQL, (time.time(), experiment_id, brain))
            sealed = {
                'experiment_id': experiment_id,
                'preparation_id': preparation['id'],
                'schedule_hash': preparation['schedule_hash'],
                'phase': 'proposing',
                'generation': expected_generation + 1,
                'result_refs': refs,
            }
            self.assets._event(connection, principal, event_key, _COMPLETE, payload, sealed)
            return sealed
