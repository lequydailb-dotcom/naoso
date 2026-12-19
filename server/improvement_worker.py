"""A single fresh trial process: the host owns its pipe protocol and every process it spawns."""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager, nullcontext, redirect_stdout
from pathlib import Path

# `python -I` drops the script folder from sys.path; put back only this trusted server folder.
_HOST_SOURCE = str(Path(__file__).resolve().parent)
if _HOST_SOURCE not in sys.path:
    sys.path.insert(0, _HOST_SOURCE)
import winproc

# Win32 constants used below.
_KILL_ON_JOB_CLOSE = 0x2000
_SET_QUOTA_AND_TERMINATE = 0x0101
_SYNCHRONIZE = 0x100000
_THREAD_SUSPEND_RESUME = 2
_SNAPSHOT_THREADS = 4
_WAIT_TIMEOUT = 0x102
_ERROR_TIMEOUT = 258
_ERROR_INVALID_PARAMETER = 87
_MSG_NEW_PROCESS = 6
_INFO_ACCOUNTING = 1
_INFO_PROCESS_LIST = 3
_INFO_COMPLETION_PORT = 7
_INFO_EXTENDED_LIMITS = 9
_MAX_TRACKED = 4096
_DRAIN_SECONDS = 5


def process_flags():
    return winproc.no_window()


@contextmanager
def _sdk_hidden_processes():
    """While one query runs in this worker, start the SDK's child processes without a window.

    The SDK transport (0.2.116) never forwards creation flags. The patch lives only inside this
    isolated worker, never in the shared chat server or the installed package; flags a caller
    already set are kept, and the original opener comes back on exit.
    """
    from claude_agent_sdk._internal.transport import subprocess_cli as transport

    real_open = transport.anyio.open_process

    async def open_without_window(*args, **kwargs):
        flags = kwargs.get('creationflags', 0)
        kwargs['creationflags'] = flags | winproc.no_window()
        return await real_open(*args, **kwargs)

    transport.anyio.open_process = open_without_window
    try:
        yield
    finally:
        transport.anyio.open_process = real_open


class WorkerGroupCleanupError(OSError):
    """The job is still held by the host, so letting go of the workspace or brain is unsafe."""


def _require(condition, reason, error=OSError):
    """Raise `error(reason)` unless `condition` holds."""
    if not condition:
        raise error(reason)


def _cleanup_check(condition, reason):
    _require(condition, reason, WorkerGroupCleanupError)


def _win():
    import ctypes.wintypes

    return ctypes, ctypes.wintypes


def _struct(name, fields):
    """A ctypes Structure type built from a field list."""
    ctypes, _ = _win()
    return type(name, (ctypes.Structure,), {'_fields_': fields})


def _declare(kernel, signatures):
    """Apply {function: (argtypes, restype)} to kernel32; a None restype is left untouched."""
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        if result is not None:
            function.restype = result


def _accounting_type():
    ctypes, _ = _win()
    wide, narrow = ctypes.c_int64, ctypes.c_uint32
    times = [(field, wide) for field in ('user', 'kernel', 'period_user', 'period_kernel')]
    counts = [(field, narrow) for field in ('faults', 'total', 'active', 'terminated')]
    return _struct('Accounting', times + counts)


def _query_signature():
    ctypes, w = _win()
    arguments = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
    return {'QueryInformationJobObject': (arguments, w.BOOL)}


def _job_pids(kernel, job) -> list:
    """PIDs currently assigned to the job; a short or failed read is a cleanup error."""
    ctypes, _ = _win()
    listing_type = _struct(
        'ProcessList',
        [
            ('assigned', ctypes.c_uint32),
            ('count', ctypes.c_uint32),
            ('pids', ctypes.c_size_t * _MAX_TRACKED),
        ],
    )
    listing = listing_type()
    read = kernel.QueryInformationJobObject(
        job, _INFO_PROCESS_LIST, ctypes.byref(listing), ctypes.sizeof(listing), None
    )
    complete = read and listing.assigned <= len(listing.pids) and listing.count == listing.assigned
    _cleanup_check(complete, 'trial_worker_job_inventory_unavailable')
    return list(listing.pids[: listing.count])


def _limits_type():
    ctypes, w = _win()
    size = ctypes.c_size_t
    basic = _struct(
        'BasicLimit',
        [
            ('process_time', ctypes.c_longlong),
            ('job_time', ctypes.c_longlong),
            ('flags', w.DWORD),
            ('minimum_working_set', size),
            ('maximum_working_set', size),
            ('active_processes', w.DWORD),
            ('affinity', size),
            ('priority', w.DWORD),
            ('scheduling', w.DWORD),
        ],
    )
    io_names = ('read_ops', 'write_ops', 'other_ops', 'read_bytes', 'write_bytes', 'other_bytes')
    counters = _struct('IoCounters', [(field, ctypes.c_ulonglong) for field in io_names])
    memory = ('process_memory', 'job_memory', 'peak_process_memory', 'peak_job_memory')
    return _struct(
        'ExtendedLimit', [('basic', basic), ('io', counters)] + [(m, size) for m in memory]
    )


def _new_kill_on_close_job():
    """A fresh job object whose members die when its last handle closes, plus kernel32."""
    ctypes, w = _win()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _declare(
        kernel,
        {
            'CreateJobObjectW': ([ctypes.c_void_p, w.LPCWSTR], w.HANDLE),
            'SetInformationJobObject': ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
            'OpenProcess': ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            'AssignProcessToJobObject': ([w.HANDLE, w.HANDLE], w.BOOL),
            'CloseHandle': ([w.HANDLE], w.BOOL),
        },
    )
    created = kernel.CreateJobObjectW(None, None)
    _require(created, 'trial_worker_job_unavailable')
    limits = _limits_type()()
    limits.basic.flags = _KILL_ON_JOB_CLOSE
    return kernel, created, limits


class WorkerGroup:
    """Take ownership BEFORE the worker gets any input, so it can never start an engine unowned."""

    def __init__(self, pid, *, recovery_fences=(), suspended=False):
        self.pid = pid
        self.handle: int | None = None
        self._close_lock = threading.Lock()
        self._inventory_lock = threading.Lock()
        self._process_handles: dict = {}
        self._births: int = 0
        self._inventory_error: bool = False
        self._guardian: object | None = None  # NativeLifetime when recovery fences are given
        if os.name != 'nt':
            # POSIX: the worker must lead its own process group, distinct from ours.
            leads_own_group = pid != os.getpgid(0) and os.getpgid(pid) == pid
            _require(leads_own_group, 'trial_worker_process_group_unavailable')
        elif recovery_fences:
            import improvement_native_lifetime as lifetime

            self._guardian = lifetime.NativeLifetime(pid, recovery_fences, suspended=suspended)
        else:
            self._own_with_job(pid)
            if suspended:
                try:
                    self._resume_initial_thread()
                except BaseException:
                    self.close()
                    raise

    def _own_with_job(self, pid):
        ctypes, _ = _win()
        kernel32, job, limits = _new_kill_on_close_job()
        opened = None
        try:
            applied = kernel32.SetInformationJobObject(
                job, _INFO_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
            _require(applied, 'trial_worker_job_unavailable')
            # The birth watcher reads both of these, so they are set before it starts.
            self.handle = job
            self._kernel = kernel32
            self._watch_births()
            opened = kernel32.OpenProcess(_SET_QUOTA_AND_TERMINATE, False, pid)
            assigned = bool(opened) and kernel32.AssignProcessToJobObject(job, opened)
            _require(assigned, 'trial_worker_job_unavailable')
        except BaseException:
            kernel32.CloseHandle(job)
            self._end_birth_watch()
            raise
        finally:
            if opened:
                kernel32.CloseHandle(opened)
        self.handle = job
        self._kernel = kernel32

    def _resume_initial_thread(self):
        """Let a launcher that was created suspended run, now that the job already owns it."""
        ctypes, w = _win()
        entry_type = _struct(
            'ThreadEntry',
            [
                ('size', w.DWORD),
                ('usage', w.DWORD),
                ('thread', w.DWORD),
                ('process', w.DWORD),
                ('priority', w.LONG),
                ('delta', w.LONG),
                ('flags', w.DWORD),
            ],
        )
        entry_pointer = ctypes.POINTER(entry_type)
        kernel32 = self._kernel
        _declare(
            kernel32,
            {
                'CreateToolhelp32Snapshot': ([w.DWORD, w.DWORD], w.HANDLE),
                'Thread32First': ([w.HANDLE, entry_pointer], None),
                'Thread32Next': ([w.HANDLE, entry_pointer], None),
                'OpenThread': ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
                'ResumeThread': ([w.HANDLE], w.DWORD),
            },
        )
        snapshot = kernel32.CreateToolhelp32Snapshot(_SNAPSHOT_THREADS, 0)
        invalid_handle = ctypes.c_void_p(-1).value
        _require(snapshot != invalid_handle, 'native_initial_thread_inventory_unavailable')
        own_threads = []
        try:
            cursor = entry_type()
            cursor.size = ctypes.sizeof(cursor)
            step = kernel32.Thread32First
            while step(snapshot, ctypes.byref(cursor)):
                if cursor.process == self.pid:
                    own_threads.append(cursor.thread)
                step = kernel32.Thread32Next
        finally:
            kernel32.CloseHandle(snapshot)
        _require(len(own_threads) == 1, 'native_initial_thread_unproven')
        launch_thread = kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, own_threads[0])
        _require(launch_thread, 'native_initial_thread_unavailable')
        try:
            # A previous suspend count of exactly 1 proves it was the suspended launch thread.
            previous = kernel32.ResumeThread(launch_thread)
            _require(previous == 1, 'native_initial_thread_resume_unproven')
        finally:
            kernel32.CloseHandle(launch_thread)

    def close(self):
        with self._close_lock:
            guardian = getattr(self, '_guardian', None)
            if guardian is not None:
                guardian.close()
            elif os.name != 'nt':
                if self.pid is not None:
                    winproc.kill_tree(self.pid)
            elif self.handle:
                self._drain_job()
                closed = self._kernel.CloseHandle(self.handle)
                _cleanup_check(closed, 'trial_worker_job_close_unproven')
                self.handle = None
                self._end_birth_watch()
            self.pid = None

    def _watch_births(self):
        """Record a handle for every process born into the (still empty) job.

        Completion messages are allowed to go missing, which is why the drain later demands that
        the number seen equals the kernel's running TotalProcesses before it calls cleanup done.
        A lost or unreadable message therefore keeps ownership and the fences in place.
        """
        ctypes, w = _win()
        kernel32 = self._kernel
        _declare(
            kernel32,
            {
                'CreateIoCompletionPort': (
                    [w.HANDLE, w.HANDLE, ctypes.c_size_t, w.DWORD],
                    w.HANDLE,
                ),
                'GetQueuedCompletionStatus': (
                    [
                        w.HANDLE,
                        ctypes.POINTER(w.DWORD),
                        ctypes.POINTER(ctypes.c_size_t),
                        ctypes.POINTER(ctypes.c_void_p),
                        w.DWORD,
                    ],
                    w.BOOL,
                ),
            },
        )
        completion = kernel32.CreateIoCompletionPort(ctypes.c_void_p(-1), None, 0, 1)
        _require(completion, 'native_process_inventory_unavailable')
        link_type = _struct('PortLink', [('key', ctypes.c_void_p), ('port', w.HANDLE)])
        link = link_type(1, completion)
        linked = kernel32.SetInformationJobObject(
            self.handle, _INFO_COMPLETION_PORT, ctypes.byref(link), ctypes.sizeof(link)
        )
        if not linked:
            kernel32.CloseHandle(completion)
        _require(linked, 'native_process_inventory_unavailable')
        self._inventory_port = completion
        self._birth_watch_stop = threading.Event()

        def record_birth(born):
            if not born or self._births >= _MAX_TRACKED:
                self._note_inventory_gap()
                return
            if born not in self._process_handles:
                opened = kernel32.OpenProcess(_SYNCHRONIZE, False, born)
                if opened:
                    self._process_handles[born] = opened
                elif ctypes.get_last_error() != _ERROR_INVALID_PARAMETER:
                    self._note_inventory_gap()
            self._births += 1

        def next_message():
            """(message id, process id) or None on a timeout; a real failure is recorded."""
            message, key, born = w.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
            got = kernel32.GetQueuedCompletionStatus(
                completion, ctypes.byref(message), ctypes.byref(key), ctypes.byref(born), 50
            )
            if got:
                return message.value, born.value
            if ctypes.get_last_error() != _ERROR_TIMEOUT:
                self._note_inventory_gap()
            return None

        def listen():
            stop = self._birth_watch_stop
            while not stop.is_set():
                received = next_message()
                if received is not None and received[0] == _MSG_NEW_PROCESS:
                    with self._inventory_lock:
                        record_birth(received[1])

        watcher = threading.Thread(target=listen, name='native-process-inventory', daemon=True)
        self._birth_watch_thread = watcher
        watcher.start()

    def _note_inventory_gap(self):
        """A birth may have gone unseen, so the drain can no longer prove the job is empty."""
        self._inventory_error = True

    def _end_birth_watch(self):
        port = getattr(self, '_inventory_port', None)
        if port is None:
            return
        self._birth_watch_stop.set()
        self._birth_watch_thread.join()
        self._kernel.CloseHandle(port)
        self._inventory_port = None

    def inventory(self):
        guardian = self._guardian
        if guardian is not None:
            return guardian.inventory()
        _declare(self._kernel, _query_signature())
        return _job_pids(self._kernel, self.handle)

    def _drain_job(self):
        """Terminate the job and wait until every member has really exited.

        KILL_ON_JOB_CLOSE only asks for termination; it does not wait. The job handle is kept
        until ActiveProcesses reaches 0, see
        https://learn.microsoft.com/windows/win32/api/winnt/ns-winnt-jobobject_basic_accounting_information
        """
        ctypes, w = _win()
        accounting_type = _accounting_type()
        kernel32 = self._kernel
        signatures = {'TerminateJobObject': ([w.HANDLE, w.UINT], w.BOOL)}
        signatures.update(_query_signature())
        signatures['OpenProcess'] = ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE)
        signatures['WaitForSingleObject'] = ([w.HANDLE, w.DWORD], w.DWORD)
        _declare(kernel32, signatures)
        last_error = getattr(ctypes, 'get_last_error', lambda: 0)

        def tracking_lock():
            return getattr(self, '_inventory_lock', nullcontext())

        def hold_members():
            members = _job_pids(kernel32, self.handle)
            with tracking_lock():
                fresh = [pid for pid in members if pid not in self._process_handles]
                for pid in fresh:
                    opened = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
                    if not opened:
                        # ERROR_INVALID_PARAMETER: that process object is already gone.
                        _cleanup_check(
                            last_error() == _ERROR_INVALID_PARAMETER,
                            'trial_worker_process_wait_unavailable',
                        )
                    else:
                        self._process_handles[pid] = opened

        def snapshot():
            """(job accounting, wait results of every held handle, births all accounted)."""
            totals = accounting_type()
            read = kernel32.QueryInformationJobObject(
                self.handle, _INFO_ACCOUNTING, ctypes.byref(totals), ctypes.sizeof(totals), None
            )
            _cleanup_check(read, 'trial_worker_job_drain_unavailable')
            with tracking_lock():
                held = list(self._process_handles.values())
                states = [kernel32.WaitForSingleObject(h, 0) for h in held]
                watched = getattr(self, '_inventory_port', None) is not None
                accounted = not watched or (
                    not self._inventory_error and self._births == totals.total
                )
            return totals, states, accounted

        # The PID list and the accounting can drop a process before its object is signalled, so
        # handles are taken before terminating and kept through retries. A PID alone never
        # proves its I/O has stopped.
        hold_members()
        terminated = kernel32.TerminateJobObject(self.handle, 1)
        _cleanup_check(terminated, 'trial_worker_job_termination_unproven')
        give_up_at = time.monotonic() + _DRAIN_SECONDS
        empty = False
        while not empty:
            hold_members()
            totals, states, accounted = snapshot()
            sane = all(state in (0, _WAIT_TIMEOUT) for state in states)
            _cleanup_check(sane, 'trial_worker_process_exit_unproven')
            exited = all(state == 0 for state in states)
            empty = exited and accounted and totals.active == 0
            if not empty:
                _cleanup_check(time.monotonic() < give_up_at, 'trial_worker_job_still_active')
                time.sleep(0.01)
        self._release_process_handles(kernel32)

    def _release_process_handles(self, kernel32):
        for pid, opened in list(self._process_handles.items()):
            released = kernel32.CloseHandle(opened)
            _cleanup_check(released, 'trial_worker_process_handle_close_unproven')
            self._process_handles.pop(pid)


def _check_capability(payload, manifest, verified, native_session, technical):
    """Refuse when the verified engine is not the one this trial was materialised for."""
    expected = payload['capability_hash']
    if not technical:
        matches = verified.get('supported') and verified.get('capability_hash') == expected
        _require(matches, 'trial_capability_drift', ValueError)
        return
    bound = (
        manifest['version'] == 5
        and verified.get('domain') == 'qualification'
        and verified.get('technical_ready') is True
        and verified.get('supported') is False
    )
    if bound:
        # Read only once the cheaper checks pass, as a malformed packet must not mask them.
        qualification = native_session._packet['qualification']
        bound = (
            qualification['version'] == 2
            and qualification['query_binding']['authority_hash'] == expected
        )
    _require(bound, 'trial_qualification_binding_drift', ValueError)


def _trial_prompt(case, to_json):
    sources = [
        {'snapshot_id': fixture['snapshot_id'], 'source': fixture['source']}
        for fixture in case['fixtures']
    ]
    return to_json({'task': case['task'], 'fixtures': sources})


def _claude_engine_factory():
    import claude_cli

    return claude_cli.claude_engine


async def run_request(
    payload, read_control, emit, *, adapter_factory=None, engine_factory=None, native_session=None
):
    """Check what the host materialised before any engine exists; model output is only data."""
    import improvement_cases as cases
    import improvement_sandbox as sandbox
    from improvement_store import _hash, _json
    import improvement_claude as claude_trial

    payload = cases._frozen(payload)
    expected_fields = {'version', 'config_pin', 'workspace_root', 'receipt', 'capability_hash'}
    cases._fields(payload, expected_fields)
    version = payload['version']
    _require(type(version) is int and version == 1, 'unsupported_trial_worker_protocol', ValueError)
    cases._digest(payload['capability_hash'])
    receipt = payload['receipt']
    manifest = sandbox.TrialWorkspace(Path(payload['workspace_root'])).validate(receipt)
    pin = payload['config_pin']
    _require(
        _hash(pin) == manifest['engine_config_hash'], 'trial_configuration_drift', ValueError
    )
    native = native_session is not None
    native_input = manifest['version'] in (4, 5)
    if not native:
        _require(not native_input, 'trial_native_worker_required', ValueError)
        adapter = adapter_factory or claude_trial.ClaudeTrialAdapter
        verified = adapter(pin).verify()
    else:
        _require(native_input, 'trial_native_input4_or5_required', ValueError)
        import improvement_native_worker as native_worker

        verified, _ignored = await native_worker.prepare_native_runtime(
            native_session, payload, kind='trial'
        )
        read_control = native_session.receive
        emit = native_session.send
    technical = native and native_session._qualification
    _check_capability(payload, manifest, verified, native_session, technical)

    trial = {key: receipt[key] for key in ('trial_id', 'attempt', 'input_hash')}
    await emit({'type': 'worker_ready', **trial, 'capability_hash': payload['capability_hash']})

    async def wait_for_start_ack():
        await emit({'type': 'engine_start_requested', **trial})
        reply = await read_control()
        wanted = {'type': 'engine_start_ack', **trial}
        if native:
            acknowledged = _json(reply) == _json(wanted)
        else:
            acknowledged = reply == wanted
        _require(acknowledged, 'trial_engine_start_not_acknowledged', ValueError)

    case = manifest['case']
    broker = sandbox.FixtureBroker(case['fixtures'], manifest['grant_hash'])
    system_prompt = sandbox.trial_system_prompt(manifest)
    pinned = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
    profile = claude_trial.TrialProfile(
        {key: pin[key] for key in pinned}, broker, system_prompt, before_query=wait_for_start_ack
    )
    profile.bind_installation(manifest, receipt, payload['capability_hash'])
    factory = engine_factory if engine_factory is not None else _claude_engine_factory()
    engine = factory(
        system_prompt=system_prompt,
        cwd=receipt['path'],
        tag=f'improvement:{receipt["trial_id"]}:{receipt["attempt"]}',
        allowed_tools=[],
        model=pin['model'],
    )
    engine.trial_profile = profile
    prompt = _trial_prompt(case, _json)
    if native and technical:
        profile.bind_qualification_runtime(native_session, user_prompt=prompt)
    elif native:
        profile.bind_native_runtime(
            native_session.runtime,
            environment=native_session._packet['environment'],
            user_prompt=prompt,
        )
    reported = 0
    scope = nullcontext() if native else _sdk_hidden_processes()
    with scope:
        async for item in engine.query(prompt):
            await emit({'type': 'engine_event', **trial, 'event': item})
            for observation in broker.events[reported:]:
                await emit({'type': 'fixture_event', **trial, 'event': observation})
            reported = len(broker.events)
    if native:
        # The shared engine disconnect swallows errors; closing the runtime here must not.
        runtime = native_session.runtime
        await runtime.aclose()
    finished = {'type': 'worker_complete', **trial}
    finished['fixture_events'] = broker.events
    finished['tool_denials'] = profile.denials
    await emit(finished)


def main():
    # One host request is read before any engine module is imported or any child is started.
    import asyncio
    import json

    limit = 8 * 1024 * 1024
    stdout = sys.stdout.buffer
    counter = 0
    on_native_route = False

    def read_line():
        line = sys.stdin.buffer.readline(limit + 1)
        well_formed = bool(line) and len(line) <= limit and line.endswith(b'\n')
        _require(well_formed, 'invalid_trial_worker_packet', ValueError)
        return line

    def read_object(line):
        decoded = json.loads(line)
        _require(isinstance(decoded, dict), 'invalid_trial_worker_packet', ValueError)
        return decoded

    async def send_event(event):
        nonlocal counter
        counter += 1
        text = json.dumps(
            {'version': 1, 'sequence': counter, **event},
            ensure_ascii=False,
            allow_nan=False,
            separators=(',', ':'),
        )
        line = text.encode('utf-8') + b'\n'
        _require(len(line) <= limit, 'trial_worker_event_too_large', ValueError)
        stdout.write(line)
        stdout.flush()

    async def next_control():
        return await asyncio.to_thread(lambda: read_object(read_line()))

    try:
        first = read_line()
        request = read_object(first)
        startup = None
        if request.get('version') == 3 or request.get('type') == 'startup3':
            on_native_route = True
            from improvement_native_worker import run_startup3 as startup
        elif request.get('version') == 2 or request.get('type') == 'startup2':
            on_native_route = True
            from improvement_native_worker import run_startup2 as startup
        # Prints from ordinary engine code must never be mistaken for protocol lines.
        with redirect_stdout(sys.stderr):
            if startup is not None:
                return asyncio.run(startup(first, entrypoint='trial'))
            asyncio.run(run_request(request, next_control, send_event))
    except Exception as failure:
        # On a V2/V3 route the private owner reports and cleans up; it never gets a V1 event.
        if not on_native_route:
            report = {
                'type': 'worker_error',
                'reason': 'trial_worker_failed',
                'error_type': type(failure).__name__,
            }
            asyncio.run(send_event(report))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
