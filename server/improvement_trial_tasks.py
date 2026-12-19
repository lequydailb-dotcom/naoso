"""Owns the trial work an owner explicitly asked for, inside this process.

Nothing here polls, resumes on its own or retries a model call. The owner service checks
host context and capability before calling `start`. Once a reservation is committed this
class keeps it alive even if the HTTP caller goes away, and the app lifespan must await
`close` before it shuts down the sources and stores underneath."""

from __future__ import annotations

import asyncio
from contextlib import suppress

import improvement_cases as IC
import improvement_store as IM
from improvement_sandbox import WorkspaceCleanupError
from improvement_trial_runner import _drain, _settled_call
from improvement_trials import TERMINAL

# Between reserve and evaluation a trial can advance at most three times, so four reads
# are enough for a stop to catch up with a moving generation.
_SETTLE_ATTEMPTS = 4


def _valid_selection(trial_ids) -> bool:
    from improvement_execution_limits import MAX_TRIALS

    if type(trial_ids) is not list or len(trial_ids) > MAX_TRIALS:
        return False
    for value in trial_ids:
        if type(value) is not str or not IC._ID.fullmatch(value):
            return False
    return len(set(trial_ids)) == len(trial_ids)


def _read_outcome(task: asyncio.Future) -> None:
    """Read a finished task's outcome so asyncio never logs it as unretrieved; the durable
    trial history is where failures are kept."""
    if task.cancelled():
        return
    task.exception()


class TrialTasks:
    def __init__(self, trials, runner) -> None:
        runs = callable(getattr(runner, 'run', None))
        if getattr(runner, 'trials', None) is not trials or not runs:
            raise ValueError('trial_runner_store_mismatch')
        self.trials = trials
        self.runner = runner
        self._owner_loop = None
        # Short operations (start, cancel, drain) and the reservation each one holds.
        self._operations: set = set()
        self._reservation_of: dict = {}
        # Long-running native workers: (brain, trial_id) -> (principal, task).
        self._tasks: dict = {}
        self._dispatched: set = set()
        self._lease_tokens: dict = {}
        self._cleanup_failed: bool = False
        self._closed: bool = False
        self._close_task = None

    def _check_loop(self) -> None:
        running = asyncio.get_running_loop()
        if self._owner_loop is None:
            self._owner_loop = running
        elif running is not self._owner_loop:
            raise RuntimeError('trial_tasks_loop_changed')

    def _enter(self, principal, *, while_closing: bool = False) -> str:
        """Common entry checks: same event loop, a valid principal, and (unless allowed)
        not shutting down. Returns the principal's brain."""
        self._check_loop()
        owner_brain = IM._brain(principal)
        if self._closed and not while_closing:
            raise RuntimeError('trial_tasks_closed')
        return owner_brain

    def _key(self, principal, trial_id) -> tuple:
        return (IM._brain(principal), trial_id)

    def _note_unclean(self) -> None:
        self._cleanup_failed = True

    # Also used by the role workflow for its own tasks.
    _consume = staticmethod(_read_outcome)

    async def _join(self, future: asyncio.Future):
        outcome, interrupted = await _drain(asyncio.gather(future, return_exceptions=True))
        if interrupted is not None:
            raise interrupted
        value = outcome[0]
        if isinstance(value, BaseException):
            raise value
        return value

    async def _track(self, work, *, reservation=None):
        operation = asyncio.create_task(work)
        self._operations.add(operation)
        if reservation:
            self._reservation_of[operation] = reservation

        def forget(done):
            self._operations.discard(done)
            self._reservation_of.pop(done, None)
            self._consume(done)

        operation.add_done_callback(forget)
        return await self._join(operation)

    def _reject_unclaimed(self, principal, trial_id, generation, reason):
        return _settled_call(
            self.trials.reject_unclaimed,
            principal,
            trial_id,
            expected_generation=generation,
            reason=reason,
        )

    async def start(self, principal, request: dict, *, event_key: str) -> dict:
        """Reserve and dispatch one trial. A committed request stays owned here even when
        the HTTP response that asked for it is cancelled."""
        owner_brain = self._enter(principal)
        frozen = IC._frozen(request)
        reservation = (owner_brain, IM._hash(frozen))
        work = self._admit(principal, owner_brain, frozen, event_key)
        return await self._track(work, reservation=reservation)

    async def _admit(self, principal, owner_brain, request, event_key):
        reserved = await _settled_call(self.trials.reserve, principal, request, event_key=event_key)
        trial_id = reserved['trial_id']
        # An idempotent replay can hand back the original generation, so read it fresh.
        try:
            fresh = await asyncio.to_thread(self.trials.get, principal, trial_id)
        except (asyncio.CancelledError, Exception):
            await self._refund_after_failed_read(principal, trial_id, reserved['generation'])
            raise
        if not self._closed:
            key = (owner_brain, trial_id)
            if fresh['status'] == 'reserved' and key not in self._dispatched:
                self._dispatch(key, principal, fresh)
            return fresh
        # Shutdown began while reserving: refund rather than dispatch.
        try:
            return await self._settle(principal, trial_id, shutdown=True)
        except Exception:
            self._note_unclean()
            raise

    async def _refund_after_failed_read(self, principal, trial_id, generation):
        try:
            # A conflict means a replay or another host owns that generation.
            with suppress(IM.ConflictError):
                await self._reject_unclaimed(principal, trial_id, generation, 'runner_failed')
        except Exception:
            self._note_unclean()
            raise

    def _dispatch(self, key, principal, fresh):
        self._dispatched.add(key)
        worker = asyncio.create_task(self._execute(principal, fresh))
        self._tasks[key] = (principal, worker)

        def release(done):
            current = self._tasks.get(key)
            if current is not None and current[1] is done:
                del self._tasks[key]
                self._lease_tokens.pop(key, None)
            self._consume(done)

        worker.add_done_callback(release)

    async def _execute(self, principal, reserved):
        trial_id = reserved['trial_id']
        key = self._key(principal, trial_id)

        def remember_lease(claimed):
            self._lease_tokens[key] = claimed['lease_token']

        try:
            return await self.runner.run(principal, trial_id, on_claimed=remember_lease)
        except (asyncio.CancelledError, Exception) as failure:
            # Whatever failed, the reservation may not stay open and refundable. Only a
            # lease this process acquired may close a claimed trial.
            if isinstance(failure, WorkspaceCleanupError):
                self._note_unclean()
            await self._close_failed_run(principal, trial_id, key, reserved['generation'])
            raise

    async def _close_failed_run(self, principal, trial_id, key, generation):
        lease = self._lease_tokens.get(key)
        closing = (
            self._abort_leased(principal, trial_id, lease)
            if key in self._lease_tokens
            else self._reject_unclaimed(principal, trial_id, generation, 'runner_failed')
        )
        try:
            await closing
        except (PermissionError, IM.ConflictError):
            # Refused writes only matter when we really held the lease.
            if key in self._lease_tokens:
                self._note_unclean()
        except Exception:
            self._note_unclean()
            raise

    async def _abort_leased(self, principal, trial_id, lease):
        current = await asyncio.to_thread(self.trials.get, principal, trial_id)
        if current['status'] in TERMINAL:
            return
        await _settled_call(
            self.trials.abort,
            principal,
            trial_id,
            expected_generation=current['generation'],
            lease_token=lease,
            reason='runner_failed',
        )

    async def cancel(
        self, principal, identifier: str, *, expected_generation: int, event_key: str
    ) -> dict:
        """Commit the cancellation first, then stop the local worker for that trial."""
        self._enter(principal)

        async def commit_then_stop():
            cancelled = await _settled_call(
                self.trials.cancel,
                principal,
                identifier,
                expected_generation=expected_generation,
                event_key=event_key,
            )
            await self._cancel_local(principal, identifier)
            return cancelled

        return await self._track(commit_then_stop())

    async def _cancel_local(self, principal, trial_id):
        entry = self._tasks.get(self._key(principal, trial_id))
        if entry is None:
            return
        worker = entry[1]
        if not (worker.done() or worker.cancelling()):
            worker.cancel()
        await _drain(asyncio.gather(worker, return_exceptions=True))

    async def drain_owned(self, principal, trial_ids: list) -> None:
        """Wait for matching reservations, then stop the local workers whatever the
        database says.

        The experiment service commits its stop fence and joins its own admission and
        handoff work before calling this. Nothing here cancels another host's worker,
        frees database capacity or claims the workspace was cleaned. Still works while
        this supervisor is closing."""
        owner_brain = self._enter(principal, while_closing=True)
        if not _valid_selection(trial_ids):
            raise ValueError('invalid_trial_drain_selection')
        selection = tuple(trial_ids)

        async def drain_selection():
            # Read every trial first: one foreign id must fail the whole call before
            # any local worker is touched.
            hashes = set()
            for trial_id in selection:
                stored = await asyncio.to_thread(self.trials.get, principal, trial_id)
                hashes.add((owner_brain, IM._hash(stored['request'])))
            waiting = [
                operation
                for operation in self._operations
                if self._reservation_of.get(operation) in hashes
            ]
            if waiting:
                await _drain(asyncio.gather(*waiting, return_exceptions=True))
            for trial_id in selection:
                await self._cancel_local(principal, trial_id)

        return await self._track(drain_selection())

    async def _settle(self, principal, trial_id, *, shutdown):
        """Move a trial to a terminal state; with `shutdown` also stop its local worker."""
        try:
            for _attempt in range(_SETTLE_ATTEMPTS):
                current = await asyncio.to_thread(self.trials.get, principal, trial_id)
                if current['status'] in TERMINAL:
                    return current
                lease = self._lease_tokens.get(self._key(principal, trial_id))
                if lease is None:
                    with suppress(IM.ConflictError):
                        return await self._reject_unclaimed(
                            principal, trial_id, current['generation'], 'cancelled'
                        )
                    # Another host holds the lease, or our runner is still claiming it
                    # and will close that claim itself.
                    return current
                with suppress(IM.ConflictError):
                    # On a conflict the generation moved: loop to read again, never guess.
                    return await _settled_call(
                        self.trials.abort,
                        principal,
                        trial_id,
                        expected_generation=current['generation'],
                        lease_token=lease,
                        reason='cancelled',
                    )
            raise RuntimeError('trial_shutdown_cas_unsettled')
        finally:
            # Owned processes must end even when storage is down; the runner then tries
            # its own lease-bound abort.
            if shutdown:
                await self._cancel_local(principal, trial_id)

    async def close(self) -> None:
        self._check_loop()
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._shutdown())
            self._close_task.add_done_callback(self._consume)
        return await self._join(self._close_task)

    async def _shutdown(self):
        # `_closed` is already set, so no new operation can register. A start that is
        # mid-flight sees the flag after reserving and refunds instead of dispatching.
        in_flight = tuple(self._operations)
        if in_flight:
            await _drain(asyncio.gather(*in_flight, return_exceptions=True))
        stops = [
            self._settle(principal, key[1], shutdown=True)
            for key, (principal, _worker) in tuple(self._tasks.items())
        ]
        results, _ = await _drain(asyncio.gather(*stops, return_exceptions=True))
        failed = any(isinstance(value, BaseException) for value in results)
        if self._cleanup_failed or failed:
            raise RuntimeError('trial_shutdown_incomplete')
