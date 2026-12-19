"""Who cleans up a Windows native worker when the host that asked for it dies.

A separate supervisor process owns the worker's job object. When its host goes away (EOF on
stdin) the supervisor ends the job, and the on-disk fence files are removed only after the
processes are really gone. If the supervisor itself crashes, the fences stay: recovery must stay
blocked instead of assuming everything has stopped. The supervisor never receives model input,
account settings or credentials.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path


def fence_directory(lock_path):
    return Path(f'{lock_path}.native')


def fence_busy(lock_path):
    """True while some supervisor still holds a fence next to `lock_path`."""
    from improvement_blobs import check_ancestry

    folder = fence_directory(lock_path)
    check_ancestry(folder)
    if not folder.exists():
        return False
    return next(folder.iterdir(), None) is not None


# ---- Legacy supervisor (v1): one worker, line protocol over stdio ------------------------------


def _ready_pid(line):
    reply = json.loads(line)
    well_formed = (
        type(reply) is dict
        and set(reply) == {'type', 'pid'}
        and reply['type'] == 'ready'
        and type(reply['pid']) is int
        and reply['pid'] > 0
    )
    _valid(well_formed, 'native_lifetime_ready_invalid')
    return reply['pid']


class NativeLifetime:
    """Host-side handle on a legacy supervisor that watches worker `pid`."""

    def __init__(self, pid, fences, *, suspended=False):
        from improvement_sandbox import worker_environment
        import winproc

        self._lock = threading.Lock()
        self._closed = False
        locks = [str(Path(item).absolute()) for item in fences]
        _valid(len(locks) == 2 and len(set(locks)) == 2, 'native_lifetime_fences_invalid')
        here = Path(__file__).resolve()
        self.process = subprocess.Popen(
            [sys.executable, '-I', '-X', 'utf8', str(here)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=here.parent,
            env=worker_environment(Path(locks[0]).parent),
            creationflags=winproc.no_window(),
        )
        request = {'pid': pid, 'locks': locks, 'suspended': suspended}
        pipe_in, pipe_out = self.process.stdin, self.process.stdout
        try:
            pipe_in.write(json.dumps(request).encode() + b'\n')
            pipe_in.flush()
            self.guardian_pid = _ready_pid(pipe_out.readline(1024))
        except BaseException:
            # Whatever went wrong, the supervisor did not prove it took ownership.
            pipe_in.close()
            self.process.wait()
            pipe_out.close()
            raise OSError('native_lifetime_start_unproven') from None

    def inventory(self):
        """PIDs currently inside the worker's job, as reported by the supervisor."""
        with self._lock:
            self.process.stdin.write(b'inventory\n')
            self.process.stdin.flush()
            listed = json.loads(self.process.stdout.readline(128 * 1024))
            if type(listed) is not list or not all(type(p) is int and p > 0 for p in listed):
                raise OSError('native_lifetime_inventory_unproven')
            return listed

    def close(self):
        """Ask the supervisor to end the job and wait until it confirms the cleanup."""
        from improvement_worker import WorkerGroupCleanupError

        with self._lock:
            if self._closed:
                return
            if not self.process.stdin.closed:
                self.process.stdin.close()
            answer = self.process.stdout.readline(1024)
            status = self.process.wait()
            if status != 0 or answer != b'closed\n':
                raise WorkerGroupCleanupError('native_lifetime_cleanup_unproven')
            self.process.stdout.close()
            self._closed = True


def _legacy_request_ok(packet):
    return (
        type(packet) is dict
        and set(packet) == {'pid', 'locks', 'suspended'}
        and type(packet['suspended']) is bool
        and type(packet['pid']) is int
        and packet['pid'] > 0
        and type(packet['locks']) is list
        and len(packet['locks']) == 2
    )


def supervise(packet=None):
    """Body of the legacy supervisor process (runs in the child, see `guardian_main`)."""
    from improvement_worker import WorkerGroup, WorkerGroupCleanupError
    from improvement_blobs import check_ancestry
    from improvement_sandbox import _private_directory

    if packet is None:
        packet = json.loads(sys.stdin.buffer.readline(32768))
    _valid(_legacy_request_ok(packet), 'native_lifetime_request_invalid')
    locks = [Path(item) for item in packet['locks']]
    distinct = len(set(locks)) == 2
    _valid(
        distinct and all(p.is_absolute() and p.suffix == '.lock' for p in locks),
        'native_lifetime_fences_invalid',
    )
    fence_name = f'{uuid.uuid4().hex}.fence'
    written = []
    group = WorkerGroup(packet['pid'])
    try:
        for lock in locks:
            folder = fence_directory(lock)
            check_ancestry(folder)
            _private_directory(folder)
            fence = folder / fence_name
            with fence.open('xb') as handle:
                handle.write(b'native-cleanup-unproven\n')
                handle.flush()
                os.fsync(handle.fileno())
            written.append(fence)
        if packet['suspended']:
            group._resume_initial_thread()
        # The host keeps the worker's input closed until it reads this line.
        emit(json.dumps({'type': 'ready', 'pid': os.getpid()}))
        for request in sys.stdin.buffer:
            _valid(request == b'inventory\n', 'native_lifetime_control_invalid')
            emit(json.dumps(group.inventory()))
    finally:
        # Keep trying: the fences must not go away while a process may still be alive.
        cleaned = False
        while not cleaned:
            try:
                group.close()
                cleaned = True
            except WorkerGroupCleanupError:
                time.sleep(0.05)
        for fence in written:
            fence.unlink()  # a failure here leaves the fence, so recovery stays blocked
    emit('closed')


def emit(value):
    out = sys.stdout.buffer
    out.write(value.encode('ascii') + b'\n')
    out.flush()


# ---- Guardian v2 -------------------------------------------------------------------------------
# Not reachable from the legacy entry point above. A qualified host has to authenticate this
# source together with the whole fixed policy; any earlier qualification of an older copy of this
# file no longer applies once it changes.
_V2_RETAINED = set()
_PURPOSE_ORDER = ('adapter_version', 'auth_status', 'sdk_version', 'query')

# Win32 values used below.
_KILL_ON_JOB_CLOSE = 0x2000
_INFO_BASIC_ACCOUNTING = 1
_INFO_PROCESS_ID_LIST = 3
_INFO_COMPLETION_PORT = 7
_INFO_EXTENDED_LIMITS = 9
_WAIT_TIMEOUT = 258
_ERROR_INVALID_PARAMETER = 87
_QUERY_LIMITED_AND_SYNCHRONIZE = 0x101000
_THREAD_QUERY_LIMITED = 0x0800
_DUPLICATE_SAME_ACCESS = 2
_JOB_EXIT_CODE = 74
_MSG_NEW_PROCESS = 6
_MAX_JOB_PROCESSES = 4096
_GENERIC_WRITE = 0x40000000
_GENERIC_READ = 0x80000000
# Debug events and continue statuses.
_EV_EXCEPTION, _EV_CREATE_PROCESS, _EV_EXIT_PROCESS, _EV_LOAD_DLL = 1, 3, 5, 6
_BREAK_CODES = (0x80000003, 0x80000004)  # breakpoint, single step
_DBG_CONTINUE = 0x00010002
_DBG_EXCEPTION_NOT_HANDLED = 0x80010001
_POLL = 0.003


class GuardianV2Error(OSError):
    """A refusal with a fixed code only: never peer data, private input or native error text."""


class GuardianV2CleanupError(GuardianV2Error):
    def __init__(self, owner):
        super().__init__('guardian_v2_cleanup_unproven')
        self.owner = owner


class _GuardianCloseRejected(OSError):
    """CloseHandle really returned FALSE, so the handle is still ours."""


def _must(condition, code):
    """Refuse with GuardianV2Error(code) unless `condition` holds."""
    if not condition:
        raise GuardianV2Error(code)


def _valid(condition, code):
    """Refuse with ValueError(code) unless `condition` holds."""
    if not condition:
        raise ValueError(code)


def _require_fields(value, names):
    exact = (
        type(value) is dict and all(type(key) is str for key in value) and set(value) == set(names)
    )
    _valid(exact, 'guardian_v2_schema_invalid')


def _require_digest(value):
    import re

    _valid(
        type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None,
        'guardian_v2_digest_invalid',
    )


def _is_uint(value, bits=64):
    return type(value) is int and 0 < value < 2**bits


def _canonical(value):
    text = json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False
    )
    return text.encode('ascii')


def _strict_loads(raw, *, allow_floats):
    """json.loads that refuses duplicate keys, huge integers, NaN/Infinity and (optionally)
    floats, then insists the input was already in canonical form."""

    def unique_object(pairs):
        built = {}
        for key, item in pairs:
            _valid(key not in built, 'duplicate')
            built[key] = item
        return built

    def bounded_int(digits):
        _valid(len(digits) <= 20, 'integer')
        return int(digits)

    def refuse(_text):
        raise ValueError('number')

    hooks = {'object_pairs_hook': unique_object, 'parse_int': bounded_int, 'parse_constant': refuse}
    if not allow_floats:
        hooks['parse_float'] = refuse
    value = json.loads(raw, **hooks)
    _valid(_canonical(value) == raw, 'canonical')
    return value


def _number_within(value, ceiling):
    import math

    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= ceiling


class _GuardianControl:
    """The metadata socket to the host, which this object owns exclusively.

    asyncio tasks and buffers of every I/O are kept: a cancelled task cannot prove the kernel
    finished with its buffer, so they are retained until the process ends.
    """

    def __init__(self, sock, timeout):
        import asyncio
        import socket

        _valid(type(sock) is socket.socket, 'guardian_v2_control_invalid')
        usable = (
            sock.fileno() >= 0
            and not sock.get_inheritable()
            and sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM
        )
        _valid(usable, 'guardian_v2_control_invalid')
        sock.getpeername()  # raises when nobody is connected
        self.loop = asyncio.get_running_loop()
        sock.setblocking(False)
        self.socket = sock
        self.timeout = timeout
        self.tasks = []
        self.buffers = []
        self.socket_closed = False
        self.closed = False
        self.lost = False
        self.poisoned = False
        self.io_completion_unknown = False

    async def _run_io(self, awaitable, timeout=None):
        """Run one I/O as a retained task; a timeout or any failure poisons the channel."""
        import asyncio

        task = asyncio.create_task(awaitable)
        self.tasks.append(task)
        limit = self.timeout if timeout is None else timeout
        _, unfinished = await asyncio.wait((task,), timeout=limit)
        if unfinished:
            self.poisoned = True
            raise GuardianV2Error('guardian_v2_control_deadline')
        try:
            return task.result()
        except BaseException:
            self.poisoned = True
            raise GuardianV2Error('guardian_v2_control_failed') from None

    async def _read_exactly(self, count):
        chunk = bytearray()
        self.buffers.append(chunk)
        while len(chunk) < count:
            received = await self.loop.sock_recv(self.socket, count - len(chunk))
            _must(received, 'guardian_v2_control_eof')
            chunk.extend(received)
        return bytes(chunk)

    async def _read_frame(self):
        import struct

        (length,) = struct.unpack('!I', await self._read_exactly(4))
        _must(0 < length <= 65536, 'guardian_v2_control_size')
        body = await self._read_exactly(length)
        # Commands are flat objects of scalars, so nesting is refused before parsing.
        from improvement_image_channel import _flat_ascii

        _flat_ascii(body)
        return _strict_loads(body, allow_floats=False)

    async def receive(self, timeout=None):
        _must(not (self.poisoned or self.closed), 'guardian_v2_control_poisoned')
        return await self._run_io(self._read_frame(), timeout)

    async def send(self, value):
        import struct

        body = _canonical(value)
        usable = not (self.poisoned or self.closed) and 0 < len(body) <= 65536
        _must(usable, 'guardian_v2_control_unavailable')
        frame = struct.pack('!I', len(body)) + body
        self.buffers.append(frame)
        await self._run_io(self.loop.sock_sendall(self.socket, frame))

    def _close_socket_now(self):
        import socket

        if self.socket.fileno() < 0:
            self.lost = True
            raise GuardianV2Error('guardian_v2_control_close_authority_lost')
        if not all(task.done() for task in self.tasks):
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # only nudges blocked I/O awake; the close below is what counts
        try:
            self.socket.close()
        except BaseException:
            if self.socket.fileno() < 0:
                self.lost = True
            raise
        _must(self.socket.fileno() < 0, 'guardian_v2_control_close_unproven')
        self.socket_closed = True

    async def close(self, timeout):
        import asyncio

        if self.closed:
            return
        if any(task.cancelled() for task in self.tasks):
            self.io_completion_unknown = True
        _must(not self.lost, 'guardian_v2_control_close_authority_lost')
        if not self.socket_closed:
            self._close_socket_now()
        running = [task for task in self.tasks if not task.done()]
        if running:
            _, running = await asyncio.wait(running, timeout=timeout)
            _must(not running, 'guardian_v2_control_io_unsettled')
        for task in self.tasks:
            if task.cancelled():
                self.io_completion_unknown = True
            else:
                try:
                    task.result()
                except BaseException:
                    pass
        # Neither a cancelled sock_recv/sock_sendall task nor closing the socket proves the
        # overlapped I/O completed, so tasks and buffers stay retained until the process exits.
        # Whether native processes are gone is checked separately.
        _must(not self.io_completion_unknown, 'guardian_v2_control_io_completion_unknown')
        self.closed = True
        self.buffers.clear()


def _guardian_windows():
    """Bind the kernel32 calls on first use; importing this module loads nothing native."""
    from improvement_native_capture_win32 import backend

    debug = backend()  # also checks Windows on AMD64 and the struct layouts
    import ctypes
    from ctypes import wintypes

    HANDLE, LPVOID = wintypes.HANDLE, ctypes.c_void_p
    DWORD, BOOL = wintypes.DWORD, wintypes.BOOL
    SIZE_T, LARGE = ctypes.c_size_t, ctypes.c_longlong
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'CreateJobObjectW': ([LPVOID, wintypes.LPCWSTR], HANDLE),
        'SetInformationJobObject': ([HANDLE, ctypes.c_int, LPVOID, DWORD], BOOL),
        'QueryInformationJobObject': ([HANDLE, ctypes.c_int, LPVOID, DWORD, LPVOID], BOOL),
        'TerminateJobObject': ([HANDLE, wintypes.UINT], BOOL),
        'IsProcessInJob': ([HANDLE, HANDLE, ctypes.POINTER(BOOL)], BOOL),
        'CreatePipe': ([ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), LPVOID, DWORD], BOOL),
        'GetCurrentProcess': ([], HANDLE),
        'DuplicateHandle': (
            [HANDLE, HANDLE, HANDLE, ctypes.POINTER(HANDLE), DWORD, BOOL, DWORD],
            BOOL,
        ),
        'CloseHandle': ([HANDLE], BOOL),
        'OpenProcess': ([DWORD, BOOL, DWORD], HANDLE),
        'CreateIoCompletionPort': ([HANDLE, HANDLE, SIZE_T, DWORD], HANDLE),
        'GetQueuedCompletionStatus': (
            [HANDLE, ctypes.POINTER(DWORD), ctypes.POINTER(SIZE_T), ctypes.POINTER(LPVOID), DWORD],
            BOOL,
        ),
    }
    for name, (argument_types, result_type) in signatures.items():
        function = getattr(kernel32, name)
        function.argtypes = argument_types
        function.restype = result_type

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', LARGE),
            ('PerJobUserTimeLimit', LARGE),
            ('LimitFlags', DWORD),
            ('MinimumWorkingSetSize', SIZE_T),
            ('MaximumWorkingSetSize', SIZE_T),
            ('ActiveProcessLimit', DWORD),
            ('Affinity', SIZE_T),
            ('PriorityClass', DWORD),
            ('SchedulingClass', DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            (f'{kind}{unit}Count', ctypes.c_ulonglong)
            for unit in ('Operation', 'Transfer')
            for kind in ('Read', 'Write', 'Other')
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', BasicLimitInformation),
            ('IoInfo', IoCounters),
            ('ProcessMemoryLimit', SIZE_T),
            ('JobMemoryLimit', SIZE_T),
            ('PeakProcessMemoryUsed', SIZE_T),
            ('PeakJobMemoryUsed', SIZE_T),
        ]

    class BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ('TotalUserTime', LARGE),
            ('TotalKernelTime', LARGE),
            ('ThisPeriodTotalUserTime', LARGE),
            ('ThisPeriodTotalKernelTime', LARGE),
            ('TotalPageFaultCount', DWORD),
            ('TotalProcesses', DWORD),
            ('ActiveProcesses', DWORD),
            ('TotalTerminatedProcesses', DWORD),
        ]

    class ProcessIdList(ctypes.Structure):
        _fields_ = [
            ('NumberOfAssignedProcesses', DWORD),
            ('NumberOfProcessIdsInList', DWORD),
            ('ProcessIdList', SIZE_T * _MAX_JOB_PROCESSES),
        ]

    class CompletionPortAssociation(ctypes.Structure):
        _fields_ = [('CompletionKey', LPVOID), ('CompletionPort', HANDLE)]

    def ok(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def set_job_info(job, kind, block):
        ok(kernel32.SetInformationJobObject(job, kind, ctypes.byref(block), ctypes.sizeof(block)))

    def query_job_info(job, kind, block):
        size = ctypes.sizeof(block)
        ok(kernel32.QueryInformationJobObject(job, kind, ctypes.byref(block), size, None))
        return block

    class Api:
        def close(self, value):
            if not kernel32.CloseHandle(value):
                raise _GuardianCloseRejected('guardian_v2_close_rejected')

        def pipe(self, slots):
            ok(kernel32.CreatePipe(ctypes.byref(slots[0]), ctypes.byref(slots[1]), None, 0))

        def slots(self):
            return [HANDLE(), HANDLE()]

        def job(self):
            return ok(kernel32.CreateJobObjectW(None, None))

        def limits(self, job):
            block = ExtendedLimitInformation()
            block.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
            set_job_info(job, _INFO_EXTENDED_LIMITS, block)

        def port(self):
            return ok(kernel32.CreateIoCompletionPort(HANDLE(-1), None, 0, 1))

        def associate(self, job, port):
            set_job_info(job, _INFO_COMPLETION_PORT, CompletionPortAssociation(1, port))

        def message(self, port):
            """(message, key, pid) from the job's port, or None after a 25 ms wait."""
            code, key, value = DWORD(), SIZE_T(), LPVOID()
            got = kernel32.GetQueuedCompletionStatus(
                port, ctypes.byref(code), ctypes.byref(key), ctypes.byref(value), 25
            )
            if got:
                return code.value, key.value, value.value
            if ctypes.get_last_error() != _WAIT_TIMEOUT:
                raise ctypes.WinError(ctypes.get_last_error())
            return None

        def open_observer(self, pid):
            handle = kernel32.OpenProcess(_QUERY_LIMITED_AND_SYNCHRONIZE, False, pid)
            if not handle and ctypes.get_last_error() != _ERROR_INVALID_PARAMETER:
                raise ctypes.WinError(ctypes.get_last_error())
            return handle

        def members(self, job):
            listing = query_job_info(job, _INFO_PROCESS_ID_LIST, ProcessIdList())
            assigned = listing.NumberOfAssignedProcesses
            listed = listing.NumberOfProcessIdsInList
            complete = assigned <= _MAX_JOB_PROCESSES and listed == assigned
            _must(complete, 'guardian_v2_inventory_incomplete')
            return list(listing.ProcessIdList[:listed])

        def accounting(self, job):
            totals = query_job_info(job, _INFO_BASIC_ACCOUNTING, BasicAccountingInformation())
            return totals.TotalProcesses, totals.ActiveProcesses

        def terminate_job(self, job):
            ok(kernel32.TerminateJobObject(job, _JOB_EXIT_CODE))

        def in_job(self, process, job):
            member = BOOL()
            ok(kernel32.IsProcessInJob(process, job, ctypes.byref(member)))
            return bool(member.value)

        def duplicate(self, source, handle, slots, access=None):
            same_access = access is None
            ok(
                kernel32.DuplicateHandle(
                    source,
                    handle,
                    kernel32.GetCurrentProcess(),
                    ctypes.byref(slots[0]),
                    0 if same_access else access,
                    False,
                    _DUPLICATE_SAME_ACCESS if same_access else 0,
                )
            )

    return Api(), debug


class GuardianV2:
    """Owns exactly one worker from before it starts until it is fully gone.

    run() takes a connected, non-inheritable control socket that it owns alone; only fixed
    metadata travels over it. The qualified host duplicates the handles offered here FROM this
    guardian process and then sends `adopted` (the shares stay with the guardian; the worker
    does not call fromshare on them). No private startup data or input may reach the worker
    before `stdio_sealed`. Image authorization relies on the host's durable evidence, not on an
    independent database attestation, and linking the worker's CREATE to it still depends on the
    qualified capture code. `native_drained` does not cover the control socket; `closed` covers
    both. The lock folders must already be private, host-authenticated directories: this class
    checks their ancestry and inherits their ACL, it never sets one up.
    """

    def __init__(
        self,
        policy,
        *,
        image_policy,
        fences,
        launch_nonce,
        invocations,
        timeout=15,
        close_timeout=8,
        lifetime_timeout=300,
    ):
        from improvement_fixed_worker_launch import _policy, _path

        self._policy = _policy(policy)
        _require_fields(image_policy, {'version', 'path', 'sha256'})
        version = image_policy['version']
        _valid(type(version) is int and version == 1, 'guardian_v2_image_policy_invalid')
        _path(image_policy['path'])
        _require_digest(image_policy['sha256'])
        _require_digest(launch_nonce)
        self._check_fences(fences, _path)
        self._check_invocations(invocations, launch_nonce)
        deadlines_ok = _number_within(timeout, 60) and _number_within(close_timeout, 60)
        _valid(deadlines_ok, 'guardian_v2_deadline_invalid')
        _valid(_number_within(lifetime_timeout, 300), 'guardian_v2_lifetime_invalid')

        self._image_policy = dict(image_policy)
        self._fences = list(fences)
        self._invocations = [dict(item) for item in invocations]
        self._nonce = launch_nonce
        self._timeout = timeout
        self._close_timeout = close_timeout
        self._lifetime_timeout = lifetime_timeout
        self._lifetime_deadline = None
        self.state = 'fresh'
        self.closed = False
        self.native_drained = False
        # Native and asyncio state, filled in by run().
        self._api = None
        self._debug = None
        self._loop = None
        self._creator = None
        self._control = None
        self._factory = None
        self._caps = None
        self._job = None
        self._port = None
        self._root_image = None
        self._bootstrap = None
        self._root_error = None
        self._stop = None
        self._held = None
        self._release = None
        # Everything that must be closed or awaited before the guardian may say "drained".
        self._guards = []
        self._markers = []
        self._marker_files = []
        self._pipe_slots = {}
        self._files = []
        self._records = []
        self._tasks = []
        self._handle_states = {}
        self._channels = {}
        self._images = {}
        self._shares = []
        # Job inventory thread.
        self._observer_lock = threading.Lock()
        self._observers = []
        self._births = 0
        self._inventory_error = False
        self._inventory_stop = threading.Event()
        self._inventory_thread = None
        # Tasks.
        self._pending = None
        self._root_task = None
        self._command_task = None
        self._cleanup_task = None
        self._run_task = None
        # Progress flags.
        self._seen_exit = False
        self._root_terminal = False
        self._used = False
        self._stdio_sealed = False
        self._adopted = False
        self._launch_offer_sent = False
        self._drained_sent = False
        self._job_termination_requested = False
        self._root_termination_requested = False
        self._out_sequence = 0
        self._in_sequence = 0
        self._reason = 'completed'
        self._failure = None
        self._cleanup_error = None
        self._root_failure = None

    @staticmethod
    def _check_fences(fences, check_path):
        _valid(type(fences) is list and len(fences) == 2, 'guardian_v2_fences_invalid')
        for lock in fences:
            check_path(lock)
            _valid(lock.endswith('.lock'), 'guardian_v2_fences_invalid')
        _valid(len({lock.casefold() for lock in fences}) == 2, 'guardian_v2_fences_invalid')

    @staticmethod
    def _check_invocations(invocations, launch_nonce):
        """1 to 4 distinct purposes in the fixed order, each with its own never-reused nonce."""
        count_ok = type(invocations) is list and 1 <= len(invocations) <= 4
        _valid(count_ok, 'guardian_v2_invocations_invalid')
        positions = []
        used_nonces = {launch_nonce}
        for entry in invocations:
            _require_fields(entry, {'purpose', 'nonce'})
            purpose = entry['purpose']
            _valid(
                type(purpose) is str and purpose in _PURPOSE_ORDER, 'guardian_v2_purpose_invalid'
            )
            _require_digest(entry['nonce'])
            _valid(entry['nonce'] not in used_nonces, 'guardian_v2_nonce_reused')
            used_nonces.add(entry['nonce'])
            positions.append(_PURPOSE_ORDER.index(purpose))
        _valid(positions == sorted(set(positions)), 'guardian_v2_purpose_order_invalid')

    # -- small ownership helpers ---------------------------------------------------------------

    def _check_creator(self):
        import asyncio

        same_loop = self._loop is asyncio.get_running_loop()
        _must(
            same_loop and self._debug.current_thread() == self._creator,
            'guardian_v2_creator_changed',
        )

    def _spawn(self, coroutine):
        import asyncio

        task = asyncio.create_task(coroutine)
        self._tasks.append(task)
        return task

    def _open_guard(self, path, digest):
        from improvement_native_image import ImageReadGuard

        try:
            guard = ImageReadGuard(path, digest)
        except BaseException as error:
            partial = getattr(error, 'guard', None)
            if partial is not None:
                self._guards.append(partial)  # still owned, so still closed later
            raise
        self._guards.append(guard)
        return guard

    def _release_handle(self, key, handle):
        """Close a handle once; a close whose outcome is unknown can never be retried."""
        previous = self._handle_states.get(key)
        if previous == 'closed':
            return
        _must(previous != 'closing', 'guardian_v2_close_result_unknown')
        self._handle_states[key] = 'closing'
        try:
            self._api.close(handle)
        except _GuardianCloseRejected:
            self._handle_states[key] = 'live'  # a known refusal: still ours, may retry
            raise
        self._handle_states[key] = 'closed'

    @staticmethod
    def _close_share(record):
        state = record['state']
        if state == 'closed':
            return
        sock = record['socket']
        if state == 'lost' or sock.fileno() < 0:
            record['state'] = 'lost'
            raise GuardianV2Error('guardian_v2_share_close_authority_lost')
        try:
            sock.close()
        except BaseException:
            if sock.fileno() < 0:
                record['state'] = 'lost'
            raise
        _must(sock.fileno() < 0, 'guardian_v2_share_close_unproven')
        record['state'] = 'closed'

    def _write_fences(self):
        from improvement_blobs import check_ancestry

        for lock in self._fences:
            folder = fence_directory(lock)
            # The lock's parent is a private folder the host already authenticated; the fence
            # folder inherits its ACL. No business config is read and no ACL tool is spawned in
            # here. This adds no new protection against a hostile filesystem.
            check_ancestry(folder)
            _must(folder.parent.is_dir(), 'guardian_v2_fence_parent_unavailable')
            folder.mkdir(mode=0o700, exist_ok=True)
            check_ancestry(folder)
            fence = folder / f'{self._nonce}.v2.fence'
            handle = fence.open('xb')
            self._markers.append(fence)
            entry = {'file': handle, 'state': 'live'}
            self._marker_files.append(entry)
            handle.write(b'guardian-v2-cleanup-unproven\n')
            handle.flush()
            os.fsync(handle.fileno())
            self._close_marker(entry)

    @staticmethod
    def _close_marker(entry):
        state = entry['state']
        if state == 'closed':
            return
        _must(state not in ('closing', 'lost'), 'guardian_v2_marker_close_unproven')
        entry['state'] = 'closing'
        handle = entry['file']
        try:
            handle.close()
        except OSError:
            entry['state'] = 'lost' if handle.closed else 'live'
            raise
        _must(handle.closed, 'guardian_v2_marker_close_unproven')
        entry['state'] = 'closed'

    # -- job inventory ----------------------------------------------------------------------------

    def _note_new_process(self, key, pid):
        """Called with the observer lock held, for each NEW_PROCESS message of the job."""
        self._births += 1
        if key != 1 or not _is_uint(pid, 32) or self._births > _MAX_JOB_PROCESSES:
            self._inventory_error = True
            return
        # The pid comes only from this job's own kernel message. An observer handle is never
        # used to launch or duplicate anything for the worker.
        handle = self._api.open_observer(pid)
        if not handle:
            return  # already gone (ERROR_INVALID_PARAMETER)
        watched = {'handle': handle, 'pid': pid, 'birth': None}
        self._observers.append(watched)  # owned before any call that can fail
        watched['birth'] = self._debug.birth(handle)
        if self._debug.process_id(handle) != pid or not self._api.in_job(handle, self._job):
            self._inventory_error = True

    def _watch_job(self):
        self._port = self._api.port()
        self._api.associate(self._job, self._port)

        def follow_births():
            try:
                while not self._inventory_stop.is_set():
                    message = self._api.message(self._port)
                    if message is None or message[0] != _MSG_NEW_PROCESS:
                        continue
                    with self._observer_lock:
                        self._note_new_process(message[1], message[2])
            except BaseException:
                self._inventory_error = True

        self._inventory_thread = threading.Thread(
            target=follow_births, name='guardian-v2-inventory', daemon=True
        )
        self._inventory_thread.start()

    # -- the root (worker) process under the debugger -------------------------------------------

    def _check_worker_alive(self):
        caps = self._caps
        process = caps and caps['process_handle']
        proven = bool(
            caps
            and process
            and caps['thread_handle']
            and _is_uint(caps['pid'], 32)
            and _is_uint(caps['birth'])
            and self._debug.process_id(process) == caps['pid']
            and self._debug.birth(process) == caps['birth']
            and not self._debug.wait(process)
            and self._api.in_job(process, self._job)
        )
        _must(proven, 'guardian_v2_source_worker_unproven')

    def _resume_pending(self):
        event = self._pending
        _must(event is not None, 'guardian_v2_pending_missing')
        swallow = event.code != _EV_EXCEPTION or event.data.exception.record.code in _BREAK_CODES
        self._debug.continue_event(event, _DBG_CONTINUE if swallow else _DBG_EXCEPTION_NOT_HANDLED)
        self._pending = None
        if event.code == _EV_EXIT_PROCESS:
            self._seen_exit = True

    def _poll_debug_event(self):
        event = self._debug.next_event()
        if event is None:
            return None
        self._pending = event
        # File handles carried by debug events are ours to close.
        if event.code == _EV_CREATE_PROCESS:
            carried = event.data.create.file
        elif event.code == _EV_LOAD_DLL:
            carried = event.data.dll.file
        else:
            carried = None
        if carried:
            self._files.append(carried)
        _must(event.pid == self._caps['pid'], 'guardian_v2_root_event_mismatch')
        return event

    def _require_raw_root(self):
        caps = self._caps
        known = caps['process_handle'] and caps['thread_handle'] and caps['pid']
        _must(known, 'guardian_v2_raw_root_unknown')

    def _resume_bootstrap(self):
        self._bootstrap = self._debug.resume(self._caps['thread_handle'])
        _must(self._bootstrap == 1, 'guardian_v2_bootstrap_unproven')

    async def _drain_root(self):
        import asyncio

        self._check_creator()
        if not self._caps or (self._seen_exit and self._root_terminal):
            return
        self._require_raw_root()
        if self._bootstrap is None:
            self._resume_bootstrap()
        process = self._caps['process_handle']
        nobody_ended_it = not (
            self._seen_exit or self._job_termination_requested or self._root_termination_requested
        )
        if nobody_ended_it and not self._debug.wait(process):
            self._debug.terminate(process)
            self._root_termination_requested = True
        if self._pending:
            self._resume_pending()
        deadline = self._loop.time() + self._close_timeout
        while not (self._seen_exit and self._debug.wait(process)):
            if not self._seen_exit and self._poll_debug_event() is not None:
                self._resume_pending()
                continue
            _must(self._loop.time() < deadline, 'guardian_v2_root_exit_unproven')
            await asyncio.sleep(_POLL)
        self._root_terminal = True

    def _check_root_create(self, created):
        """The CREATE event must be the very process and thread the factory launched, from the
        pinned runtime executable."""
        caps, debug = self._caps, self._debug
        same_objects = (
            created.file
            and debug.process_id(created.process) == caps['pid']
            and debug.birth(created.process) == caps['birth']
            and debug.thread_id(created.thread) == caps['tid']
            and debug.thread_owner(created.thread) == caps['pid']
            and debug.birth(created.thread, True) == caps['thread_birth']
        )
        _must(same_objects, 'guardian_v2_root_create_unproven')
        seen = self._root_guard.compare_file_handle(int(created.file))
        pinned = self._policy['bootstrap']['runtime']['executable']
        identity = ('sha256', 'volume_serial_64', 'file_id_128')
        pinned_match = seen['matches'] is True and all(
            seen['actual'][k] == pinned[k] for k in identity
        )
        _must(pinned_match, 'guardian_v2_root_image_denied')
        return seen

    async def _hold_root_until_released(self, thread):
        """Keep the root paused at CREATE until the host adopted it; True when told to stop."""
        import asyncio

        self._held.set()
        while not (self._release.is_set() or self._stop.is_set()):
            await asyncio.sleep(_POLL)
        if self._stop.is_set():
            await self._drain_root()
            return True
        _must(self._stdio_sealed, 'guardian_v2_stdio_not_sealed')
        _must(self._debug.suspend(thread) == 0, 'guardian_v2_root_rearm_unproven')
        self._resume_pending()
        _must(self._debug.resume(thread) == 1, 'guardian_v2_root_resume_unproven')
        return False

    async def _pump_root(self):
        import asyncio

        try:
            self._check_creator()
            self._resume_bootstrap()
            while not self._seen_exit:
                if self._stop.is_set():
                    await self._drain_root()
                    return
                event = self._poll_debug_event()
                if event is None:
                    await asyncio.sleep(_POLL)
                elif event.code != _EV_CREATE_PROCESS:
                    self._resume_pending()
                else:
                    _must(self._root_image is None, 'guardian_v2_duplicate_root_create')
                    created = event.data.create
                    self._root_image = self._check_root_create(created)
                    if await self._hold_root_until_released(created.thread):
                        return
            deadline = self._loop.time() + self._close_timeout
            while not self._debug.wait(self._caps['process_handle']):
                _must(self._loop.time() < deadline, 'guardian_v2_root_terminal_unproven')
                await asyncio.sleep(_POLL)
            self._root_terminal = True
        except BaseException as error:
            self._root_failure = error
            self._root_error = 'guardian_v2_root_pump_failed'
            self._reason = 'refused'
            self._stop.set()
            try:
                await self._drain_root()
            except BaseException:
                pass
        finally:
            self._held.set()

    # -- control messages -----------------------------------------------------------------------

    async def _publish(self, kind, **fields):
        self._out_sequence += 1
        header = {
            'version': 2,
            'type': kind,
            'sequence': self._out_sequence,
            'launch_nonce': self._nonce,
            'worker_pid': self._caps['pid'],
            'worker_birth': self._caps['birth'],
        }
        await self._control.send({**header, **fields})

    def _offer_image_channels(self):
        import base64
        import socket
        from improvement_image_channel import ImageMetadataChannel

        worker = (self._caps['pid'], self._caps['birth'])
        for entry in self._invocations:
            purpose = entry['purpose']
            self._check_worker_alive()
            ours, theirs = socket.socketpair()
            our_record = {'socket': ours, 'state': 'live'}
            their_record = {'socket': theirs, 'state': 'live'}
            self._shares.extend((our_record, their_record))
            self._channels[purpose] = ImageMetadataChannel(
                ours,
                role='guardian',
                nonce=entry['nonce'],
                worker_pid=worker[0],
                worker_birth=worker[1],
                timeout=self._timeout,
                close_timeout=self._close_timeout,
            )
            our_record['state'] = 'channel_owned'
            # Shared to the retained original worker incarnation, never to a pid from a receipt.
            their_record['target'] = worker
            shared = theirs.share(worker[0])
            their_record['blob'] = shared
            self._check_worker_alive()
            self._close_share(their_record)
            self._images[purpose] = {
                'purpose': purpose,
                'nonce': entry['nonce'],
                'share': base64.b64encode(shared).decode('ascii'),
                'state': 'fresh',
                'task': None,
                'socket': ours,
                'deadline': None,
            }

    def _make_pipes(self):
        for stream in ('stdin', 'stdout', 'stderr'):
            pair = self._api.slots()
            self._pipe_slots[stream] = pair  # registered before the call can fill it
            self._api.pipe(pair)
        # The worker gets the read end of stdin and the write ends of stdout/stderr.
        return {
            stream: pair[0 if stream == 'stdin' else 1].value
            for stream, pair in self._pipe_slots.items()
        }

    def _host_pipe_ends(self):
        ends = {}
        for stream, pair in self._pipe_slots.items():
            writes = stream == 'stdin'
            ends[stream] = {
                'handle': pair[1 if writes else 0].value,
                'access': _GENERIC_WRITE if writes else _GENERIC_READ,
            }
        return ends

    async def _launch(self):
        import asyncio
        from improvement_fixed_worker_launch import FixedWorkerLaunch

        self._api, self._debug = _guardian_windows()
        self._creator = self._debug.current_thread()
        # A new debugger thread starts with kill-on-exit TRUE. DebugSetProcessKillOnExit needs an
        # existing debug connection, so it is asserted right after creation and before any resume.
        self._write_fences()
        self._job = self._api.job()
        self._api.limits(self._job)
        self._watch_job()  # the port is attached before the first process joins the job
        self._image_guard = self._open_guard(
            self._image_policy['path'], self._image_policy['sha256']
        )
        runtime = self._policy['bootstrap']['runtime']['executable']
        self._root_guard = self._open_guard(runtime['path'], runtime['sha256'])
        worker_stdio = self._make_pipes()
        self._factory = FixedWorkerLaunch(self._policy, job_handle=self._job, stdio=worker_stdio)
        try:
            self._caps = self._factory.launch()
        finally:
            if self._caps is None:
                self._caps = self._factory.capabilities
        self._debug.enable_kill()
        self._root_task = self._spawn(self._pump_root())
        gate = self._spawn(self._held.wait())
        remaining = max(0, self._lifetime_deadline - self._loop.time())
        _, waiting = await asyncio.wait((gate,), timeout=min(self._timeout, remaining))
        held_ok = not waiting and not self._root_error and self._root_image is not None
        _must(held_ok, 'guardian_v2_root_gate_unproven')
        self._offer_image_channels()
        self.state = 'offered'
        await self._publish(
            'launch_offer',
            worker_tid=self._caps['tid'],
            worker_thread_birth=self._caps['thread_birth'],
            process={
                'handle': self._caps['process_handle'],
                'access': _QUERY_LIMITED_AND_SYNCHRONIZE,
            },
            stdio=self._host_pipe_ends(),
            images=[
                {'purpose': item['purpose'], 'nonce': item['nonce'], 'share': item['share']}
                for item in self._images.values()
            ],
            root_image=self._root_image,
            bootstrap_count=self._bootstrap,
        )
        self._launch_offer_sent = True

    def _parse_command(self, value):
        """Validate one host command and return its type; advances the inbound sequence."""
        _valid(type(value) is dict and type(value.get('type')) is str, 'command')
        kind = value['type']
        _valid(kind in ('adopted', 'image_authorize', 'stop'), 'command')
        envelope = {'version', 'type', 'sequence', 'launch_nonce', 'worker_pid', 'worker_birth'}
        authorization = {
            'purpose',
            'nonce',
            'native_pid',
            'native_birth',
            'observation_hash',
            'dispatch_hash',
            'durable_evidence_hash',
            'decision',
        }
        _require_fields(value, envelope | authorization if kind == 'image_authorize' else envelope)
        caps = self._caps
        bound = (
            type(value['version']) is int
            and value['version'] == 2
            and _is_uint(value['sequence'], 63)
            and value['sequence'] == self._in_sequence + 1
            and type(value['launch_nonce']) is str
            and value['launch_nonce'] == self._nonce
            and _is_uint(value['worker_pid'], 32)
            and value['worker_pid'] == caps['pid']
            and _is_uint(value['worker_birth'])
            and value['worker_birth'] == caps['birth']
        )
        _valid(bound, 'binding')
        if kind == 'image_authorize':
            purpose = value['purpose']
            _valid(type(purpose) is str and purpose in self._images, 'purpose')
            for digest_key in (
                'nonce',
                'observation_hash',
                'dispatch_hash',
                'durable_evidence_hash',
            ):
                _require_digest(value[digest_key])
            sane = (
                _is_uint(value['native_pid'], 32)
                and _is_uint(value['native_birth'])
                and type(value['decision']) is str
                and value['decision'] in ('allow', 'deny')
            )
            _valid(sane, 'authorization')
        self._in_sequence = value['sequence']
        return kind

    def _seal_stdio(self):
        _must(self._factory.temporary_duplicates_closed, 'guardian_v2_transient_stdio_live')
        self._close_pipes()
        self._stdio_sealed = True

    def _close_pipes(self):
        for stream, pair in self._pipe_slots.items():
            for position, slot in enumerate(pair):
                if not slot.value:
                    continue
                self._release_handle(('pipe', stream, position), slot.value)
                slot.value = None

    # -- image (native child) checks ------------------------------------------------------------

    def _check_native_objects(self, frame, process, thread):
        debug = self._debug
        native = frame['native_pid']
        proven = (
            debug.process_id(process) == native
            and debug.birth(process) == frame['native_birth']
            and not debug.wait(process)
            and self._api.in_job(process, self._job)
            and debug.thread_owner(thread) == native
            and debug.thread_id(thread) == frame['native_tid']
            and debug.birth(thread, True) == frame['native_thread_birth']
        )
        _must(proven, 'guardian_v2_native_object_unproven')

    async def _observe_image(self, purpose, frame):
        import hashlib

        self._check_worker_alive()
        record = {'purpose': purpose, 'frame': frame, 'slots': {}, 'comparison': None}
        self._records.append(record)
        copies = (
            ('file', 'hfile', None),
            ('process', 'hprocess', _QUERY_LIMITED_AND_SYNCHRONIZE),
            ('thread', 'hthread', _THREAD_QUERY_LIMITED),
        )
        for name, field, access in copies:
            pair = self._api.slots()
            record['slots'][name] = pair  # registered before the duplicate can fill it
            self._api.duplicate(self._caps['process_handle'], frame[field], pair, access)
        owned = {name: pair[0].value for name, pair in record['slots'].items()}
        self._check_native_objects(frame, owned['process'], owned['thread'])
        comparison = self._image_guard.compare_file_handle(owned['file'])
        record['comparison'] = comparison
        observation = {
            'purpose': purpose,
            'nonce': frame['nonce'],
            'native_pid': frame['native_pid'],
            'native_birth': frame['native_birth'],
            'native_tid': frame['native_tid'],
            'native_thread_birth': frame['native_thread_birth'],
            'comparison': comparison,
            'source_worker_incarnation_verified': True,
            'exact_outer_job': True,
            'association_basis': 'qualified_worker_create_capture_and_guardian_object_checks',
        }
        bound = {
            'launch_nonce': self._nonce,
            'worker_pid': self._caps['pid'],
            'worker_birth': self._caps['birth'],
        }
        observation_hash = hashlib.sha256(_canonical({**bound, **observation})).hexdigest()
        self._images[purpose].update(state='held', record=record, observation_hash=observation_hash)
        await self._publish('image_observed', **observation, observation_hash=observation_hash)

    async def _authorize(self, value):
        image = self._images[value['purpose']]
        _must(image['state'] == 'held', 'guardian_v2_authorization_replayed')
        record = image['record']
        frame = record['frame']
        matches = (
            value['nonce'] == image['nonce']
            and value['observation_hash'] == image['observation_hash']
            and value['native_pid'] == frame['native_pid']
            and value['native_birth'] == frame['native_birth']
        )
        _must(matches, 'guardian_v2_authorization_mismatch')
        self._check_worker_alive()
        process = record['slots']['process'][0].value
        still_running = not self._debug.wait(process) and self._api.in_job(process, self._job)
        _must(still_running, 'guardian_v2_authorization_native_terminal')
        self._image_guard.snapshot()
        allowed = value['decision'] == 'allow' and record['comparison']['matches'] is True
        decision = 'allow' if allowed else 'deny'
        # Spent before the send is awaited, so even a half-sent ack can never be reused.
        image['state'] = 'spent'
        image['authorization'] = dict(value)
        await self._channels[value['purpose']].send_ack(decision)
        if not allowed:
            self._reason = 'image_denied'
            self._stop.set()

    # -- main session ---------------------------------------------------------------------------

    def _image_deadline_passed(self, now):
        return any(
            image['state'] in ('fresh', 'held')
            and image['deadline'] is not None
            and now >= image['deadline']
            for image in self._images.values()
        )

    async def _handle_command(self, kind, value):
        """Act on one validated command; True when the session should end."""
        if kind == 'stop':
            self._reason = 'host_stop'
            self._stop.set()
            return True
        if kind == 'adopted':
            _must(not self._adopted and self.state == 'offered', 'guardian_v2_adoption_replayed')
            self._check_worker_alive()
            self._adopted = True
            self._seal_stdio()
            await self._publish('stdio_sealed', all_data_pipes_closed=True)
            self.state = 'running'
            self._release.set()
        elif kind == 'image_authorize':
            _must(self._adopted, 'guardian_v2_authorization_before_adoption')
            await self._authorize(value)
        return self._stop.is_set()

    async def _poll_image_channels(self):
        import select

        for purpose, image in self._images.items():
            idle = self._adopted and image['state'] == 'fresh' and image['task'] is None
            if idle and select.select([image['socket']], [], [], 0)[0]:
                # Readiness reads no bytes and starts no I/O; the channel stays the only reader
                # and closer. Its short deadline starts now, at the first CREATE bytes or EOF,
                # not at some earlier unrelated moment.
                image['deadline'] = min(self._lifetime_deadline, self._loop.time() + self._timeout)
                image['task'] = self._spawn(self._channels[purpose].receive_create())
            reader = image['task']
            if reader is not None and image['state'] == 'fresh' and reader.done():
                await self._observe_image(purpose, reader.result())

    async def _serve_commands(self):
        import asyncio

        adoption_deadline = min(self._lifetime_deadline, self._loop.time() + self._timeout)

        def next_command():
            until = self._lifetime_deadline if self._adopted else adoption_deadline
            return self._spawn(self._control.receive(max(0, until - self._loop.time())))

        self._command_task = next_command()
        while not self._stop.is_set():
            if self._root_task.done():
                self._root_task.result()
                self._stop.set()
                break
            now = self._loop.time()
            adoption_late = now >= adoption_deadline and not self._adopted
            _must(
                now < self._lifetime_deadline and not adoption_late, 'guardian_v2_session_deadline'
            )
            _must(not self._image_deadline_passed(now), 'guardian_v2_image_deadline')
            if self._command_task.done():
                value = self._command_task.result()
                if await self._handle_command(self._parse_command(value), value):
                    break
                self._command_task = next_command()
            await self._poll_image_channels()
            await asyncio.sleep(_POLL)

    # -- teardown -------------------------------------------------------------------------------

    def _job_is_empty(self):
        total, active = self._api.accounting(self._job)
        with self._observer_lock:
            every_birth_seen = not self._inventory_error and self._births == total
            # Lists, not generators: every handle is waited on each round, as before.
            observers_done = all(
                [self._debug.wait(item['handle']) for item in self._observers if item['handle']]
            )
        natives_done = all(
            [
                self._debug.wait(record['slots']['process'][0].value)
                for record in self._records
                if record['slots'].get('process') and record['slots']['process'][0].value
            ]
        )
        return active == 0 and every_birth_seen and observers_done and natives_done

    async def _settle(self, task, failure_code):
        import asyncio

        if not task.done():
            _, waiting = await asyncio.wait((task,), timeout=self._close_timeout)
            if waiting:
                raise GuardianV2Error(failure_code)

    async def _native_cleanup(self):
        import asyncio

        if self.native_drained:
            return
        self._stop.set()
        if self._factory and not self._caps:
            self._caps = self._factory.capabilities
        if self._caps and self._bootstrap is None:
            # The factory can refuse after CreateProcess, before the pump started. Open the debug
            # event gate before ending the job: resuming an initial thread that was already
            # terminated could not establish its suspend count.
            self._check_creator()
            self._require_raw_root()
            self._debug.enable_kill()
            self._resume_bootstrap()
        if self._job and not self._job_termination_requested:
            self._api.terminate_job(self._job)
            self._job_termination_requested = True
        if self._root_task and not self._root_task.done():
            await self._settle(self._root_task, 'guardian_v2_root_pump_unsettled')
            self._root_task.result()
        if self._caps:
            await self._drain_root()
        lost_creation = self._factory and self._factory.created and not self._caps
        _must(not lost_creation, 'guardian_v2_raw_creation_unknown')
        # Debug events of the worker's own children are never continued from here; the worker's
        # death and the outer job ending settle that tree.
        if self._job:
            deadline = self._loop.time() + self._close_timeout
            while not self._job_is_empty():
                _must(self._loop.time() < deadline, 'guardian_v2_job_drain_unproven')
                await asyncio.sleep(0.005)
        for channel in self._channels.values():
            await channel.aclose()
        for record in self._shares:
            if record['state'] != 'channel_owned':
                self._close_share(record)
        for image in self._images.values():
            reader = image['task']
            if reader is None:
                continue
            await self._settle(reader, 'guardian_v2_image_task_unsettled')
            try:
                reader.result()
            except BaseException:
                pass
        for record in self._records:
            for name, pair in record['slots'].items():
                if pair[0].value:
                    self._release_handle(('native', id(record), name), pair[0].value)
                    pair[0].value = None
        while self._files:
            key = ('event_file', id(self._files), len(self._files))
            self._release_handle(key, self._files[-1])
            self._files.pop()
        # Every async image operation has settled; only now may the source guards go.
        self._close_pipes()
        if self._factory:
            self._factory.close()
        if self._inventory_thread:
            self._inventory_stop.set()
            self._inventory_thread.join(0.2)
            _must(not self._inventory_thread.is_alive(), 'guardian_v2_inventory_thread_unsettled')
        for position, watched in enumerate(self._observers):
            if watched['handle']:
                self._release_handle(('observer', position), watched['handle'])
                watched['handle'] = None
        if self._port:
            self._release_handle(('port',), self._port)
            self._port = None
        if self._job:
            self._release_handle(('job',), self._job)
            self._job = None
        while self._guards:
            self._guards[-1].close()
            self._guards.pop()
        for entry in self._marker_files:
            self._close_marker(entry)
        while self._markers:
            self._markers[-1].unlink(missing_ok=True)
            self._markers.pop()
        self.native_drained = True

    async def _cleanup(self):
        import asyncio

        await self._native_cleanup()
        # Also a fromshare socket the entry point kept when building the control object failed.
        for record in self._shares:
            if record['state'] != 'channel_owned':
                self._close_share(record)
        # `drained` speaks of native ownership only. It is sent while the control socket is still
        # ours; then the socket closes and its real, uncancelled I/O is awaited.
        control = self._control
        if control and self._launch_offer_sent and not control.poisoned and not self._drained_sent:
            try:
                await self._publish(
                    'drained',
                    root_terminal=self._root_terminal,
                    debug_exit=self._seen_exit,
                    job_active=0,
                    guards_closed=True,
                    reason=self._reason,
                )
                self._drained_sent = True
            except BaseException:
                pass
        if control:
            await control.close(self._close_timeout)
        # Every task this owner started, not only the ones doing socket I/O.
        unfinished = [task for task in self._tasks if not task.done()]
        if unfinished:
            _, unfinished = await asyncio.wait(unfinished, timeout=self._close_timeout)
            _must(not unfinished, 'guardian_v2_tasks_unsettled')
        for task in self._tasks:
            try:
                task.result()
            except BaseException:
                pass
        self.closed = True
        self.state = 'closed'
        _V2_RETAINED.discard(self)

    def _keep_after_failure(self):
        _V2_RETAINED.add(self)
        return GuardianV2CleanupError(self)

    async def aclose(self):
        import asyncio

        if self.closed:
            return
        if self._loop is None:
            # Never ran: nothing native was ever created.
            self.closed = True
            self.state = 'closed'
            self.native_drained = True
            return
        if self._debug:
            self._check_creator()
        elif self._loop is not asyncio.get_running_loop():
            raise GuardianV2Error('guardian_v2_loop_changed')
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup())
        cleanup = self._cleanup_task
        interrupted = False
        # A cancellation of the caller must not abandon the cleanup halfway.
        while True:
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
                if not cleanup.done():
                    continue
                try:
                    cleanup.result()
                except BaseException:
                    raise self._keep_after_failure() from None
            except BaseException as error:
                self._cleanup_error = error
                raise self._keep_after_failure() from None
            break
        if interrupted:
            raise asyncio.CancelledError

    async def run(self, owned_control_socket):
        import asyncio

        _must(not self.closed and not self._used, 'guardian_v2_once_only')
        self._used = True
        self._loop = asyncio.get_running_loop()
        self._run_task = asyncio.current_task()
        self._lifetime_deadline = self._loop.time() + self._lifetime_timeout
        self._stop = asyncio.Event()
        self._held = asyncio.Event()
        self._release = asyncio.Event()
        interrupted = False
        try:
            self._control = _GuardianControl(owned_control_socket, self._timeout)
            await self._launch()
            await self._serve_commands()
        except asyncio.CancelledError:
            interrupted = True
            self._reason = 'cancelled'
        except BaseException as error:
            self._failure = error  # kept privately; never echoed to the peer
            self._reason = 'refused'
        finally:
            await self.aclose()
        if interrupted:
            raise asyncio.CancelledError


_STARTUP_FIELDS = frozenset(
    {
        'version',
        'type',
        'control_share',
        'policy',
        'image_policy',
        'fences',
        'launch_nonce',
        'invocations',
        'timeout',
        'close_timeout',
        'lifetime_timeout',
    }
)
_OWNER_OPTIONS = (
    'image_policy',
    'fences',
    'launch_nonce',
    'invocations',
    'timeout',
    'close_timeout',
    'lifetime_timeout',
)


def _share_blob_ok(text):
    import base64

    blob = base64.b64decode(text, validate=True)
    return 0 < len(blob) <= 4096 and base64.b64encode(blob).decode('ascii') == text


def validate_guardian_startup2(packet):
    """Check the host's startup metadata; a shared socket alone authenticates no host."""
    _require_fields(packet, _STARTUP_FIELDS)
    header_ok = (
        type(packet['version']) is int
        and packet['version'] == 2
        and type(packet['type']) is str
        and packet['type'] == 'guardian_startup2'
        and type(packet['control_share']) is str
        and 0 < len(packet['control_share']) <= 8192
    )
    _valid(header_ok, 'guardian_v2_startup_invalid')
    try:
        share_ok = _share_blob_ok(packet['control_share'])
    except (ValueError, UnicodeError):
        share_ok = False
    _valid(share_ok, 'guardian_v2_startup_invalid')
    # Building an owner runs every option check without touching anything native.
    GuardianV2(packet['policy'], **{name: packet[name] for name in _OWNER_OPTIONS})
    return json.loads(_canonical(packet))


_STARTUP_LIMIT = 2 * 1024 * 1024
_QUOTE, _BACKSLASH = ord('"'), ord('\\')
_OPENERS, _CLOSERS = (ord('{'), ord('[')), (ord('}'), ord(']'))


def _shallow_ascii_json(raw):
    """True when `raw` is ASCII with balanced brackets nested at most 12 deep (strings skipped)."""
    in_string = after_backslash = False
    depth = 0
    for byte in raw:
        if byte > 127:
            return False
        if in_string:
            if after_backslash:
                after_backslash = False
            elif byte == _BACKSLASH:
                after_backslash = True
            elif byte == _QUOTE:
                in_string = False
        elif byte == _QUOTE:
            in_string = True
        elif byte in _OPENERS:
            depth += 1
            if depth > 12:
                return False
        elif byte in _CLOSERS:
            depth -= 1
            if depth < 0:
                return False
    return not in_string and depth == 0


def read_guardian_startup2(stream):
    """Read one canonical ASCII JSON line of at most 2 MiB, nested at most 12 deep, no duplicate
    keys."""
    line = stream.readline(_STARTUP_LIMIT + 1)
    framed = type(line) is bytes and len(line) <= _STARTUP_LIMIT and line.endswith(b'\n')
    _valid(framed, 'guardian_v2_startup_invalid')
    body = line[:-1]
    _valid(_shallow_ascii_json(body), 'guardian_v2_startup_invalid')
    try:
        return validate_guardian_startup2(_strict_loads(body, allow_floats=True))
    except (ValueError, TypeError, RecursionError):
        raise ValueError('guardian_v2_startup_invalid') from None


async def serve_guardian_startup2(packet):
    """Adopt the host's shared control socket and run the guardian; no worker input here.

    If cleanup fails the owner is retained for as long as this process lives; if the process
    then exits, the durable fences stay so that recovery remains blocked.
    """
    import base64
    import socket

    packet = validate_guardian_startup2(packet)
    owner = GuardianV2(packet['policy'], **{name: packet[name] for name in _OWNER_OPTIONS})
    sock = socket.fromshare(base64.b64decode(packet['control_share'], validate=True))
    owner._startup_socket = sock  # owned from this moment, even if adoption fails
    try:
        await owner.run(sock)
    finally:
        if owner._control is None:
            # The control object never took the socket over, so close it here.
            record = {'socket': sock, 'state': 'live'}
            owner._shares.append(record)
            try:
                owner._close_share(record)
            except BaseException:
                owner.closed = False
                owner.state = 'closing'
                owner._cleanup_task = None
                raise owner._keep_after_failure() from None


def guardian_main():
    """Entry point: read one startup line; anything that is not a v2 packet takes the legacy path."""
    import asyncio
    import io

    line = sys.stdin.buffer.readline(_STARTUP_LIMIT + 1)
    try:
        packet = read_guardian_startup2(io.BytesIO(line))
    except ValueError:
        if len(line) > 32768:
            raise ValueError('native_lifetime_request_invalid') from None
        packet = json.loads(line)  # legacy parsing, duplicates and all, exactly as before
        if type(packet) is dict and type(packet.get('version')) is int and packet['version'] == 2:
            raise ValueError('guardian_v2_startup_invalid') from None
        if type(packet) is not dict or set(packet) != {'pid', 'locks', 'suspended'}:
            raise ValueError('native_lifetime_request_invalid') from None
        supervise(packet)
        return
    asyncio.run(serve_guardian_startup2(packet))


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    guardian_main()
