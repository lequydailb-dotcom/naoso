"""Runs one trial attempt that this host owns.

The attempt is claimed with a lease, renewed by a heartbeat, and every durable step (start,
evidence, evaluation, abort) is written under the same lock. A query is never retried: a failure
closes the attempt with a reason instead.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Mapping
from contextlib import aclosing, closing

import improvement_cases as IC
import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_telemetry import NativeUsageRecorder
from improvement_trial_results import _guard
from improvement_trials import TERMINAL
from improvement_sandbox import WorkspaceCleanupError

HEARTBEAT_SECONDS = 20
LEASE_SECONDS = 60

_ENVELOPE_VERSION = 2
_RECORDER_METHODS = ('observe', 'finish')


class _RunFailure(Exception):
    """A run stopped for a known reason; `reason` becomes the abort reason of the attempt."""

    def __init__(self, reason):
        self.reason = reason


def _synchronous(callback):
    """True for a plain callable, False for anything async (or a callable whose __call__ is async)."""
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return False
    return not inspect.iscoroutinefunction(getattr(callback, '__call__', None))


async def _drain(future):
    """Wait for `future` to finish even while our own caller keeps being cancelled.

    Returns (its result, the last cancellation we swallowed or None). Only a cancellation of the
    future itself is raised straight away."""
    swallowed = None
    while True:
        try:
            outcome = await asyncio.shield(future)
        except asyncio.CancelledError as cancel:
            if future.cancelled():
                raise
            swallowed = cancel
        else:
            return outcome, swallowed


async def _held(task):
    """Run one task to its end under _drain. Returns (value or raised exception, cancellation)."""
    outcomes, swallowed = await _drain(asyncio.gather(task, return_exceptions=True))
    return outcomes[0], swallowed


async def _settled_call(callback, *args, **kwargs):
    """Call `callback` in a worker thread and never walk away from it.

    A SQLite or telemetry transition already running in a thread must settle before we leave,
    even when the caller is cancelled; the cancellation is re-raised afterwards."""
    outcome, swallowed = await _held(
        asyncio.create_task(asyncio.to_thread(callback, *args, **kwargs))
    )
    if swallowed is not None:
        raise swallowed
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def _runner_body(packet):
    """The body to interpret from a versioned envelope; the evidence store always gets the envelope."""
    versioned = type(packet) is dict and type(packet.get('version')) is int
    if versioned and packet['version'] == _ENVELOPE_VERSION:
        return packet['body']
    return packet


def _is_envelope(snapshot) -> bool:
    if type(snapshot) is not dict:
        return False
    version = snapshot.get('version')
    if type(version) is not int or version != _ENVELOPE_VERSION:
        return False
    return type(snapshot.get('body')) is dict and type(snapshot.get('sequence')) is int


def _worse(kept, new):
    """Which error to report: the first one, unless a cancellation comes along later."""
    if kept is None or isinstance(new, asyncio.CancelledError):
        return new
    return kept


class _NativeRunnerEvidence:
    """Evidence still waiting to be stored for one writer. It records; it never grants execution."""

    def __init__(
        self,
        *,
        append,
        get,
        principal,
        identifier,
        attempt,
        token,
        lock,
        authority,
        observe,
        transient_check=None,
    ):
        self._append = append
        self._read_row = get
        self._principal = principal
        self._identifier = identifier
        self._attempt = attempt
        self._token = token
        self._lock = lock
        self._authority = authority
        self._observe = observe
        self._is_transient = transient_check
        # digest -> {'packet': frozen envelope, 'stored': bool}
        self._waiting = {}
        self._consumed = set()
        self.failed = False
        self.terminal = None
        self.transient = False

    def _track(self, packet):
        frozen = IC._frozen(packet)
        if not _is_envelope(frozen):
            raise _RunFailure('evidence_failed')
        digest = IM._hash(frozen)
        slot = self._waiting.setdefault(digest, {'packet': frozen, 'stored': False})
        return digest, slot

    def _forget_if_done(self, digest, slot):
        if slot['stored'] and digest in self._consumed:
            self._waiting.pop(digest, None)

    async def _feed_observer(self, digest, packet):
        if digest in self._consumed:
            return
        # The observer may consume or mutate what it gets, so it receives its own frozen copy:
        # a failed envelope still waiting for late storage stays intact.
        outcome, swallowed = await _held(asyncio.create_task(self._observe(IC._frozen(packet))))
        if not isinstance(outcome, BaseException):
            # Only the digest is kept once consumed, never a parsed result or raw text.
            self._consumed.add(digest)
            body = _runner_body(packet)
            if body.get('type') == 'engine_event':
                event = body['event']
                if event.get('type') == 'terminal':
                    self.terminal = IC._frozen(event)
                if self._is_transient is not None and self._is_transient(event):
                    self.transient = True
        if swallowed is not None:
            raise swallowed
        if isinstance(outcome, BaseException):
            raise outcome

    async def _store_then_observe(self, digest, slot, *, active=True):
        """Caller holds the lock. Store the packet against the live attempt, then observe it."""
        problem = None
        try:
            if not active:
                raise _RunFailure('evidence_failed')
            row = await _settled_call(self._read_row, self._principal, self._identifier)
            if row['attempt'] != self._attempt or row['status'] not in ('prepared', 'running'):
                raise _RunFailure('evidence_failed')
            await _settled_call(
                self._append,
                self._principal,
                self._identifier,
                slot['packet'],
                expected_generation=row['generation'],
                lease_token=self._token,
                attempt=self._attempt,
            )
            slot['stored'] = True
        except BaseException as exc:
            self.failed = True
            problem = exc
        try:
            await self._feed_observer(digest, slot['packet'])
        except BaseException as exc:
            self.failed = True
            problem = _worse(problem, exc)
        self._forget_if_done(digest, slot)
        if problem is None:
            return
        if isinstance(problem, (asyncio.CancelledError, _RunFailure)):
            raise problem
        raise _RunFailure('evidence_failed') from problem

    async def accept(self, packet):
        digest, slot = self._track(packet)
        async with self._lock:
            await self._store_then_observe(digest, slot)

    async def _close_batch(self, packets):
        problem = None
        live = True
        async with self._lock:
            try:
                await self._authority()
            except BaseException as exc:
                self.failed = True
                problem = exc
                live = False
            for packet in packets:
                try:
                    digest, slot = self._track(packet)
                    await self._store_then_observe(digest, slot, active=live)
                except BaseException as exc:
                    self.failed = True
                    problem = _worse(problem, exc)
        if problem is not None:
            raise problem

    async def closing(self, packets):
        # The adapter may be closing precisely because its caller is being cancelled, so the
        # whole batch is owned here, not just its first thread.
        outcome, swallowed = await _held(asyncio.create_task(self._close_batch(tuple(packets))))
        if swallowed is not None:
            self.failed = True
            raise swallowed
        if isinstance(outcome, BaseException):
            raise outcome

    async def flush_late_locked(self):
        """After an abort, with the generation lock already held: store what is left, in order."""
        in_order = sorted(self._waiting.items(), key=lambda pair: pair[1]['packet']['sequence'])
        for digest, slot in in_order:
            try:
                if not slot['stored']:
                    await _settled_call(
                        self._append,
                        self._principal,
                        self._identifier,
                        slot['packet'],
                        lease_token=self._token,
                        attempt=self._attempt,
                        late=True,
                    )
                    slot['stored'] = True
            except Exception:
                # A missing anchor or a foreign writer must never turn into an allow.
                self.failed = True
            try:
                await self._feed_observer(digest, slot['packet'])
            except Exception:
                self.failed = True
            self._forget_if_done(digest, slot)


def _recorder_usable(recorder) -> bool:
    for name in _RECORDER_METHODS:
        method = getattr(recorder, name, None)
        if not callable(method) or inspect.iscoroutinefunction(method):
            return False
    return True


class _ClaimedAttempt:
    """Everything one claimed attempt carries while it runs: the trial row as last seen, the
    usage recorder, the current failure phase and the evidence buffer."""

    def __init__(self, runner, principal, trial_id, claimed):
        self.runner = runner
        self.principal = principal
        self.trial_id = trial_id
        self.claimed = claimed
        self.request = IC._frozen(claimed['request'])
        self.token = claimed['lease_token']
        self.lock = asyncio.Lock()
        self.row = claimed
        self.recorder = None
        self.phase = 'runner_failed'
        self.evaluation = None
        self.native_evidence = None
        self.workspace_receipt = None
        self.manifest = None
        self.query_binding = None

    @property
    def trials(self):
        return self.runner.trials

    @property
    def session(self):
        """The qualification session driving this run, or None for a product trial."""
        return self.runner._qualification

    def _lease(self):
        return {'expected_generation': self.row['generation'], 'lease_token': self.token}

    # Authority -------------------------------------------------------------

    def live_guard(self):
        if self.session is not None:
            self.session._require_preflight()
        return self.runner.live_guard(self.principal, IC._frozen(self.request))

    async def authority(self):
        try:
            await asyncio.to_thread(_guard, self.live_guard, self.request)
        except Exception as exc:
            raise _RunFailure('authority_changed') from exc

    def _still_current(self, connection):
        self.trials._current(
            connection,
            self.row['brain_id'],
            self.request,
            trial_id=self.trial_id,
            principal=self.principal,
        )
        _guard(self.live_guard, self.request)

    def _leased_row(self, connection):
        return self.trials._leased(
            connection,
            self.principal,
            self.trial_id,
            self.row['generation'],
            self.token,
            time.time(),
        )

    def native_current(self, connection, joined):
        """Checked by the native adapter inside its own transaction before it lets anything run."""
        row, attempt_row = self._leased_row(connection)
        same_owner = row['attempt'] == self.claimed['attempt']
        if not same_owner or row['request_hash'] != IM._hash(self.request):
            raise IM.ConflictError('trial_native_owner_changed')
        self._still_current(connection)
        if self.workspace_receipt is not None:
            saved = attempt_row['workspace_json']
            if not saved or json.loads(saved) != self.workspace_receipt:
                raise IM.ConflictError('trial_native_workspace_changed')
            self.trials.workspace.validate(self.workspace_receipt)
        self._still_current(connection)
        self._leased_row(connection)
        return 'allow'

    async def closing_authority(self):
        def verify():
            with closing(self.trials.store._conn()) as connection:
                self.native_current(connection, None)

        await _settled_call(verify)

    # Callbacks handed to the adapter ------------------------------------------

    async def before_start(self):
        async with self.lock:
            await self.authority()
            if self.recorder is not None:
                raise _RunFailure('worker_failed')
            self.row = await _settled_call(
                self.trials.start_engine, self.principal, self.trial_id, **self._lease()
            )
            request = self.request
            execution = {
                'experiment_id': request['pins']['experiment_id'],
                'trial_id': self.trial_id,
                'case_id': request['case_id'],
                'variant': request['variant'],
                'repeat': request['repeat'],
                'attempt': self.row['attempt'],
                'execution_id': f'improvement_trial:{self.trial_id}',
                'role': 'solver',
                'purpose': 'improve_probe',
                'learning_origin': self.manifest['learning_origin'],
            }
            try:
                made = await _settled_call(
                    self.runner.recorder_factory,
                    self.trials.ledger,
                    self.row['attempts'][-1]['call_id'],
                    execution,
                    brain_id=self.row['brain_id'],
                    provider=request['engine_config']['provider'],
                    model=request['engine_config']['model'],
                )
                if not _recorder_usable(made):
                    if inspect.iscoroutine(made):
                        made.close()
                    raise ValueError('trial_usage_recorder_unavailable')
                self.recorder = made
                if self.session is not None:
                    self.session._query_context(self.query_binding)['recorder'] = made
            except Exception as exc:
                raise _RunFailure('telemetry_failed') from exc
            # The adapter only lets its worker go on once this returns.

    async def observe(self, packet):
        body = _runner_body(packet)
        if body.get('type') != 'engine_event':
            return
        if self.recorder is None:
            raise _RunFailure('worker_failed')
        try:
            await _settled_call(self.recorder.observe, body['event'], sequence=packet['sequence'])
        except Exception as exc:
            raise _RunFailure('telemetry_failed') from exc

    async def heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            async with self.lock:
                latest = await asyncio.to_thread(self.trials.get, self.principal, self.trial_id)
                if latest['status'] in TERMINAL:
                    return latest
                await self.authority()
                try:
                    await _settled_call(
                        self.trials.heartbeat,
                        self.principal,
                        self.trial_id,
                        lease_seconds=LEASE_SECONDS,
                        **self._lease(),
                    )
                except Exception as exc:
                    raise _RunFailure('authority_changed') from exc

    # The work itself -----------------------------------------------------------

    def _reserve_capacity(self, lifetime):
        lifetime[0] = self.trials.workspace.acquire_execution(
            self.row['brain_id'], self.trial_id, self.row['attempt']
        )
        if lifetime[0] is None:
            raise _RunFailure('capacity_unavailable')

    def _native_scope(self):
        return IM._hash(
            {
                'version': 1,
                'kind': 'trial',
                'brain_id': self.row['brain_id'],
                'subject_id': self.trial_id,
                'attempt': self.claimed['attempt'],
                'request_hash': IM._hash(self.request),
                'engine_config_hash': self.request['pins']['engine_config_hash'],
            }
        )

    async def _checked_adapter(self):
        """(adapter, verify answer). A qualification run gets its adapter later, from the session."""
        config = self.request['engine_config']
        if self.session is not None:
            self.session._require_preflight()
            if config != self.session._pin:
                raise _RunFailure('unsupported_configuration')
            return None, None
        adapter = self.runner.adapter_factory(
            config,
            workspace_root=self.trials.workspace.root,
            before_engine_start=self.before_start,
        )
        if type(adapter) is ClaudeTrialAdapter:
            adapter.bind_native_authority(
                self.trials.assets,
                self.principal,
                scope_hash=self._native_scope(),
                current=self.native_current,
                lock=self.lock,
            )
            answer = await adapter.verify_async()
        else:
            answer = await _settled_call(adapter.verify)
        usable = (
            isinstance(answer, dict)
            and answer.get('supported') is True
            and answer.get('account_ready') is not False
            and answer.get('domain') != 'qualification'
        )
        if not usable:
            raise _RunFailure('unsupported_configuration')
        IC._digest(answer.get('capability_hash'))
        return adapter, answer

    async def _prepare(self, adapter):
        """Materialize the manifest, build the workspace and mark the attempt prepared."""
        baseline = await asyncio.to_thread(
            self.runner.context_loader, self.principal, IC._frozen(self.request)
        )
        async with self.lock:
            await self.authority()
            self.manifest = await _settled_call(
                self.trials.materialize,
                self.principal,
                self.trial_id,
                baseline_context=baseline,
                **self._lease(),
            )
            await self.authority()
        # Building the workspace on disk does not move the SQL generation, so the heartbeat may keep
        # renewing meanwhile; the execution lifetime and the settled call still keep it contained.
        workspace = await _settled_call(
            self.trials.workspace.prepare, self.trial_id, self.row['attempt'], self.manifest
        )
        async with self.lock:
            await self.authority()
            self.row = await _settled_call(
                self.trials.prepared,
                self.principal,
                self.trial_id,
                receipt=workspace,
                **self._lease(),
            )
            self.workspace_receipt = IC._frozen(workspace)
            if self.session is not None:
                self.query_binding = await _settled_call(
                    self.session._query_binding,
                    self.trials,
                    self.principal,
                    self.trial_id,
                    **self._lease(),
                )
                from improvement_native_parent import NativeParentBoundary

                adapter = NativeParentBoundary.for_qualification_query(
                    self.session, self.query_binding
                )
        return workspace, adapter

    def _native_request(self, verified):
        if self.query_binding is not None:
            capability = self.query_binding.authority_hash
        else:
            capability = verified['capability_hash']
        return {
            'version': 1,
            'trial_id': self.trial_id,
            'attempt': self.row['attempt'],
            'deadline_at': self.request['deadline_at'],
            'engine_config_hash': self.request['pins']['engine_config_hash'],
            'capability_hash': capability,
        }

    async def _store_packet(self, packet):
        """Older manifests: append each packet ourselves. Returns the terminal event, if this is it."""
        async with self.lock:
            try:
                await _settled_call(
                    self.trials.append_observation,
                    self.principal,
                    self.trial_id,
                    packet,
                    **self._lease(),
                )
            except asyncio.CancelledError:
                # The append thread has settled; real usage is still recorded before closing.
                await self.observe(packet)
                raise
            except Exception as exc:
                # Real usage must be recorded even when the raw evidence store is lost.
                await self.observe(packet)
                raise _RunFailure('evidence_failed') from exc
            await self.observe(packet)
            if packet.get('type') == 'engine_event' and packet['event'].get('type') == 'terminal':
                return packet['event']
        return None

    async def _execute(self, adapter, workspace, native_request):
        if self.manifest['version'] in (4, 5):
            self.native_evidence = _NativeRunnerEvidence(
                append=self.trials.append_observation,
                get=self.trials.get,
                principal=self.principal,
                identifier=self.trial_id,
                attempt=self.claimed['attempt'],
                token=self.token,
                lock=self.lock,
                authority=self.closing_authority,
                observe=self.observe,
            )
        evidence = self.native_evidence
        if self.session is None:
            extra = {} if evidence is None else {'on_closing_observations': evidence.closing}
            stream = adapter.execute(native_request, workspace, **extra)
        else:
            stream = adapter.execute_qualification(
                self.query_binding,
                owner=self.trials,
                principal=self.principal,
                identifier=self.trial_id,
                before_engine_start=self.before_start,
                on_closing_observations=evidence.closing,
                **self._lease(),
            )
        terminal = None
        async with aclosing(stream) as packets:
            async for packet in packets:
                if evidence is not None:
                    await evidence.accept(packet)
                    continue
                found = await self._store_packet(packet)
                if found is not None:
                    terminal = found
        # aclosing has already cleaned up the process group before any product or evaluator call.
        if evidence is not None:
            if evidence.failed:
                raise _RunFailure('evidence_failed')
            terminal = evidence.terminal
        if self.recorder is None or terminal is None:
            raise _RunFailure('worker_failed')
        return terminal

    async def _stage_qualification(self):
        from improvement_qualification_results import QualificationQueryResults

        async with self.lock:
            await self.authority()
            context = self.session._query_context(self.query_binding)
            self.evaluation = asyncio.create_task(
                asyncio.to_thread(
                    QualificationQueryResults(self.session).stage,
                    self.trials,
                    self.principal,
                    self.trial_id,
                    binding=self.query_binding,
                    native_completion=context['completion'],
                    **self._lease(),
                )
            )
            await asyncio.shield(self.evaluation)
            self.row = await _settled_call(self.trials.get, self.principal, self.trial_id)

    async def _evaluate(self, verified):
        async with self.lock:
            await self.authority()
            self.row = await _settled_call(
                self.trials.stage_evaluation, self.principal, self.trial_id, **self._lease()
            )
        await self.authority()
        self.evaluation = asyncio.create_task(
            asyncio.to_thread(
                self.trials.finish,
                self.principal,
                self.trial_id,
                capability_hash=verified['capability_hash'],
                live_guard=self.live_guard,
                checker_registry=self.runner.checker_registry,
                **self._lease(),
            )
        )
        finished = await asyncio.shield(self.evaluation)
        async with self.lock:
            self.row = finished

    async def process(self, lifetime):
        await _settled_call(self._reserve_capacity, lifetime)
        await self.authority()
        self.phase = 'unsupported_configuration'
        adapter, verified = await self._checked_adapter()
        self.phase = 'runner_failed'
        workspace, adapter = await self._prepare(adapter)
        native_request = self._native_request(verified)
        self.phase = 'worker_failed'
        terminal = await self._execute(adapter, workspace, native_request)
        self.phase = 'telemetry_failed'
        await _settled_call(self.recorder.finish, 'failed' if terminal['is_error'] else 'completed')
        if self.session is not None:
            await self._stage_qualification()
            return
        self.phase = 'evaluation_failed'
        await self._evaluate(verified)

    # Ending ---------------------------------------------------------------------

    def _reason_for(self, error):
        if isinstance(error, asyncio.CancelledError):
            return 'cancelled'
        if isinstance(error, TimeoutError):
            return 'timeout'
        if isinstance(error, _RunFailure):
            return error.reason
        return self.phase

    async def _close(self, reason):
        try:
            async with self.lock:
                latest = await asyncio.to_thread(self.trials.get, self.principal, self.trial_id)
                try:
                    await _settled_call(
                        self.trials.abort,
                        self.principal,
                        self.trial_id,
                        expected_generation=latest['generation'],
                        lease_token=self.token,
                        reason=reason,
                    )
                except IM.ConflictError:
                    pass  # The lease now belongs to another attempt of this host; leave it open.
                if self.native_evidence is not None:
                    await self.native_evidence.flush_late_locked()
                latest = await asyncio.to_thread(self.trials.get, self.principal, self.trial_id)
                if self.recorder is not None:
                    status = latest['status']
                    if status not in {'completed', 'failed', 'cancelled'}:
                        status = 'unknown'
                    try:
                        await _settled_call(self.recorder.finish, status)
                    except Exception:
                        pass  # The marked call in the ledger still shows the usage as missing.
        finally:
            # The checker is owned through every closing failure (lock, reads, abort, telemetry):
            # the workspace and brain locks must not be released before it ends.
            if self.evaluation is not None:
                await asyncio.gather(self.evaluation, return_exceptions=True)

    async def drive(self, lifetime):
        worker = asyncio.create_task(self.process(lifetime))
        pulse = asyncio.create_task(self.heartbeat())
        error = None
        try:
            budget = max(0.0, self.request['deadline_at'] - time.time())
            async with asyncio.timeout(budget):
                done, _ = await asyncio.wait((worker, pulse), return_when=asyncio.FIRST_COMPLETED)
                if pulse in done:
                    seen = await pulse
                    if seen['status'] not in {'completed', 'failed'}:
                        raise _RunFailure('cancelled')
                await worker
        except BaseException as exc:
            error = exc
        finally:
            for task in (worker, pulse):
                if not task.cancelling():
                    task.cancel()
            _, swallowed = await _drain(asyncio.gather(worker, pulse, return_exceptions=True))
            if swallowed is not None:
                error = swallowed
        reason = None
        if error is not None:
            reason = self._reason_for(error)
            _, swallowed = await _drain(asyncio.create_task(self._close(reason)))
            if swallowed is not None:
                error = swallowed
            if isinstance(error, asyncio.CancelledError):
                raise error
        if self.session is not None:
            if error is not None:
                raise _RunFailure(reason) from error
            return self.evaluation.result()
        return await self.runner._response(self.principal, self.trial_id)


class TrialRunner:
    def __init__(
        self,
        trials,
        *,
        context_loader,
        live_guard,
        adapter_factory=ClaudeTrialAdapter,
        recorder_factory=NativeUsageRecorder,
        checker_registry=None,
    ):
        hooks = (context_loader, live_guard, adapter_factory, recorder_factory)
        if any(not _synchronous(hook) for hook in hooks):
            raise ValueError('trial_host_dependencies_required')
        if checker_registry is not None and not isinstance(checker_registry, Mapping):
            raise ValueError('invalid_checker_registry')
        self.trials = trials
        self.context_loader = context_loader
        self.live_guard = live_guard
        self.adapter_factory = adapter_factory
        self.recorder_factory = recorder_factory
        self.checker_registry = dict(checker_registry or {})
        self._qualification = None

    @classmethod
    def for_qualification(cls, session, admission):
        from improvement_qualification_session import QualificationSession

        if cls is not TrialRunner or type(session) is not QualificationSession:
            raise TypeError('concrete_qualification_session_required')
        session._assert_trial_owner(admission, session.principal)
        session._require_preflight()
        host = admission.host
        runner = cls(
            admission.trials, context_loader=host.context_loader, live_guard=host.live_guard
        )
        runner._qualification = session
        return runner

    async def run_qualification(self, principal, trial_id):
        session = self._qualification
        if session is None or principal is not session.principal:
            raise PermissionError('qualification_runner_required')
        session._require_preflight()
        me = asyncio.current_task()
        registered_here = me not in session._host_operations
        if registered_here:
            session._host_operations[me] = (trial_id, 0)
        try:
            outcome = await self._run(principal, trial_id)
            session._assert_native_current()
            return outcome
        finally:
            if registered_here:
                session._host_operations.pop(me, None)

    async def _cleanup_qualification_attempt(self, key):
        session = self._qualification
        held = session._attempt_resources.get(key)
        if held is None:
            return
        if held['runner'] is not self or held['owner'] is not self.trials:
            raise PermissionError('qualification_resource_owner_foreign')
        me = asyncio.current_task()
        if held['finalizer'] is not me:
            await self._hand_cleanup_to_finalizer(session, key, held, me)
            return
        query = session._queries.get(key)
        boundary = None if query is None else query['boundary']
        # While native close or evidence settlement is still open, the workspace and the
        # kernel-held lifetime are kept exactly as they are.
        if boundary is not None and boundary._owner_state != 'DETACHED':
            raise RuntimeError('qualification_native_owners_unsettled')
        handles = held['lifetime'][0]
        if handles is None:
            await _settled_call(self.trials.cleanup_terminal, session.principal, key[0])
            session._attempt_resources.pop(key, None)
            return
        await self._release_workspace(key, handles)
        if boundary is not None:
            from improvement_qualification_results import _CleanupReceipt

            query['cleanup'] = await _settled_call(
                _CleanupReceipt._from_runner, self, query, handles
            )
        else:
            receipt = None if query is None else query['receipt']
            proven = await _settled_call(self.trials.workspace.cleanup_proven, *key, receipt)
            if not proven:
                raise RuntimeError('qualification_workspace_unsettled')
        if any(not handle.closed for handle in handles):
            raise RuntimeError('qualification_lifetime_unsettled')
        session._attempt_resources.pop(key, None)

    async def _hand_cleanup_to_finalizer(self, session, key, held, me):
        earlier = held['finalizer']
        # The session keeps a registration through preparation and process drain; a caller may
        # reuse its host task once an operation has ended.
        earlier_running = earlier is not None and not earlier.done()
        rival_running = any(
            operation is not me and not operation.done() and scope in (key, (key[0], 0))
            for operation, scope in session._host_operations.items()
        )
        if earlier_running or rival_running:
            raise PermissionError('qualification_attempt_active')
        # A released resource gets exactly one cleanup task. It is reserved before any await, so
        # a rival cannot start a second one in between.
        finalizer = asyncio.create_task(self._cleanup_qualification_attempt(key))
        held['finalizer'] = finalizer
        outcome, swallowed = await _held(finalizer)
        if isinstance(outcome, BaseException):
            raise outcome
        if swallowed is not None:
            raise swallowed

    async def _release_workspace(self, key, handles):
        try:
            await _settled_call(self.trials.workspace.cleanup, *key)
        except Exception:
            raise WorkspaceCleanupError() from None
        finally:
            await _settled_call(self.trials.workspace.release_execution, handles)

    async def _response(self, principal, identifier):
        row = await asyncio.to_thread(self.trials.get, principal, identifier)
        session = self._qualification
        if session is None:
            result = None
            if row['status'] in TERMINAL:
                try:
                    result = await asyncio.to_thread(
                        self.trials.read_result, principal, identifier, row['attempt']
                    )
                except PermissionError:
                    pass  # An interrupted or never-run attempt may have no evaluation result.
            return {**row, 'result': result}
        from improvement_qualification_results import QualificationQueryResults

        key = (identifier, row['attempt'])
        held = session._attempt_resources.get(key)
        if held is not None:
            await held['runner']._cleanup_qualification_attempt(key)
        proof = session._pending_proofs.get(key)
        if proof is not None:
            proof['publisher'] = asyncio.current_task()
            return await _settled_call(
                QualificationQueryResults(session).publish,
                self.trials,
                principal,
                identifier,
                attempt=row['attempt'],
                evidence_hash=proof['stage'].digest,
                cleanup_receipt=proof['cleanup'],
            )
        return await _settled_call(
            QualificationQueryResults.read_stored,
            self.trials.assets,
            principal,
            kind='trial',
            subject_id=identifier,
            attempt=row['attempt'],
            expected_run_hash=session.run_hash,
        )

    async def run(self, principal, trial_id, *, on_claimed=None):
        if self._qualification is not None:
            raise PermissionError('qualification_product_forbidden')
        return await self._run(principal, trial_id, on_claimed=on_claimed)

    async def _claim(self, principal, trial_id, initial):
        """Take the lease on a reserved trial. Returns the claimed row, or None when the trial was
        refused (and closed as unclaimed)."""

        async def refuse(reason):
            try:
                await _settled_call(
                    self.trials.reject_unclaimed,
                    principal,
                    trial_id,
                    expected_generation=initial['generation'],
                    reason=reason,
                )
            except IM.ConflictError:
                pass  # Someone else claimed it concurrently and owns that lease now.

        try:
            outcome, swallowed = await _held(
                asyncio.create_task(
                    asyncio.to_thread(
                        self.trials.claim,
                        principal,
                        trial_id,
                        expected_generation=initial['generation'],
                        lease_seconds=LEASE_SECONDS,
                    )
                )
            )
            if swallowed is not None:
                # No query exists yet, but a claim that did commit still has to be refunded.
                if isinstance(outcome, dict):
                    await _settled_call(
                        self.trials.abort,
                        principal,
                        trial_id,
                        expected_generation=outcome['generation'],
                        lease_token=outcome['lease_token'],
                        reason='cancelled',
                    )
                else:
                    await refuse('cancelled')
                raise swallowed
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        except (PermissionError, IM.ConflictError):
            expired = initial['request']['deadline_at'] <= time.time()
            await refuse('timeout' if expired else 'authority_changed')
            return None

    async def _finalize(self, principal, trial_id, claimed, key, lifetime):
        async def cleanup():
            if self._qualification is not None:
                await self._cleanup_qualification_attempt(key)
            elif lifetime[0] is None:
                await _settled_call(self.trials.cleanup_terminal, principal, trial_id)
            else:
                await self._release_workspace((trial_id, claimed['attempt']), lifetime[0])

        held = None
        if self._qualification is not None:
            held = self._qualification._attempt_resources[key]
            if held['host_task'] is not asyncio.current_task():
                raise RuntimeError('qualification_resource_owner_foreign')
        finalizer = asyncio.create_task(cleanup())
        if held is not None:
            held['finalizer'] = finalizer
        outcome, swallowed = await _held(finalizer)
        if isinstance(outcome, BaseException):
            raise outcome
        if swallowed is not None:
            raise swallowed

    async def _run(self, principal, trial_id, *, on_claimed=None):
        IM._brain(principal)
        if on_claimed is not None and not _synchronous(on_claimed):
            raise ValueError('synchronous_trial_claim_observer_required')
        initial = await asyncio.to_thread(self.trials.get, principal, trial_id)
        if initial['status'] != 'reserved':
            if self._qualification is None and initial['status'] in TERMINAL:
                await _settled_call(self.trials.cleanup_terminal, principal, trial_id)
            return await self._response(principal, trial_id)
        claimed = await self._claim(principal, trial_id, initial)
        if claimed is None:
            return await self._response(principal, trial_id)
        lifetime = [None]
        key = (trial_id, claimed['attempt'])
        session = self._qualification
        if session is not None:
            session._host_operations[asyncio.current_task()] = key
            if key in session._attempt_resources:
                raise PermissionError('qualification_lifetime_already_owned')
            session._attempt_resources[key] = {
                'owner': self.trials,
                'runner': self,
                'lifetime': lifetime,
                'host_task': asyncio.current_task(),
                'finalizer': None,
            }
        outcome = None
        try:
            outcome = await self._run_claimed(principal, trial_id, claimed, on_claimed, lifetime)
        finally:
            await self._finalize(principal, trial_id, claimed, key, lifetime)
        if session is None:
            return outcome
        from improvement_qualification_results import QualificationQueryResults

        query = session._queries.get(key)
        if query is None or query['stage'] is None:
            raise PermissionError('qualification_execution_incomplete')
        receipt = query['cleanup']
        query['publisher'] = asyncio.current_task()
        return await _settled_call(
            QualificationQueryResults(session).publish,
            self.trials,
            principal,
            trial_id,
            attempt=claimed['attempt'],
            evidence_hash=outcome,
            cleanup_receipt=receipt,
        )

    async def _run_claimed(self, principal, trial_id, claimed, on_claimed, lifetime):
        if on_claimed is not None:
            try:
                on_claimed(IC._frozen(claimed))
            except BaseException:
                await _settled_call(
                    self.trials.abort,
                    principal,
                    trial_id,
                    expected_generation=claimed['generation'],
                    lease_token=claimed['lease_token'],
                    reason='runner_failed',
                )
                raise
        attempt = _ClaimedAttempt(self, principal, trial_id, claimed)
        return await attempt.drive(lifetime)
