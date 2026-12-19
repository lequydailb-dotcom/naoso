"""Runs one real role attempt of an improvement operation, from claim to cleanup.

The runner owns the attempt end to end: it claims the lease, drives the worker and the heartbeat,
records evidence and usage, writes the result, and always releases the execution slot and wipes
the plaintext workspace, whatever happens on the way (failure, timeout or cancellation).
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import aclosing

import improvement_store as IM
from improvement_experiment_protocol import _digest
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_evidence import OperationEvidence
from improvement_operation_execution import OperationExecution
from improvement_operation_results import OperationResults
from improvement_operation_retry import native_transient
from improvement_operation_schema import TERMINAL
from improvement_operation_workspace import OperationWorkspaceCleanupError
from improvement_telemetry import NativeUsageRecorder
from improvement_trial_runner import (
    _NativeRunnerEvidence,
    _RunFailure,
    _drain,
    _runner_body,
    _settled_call,
    _synchronous,
)

HEARTBEAT_SECONDS = 20
LEASE_SECONDS = 60


def _failure_reason(error: BaseException, phase: str) -> str:
    """The abort reason for whatever ended the attempt early."""
    if isinstance(error, asyncio.CancelledError):
        return 'cancelled'
    if isinstance(error, TimeoutError):
        return 'timeout'
    if isinstance(error, _RunFailure):
        return error.reason
    return phase


def _is_engine_event(packet: dict) -> bool:
    return packet['type'] == 'engine_event'


def _usable_verification(verified) -> bool:
    return (
        type(verified) is dict
        and verified.get('supported') is True
        and verified.get('account_ready') is not False
        and verified.get('domain') != 'qualification'
    )


class OperationRunner:
    def __init__(
        self,
        execution,
        *,
        adapter_factory=ClaudeOperationAdapter,
        recorder_factory=NativeUsageRecorder,
    ):
        factories = (adapter_factory, recorder_factory)
        if type(execution) is not OperationExecution or not all(map(_synchronous, factories)):
            raise TypeError('concrete_operation_runner_dependencies_required')
        self.execution = execution
        self.adapter_factory = adapter_factory
        self.recorder_factory = recorder_factory
        self.evidence = OperationEvidence(execution)
        self.results = OperationResults(execution)

    async def _response(self, principal, identifier):
        """The operation row plus its stored result once it is terminal (None when unreadable)."""
        row = await asyncio.to_thread(self.execution.get, principal, identifier)
        result = None
        if row['status'] in TERMINAL and row['attempt']:
            try:
                result = await asyncio.to_thread(
                    self.results.read, principal, identifier, row['attempt']
                )
            except PermissionError:
                pass
        return {**row, 'result': result}

    async def _claim(self, principal, identifier, initial):
        """The claimed row, or None when authority moved before the claim landed."""
        execution = self.execution
        generation = initial['generation']
        pending = asyncio.create_task(
            asyncio.to_thread(
                execution.claim,
                principal,
                identifier,
                expected_generation=generation,
                lease_seconds=LEASE_SECONDS,
            )
        )
        values, cancelled = await _drain(asyncio.gather(pending, return_exceptions=True))
        outcome = values[0]
        if cancelled is not None:
            # Hand the operation back before honouring the cancellation.
            if isinstance(outcome, dict):
                await _settled_call(
                    execution.abort,
                    principal,
                    identifier,
                    expected_generation=outcome['generation'],
                    lease_token=outcome['lease_token'],
                    reason='cancelled',
                )
            else:
                await _settled_call(
                    execution.reject_unclaimed,
                    principal,
                    identifier,
                    expected_generation=generation,
                    reason='cancelled',
                )
            raise cancelled
        if not isinstance(outcome, BaseException):
            return outcome
        if not isinstance(outcome, (PermissionError, IM.ConflictError)):
            raise outcome
        try:
            await _settled_call(
                execution.reject_unclaimed,
                principal,
                identifier,
                expected_generation=generation,
                reason='authority_changed',
            )
        except IM.ConflictError:
            pass  # someone else's lease never becomes this runner's to clean up
        return None

    async def run(self, principal, identifier, *, on_claimed=None):
        if on_claimed is not None and not _synchronous(on_claimed):
            raise ValueError('synchronous_operation_claim_observer_required')
        initial = await asyncio.to_thread(self.execution.get, principal, identifier)
        if initial['status'] != 'reserved':
            return await self._response(principal, identifier)
        claimed = await self._claim(principal, identifier, initial)
        if claimed is None:
            return await self._response(principal, identifier)
        attempt = _ClaimedAttempt(self, principal, identifier, claimed)
        try:
            return await attempt.run(on_claimed)
        finally:
            await attempt.release_workspace()


class _ClaimedAttempt:
    """Everything one claimed attempt shares between its worker, heartbeat and cleanup."""

    def __init__(self, runner: OperationRunner, principal, identifier, claimed):
        self.runner = runner
        self.execution = runner.execution
        self.principal = principal
        self.identifier = identifier
        self.claimed = claimed
        self.token = claimed['lease_token']
        self.current = claimed  # the latest row this attempt has seen
        self.lock = asyncio.Lock()
        self.phase = 'runner_failed'  # the abort reason if an unexpected error happens now
        self.recorder = None
        self.evaluation = None
        self.native_evidence = None
        self.pin = None  # the engine configuration the operation is pinned to
        self.lifetime = None  # the execution slot, once acquired
        self.receipt = None  # the prepared workspace, once prepared

    def _lease(self) -> dict:
        return {'expected_generation': self.current['generation'], 'lease_token': self.token}

    async def _abort(self, reason: str, generation) -> None:
        await _settled_call(
            self.execution.abort,
            self.principal,
            self.identifier,
            expected_generation=generation,
            lease_token=self.token,
            reason=reason,
        )

    # -------------------------------------------------------- the whole attempt

    async def run(self, on_claimed):
        if on_claimed is not None:
            try:
                on_claimed(self.claimed)
            except BaseException:
                await self._abort('runner_failed', self.current['generation'])
                raise
        worker = asyncio.create_task(self._process())
        pulse = asyncio.create_task(self._heartbeat())
        error = await self._supervise(worker, pulse)
        if error is not None:
            reason = _failure_reason(error, self.phase)
            _, cancelled = await _drain(asyncio.create_task(self._close(reason)))
            if cancelled is not None:
                error = cancelled
            if isinstance(error, asyncio.CancelledError):
                raise error
        return await self.runner._response(self.principal, self.identifier)

    async def _supervise(self, worker, pulse):
        """Wait for the worker under the deadline; the error that ended it early, or None."""
        error = None
        try:
            remaining = max(0.0, self.current['deadline_at'] - time.time())
            async with asyncio.timeout(remaining):
                done, _ = await asyncio.wait((worker, pulse), return_when=asyncio.FIRST_COMPLETED)
                if pulse in done and not worker.done():
                    # The heartbeat saw the operation go terminal elsewhere.
                    await pulse
                    raise _RunFailure('cancelled')
                await worker
        except BaseException as failure:
            error = failure
        finally:
            worker.cancel()
            pulse.cancel()
            _, cancelled = await _drain(asyncio.gather(worker, pulse, return_exceptions=True))
            if cancelled is not None:
                error = cancelled
        return error

    async def _close(self, reason: str) -> None:
        try:
            async with self.lock:
                latest = await asyncio.to_thread(
                    self.execution.get, self.principal, self.identifier
                )
                try:
                    await self._abort(reason, latest['generation'])
                except IM.ConflictError:
                    pass
                if self.native_evidence is not None:
                    await self.native_evidence.flush_late_locked()
                if self.recorder is not None:
                    try:
                        await _settled_call(self.recorder.finish, 'unknown')
                    except Exception:
                        pass  # the marked SQL call keeps failed or missing usage visible
        finally:
            if self.evaluation is not None:
                await asyncio.gather(self.evaluation, return_exceptions=True)

    async def _cleanup_owned(self) -> None:
        if self.lifetime is None:
            return
        workspace = self.execution.workspace
        try:
            await _settled_call(
                workspace.cleanup_owned,
                self.identifier,
                self.claimed['attempt'],
                self.receipt,
                self.lifetime,
            )
        except Exception:
            raise OperationWorkspaceCleanupError() from None
        finally:
            await _settled_call(workspace.release_execution, self.lifetime)

    async def release_workspace(self) -> None:
        """Wipe the workspace and free the slot, even through repeated cancellation."""
        cleanup = asyncio.create_task(self._cleanup_owned())
        values, cancelled = await _drain(asyncio.gather(cleanup, return_exceptions=True))
        if isinstance(values[0], BaseException):
            raise values[0]
        if cancelled is not None:
            raise cancelled

    # -------------------------------------------------------- shared steps

    async def _authority(self):
        try:
            return await asyncio.to_thread(self.execution.guard, self.principal, self.identifier)
        except Exception as error:
            raise _RunFailure('authority_changed') from error

    async def _before_start(self):
        """Called by the adapter right before the engine starts: mark it and open usage telemetry."""
        async with self.lock:
            await self._authority()
            if self.recorder is not None:
                raise _RunFailure('worker_failed')
            self.current = await _settled_call(
                self.execution.start_engine, self.principal, self.identifier, **self._lease()
            )
            current = self.current
            metadata = {
                'experiment_id': current['experiment_id'],
                'operation_id': self.identifier,
                'attempt': current['attempt'],
                'execution_id': 'improvement_operation:' + self.identifier,
                'role': current['role'],
                'purpose': current['purpose'],
                'learning_origin': 'compose',
            }
            try:
                self.recorder = await _settled_call(
                    self.runner.recorder_factory,
                    self.execution.ledger,
                    current['attempts'][-1]['call_id'],
                    metadata,
                    brain_id=current['brain_id'],
                    provider=self.pin['provider'],
                    model=self.pin['model'],
                )
                hooks = (getattr(self.recorder, name, None) for name in ('observe', 'finish'))
                if not all(_synchronous(hook) for hook in hooks):
                    raise ValueError('operation_usage_recorder_unavailable')
            except Exception as error:
                raise _RunFailure('telemetry_failed') from error

    async def _observe(self, packet):
        body = _runner_body(packet)
        if body['type'] != 'engine_event':
            return
        if self.recorder is None:
            raise _RunFailure('worker_failed')
        await _settled_call(self.recorder.observe, body['event'], sequence=packet['sequence'])

    async def _heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            async with self.lock:
                latest = await asyncio.to_thread(
                    self.execution.get, self.principal, self.identifier
                )
                if latest['status'] in TERMINAL:
                    return latest
                await self._authority()
                await _settled_call(
                    self.execution.heartbeat,
                    self.principal,
                    self.identifier,
                    **self._lease(),
                    lease_seconds=LEASE_SECONDS,
                )

    def _native_current(self, connection, joined):
        """Native authority check, run inside the adapter's transaction: 'allow' or ConflictError."""
        execution = self.execution
        generation = self.current['generation']
        row, attempt = execution._leased(
            connection, self.principal, self.identifier, generation, self.token, time.time()
        )
        if row['attempt'] != self.claimed['attempt'] or row['request_hash'] != IM._hash(
            self.claimed['request']
        ):
            raise IM.ConflictError('operation_native_owner_changed')
        prepared = execution._current(connection, self.principal, row)
        execution.host._snapshot_observe(self.principal, prepared[1])
        if self.receipt is not None:
            stored = attempt['workspace_json']
            if not stored or json.loads(stored) != self.receipt:
                raise IM.ConflictError('operation_native_workspace_changed')
            execution.workspace.validate(self.receipt)
        if execution._current(connection, self.principal, row) != prepared:
            raise IM.ConflictError('operation_native_authority_changed')
        execution.host._snapshot_observe(self.principal, prepared[1])
        execution._leased(
            connection, self.principal, self.identifier, generation, self.token, time.time()
        )
        return 'allow'

    # -------------------------------------------------------- the worker

    def _acquire(self):
        self.lifetime = self.execution.workspace.acquire_execution(
            self.current['brain_id'], self.identifier, self.current['attempt']
        )
        if self.lifetime is None:
            raise _RunFailure('capacity_unavailable')

    async def _verified_adapter(self):
        """The engine adapter and its verification, refusing configurations that cannot run here."""
        self.phase = 'unsupported_configuration'
        adapter = self.runner.adapter_factory(
            self.pin, workspace=self.execution.workspace, before_engine_start=self._before_start
        )
        if type(adapter) is ClaudeOperationAdapter:
            scope = IM._hash(
                {
                    'version': 1,
                    'kind': 'operation',
                    'brain_id': self.current['brain_id'],
                    'subject_id': self.identifier,
                    'attempt': self.claimed['attempt'],
                    'request_hash': IM._hash(self.claimed['request']),
                    'engine_config_hash': IM._hash(self.pin),
                }
            )
            adapter.bind_native_authority(
                self.execution.assets,
                self.principal,
                scope_hash=scope,
                current=self._native_current,
                lock=self.lock,
            )
            verified = await adapter.verify_async()
        else:
            verified = await _settled_call(adapter.verify)
        if not _usable_verification(verified):
            raise _RunFailure('unsupported_configuration')
        _digest(verified.get('capability_hash'))
        self.phase = 'runner_failed'
        return adapter, verified

    async def _prepare_workspace(self):
        execution = self.execution
        manifest = await _settled_call(
            execution.materialize, self.principal, self.identifier, **self._lease()
        )
        self.receipt = await _settled_call(
            execution.workspace.prepare, self.identifier, self.current['attempt'], manifest
        )
        async with self.lock:
            self.current = await _settled_call(
                execution.prepared,
                self.principal,
                self.identifier,
                **self._lease(),
                receipt=self.receipt,
            )
        return manifest

    async def _stream(self, adapter, request) -> tuple:
        """Feed every packet of the engine run into evidence; (terminal event, transient error seen)."""
        terminal, transient = None, False
        evidence = self.native_evidence
        options = {} if evidence is None else {'on_closing_observations': evidence.closing}
        async with aclosing(adapter.execute(request, self.receipt, **options)) as packets:
            async for packet in packets:
                if evidence is not None:
                    await evidence.accept(packet)
                    continue
                async with self.lock:
                    try:
                        await _settled_call(
                            self.runner.evidence.append,
                            self.principal,
                            self.identifier,
                            packet,
                            **self._lease(),
                        )
                    except BaseException:
                        await self._observe(packet)
                        raise
                    await self._observe(packet)
                    if _is_engine_event(packet) and native_transient(packet['event']):
                        transient = True
                    if _is_engine_event(packet) and packet['event'].get('type') == 'terminal':
                        terminal = packet['event']
        if evidence is not None:
            if evidence.failed:
                raise _RunFailure('evidence_failed')
            terminal, transient = evidence.terminal, evidence.transient
        return terminal, transient

    async def _process(self):
        await _settled_call(self._acquire)
        prepared = await self._authority()
        self.pin = prepared[1]['engine_config']
        adapter, verified = await self._verified_adapter()
        manifest = await self._prepare_workspace()
        current = self.current
        request = {
            'version': 1,
            **{key: current[key] for key in ('operation_id', 'attempt', 'role', 'purpose')},
            'deadline_at': current['deadline_at'],
            'engine_config_hash': manifest['engine_config_hash'],
            'capability_hash': verified['capability_hash'],
        }
        self.phase = 'worker_failed'
        if manifest['version'] == 2:
            self.native_evidence = _NativeRunnerEvidence(
                append=self.runner.evidence.append,
                get=self.execution.get,
                principal=self.principal,
                identifier=self.identifier,
                attempt=self.claimed['attempt'],
                token=self.token,
                lock=self.lock,
                authority=self._authority,
                observe=self._observe,
                transient_check=native_transient,
            )
        terminal, transient = await self._stream(adapter, request)
        if transient:
            raise _RunFailure('native_transient_error')
        if self.recorder is None or terminal is None:
            raise _RunFailure('worker_failed')
        self.phase = 'telemetry_failed'
        outcome = 'completed' if terminal.get('is_error') is False else 'failed'
        await _settled_call(self.recorder.finish, outcome)
        self.phase = 'evidence_failed'
        await self._authority()
        self.evaluation = asyncio.create_task(
            asyncio.to_thread(
                self.runner.results.finish,
                self.principal,
                self.identifier,
                **self._lease(),
                capability_hash=verified['capability_hash'],
            )
        )
        self.current = await asyncio.shield(self.evaluation)
