"""Shared setup imported first by every Python test.

Importing this module does three things, so it must come BEFORE any `import <server module>` and
before the first `tempfile` call:

1. It exposes the repo locations (`ROOT`, `SERVER`, `DASHBOARD`, `SYSTEM`) so tests never derive
   them from `__file__` themselves (tests used to sit next to the sources, then moved one level
   down, and dozens of hand-made paths went stale at once).
2. It puts `server/` on `sys.path` and sets the environment switches that keep a test from
   starting real engines, browsers or model-list lookups.
3. It moves the process temp folder into one private directory that is deleted on exit.

It also owns `moi_route(app)` / `moi_duong_dan(app)`, the only reliable way to list an app's
routes (reading `app.routes` directly is wrong since fastapi 0.141, see the docstring below).
"""

import atexit
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

# tests/python/_paths.py: parents[0] = python, [1] = tests, [2] = repo root
ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / 'server'
DASHBOARD = ROOT / 'dashboard'
SYSTEM = ROOT / 'system'

if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

# Switches every test process gets. The server must never build a real judge, review or team
# engine while under test: a group message can start a batch of background model calls, and a
# harness that only swaps the group-turn engine would otherwise reach a real model. Tests that
# need a judge inject a fake one themselves.
import os as _os  # noqa: E402

_NO_REAL_SERVICES = {
    'NAOTA_NO_REAL_JUDGE_ENGINE': '1',
    'NAOTA_NO_REAL_REVIEW_ENGINE': '1',
    # group turns, sweep turns and learning turns (`main._team_engine_for`): a test that forgot
    # to replace `team_engine.build` stops here instead of spawning a real CLI
    'NAOTA_NO_REAL_TEAM_ENGINE': '1',
    # booting the real server must not download a browser
    'NAOTA_SKIP_BROWSER': '1',
    # no lookups of model lists at Groq, OpenAI or Google (server/stt_models.py)
    'NAOTA_NO_STT_MODEL_DISCOVERY': '1',
    # a live bot sleeps a few random seconds before replying (chatbot_runtime._reply_sleep);
    # tests poll for the reply right away, and test_bot_reply_delay covers the delay itself
    'NAOTA_NO_REPLY_DELAY': '1',
}
_os.environ.update(_NO_REAL_SERVICES)

# A test launched inside a running Naota container must not see its state folder, brains or admin
# password (incident 2026-11-22, details in _live_env.py). The scrub runs before the temp folder
# moves so that folders created earlier under the system temp dir still count as temporary.
_here = str(Path(__file__).resolve().parent)
if _here not in sys.path:
    sys.path.insert(0, _here)
import _live_env  # noqa: E402

_live_env.scrub()


# ---- Private temp folder ----------------------------------------------------------------------
#
# Why: hundreds of tests call `tempfile.mkdtemp(...)` and never delete it; one run leaves ~1200
# folders in %TEMP%, which once added up to 50k folders (~30 GB) and filled the C drive. Fixing
# each call site is hopeless, so the process temp location is redirected to one parent that is
# removed at exit. Every test imports this module before touching tempfile.
#
# Rules:
# - `tempfile.tempdir` AND the TMP/TEMP/TMPDIR variables are set, so child processes (a real
#   server, git, node, fake CLIs) write into the same place.
# - A NAOTA_TEST_TMP that already exists (made by tests/run.py or by a parent test) is reused and
#   left alone: whoever created it removes it.
# - atexit also runs after a module-level `sys.exit()`; a file that ends with `os._exit` has to
#   call `don_thu_muc_tam()` itself first.
# - Leftovers (Windows keeps sqlite files open during atexit, or the process was killed) are swept
#   by the next import: folders named `nk-<pid>-*` of dead processes go away.
# - conftest.py points pytest's basetemp at `<this folder>/p`.
# The prefix is short on purpose: without long-path support Windows stops at 260 characters, and
# evidence_store already nests ~180 characters below pytest's tmp_path.
_PREFIX = 'nk-'
_STALE_AFTER_SECONDS = 12 * 3600


def _remove_readonly(func, target, _exc):
    try:
        os.chmod(target, stat.S_IWRITE)
        func(target)
    except OSError:
        pass


def _rmtree_quietly(path) -> None:
    """Delete a tree even if it holds read-only files (git objects on Windows); give up silently
    when something else still has a file open, the next sweep removes it."""
    full = os.path.abspath(path)
    # the \\?\ prefix lets Windows delete the over-260-character trees the a5 pilot test builds
    if os.name == 'nt' and not full.startswith('\\\\?\\'):
        full = '\\\\?\\' + full
    kwargs = {'onexc' if sys.version_info >= (3, 12) else 'onerror': _remove_readonly}
    try:
        shutil.rmtree(full, **kwargs)
    except OSError:
        pass


def _is_running(pid: int) -> bool:
    """True if process `pid` is alive. When unsure, answer True and let the 12-hour rule decide."""
    if pid == os.getpid():
        return True
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # access denied (5) means the process exists but belongs to someone else
        return ctypes.get_last_error() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _sweep_dead_folders(parent: str) -> None:
    """Remove `nk-<pid>-*` folders whose process died without cleaning up. A folder whose pid
    cannot be read is removed only once it is older than 12 hours."""
    cutoff = time.time() - _STALE_AFTER_SECONDS
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.name.startswith(_PREFIX) or not entry.is_dir(follow_symlinks=False):
                continue
            pid_text = entry.name[len(_PREFIX) :].split('-', 1)[0]
            if pid_text.isdigit():
                abandoned = not _is_running(int(pid_text))
            else:
                abandoned = entry.stat(follow_symlinks=False).st_mtime < cutoff
            if abandoned:
                _rmtree_quietly(entry.path)
        except (OSError, ValueError):
            pass


def _claim_temp_folder():
    """Return (folder, created_here). Reuse NAOTA_TEST_TMP when it points at a real directory."""
    inherited = os.environ.get('NAOTA_TEST_TMP', '')
    created_here = not (inherited and os.path.isdir(inherited))
    folder = inherited
    if created_here:
        parent = tempfile.gettempdir()
        _sweep_dead_folders(parent)
        folder = tempfile.mkdtemp(prefix=f'{_PREFIX}{os.getpid()}-', dir=parent)
    if sys.platform == 'darwin':
        # /var is a link to /private/var on macOS and the self-improvement link checks refuse any
        # linked path component, so tests get the resolved folder
        folder = os.path.realpath(folder)
    for var in ('TMP', 'TEMP', 'TMPDIR', 'NAOTA_TEST_TMP'):
        os.environ[var] = folder
    tempfile.tempdir = folder
    return folder, created_here


TEST_TMP, _OWNS_TEMP = _claim_temp_folder()


def don_thu_muc_tam() -> None:
    """Delete this process's temp folder, if this process created it. Runs at exit by itself."""
    if _OWNS_TEMP:
        _rmtree_quietly(TEST_TMP)


atexit.register(don_thu_muc_tam)


def moi_route(app):
    """Every route of `app`, walking into nested routers. Returns the route objects.

    Do not read `app.routes` directly. fastapi 0.115 merges the routes of `include_router` into
    `app.routes`, but fastapi 0.141 wraps each include in an `_IncludedRouter` whose real routes
    live in `.original_router.routes` and which has no `.path`. Old code then either crashed
    (AttributeError) or quietly missed 67 endpoints. The quiet failure is worse: a "this endpoint
    must exist" check goes red for no reason, while "this endpoint must be gone" goes green for
    no reason.
    """
    found = []
    visited = set()

    def walk(routes):
        for route in routes:
            found.append(route)
            children = getattr(route, 'routes', None)
            if not children:
                children = getattr(getattr(route, 'original_router', None), 'routes', None)
            if children and id(route) not in visited:
                visited.add(id(route))
                walk(children)

    walk(getattr(app, 'routes', []) or [])
    return found


def moi_duong_dan(app):
    """Set of the paths of all routes, nested ones included. See moi_route()."""
    return {getattr(route, 'path', '') for route in moi_route(app)}
