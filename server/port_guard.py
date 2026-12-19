"""Make sure only one Naota serves a port; runs before main.py does any startup work.

What happened on 2026-11-19: a Naota uvicorn started outside launchd (left over from an old nohup
restart by the updater) held port 7777 for 8 days. The copy launchd keeps alive failed to bind
about every 10 s, more than 8,000 times, and every failed copy still ran the full startup first
(the Zalo read loop, the recovery for "previous server stopped without a clean shutdown") against
state the live copy was using. uvicorn binds the port only AFTER the app is imported and its
startup has run, so nothing prevented it.

`claim_port()` is called at the very top of main.py, before any other import:
- the port is free: nothing to do;
- the port is held, this copy is the one launchd manages, and the holder is a Naota server running
  from this same folder: the holder is an orphan, so it is stopped and launchd's copy takes over;
- the port is held in any other case: one line is printed and the process exits before startup.

It only acts on a real server launch (`uvicorn main:app` or `python main.py`); a test importing
main is left alone. NAOTA_PORT_GUARD=0 switches it off.
"""

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import winproc

SERVER_DIR: Path = Path(__file__).resolve().parent
# Set once the guard ran, because `python main.py` imports main again via uvicorn.run("main:app").
_DONE_FLAG = '_NAOTA_PORT_GUARD_DONE'

DEFAULT_PORT = '7777'
DEFAULT_HOST = '127.0.0.1'
LAUNCHD_LABEL = 'com.naota.os'
WILDCARD_HOSTS = ('0.0.0.0', '', '::')
SERVER_MARKERS = ('main:app', 'main.py')
POLL_SECONDS = 0.5
RELEASE_WAIT_SECONDS = 10
EXIT_CODE = 3
_PS_COMMAND = ('ps', '-o', 'command=', '-p')

# What claim_port() reports.
SKIPPED, FREE, TOOK_OVER = 'skipped', 'free', 'took-over'


def _arg(argv: list[str], name: str) -> str | None:
    """Value of `--name value` or `--name=value` in argv; None when absent."""
    prefix = name + '='
    for index, word in enumerate(argv):
        if word == name:
            if index + 1 < len(argv):
                return argv[index + 1]
            continue
        if word.startswith(prefix):
            return word[len(prefix) :]
    return None


def _same_path(path, expected: Path, errors=(OSError, ValueError)) -> bool:
    """True when `path` resolves to `expected`; a path that fails with one of `errors` is no match."""
    with contextlib.suppress(*errors):
        return Path(path).resolve() == expected
    return False


def _is_this_main(path) -> bool:
    """`python main.py` of THIS server; a test file such as test_x_main.py does not count."""
    return _same_path(path, SERVER_DIR / 'main.py')


def server_launch(argv: list[str]) -> tuple[str, int] | None:
    """(host, port) when argv starts the Naota server, else None."""
    starts_server = bool(argv) and ('main:app' in argv or _is_this_main(argv[0]))
    if starts_server:
        port_text = _arg(argv, '--port') or os.getenv('NAOTA_PORT') or DEFAULT_PORT
        host = _arg(argv, '--host') or os.getenv('NAOTA_HOST') or DEFAULT_HOST
        with contextlib.suppress(ValueError):
            return host, int(port_text)
    return None


def port_in_use(host: str, port: int, timeout: float = 1.0) -> bool:
    """Something accepts connections on (host, port); a wildcard bind is tried on loopback."""
    address = (DEFAULT_HOST if host in WILDCARD_HOSTS else host, port)
    with contextlib.suppress(OSError), socket.create_connection(address, timeout=timeout):
        return True
    return False


def _run(cmd) -> str:
    """Stdout of a short helper command (lsof, ps); '' on any failure."""
    with contextlib.suppress(Exception):
        done = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10, creationflags=winproc.no_window()
        )
        return done.stdout or ''
    return ''


def listener_pids(port: int) -> list[int]:
    """PIDs listening on TCP `port`, as lsof reports them."""
    words = _run(['lsof', '-t', f'-iTCP:{port}', '-sTCP:LISTEN']).split()
    return [int(word) for word in words if word.isdigit()]


def process_command(pid: int) -> str:
    """Full command line of `pid`; '' when unknown."""
    return _run([*_PS_COMMAND, str(pid)]).strip()


def process_cwd(pid: int) -> str:
    """Working folder of `pid` (lsof field lines start with "n"); '' when unknown."""
    fields = _run(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn']).splitlines()
    return next((field[1:] for field in fields if field.startswith('n')), '')


def is_naota_server(command: str, cwd: str) -> bool:
    """The process is a Naota server (uvicorn main:app or `python main.py`) started in this
    server folder."""
    named_like_server = any(marker in (command or '') for marker in SERVER_MARKERS)
    looks_like_server = bool(command and cwd) and named_like_server
    return looks_like_server and _same_path(cwd, SERVER_DIR, (OSError,))


def managed_by_launchd(environ) -> bool:
    """launchd puts the job label in XPC_SERVICE_NAME of every process it starts."""
    expected = environ.get('NAOTA_LAUNCHD_LABEL', LAUNCHD_LABEL)
    return environ.get('XPC_SERVICE_NAME') == expected


def _signal(pid: int, sig) -> bool:
    """Send `sig` to `pid`; False when the process is gone (or cannot be signalled)."""
    with contextlib.suppress(OSError):
        os.kill(pid, sig)
        return True
    return False


def _wait_for(finished, seconds: float) -> bool:
    """Poll `finished()` until it is true (True) or `seconds` have passed (False)."""
    give_up_at = time.time() + seconds
    while time.time() < give_up_at:
        if finished():
            return True
        time.sleep(POLL_SECONDS)
    return False


def _stop(pid: int, timeout: float = 20.0) -> None:
    """SIGTERM, wait up to `timeout` seconds for the process to end, then SIGKILL."""
    if _signal(pid, signal.SIGTERM) and not _wait_for(lambda: not _signal(pid, 0), timeout):
        _signal(pid, signal.SIGKILL)


def decide(holders, managed: bool) -> str:
    """'stop' (orphans to stop) or 'exit'.

    holders: [(pid, command, cwd)] of the processes listening on the port.
    """
    orphans_only = bool(managed and holders) and all(
        is_naota_server(command, cwd) for _pid, command, cwd in holders
    )
    return 'stop' if orphans_only else 'exit'


def _print_line(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _guard_off(environ) -> bool:
    """Windows, NAOTA_PORT_GUARD=0, or the guard already ran in this process."""
    on_windows = os.name == 'nt'
    return on_windows or environ.get('NAOTA_PORT_GUARD') == '0' or bool(environ.get(_DONE_FLAG))


def _take_over(holders, address, log) -> None:
    """Stop every orphan holder, then give the port up to 10 s to be released."""
    for holder_pid, command, _cwd in holders:
        log(
            f'[port-guard] port {address[1]} is held by a Naota server launchd does not manage '
            f'(PID {holder_pid}: {command[:120]}); stopping it so the launchd copy takes over'
        )
        _stop(holder_pid)
    _wait_for(lambda: not port_in_use(*address), RELEASE_WAIT_SECONDS)


def claim_port(argv=None, environ=None, log=None) -> str:
    """'free', 'took-over' or 'skipped'; exits the process when another server owns the port."""
    env = environ if environ is not None else os.environ
    launch = None if _guard_off(env) else server_launch(sys.argv if argv is None else argv)
    if not launch:
        return SKIPPED
    env[_DONE_FLAG] = '1'
    if not port_in_use(*launch):
        return FREE
    port = launch[1]
    own_pid = os.getpid()
    holders = [
        (pid, process_command(pid), process_cwd(pid))
        for pid in listener_pids(port)
        if pid != own_pid
    ]
    say = log or _print_line
    verdict = decide(holders, managed_by_launchd(env))
    if verdict == 'stop':
        _take_over(holders, launch, say)
        return TOOK_OVER
    owners = ', '.join(f'PID {pid}' for pid, _command, _cwd in holders) or 'another program'
    say(
        f'[port-guard] port {port} is already served by {owners}; this copy exits before any startup work'
    )
    raise SystemExit(EXIT_CODE)
