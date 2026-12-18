"""server/winproc.py: a Windows Job object ends the child when Naota ends, but not what the child spawns.

    python tests/run.py winproc_job        (real processes on Windows; elsewhere only the no-op half)

Background (2026-12): on Windows the Browser page launches Chromium with a DevTools port bound to
127.0.0.1. Linux and macOS close the browser once its DevTools pipe drops, so a crashed Naota took
the browser down with it. Windows had no such link: the browser outlived Naota, still signed in to
everything and still listening on DevTools. browser_panel.py therefore places the browser in a job
that kills on close. Naota owns the job handle, so however Naota dies, Windows closes the handle and
the browser goes too. Chromium's helper processes may break away from the job (Chromium puts them in
jobs of its own that Windows refuses to nest inside ours); they quit when the browser is gone.
test_browser_panel_smoke.py, which CI also runs on Windows, proves pages still open.

CI job "Windows, newest Python (server starts)" runs this file on real Windows.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import subprocess
import sys

import winproc  # noqa: E402

_fails = []

# Access rights for the grandchild handle: SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION.
SYNCHRONIZE = 0x00100000
QUERY_LIMITED = 0x1000

# The child sleeps one second before spawning its own child, so that grandchild appears only after
# the job already holds the child. That mirrors Chromium, whose GPU, network and renderer helpers
# all start after Popen has returned.
CHILD_SCRIPT = (
    'import subprocess, sys, time; time.sleep(1); '
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
    'print(c.pid, flush=True); time.sleep(120)'
)


def check(name, cond, extra=''):
    detail = '  [' + str(extra) + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _fails.append(name)


def load_kernel32():
    """kernel32 with the signatures this test calls, so handles are not truncated on 64-bit."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'OpenProcess': ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        'WaitForSingleObject': ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        'IsProcessInJob': (
            [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)],
            wintypes.BOOL,
        ),
    }
    for func_name, (arg_types, return_type) in signatures.items():
        func = getattr(kernel, func_name)
        func.argtypes = arg_types
        func.restype = return_type
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def is_in_job(kernel, process_handle, job) -> bool:
    import ctypes
    from ctypes import wintypes

    answer = wintypes.BOOL()
    if not kernel.IsProcessInJob(process_handle, job, ctypes.byref(answer)):
        # An API error must surface as an error, never be read as "outside the job".
        raise OSError(ctypes.get_last_error(), 'IsProcessInJob')
    return bool(answer.value)


def exits_within(proc, seconds):
    try:
        proc.wait(seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


def run_on_other_platforms():
    check('off Windows the job helper is a no-op', winproc.job_kill_on_close(object()) is None)
    winproc.close_job(None)
    check('closing no job is a no-op', True)


def run_on_windows():
    kernel = load_kernel32()
    child = subprocess.Popen(
        [sys.executable, '-c', CHILD_SCRIPT],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=winproc.no_window() | winproc.CREATE_NEW_PROCESS_GROUP,
    )
    job = None
    grandchild = None
    grandchild_pid = 0
    try:
        job = winproc.job_kill_on_close(child)
        check('Windows gives a job for the child', job is not None)
        check(
            'the child is in the job',
            job is not None and is_in_job(kernel, int(child._handle), job),
        )
        grandchild_pid = int(child.stdout.readline().strip() or 0)
        # Hold a handle right away instead of looking the pid up later: Windows reuses freed pids fast.
        if grandchild_pid:
            grandchild = kernel.OpenProcess(SYNCHRONIZE | QUERY_LIMITED, False, grandchild_pid)
        check('the child started a process of its own', bool(grandchild))
        # Breakaway is silent on purpose: Chromium wraps its helpers in UI-limited jobs that cannot
        # sit under ours, so anything the child spawns has to end up outside our job.
        check(
            'what the child starts is outside the job',
            bool(grandchild) and not is_in_job(kernel, grandchild, job),
        )
        check('the job kills nothing while its handle is open', child.poll() is None)
        winproc.close_job(job)
        job = None
        check('closing the job kills the child', exits_within(child, 10))
    finally:
        if job is not None:
            winproc.close_job(job)
        if child.poll() is None:
            winproc.kill_tree(child.pid)
        if grandchild:
            if kernel.WaitForSingleObject(grandchild, 0) != 0:
                winproc.kill_tree(grandchild_pid)
            kernel.CloseHandle(grandchild)


if os.name != 'nt':
    run_on_other_platforms()
else:
    run_on_windows()

print()
print(('FAIL - ' + str(len(_fails)) + ' check(s)') if _fails else 'PASS - test_winproc_job')
raise SystemExit(1 if _fails else 0)
