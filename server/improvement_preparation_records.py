"""Preparation metadata that never changes once written; observing and admitting sources is elsewhere."""

from __future__ import annotations

import contextlib
import secrets
import time
from json import loads as _loads

import improvement_cases as cases
import improvement_experiment_protocol as experiment_protocol
import improvement_experiments as experiments_mod
import improvement_preparation_protocol as preparation_protocol
import improvement_store as store_mod
import improvement_trial_records as trial_records

# Copied as they are from a stored row into the public view, after `preparation_id`.
_PUBLIC_COLUMNS = (
    'experiment_id',
    'context_id',
    'definition_hash',
    'schedule_hash',
    'cell_count',
    'created_at',
)
# Preparations exist from this store schema on; an older store simply has none.
_FIRST_SCHEMA = 6
_SELECT_ONE = 'SELECT * FROM improvement_preparations WHERE id=? AND brain_id=?'
_SELECT_FOR_EXPERIMENT = (
    'SELECT * FROM improvement_preparations WHERE experiment_id=? AND brain_id=? ORDER BY id'
)
_SELECT_CASES = 'SELECT case_json FROM improvement_cases WHERE brain_id=? AND case_set_id=?'
_SELECT_ARM = 'SELECT 1 FROM improvement_experiment_arms WHERE experiment_id=? AND brain_id=?'
_INSERT = 'INSERT INTO improvement_preparations VALUES(?,?,?,?,?,?,?,?,?)'
_MARK_PREPARING = (
    "UPDATE improvement_experiments SET phase='preparing',generation=generation+1,updated_at=? "
    'WHERE id=? AND brain_id=?'
)
_EVENT = 'preparation_freeze'


def _by_id(entry):
    return entry['id']


class PreparationRecords:
    """Read and freeze the preparation rows of one improvement store."""

    def __init__(self, assets):
        if type(assets) is not store_mod.ImprovementStore:
            raise TypeError('concrete_preparation_store_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.experiments = experiments_mod.ExperimentRecords(assets)

    @staticmethod
    def _public(row):
        view = {'preparation_id': row['id']}
        view.update((column, row[column]) for column in _PUBLIC_COLUMNS)
        return view

    def _has_table(self) -> bool:
        return store_mod._schema_version(self.store) >= _FIRST_SCHEMA

    def get(self, principal, identifier):
        """One preparation of this brain; anything missing reads as unavailable."""
        brain = trial_records._brain(principal)
        experiments_mod._identifier(identifier)
        found = None
        if self._has_table():
            with contextlib.closing(self.store._conn()) as db:
                found = db.execute(_SELECT_ONE, (identifier, brain)).fetchone()
        if found is None:
            raise PermissionError('preparation_unavailable')
        return self._public(found)

    def list(self, principal, experiment_id):
        """Every preparation of one experiment, oldest id first."""
        brain = trial_records._brain(principal)
        experiments_mod._identifier(experiment_id)
        listed = []
        if self._has_table():
            with contextlib.closing(self.store._conn()) as db:
                # Raises when the experiment is not this brain's.
                self.experiments._row(db, brain, experiment_id)
                rows = db.execute(_SELECT_FOR_EXPERIMENT, (experiment_id, brain))
                listed = list(map(self._public, rows))
        return listed

    def _schedule_matches(self, connection, brain, spec, schedule) -> bool:
        """Whether the stored case set still yields exactly this schedule."""
        set_id = spec['case_set_id']
        case_set = cases.CaseStore._row(connection, 'improvement_case_sets', brain, set_id)
        manifest = _loads(case_set['manifest_json'])
        found = connection.execute(_SELECT_CASES, (brain, set_id))
        stored = [_loads(entry[0]) for entry in found]
        tuning = [entry['id'] for entry in stored if entry['split'] == 'tuning']
        return (
            store_mod._hash(manifest) == spec['case_set_hash']
            and sorted(stored, key=_by_id) == sorted(manifest['cases'], key=_by_id)
            and schedule
            == preparation_protocol.preparation_schedule(spec, tuning, manifest['seed'])
        )

    def _freeze_in(
        self, connection, principal, schedule, blob_hash, *, expected_generation, event_key
    ):
        """Compare-and-set of the metadata only; the host still has to observe sources first."""
        cases.CaseStore(self.assets)._own_transaction(connection)
        brain = trial_records._brain(principal)
        experiments_mod._generation(expected_generation)
        frozen = cases._frozen(schedule)
        if type(frozen) is not dict or 'experiment_id' not in frozen:
            raise ValueError('invalid_preparation_schedule')
        experiment_id = frozen['experiment_id']
        experiments_mod._identifier(experiment_id)
        cases._digest(blob_hash)
        if store_mod._hash(frozen) != blob_hash:
            raise store_mod.ConflictError('preparation_schedule_changed')
        request = {
            'schedule': frozen,
            'blob_hash': blob_hash,
            'expected_generation': expected_generation,
        }
        earlier = self.assets._replay(connection, brain, event_key, _EVENT, request)
        if earlier is not None:
            return earlier
        experiment = self.experiments._row(connection, brain, experiment_id)
        self.experiments._public(experiment)
        current = (experiment['generation'], experiment['phase'])
        if current != (expected_generation, 'proposed'):
            raise store_mod.ConflictError('experiment_state_stale')
        spec = experiment_protocol.definition(_loads(experiment['definition_json']))
        self.experiments._bound_in(connection, brain, spec, spec['context_generation'])
        if not self._schedule_matches(connection, brain, spec, frozen):
            raise store_mod.ConflictError('preparation_schedule_changed')
        owner = (experiment['id'], brain)
        if connection.execute(_SELECT_ARM, owner).fetchone():
            raise store_mod.ConflictError('preparation_after_arm_binding')
        new_id = 'ip_' + secrets.token_hex(12)
        moment = time.time()
        row_values = (
            new_id,
            brain,
            experiment['id'],
            experiment['context_id'],
            experiment['definition_hash'],
            # The schedule blob doubles as the schedule hash.
            blob_hash,
            blob_hash,
            len(frozen['cells']),
            moment,
        )
        connection.execute(_INSERT, row_values)
        connection.execute(_MARK_PREPARING, (moment, *owner))
        written = connection.execute(_SELECT_ONE, (new_id, brain)).fetchone()
        outcome = self._public(written)
        outcome['generation'] = expected_generation + 1
        self.assets._event(connection, principal, event_key, _EVENT, request, outcome)
        return outcome
