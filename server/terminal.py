# -*- coding: utf-8 -*-
"""The real shell behind the dashboard's Code tab.

Most Naota installs live on a VPS, and the owner still needs a shell there for small chores:
pull new code, read a log, run `agy` to sign in to Antigravity, install a CLI. The Code tab puts
that shell inside the dashboard so no separate SSH window is needed.

This is an operating-system pseudo-terminal, not a text box that guesses what a program wants to
draw (that earlier fake terminal was removed). So full-screen programs, colours, key prompts and
Ctrl-C behave exactly as they do over SSH.

Two modes, and the UI says which one is running:
- pty (Linux, macOS, Docker): a full pseudo-terminal. The shell owns its controlling terminal,
  so Ctrl-C stops the running command and leaves the shell alive.
- ong, a plain pipe (Windows): Python ships no `pty` module there, and ConPTY would need a large
  ctypes block around STARTUPINFOEX that `subprocess` gives no hook for. The user types a whole
  line, presses Enter and gets the output back. No Tab completion, no vim. The dashboard tells
  the user this up front instead of letting Tab look broken.

Security: this runs arbitrary commands on the host, the strongest power the dashboard has.
The WebSocket demands the same login session as `/ws` (an API token is not enough, the shell is
for a signed-in browser only), `NAOTA_TERMINAL=0` removes the feature, and at most `MAX_PHIEN`
sessions are open at once. The shell inherits the server environment, API keys from .env
included, like any other shell the owner opens; worth knowing.

Sessions outlive the browser tab: leaving the page drops the WebSocket, and a shell dying with it
would kill an `npm install` the moment the user clicks elsewhere. So sessions live in the store
below and a WebSocket is only a viewer. The shell keeps running while nobody watches, a returning
viewer is re-attached and gets the saved screen, and a session nobody watches for `REAP_GIAY`
seconds is closed."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import queue
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import winproc
import localefmt

IS_WINDOWS = os.name == 'nt'

# The pty helpers exist on POSIX only; on Windows the import fails and the pipe mode is used.
try:
    import fcntl
    import pty
    import struct
    import termios
except ImportError:  # pragma: no cover - Windows
    CO_PTY = False
else:
    CO_PTY = not IS_WINDOWS

# Characters of output kept to repaint the screen for a returning viewer. 200k is a few thousand
# lines: enough to keep context, small enough never to become a memory leak.
MAN_TOI_DA = 200 * 1000
# Open sessions at once. One person never needs more; the cap stops a client stuck in a loop.
MAX_PHIEN = 4
# A session nobody has watched for this many seconds gets its shell closed.
REAP_GIAY = 1800
# Packets queued for one viewer. When full, the oldest packet is dropped.
VIEWER_QUEUE_LIMIT = 4000
# Writes queued for the shell. Reaching this means the shell is not reading its stdin.
INPUT_QUEUE_LIMIT = 2000
# Bytes taken from the shell per read.
READ_CHUNK = 64 * 1024
# Size limits for the terminal window, as (smallest, largest, value when the client sends junk).
COLS_RANGE = (20, 500, 80)
ROWS_RANGE = (5, 200, 24)

_OFF_WORDS = frozenset({'0', 'off', 'false', 'no'})
_ON_WORDS = frozenset({'1', 'on', 'true', 'yes'})


def _env_word(name: str) -> str:
    return str(os.getenv(name, '')).strip()


def bat():
    """Whether the terminal feature is on. NAOTA_TERMINAL set to 0/off/false/no turns it off."""
    return _env_word('NAOTA_TERMINAL').lower() not in _OFF_WORDS


def _first_on_path(names) -> str | None:
    found = (shutil.which(name) for name in names)
    return next((path for path in found if path), None)


def shell_argv():
    """Command line of the shell to start. NAOTA_TERMINAL_SHELL wins; otherwise the OS default."""
    override = _env_word('NAOTA_TERMINAL_SHELL')
    if override:
        return [override]
    if IS_WINDOWS:
        return [_first_on_path(('powershell.exe', 'cmd.exe')) or 'cmd.exe']
    # No -i flag on purpose: bash and zsh see the pty and turn interactive by themselves, while a
    # shell that does not know -i (dash) would fail on its very first line.
    login_shell = _env_word('SHELL')
    if login_shell and Path(login_shell).exists():
        return [login_shell]
    return [_first_on_path(('bash', 'sh')) or '/bin/sh']


def _khong_co_trinh_duyet():
    """True when the host cannot show a browser to the person using the dashboard.

    This picks the OAuth flow every CLI in the Code tab will use (see `_env`).
    NAOTA_TERMINAL_REMOTE=1/0 forces the answer for unusual setups (X11 forwarding, a desktop
    running Docker with a shared screen). Windows and macOS run Naota on the user's own machine,
    so the browser is right there. On Linux a DISPLAY or WAYLAND_DISPLAY means a desktop;
    without one this is a VPS or a container, even a container on the user's Mac, because the
    browser sits outside it while the CLI sits inside."""
    forced = _env_word('NAOTA_TERMINAL_REMOTE').lower()
    if forced in _ON_WORDS or forced in _OFF_WORDS:
        return forced in _ON_WORDS
    if IS_WINDOWS or sys.platform == 'darwin':
        return False
    has_screen = os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY')
    return not has_screen


def _patched_path(current: str) -> str:
    """PATH with the usual per-user install folders added in front when they exist.

    A server started by systemd or Docker gets a short PATH that lacks ~/.local/bin, which is
    exactly where official installers drop binaries such as agy and uv. Users installed agy,
    typed `agy` in this terminal, got "command not found" and could not sign in. Only folders
    that exist and are missing are added; nothing else about PATH changes."""
    entries = [part for part in (current or '').split(os.pathsep) if part]
    home = Path.home()
    candidates = [home / '.local' / 'bin', home / '.antigravity' / 'bin']
    if IS_WINDOWS:
        local_app = Path(os.environ.get('LOCALAPPDATA', ''))
        candidates.append(local_app / 'Programs' / 'antigravity')
    for folder in candidates:
        text = str(folder)
        if folder.is_dir() and text not in entries:
            entries.insert(0, text)
    return os.pathsep.join(entries)


def _env(extra=None) -> dict:
    env = {**os.environ, 'TERM': 'xterm-256color'}
    # TERM above tells programs this terminal does colour and cursor movement.
    env.setdefault('COLORTERM', 'truecolor')
    # Containers often leave LANG unset, and then `ls` in a Vietnamese brain prints question
    # marks. Only a default: a machine with its own locale keeps it.
    if not IS_WINDOWS:
        env.setdefault('LANG', 'C.UTF-8')
    # Lets scripts see they run inside Naota's terminal (for example to skip a self-update).
    env['NAOTA_IN_TERMINAL'] = '1'
    with contextlib.suppress(Exception):
        env['PATH'] = _patched_path(env.get('PATH', ''))
    # OAuth sign-in from the Code tab: tell the CLI the user sits at another machine.
    #   Seen in the field with Naota in Docker and the browser on a Mac: `agy` printed a Google
    # link and then hung, with nowhere to paste the code back. The keyboard was fine; `agy`
    # chooses its sign-in flow from the environment. With SSH_CONNECTION set it assumes a
    # remote user, prints the link and waits for the callback URL to be pasted. Without it, it
    # assumes a local browser, listens on localhost:<port>/oauth-callback and asks nothing.
    # This pty has no SSH variables, so it always took the second path, Google redirected to
    # the Mac's own localhost where nobody listened, and the code never arrived. Every CLI with
    # a loopback login has the same problem on a headless host.
    #   Set only when no browser is reachable, and never over a real SSH session. SSH_TTY is
    # left alone on purpose: it holds a tty path, and a made-up path does more harm than none.
    if _khong_co_trinh_duyet() and not env.get('SSH_CONNECTION'):
        # Real format is "<client ip> <client port> <server ip> <server port>". Naota cannot
        # know the browser's address (a proxy may sit in front) and the CLIs only test that the
        # variable exists, so loopback values in the right shape are enough.
        env['SSH_CONNECTION'] = '127.0.0.1 0 127.0.0.1 22'
        env.setdefault('SSH_CLIENT', '127.0.0.1 0 22')
    for key, value in (extra or {}).items():
        if value is not None:
            env[key] = str(value)
    return env


def che_do():
    return 'pty' if CO_PTY else 'ong'


def _startup_command() -> str:
    """A line typed into the shell right after it starts. Empty everywhere except Windows.

    Windows consoles print in the machine's OEM code page (cp1258 or cp437 on Vietnamese
    systems) while this module decodes UTF-8, so every accented line would reach the browser
    garbled, quietly, and for Naota's main audience. One command fixes it.

    Not tried on real Windows from here. If some PowerShell rejects the line, the user sees one
    error at the top and everything else works: a visible failure, which is the better trade."""
    if IS_WINDOWS:
        program = Path(shell_argv()[0]).name.lower()
        if 'powershell' in program or 'pwsh' in program:
            utf8 = '[Text.Encoding]::UTF8'
            return f'[Console]::OutputEncoding={utf8}; $OutputEncoding={utf8}'
        if 'cmd' in program:
            return 'chcp 65001 > nul'
    return ''


class Phien:
    """One terminal session: the shell process, its reader and writer threads, the saved screen.

    Reading happens on a thread rather than `loop.add_reader` because the Windows pipe mode
    reads from a pipe, which add_reader does not accept on Windows. One thread per session, and
    at most four sessions, is cheaper than keeping two different read paths per OS."""

    def __init__(self, sid, cwd, cols, rows, loop, extra_env=None):
        self.id, self.cwd = sid, str(cwd)
        # Extra variables for the shell, e.g. NAOTA_BRAIN pointing at the selected brain.
        self.extra_env = dict(extra_env or {})
        self.cols = _clamp_int(cols, *COLS_RANGE)
        self.rows = _clamp_int(rows, *ROWS_RANGE)
        self.che_do = che_do()
        self.created_at = time.time()
        # When the last viewer left; 0 while somebody is watching.
        self.roi_luc = 0.0
        # Exit code of the shell, None while it runs.
        self.ma_thoat = None
        self.screen = ''
        self.argv = shell_argv()
        self._loop = loop
        self._viewers = []
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        # Master end of the pty; -1 in pipe mode and once closed.
        self._fd = -1
        # Whoever takes the fd under this lock closes it; nobody closes it twice.
        self._fd_lock = threading.Lock()
        self._go_doi = queue.Queue(maxsize=INPUT_QUEUE_LIMIT)
        self.proc = self._doc_thread = self._go_thread = None
        self._start()

    # ---- starting the shell ----
    def _spawn_pty(self, env: dict) -> subprocess.Popen:
        master_fd, slave_fd = pty.openpty()

        def become_session_leader():
            # Runs in the child just before exec. setsid() leaves the server's session and
            # TIOCSCTTY adopts the pty as controlling terminal. Without the second call the
            # shell has no controlling tty and Ctrl-C cannot stop the running command.
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        std = dict(stdin=slave_fd, stdout=slave_fd, stderr=slave_fd)
        child = subprocess.Popen(
            self.argv,
            cwd=self.cwd,
            env=env,
            preexec_fn=become_session_leader,
            close_fds=True,
            **std,
            **winproc.kwargs_no_window(),
        )
        # The server side only needs the master end.
        os.close(slave_fd)
        # Non-blocking master: no read or write on it may ever sleep inside the kernel. The flag
        # belongs to the file description, so it covers the reader and the writer thread alike;
        # both wait in select() instead (see _vong_doc and _vong_go). This matters: Linux does
        # not wake a write sleeping on a full slave input buffer even after the shell dies and
        # the fd is closed, so that thread would hang forever (a test reproduced it).
        os.set_blocking(master_fd, False)
        self._fd = master_fd
        return child

    def _spawn_pipe(self, env: dict) -> subprocess.Popen:
        # Windows has no pty, so plain pipes. stderr goes into stdout to keep lines in the order
        # a real console shows them; bufsize=0 so output appears at once.
        #   creationflags is passed only on Windows: POSIX raises ValueError for it, and this
        # branch is also exercised on Linux by tests forcing CO_PTY=False, since nobody can try
        # it by hand there. CREATE_NEW_PROCESS_GROUP is what lets us send Ctrl-Break later.
        kwargs = {}
        if IS_WINDOWS:
            flags = winproc.no_window() | winproc.CREATE_NEW_PROCESS_GROUP
            kwargs['creationflags'] = flags
        pipe = subprocess.PIPE
        return subprocess.Popen(
            self.argv,
            cwd=self.cwd,
            env=env,
            stdin=pipe,
            stdout=pipe,
            stderr=subprocess.STDOUT,
            bufsize=0,
            close_fds=True,
            # POSIX: its own group, so closing the session never touches the server's group.
            start_new_session=True,
            **kwargs,
        )

    def _launch_thread(self, work, label: str) -> threading.Thread:
        worker = threading.Thread(target=work, name=f'{label}-{self.id[:6]}', daemon=True)
        worker.start()
        return worker

    def _start(self):
        shell_env = _env(self.extra_env)
        if CO_PTY:
            self.proc = self._spawn_pty(shell_env)
            self._dat_co(self.cols, self.rows)
        else:
            self.proc = self._spawn_pipe(shell_env)
        self._doc_thread = self._launch_thread(self._vong_doc, 'term')
        self._go_thread = self._launch_thread(self._vong_go, 'term-go')
        first_line = _startup_command()
        if first_line:
            self.go(f'{first_line}\n')

    # ---- state ----
    def song(self):
        return self.proc is not None and self.proc.poll() is None

    def viewer_count(self) -> int:
        return len(self._viewers)

    def summary(self) -> dict:
        return dict(
            id=self.id,
            cwd=self.cwd,
            che_do=self.che_do,
            song=self.song(),
            nguoi_xem=self.viewer_count(),
            tao_luc=self.created_at,
            ma_thoat=self.ma_thoat,
        )

    # ---- output from the shell ----
    def _output_fd(self) -> int:
        if CO_PTY:
            return self._fd
        out = self.proc.stdout if self.proc else None
        return out.fileno() if out else -1

    def _collect_exit_code(self) -> int:
        # Polled here on the reader thread, never on the loop: a shell can close its output a
        # moment before it really exits, and waiting for that on the loop froze the whole
        # server for a second.
        #   poll() in a loop, not wait(timeout=1): when the session is being closed, the killer
        # thread is inside wait() on the same process, and two wait() calls race for a lock in
        # Popen. The loser raises TimeoutExpired although the process is dead, and the exit
        # code came out as a wrong -1 every few test runs. poll() takes no such lock and sees
        # returncode as soon as the other side has reaped it.
        attempts = 20
        while attempts:
            code = None if self.proc is None else self.proc.poll()
            if code is not None:
                return code
            attempts -= 1
            time.sleep(0.05)
        return -1

    def _read_chunk(self, fd: int):
        """Next bytes from the shell, b'' at the end, None when only a wait was needed."""
        try:
            return os.read(fd, READ_CHUNK)
        except BlockingIOError:
            pass
        except (OSError, ValueError):
            # The shell exited and the master is closed or returns EIO.
            return b''
        # The master is non-blocking (for the writer's sake, see _spawn_pty). With nothing to
        # read yet, wait in select and try again. A dead shell makes the fd readable (hang-up),
        # so we wake on time; the timeout only covers an fd closed behind select's back.
        try:
            select.select([fd], [], [], 30)
        except (OSError, ValueError):
            return b''
        return None

    def _vong_doc(self):
        fd = self._output_fd()
        while fd >= 0:
            chunk = self._read_chunk(fd)
            if chunk is None:
                continue
            if not chunk:
                break
            text = self._decoder.decode(chunk)
            if text and not self._to_loop(self._phat, text):
                # The loop is already closed: the server is shutting down.
                break
        self._to_loop(self._het, self._collect_exit_code())

    def _to_loop(self, callback, argument) -> bool:
        # Asyncio queues belong to the loop, so work from this thread is handed over to it.
        try:
            self._loop.call_soon_threadsafe(callback, argument)
        except RuntimeError:
            return False
        return True

    def _phat(self, text: str):
        self.screen = _cat_dem(self.screen + text)
        for viewer in self._viewers[:]:
            _day(viewer, {'type': 'out', 'data': text})

    def _het(self, ma=-1):
        if self.ma_thoat is None:
            self.ma_thoat = ma
        for viewer in self._viewers[:]:
            _day(viewer, {'type': 'exit', 'code': self.ma_thoat})
        self._dong_fd()

    # ---- input to the shell ----
    def go(self, data):
        """Take keystrokes or pasted text from the browser. Only queues them, never writes.

        Writing to the pty master right here, on the event loop, blocks once the slave input
        buffer is full and the foreground program is not reading stdin; pasting several lines
        into a busy command is enough, and the whole loop then waits for that program. All real
        writes happen on the _vong_go thread, and since the master is non-blocking even that
        thread never sleeps in the kernel; it waits in a bounded select that always returns
        once the session closes.

        When the queue is full the shell is ignoring stdin while the user keeps typing, and the
        NEW packet is dropped, unlike _day which drops the oldest: losing a slice out of the
        middle of input would turn a half-typed command into a different command."""
        if data and self.song():
            with contextlib.suppress(queue.Full):
                self._go_doi.put_nowait(data.encode('utf-8', 'ignore'))

    def _write_pty(self, fd: int, payload: bytes) -> bool:
        """Push one packet into the master. False means the session closed under us."""
        while payload:
            # _dong_fd clears _fd before closing, so still seeing our number here means it has
            # not been handed out to anything else yet.
            if fd != self._fd:
                return False
            try:
                payload = payload[os.write(fd, payload) :]
            except BlockingIOError:
                # The slave input buffer is full. Wait briefly for room so the outer loop soon
                # notices a closed session and leaves.
                select.select([], [fd], [], 0.2)
        return True

    def _write_pipe(self, payload: bytes) -> bool:
        stdin = self.proc.stdin if self.proc else None
        if not stdin:
            return False
        stdin.write(payload)
        stdin.flush()
        return True

    def _vong_go(self):
        """The session's own writer thread: drains the queue into the shell.

        With a non-blocking master, os.write either takes what fits or raises BlockingIOError;
        it never sleeps in the kernel. That matters because Linux does not wake a write sleeping
        on the master even when the shell dies and the fd closes, so a blocking writer would
        leak one stuck thread for every big paste into a busy command followed by a close.
        The thread ends on a None sentinel (from _dung_go), on a write or select error, or when
        it finds self._fd cleared between two waits.

        The pipe branch (Windows) keeps blocking writes: closing the read end wakes a pipe
        writer with EPIPE/BrokenPipeError, so there is no forever-stuck case there."""
        # Taken once; _dong_fd resets self._fd to -1 on close.
        fd = self._fd
        keep_going = True
        while keep_going:
            payload = self._go_doi.get()
            if payload is None:
                break
            try:
                keep_going = self._write_pty(fd, payload) if CO_PTY else self._write_pipe(payload)
            except (OSError, ValueError, BrokenPipeError):
                keep_going = False

    def _dung_go(self):
        """Wake the writer thread so it exits. If the queue is full, throw pending input away:
        the session is closing and that text has nowhere to go."""
        delivered = False
        while not delivered:
            try:
                self._go_doi.put_nowait(None)
                delivered = True
            except queue.Full:
                # If the writer emptied it in between, the next attempt gets in.
                with contextlib.suppress(queue.Empty):
                    self._go_doi.get_nowait()

    def ngat(self):
        """Ctrl-C. In pty mode the \\x03 byte already travels through go(); this path is for the
        pipe mode, where no tty driver turns the key into a signal."""
        if self.song():
            with contextlib.suppress(Exception):
                if CO_PTY:
                    self.go('\x03')
                elif IS_WINDOWS:
                    self.proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
                else:
                    # Pipe mode on POSIX only happens under tests.
                    self.proc.send_signal(signal.SIGINT)

    def doi_co(self, cols, rows):
        low, high, _ = COLS_RANGE
        self.cols = _clamp_int(cols, low, high, self.cols)
        low, high, _ = ROWS_RANGE
        self.rows = _clamp_int(rows, low, high, self.rows)
        self._dat_co(self.cols, self.rows)

    def _dat_co(self, cols, rows):
        # The pipe mode has no window size to report.
        if CO_PTY and self._fd >= 0:
            with contextlib.suppress(OSError):
                fcntl.ioctl(self._fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))

    # ---- viewers ----
    def gan(self):
        """Attach a viewer. Its queue already holds the saved screen for an instant repaint."""
        viewer = asyncio.Queue(maxsize=VIEWER_QUEUE_LIMIT)
        self._viewers.append(viewer)
        self.roi_luc = 0.0
        if self.screen:
            viewer.put_nowait({'type': 'out', 'data': self.screen})
        if not self.song():
            viewer.put_nowait({'type': 'exit', 'code': self.ma_thoat})
        return viewer

    def go_ra(self, q):
        if q in self._viewers:
            self._viewers.remove(q)
        if not self._viewers:
            self.roi_luc = time.time()

    # ---- closing ----
    def dong(self):
        """Close the shell: kill the process first, close the fd after, all off the loop.

        The order is what prevents a hang seen in the field. The old code closed the master on
        the event loop while the reader thread sat in os.read on the same fd. On macOS, close()
        on an fd with a read in progress waits for that read, which waited for a silent shell:
        the loop froze for good and the server ignored SIGTERM (uvloop handles signals through
        loop callbacks). Killing the shell first makes the read fail with EIO, so close has
        nothing to wait for; and if something still hangs (a grandchild that called setsid and
        holds the slave), only this background thread is stuck, never the loop."""
        closer = threading.Thread(target=self._giet_va_dong, args=(self.proc,), daemon=True)
        closer.start()

    def _giet_va_dong(self, p):
        still_running = p is not None and p.poll() is None
        if still_running:
            self._kill(p)
        self._dong_fd()

    def _leads_own_group(self, proc) -> bool:
        """Whether the shell leads a process group of its own.

        Asked before every killpg, and it earns its place: while testing the pipe branch on
        Linux, killpg sent SIGHUP to the caller's own group and took the whole test run down.
        In real Naota the POSIX branch always calls setsid, but a wrong "cannot happen" here
        would kill the server, so a check beats trust."""
        try:
            group = os.getpgid(proc.pid)
        except (AttributeError, OSError):
            return False
        return group == proc.pid

    def _kill(self, proc):
        # Kill the whole group when possible: setsid gave the shell its own group, which also
        # holds whatever it started (npm, python...). Killing only the shell leaves orphans.
        whole_group = not IS_WINDOWS and self._leads_own_group(proc)

        def send(signal_name, fallback):
            # Looked up by name only on the group path: Windows has no SIGHUP or SIGKILL.
            if whole_group:
                os.killpg(proc.pid, getattr(signal, signal_name))
            else:
                fallback()

        try:
            send('SIGHUP', proc.terminate)
        except (ProcessLookupError, OSError):
            return
        try:
            proc.wait(timeout=3)
        except Exception:
            with contextlib.suppress(ProcessLookupError, OSError):
                send('SIGKILL', proc.kill)

    def _dong_fd(self):
        # Two paths end here: the killer thread from dong(), and _het() on the loop when the
        # shell exits by itself. Take-and-clear under the lock so exactly one side closes: a
        # second close on the same number, after the OS reused it, would shut someone else's fd.
        with self._fd_lock:
            taken, self._fd = self._fd, -1
        if taken > -1:
            with contextlib.suppress(OSError):
                os.close(taken)
        # Every close path passes here, so the writer thread is released here too.
        self._dung_go()


class Kho:
    """All open sessions. The server shares one instance, `KHO` below."""

    def __init__(self):
        self._phien = {}
        self._sweeper = None

    def danh_sach(self):
        return [session.summary() for session in self._phien.values()]

    def lay(self, sid):
        return self._phien.get(sid or '')

    def _cap_message(self, alive: int) -> str:
        return localefmt.chu(
            f'Đang mở {alive} phiên terminal rồi (tối đa {MAX_PHIEN}). '
            'Đóng bớt một phiên rồi thử lại.',
            f'{alive} terminal sessions are already open (max {MAX_PHIEN}). '
            'Close one and try again.',
        )

    def mo(self, sid, cwd, cols, rows, loop, extra_env=None):
        """Re-attach to session `sid` while it lives, otherwise open a new one.

        Raises RuntimeError at the session cap; the caller shows that message instead of
        quietly opening more."""
        self.don()
        existing = self.lay(sid)
        if existing is not None and existing.song():
            existing.doi_co(cols, rows)
            return existing
        if existing is not None:
            self._drop(existing)
        alive = sum(1 for session in self._phien.values() if session.song())
        if alive >= MAX_PHIEN:
            raise RuntimeError(self._cap_message(alive))
        fresh = Phien(uuid.uuid4().hex[:12], cwd, cols, rows, loop, extra_env=extra_env)
        self._phien[fresh.id] = fresh
        self._ensure_sweeper(loop)
        return fresh

    def dong(self, sid):
        session = self.lay(sid)
        if session:
            self._drop(session)
            return True
        return False

    def dong_het(self):
        for session in [*self._phien.values()]:
            self._drop(session)

    def don(self):
        """Drop sessions whose shell died and sessions nobody watched for too long."""
        for session in [*self._phien.values()]:
            dead_and_unwatched = not session.song() and not session.viewer_count()
            left_at = session.roi_luc
            if dead_and_unwatched or (left_at and time.time() - left_at > REAP_GIAY):
                self._drop(session)

    def _drop(self, session):
        self._phien.pop(session.id, None)
        session.dong()

    def _ensure_sweeper(self, loop):
        running = self._sweeper is not None and not self._sweeper.done()
        if running:
            return
        try:
            self._sweeper = loop.create_task(self._sweep_forever())
        except RuntimeError:
            self._sweeper = None

    async def _sweep_forever(self):
        while self._phien:
            await asyncio.sleep(60)
            with contextlib.suppress(Exception):
                self.don()
        self._sweeper = None


KHO = Kho()


def trang_thai(cwd):
    """Payload of GET /terminal/status: enough for the UI to tell the truth about the mode."""
    argv = shell_argv()
    shell_name = Path(argv[0]).name if argv else ''
    return dict(
        bat=bat(),
        che_do=che_do(),
        shell=shell_name,
        cwd=str(cwd),
        phien=KHO.danh_sach(),
        max_phien=MAX_PHIEN,
        reap_phut=REAP_GIAY // 60,
    )


# ---- small helpers ----
def _clamp_int(value, low: int, high: int, fallback: int) -> int:
    try:
        number = int(value)
    except (ValueError, TypeError):
        return fallback
    return min(high, max(low, number))


def _cat_dem(s):
    """Keep the tail of the screen within MAN_TOI_DA, starting at a line boundary.

    Cutting through an ANSI escape sequence would paint junk like `[38;5;` on the next repaint.
    Moving forward to the next newline (when one is close) avoids that in practice."""
    if len(s) > MAN_TOI_DA:
        tail = s[-MAN_TOI_DA:]
        newline_at = tail.find('\n')
        near_start = -1 < newline_at < 4096
        return tail[newline_at + 1 :] if near_start else tail
    return s


def _day(q, goi):
    """Give a packet to a viewer; when its queue is full, drop the OLDEST packet.

    A slow viewer (frozen tab, poor network) must never stall the shell; losing a few old lines
    is better than freezing the whole session."""
    with contextlib.suppress(asyncio.QueueFull):
        q.put_nowait(goi)
        return
    with contextlib.suppress(Exception):
        q.get_nowait()
        q.put_nowait(goi)
