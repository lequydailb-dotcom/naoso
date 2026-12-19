"""Start the fixed guardian worker suspended, already inside its job object.

The job is attached through CreateProcessW's attribute list, so the child is never outside the
job, not even for an instant. Nothing here installs a consumer or a qualification. The host has to
authenticate this file and the whole declared bootstrap manifest itself; matching hashes alone do
not grant anything. While the launch runs, the guardian keeps its borrowed job and pipe handles
from being used concurrently. Draining the job, the debug session and any descendants is the
guardian's job alone, as is sealing its ORIGINAL pipe copies before private host input arrives.
This owner only closes the duplicates it made and the pins it declared. No SDK, account, model,
free-form argv or environment, and no socket handle ever reaches this code.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from functools import cache
from pathlib import Path, PureWindowsPath

from improvement_native_bootstrap import (
    _canonical,
    _load_guard_type,
    _runtime_paths,
    validate_bootstrap_manifest,
)

# CreateProcessW creation flags, spelled out.
_CREATE_NO_WINDOW = 0x08000000
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_SUSPENDED = 0x00000004
_DEBUG_ONLY_THIS_PROCESS = 0x00000002
_CREATION_FLAGS = (
    _CREATE_NO_WINDOW
    | _EXTENDED_STARTUPINFO_PRESENT
    | _CREATE_UNICODE_ENVIRONMENT
    | _CREATE_SUSPENDED
    | _DEBUG_ONLY_THIS_PROCESS
)
_ATTRIBUTE_JOB_LIST = 0x0002000D
_ATTRIBUTE_HANDLE_LIST = 0x00020002
_STARTF_USESTDHANDLES = 0x100
_JOB_INFO_EXTENDED_LIMITS = 9
_JOB_INFO_BASIC_ACCOUNTING = 1
_JOB_KILL_ON_CLOSE_ONLY = 0x2000
_FILE_TYPE_PIPE = 3
_DUPLICATE_SAME_ACCESS = 2
_WAIT_SIGNALLED = 0
_WAIT_TIMED_OUT = 258
_LONGEST_WINDOWS_PATH = 32766
_STDIO_ORDER = ('stdin', 'stdout', 'stderr')

# Owners whose launch or close failed. Keeping them referenced means a failure never lets the
# garbage collector drop handles whose state is not proven.
_UNRESOLVED_OWNERS = set()


def _refuse():
    raise ValueError('invalid_fixed_worker_launch')


def _require_exact_keys(value, expected):
    if type(value) is not dict:
        _refuse()
    if any(type(key) is not str for key in value) or set(value) != expected:
        _refuse()


def _path(value):
    """Accept only a plain absolute drive-letter Windows path that is already in normal form."""
    if type(value) is not str or not value or len(value) > _LONGEST_WINDOWS_PATH:
        _refuse()
    # A surrogate code point cannot be encoded for the wide-character Windows API.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        _refuse()
    windows_path = PureWindowsPath(value)
    if not windows_path.is_absolute() or str(windows_path) != value:
        _refuse()
    if re.fullmatch('[A-Za-z]:', windows_path.drive) is None:
        _refuse()
    if re.search(r'[\x00-\x1f<>"|?*:]', value[2:]):
        _refuse()
    for segment in windows_path.parts[1:]:
        if segment in ('.', '..') or segment.endswith((' ', '.')):
            _refuse()


def _require_handle(value):
    if type(value) is not int or not 0 < value < 2**64 - 1:
        _refuse()


def _declared_paths(bootstrap):
    """Every filesystem path a bootstrap manifest names, collected before any is checked."""
    runtime_paths = [runtime_pin['path'] for runtime_pin in bootstrap['runtime'].values()]
    return (bootstrap['source']['root'], bootstrap['imports']['site_packages'], *runtime_paths)


def _policy(value):
    _require_exact_keys(value, {'version', 'bootstrap', 'scratch'})
    if not (type(value['version']) is int and value['version'] == 1):
        _refuse()
    _path(value['scratch'])
    checked = validate_bootstrap_manifest(value['bootstrap'])
    if checked['entrypoint'] not in ('trial', 'operation'):
        _refuse()
    for declared in _declared_paths(checked):
        _path(declared)
    # The canonical copy below turns str subclasses into plain str, so the caller's own values
    # are checked as well, while their real types are still visible.
    for declared in _declared_paths(value['bootstrap']):
        _path(declared)
    normalised = {'version': 1, 'bootstrap': checked, 'scratch': value['scratch']}
    return json.loads(_canonical(normalised))


class FixedWorkerLaunchError(OSError):
    """A refusal the owner can retry after cleanup; the message carries no private dispatch data."""

    def __init__(self, launch_owner):
        super().__init__('fixed_worker_launch_unproven')
        self.owner = launch_owner


class _NativeCloseRejected(OSError):
    """Raised only once CloseHandle really returned FALSE."""


def _structures(ctypes, wintypes):
    """ctypes layouts of the Win32 structures the launch reads or fills."""
    handle, pointer = wintypes.HANDLE, ctypes.c_void_p

    class StartupInfo(ctypes.Structure):  # STARTUPINFOW
        _fields_ = [
            ('size', wintypes.DWORD),
            ('reserved_text', wintypes.LPWSTR),
            ('desktop_name', wintypes.LPWSTR),
            ('window_title', wintypes.LPWSTR),
            ('left', wintypes.DWORD),
            ('top', wintypes.DWORD),
            ('pixel_width', wintypes.DWORD),
            ('pixel_height', wintypes.DWORD),
            ('columns', wintypes.DWORD),
            ('rows', wintypes.DWORD),
            ('fill_attribute', wintypes.DWORD),
            ('use_flags', wintypes.DWORD),
            ('show_window', wintypes.WORD),
            ('reserved_count', wintypes.WORD),
            ('reserved_bytes', pointer),
            ('input_handle', handle),
            ('output_handle', handle),
            ('error_handle', handle),
        ]

    class StartupInfoEx(ctypes.Structure):  # STARTUPINFOEXW
        _fields_ = [('base', StartupInfo), ('attribute_list', pointer)]

    class ProcessInformation(ctypes.Structure):  # PROCESS_INFORMATION
        _fields_ = [
            ('process_handle', handle),
            ('thread_handle', handle),
            ('process_id', wintypes.DWORD),
            ('thread_id', wintypes.DWORD),
        ]

    class JobBasicLimits(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [
            ('per_process_user_time', ctypes.c_longlong),
            ('per_job_user_time', ctypes.c_longlong),
            ('limit_flags', wintypes.DWORD),
            ('minimum_working_set', ctypes.c_size_t),
            ('maximum_working_set', ctypes.c_size_t),
            ('active_process_limit', wintypes.DWORD),
            ('affinity_mask', ctypes.c_size_t),
            ('priority_class', wintypes.DWORD),
            ('scheduling_class', wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):  # IO_COUNTERS: six 64-bit counters
        _fields_ = [
            (counter, ctypes.c_ulonglong)
            for counter in (
                'read_operations',
                'write_operations',
                'other_operations',
                'read_bytes',
                'write_bytes',
                'other_bytes',
            )
        ]

    class JobExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ('limits', JobBasicLimits),
            ('io_counters', IoCounters),
            ('process_memory_limit', ctypes.c_size_t),
            ('job_memory_limit', ctypes.c_size_t),
            ('peak_process_memory', ctypes.c_size_t),
            ('peak_job_memory', ctypes.c_size_t),
        ]

    class JobAccounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        _fields_ = [
            ('total_user_time', ctypes.c_longlong),
            ('total_kernel_time', ctypes.c_longlong),
            ('period_user_time', ctypes.c_longlong),
            ('period_kernel_time', ctypes.c_longlong),
            ('page_faults', wintypes.DWORD),
            ('process_count', wintypes.DWORD),
            ('active_processes', wintypes.DWORD),
            ('terminated_processes', wintypes.DWORD),
        ]

    class ObjectBasicInfo(ctypes.Structure):  # PUBLIC_OBJECT_BASIC_INFORMATION
        _fields_ = [
            ('attributes', wintypes.ULONG),
            ('granted_access', wintypes.ULONG),
            ('handle_count', wintypes.ULONG),
            ('pointer_count', wintypes.ULONG),
            ('reserved', wintypes.ULONG * 10),
        ]

    return (
        StartupInfo,
        StartupInfoEx,
        ProcessInformation,
        JobExtendedLimits,
        JobAccounting,
        ObjectBasicInfo,
    )


def _bind_kernel(ctypes, wintypes, kernel32, startup_ex, process_information):
    handle, pointer, dword, ok = wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL
    filetime_out = ctypes.POINTER(wintypes.FILETIME)
    signatures = {
        'GetCurrentProcess': ([], handle),
        'GetHandleInformation': ([handle, ctypes.POINTER(dword)], ok),
        'GetFileType': ([handle], dword),
        'DuplicateHandle': (
            [handle, handle, handle, ctypes.POINTER(handle), dword, ok, dword],
            ok,
        ),
        'CloseHandle': ([handle], ok),
        'QueryInformationJobObject': (
            [handle, ctypes.c_int, pointer, dword, ctypes.POINTER(dword)],
            ok,
        ),
        'IsProcessInJob': ([handle, handle, ctypes.POINTER(ok)], ok),
        'InitializeProcThreadAttributeList': (
            [pointer, dword, dword, ctypes.POINTER(ctypes.c_size_t)],
            ok,
        ),
        'UpdateProcThreadAttribute': (
            [pointer, dword, ctypes.c_size_t, pointer, ctypes.c_size_t, pointer, pointer],
            ok,
        ),
        'DeleteProcThreadAttributeList': ([pointer], None),
        'CreateProcessW': (
            [
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                pointer,
                pointer,
                ok,
                dword,
                pointer,
                wintypes.LPCWSTR,
                ctypes.POINTER(startup_ex),
                ctypes.POINTER(process_information),
            ],
            ok,
        ),
        'WaitForSingleObject': ([handle, dword], dword),
        'GetWindowsDirectoryW': ([wintypes.LPWSTR, wintypes.UINT], wintypes.UINT),
        'GetProcessTimes': ([handle, filetime_out, filetime_out, filetime_out, filetime_out], ok),
        'GetThreadTimes': ([handle, filetime_out, filetime_out, filetime_out, filetime_out], ok),
    }
    for function_name, (parameters, returns) in signatures.items():
        bound = getattr(kernel32, function_name)
        bound.argtypes = parameters
        bound.restype = returns


@cache
def _backend():
    if os.name != 'nt':
        raise OSError('fixed_worker_windows_required')
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(wintypes.DWORD) != 4 or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise OSError('fixed_worker_abi_unsupported')
    (
        StartupInfo,
        StartupInfoEx,
        ProcessInformation,
        JobExtendedLimits,
        JobAccounting,
        ObjectBasicInfo,
    ) = _structures(ctypes, wintypes)
    expected_sizes = ((StartupInfo, 104), (StartupInfoEx, 112), (ProcessInformation, 24))
    if any(ctypes.sizeof(layout) != size for layout, size in expected_sizes):
        raise OSError('fixed_worker_layout_unsupported')
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    ntdll = ctypes.WinDLL('ntdll')
    _bind_kernel(ctypes, wintypes, kernel32, StartupInfoEx, ProcessInformation)
    ntdll.NtQueryObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryObject.restype = wintypes.LONG

    def succeeded(result):
        if result:
            return result
        raise ctypes.WinError(ctypes.get_last_error())

    class AttributeList:
        """One PROC_THREAD_ATTRIBUTE_LIST holding the job and the three inheritable handles.

        'initializing' and 'deleting' mean a native call was interrupted midway: the list's real
        state is unknown and it must not be touched again."""

        def __init__(self):
            self.phase = 'empty'
            self.buffer = None
            self.jobs = None
            self.handles = None

        @property
        def live(self):
            return self.phase in ('initializing', 'live', 'deleting')

        def prepare(self, job_handle, inheritable):
            # Both arrays must outlive the list, so they hang off this object.
            self.jobs, self.handles = (
                (wintypes.HANDLE * 1)(job_handle),
                (wintypes.HANDLE * 3)(*inheritable),
            )
            needed = ctypes.c_size_t()
            kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(needed))
            if not 0 < needed.value < 65536:
                raise OSError('fixed_worker_attributes_invalid')
            self.buffer = ctypes.create_string_buffer(needed.value)
            self.phase = 'initializing'
            done = kernel32.InitializeProcThreadAttributeList(
                self.buffer, 2, 0, ctypes.byref(needed)
            )
            if not done:
                self.phase = 'empty'
                succeeded(done)
            self.phase = 'live'
            for attribute, array in (
                (_ATTRIBUTE_JOB_LIST, self.jobs),
                (_ATTRIBUTE_HANDLE_LIST, self.handles),
            ):
                succeeded(
                    kernel32.UpdateProcThreadAttribute(
                        self.buffer, 0, attribute, array, ctypes.sizeof(array), None, None
                    )
                )

        def close(self):
            if self.phase == 'initializing' or self.phase == 'deleting':
                raise OSError('fixed_worker_attribute_state_unknown')
            if self.phase != 'live':
                return
            self.phase = 'deleting'
            kernel32.DeleteProcThreadAttributeList(self.buffer)
            self.phase = 'closed'

    class Win32Calls:
        """Thin wrappers over the Win32 calls; tests patch these methods one by one."""

        def close(self, owned_handle):
            if not kernel32.CloseHandle(owned_handle):
                raise _NativeCloseRejected('fixed_worker_native_close_rejected')

        def handle_flags(self, target):
            flags = wintypes.DWORD()
            succeeded(kernel32.GetHandleInformation(target, ctypes.byref(flags)))
            return flags.value

        def job(self, job_handle):
            if self.handle_flags(job_handle) != 0:
                raise OSError('fixed_worker_job_flags_invalid')
            limits = JobExtendedLimits()
            accounting = JobAccounting()
            for info_class, target in (
                (_JOB_INFO_EXTENDED_LIMITS, limits),
                (_JOB_INFO_BASIC_ACCOUNTING, accounting),
            ):
                succeeded(
                    kernel32.QueryInformationJobObject(
                        job_handle, info_class, ctypes.byref(target), ctypes.sizeof(target), None
                    )
                )
            kill_only = limits.limits.limit_flags == _JOB_KILL_ON_CLOSE_ONLY
            empty = not accounting.active_processes and not accounting.process_count
            if not (kill_only and empty):
                raise OSError('fixed_worker_job_not_empty_or_kill_only')

        def pipe(self, pipe_handle, *, read):
            self.handle_flags(pipe_handle)
            if kernel32.GetFileType(pipe_handle) != _FILE_TYPE_PIPE:
                raise OSError('fixed_worker_pipe_required')
            info = ObjectBasicInfo()
            returned = wintypes.ULONG()
            status = ntdll.NtQueryObject(
                pipe_handle, 0, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(returned)
            )
            wanted_access = 1 if read else 2
            if status or returned.value != ctypes.sizeof(info):
                raise OSError('fixed_worker_pipe_access_invalid')
            if not info.granted_access & wanted_access:
                raise OSError('fixed_worker_pipe_access_invalid')

        def handle_slot(self):
            return wintypes.HANDLE()

        def duplicate(self, source, slot):
            this_process = kernel32.GetCurrentProcess()
            succeeded(
                kernel32.DuplicateHandle(
                    this_process,
                    source,
                    this_process,
                    ctypes.byref(slot),
                    0,
                    True,
                    _DUPLICATE_SAME_ACCESS,
                )
            )

        def attribute_storage(self):
            return AttributeList()

        def attributes(self, job_handle, inheritable, storage):
            storage.prepare(job_handle, inheritable)

        def environment(self, scratch_dir):
            directory = ctypes.create_unicode_buffer(32768)
            length = kernel32.GetWindowsDirectoryW(directory, len(directory))
            if length <= 0 or length >= len(directory):
                raise OSError('fixed_worker_windows_directory_invalid')
            windows = directory.value
            variables = dict.fromkeys(
                ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP'), scratch_dir
            )
            variables['SYSTEMROOT'] = variables['WINDIR'] = windows
            variables['PATH'] = f'{Path(windows) / "System32"};{windows}'
            block = ''.join(f'{name}={variables[name]}\0' for name in sorted(variables))
            return ctypes.create_unicode_buffer(block + '\0')

        def create(
            self,
            program,
            command_line,
            working_dir,
            env_block,
            attribute_list,
            std_handles,
            process_out,
        ):
            startup = StartupInfoEx()
            startup.base.size = ctypes.sizeof(startup)
            startup.base.use_flags = _STARTF_USESTDHANDLES
            (
                startup.base.input_handle,
                startup.base.output_handle,
                startup.base.error_handle,
            ) = std_handles
            startup.attribute_list = ctypes.cast(attribute_list.buffer, ctypes.c_void_p)
            writable_command = ctypes.create_unicode_buffer(command_line)
            succeeded(
                kernel32.CreateProcessW(
                    program,
                    writable_command,
                    None,
                    None,
                    True,
                    _CREATION_FLAGS,
                    env_block,
                    working_dir,
                    ctypes.byref(startup),
                    ctypes.byref(process_out),
                )
            )

        def process_info(self):
            return ProcessInformation()

        def in_job(self, process_handle, job_handle):
            member = wintypes.BOOL()
            succeeded(kernel32.IsProcessInJob(process_handle, job_handle, ctypes.byref(member)))
            return bool(member.value)

        def birth(self, target, thread=False):
            created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
            reader = kernel32.GetThreadTimes if thread else kernel32.GetProcessTimes
            succeeded(
                reader(
                    target,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                )
            )
            return (created.dwHighDateTime << 32) | created.dwLowDateTime

        def terminal(self, process_handle):
            outcome = kernel32.WaitForSingleObject(process_handle, 0)
            if outcome == _WAIT_SIGNALLED:
                return True
            if outcome == _WAIT_TIMED_OUT:
                return False
            raise OSError('fixed_worker_exit_unproven')

    return Win32Calls()


def _bootstrap_command(executable, source_root):
    entry = str(Path(source_root) / 'improvement_native_bootstrap.py')
    command = subprocess.list2cmdline([executable, '-I', '-S', '-B', entry])
    if len(command.encode('utf-16-le')) // 2 > _LONGEST_WINDOWS_PATH:
        raise OSError('fixed_worker_command_too_long')
    return command


class FixedWorkerLaunch:
    """Owner of one fixed root process, created suspended. It never resumes, kills or pumps it.

    Inputs: `policy` must be exactly {version: 1, bootstrap: <validated declared manifest>,
    scratch}; `job_handle` and `stdio` ({stdin, stdout, stderr}) are live handles lent by the
    caller; `metadata` is None or an empty dict (Windows sockets go through later socket sharing,
    never through here).

    `launch()` returns a new capabilities dict, also readable as `capabilities`, with
    process_handle, thread_handle, pid, tid, birth and thread_birth. Those handles stay owned
    here and a consumer must not close them; nothing is handed to Popen.
    `temporary_duplicates_closed` speaks only for OUR duplicates. Sealing every original data pipe
    before private host input, and holding the source guards through the full job drain, remain
    the guardian's duty. `close()` checks that the root exited, not that the debug session or the
    job went quiet.

    Every failure raises an error whose `.owner` is this object. Retry cleanup only after the
    guardian has proven the root, debug and descendant processes terminal. No finalizer covers for
    a leaked or unknown handle, and a handle already closed may show as None. An interrupted
    Initialize/Delete, or a native close whose outcome is unclear, stays unproven: keeping the
    owner alive is not permission to retry blindly."""

    def __init__(self, policy, *, job_handle, stdio, metadata=None):
        self._spec = _policy(policy)
        _require_handle(job_handle)
        _require_exact_keys(stdio, set(_STDIO_ORDER))
        for borrowed in stdio.values():
            _require_handle(borrowed)
        if len({job_handle, *stdio.values()}) != 1 + len(_STDIO_ORDER):
            _refuse()
        if metadata is not None and not (type(metadata) is dict and not metadata):
            _refuse()
        self._job = job_handle
        self._stdio = dict(stdio)
        self._api = None
        self._attributes = None
        self._process = None
        self._guards = []
        self._open_readers = []
        self._dup_slots = []
        self._close_states = {}
        self._birth = None
        self._thread_birth = None
        self._launched = False
        self._closed = False
        self._closing = False
        self._root_exit_proven = False
        self._creation_unclear = False
        self.created = False
        self.temporary_duplicates_closed = False

    def _unproven(self):
        _UNRESOLVED_OWNERS.add(self)
        return FixedWorkerLaunchError(self)

    def _root_handle(self, which):
        already_closed = self._close_states.get(('root', which)) == 'closed'
        return None if already_closed else getattr(self._process, f'{which}_handle')

    @property
    def capabilities(self):
        if self._closed or not self.created:
            return None
        return {
            'process_handle': self._root_handle('process'),
            'thread_handle': self._root_handle('thread'),
            'pid': self._process.process_id,
            'tid': self._process.thread_id,
            'birth': self._birth,
            'thread_birth': self._thread_birth,
        }

    def _hold_guard(self, guard_type, path, digest):
        try:
            opened = guard_type(path, digest)
        except BaseException as error:
            # A guard that opened part of its handles before failing still has to be closed.
            half_open = getattr(error, 'guard', None)
            if half_open is not None:
                self._guards.append(half_open)
            raise
        self._guards.append(opened)
        return opened

    def _pin_runtime(self, kind, runtime_pin, get_os_handle):
        guard = self._hold_guard(kind, runtime_pin['path'], runtime_pin['sha256'])
        reader = open(runtime_pin['path'], 'rb')
        self._open_readers.append(reader)
        report = guard.compare_file_handle(get_os_handle(reader.fileno()))
        identity_fields = ('sha256', 'volume_serial_64', 'file_id_128')
        same_file = report['matches'] is True and all(
            report['actual'][field] == runtime_pin[field] for field in identity_fields
        )
        if not same_file:
            raise OSError('fixed_worker_runtime_identity_invalid')
        reader.close()
        self._open_readers.pop()

    def _pin_sources(self):
        import msvcrt

        bootstrap = self._spec['bootstrap']
        running = _runtime_paths()
        for name, runtime_pin in bootstrap['runtime'].items():
            if os.path.normcase(running[name]) != os.path.normcase(runtime_pin['path']):
                raise OSError('fixed_worker_direct_base_runtime_required')
        source_root = Path(bootstrap['source']['root'])
        packages_root = Path(bootstrap['imports']['site_packages'])
        kind = _load_guard_type(source_root, bootstrap['source']['files'])
        for runtime_pin in bootstrap['runtime'].values():
            self._pin_runtime(kind, runtime_pin, msvcrt.get_osfhandle)
        for base, files in (
            (source_root, bootstrap['source']['files']),
            (packages_root, bootstrap['imports']['files']),
        ):
            for relative, digest in files.items():
                self._hold_guard(kind, base.joinpath(*relative.split('/')), digest)
        if not Path(self._spec['scratch']).is_dir():
            raise OSError('fixed_worker_scratch_unavailable')

    def _close_owned_handle(self, key, native_handle):
        states = self._close_states
        known = states.get(key, 'live')
        if known == 'closing':
            raise OSError('fixed_worker_close_result_unknown')
        if known == 'closed':
            return
        if not native_handle:
            states[key] = 'closed'
            return
        states[key] = 'closing'
        try:
            self._api.close(native_handle)
        except _NativeCloseRejected:
            # CloseHandle said FALSE, which is documented: we still own the handle. Any other
            # exception (even an OSError raised after a native success) leaves 'closing' in
            # place, because the outcome is unknown and must not be retried.
            states[key] = 'live'
            raise
        states[key] = 'closed'

    def _close_duplicates(self):
        while self._dup_slots:
            newest = self._dup_slots[-1]
            self._close_owned_handle(('duplicate', id(newest)), newest.value)
            self._dup_slots.pop()

    def _process_fully_known(self):
        info = self._process
        return all((info.process_handle, info.thread_handle, info.process_id, info.thread_id))

    def _record_creation(self) -> bool:
        """Note that a root process exists. False when CreateProcessW filled the structure only
        partly, which makes every later cleanup step unprovable."""
        self.created = True
        if self._process_fully_known():
            return True
        self._creation_unclear = True
        return False

    def _create_root(self):
        api = self._api
        api.job(self._job)
        for stream in _STDIO_ORDER:
            api.pipe(self._stdio[stream], read=stream == 'stdin')
        self._pin_sources()
        for stream in _STDIO_ORDER:
            slot = api.handle_slot()
            self._dup_slots.append(slot)
            api.duplicate(self._stdio[stream], slot)
        inheritable = [slot.value for slot in self._dup_slots]
        self._attributes = api.attribute_storage()
        api.attributes(self._job, inheritable, self._attributes)
        bootstrap = self._spec['bootstrap']
        source_root = bootstrap['source']['root']
        executable = bootstrap['runtime']['executable']['path']
        command = _bootstrap_command(executable, source_root)
        environment = api.environment(self._spec['scratch'])
        self._process = api.process_info()
        api.create(
            executable,
            command,
            source_root,
            environment,
            self._attributes,
            inheritable,
            self._process,
        )

    def launch(self):
        if self._launched or self._closed or self._closing:
            raise self._unproven()
        self._launched = True
        try:
            self._api = _backend()
            self._create_root()
            # Nothing fallible may run between a successful CreateProcessW and this line: the
            # raw PROCESS_INFORMATION is kept as is, without a duplicate or a check first.
            if not self._record_creation():
                raise OSError('fixed_worker_creation_capability_unknown')
            if not self._api.in_job(self._process.process_handle, self._job):
                raise OSError('fixed_worker_assignment_unproven')
            self._birth = self._api.birth(self._process.process_handle)
            self._thread_birth = self._api.birth(self._process.thread_handle, True)
            for guard in self._guards:
                guard.snapshot()
            self._attributes.close()
            self._attributes = None
            self._close_duplicates()
            self.temporary_duplicates_closed = True
            return self.capabilities
        except BaseException:
            # A signal or a wrapper error can stop Python after CreateProcessW already filled
            # the output structure we own. That must never pass for a refusal before creation,
            # which would release the source pins of a process that exists.
            filled = self._process
            if filled is not None and (filled.process_handle or filled.thread_handle):
                self._record_creation()
            raise self._unproven() from None

    def _require_root_exit(self):
        if self._creation_unclear:
            raise OSError('fixed_worker_creation_capability_unknown')
        if not self.created or self._root_exit_proven:
            return
        info = self._process
        if not info or not info.process_handle or not self._api.terminal(info.process_handle):
            raise OSError('fixed_worker_root_terminal_required')
        self._root_exit_proven = True

    def close(self):
        if self._closed:
            return
        try:
            self._require_root_exit()
            self._closing = True
            if self._attributes is not None:
                self._attributes.close()
                self._attributes = None
            self._close_duplicates()
            while self._open_readers:
                self._open_readers[-1].close()
                self._open_readers.pop()
            while self._guards:
                self._guards[-1].close()
                self._guards.pop()
            if self.created:
                for which in ('thread', 'process'):
                    field = f'{which}_handle'
                    root_handle = getattr(self._process, field)
                    if root_handle:
                        self._close_owned_handle(('root', which), root_handle)
                        setattr(self._process, field, None)
            self._closed = True
            _UNRESOLVED_OWNERS.discard(self)
        except BaseException:
            raise self._unproven() from None
