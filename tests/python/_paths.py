"""Common bootstrap that every Python test imports before anything else.

The import has side effects, so it has to happen ahead of any `import <server module>` and ahead
of the first use of `tempfile`. It:

1. publishes the repo folders (`ROOT`, `SERVER`, `DASHBOARD`, `SYSTEM`), so no test computes them
   from its own `__file__`. When the tests moved one folder deeper, every such hand-made path
   broke at the same moment;
2. adds `server/` to `sys.path` and turns on the switches that stop a test from launching real
   engines, browsers or model-list lookups;
3. sends the process temp folder to a private directory that is removed when the process exits.

It also provides `moi_route(app)` and `moi_duong_dan(app)`. Since fastapi 0.141 `app.routes` alone
no longer lists every route; the docstring of `moi_route` explains why.
"""

import atexit
import contextlib
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tests/python
ROOT = HERE.parent.parent
SERVER = ROOT / 'server'
DASHBOARD = ROOT / 'dashboard'
SYSTEM = ROOT / 'system'


def _front_of_path(folder: Path) -> None:
    text = str(folder)
    if text not in sys.path:
        sys.path.insert(0, text)


_front_of_path(SERVER)

# Environment every test process runs with. Under test the server may never construct a real
# judge, review or team engine: one group message can fan out into several background model calls,
# and a harness that replaced only the group-turn engine would still end up at a real model. A
# test that wants a judge plugs in its own fake.
import os as _os  # noqa: E402

_NO_REAL_SERVICES = {
    'NAOTA_NO_REAL_JUDGE_ENGINE': '1',
    'NAOTA_NO_REAL_REVIEW_ENGINE': '1',
    # Group, sweep and learning turns go through `main._team_engine_for`. A test that did not swap
    # `team_engine.build` is stopped here rather than starting a real CLI.
    'NAOTA_NO_REAL_TEAM_ENGINE': '1',
    # Starting the real server must not fetch a browser.
    'NAOTA_SKIP_BROWSER': '1',
    # server/stt_models.py must not ask Groq, OpenAI or Google for their model lists.
    'NAOTA_NO_STT_MODEL_DISCOVERY': '1',
    # Live bots wait a few random seconds before answering (chatbot_runtime._reply_sleep). Tests
    # look for the answer immediately; test_bot_reply_delay is the one that checks the wait.
    'NAOTA_NO_REPLY_DELAY': '1',
}
_os.environ.update(_NO_REAL_SERVICES)

# Inside a live Naota container the test must not inherit the state folder, the brains or the admin
# password (2026-11-22, see _live_env.py). Scrubbing happens before the temp folder is moved, so a
# folder that an outer process made under the system temp dir is still recognised as temporary.
_front_of_path(HERE)
import _live_env  # noqa: E402

_live_env.scrub()


# Private temp folder
# -------------------
# Hundreds of tests call `tempfile.mkdtemp(...)` and never clean up. A single run used to leave
# about 1200 folders in %TEMP%; over time that reached 50k folders (~30 GB) and filled drive C.
# Fixing every caller is not realistic, so the whole process is pointed at one parent folder that
# is deleted on exit. That only works because every test imports this module before tempfile.
#
# How it behaves:
# - both `tempfile.tempdir` and TMP/TEMP/TMPDIR are set, so child processes (a real server, git,
#   node, fake CLIs) write to the same place;
# - an existing NAOTA_TEST_TMP (from tests/run.py or a parent test) is used as is and never
#   deleted here: the process that made it owns it;
# - atexit still fires after a module-level `sys.exit()`, but a file that leaves through
#   `os._exit` must call `don_thu_muc_tam()` on its own first;
# - what survives (Windows holds sqlite files open during atexit, or the process was killed) is
#   removed by a later import: `nk-<pid>-*` folders of processes that are gone get deleted;
# - conftest.py puts pytest's basetemp at `<this folder>/p`.
# The folder prefix is kept tiny because Windows without long-path support stops at 260
# characters, and evidence_store already goes about 180 characters deep under pytest's tmp_path.
_PREFIX = 'nk-'
_STALE_AFTER_SECONDS = 12 * 3600
_EXTENDED_PATH = '\\\\?\\'


def _retry_writable(remove, target, _error):
    """rmtree error hook: clear the read-only bit and try the removal once more."""
    with contextlib.suppress(OSError):
        os.chmod(target, stat.S_IWRITE)
        remove(target)


def _rmtree_quietly(path) -> None:
    """Remove a folder tree, read-only files included (git objects on Windows).

    If something still holds a file open the call just gives up; the next sweep gets it.
    """
    target = os.path.abspath(path)
    # With the \\?\ prefix Windows can delete the trees deeper than 260 characters that the a5
    # pilot test creates.
    if os.name == 'nt' and not target.startswith(_EXTENDED_PATH):
        target = _EXTENDED_PATH + target
    hook_name = 'onexc' if sys.version_info >= (3, 12) else 'onerror'
    with contextlib.suppress(OSError):
        shutil.rmtree(target, **{hook_name: _retry_writable})


def _posix_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # Typically EPERM: the process is there but belongs to another user.
        pass
    return True


def _windows_pid_alive(pid: int) -> bool:
    import ctypes

    query_limited_information = 0x1000
    access_denied = 5
    still_active = 259
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = kernel32.OpenProcess(query_limited_information, False, pid)
    if not handle:
        # Access denied still proves the process exists; any other failure means it is gone.
        return ctypes.get_last_error() == access_denied
    try:
        status = ctypes.c_ulong()
        got_status = kernel32.GetExitCodeProcess(handle, ctypes.byref(status))
        return not got_status or status.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _is_running(pid: int) -> bool:
    """Whether process `pid` still exists. Doubtful cases say yes; the 12-hour rule takes over."""
    probe = _windows_pid_alive if os.name == 'nt' else _posix_pid_alive
    return pid == os.getpid() or probe(pid)


def _is_abandoned(entry, cutoff: float) -> bool:
    """A test temp folder whose owner is dead, or (pid unreadable) one older than the cutoff."""
    owner = entry.name[len(_PREFIX) :].split('-', 1)[0]
    if owner.isdigit():
        return not _is_running(int(owner))
    return entry.stat(follow_symlinks=False).st_mtime < cutoff


def _sweep_dead_folders(parent: str) -> None:
    """Delete `nk-<pid>-*` folders left behind by processes that died before cleaning up."""
    cutoff = time.time() - _STALE_AFTER_SECONDS
    for entry in _test_folders_in(parent):
        with contextlib.suppress(OSError, ValueError):
            if entry.is_dir(follow_symlinks=False) and _is_abandoned(entry, cutoff):
                _rmtree_quietly(entry.path)


def _test_folders_in(parent: str) -> list:
    """Entries of `parent` whose name carries the test prefix; nothing if it cannot be read."""
    try:
        return [item for item in os.scandir(parent) if item.name.startswith(_PREFIX)]
    except OSError:
        return []


def _claim_temp_folder():
    """Pick this process's temp folder and return (folder, created_here).

    A NAOTA_TEST_TMP that names an existing directory is reused; otherwise a fresh folder is made
    under the system temp dir, after sweeping the leftovers of dead runs.
    """
    folder = os.environ.get('NAOTA_TEST_TMP', '')
    created_here = not folder or not os.path.isdir(folder)
    if created_here:
        system_temp = tempfile.gettempdir()
        _sweep_dead_folders(system_temp)
        folder = tempfile.mkdtemp(prefix=f'{_PREFIX}{os.getpid()}-', dir=system_temp)
    if sys.platform == 'darwin':
        # On macOS /var links to /private/var, and the self-improvement code rejects any path
        # with a link in it, so hand out the resolved location.
        folder = os.path.realpath(folder)
    os.environ.update(dict.fromkeys(('TMP', 'TEMP', 'TMPDIR', 'NAOTA_TEST_TMP'), folder))
    tempfile.tempdir = folder
    return folder, created_here


TEST_TMP, _OWNS_TEMP = _claim_temp_folder()


def don_thu_muc_tam() -> None:
    """Remove the temp folder, but only when this process made it. Registered with atexit."""
    if _OWNS_TEMP:
        _rmtree_quietly(TEST_TMP)


atexit.register(don_thu_muc_tam)


def moi_route(app):
    """All route objects of `app`, including those of nested routers.

    Reading `app.routes` is not enough. Under fastapi 0.115 `include_router` copied the routes
    into `app.routes`, but fastapi 0.141 leaves an `_IncludedRouter` there instead: it has no
    `.path` and keeps the real routes in `.original_router.routes`. Older code either crashed with
    AttributeError or silently skipped 67 endpoints. Skipping is the dangerous case: a check that
    an endpoint exists fails for nothing, and a check that an endpoint was removed passes for
    nothing.
    """
    collected = []
    expanded = set()
    pending = [list(getattr(app, 'routes', []) or [])]
    # Depth-first walk that keeps the same order as a recursive visit would.
    while pending:
        level = pending[-1]
        if level:
            route = level.pop(0)
            collected.append(route)
            nested = getattr(route, 'routes', None) or getattr(
                getattr(route, 'original_router', None), 'routes', None
            )
            if nested and id(route) not in expanded:
                expanded.add(id(route))
                pending.append(list(nested))
        else:
            pending.pop()
    return collected


def moi_duong_dan(app):
    """The `path` of every route that moi_route() finds, as a set."""
    return {getattr(route, 'path', '') for route in moi_route(app)}
