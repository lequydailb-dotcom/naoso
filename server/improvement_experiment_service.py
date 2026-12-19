"""Owner-driven experiment actions, layered on the trial dispatcher and its ledger.

Every owner action runs as one asyncio task owned by this service and keyed by
(brain, experiment, event key). Asking again with the same key joins the task that is already
running; the same key with a different request is a conflict.

A stop happens in two steps. The durable 'stopping' phase is written first. After that every
linked trial and role operation is cancelled and drained, and only once all of them have
settled and their workspaces are proven clean does the experiment reach its final phase.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing

import improvement_store as IM
from improvement_comparison_plans import ExperimentPlans
from improvement_experiments import _generation, _identifier
from improvement_experiment_schema import TERMINAL_PHASES
from improvement_trial_records import _brain
from improvement_trial_runner import _drain, _settled_call
from improvement_trial_service import OwnerTrialService
from improvement_trials import TERMINAL
from improvement_execution_limits import (
    MAX_COMPARISON_TRIALS,
    MAX_PREPARATION_TRIALS,
    MAX_ROLE_ATTEMPTS,
    MAX_ROLE_OPERATIONS,
    MAX_TRIAL_ATTEMPTS,
)
from improvement_operation_schema import TERMINAL as ROLE_TERMINAL
from improvement_comparison_links import comparison_tables, experiment_trial_scope, has_view_binding

TRIAL_HISTORY_CHANGED = 'experiment_trial_history_changed'
ROLE_HISTORY_CHANGED = 'experiment_role_history_changed'

# Columns that together name one particular stop request.
STOP_IDENTITY_COLUMNS = (
    'generation',
    'stop_kind',
    'stop_event_key',
    'stop_reason',
    'definition_hash',
)

# Kinds of owned task that must finish before trials are snapshotted for a stop.
ADMISSION_KINDS = frozenset({'next', 'preparation_next'})

# Kinds of owned task (besides every 'workflow:' kind) a stop joins before its final step.
KINDS_JOINED_BY_STOP = frozenset(
    {
        'create',
        'bind',
        'freeze',
        'report',
        'resume',
        'select_candidate',
        'view-freeze',
        'view-evidence',
    }
)

VIEW_CONTROLS = ('view-freeze', 'view-evidence')
PLAN_CONTROLS = frozenset(
    {'create', 'bind', 'freeze', 'report', 'select', 'view-freeze', 'view-evidence'}
)

# Event under which each workflow control records its result, for replay after a stop.
RECORDED_EVENT_OF = {
    'preparation-freeze': 'preparation_owner_freeze',
    'preparation-complete': 'preparation_complete',
    'propose': 'proposal_generate',
    'semantic-review': 'semantic_review',
    'semantic-arbitrate': 'semantic_owner_arbitration',
}

# The only parts of semantic evidence this service hands back.
PUBLIC_EVIDENCE_FIELDS = (
    'receipt_id',
    'candidate_id',
    'experiment_id',
    'operation_id',
    'result_id',
    'binding_hash',
    'assessment',
    'native_verdict',
    'verdict',
    'owner_assessment',
    'business_proof',
)

# Frozen definition fields that are re-prepared before a blocked experiment resumes.
RESUME_DEFINITION_FIELDS = (
    'experiment_id',
    'contract_id',
    'case_set_id',
    'base_bundle_id',
    'timeout_seconds',
)
RESUMABLE_BLOCKERS = ('source_unavailable', 'runtime_unavailable')

# A trial only moves through a few states (reserve, prepare, run, evaluate) and a role a few
# more, so this many cancel tries is enough to catch each at a stable generation.
TRIAL_CANCEL_TRIES = 5
ROLE_CANCEL_TRIES = 8

LINKED_TRIALS_SQL = (
    'SELECT l.*,t.status AS trial_status,t.generation AS trial_generation,'
    't.attempt AS current_attempt,t.request_hash AS actual_request_hash '
    'FROM {table} l JOIN improvement_trials t ON t.id=l.trial_id AND t.brain_id=l.brain_id '
    'WHERE l.brain_id=? AND l.experiment_id=? ORDER BY l.trial_id LIMIT ?'
)
TRIAL_ATTEMPTS_SQL = (
    'SELECT a.*,c.status AS call_status,c.engine_at AS call_engine_at,'
    'c.brain_id AS call_brain_id,c.purpose AS call_purpose,c.reason_ref AS call_reason_ref,'
    'c.mirror_ref AS call_mirror_ref,c.attempt AS call_attempt,c.context_ref AS call_context_ref '
    'FROM improvement_trial_attempts a JOIN ({scope}) l '
    'ON l.trial_id=a.trial_id AND l.brain_id=a.brain_id '
    'LEFT JOIN agent_calls c ON c.id=a.call_id ORDER BY a.trial_id,a.attempt LIMIT ?'
)
ROLE_OPERATIONS_SQL = (
    'SELECT * FROM improvement_operations WHERE brain_id=? AND experiment_id=? '
    'ORDER BY id LIMIT ?'
)
ROLE_ATTEMPTS_SQL = (
    'SELECT a.* FROM improvement_operation_attempts a JOIN improvement_operations o '
    'ON o.id=a.operation_id AND o.brain_id=a.brain_id WHERE o.brain_id=? AND o.experiment_id=? '
    'ORDER BY a.operation_id,a.attempt LIMIT ?'
)
ARM_ORDINALS_SQL = (
    'SELECT ordinal FROM improvement_experiment_arms WHERE brain_id=? AND experiment_id=?'
)
COMPARISON_OF_EXPERIMENT_SQL = (
    'SELECT {columns} FROM improvement_comparisons WHERE id=? AND brain_id=? AND experiment_id=?'
)


def _ledger_settled(status, engine_at):
    """A call that reached the engine ends ok, error or interrupted; one that never did must
    have been refunded."""
    if engine_at is None:
        return status == 'refunded'
    return status in ('ok', 'error', 'interrupted')


def _stop_identity(experiment_row):
    return [experiment_row[column] for column in STOP_IDENTITY_COLUMNS]


def _workspace_receipt(attempt):
    stored = attempt['workspace_json']
    return None if stored is None else json.loads(stored)


def _fetch_dicts(db, sql, params):
    return [dict(found) for found in db.execute(sql, params)]


async def _settle_all(tasks):
    """Wait for every task to end, whatever each one raises."""
    if tasks:
        await _drain(asyncio.gather(*tasks, return_exceptions=True))


def _linked_trials(db, brain_id, exp_id, schema_version):
    """Every trial link of the experiment, across the comparison and preparation formats.

    The comparison formats together hold at most 16,000 cells; preparation keeps its own bound
    of 2,000. Going over either one means the history was tampered with.
    """
    comparison_formats = comparison_tables(db)
    limits = [(name, MAX_COMPARISON_TRIALS) for name in comparison_formats]
    if schema_version >= 6:
        limits.append(('improvement_preparation_trial_links', MAX_PREPARATION_TRIALS))
    collected = []
    comparison_total = 0
    for name, limit in limits:
        batch = _fetch_dicts(
            db, LINKED_TRIALS_SQL.format(table=name), (brain_id, exp_id, limit + 1)
        )
        if len(batch) > limit:
            raise IM.ConflictError(TRIAL_HISTORY_CHANGED)
        if name in comparison_formats:
            comparison_total += len(batch)
            if comparison_total > MAX_COMPARISON_TRIALS:
                raise IM.ConflictError(TRIAL_HISTORY_CHANGED)
        collected += batch
    if len(set(item['trial_id'] for item in collected)) != len(collected):
        raise IM.ConflictError(TRIAL_HISTORY_CHANGED)
    return collected


def _trial_attempts(db, brain_id, exp_id):
    # Joining a UNION scope stays under SQLite's host parameter limit even at the full
    # 18,000-cell bound, and narrows the rows before any attempt or reservation is read.
    scope_sql, scope_params = experiment_trial_scope(db, brain_id, exp_id)
    return _fetch_dicts(
        db, TRIAL_ATTEMPTS_SQL.format(scope=scope_sql), (*scope_params, MAX_TRIAL_ATTEMPTS + 1)
    )


def _ledger_call_matches(attempt, brain_id, exp_id):
    """Is the ledger call joined to this attempt exactly the one the trial reserved?"""
    trial_id, number = attempt['trial_id'], attempt['attempt']
    wanted = {
        'call_brain_id': brain_id,
        'call_engine_at': attempt['engine_at'],
        'call_purpose': 'improve_probe',
        'call_attempt': number,
        'call_context_ref': 'improvement:' + exp_id,
        'call_mirror_ref': 'improvement_trial:' + trial_id,
        'call_reason_ref': 'improvement_trial:' + trial_id + ':attempt:' + str(number),
    }
    return all(attempt[column] == value for column, value in wanted.items())


def _trial_history_intact(links, attempts, brain_id, exp_id):
    if len(attempts) > MAX_TRIAL_ATTEMPTS:
        return False
    if any(link['request_hash'] != link['actual_request_hash'] for link in links):
        return False
    expected_pairs = set()
    for link in links:
        for number in range(1, link['current_attempt'] + 1):
            expected_pairs.add((link['trial_id'], number))
    if set((item['trial_id'], item['attempt']) for item in attempts) != expected_pairs:
        return False
    return all(_ledger_call_matches(item, brain_id, exp_id) for item in attempts)


def _everything_settled(snapshot):
    """True when every linked trial, role and their ledger calls have reached an end state."""
    links, attempts, operations, operation_attempts = snapshot
    if not all(link['trial_status'] in TERMINAL for link in links):
        return False
    if not all(item['status'] in TERMINAL for item in attempts):
        return False
    if not all(operation['status'] in ROLE_TERMINAL for operation in operations):
        return False
    if not all(item['status'] in ROLE_TERMINAL for item in operation_attempts):
        return False
    if not all(_ledger_settled(item['call_status'], item['call_engine_at']) for item in attempts):
        return False
    return all(
        _ledger_settled(item['bound_call']['status'], item['bound_call']['engine_at'])
        for item in operation_attempts
    )


def _observe_outcome(done):
    # Reading the outcome keeps asyncio from logging it as never retrieved.
    if not done.cancelled():
        done.exception()


def _call_arguments(checked):
    """A validated request minus its event key, ready to pass on as keyword arguments."""
    return {name: item for name, item in checked.items() if name != 'event_key'}


def _check_role_history(execution, db, operation, operation_attempts):
    """Attempts of one role must be numbered 1..n, each bound to its own ledger call; the bound
    call is attached to the attempt as `bound_call`."""
    execution.records._public(operation)
    own = [item for item in operation_attempts if item['operation_id'] == operation['id']]
    if [item['attempt'] for item in own] != list(range(1, operation['attempt'] + 1)):
        raise IM.ConflictError(ROLE_HISTORY_CHANGED)
    for item in own:
        item['bound_call'] = dict(execution.bound_call(db, operation, item))
        if item['bound_call']['engine_at'] != item['engine_at']:
            raise IM.ConflictError(ROLE_HISTORY_CHANGED)


def _joined_by_stop(kind):
    return kind.startswith('workflow:') or kind in KINDS_JOINED_BY_STOP


class ExperimentService:
    def __init__(self, plans, trial_service):
        matching = (
            type(plans) is ExperimentPlans
            and type(trial_service) is OwnerTrialService
            and plans.host is trial_service.host
            and plans.assets is trial_service.assets
            and plans.admission.trials.store is trial_service.trials.store
            and plans.admission.trials.workspace.root == trial_service.trials.workspace.root
        )
        if not matching:
            raise TypeError('concrete_experiment_service_required')
        from improvement_comparison_schedule import ComparisonSchedule
        from improvement_compositions import ComposerService
        from improvement_experiment_admission import ExperimentAdmission
        from improvement_operation_execution import OperationExecution
        from improvement_operation_runner import OperationRunner
        from improvement_operation_tasks import OperationTasks
        from improvement_preparation import PreparationService
        from improvement_proposals import ProposalService
        from improvement_semantic_review import SemanticReview
        from improvement_view_admission import ViewExperimentAdmission
        from improvement_views import EffectiveViews, _retired

        self.plans = plans
        self.records = plans.records
        self.assets = plans.assets
        self.store = plans.store
        self.trial_service = trial_service
        self.trials = trial_service.trials
        self.tasks = trial_service.tasks
        self.admission = ExperimentAdmission(plans)
        self.preparation = PreparationService(plans)
        execution = OperationExecution(plans, trial_service)
        self.execution = execution
        self.operation_tasks = OperationTasks(execution, OperationRunner(execution))
        self.proposals = ProposalService(execution, self.operation_tasks)
        self.semantic = SemanticReview(execution, self.operation_tasks)
        self.composer = ComposerService(execution, self.operation_tasks)
        self.schedule = ComparisonSchedule(plans, self.trials)
        shared_views = plans.host._views
        if shared_views is None or _retired(shared_views):
            shared_views = EffectiveViews(plans, self.semantic)
        elif shared_views.semantic._closed:
            # Only the owner that built these views may retire them. Wrapping a closed semantic
            # workflow in a fresh facade would not give that authority back.
            raise IM.ConflictError('comparison_view_lifetime_unavailable')
        self.views = shared_views
        self.view_admission = ViewExperimentAdmission(plans, shared_views, self.schedule)
        self.trials.bind_views(shared_views)
        # (brain, experiment, event key) -> (request hash, kind, task)
        self._operations = {}
        self._event_loop = None
        self._closed = False
        self._closing = None

    # ----- small helpers -----

    def _reader(self):
        """A short read connection that closes itself."""
        return closing(self.store._conn())

    def _writer(self):
        """The store's single write transaction."""
        return self.store._Tx(self.store)

    def _validated_row(self, db, brain_id, exp_id):
        """The experiment row, once its public projection has accepted it."""
        found = self.records._row(db, brain_id, exp_id)
        self.records._public(found)
        return found

    # ----- owned tasks -----

    def _pin_loop(self):
        """Tie the service to the first event loop that drives it."""
        running = asyncio.get_running_loop()
        if self._event_loop is None:
            self._event_loop = running
        elif running is not self._event_loop:
            raise RuntimeError('experiment_service_loop_changed')

    async def _await_owned(self, task):
        outcome, interrupted = await _drain(asyncio.gather(task, return_exceptions=True))
        if interrupted is not None:
            raise interrupted
        (value,) = outcome
        if isinstance(value, BaseException):
            raise value
        return value

    async def _run_owned(self, principal, experiment_id, event_key, kind, payload, callback):
        self._pin_loop()
        brain_id = _brain(principal)
        _identifier(experiment_id)
        # Same event key rule as the shared event store, enforced before any task exists.
        if not (type(event_key) is str and 8 <= len(event_key) <= 160):
            raise ValueError('invalid_event_key')
        if self._closed:
            raise RuntimeError('experiment_service_closed')
        slot = (brain_id, experiment_id, event_key)
        request_hash = IM._hash([kind, payload])
        if slot in self._operations:
            known_hash, _, known_task = self._operations[slot]
            if known_hash != request_hash:
                raise IM.ConflictError('experiment_operation_identity_conflict')
            return await self._await_owned(known_task)
        owned = asyncio.create_task(callback())
        self._operations[slot] = (request_hash, kind, owned)
        owned.add_done_callback(lambda done: self._forget(slot, done))
        return await self._await_owned(owned)

    def _forget(self, slot, done):
        entry = self._operations.get(slot)
        if entry is not None and entry[2] is done:
            del self._operations[slot]
        _observe_outcome(done)

    def _owned_tasks(self, brain_id, exp_id, accepts):
        """Owned tasks of one experiment whose kind `accepts` approves."""
        return tuple(
            task
            for (task_brain, task_experiment, _), (_, kind, task) in self._operations.items()
            if (task_brain, task_experiment) == (brain_id, exp_id) and accepts(kind)
        )

    # ----- stopping -----

    def _snapshot(self, db, brain_id, exp_id):
        """(trial links, trial attempts, role operations, role attempts) of one experiment,
        after proving none of it was altered. Only role rows make it read `self.execution`."""
        schema_version = db.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
        schema_version = schema_version[0]
        links = _linked_trials(db, brain_id, exp_id, schema_version)
        attempts = _trial_attempts(db, brain_id, exp_id)
        if not _trial_history_intact(links, attempts, brain_id, exp_id):
            raise IM.ConflictError(TRIAL_HISTORY_CHANGED)
        if schema_version < 6:
            return links, attempts, [], []
        params = (brain_id, exp_id)
        operations = _fetch_dicts(db, ROLE_OPERATIONS_SQL, (*params, MAX_ROLE_OPERATIONS + 1))
        operation_attempts = _fetch_dicts(db, ROLE_ATTEMPTS_SQL, (*params, MAX_ROLE_ATTEMPTS + 1))
        too_many = (
            len(operations) > MAX_ROLE_OPERATIONS or len(operation_attempts) > MAX_ROLE_ATTEMPTS
        )
        if too_many:
            raise IM.ConflictError(ROLE_HISTORY_CHANGED)
        for operation in operations:
            _check_role_history(self.execution, db, operation, operation_attempts)
        return links, attempts, operations, operation_attempts

    def _workspaces_clean(self, snapshot):
        trial_workspace = self.trials.workspace
        for item in snapshot[1]:
            receipt = _workspace_receipt(item)
            if not trial_workspace.cleanup_proven(item['trial_id'], item['attempt'], receipt):
                return False
        role_workspace = self.execution.workspace
        for item in snapshot[3]:
            receipt = _workspace_receipt(item)
            if not role_workspace.cleanup_proven(item['operation_id'], item['attempt'], receipt):
                return False
        return True

    def _finish_stop(self, owner, exp_id):
        """Check workspaces outside the writer, then do the final compare-and-set while holding
        the brain's real execution lock."""
        brain_id = _brain(owner)
        lock = self.trials.workspace.acquire_brain_execution(brain_id)
        if lock is None:
            # Someone else holds the brain right now; report the row as it stands.
            return self.records.get(owner, exp_id)
        try:
            return self._finish_under_lock(owner, brain_id, exp_id)
        finally:
            lock.close()

    def _finish_under_lock(self, owner, brain_id, exp_id):
        with self._reader() as db:
            stored = self.records._row(db, brain_id, exp_id)
            visible = self.records._public(stored)
            if stored['phase'] != 'stopping':
                return visible
            identity = _stop_identity(stored)
            before = self._snapshot(db, brain_id, exp_id)
        if not (_everything_settled(before) and self._workspaces_clean(before)):
            return visible
        finish_key = 'experiment-finish-' + IM._hash([brain_id, exp_id, identity[2]])
        payload = {'experiment_id': exp_id, 'stop_identity': identity}
        with self._writer() as db:
            stored = self.records._row(db, brain_id, exp_id)
            if stored['phase'] in TERMINAL_PHASES:
                return self.records._public(stored)
            moved = (
                stored['phase'] != 'stopping'
                or _stop_identity(stored) != identity
                or self._snapshot(db, brain_id, exp_id) != before
            )
            if moved:
                raise IM.ConflictError('experiment_stop_state_changed')
            db.execute(
                'UPDATE improvement_experiments '
                'SET phase=stop_kind,generation=generation+1,updated_at=? '
                'WHERE id=? AND brain_id=?',
                (time.time(), exp_id, brain_id),
            )
            final = self.records._public(self.records._row(db, brain_id, exp_id))
            self.assets._event(db, owner, finish_key, 'experiment_finish_stop', payload, final)
            return final

    def _stop_state(self, brain_id, exp_id):
        """(public row, stop event key, snapshot); there is no key unless the row is stopping."""
        with self._reader() as db:
            stored = self.records._row(db, brain_id, exp_id)
            visible = self.records._public(stored)
            stopping = stored['phase'] == 'stopping'
            stop_key = stored['stop_event_key'] if stopping else None
            snapshot = self._snapshot(db, brain_id, exp_id) if stopping else None
        return visible, stop_key, snapshot

    async def _fence(self, tries, read_current, request_cancel, key_prefix, identity):
        """Cancel one trial or role at the generation it has right now, retrying while it keeps
        moving underneath. `read_current()` gives its row, or None once it has already ended."""
        for _ in range(tries):
            current = await read_current()
            if current is None:
                return
            generation = current['generation']
            fence_key = key_prefix + IM._hash([*identity, generation])
            try:
                await request_cancel(expected_generation=generation, event_key=fence_key)
            except IM.ConflictError:
                continue
            return

    async def _live_trial(self, owner, trial_id):
        trial = await asyncio.to_thread(self.trials.get, owner, trial_id)
        return None if trial['status'] in TERMINAL else trial

    async def _cancel_trial(self, owner, brain_id, exp_id, stop_key, trial_id):
        await self._fence(
            TRIAL_CANCEL_TRIES,
            lambda: self._live_trial(owner, trial_id),
            lambda **fence: self.trial_service.cancel(owner, trial_id, **fence),
            'experiment-cancel-',
            [brain_id, exp_id, stop_key, trial_id],
        )

    async def _cancel_role(self, owner, brain_id, exp_id, stop_key, operation_id):
        # Even a role row that is already complete needs the owner-cancel fence and a task drain.
        await self._fence(
            ROLE_CANCEL_TRIES,
            lambda: asyncio.to_thread(self.execution.get, owner, operation_id),
            lambda **fence: self.operation_tasks.cancel(owner, operation_id, **fence),
            'experiment-role-cancel-',
            [brain_id, exp_id, stop_key, operation_id],
        )

    async def _workflow_scope(self, workflow, entry):
        """The experiment a workflow's owned entry belongs to."""
        if workflow is not self.composer:
            return entry[2]
        # Composer entries are scoped by a permission, and the permission names the experiment.
        permission = await _settled_call(workflow.permissions.get, entry[3], entry[2])
        return permission['experiment_id']

    async def _join_role_workflows(self, brain_id, exp_id):
        """Wait for proposal, semantic and composer work that belongs to this experiment."""
        role_workflows = (self.proposals, self.semantic, self.composer)
        for workflow in role_workflows:
            belonging = []
            for key, entry in list(workflow._operations.items()):
                if key[0] == brain_id and await self._workflow_scope(workflow, entry) == exp_id:
                    belonging.append(entry[1])
            await _settle_all(belonging)

    async def _drive_stop(self, owner, exp_id):
        brain_id = _brain(owner)
        # The durable stopping fence is already written, so after these admissions end no native
        # hand-off can slip past the fresh link snapshot taken next.
        await _settle_all(self._owned_tasks(brain_id, exp_id, lambda kind: kind in ADMISSION_KINDS))
        visible, stop_key, snapshot = await _settled_call(self._stop_state, brain_id, exp_id)
        if stop_key is None:
            return visible
        links, _, operations, _ = snapshot
        trial_ids = [link['trial_id'] for link in links]
        for trial_id in trial_ids:
            await self._cancel_trial(owner, brain_id, exp_id, stop_key, trial_id)
        await self.tasks.drain_owned(owner, trial_ids)
        # The stopping writer already fences late create, reserve and repair. Each native role
        # task is cancelled BEFORE its whole model and publication workflow is joined.
        for operation in operations:
            await self._cancel_role(owner, brain_id, exp_id, stop_key, operation['id'])
        await self._join_role_workflows(brain_id, exp_id)
        await _settle_all(self._owned_tasks(brain_id, exp_id, _joined_by_stop))
        return await _settled_call(self._finish_stop, owner, exp_id)

    # ----- workflow controls -----

    def _require_candidate(self, db, brain_id, exp_id, candidate_id):
        """Refuse a candidate that belongs to some other experiment."""
        candidate = self.plans.authoring.records._row(db, brain_id, candidate_id)
        if candidate['experiment_id'] != exp_id:
            raise PermissionError('experiment_candidate_unavailable')

    def _check_candidate(self, owner, exp_id, candidate_id):
        with self._reader() as db:
            self._require_candidate(db, _brain(owner), exp_id, candidate_id)

    def _recorded_result(self, db, owner, brain_id, operation, checked, experiment_payload):
        """What a workflow control already recorded, or None when it never ran."""
        key = checked['event_key']
        event = RECORDED_EVENT_OF[operation]
        request = experiment_payload
        if event.startswith('semantic_'):
            # Semantic controls are recorded against their candidate, not the experiment.
            request = {
                'candidate_id': checked['candidate_id'],
                'expected_generation': checked['expected_generation'],
            }
        if event == 'semantic_owner_arbitration':
            request['receipt_id'] = checked['receipt_id']
            request['verdict'] = checked['verdict']
            request['reason'] = checked['reason']
            request['binding_hash'] = checked['expected_binding_hash']
        found = self.assets._replay(db, brain_id, key, event, request)
        if found is not None or operation not in ('propose', 'semantic-review'):
            return found
        # The control itself left no record, but the operation it started may have.
        starter = self.proposals if operation == 'propose' else self.semantic
        started = self.assets._replay(
            db, brain_id, starter._start_key(brain_id, key), event + '_start', request
        )
        if started is None:
            return None
        operation_row = self.execution._row(db, owner, started['operation_id'])
        return {
            **started,
            'status': 'operation_recorded',
            'operation_status': operation_row['status'],
        }

    def _replay_after_stop(self, owner, exp_id, operation, checked):
        """Once stopped, answer only from what was already recorded: no source reads and no
        dispatch. Returns (answered, result); answered is False while the experiment still runs.

        The check reads the durable phase, so a service rebuilt after a restart behaves the same;
        an in-memory flag would refuse retries of past work and vanish on restart. No new intent
        ever gets through here.
        """
        brain_id = _brain(owner)
        admitted = earlier = None
        with self._reader() as db:
            phase = self._validated_row(db, brain_id, exp_id)['phase']
            if phase != 'stopping' and phase not in TERMINAL_PHASES:
                return False, None
            if 'candidate_id' in checked:
                self._require_candidate(db, brain_id, exp_id, checked['candidate_id'])
            if operation in ('compose', 'compose-authorize'):
                permissions = self.composer.permissions
                answered, earlier = permissions.replay_control(owner, exp_id, operation, checked)
            elif operation in ('semantic-evidence', 'compose-preview'):
                # Neither of these ever records anything worth replaying.
                answered = False
            else:
                request = {
                    'experiment_id': exp_id,
                    'expected_generation': checked['expected_generation'],
                }
                if operation == 'preparation-next':
                    admitted = self.preparation._replay(db, owner, request, checked['event_key'])
                    answered = admitted is not None
                else:
                    earlier = self._recorded_result(
                        db, owner, brain_id, operation, checked, request
                    )
                    answered = earlier is not None
            if not answered:
                raise IM.ConflictError('experiment_stopping')
        if admitted is None:
            return True, earlier
        return True, self._trial_view(owner, admitted.trial_id)

    def _trial_view(self, owner, trial_id):
        from improvement_trial_views import read_trial

        return read_trial(self.assets, owner, trial_id)

    async def _dispatch_admitted(self, owner, exp_id, admit):
        """Admit one trial with `admit()` and hand it to the task runner. The reservation is
        given back when the experiment can no longer run it, or when anything fails first."""
        admitted = None
        handed_off = False
        try:
            admitted = await admit()
            trial = await asyncio.to_thread(self.trials.get, owner, admitted.trial_id)
            experiment = await asyncio.to_thread(self.records.get, owner, exp_id)
            if trial['status'] == 'reserved':
                halted = experiment['phase'] in (*TERMINAL_PHASES, 'stopping', 'blocked')
                if self._closed or halted:
                    await self.trial_service._abandon_unclaimed(owner, admitted)
                else:
                    reserve_key = admitted.reserve_event_key
                    await self.tasks.start(owner, admitted.request, event_key=reserve_key)
                    handed_off = True
            return await _settled_call(self._trial_view, owner, admitted.trial_id)
        except (Exception, asyncio.CancelledError):
            if not handed_off and admitted is not None:
                await self.trial_service._abandon_unclaimed(owner, admitted)
            raise

    async def _permission_step(self, owner, exp_id, operation, key, arguments):
        """Preview or authorize a composer permission, with the composer open on both sides."""
        composer = self.composer
        if operation == 'compose-preview':
            step = composer.permissions.preview
        else:
            step = composer.permissions.authorize
        composer._open()
        outcome = await _settled_call(step, owner, exp_id, event_key=key, **arguments)
        composer._open()
        return outcome

    async def _run_workflow(self, owner, exp_id, operation, checked, arguments):
        key = checked['event_key']
        if operation.startswith('compose'):
            permissions = self.composer.permissions
            authorization = arguments.get('authorization_id')
            await _settled_call(permissions.scope, owner, exp_id, authorization)
            if operation == 'compose-revoke':
                return await _settled_call(permissions.revoke, owner, event_key=key, **arguments)
        answered, earlier = await _settled_call(
            self._replay_after_stop, owner, exp_id, operation, checked
        )
        if answered:
            return earlier
        if 'candidate_id' in arguments:
            candidate_id = arguments['candidate_id']
            await _settled_call(self._check_candidate, owner, exp_id, candidate_id)
        # Controls that are coroutines of their own workflow.
        native = {
            'compose': lambda: self.composer.compose(owner, event_key=key, **arguments),
            'propose': lambda: self.proposals.generate(owner, exp_id, event_key=key, **arguments),
            'semantic-review': lambda: self.semantic.review(owner, event_key=key, **arguments),
        }
        if operation in native:
            return await native[operation]()
        if operation in ('compose-preview', 'compose-authorize'):
            return await self._permission_step(owner, exp_id, operation, key, arguments)
        if operation == 'semantic-arbitrate':
            return await _settled_call(self.semantic.arbitrate, owner, event_key=key, **arguments)
        if operation == 'semantic-evidence':
            evidence = await _settled_call(self.semantic.current_evidence, owner, **arguments)
            # Private source bytes and runtime paths stay out of cold metadata and out of this
            # explicit view, which the current sources guard.
            return {field: evidence[field] for field in PUBLIC_EVIDENCE_FIELDS}
        if operation == 'preparation-next':

            def admit():
                step = self.preparation.admit_next
                return _settled_call(step, owner, exp_id, event_key=key, **arguments)

            return await self._dispatch_admitted(owner, exp_id, admit)
        preparation = self.preparation
        step = preparation.freeze if operation == 'preparation-freeze' else preparation.complete
        return await _settled_call(step, owner, exp_id, event_key=key, **arguments)

    async def workflow(self, principal, experiment_id, operation, value):
        """The owner's closed set of C controls, owned before any synchronous source or SQL work."""
        from improvement_experiment_requests import WORKFLOW_CONTROLS, validate

        if operation not in WORKFLOW_CONTROLS:
            raise ValueError('invalid_experiment_control')
        checked = validate(value, operation)
        _identifier(experiment_id)
        arguments = _call_arguments(checked)
        is_next = operation == 'preparation-next'
        kind = 'preparation_next' if is_next else f'workflow:{operation}'

        def run():
            return self._run_workflow(principal, experiment_id, operation, checked, arguments)

        key = checked['event_key']
        return await self._run_owned(principal, experiment_id, key, kind, checked, run)

    async def cancel(self, principal, experiment_id, *, expected_generation, event_key):
        _generation(expected_generation)

        async def run():
            acknowledgment = await _settled_call(
                self.records.begin_stop,
                principal,
                experiment_id,
                kind='cancelled',
                reason='owner_requested',
                expected_generation=expected_generation,
                event_key=event_key,
            )
            settled = await self._drive_stop(principal, experiment_id)
            return {'acknowledgment': acknowledgment, 'current': settled}

        request = {'expected_generation': expected_generation}
        return await self._run_owned(principal, experiment_id, event_key, 'cancel', request, run)

    # ----- next trial of a comparison -----

    def _next_slot(self, owner, exp_id, comparison_id, generation, key):
        return self.schedule.next_slot(owner, exp_id, comparison_id, generation, key)

    def _admit_comparison_trial(self, owner, exp_id, comparison_id, generation, key):
        brain_id = _brain(owner)
        with self._reader() as db:
            uses_view = has_view_binding(db, brain_id, comparison_id)
        if uses_view:
            return self.view_admission.admit_next(
                owner, exp_id, comparison_id, expected_generation=generation, event_key=key
            )

        def admit_at(position):
            return self.admission.admit(
                owner,
                exp_id,
                comparison_id,
                position,
                expected_generation=generation,
                event_key=key,
            )

        position = self._next_slot(owner, exp_id, comparison_id, generation, key)
        with self._reader() as db:
            already_recorded = (
                db.execute(
                    'SELECT 1 FROM improvement_events WHERE brain_id=? AND event_key=?',
                    (brain_id, key),
                ).fetchone()
                is not None
            )
            if not already_recorded:
                self.schedule.require_idle(db, brain_id, exp_id)
        if already_recorded:
            # A repeat of a recorded admission: the admission itself replays the answer.
            return admit_at(position)
        lock = self.trials.workspace.acquire_brain_execution(brain_id)
        if lock is None:
            raise IM.ConflictError('experiment_execution_busy')
        try:
            # Under the execution lock pick the slot and check idleness once more.
            position = self._next_slot(owner, exp_id, comparison_id, generation, key)
            with self._reader() as db:
                self.schedule.require_idle(db, brain_id, exp_id)
            return admit_at(position)
        finally:
            lock.close()

    async def next(
        self, principal, experiment_id, comparison_id, *, expected_generation, event_key
    ):
        _identifier(comparison_id)
        _generation(expected_generation)
        slot_args = (principal, experiment_id, comparison_id, expected_generation, event_key)

        def run():
            return self._dispatch_admitted(
                principal,
                experiment_id,
                lambda: _settled_call(self._admit_comparison_trial, *slot_args),
            )

        request = {'comparison_id': comparison_id, 'expected_generation': expected_generation}
        return await self._run_owned(principal, experiment_id, event_key, 'next', request, run)

    # ----- comparison views -----

    def _comparison_proof(self, db, owner, exp_id, comparison_id):
        brain_id = _brain(owner)
        stored = self._validated_row(db, brain_id, exp_id)
        comparison = db.execute(
            COMPARISON_OF_EXPERIMENT_SQL.format(columns='*'), (comparison_id, brain_id, exp_id)
        ).fetchone()
        if comparison is None:
            raise PermissionError('experiment_comparison_unavailable')
        arm = db.execute(
            'SELECT * FROM improvement_experiment_arms '
            'WHERE experiment_id=? AND brain_id=? AND ordinal=?',
            (exp_id, brain_id, comparison['ordinal']),
        ).fetchone()
        if arm is None:
            raise IM.ConflictError('experiment_arm_changed')
        envelope = json.loads(arm['envelope_json'])
        if IM._hash(envelope) != comparison['arm_hash']:
            raise IM.ConflictError('experiment_arm_changed')
        proof = {
            'definition': json.loads(stored['definition_json']),
            'comparison': dict(comparison),
            'arm': json.loads(arm['envelope_json']),
        }
        return stored, proof

    def _current_view_evidence(self, owner, exp_id, comparison_id, expected_generation):
        from improvement_experiment_lineage import current_fences
        from improvement_experiment_qualification import require_tuning_families

        brain_id = _brain(owner)
        with self._reader() as db:
            stored, proof = self._comparison_proof(db, owner, exp_id, comparison_id)
            if stored['generation'] != expected_generation:
                raise IM.ConflictError('experiment_state_stale')
            binding = self.views._metadata(db, brain_id, comparison_id)
            if binding is None:
                raise PermissionError('comparison_views_unavailable')
        final_comparison = proof['comparison']['kind'] == 'final'
        loaded = self.views.load_current(owner, comparison_id, 'baseline')
        with self._reader() as db:
            if final_comparison:
                self.view_admission.qualification.preview(
                    db, owner, comparison_id, expected_generation=expected_generation
                )
            # Loading took time; the experiment, its proof and the binding must not have moved.
            latest, latest_proof = self._comparison_proof(db, owner, exp_id, comparison_id)
            steady = (
                latest['generation'] == expected_generation
                and latest_proof == proof
                and self.views._metadata(db, brain_id, comparison_id) == binding
            )
            if not steady:
                raise IM.ConflictError('comparison_view_authority_changed')
            require_tuning_families(db, brain_id, proof['definition']['case_set_id'])
            current_fences(db, brain_id, proof)
        return {
            'view_binding': binding,
            'evidence_scope': 'current_view_sources_and_semantics',
            'current_generation': expected_generation,
            'checked_at': time.time(),
            'observational_unknowns': list(loaded.observational_unknowns),
        }

    def _write_control(self, owner, exp_id, operation, checked, arguments):
        key = checked['event_key']
        plans = self.plans
        if operation == 'create':
            return plans.create(owner, arguments, event_key=key)
        plan_step = {'bind': plans.bind_arm, 'freeze': plans.freeze, 'select': plans.select}
        if operation in plan_step:
            return plan_step[operation](owner, exp_id, event_key=key, **arguments)
        if operation in VIEW_CONTROLS:
            with self._reader() as db:
                self._comparison_proof(db, owner, exp_id, checked['comparison_id'])
            if operation == 'view-evidence':
                return self._current_view_evidence(owner, exp_id, **arguments)
            return self.views.freeze_comparison(owner, event_key=key, **arguments)
        # A report: its comparison has to belong to this experiment.
        brain_id = _brain(owner)
        with self._reader() as db:
            self.records._row(db, brain_id, exp_id)
            listed = db.execute(
                COMPARISON_OF_EXPERIMENT_SQL.format(columns='1'),
                (checked['comparison_id'], brain_id, exp_id),
            ).fetchone()
            if listed is None:
                raise PermissionError('experiment_comparison_unavailable')
        from improvement_comparison_results import ComparisonResults

        return ComparisonResults(plans).create(owner, event_key=key, **arguments)

    async def control(self, principal, experiment_id, operation, value):
        from improvement_experiment_requests import validate

        checked = validate(value, operation)
        if operation not in PLAN_CONTROLS:
            raise ValueError('invalid_experiment_control')
        if operation == 'create' and checked['experiment_id'] != experiment_id:
            raise ValueError('invalid_experiment_identity')
        key = checked['event_key']
        arguments = _call_arguments(checked)
        choice = checked['choice'] if operation == 'select' else None

        async def run():
            acknowledgment = await _settled_call(
                self._write_control, principal, experiment_id, operation, checked, arguments
            )
            if choice != 'keep_base':
                return acknowledgment
            # Keeping the base ends the experiment, so the stop settles right away.
            settled = await self._drive_stop(principal, experiment_id)
            return {'acknowledgment': acknowledgment, 'current': settled}

        kind = 'select_candidate' if choice == 'candidate' else operation
        return await self._run_owned(principal, experiment_id, key, kind, checked, run)

    # ----- resume and recovery -----

    def _check_frozen_arms(self, db, owner, brain_id, exp_id, stored, prepared):
        for arm in db.execute(ARM_ORDINALS_SQL, (brain_id, exp_id)):
            self.plans._frozen_arm(db, owner, stored, prepared, arm['ordinal'])

    def _resume_blocked(self, owner, exp_id, expected_generation, key):
        """Explicit preflight for source or runtime blockers the owner can see; never a regrant."""
        from improvement_cases import _digest
        from improvement_claude import ClaudeTrialAdapter
        from improvement_experiment_protocol import definition

        brain_id = _brain(owner)
        # The owner event pins what the owner meant, not a fingerprint sent by the browser.
        request = {'experiment_id': exp_id, 'expected_generation': expected_generation}
        with self._reader() as db:
            earlier = self.assets._replay(db, brain_id, key, 'experiment_owner_resume', request)
            if earlier is not None:
                return earlier
            stored = self._validated_row(db, brain_id, exp_id)
            if stored['phase'] != 'blocked' or stored['generation'] != expected_generation:
                raise IM.ConflictError('experiment_state_stale')
            blocker = json.loads(stored['blocker_json'])
            if blocker['code'] not in RESUMABLE_BLOCKERS:
                raise PermissionError('experiment_blocker_resume_unavailable')
            frozen = definition(json.loads(stored['definition_json']))
            plan_input = {field: frozen[field] for field in RESUME_DEFINITION_FIELDS}
            plan_input['expected_context_generation'] = frozen['context_generation']
            plan_input['repeat_policy'] = frozen['repeat_policy']['kind']
            prepared = self.plans._prepare(db, owner, plan_input)
            self._check_frozen_arms(db, owner, brain_id, exp_id, stored, prepared)
            authority = dict(stored)
        engine = prepared[1]
        self.plans.host._snapshot_observe(owner, engine)

        def still_current(db, _joined):
            # Asked by the native authority while it runs: nothing the resume relied on may move.
            for _ in range(2):
                latest = self._validated_row(db, brain_id, exp_id)
                if dict(latest) != authority:
                    raise IM.ConflictError('experiment_resume_authority_changed')
                if self.plans._prepare(db, owner, plan_input) != prepared:
                    raise IM.ConflictError('experiment_resume_authority_changed')
                self._check_frozen_arms(db, owner, brain_id, exp_id, latest, prepared)
                self.plans.host._snapshot_observe(owner, engine)
            return 'allow'

        scope = {
            'version': 1,
            'kind': 'experiment_owner_resume',
            'brain_id': brain_id,
            'event_key_hash': IM._hash(key),
            'request_hash': IM._hash(request),
            'authority_hash': IM._hash(authority),
        }
        adapter = ClaudeTrialAdapter(engine['engine_config'])
        adapter.bind_native_authority(
            self.assets, owner, scope_hash=IM._hash(scope), current=still_current
        )
        probe = adapter.verify()
        if not (type(probe) is dict and probe.get('supported') is True):
            raise PermissionError('experiment_runtime_unavailable')
        _digest(probe.get('capability_hash'))
        observed = {
            'code': blocker['code'],
            'status': 'available',
            'capability_hash': probe['capability_hash'],
            'binding_hash': frozen['binding_hash'],
            'engine_config_hash': frozen['engine_config_hash'],
        }
        self.plans.host._snapshot_observe(owner, engine)
        # Resuming hands over no worker or capacity. The real dispatch repeats the full source,
        # arm and native checks after this metadata change.
        with self._writer() as db:
            earlier = self.assets._replay(db, brain_id, key, 'experiment_owner_resume', request)
            if earlier is not None:
                return earlier
            resumed = self.records._resume_in(
                db,
                owner,
                exp_id,
                observed_fingerprint=IM._hash(observed),
                expected_generation=expected_generation,
                event_key='experiment-resume-' + IM._hash([brain_id, key]),
            )
            self.assets._event(db, owner, key, 'experiment_owner_resume', request, resumed)
        return resumed

    async def resume(self, principal, experiment_id, *, expected_generation, event_key):
        _generation(expected_generation)
        resume_args = (principal, experiment_id, expected_generation, event_key)

        def run():
            return _settled_call(self._resume_blocked, *resume_args)

        request = {'expected_generation': expected_generation}
        return await self._run_owned(principal, experiment_id, event_key, 'resume', request, run)

    def _acknowledge_recovery(self, owner, exp_id, key):
        brain_id = _brain(owner)
        request = {'experiment_id': exp_id}
        with self._writer() as db:
            earlier = self.assets._replay(db, brain_id, key, 'experiment_recover', request)
            if earlier is not None:
                return earlier
            visible = self.records._public(self.records._row(db, brain_id, exp_id))
            self.assets._event(db, owner, key, 'experiment_recover', request, visible)
            return visible

    async def recover(self, principal, experiment_id, *, event_key):
        async def run():
            acknowledgment = await _settled_call(
                self._acknowledge_recovery, principal, experiment_id, event_key
            )
            await _settled_call(self._recover_linked_work, principal, experiment_id)
            settled = await self._drive_stop(principal, experiment_id)
            return {'acknowledgment': acknowledgment, 'current': settled}

        return await self._run_owned(principal, experiment_id, event_key, 'recover', {}, run)

    def _recover_linked_work(self, owner, exp_id):
        """Settle and clean only the trials and roles linked to this experiment; the owner's
        broad recovery is a separate action."""
        from improvement_operation_recovery import OperationRecovery

        brain_id = _brain(owner)
        with self._writer() as db:
            self._validated_row(db, brain_id, exp_id)
            links, _, operations, _ = self._snapshot(db, brain_id, exp_id)
            trial_ids = [link['trial_id'] for link in links]
            outcome = self.trials._recover_in(db, owner, trial_ids=trial_ids)
        for trial_id in trial_ids:
            self.trials.cleanup_terminal(owner, trial_id)
        recover_role = OperationRecovery(self.execution).recover
        for operation in operations:
            recover_role(owner, operation['id'])
        return outcome

    async def _shut_down(self, running):
        # Native cancellation must come before the whole-workflow joins; closing the roles also
        # owns their slow admission, result and publication threads.
        results = await asyncio.gather(
            self.proposals.close(),
            self.semantic.close(),
            self.composer.close(),
            return_exceptions=True,
        )
        await _settle_all(running)
        failures = [item for item in results if isinstance(item, BaseException)]
        if failures:
            raise failures[0]

    async def close(self):
        self._pin_loop()
        self._closed = True
        if self._closing is None:
            running = tuple(task for _, _, task in self._operations.values())
            shutdown = asyncio.create_task(self._shut_down(running))
            shutdown.add_done_callback(_observe_outcome)
            self._closing = shutdown
        return await self._await_owned(self._closing)
