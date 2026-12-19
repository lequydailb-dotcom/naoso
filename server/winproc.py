"""Child processes on Windows without the flashing black console window, plus process-tree cleanup.

On Windows Naota starts through `start-naota.vbs`, so the server has no console of its own. When a
console-less process launches a console program (git, curl, node, python...), Windows gives the
child a brand new console window: the owner sees a black flash that steals keyboard focus and looks
like a crash ("switching tabs sometimes flashes a terminal and closes it").

The fix is the `CREATE_NO_WINDOW` flag, which exists only on Windows. Before this module each
caller wrote its own guard and got it wrong in two ways: forgetting it (Substack curl, the update
git, reminder scripts), or reading it from `asyncio.subprocess`, which never exports it, so the
guard silently evaluated to 0. Keeping it here, with the canary
`tests/python/test_windows_no_console.py`, makes every subprocess call use the same flag.
"""

from __future__ import annotations

import os
import subprocess
import sys

# Zero on every non-Windows system, so passing it unconditionally is harmless.
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# A NEW console detached from the parent: for windows the owner is meant to see (MCP sign-in)
# and for processes that must outlive the server (the updater).
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def no_window() -> int:
    """`creationflags` value that keeps a child silent on Windows; 0 elsewhere."""
    if not _is_windows():
        return 0
    return CREATE_NO_WINDOW


def kwargs_no_window() -> dict:
    """Keyword form for `asyncio.create_subprocess_exec`, which forwards it to subprocess.

    Empty off Windows: `creationflags=0` would be accepted on POSIX, but leaving it out keeps
    error logs free of a flag that means nothing there.
    """
    if not _is_windows():
        return {}
    return {'creationflags': CREATE_NO_WINDOW}


def _is_windows() -> bool:
    # Read os.name on each call so tests that patch it see the change.
    return os.name == 'nt'


def _taskkill_tree(pid: int) -> bool:
    try:
        subprocess.run(
            ['taskkill', '/F', '/T', '/PID', str(pid)],
            capture_output=True,
            timeout=10,
            creationflags=no_window(),
        )
    except Exception:
        return False
    return True


def _kill_process_group(pid: int) -> bool:
    try:
        import signal

        # Never take the server's own group down with the child.
        if pid == os.getpgid(0):
            return False
        os.killpg(pid, signal.SIGKILL)
    except Exception:
        # ProcessLookupError: the group is already gone, or `pid` never led one.
        return False
    return True


def kill_tree(pid: int) -> bool:
    """Kill the whole process tree rooted at `pid`, not just the launcher.

    A plain function taking a pid because the callers hold different kinds of handles: an
    asyncio subprocess in `mcp_client.McpStdioSession`, a `subprocess.Popen` in `zalo_login`.

    The case that bit us: on Windows npx runs through `cmd.exe /c`, so killing the launcher left
    the node grandchild alive and still locking its isolated home folder. POSIX shows the same when
    the launcher dies first while its group lives on.

    True when the tree or group was swept; on False the caller kills the launcher itself. A pid
    that never became a group leader (older spawns) has no group, which also gives False.
    """
    if _is_windows():
        return _taskkill_tree(pid)
    return _kill_process_group(pid)


# ---- Windows Job object: tie a child's life to this process ----
_EXTENDED_LIMIT_INFO_CLASS = 9
_LIMIT_BREAKAWAY_OK = 0x0800
_LIMIT_SILENT_BREAKAWAY_OK = 0x1000
_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def _win32():
    """kernel32 with typed signatures for the four calls used here."""
    import ctypes
    from ctypes import wintypes

    lib = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = wintypes.HANDLE
    signatures = {
        'CreateJobObjectW': ([ctypes.c_void_p, wintypes.LPCWSTR], handle),
        'SetInformationJobObject': (
            [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
            wintypes.BOOL,
        ),
        'AssignProcessToJobObject': ([handle, handle], wintypes.BOOL),
        'CloseHandle': ([handle], wintypes.BOOL),
    }
    for name, (args, result) in signatures.items():
        func = getattr(lib, name)
        func.argtypes = args
        func.restype = result
    return lib


def _extended_limits_struct():
    """ctypes layout of JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""
    import ctypes

    size_t = ctypes.c_size_t
    uint32 = ctypes.c_uint32

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_int64),
            ('PerJobUserTimeLimit', ctypes.c_int64),
            ('LimitFlags', uint32),
            ('MinimumWorkingSetSize', size_t),
            ('MaximumWorkingSetSize', size_t),
            ('ActiveProcessLimit', uint32),
            ('Affinity', size_t),
            ('PriorityClass', uint32),
            ('SchedulingClass', uint32),
        ]

    io_counters = ('Read', 'Write', 'Other')
    io_fields = [(f'{kind}OperationCount', ctypes.c_uint64) for kind in io_counters]
    io_fields += [(f'{kind}TransferCount', ctypes.c_uint64) for kind in io_counters]

    class IoCounters(ctypes.Structure):
        _fields_ = io_fields

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', BasicLimits),
            ('IoInfo', IoCounters),
            ('ProcessMemoryLimit', size_t),
            ('JobMemoryLimit', size_t),
            ('PeakProcessMemoryUsed', size_t),
            ('PeakJobMemoryUsed', size_t),
        ]

    return ExtendedLimits


def _checked(ok, call_name: str) -> None:
    if not ok:
        import ctypes

        raise OSError(ctypes.get_last_error(), call_name)


def job_kill_on_close(proc) -> 'object | None':
    """Windows only: place `proc` (a subprocess.Popen) in a new Job object that kills it when the
    job's last handle closes.

    The handle stays in THIS process, so the child also ends when Naota crashes or is killed from
    Task Manager, cases where no shutdown hook runs. Only `proc` itself is held; anything it
    launches leaves the job silently. Browsers put their helpers in jobs with UI limits, which
    Windows will not nest inside another job, so holding them would stop pages from opening. They
    exit on their own once their browser is gone.

    Returns the handle to keep while the child should live, then give to close_job(). Returns None
    off Windows or when Windows refuses (reason printed to stderr); the caller carries on as before.
    """
    if not _is_windows():
        return None
    pending = None
    try:
        import ctypes

        api = _win32()
        pending = api.CreateJobObjectW(None, None)
        _checked(pending, 'CreateJobObjectW')
        limits = _extended_limits_struct()()
        limits.BasicLimitInformation.LimitFlags = (
            _LIMIT_KILL_ON_JOB_CLOSE | _LIMIT_BREAKAWAY_OK | _LIMIT_SILENT_BREAKAWAY_OK
        )
        _checked(
            api.SetInformationJobObject(
                pending, _EXTENDED_LIMIT_INFO_CLASS, ctypes.byref(limits), ctypes.sizeof(limits)
            ),
            'SetInformationJobObject',
        )
        # Popen keeps the Windows process handle in `_handle`; a pid would need OpenProcess and can be reused.
        process_handle = int(proc._handle)  # noqa: SLF001
        _checked(api.AssignProcessToJobObject(pending, process_handle), 'AssignProcessToJobObject')
        job, pending = pending, None
        return job
    except Exception as e:  # noqa: BLE001 - the job is a safety net; the child must still run
        print(f'[winproc] no job object: {e}', file=sys.stderr)
        return None
    finally:
        if pending:
            close_job(pending)


def close_job(job) -> None:
    """Close a handle returned by job_kill_on_close(), exactly once; closing the last handle kills
    whatever is still in the job. Windows reuses closed handle numbers right away, so callers must
    drop their reference before calling this or a second close could hit an unrelated handle."""
    if not job or not _is_windows():
        return
    try:
        _win32().CloseHandle(job)
    except Exception:
        return
