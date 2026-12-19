"""Windows x64 debugging calls, loaded on first use and meant only for the isolated capture part."""

import functools
import os
import platform

_X64_NAMES = ('amd64', 'x86_64')
# Exact layout of DEBUG_EVENT on x64: the union starts at byte 16 and the whole is 176 bytes.
_EVENT_SIZE = 176
_UNION_OFFSET = 16
_WAIT_TIMEOUT = 258
_SEM_TIMEOUT = 121
_DUPLICATE_SAME_ACCESS = 2
_TERMINATE_CODE = 74
_DBG_CONTINUE = 0x00010002


def _structure(name, base, layout):
    """A ctypes structure or union class called `name`, built from (field, type) pairs."""
    return type(name, (base,), {'_fields_': list(layout)})


def _load():
    """Build the backend once the platform and ABI checks have passed."""
    import ctypes
    from ctypes import wintypes as wt

    if ctypes.sizeof(ctypes.c_void_p) != 8 or ctypes.sizeof(wt.DWORD) != 4:
        raise OSError('native_capture_abi_unsupported')
    handle_t, pointer_t, dword = wt.HANDLE, ctypes.c_void_p, wt.DWORD
    create_info = _structure(
        'CreateInfo',
        ctypes.Structure,
        (
            ('file', handle_t),
            ('process', handle_t),
            ('thread', handle_t),
            ('base', pointer_t),
            ('offset', dword),
            ('size', dword),
            ('tls', pointer_t),
            ('start', pointer_t),
            ('name', pointer_t),
            ('unicode', wt.WORD),
        ),
    )
    dll_info = _structure(
        'DllInfo',
        ctypes.Structure,
        (
            ('file', handle_t),
            ('base', pointer_t),
            ('offset', dword),
            ('size', dword),
            ('name', pointer_t),
            ('unicode', wt.WORD),
        ),
    )
    record_info = _structure(
        'ExceptionRecord',
        ctypes.Structure,
        (
            ('code', dword),
            ('flags', dword),
            ('record', pointer_t),
            ('address', pointer_t),
            ('count', dword),
            ('information', ctypes.c_size_t * 15),
        ),
    )
    exception_info = _structure(
        'ExceptionInfo', ctypes.Structure, (('record', record_info), ('firstchance', dword))
    )
    payload = _structure(
        'EventData',
        ctypes.Union,
        (
            ('create', create_info),
            ('dll', dll_info),
            ('exception', exception_info),
            ('exitcode', dword),
            ('raw', ctypes.c_byte * 160),
        ),
    )
    debug_event = _structure(
        'DebugEvent',
        ctypes.Structure,
        (('code', dword), ('pid', dword), ('tid', dword), ('data', payload)),
    )
    if ctypes.sizeof(debug_event) != _EVENT_SIZE or debug_event.data.offset != _UNION_OFFSET:
        raise OSError('native_capture_debug_layout_unsupported')
    lib = ctypes.WinDLL('kernel32', use_last_error=True)
    filetime_p = ctypes.POINTER(wt.FILETIME)
    signatures = {
        'GetCurrentProcess': ([], handle_t),
        'GetCurrentThreadId': ([], dword),
        'DuplicateHandle': (
            [handle_t, handle_t, handle_t, ctypes.POINTER(handle_t), dword, wt.BOOL, dword],
            wt.BOOL,
        ),
        'CloseHandle': ([handle_t], wt.BOOL),
        'WaitForDebugEvent': ([ctypes.POINTER(debug_event), dword], wt.BOOL),
        'ContinueDebugEvent': ([dword, dword, dword], wt.BOOL),
        'GetProcessId': ([handle_t], dword),
        'GetProcessIdOfThread': ([handle_t], dword),
        'GetThreadId': ([handle_t], dword),
        'GetProcessTimes': ([handle_t, filetime_p, filetime_p, filetime_p, filetime_p], wt.BOOL),
        'GetThreadTimes': ([handle_t, filetime_p, filetime_p, filetime_p, filetime_p], wt.BOOL),
        'ResumeThread': ([handle_t], dword),
        'SuspendThread': ([handle_t], dword),
        'TerminateProcess': ([handle_t, wt.UINT], wt.BOOL),
        'WaitForSingleObject': ([handle_t, dword], dword),
        'GetExitCodeProcess': ([handle_t, ctypes.POINTER(dword)], wt.BOOL),
        'DebugSetProcessKillOnExit': ([wt.BOOL], wt.BOOL),
    }
    for symbol, (arguments, returns) in signatures.items():
        entry = getattr(lib, symbol)
        entry.argtypes = arguments
        entry.restype = returns

    def last_error():
        return ctypes.WinError(ctypes.get_last_error())

    def ok(outcome):
        """Pass a truthy result through; a zero result raises the thread's last error."""
        if outcome:
            return outcome
        raise last_error()

    class Backend:
        """Thin wrappers over kernel32, each raising on a failed call where Windows reports one."""

        def current_thread(self):
            return lib.GetCurrentThreadId()

        def current_process(self):
            return lib.GetCurrentProcess()

        def duplicate(self, handle):
            copy = handle_t()
            me = lib.GetCurrentProcess()
            target = lib.GetCurrentProcess()
            flags = (0, False, _DUPLICATE_SAME_ACCESS)
            ok(lib.DuplicateHandle(me, handle, target, ctypes.byref(copy), *flags))
            return copy.value

        def close(self, handle):
            ok(lib.CloseHandle(handle))

        def birth(self, handle, thread=False):
            """Creation time of a process (or thread) as one 64-bit FILETIME number."""
            times = [wt.FILETIME() for _ in range(4)]
            query = lib.GetThreadTimes if thread else lib.GetProcessTimes
            ok(query(handle, *map(ctypes.byref, times)))
            created = times[0]
            return created.dwHighDateTime << 32 | created.dwLowDateTime

        def process_id(self, handle):
            return lib.GetProcessId(handle)

        def thread_owner(self, handle):
            return lib.GetProcessIdOfThread(handle)

        def thread_id(self, handle):
            return lib.GetThreadId(handle)

        def wait(self, handle):
            """True once the object is signalled, False while it is still running."""
            state = lib.WaitForSingleObject(handle, 0)
            if state != 0 and state != _WAIT_TIMEOUT:
                raise last_error()
            return state == 0

        def exit_code(self, handle):
            code = dword()
            ok(lib.GetExitCodeProcess(handle, ctypes.byref(code)))
            return code.value

        def terminate(self, handle):
            ok(lib.TerminateProcess(handle, _TERMINATE_CODE))

        def enable_kill(self):
            ok(lib.DebugSetProcessKillOnExit(True))

        def resume(self, handle):
            return lib.ResumeThread(handle)

        def suspend(self, handle):
            return lib.SuspendThread(handle)

        def next_event(self):
            """The next debug event without waiting, or None when there is none yet."""
            received = debug_event()
            if lib.WaitForDebugEvent(ctypes.byref(received), 0):
                return received
            if ctypes.get_last_error() == _SEM_TIMEOUT:
                return None
            raise last_error()

        def continue_event(self, event, status=_DBG_CONTINUE):
            ok(lib.ContinueDebugEvent(event.pid, event.tid, status))

    return Backend()


@functools.lru_cache(maxsize=1)
def backend():
    """The shared debugging backend; raises OSError off 64-bit Windows or on an unexpected ABI."""
    supported = os.name == 'nt' and platform.machine().lower() in _X64_NAMES
    if not supported:
        raise OSError('native_capture_platform_unsupported')
    return _load()
