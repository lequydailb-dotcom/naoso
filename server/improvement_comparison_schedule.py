"""Pick the next comparison cell from SQL state and proven cleanup; claims nothing about native
readiness or grants."""

import contextlib
from json import loads as _loads

import improvement_comparison_links as links_mod
import improvement_operation_schema as operation_schema
import improvement_store as store_mod
import improvement_trial_records as trial_records
import improvement_trials as trials_mod
from improvement_comparison_plans import ExperimentPlans

_PENDING = 'experiment_work_pending'
_REPLAY_OPERATIONS = ('experiment_admit_slot', 'experiment_admit_view_slot')
_SCHEDULING_PHASES = ('probing', 'comparing', 'qualifying')
_POINTER_KEYS = {'result_id', 'result_hash', 'blob_hash'}
_PUBLISHED_FIELDS = ('result_hash', 'blob_hash')
# A comparison holds at most 4000 cells; reading one more row exposes an overfull table.
_ROW_CAP = 4001
_SELECT_EVENT = (
    'SELECT operation,result_json FROM improvement_events WHERE brain_id=? AND event_key=?'
)
_SELECT_COMPARISON = (
    'SELECT * FROM improvement_comparisons WHERE brain_id=? AND experiment_id=? AND id=?'
)
_SELECT_RESULT = (
    'SELECT result_hash,blob_hash FROM improvement_trial_results '
    'WHERE id=? AND brain_id=? AND trial_id=? AND attempt=?'
)
_HAS_OPERATIONS = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='improvement_operations'"


def _placeholders(count: int) -> str:
    return ','.join(['?'] * count)


def _links_query(table: str) -> str:
    """Every cell of one comparison with its trial and current attempt, in cell order."""
    return (
        'SELECT l.cell_position,l.trial_id,t.status,t.attempt,a.status AS attempt_status,'
        f'a.result_json,a.workspace_json FROM {table} l '
        'JOIN improvement_trials t ON t.id=l.trial_id AND t.brain_id=l.brain_id '
        'LEFT JOIN improvement_trial_attempts a ON a.trial_id=t.id AND a.brain_id=t.brain_id '
        'AND a.attempt=t.attempt '
        f'WHERE l.brain_id=? AND l.comparison_id=? ORDER BY l.cell_position LIMIT {_ROW_CAP}'
    )


def _settled(link) -> bool:
    finished = trials_mod.TERMINAL
    return (
        link['status'] in finished
        and link['attempt_status'] in finished
        and link['result_json'] is not None
    )


class ComparisonSchedule:
    """Decide which cell of a comparison may be admitted next, on one shared store."""

    def __init__(self, plans, trials):
        same_store = (
            type(plans) is ExperimentPlans
            and type(trials) is trials_mod.TrialStore
            and trials.assets is plans.assets
            and trials.store is plans.store
            and trials.workspace.root == plans.admission.trials.workspace.root
        )
        if not same_store:
            raise TypeError('concrete_same_store_schedule_required')
        self.plans = plans
        self.trials = trials
        self.store = plans.store
        self.records = plans.records

    def require_idle(self, connection, brain, experiment_id):
        """Raise while any trial or role operation of the experiment is still unfinished."""
        scope, scope_args = links_mod.experiment_trial_scope(connection, brain, experiment_id)
        done = tuple(sorted(trials_mod.TERMINAL))
        open_trial = connection.execute(
            f'SELECT 1 FROM improvement_trials t JOIN ({scope}) l '
            'ON l.trial_id=t.id AND l.brain_id=t.brain_id '
            f'WHERE t.status NOT IN ({_placeholders(len(done))}) LIMIT 1',
            (*scope_args, *done),
        ).fetchone()
        if open_trial:
            raise store_mod.ConflictError(_PENDING)
        # Older stores have no operations table, and so no operations to wait for.
        if not connection.execute(_HAS_OPERATIONS).fetchone():
            return
        finished_roles = tuple(sorted(operation_schema.TERMINAL))
        open_role = connection.execute(
            'SELECT 1 FROM improvement_operations WHERE brain_id=? AND experiment_id=? '
            f'AND status NOT IN ({_placeholders(len(finished_roles))}) LIMIT 1',
            (brain, experiment_id, *finished_roles),
        ).fetchone()
        if open_role:
            raise store_mod.ConflictError(_PENDING)

    def _replayed_slot(self, connection, brain, event):
        """The cell an earlier admission with this event key already took."""
        if event['operation'] not in _REPLAY_OPERATIONS:
            raise store_mod.ConflictError('event_payload_conflict')
        earlier = _loads(event['result_json'])
        trial = self.trials._row(connection, brain, earlier['trial_id'])
        return _loads(trial['request_json'])['lineage']['cell_position']

    def _check_cell(self, connection, brain, link):
        """Raise ValueError unless the cell's result is published and its workspace cleaned up."""
        pointer = _loads(link['result_json'])
        if type(pointer) is not dict or set(pointer) != _POINTER_KEYS:
            raise ValueError('invalid_result_pointer')
        lookup = (pointer['result_id'], brain, link['trial_id'], link['attempt'])
        published = connection.execute(_SELECT_RESULT, lookup).fetchone()
        if published is None or any(published[k] != pointer[k] for k in _PUBLISHED_FIELDS):
            raise ValueError('missing_published_result')
        raw_receipt = link['workspace_json']
        receipt = None if raw_receipt is None else _loads(raw_receipt)
        proven = self.trials.workspace.cleanup_proven(link['trial_id'], link['attempt'], receipt)
        if not proven:
            raise ValueError('cleanup_unproven')

    def next_slot(self, principal, experiment_id, comparison_id, expected_generation, event_key):
        """The position of the next cell to admit, after every earlier cell is fully settled."""
        brain = trial_records._brain(principal)
        with contextlib.closing(self.store._conn()) as connection:
            # A replayed admission already chose its slot for good. Recover that first, before
            # any check on the current state; Admission then verifies the exact event.
            event = connection.execute(_SELECT_EVENT, (brain, event_key)).fetchone()
            if event is not None:
                return self._replayed_slot(connection, brain, event)
            experiment = self.records._row(connection, brain, experiment_id)
            self.records._public(experiment)
            in_step = experiment['generation'] == expected_generation
            if not in_step or experiment['phase'] not in _SCHEDULING_PHASES:
                raise store_mod.ConflictError('experiment_state_stale')
            comparison = connection.execute(
                _SELECT_COMPARISON, (brain, experiment_id, comparison_id)
            ).fetchone()
            if comparison is None:
                raise PermissionError('experiment_comparison_unavailable')
            table = links_mod.comparison_table(connection, brain, comparison_id)
            cells = list(connection.execute(_links_query(table), (brain, comparison_id)))
            positions = [cell['cell_position'] for cell in cells]
            if positions != list(range(len(cells))) or not all(map(_settled, cells)):
                raise store_mod.ConflictError('experiment_cell_pending_or_gapped')
            if len(cells) >= comparison['cell_count']:
                raise store_mod.ConflictError('experiment_comparison_exhausted')
            for cell in cells:
                try:
                    self._check_cell(connection, brain, cell)
                except (ValueError, TypeError, KeyError) as error:
                    raise store_mod.ConflictError(
                        'experiment_cell_pending_or_incomplete'
                    ) from error
            return len(cells)
