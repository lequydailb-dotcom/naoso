"""Keep the Windows watchdog task in step with the autostart switch.

`naota-watchdog.ps1` registers a per-user Task Scheduler task that restarts NAOTA when /health stops
answering. `install.ps1` only sets it up on a fresh machine, so no machine installed earlier ever
got one. The server therefore follows the autostart switch, the one place where the owner already
said "keep NAOTA running":

  - autostart on and no task yet: register it once, at start-up or when the switch goes on;
  - autostart turned off: remove it, since a watchdog would start the NAOTA the owner wants off;
  - `naota-watchdog.bat uninstall` leaves `watchdog-off` in the state folder, and after that
    nothing here registers the task again;
  - autostart on but the task runs something other than the current action: register it again. A
    task made before `//B` existed, or one pointing at a folder NAOTA no longer runs from, makes
    wscript show "Can not find script file" every minute once that script is gone.

All of it is best effort and never raises: a missing script, an old Windows without the
ScheduledTasks module or a refused registration leaves things as they were, with the reason on
stderr."""

from __future__ import annotations

import contextlib
import os
import subprocess
from html import unescape
from pathlib import Path
from re import DOTALL
from re import compile as regex
from sys import stderr

from winproc import no_window

TASK_NAME = 'Naota Watchdog'
OFF_MARKER = 'watchdog-off'
TIMEOUT_S: int = 120
_QUERY_TIMEOUT_S = 30
_ARGUMENTS_TAG = regex(r'<Arguments>(.*?)</Arguments>', DOTALL)
_UTF16_MARKS = (b'\xff\xfe', b'\xfe\xff')
_HERE = Path(__file__).resolve().parent


def _on_windows() -> bool:
    # Read through the module attribute, so the tests can swap `os` for a fake Windows.
    return os.name == 'nt'


def _app_root() -> Path:
    return _HERE.parent


def _state_folder() -> Path:
    return Path(os.getenv('NAOTA_STATE_DIR', str(_HERE)))


def opted_out() -> bool:
    """The owner removed the watchdog by hand (`naota-watchdog.bat uninstall`)."""
    return (_state_folder() / OFF_MARKER).exists()


def _query_task(*extra: str):
    """`schtasks /Query` for the task, or None when it could not even run."""
    reply = None
    with contextlib.suppress(Exception):
        reply = subprocess.run(
            ['schtasks', '/Query', '/TN', TASK_NAME, *extra],
            capture_output=True,
            timeout=_QUERY_TIMEOUT_S,
            creationflags=no_window(),
        )
    return reply


def installed() -> bool:
    """Whether the task exists; anything unknown counts as missing (install uses -Force anyway)."""
    reply = _query_task() if _on_windows() else None
    return reply is not None and reply.returncode == 0


def expected_arguments() -> str:
    """The wscript arguments `naota-watchdog.ps1 install` gives the task (keep both in step)."""
    runner = _app_root() / 'naota-watchdog.vbs'
    return f'//B //nologo "{runner}"'


def _decode(raw: bytes) -> str:
    """Text of schtasks output: UTF-16 with a byte order mark, else UTF-8, the ANSI page, latin-1."""
    if raw[:2] in _UTF16_MARKS:
        return raw.decode('utf-16', errors='replace')
    for codec in ('utf-8', 'mbcs'):
        with contextlib.suppress(UnicodeDecodeError, LookupError):
            return raw.decode(codec)
    return raw.decode('latin-1')


def task_arguments() -> str | None:
    """The action arguments of the registered task, None when there is none or they are unreadable."""
    # A query that fails is treated as fine, never as stale.
    reply = _query_task('/XML') if _on_windows() else None
    answered = reply is not None and reply.returncode == 0
    found = _ARGUMENTS_TAG.search(_decode(reply.stdout or b'')) if answered else None
    return unescape(found.group(1)).strip() if found else None


def _alike(first: str, second: str) -> bool:
    """Equal once case and runs of white space are ignored."""
    return ' '.join(first.split()).casefold() == ' '.join(second.split()).casefold()


def stale() -> bool:
    """The task exists but runs something other than the current runner."""
    # Arguments that cannot be read count as not stale, so a failed query never turns into a new
    # registration on every start.
    current = task_arguments()
    return current is not None and not _alike(current, expected_arguments())


def _powershell(script: Path, action: str) -> bool:
    command = [
        'powershell',
        '-NoProfile',
        '-ExecutionPolicy',
        'Bypass',
        '-File',
        str(script),
        action,
    ]
    done = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        cwd=str(_app_root()),
        creationflags=no_window(),
    )
    if done.returncode != 0:
        said = (done.stdout or done.stderr or '').strip()[:300]
        print(f'[watchdog] {action} failed: {said}', file=stderr)
    return done.returncode == 0


def _run(action: str) -> bool:
    """Run `naota-watchdog.ps1 <action>`; True when it succeeded."""
    script = _app_root() / 'naota-watchdog.ps1'
    succeeded = False
    if _on_windows() and script.exists():
        try:
            succeeded = _powershell(script, action)
        except Exception as err:  # noqa: BLE001 - see the module docstring
            print(f'[watchdog] {action}: {type(err).__name__}: {err}', file=stderr)
    return succeeded


def _when_on() -> str:
    outcome = 'kept'
    if not opted_out():
        present = installed()
        if not present or stale():
            done_label = 'repaired' if present else 'installed'
            outcome = done_label if _run('install') else 'skipped'
    return outcome


def _when_off() -> str:
    # `remove`, not `uninstall`: turning autostart off is not the owner giving up the watchdog.
    if not installed():
        return 'kept'
    return 'removed' if _run('remove') else 'skipped'


def sync(autostart_on: bool) -> str:
    """Match the task to the autostart switch: installed, repaired, removed, kept or skipped."""
    if not _on_windows():
        return 'skipped'
    return _when_on() if autostart_on else _when_off()
