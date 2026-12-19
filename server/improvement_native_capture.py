"""Owns a single isolated worker launch: CREATE is captured here, no guardian is attached.

Nothing in this module consumes the process at run time. The guardian outside must already own the
worker and its job, and keep the image guard in place until the job has really drained. The ACK
transport must be cooperative async I/O; blocking stdin readers and to_thread readers do not work.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import os
import re
import sys
import time

# The invocation entered right now in this process, and owners whose cleanup could not be proven.
# Retained owners stay referenced so their handles are never collected while still unaccounted for.
_ENTERED_OWNER = None
_RETAINED = set()

# Every captured launch carries CREATE_NO_WINDOW | DEBUG_ONLY_THIS_PROCESS | CREATE_SUSPENDED.
_FLAGS = 0x08000006
# CREATE_BREAKAWAY_FROM_JOB would let the child leave the guardian's job, so it is always refused.
_BREAKAWAY = 0x01000000
# _winapi.CreateProcess takes nine positional arguments; the creation flags are the sixth.
_CREATE_ARITY = 9
_FLAGS_AT = 5

# Debug events and continue statuses, with their Win32 meaning.
_EXCEPTION_EVENT = 1
_CREATE_PROCESS_EVENT = 3
_EXIT_PROCESS_EVENT = 5
_LOAD_DLL_EVENT = 6
_DBG_CONTINUE = 0x00010002
_DBG_EXCEPTION_NOT_HANDLED = 0x80010001
_BREAKPOINT_OR_STEP = (0x80000003, 0x80000004)

_POLL_SECONDS = 0.005
_PURPOSES = ('sdk_version', 'sdk_query', 'isolated_preflight')
_NONCE = re.compile('[0-9a-f]{64}')
_MAX_DEADLINE = 60

_CREATE_KEYS = frozenset(
    (
        'version',
        'type',
        'nonce',
        'worker_pid',
        'worker_birth',
        'creator_thread',
        'native_pid',
        'native_birth',
        'native_tid',
        'native_thread_birth',
        'hfile',
        'hprocess',
        'hthread',
        'bootstrap_count',
        'kill_on_exit',
    )
)
_ACK_KEYS = frozenset(('version', 'type', 'nonce', 'worker_birth', 'native_birth', 'decision'))
_ACK_TEXT_FIELDS = ('type', 'nonce', 'decision')
_ACK_NUMBER_FIELDS = ('version', 'worker_birth', 'native_birth')

# Marks a task that ended with an error the caller chose to tolerate.
_NO_RESULT = object()


class NativeCaptureError(OSError):
    """The only error this module raises; argv, environment and callback text never appear in it."""


class NativeCaptureCleanupError(NativeCaptureError):
    def __init__(self, owner):
        super().__init__('native_capture_cleanup_unproven')
        self.owner = owner


def _valid_deadline(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    return 0 < value <= _MAX_DEADLINE


def _check_contract(open_process, purpose, nonce, validate_create, image_ack, deadlines):
    # Refuse a bad setup before the opener could ever run.
    if not inspect.iscoroutinefunction(open_process):
        raise TypeError('native_capture_callable_invalid')
    if not callable(validate_create) or inspect.iscoroutinefunction(validate_create):
        raise TypeError('native_capture_callable_invalid')
    if not inspect.iscoroutinefunction(image_ack):
        raise TypeError('native_capture_ack_callback_invalid')
    if type(purpose) is not str or purpose not in _PURPOSES:
        raise ValueError('native_capture_purpose_invalid')
    if type(nonce) is not str or _NONCE.fullmatch(nonce) is None:
        raise ValueError('native_capture_nonce_invalid')
    if not all(_valid_deadline(value) for value in deadlines):
        raise ValueError('native_capture_deadline_invalid')


def _checked_ack(ack, frame, nonce):
    """Raise unless `ack` is exactly a well-formed answer to `frame`."""
    if type(ack) is not dict or any(type(key) is not str for key in ack):
        raise NativeCaptureError('native_capture_ack_invalid')
    if ack.keys() != _ACK_KEYS:
        raise NativeCaptureError('native_capture_ack_invalid')
    wrong_text = any(type(ack[key]) is not str for key in _ACK_TEXT_FIELDS)
    wrong_number = any(type(ack[key]) is not int for key in _ACK_NUMBER_FIELDS)
    if wrong_text or wrong_number:
        raise NativeCaptureError('native_capture_ack_invalid')
    expected = {
        'version': 1,
        'type': 'native_image_ack',
        'nonce': nonce,
        'worker_birth': frame['worker_birth'],
        'native_birth': frame['native_birth'],
    }
    if any(ack[key] != value for key, value in expected.items()):
        raise NativeCaptureError('native_capture_ack_invalid')
    if ack['decision'] not in ('allow', 'deny'):
        raise NativeCaptureError('native_capture_ack_invalid')
    if ack['decision'] != 'allow':
        raise NativeCaptureError('native_capture_image_denied')


class NativeDebugInvocation:
    """Async owner of exactly one call to the saved SDK anyio.open_process.

    The Process handed back is not wrapped. Keep this context alive across the SDK close: its event
    pump has to stay on the thread that created the child until the EXIT event has been continued.
    validate_create sees the real, worker-private CreateProcess arguments; image_ack only sees
    borrowed numeric handles and the closed nonce and birth fields.
    """

    def __init__(
        self,
        open_process,
        *,
        purpose,
        nonce,
        validate_create,
        image_ack,
        spawn_timeout=5,
        ack_timeout=8,
        drain_timeout=8,
    ):
        _check_contract(
            open_process,
            purpose,
            nonce,
            validate_create,
            image_ack,
            (spawn_timeout, ack_timeout, drain_timeout),
        )
        self._opener = open_process
        self.validate_create = validate_create
        self._image_ack = image_ack
        self.purpose = purpose
        self.nonce = nonce
        self._spawn_timeout = spawn_timeout
        self._ack_timeout = ack_timeout
        self._drain_timeout = drain_timeout
        # Public state read by the SDK adapter and the tests.
        self.process = None
        self.created = False
        self.terminal = False
        # Lifecycle flags.
        self._inside = False
        self._opened = False
        self._finished = False
        self._unpatched = False
        # Filled in by __aenter__.
        self._api = None
        self._winapi = None
        self._real_create = None
        self._creator_thread = None
        self._loop = None
        # Tasks this owner started; every one is settled before handles are released.
        self._spawn_job = None
        self._pump_job = None
        self._ack_task = None
        self._cleanup_job = None
        self._jobs = []
        # Handles: duplicated process/thread, file handles from debug events, and the raw pair that
        # CreateProcess returned (owned here only until it has been handed back to the caller).
        self._dup = {'process': None, 'thread': None}
        self._file_handles = []
        self._raw_pair = None
        self._raw_handed_back = False
        self._debug_handles = []
        # Debug loop state.
        self._waiting_event = None
        self._exit_seen = False
        self._kill_sent = False
        self._image_allowed = False
        self._bootstrap_count = None
        self._rearm_count = None
        self._final_resume_count = None
        self._pump_failure = None
        self._child_pid = None
        self._child_tid = None

    @property
    def resume_counts(self):
        return self._bootstrap_count, self._rearm_count, self._final_resume_count

    @property
    def owned_handle_count(self):
        raw = len(self._raw_pair) if self._raw_pair and not self._raw_handed_back else 0
        duplicated = sum(bool(handle) for handle in self._dup.values())
        return duplicated + len(self._file_handles) + raw

    async def __aenter__(self):
        global _ENTERED_OWNER
        if self._inside or _ENTERED_OWNER is not None:
            raise NativeCaptureError('native_capture_scope_invalid')
        if os.name != 'nt' or not sys.flags.isolated:
            raise NativeCaptureError('native_capture_isolated_windows_required')
        from improvement_native_capture_win32 import backend
        import _winapi

        self._api = backend()
        self._winapi = _winapi
        self._creator_thread = self._api.current_thread()
        self._loop = asyncio.get_running_loop()
        self._spawned = asyncio.Event()
        self._stop = asyncio.Event()
        self._gate = asyncio.Event()
        self._real_create = _winapi.CreateProcess
        self._inside = True
        _ENTERED_OWNER = self
        return self

    # ---------- small helpers ----------

    def _on_creator_thread(self):
        if (
            not self._inside
            or self._api.current_thread() != self._creator_thread
            or asyncio.get_running_loop() is not self._loop
        ):
            raise NativeCaptureError('native_capture_creator_thread_changed')

    def _start(self, coroutine):
        job = asyncio.create_task(coroutine)
        self._jobs.append(job)
        return job

    async def _settle(self, task, timeout):
        finished, _ = await asyncio.wait((task,), timeout=timeout)
        if task not in finished:
            raise NativeCaptureError('native_capture_deadline_exceeded')
        return task.result()

    async def _settle_tolerant(self, task):
        """Settle `task`; an error is swallowed once the task is done, re-raised while it still runs."""
        try:
            return await self._settle(task, self._drain_timeout)
        except (Exception, asyncio.CancelledError):
            if not task.done():
                raise
            return _NO_RESULT

    def _process_handle(self):
        return self._dup['process'] or self._raw_pair[0]

    def _thread_handle(self):
        return self._dup['thread'] or self._raw_pair[1]

    # ---------- the CreateProcess patch ----------

    def _intercept_create(self, *args, **kwargs):
        # Nothing private from the dispatch is kept in metadata or put in an error.
        refused = (
            self._api.current_thread() != self._creator_thread
            or self.created
            or self._stop.is_set()
        )
        if refused or kwargs or len(args) != _CREATE_ARITY:
            raise NativeCaptureError('native_capture_creation_refused')
        flags = args[_FLAGS_AT]
        if type(flags) is not int or flags & _FLAGS != _FLAGS or flags & _BREAKAWAY:
            raise NativeCaptureError('native_capture_creation_refused')
        try:
            approved = self.validate_create(args)
        except BaseException:
            raise NativeCaptureError('native_capture_dispatch_refused') from None
        if approved is not True:
            raise NativeCaptureError('native_capture_dispatch_refused')
        process, thread, self._child_pid, self._child_tid = self._real_create(*args)
        self.created = True
        self._raw_pair = (process, thread)
        self._spawned.set()
        self._dup['process'] = self._api.duplicate(process)
        self._dup['thread'] = self._api.duplicate(thread)
        self._raw_handed_back = True
        return process, thread, self._child_pid, self._child_tid

    def _unpatch(self):
        if self._unpatched:
            return
        if self._winapi.CreateProcess != self._intercept_create:
            raise NativeCaptureError('native_capture_patch_changed')
        self._winapi.CreateProcess = self._real_create
        self._unpatched = True

    async def open_process(self, *args, **kwargs):
        self._on_creator_thread()
        if not self._inside or self._opened or self._finished:
            raise NativeCaptureError('native_capture_single_invocation_required')
        self._opened = True
        requested = kwargs.get('creationflags', 0)
        if type(requested) is not int or requested & _BREAKAWAY:
            raise NativeCaptureError('native_capture_creation_flags_invalid')
        options = dict(kwargs, creationflags=requested | _FLAGS)
        self._winapi.CreateProcess = self._intercept_create
        self._pump_job = self._start(self._pump())
        self._spawn_job = self._start(self._opener(*args, **options))
        try:
            self.process = await self._settle(self._spawn_job, self._spawn_timeout)
            self._unpatch()
            if not self.created or self.process.pid != self._child_pid:
                raise NativeCaptureError('native_capture_spawn_identity_invalid')
            gate = self._start(self._gate.wait())
            await self._settle(gate, self._spawn_timeout + self._ack_timeout)
            if not self._image_allowed:
                raise NativeCaptureError(self._pump_failure or 'native_capture_image_denied')
            return self.process
        except asyncio.CancelledError:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            reason = self._pump_failure or 'native_capture_open_failed'
            raise NativeCaptureError(reason) from None

    # ---------- the debug loop ----------

    def _continue(self, status=_DBG_CONTINUE):
        self._on_creator_thread()
        event = self._waiting_event
        if event is None:
            raise NativeCaptureError('native_capture_pending_event_missing')
        self._api.continue_event(event, status)
        self._waiting_event = None
        if event.code == _EXIT_PROCESS_EVENT:
            self._exit_seen = True

    def _next_event(self):
        self._on_creator_thread()
        incoming = self._api.next_event()
        if incoming is None:
            return None
        self._waiting_event = incoming
        if incoming.pid != self._child_pid:
            raise NativeCaptureError('native_capture_event_identity_invalid')
        if incoming.code == _CREATE_PROCESS_EVENT:
            created = incoming.data.create
            self._debug_handles.extend((created.process, created.thread))
            if created.file:
                self._file_handles.append(created.file)
        elif incoming.code == _LOAD_DLL_EVENT and incoming.data.dll.file:
            self._file_handles.append(incoming.data.dll.file)
        return incoming

    def _resume_bootstrap(self):
        # The first resume, done once: it lets the suspended child reach its CREATE debug event.
        self._on_creator_thread()
        if self._bootstrap_count is not None:
            return
        self._api.enable_kill()
        self._bootstrap_count = self._api.resume(self._thread_handle())
        if self._bootstrap_count != 1:
            raise NativeCaptureError('native_capture_bootstrap_invalid')

    def _kill_once(self):
        if not self.created or self._exit_seen or self._kill_sent:
            return
        self._api.terminate(self._process_handle())
        self._kill_sent = True

    async def _wait_terminal(self):
        give_up_at = time.monotonic() + self._drain_timeout
        while not self._api.wait(self._process_handle()):
            if time.monotonic() >= give_up_at:
                raise NativeCaptureError('native_capture_terminal_unproven')
            await asyncio.sleep(_POLL_SECONDS)
        self.terminal = True

    async def _drain_native(self):
        # Kill the child and keep continuing debug events until its EXIT, then wait for the handle.
        if not self.created or self.terminal:
            return
        self._resume_bootstrap()
        self._kill_once()
        if self._waiting_event:
            self._continue()
        give_up_at = time.monotonic() + self._drain_timeout
        while not self._exit_seen:
            if self._next_event() is not None:
                self._continue()
                continue
            if time.monotonic() >= give_up_at:
                raise NativeCaptureError('native_capture_debug_exit_unproven')
            await asyncio.sleep(_POLL_SECONDS)
        await self._wait_terminal()

    def _create_frame(self, event):
        created = event.data.create
        native_birth = self._api.birth(self._process_handle())
        thread_birth = self._api.birth(self._thread_handle(), True)
        if not created.file or not created.process or not created.thread:
            raise NativeCaptureError('native_capture_create_handles_missing')
        same_child = (
            self._api.process_id(created.process) == self._child_pid
            and self._api.birth(created.process) == native_birth
            and self._api.thread_owner(created.thread) == self._child_pid
            and self._api.thread_id(created.thread) == self._child_tid
            and self._api.birth(created.thread, True) == thread_birth
        )
        if not same_child:
            raise NativeCaptureError('native_capture_create_handles_mismatch')
        frame = dict(
            version=1,
            type='native_create_held',
            nonce=self.nonce,
            worker_pid=os.getpid(),
            worker_birth=self._api.birth(self._api.current_process()),
            creator_thread=self._creator_thread,
            native_pid=self._child_pid,
            native_birth=native_birth,
            native_tid=self._child_tid,
            native_thread_birth=thread_birth,
            hfile=int(created.file),
            hprocess=int(created.process),
            hthread=int(created.thread),
            bootstrap_count=self._bootstrap_count,
            kill_on_exit=True,
        )
        if frame.keys() != _CREATE_KEYS:
            raise NativeCaptureError('native_capture_frame_invalid')
        return frame

    async def _ack_and_release(self, event):
        frame = self._create_frame(event)
        self._ack_task = self._start(self._image_ack(dict(frame)))
        stop_waiter = self._start(self._stop.wait())
        try:
            finished, _ = await asyncio.wait(
                (self._ack_task, stop_waiter),
                timeout=self._ack_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._stop.is_set() or self._ack_task not in finished:
                self._ack_task.cancel()
                raise NativeCaptureError('native_capture_ack_interrupted')
            try:
                ack = self._ack_task.result()
            except BaseException:
                raise NativeCaptureError('native_capture_ack_failed') from None
            _checked_ack(ack, frame, self.nonce)
            child_thread = event.data.create.thread
            self._rearm_count = self._api.suspend(child_thread)
            if self._rearm_count != 0:
                raise NativeCaptureError('native_capture_rearm_invalid')
            self._continue()
            # Nothing may be awaited between the checked ACK and the final explicit resume.
            if self._stop.is_set():
                raise NativeCaptureError('native_capture_ack_interrupted')
            self._final_resume_count = self._api.resume(child_thread)
            if self._final_resume_count != 1:
                raise NativeCaptureError('native_capture_final_resume_invalid')
            self._image_allowed = True
            self._gate.set()
        finally:
            stop_waiter.cancel()
            try:
                await stop_waiter
            except asyncio.CancelledError:
                pass

    def _continue_exception(self, event):
        # Breakpoints and single steps are ours to swallow; any other exception goes back unhandled.
        exception_code = event.data.exception.record.code
        swallowed = exception_code in _BREAKPOINT_OR_STEP
        self._continue(_DBG_CONTINUE if swallowed else _DBG_EXCEPTION_NOT_HANDLED)

    async def _pump(self):
        try:
            await self._spawned.wait()
            self._resume_bootstrap()
            while not self._exit_seen:
                if self._stop.is_set():
                    await self._drain_native()
                    break
                event = self._next_event()
                if event is None:
                    await asyncio.sleep(_POLL_SECONDS)
                elif event.code == _CREATE_PROCESS_EVENT:
                    await self._ack_and_release(event)
                elif event.code == _EXCEPTION_EVENT:
                    self._continue_exception(event)
                else:
                    self._continue()
            if self.created and not self.terminal:
                await self._wait_terminal()
        except BaseException as error:
            own_error = type(error) is NativeCaptureError
            self._pump_failure = str(error) if own_error else 'native_capture_pump_failed'
            self._stop.set()
            try:
                await self._drain_native()
            except BaseException:
                pass  # Still owned: a later cleanup has to retry it or refuse.
        finally:
            self._gate.set()

    # ---------- cleanup ----------

    def _release_handles(self):
        while self._file_handles:
            self._api.close(self._file_handles[-1])
            self._file_handles.pop()
        for name, handle in self._dup.items():
            if handle:
                self._api.close(handle)
                self._dup[name] = None
        if self._raw_pair and not self._raw_handed_back:
            while self._raw_pair:
                self._api.close(self._raw_pair[-1])
                self._raw_pair = self._raw_pair[:-1]

    async def _cleanup(self):
        global _ENTERED_OWNER
        self._on_creator_thread()
        self._stop.set()
        if self._ack_task and not self._ack_task.done():
            self._ack_task.cancel()
        if self._pump_job:
            spawn_ended_without_child = (
                not self.created and self._spawn_job and self._spawn_job.done()
            )
            if spawn_ended_without_child:
                self._pump_job.cancel()
            try:
                await self._settle(self._pump_job, self._drain_timeout)
            except asyncio.CancelledError:
                pass
        await self._drain_native()
        if self._spawn_job:
            spawned = await self._settle_tolerant(self._spawn_job)
            if spawned is not _NO_RESULT:
                self.process = spawned
            if not self._unpatched:
                self._unpatch()
        if self.created and (not self._exit_seen or not self.terminal):
            raise NativeCaptureError('native_capture_terminal_unproven')
        if self.process is not None:
            await self._settle(self._start(self.process.wait()), self._drain_timeout)
            await self._settle(self._start(self.process.aclose()), self._drain_timeout)
        if self._ack_task:
            await self._settle_tolerant(self._ack_task)
        # Every task must be settled before the source and event handles are let go.
        for job in self._jobs:
            if not job.done():
                job.cancel()
                await self._settle_tolerant(job)
        self._release_handles()
        self._finished = True
        if _ENTERED_OWNER is self:
            _ENTERED_OWNER = None
        _RETAINED.discard(self)

    def _give_up(self):
        _RETAINED.add(self)
        return NativeCaptureCleanupError(self)

    async def aclose(self):
        self._on_creator_thread()
        if self._finished:
            return
        if self._cleanup_job is None or self._cleanup_job.done():
            self._cleanup_job = asyncio.create_task(self._cleanup())
        # Cleanup runs shielded: a cancel of the caller is remembered and re-raised once it is over.
        interrupted = False
        while True:
            try:
                await asyncio.shield(self._cleanup_job)
                break
            except asyncio.CancelledError:
                interrupted = True
                if not self._cleanup_job.done():
                    continue
                try:
                    self._cleanup_job.result()
                except BaseException:
                    raise self._give_up() from None
                break
            except BaseException:
                raise self._give_up() from None
        if interrupted:
            raise asyncio.CancelledError

    async def __aexit__(self, exc_type, exc, traceback):
        await self.aclose()
        if exc_type is None and self._pump_failure:
            raise NativeCaptureError(self._pump_failure)
        return False
