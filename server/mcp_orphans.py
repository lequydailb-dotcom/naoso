"""Find and stop stdio MCP processes left running by a Naota server that is gone.

The incident behind it: a Zalo group bot went quiet at 21:09. The account had TWO
`naota-zalo mcp start` processes, one from 20:49 and one the server started on its way back up at
21:10. Zalo pushes every message to a single socket; the bot listened to the newer process, which
received almost nothing (one sticker in two hours).

`McpStdioSession` deliberately starts each stdio server in a process group of its own (POSIX
`start_new_session`) or with no console (Windows), because killing the whole tree later needs
that. The price: those children do not die with the server. `SessionPool.close_all` handles a
clean shutdown, but a crash, `kill -9`, the updater's taskkill or a launcher restart skips it, and
the next server opens a second session beside the survivor. For most connectors that only costs
memory (one VPS had 100 mcp-google-sheets processes); for an account allowed ONE live socket it
quietly breaks the channel.

So each stdio process is written down in STATE_DIR/mcp-stdio-pids.json together with the server
that owns it: that server's pid plus a token drawn once per server lifetime (a restarted
container often hands the new server the very same pid). The first stdio start of a new lifetime
reaps what an earlier lifetime left, only when BOTH hold:
  - the owning server is DEAD. A live owner (another server, or a test run sharing STATE_DIR)
    keeps its processes; stopping them would cut a channel that works.
  - the pid still runs exactly the recorded command, so a pid the OS reused for something else is
    left alone.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence, TypeVar

import winproc

_LEDGER_NAME = 'mcp-stdio-pids.json'
_LEDGER_LOCK = threading.Lock()
# `reaped` flips once this process has swept the ledger (see reap_all).
_state = {'reaped': False}
# Identity of this server lifetime. A pid cannot tell lifetimes apart: inside Docker the server is
# often pid 7 every single time.
_LIFETIME = uuid.uuid4().hex
_T = TypeVar('_T')

_PROC = Path('/proc')
_TARBALL_URL = re.compile(r'https?://codeload\.github\.com/[^/]+/([^/]+)/tar\.gz/')
# Windows: PROCESS_QUERY_LIMITED_INFORMATION access right and the STILL_ACTIVE exit code.
_QUERY_LIMITED = 0x1000
_STILL_ACTIVE = 259


def _fallback(default: _T, errors, action: Callable[[], _T]) -> _T:
    """`action()`, or `default` when it raises one of `errors`."""
    try:
        return action()
    except errors:
        return default


def _stat_fields(pid) -> list[str]:
    """The fields of /proc/<pid>/stat after the command name, which may itself hold spaces."""
    text = (_PROC / str(pid) / 'stat').read_text(encoding='utf-8', errors='replace')
    return text.rsplit(')', 1)[1].split()


def _proc_start(pid: int | str) -> str:
    """When `pid` started in kernel clock ticks since boot (stat field 22), or "" with no /proc.

    Two processes that share a pid never share this value."""
    errors = (OSError, IndexError, ValueError)
    return _fallback('', errors, lambda: _stat_fields(int(pid))[19])


# This server process's own start time. A recorded owner pid that is alive is only the same
# server when its start time matches too: after a restart the old pid often goes to another
# process (containers hand out small pids again), the old reaper then concluded "its server still
# runs" and kept the survivor; after an update an old `mcp start` kept evicting the new one every
# few minutes.
_SERVER_START = _proc_start(os.getpid())


def _quiet_run(command: list[str], timeout: float):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=winproc.no_window(),
    )


def _ledger_path() -> Path:
    try:
        from config import STATE_DIR

        folder = Path(STATE_DIR)
    except Exception:  # noqa: BLE001 - no config (a bare test): keep it beside this module
        folder = Path(__file__).parent
    return folder / _LEDGER_NAME


def _load() -> dict[str, dict]:
    def read():
        return json.loads(_ledger_path().read_text(encoding='utf-8'))

    # A missing or broken file means nothing is recorded.
    ledger = _fallback(None, Exception, read)
    return ledger if isinstance(ledger, dict) else {}


def _save(data: dict[str, dict]) -> None:
    target = _ledger_path()
    staging = target.with_suffix('.tmp')
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.replace(staging, target)
    except OSError as problem:
        print(f'[mcp orphans] ghi sổ PID lỗi: {problem}', file=sys.stderr)


def record(key: str, pid: int, args: Sequence[str]) -> None:
    """Note the stdio process now serving `key`; there is one per key, so a newer one replaces it."""
    if key and pid:
        _write_entry(str(key), int(pid), args)


def _write_entry(name: str, pid: int, args) -> None:
    entry = {
        'pid': pid,
        'args': list(map(str, args or [])),
        'server_pid': os.getpid(),
        'server_start': _SERVER_START,
        'owner': _LIFETIME,
    }
    with _LEDGER_LOCK:
        ledger = _load()
        ledger[name] = {**entry, 'ts': time.time()}
        _save(ledger)


def forget(key: str, pid: int | None) -> None:
    """`key`'s process was closed on purpose: drop it, unless a newer process already took over."""
    if key:
        _drop_entry(str(key), pid)


def _drop_entry(name: str, pid) -> None:
    with _LEDGER_LOCK:
        ledger = _load()
        entry = ledger.get(name)
        if entry and int(entry.get('pid') or 0) == int(pid or 0):
            ledger.pop(name, None)
            _save(ledger)


def _marker(args: Sequence[str]) -> str:
    """The argument a command line must contain for its process to count as ours.

    It is the last argument that survives every launcher layer: `npx ... mcp start` becomes
    `node ... start`, and `start` is far too common, so bare sub-command words are skipped."""
    words = [word for word in args or [] if word and not word.startswith('-')]
    specific = [word for word in words if len(word) >= 6]
    if specific:
        return specific[-1]
    return ' '.join(words[-2:])


def _markers(args: Sequence[str]) -> list[str]:
    """Every string whose presence in a command line marks a process as ours.

    That is `_marker`, plus the package name of any tarball URL (`.../naota-zalo/tar.gz/...`
    gives "/naota-zalo/"): npx runs the package as `node .../naota-zalo/...`, so once its
    `npm exec` launcher is gone the URL appears in no command line of the group."""
    main = _marker(args)
    found = [main] if main else []
    for argument in args or []:
        match = _TARBALL_URL.match(str(argument))
        if match and len(match.group(1)) >= 4:
            found.append(f'/{match.group(1)}/')
    return found


def _windows_pid_alive(pid: int) -> bool:
    try:
        from ctypes import byref, c_ulong, windll

        kernel = windll.kernel32
        handle = kernel.OpenProcess(_QUERY_LIMITED, False, int(pid))
        active = False
        if handle:
            exit_code = c_ulong()
            answered = kernel.GetExitCodeProcess(handle, byref(exit_code))
            kernel.CloseHandle(handle)
            active = bool(answered) and exit_code.value == _STILL_ACTIVE
        return active
    except Exception:  # noqa: BLE001 - unknown, so report alive: nothing gets reaped on a guess
        return True


def _signal_reaches(pid: int) -> bool:
    """kill(pid, 0): the pid exists, even when it belongs to another user (permission refused)."""
    try:
        os.kill(pid, 0)
    except OSError as refusal:  # ProcessLookupError or any other failure means gone
        return isinstance(refusal, PermissionError)
    return True


def _zombie(pid: int) -> bool:
    """A zombie still answers kill(0) but is dead; it only waits for its parent to collect it."""
    state = _fallback(None, (OSError, IndexError), lambda: _stat_fields(pid)[0])
    return state == 'Z'


def pid_alive(pid: int) -> bool:
    if pid < 1:
        return False
    if os.name == 'nt':
        return _windows_pid_alive(pid)
    return _signal_reaches(pid) and not _zombie(pid)


def _posix_command_line(pid: int) -> str:
    raw = _fallback(None, OSError, (_PROC / str(pid) / 'cmdline').read_bytes)
    if raw is not None:
        return raw.replace(b'\0', b' ').decode('utf-8', 'replace')
    # macOS and other systems without /proc.
    listing = ['ps', '-o', 'command=', '-p', str(pid)]
    return _fallback('', Exception, lambda: _quiet_run(listing, 5).stdout or '')


def _ps_group_members(pgid: int, members: list) -> None:
    """Fill `members` from `ps`; on a failure keep whatever was already found."""
    listing = _quiet_run(['ps', '-A', '-o', 'pid=,pgid='], 5).stdout or ''
    for row in listing.splitlines():
        columns = row.split()
        if len(columns) == 2 and columns[1] == str(pgid):
            members.append(int(columns[0]))


def _process_group(name: str):
    # After the command name come state, ppid, pgrp, ...
    return _fallback(None, (OSError, IndexError, ValueError), lambda: int(_stat_fields(name)[2]))


def _group_members_posix(pgid: int) -> list[int]:
    """Pids in process group `pgid`: the launcher may be gone while its children are not."""
    members: list[int] = []
    if _PROC.is_dir():
        numbered = (entry.name for entry in _PROC.iterdir() if entry.name.isdigit())
        members.extend(int(name) for name in numbered if _process_group(name) == pgid)
    else:
        _fallback(None, Exception, lambda: _ps_group_members(pgid, members))
    return members


def _windows_command_line(pid: int) -> str:
    query = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
    command = ['powershell', '-NoProfile', '-NonInteractive', '-Command', query]
    return _fallback('', Exception, lambda: (_quiet_run(command, 20).stdout or '').strip())


def _mentions(text: str, marks: Iterable[str]) -> bool:
    return any(mark in text for mark in marks)


def still_ours(ent: Mapping[str, object]) -> bool:
    """Does the recorded process (on POSIX, any member of its group) still run OUR command?"""
    pid = int(ent.get('pid') or 0)
    marks = _markers(ent.get('args') or [])
    if pid > 0 and marks:
        if os.name == 'nt':
            return _mentions(_windows_command_line(pid), marks)
        # The group of this server itself never counts.
        if pid != os.getpgid(0):
            members = _group_members_posix(pid)
            return any(_mentions(_posix_command_line(member), marks) for member in members)
    return False


def owner_alive(ent: Mapping[str, object]) -> bool:
    """Does the server that recorded `ent` still run?

    Its pid must be alive and, when both start times are known, belong to the same process and
    not a newer one that was handed the pid again."""
    server_pid = int(ent.get('server_pid') or 0)
    running = server_pid > 0 and server_pid != os.getpid() and pid_alive(server_pid)
    return running and _same_start(server_pid, str(ent.get('server_start') or ''))


def _same_start(pid: int, recorded: str) -> bool:
    """False only when both start times are known and differ."""
    current = _proc_start(pid) if recorded else ''
    return not current or current == recorded


def _home_of(pid: int) -> str:
    raw = _fallback(b'', OSError, (_PROC / str(int(pid)) / 'environ').read_bytes)
    homes = [item[5:] for item in raw.split(b'\0') if item.startswith(b'HOME=')]
    return homes[0].decode('utf-8', 'replace') if homes else ''


def _same_dir(first: str, second: str) -> bool:
    resolved = _fallback(
        None, (OSError, ValueError), lambda: list(map(os.path.realpath, (first, second)))
    )
    if resolved is None:
        return first == second
    return resolved[0] == resolved[1]


def _runs_zalo_mcp_start(command_line: str) -> bool:
    words = command_line.split()
    if 'zalo' not in command_line.lower():
        return False
    return any(first == 'mcp' and second == 'start' for first, second in zip(words, words[1:]))


def _zalo_group(pid: int, home: str):
    """The process group of `pid` when it is a `... zalo ... mcp start` with HOME = `home`."""
    if pid == os.getpid() or not _runs_zalo_mcp_start(_posix_command_line(pid)):
        return None
    their_home = _home_of(pid)
    if their_home and _same_dir(their_home, home):
        return _fallback(None, OSError, lambda: os.getpgid(pid))
    return None


def _zalo_groups_on(home: str, skipped: set) -> set:
    """Process groups of `... zalo ... mcp start` processes whose HOME is `home`."""
    pids = (int(entry.name) for entry in _PROC.iterdir() if entry.name.isdigit())
    found = {_zalo_group(pid, home) for pid in pids}
    return found - skipped - {None}


def reap_same_home(home: str, keep_pgids=()) -> list[int]:
    """Kill every `... zalo ... mcp start` process (with its group) whose HOME is `home`.

    The groups in `keep_pgids` and this server's own group are spared. Linux only (it needs
    /proc); returns the process groups that were killed.

    Zalo keeps ONE live web socket per account. A connection with its own HOME (catalog
    `isolate_home`) is that account, so any second `mcp start` on the same HOME, whoever started
    it (an earlier lifetime the ledger missed, a crashed update, a copy run by hand), evicts ours:
    the listener backs off for up to five minutes and the bot only hears messages in the few
    seconds after each re-login (seen in practice). Plain CLI commands on that HOME (`msg
    send-image`, `friend accept`, `login`) are never touched, as they do not run `mcp start`."""
    own_group = None
    if os.name != 'nt' and home and _PROC.is_dir():
        own_group = _fallback(None, OSError, lambda: os.getpgid(0))
    if own_group is None:
        return []
    spared = {int(group) for group in keep_pgids if group} | {own_group}
    stopped: list[int] = []
    for group in sorted(_zalo_groups_on(home, spared)):
        try:
            if winproc.kill_tree(group):
                stopped.append(group)
                print(
                    f'[mcp orphans] killed a second Zalo `mcp start` on {home} (process group {group})',
                    file=sys.stderr,
                )
        except Exception as problem:  # noqa: BLE001
            print(f'[mcp orphans] {home}: {type(problem).__name__}: {problem}', file=sys.stderr)
    return stopped


def _orphaned(entry) -> bool:
    """A ledger entry left by an earlier lifetime whose owning server is no longer running."""
    owner = entry.get('owner')
    # An entry this very server wrote is never an orphan.
    return owner != _LIFETIME and not (owner and owner_alive(entry))


def reap_all() -> list[str]:
    """Kill the stdio MCP processes an EARLIER server lifetime left behind.

    Runs once per process and returns the keys whose survivor was killed. Entries this server
    recorded itself are never touched."""
    with _LEDGER_LOCK:
        if _state['reaped']:
            return []
        _state['reaped'] = True
        ledger = _load()
        leftovers = {}
        for key in list(ledger):
            entry = ledger[key] if isinstance(ledger[key], dict) else {}
            if _orphaned(entry):
                leftovers[key] = ledger.pop(key)
        _save(ledger)
    swept: list[str] = []
    for key, entry in leftovers.items():
        try:
            if still_ours(entry):
                winproc.kill_tree(int(entry['pid']))
                swept.append(key)
                print(
                    f"[mcp orphans] {key}: dọn tiến trình MCP còn sót từ lần chạy trước "
                    f"(pid {entry['pid']})",
                    file=sys.stderr,
                )
        except Exception as problem:  # noqa: BLE001 - one bad entry must not stop the others
            print(f'[mcp orphans] {key}: {type(problem).__name__}: {problem}', file=sys.stderr)
    return swept


def _reset_for_tests() -> None:
    _state['reaped'] = False
