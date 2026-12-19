"""Recover the roles an owner explicitly selects, while holding the real brain and attempt locks.

For each attempt of one operation: skip it when another process holds its OS lock (`busy`), leave
it alone while its lease or deadline has not run out (`fresh`), stop it as timed out when it has
(`recovered`), and then clean the workspace this process now owns (`cleaned`)."""

import contextlib
import json
import math
import time

import improvement_store
from improvement_experiment_protocol import definition
from improvement_operation_execution import OperationExecution
from improvement_operation_schema import TERMINAL
from improvement_operation_workspace import OperationWorkspaceCleanupError

_ATTEMPT_QUERY = (
    'SELECT * FROM improvement_operation_attempts WHERE operation_id=? AND brain_id=? AND attempt=?'
)

# Which counters each outcome adds to: every settled attempt that is not fresh gets cleaned.
_COUNTED_AS = {
    'busy': ('busy',),
    'fresh': ('fresh',),
    'terminal': ('cleaned',),
    'recovered': ('recovered', 'cleaned'),
}


def _cutoff(now) -> float:
    moment = time.time() if now is None else now
    if type(moment) not in (int, float) or not math.isfinite(moment):
        raise ValueError('invalid_operation_recovery_clock')
    return moment


def _concrete(execution):
    """Only the real OperationExecution may drive recovery, never a stand-in."""
    if type(execution) is OperationExecution:
        return execution
    raise TypeError('concrete_operation_recovery_required')


def _attempt_row(connection, key):
    found = connection.execute(_ATTEMPT_QUERY, key).fetchone()
    if found is None:
        raise improvement_store.ConflictError('operation_attempt_unavailable')
    return found


class OperationRecovery:
    def __init__(self, execution):
        self.execution = _concrete(execution)

    def _timeout_of(self, connection, row) -> float:
        """When the attempt in `row` must have finished, from the experiment's own timeout."""
        experiment = self.execution.plans.records._row(
            connection, row['brain_id'], row['experiment_id']
        )
        spec = definition(json.loads(experiment['definition_json']))
        return self.execution.deadline(connection, row, spec['timeout_seconds'])

    def _settle(self, principal, identifier, number, cutoff):
        """Inside one transaction, decide the attempt's fate: 'terminal' (already over), 'fresh'
        (still within time, or no longer the current attempt) or 'recovered' (stopped now)."""
        run = self.execution
        with run.store._Tx(run.store) as connection:
            row = run._row(connection, principal, identifier)
            key = (identifier, row['brain_id'], number)
            attempt = _attempt_row(connection, key)
            if attempt['status'] in TERMINAL:
                return 'terminal', attempt
            deadline = self._timeout_of(connection, row)
            lease = attempt['lease_until']
            expired = deadline <= cutoff if lease is None else lease <= cutoff
            still_current = row['attempt'] == number and row['status'] not in TERMINAL
            if not (still_current and expired):
                return 'fresh', attempt
            run._stop_in(connection, row, attempt, time.time(), 'timeout')
            stopped = run._row(connection, principal, identifier)
            run.assets._event(
                connection,
                principal,
                f'operation-recover:{identifier}:{number}',
                'operation_recover',
                {'operation_id': identifier, 'attempt': number},
                run._public(connection, stopped),
            )
            return 'recovered', attempt

    def _clean(self, identifier, number, attempt, handles) -> None:
        # The kernel locks outlive both the terminal DB state and all filesystem work; a foreign
        # host that is still alive cannot be cleaned up just because its lease expired.
        cleaned = False
        with contextlib.suppress(Exception):
            stored = attempt['workspace_json']
            receipt = json.loads(stored) if stored else None
            workspace = self.execution.workspace
            workspace.cleanup_owned(identifier, number, receipt, handles)
            cleaned = True
        if not cleaned:
            # Any failure surfaces as this one error, without the underlying detail.
            raise OperationWorkspaceCleanupError()

    def _under_lock(self, principal, identifier, number, cutoff, handles) -> str:
        """Settle one attempt whose OS lock this process holds, always releasing the lock."""
        with contextlib.ExitStack() as held:
            held.callback(self.execution.workspace.release_execution, handles)
            outcome, attempt = self._settle(principal, identifier, number, cutoff)
            if outcome != 'fresh':
                self._clean(identifier, number, attempt, handles)
            return outcome

    def recover(self, principal, identifier, *, now=None):
        cutoff = _cutoff(now)
        overview = self.execution.get(principal, identifier)
        workspace = self.execution.workspace
        tally = dict.fromkeys(('recovered', 'cleaned', 'busy', 'fresh'), 0)
        for listed in overview['attempts']:
            number = listed['attempt']
            handles = workspace.acquire_execution(overview['brain_id'], identifier, number)
            outcome = 'busy'
            if handles is not None:
                outcome = self._under_lock(principal, identifier, number, cutoff, handles)
            for counter in _COUNTED_AS[outcome]:
                tally[counter] += 1
        return tally
