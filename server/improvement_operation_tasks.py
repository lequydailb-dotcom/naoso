"""Explicit role admission plus the runner that actually carries it out, owned apart from HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import functools

import improvement_store as IM
from improvement_operation_execution import OperationExecution
from improvement_operation_runner import OperationRunner
from improvement_operation_schema import TERMINAL
from improvement_operation_workspace import OperationWorkspaceCleanupError
from improvement_trial_runner import _drain, _settled_call

# A first attempt that ended this way is retried once, automatically.
_RETRY_STATUSES = ('not_run', 'interrupted')
_RETRY_FAILURES = ('capacity_unavailable', 'native_transient_error')
# A retry refused for one of these reasons answers with the operation as it now stands.
_RETRY_REFUSALS = (PermissionError, IM.ConflictError, ValueError)
_RETRY_EVENT_PREFIX = 'operation-auto-retry:'
# Another actor already settled the operation.
_SETTLED_ELSEWHERE = (IM.ConflictError, PermissionError)


def _fail_if(condition, error):
    if condition:
        raise error


def _require_event_key(event_key):
    _fail_if(not _valid_event_key(event_key), ValueError('invalid_event_key'))


def _on_own_loop(method):
    """Public coroutine methods first pin the object to the running loop."""

    @functools.wraps(method)
    async def bound(self, *args, **kwargs):
        self._bind()
        return await method(self, *args, **kwargs)

    return bound


def _valid_event_key(event_key) -> bool:
    return type(event_key) is str and 8 <= len(event_key) <= 160


def _real_failure(outcome) -> bool:
    """An exception other than the cancellation the caller asked for."""
    return isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError)


async def _settle(task):
    """(outcome, cancellation): the task's result or exception, and a cancellation of the caller
    that arrived while waiting (None when there was none)."""
    outcomes, interrupted = await _drain(asyncio.gather(task, return_exceptions=True))
    return outcomes[0], interrupted


class OperationTasks:
    def __init__(self, execution: OperationExecution, runner: OperationRunner) -> None:
        concrete = (
            type(execution) is OperationExecution
            and type(runner) is OperationRunner
            and runner.execution is execution
        )
        _fail_if(not concrete, TypeError('concrete_operation_tasks_required'))
        self.execution = execution
        self.runner = runner
        self._loop = None
        self._closing = None
        # (brain, event key) -> (payload hash, task, operation id, owner)
        self._operations = {}
        # (brain, operation id) -> (owner, runner task)
        self._tasks = {}
        # (brain, operation id) -> lease token of the attempt now claimed
        self._leases = {}
        # (brain, operation id, attempt) already handed to a runner
        self._started = set()
        self._closed = False
        self._cleanup_failed = False

    def _bind(self) -> None:
        """Pin this object to the first event loop that uses it."""
        running = asyncio.get_running_loop()
        self._loop = running if self._loop is None else self._loop
        _fail_if(self._loop is not running, RuntimeError('operation_tasks_loop_changed'))

    @staticmethod
    def _consume(finished_task):
        """Read a finished task's exception so asyncio never reports it as unretrieved."""
        if not finished_task.cancelled():
            finished_task.exception()

    @staticmethod
    async def _join(awaited):
        outcome, interrupted = await _settle(awaited)
        if interrupted is not None:
            raise interrupted
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _forget_when_done(self, table, slot, job, *, lease_too=False):
        """Drop table[slot] once `job` ends, unless a newer task replaced it."""

        def finished(ended):
            if table.get(slot, (None, None))[1] is ended:
                table.pop(slot)
                if lease_too:
                    self._leases.pop(slot, None)
            self._consume(ended)

        job.add_done_callback(finished)

    @contextlib.contextmanager
    def _failure_breaks_cleanup(self):
        """Any exception escaping the block marks cleanup as failed, then keeps going up."""
        try:
            yield
        except BaseException:
            self._cleanup_failed = True
            raise

    async def _reject(self, owner, op_id, generation, reason):
        return await _settled_call(
            self.execution.reject_unclaimed,
            owner,
            op_id,
            expected_generation=generation,
            reason=reason,
        )

    async def _abort(self, owner, op_id, generation, slot, reason):
        await _settled_call(
            self.execution.abort,
            owner,
            op_id,
            expected_generation=generation,
            lease_token=self._leases[slot],
            reason=reason,
        )

    # ----- start and shared single flight per event key -----

    @_on_own_loop
    async def start(self, owner, op_id, *, expected_generation, event_key):
        IM._brain(owner)
        _fail_if(self._closed or self._cleanup_failed, RuntimeError('operation_tasks_closed'))
        import improvement_experiment_protocol as protocol
        import improvement_experiments as experiments

        protocol._id(op_id)
        experiments._generation(expected_generation)
        _require_event_key(event_key)

        def begin():
            return self._reserve_and_start(owner, op_id, expected_generation, event_key)

        payload = ['start', op_id, expected_generation]
        return await self._operation(owner, event_key, op_id, payload, begin)

    async def _operation(self, owner, event_key, op_id, payload, factory):
        """Run `factory()` once per (brain, event key); a repeat with the same payload joins it."""
        slot = (IM._brain(owner), event_key)
        digest = IM._hash(payload)
        running = self._operations.get(slot)
        if running is not None:
            _fail_if(running[0] != digest, IM.ConflictError('operation_start_identity_conflict'))
            return await self._join(running[1])
        job = asyncio.create_task(factory())
        self._operations[slot] = (digest, job, op_id, owner)
        self._forget_when_done(self._operations, slot, job)
        return await self._join(job)

    async def _undo_reservation(self, owner, op_id, reservation):
        """The reservation was made but could not be read back: withdraw it."""
        with self._failure_breaks_cleanup(), contextlib.suppress(IM.ConflictError):
            await self._reject(owner, op_id, reservation['generation'], 'runner_failed')

    @contextlib.asynccontextmanager
    async def _withdrawn_on_failure(self, owner, op_id, reservation):
        """If the block fails, withdraw the reservation just made, then let the failure go on."""
        try:
            yield
        except BaseException:
            await self._undo_reservation(owner, op_id, reservation)
            raise

    async def _reserve_and_start(self, owner, op_id, generation, event_key):
        reservation = await _settled_call(
            self.execution.reserve,
            owner,
            op_id,
            expected_generation=generation,
            event_key=event_key,
        )
        async with self._withdrawn_on_failure(owner, op_id, reservation):
            now_row = await asyncio.to_thread(self.execution.get, owner, op_id)
        slot = (now_row['brain_id'], op_id)
        waiting = now_row['status'] == 'reserved'
        if self._closed:
            if waiting:
                return await self._reject(owner, op_id, now_row['generation'], 'cancelled')
            return now_row
        attempt_slot = (*slot, now_row['attempt'])
        if waiting and attempt_slot not in self._started and slot not in self._tasks:
            self._started.add(attempt_slot)
            runner_task = asyncio.create_task(self._run(owner, reservation))
            self._tasks[slot] = (owner, runner_task)
            self._forget_when_done(self._tasks, slot, runner_task, lease_too=True)
        return now_row

    # ----- the runner -----

    def _should_retry(self, run_result) -> bool:
        history = run_result['attempts']
        return (
            not self._closed
            and run_result['attempt'] == 1
            and run_result['status'] in _RETRY_STATUSES
            and bool(history)
            and history[-1]['failure_reason'] in _RETRY_FAILURES
        )

    async def _close_attempt(self, owner, slot, now_row, reservation, reason):
        """Abort the attempt we hold a lease on, otherwise reject the unclaimed reservation."""
        operation_id = reservation['operation_id']
        if slot not in self._leases:
            await self._reject(owner, operation_id, reservation['generation'], reason)
            return
        await self._abort(owner, operation_id, now_row['generation'], slot, reason)

    async def _settle_failed_run(self, owner, slot, reservation):
        """After a runner failure, leave the operation terminal: abort a claimed attempt, reject
        an unclaimed one."""
        operation_id = reservation['operation_id']
        with self._failure_breaks_cleanup():
            try:
                now_row = await asyncio.to_thread(self.execution.get, owner, operation_id)
                if now_row['status'] not in TERMINAL:
                    await self._close_attempt(owner, slot, now_row, reservation, 'runner_failed')
            except _SETTLED_ELSEWHERE:
                # Someone else settled it; that is only a problem if we held its lease.
                self._cleanup_failed = self._cleanup_failed or slot in self._leases

    async def _run(self, owner, reservation):
        slot = (IM._brain(owner), reservation['operation_id'])

        def claimed(claim_row):
            self._leases[slot] = claim_row['lease_token']

        try:
            while True:
                current_id = reservation['operation_id']
                run_result = await self.runner.run(owner, current_id, on_claimed=claimed)
                if not self._should_retry(run_result):
                    return run_result
                # The first runner has already closed its worker, result and cleanup lifetime.
                # Keep the real retry reservation alive even through repeated cancellation.
                self._leases.pop(slot, None)
                retry = asyncio.create_task(
                    asyncio.to_thread(
                        self.execution.retry,
                        owner,
                        current_id,
                        expected_generation=run_result['generation'],
                        event_key=_RETRY_EVENT_PREFIX + current_id,
                    )
                )
                renewal, interrupted = await _settle(retry)
                renewed = isinstance(renewal, dict)
                if renewed:
                    reservation = renewal
                    self._started.add((*slot, renewal['attempt']))
                if interrupted is not None:
                    if renewed:
                        await self._reject(
                            owner,
                            reservation['operation_id'],
                            reservation['generation'],
                            'cancelled',
                        )
                    raise interrupted
                if isinstance(renewal, _RETRY_REFUSALS):
                    return await self.runner._response(owner, reservation['operation_id'])
                if isinstance(renewal, BaseException):
                    raise renewal
        except BaseException as failure:
            if isinstance(failure, OperationWorkspaceCleanupError):
                self._cleanup_failed = True
            await self._settle_failed_run(owner, slot, reservation)
            raise

    # ----- join, cancel, close -----

    @_on_own_loop
    async def join(self, owner, op_id):
        owned = self._tasks.get((IM._brain(owner), op_id))
        if owned is None:
            return await self.runner._response(owner, op_id)
        return await self._join(owned[1])

    async def _cancel_owned(self, owner, op_id):
        owned = self._tasks.get((IM._brain(owner), op_id))
        if owned is None:
            return
        owned[1].cancel()
        outcome, interrupted = await _settle(owned[1])
        if _real_failure(outcome):
            raise outcome
        if interrupted is not None:
            raise interrupted

    @_on_own_loop
    async def cancel(self, owner, op_id, *, expected_generation, event_key):
        IM._brain(owner)
        _fail_if(self._closed, RuntimeError('operation_tasks_closed'))
        _require_event_key(event_key)

        async def cancel_now():
            cancelled_row = await _settled_call(
                self.execution.cancel,
                owner,
                op_id,
                expected_generation=expected_generation,
                event_key=event_key,
            )
            await self._cancel_owned(owner, op_id)
            return cancelled_row

        payload = ['cancel', op_id, expected_generation]
        return await self._operation(owner, event_key, op_id, payload, cancel_now)

    def _begin_close(self):
        self._closed = True
        self._closing = asyncio.create_task(self._close())
        return self._closing

    @_on_own_loop
    async def close(self) -> bool:
        closing = self._closing or self._begin_close()
        return await self._join(closing)

    async def _reject_failed_preflight(self, brain, op_id, owner):
        """A start that failed may still have reserved an attempt; withdraw it unless a runner
        owns it. Failing only before the reservation is normal, but a failure after it must not
        be passed off as quiet."""
        with contextlib.suppress(BaseException), self._failure_breaks_cleanup():
            now_row = await asyncio.to_thread(self.execution.get, owner, op_id)
            open_attempt = now_row['attempt'] and now_row['status'] not in TERMINAL
            if open_attempt and (brain, op_id) not in self._tasks:
                await self._reject(owner, op_id, now_row['generation'], 'runner_failed')

    async def _stop_owned(self, slot, owner):
        """Close one runner's operation as cancelled before its task is cancelled."""
        operation_id = slot[1]
        now_row = await asyncio.to_thread(self.execution.get, owner, operation_id)
        if now_row['status'] in TERMINAL:
            return
        if slot in self._leases:
            await self._abort(owner, operation_id, now_row['generation'], slot, 'cancelled')
            return
        with contextlib.suppress(IM.ConflictError):
            await self._reject(owner, operation_id, now_row['generation'], 'cancelled')

    async def _close(self) -> bool:
        started_ops = list(self._operations.items())
        if started_ops:
            outcomes = await asyncio.gather(
                *(entry[1] for _key, entry in started_ops), return_exceptions=True
            )
            for ((brain, _event_key), entry), outcome in zip(started_ops, outcomes):
                if isinstance(outcome, BaseException):
                    _digest, _task, op_id, owner = entry
                    await self._reject_failed_preflight(brain, op_id, owner)
        owned = list(self._tasks.items())
        try:
            for slot, (owner, _task) in owned:
                await self._stop_owned(slot, owner)
        finally:
            runner_tasks = [task for _key, (_principal, task) in owned]
            for runner_task in runner_tasks:
                runner_task.cancel()
            outcomes = await asyncio.gather(*runner_tasks, return_exceptions=True)
            if any(_real_failure(outcome) for outcome in outcomes):
                self._cleanup_failed = True
        _fail_if(self._cleanup_failed, OperationWorkspaceCleanupError())
        return True
