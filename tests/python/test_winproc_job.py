"""server/winproc.py: a Windows Job object takes the child down with Naota, not the child's own children.

    python tests/run.py winproc_job        (spawns real processes on Windows; elsewhere checks the no-op path)

Why it exists (2026-12): the Browser page on Windows starts Chromium with a DevTools port on
127.0.0.1. On Linux and macOS the browser exits when its DevTools pipe closes, so a Naota crash
also ended the browser. Windows has no such tie, and the browser kept running after Naota died,
still logged in everywhere and still serving DevTools. So browser_panel.py puts the browser in a
kill-on-close job. Naota holds the only job handle; whatever way Naota exits, Windows closes that
handle and the browser is killed. Chromium helpers may sit outside the job (Chromium gives them
jobs of their own, which Windows will not nest under ours) and they exit once the browser is gone.
That pages still load is covered by test_browser_panel_smoke.py, which CI also runs on Windows.

On real Windows this file runs in the CI job "Windows, newest Python (server starts)".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import subprocess
import sys

import winproc  # noqa: E402

failed_labels = []

# Rights requested on the grandchild: SYNCHRONIZE plus PROCESS_QUERY_LIMITED_INFORMATION.
SYNCHRONIZE = 0x00100000
QUERY_LIMITED = 0x1000

# The child waits a second and only then launches a grandchild, so the grandchild is born after
# the child is already in the job. Chromium behaves the same way: its GPU, network and renderer
# helpers start once Popen has already returned.
CHILD_SCRIPT = '; '.join(
    (
        'import subprocess, sys, time',
        'time.sleep(1)',
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])",
        'print(c.pid, flush=True)',
        'time.sleep(120)',
    )
)


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def kernel32_with_signatures():
    """Load kernel32 and declare the calls used here, so 64-bit handles are not cut short."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.IsProcessInJob.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    ]
    kernel.IsProcessInJob.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def inside_job(kernel, handle, job) -> bool:
    import ctypes
    from ctypes import wintypes

    flag = wintypes.BOOL()
    if not kernel.IsProcessInJob(handle, job, ctypes.byref(flag)):
        # A failing call is an error to report, not evidence that the process is outside.
        raise OSError(ctypes.get_last_error(), 'IsProcessInJob')
    return bool(flag.value)


def ended_within(process, seconds):
    try:
        process.wait(seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def check_elsewhere():
    expect(
        'outside Windows the job helper does nothing', winproc.job_kill_on_close(object()) is None
    )
    winproc.close_job(None)
    expect('closing a missing job does nothing', True)


def check_on_windows():
    kernel = kernel32_with_signatures()
    child = subprocess.Popen(
        [sys.executable, '-c', CHILD_SCRIPT],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=winproc.no_window() | winproc.CREATE_NEW_PROCESS_GROUP,
    )
    job = None
    grandchild_handle = None
    grandchild_pid = 0
    try:
        job = winproc.job_kill_on_close(child)
        expect('a job is created for the child on Windows', job is not None)
        expect(
            'the child belongs to that job',
            job is not None and inside_job(kernel, int(child._handle), job),
        )
        grandchild_pid = int(child.stdout.readline().strip() or 0)
        # Open the handle at once; looking the pid up later could hit a recycled pid.
        if grandchild_pid:
            grandchild_handle = kernel.OpenProcess(
                SYNCHRONIZE | QUERY_LIMITED, False, grandchild_pid
            )
        expect('the child launched a process of its own', bool(grandchild_handle))
        # Breaking away is deliberate and silent: Chromium's helpers live in UI-restricted jobs
        # that cannot nest under ours, so whatever the child launches must land outside.
        expect(
            "the child's own process is not in the job",
            bool(grandchild_handle) and not inside_job(kernel, grandchild_handle, job),
        )
        expect('nothing is killed while the job handle stays open', child.poll() is None)
        winproc.close_job(job)
        job = None
        expect('closing the job handle ends the child', ended_within(child, 10))
    finally:
        if job is not None:
            winproc.close_job(job)
        if child.poll() is None:
            winproc.kill_tree(child.pid)
        if grandchild_handle:
            still_running = kernel.WaitForSingleObject(grandchild_handle, 0) != 0
            if still_running:
                winproc.kill_tree(grandchild_pid)
            kernel.CloseHandle(grandchild_handle)


if os.name == 'nt':
    check_on_windows()
else:
    check_elsewhere()

print()
print(
    ('FAIL - ' + str(len(failed_labels)) + ' check(s)')
    if failed_labels
    else 'PASS - test_winproc_job'
)
raise SystemExit(1 if failed_labels else 0)
