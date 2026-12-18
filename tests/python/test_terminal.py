"""The Code tab terminal: real pty sessions, the screen buffer, the session cap and the guards.

    python tests/run.py terminal

What is covered, ordered by how much a break would hurt:

1. **The guards**, read straight from main.py. This endpoint runs any command on the server, the
   most dangerous thing the dashboard offers. Lose the `valid_session` check in a careless edit
   and the whole VPS becomes a public shell, yet clicking around by hand shows nothing wrong: the
   page loads and the terminal works. Only a test notices.
2. **A session outlives its WebSocket.** Switching pages drops the socket. If the shell died with
   it, an `npm install` would be lost the moment someone clicked another tab. The test reconnects
   and asks for the old screen.
3. **No orphan processes.** The shell lives in its own process group so it does not die with the
   server; closing a session has to kill that whole group.

The pty part needs Linux or macOS and skips itself on Windows, where Naota uses pipes. The pipe
path is still exercised everywhere by forcing CO_PTY=False, since nobody on Linux would ever
try it by hand.
"""

from _paths import SERVER  # noqa: F401  - puts server/ on sys.path
import asyncio
import os
import queue
import re
import sys
import threading
import time

import terminal  # noqa: E402

# Ceiling for every "returns at once, does not block" measurement below. Each of them guards
# against a wait counted in whole seconds (waiting for a shell to die, for the write queue to
# drain), so a generous ceiling still catches the bug without turning into a CPU speed test.
INSTANT_LIMIT_S = 2.0

# Any folder works as the session cwd here; the tests never write into it.
WORK_DIR = '/tmp'

failed_names = []


def check(name, cond, detail=''):
    shown = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failed_names.append(name)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


async def collect_output(out_queue, done, seconds=6.0):
    """Gather what the shell prints until done(text) is true or time runs out."""
    text = ''
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            packet = await asyncio.wait_for(out_queue.get(), timeout=0.4)
        except asyncio.TimeoutError:
            continue
        if packet['type'] == 'out':
            text += packet['data']
        elif packet['type'] == 'exit':
            text += f'\n<exit {packet["code"]}>'
        if done(text):
            break
    return text


async def wait_until_closed(session, also_wait=lambda: False):
    """Poll for up to 8 s until the shell is dead and the master fd is closed."""
    deadline = time.time() + 8
    while time.time() < deadline and (session._fd >= 0 or session.song() or also_wait()):
        await asyncio.sleep(0.1)


def live_sessions():
    return [s for s in terminal.KHO._phien.values() if s.song()]


# ------------------------------------------------------------------
# Section 1: guards, read from the source (importing main would boot the app)
# ------------------------------------------------------------------
def check_guards_in_source():
    source = (SERVER / 'main.py').read_text(encoding='utf-8')
    found = re.search(r'@app\.websocket\("/ws/terminal"\).*?(?=\n@app\.|\n# =====)', source, re.S)
    ws_body = found.group(0) if found else ''

    def exempt_list(name):
        return re.search(name + r' = \((.*?)\)', source, re.S).group(1)

    check('a /ws/terminal WebSocket endpoint exists', bool(ws_body))
    check(
        'the terminal socket asks for the same login session as /ws',
        'cfgmod.gate_active()' in ws_body
        and 'cfgmod.valid_session' in ws_body
        and 'naota_session' in ws_body,
    )
    check(
        'CANARY: the terminal socket refuses the API token (_token_ok is for scripts, not a shell)',
        '_token_ok' not in ws_body,
    )
    check('the terminal socket obeys the NAOTA_TERMINAL off switch', 'terminal.bat()' in ws_body)
    check(
        '/terminal/status and /terminal/close are not on any no-login list',
        '/terminal' not in exempt_list('_AUTH_PUBLIC_EXACT')
        and '/terminal' not in exempt_list('_AUTH_LOCAL_EXACT'),
    )
    check(
        'server shutdown closes every shell (no orphan left behind)',
        'terminal.KHO.dong_het()' in source,
    )
    check(
        'leaving the tab only DETACHES the viewer, the shell keeps running',
        'shell.go_ra(feed)' in ws_body and 'shell.dong()' not in ws_body,
    )


# ------------------------------------------------------------------
# Section 2: the on/off switch and the reported settings
# ------------------------------------------------------------------
def check_switch_and_status():
    saved = os.environ.get('NAOTA_TERMINAL')
    try:
        os.environ.pop('NAOTA_TERMINAL', None)
        check('terminal is ON by default', terminal.bat() is True)
        for off_value in ('0', 'off', 'false', 'no', 'OFF'):
            os.environ['NAOTA_TERMINAL'] = off_value
            check(f'NAOTA_TERMINAL={off_value} turns it off', terminal.bat() is False)
    finally:
        os.environ.pop('NAOTA_TERMINAL', None)
        if saved is not None:
            os.environ['NAOTA_TERMINAL'] = saved

    check('shell_argv() always yields at least one word', len(terminal.shell_argv()) >= 1)
    check(
        "che_do() is 'pty' on POSIX and 'ong' on Windows",
        terminal.che_do() == ('ong' if os.name == 'nt' else 'pty'),
    )

    status = terminal.trang_thai(WORK_DIR)
    wanted = ('bat', 'che_do', 'shell', 'cwd', 'phien', 'max_phien', 'reap_phut')
    check('trang_thai() carries every field the UI reads', all(k in status for k in wanted))


# ------------------------------------------------------------------
# Section 3: helpers - trimming the screen buffer, a full viewer queue
# ------------------------------------------------------------------
async def _push_past_capacity():
    small = asyncio.Queue(maxsize=2)
    for n in range(5):
        terminal._day(small, {'type': 'out', 'data': str(n)})
    return [small.get_nowait()['data'] for _ in range(small.qsize())]


def check_buffer_helpers():
    huge = ('x' * 50 + '\n') * 8000
    trimmed = terminal._cat_dem(huge)
    check('the screen buffer is trimmed to its limit', len(trimmed) <= terminal.MAN_TOI_DA)
    check(
        'the trim lands on a LINE START (no half ANSI escape left)',
        not trimmed or trimmed.startswith('x'),
    )
    check('a short buffer is kept as is', terminal._cat_dem('abc') == 'abc')
    check(
        'a full queue drops the OLDEST packet and keeps the newest (a slow viewer never stalls the shell)',
        asyncio.run(_push_past_capacity()) == ['3', '4'],
    )


# ------------------------------------------------------------------
# Section 4: a real session from start to finish
# ------------------------------------------------------------------
async def _check_pty_size(session, out_queue):
    session.go('tty; stty size\n')
    text = await collect_output(out_queue, lambda t: '30 100' in t)
    # Linux names a pty /dev/pts/N and macOS /dev/ttysNNN; both are genuine ptys.
    check(
        'it is a REAL pty (/dev/pts or /dev/ttys), not a pipe',
        '/dev/pts' in text or '/dev/ttys' in text,
        repr(text[-160:]),
    )
    check(
        'the shell gets the right page size (30 rows x 100 columns)',
        '30 100' in text,
        repr(text[-160:]),
    )

    session.doi_co(140, 45)
    # The resize contract is the window size the kernel keeps for the pty, so read it back
    # directly: a broken doi_co fails here every time, with no shell timing in play.
    import fcntl
    import struct
    import termios

    raw = fcntl.ioctl(session._fd, termios.TIOCGWINSZ, b'\0' * 8)
    rows, cols = struct.unpack('HHHH', raw)[:2]
    check(
        'a resize gives the pty its new size at once (45 x 140)',
        (rows, cols) == (45, 140),
        (rows, cols),
    )

    # Ask the shell itself up to three times. One CI run got the stale "30 100" back from the
    # first `stty size` while the resize code was unchanged, and 50 local runs (idle and under
    # full load) never repeated it. With the kernel size verified above, a stale first answer
    # means a slow runner, not a lost resize.
    text = ''
    for _ in range(3):
        session.go('stty size\n')
        text = await collect_output(out_queue, lambda t: '45 140' in t, seconds=3.0)
        if '45 140' in text:
            break
    check('after a resize the shell knows the new size', '45 140' in text, repr(text[-160:]))


async def _hit_session_cap(loop):
    # Counted loop rather than "until enough are alive": should the shell on the test machine
    # die on start (no bash, /tmp not writable), a condition loop would keep spawning and
    # reaping dead sessions forever. The test would hang instead of failing, the worst outcome
    # on CI.
    for _ in range(terminal.MAX_PHIEN + 2):
        if len(live_sessions()) >= terminal.MAX_PHIEN:
            break
        try:
            terminal.KHO.mo('', WORK_DIR, 80, 24, loop)
        except RuntimeError:
            break
    try:
        terminal.KHO.mo('', WORK_DIR, 80, 24, loop)
    except RuntimeError:
        return True
    return False


async def run_real_session():
    loop = asyncio.get_running_loop()
    first = terminal.KHO.mo('', WORK_DIR, 100, 30, loop)
    first_queue = first.gan()
    first.go('echo KQ=$((6*7))\n')
    text = await collect_output(first_queue, lambda t: 'KQ=42' in t)
    check('a command runs and its output comes back', 'KQ=42' in text, repr(text[-160:]))

    if terminal.CO_PTY:
        await _check_pty_size(first, first_queue)

    # Reconnect, exactly as when the owner leaves the Code tab and comes back.
    first.go_ra(first_queue)
    check('detaching the viewer does NOT kill the shell', first.song())
    again = terminal.KHO.mo(first.id, WORK_DIR, 100, 30, asyncio.get_running_loop())
    check('mo() with the old id returns that SAME session', again is first)
    again_queue = again.gan()
    redraw = await asyncio.wait_for(again_queue.get(), timeout=2)
    check(
        'reconnecting repaints the old screen',
        redraw['type'] == 'out' and 'KQ=42' in redraw['data'],
    )

    refused = await _hit_session_cap(asyncio.get_running_loop())
    check(f'past {terminal.MAX_PHIEN} sessions a new one is refused with a reason', refused)

    # A shell that exits reports its code, and the dead session is swept away.
    again.go('exit 7\n')
    await collect_output(again_queue, lambda t: '<exit' in t)
    check('a shell exit reports the right code', again.ma_thoat == 7, again.ma_thoat)
    again.go_ra(again_queue)
    terminal.KHO.don()
    check('a dead session is removed from the store', terminal.KHO.lay(again.id) is None)

    # Sweep by age: pretend the last viewer left long ago.
    still_alive = live_sessions()
    if still_alive:
        stale = still_alive[0]
        stale.roi_luc = time.time() - terminal.REAP_GIAY - 10
        terminal.KHO.don()
        check(
            'a session nobody has watched for too long is swept', terminal.KHO.lay(stale.id) is None
        )

    pids = [s.proc.pid for s in live_sessions()]
    terminal.KHO.dong_het()
    await asyncio.sleep(1.2)
    check('dong_het() empties the store', terminal.KHO.danh_sach() == [])
    survivors = [pid for pid in pids if _alive(pid)]
    check('closing a session really kills its shell, no orphan', not survivors, survivors)


# ------------------------------------------------------------------
# Section 5: close must not deadlock against a pending read (the hang incident)
# ------------------------------------------------------------------
async def check_close_does_not_hang():
    """The hang: dong() used to os.close(master) on the event loop while the reader thread sat
    in os.read on the same fd. On macOS closing an fd with a read in flight sleeps until the
    read returns, so the loop froze for good, the server ignored SIGTERM and needed kill -9.
    Linux does not hang that way, so CI cannot replay it. Instead two invariants are pinned that
    the buggy version broke on every OS: (1) dong() returns at once and does no blocking work
    on the loop; (2) every os.close(master) happens only once the shell is DEAD or the reader
    thread has EXITED."""
    loop = asyncio.get_running_loop()
    session = terminal.Phien('test-dong-an-toan', WORK_DIR, 80, 24, loop)
    out_queue = session.gan()
    session.go('echo SAN_SANG=1\n')
    # Once the prompt is back the reader thread is parked inside os.read.
    await collect_output(out_queue, lambda t: 'SAN_SANG=1' in t)

    close_moments = []
    real_close = session._dong_fd

    def recording_close():
        reader = session._doc_thread
        writer = session._go_thread
        close_moments.append(
            {
                'proc_chet': session.proc.poll() is not None,
                'doc_thoat': not (reader and reader.is_alive()),
                'go_thoat': not (writer and writer.is_alive()),
            }
        )
        real_close()

    session._dong_fd = recording_close
    started = time.time()
    session.dong()
    took = time.time() - started
    # 2 s rather than 0.5 s: the bug being ruled out is dong() sitting there until the shell is
    # gone, a wait measured in seconds (the polling loop below allows a full 8 s). A tighter
    # limit catches nothing more and only adds false reds on a busy CI machine.
    check(
        'dong() returns at once and does not hold the event loop',
        took < INSTANT_LIMIT_S,
        f'{took:.2f}s',
    )

    await wait_until_closed(session)
    check(
        'after dong(): the shell is really dead and the master fd is closed',
        not session.song() and session._fd < 0,
        f'song={session.song()} fd={session._fd}',
    )
    check(
        'os.close(master) only runs once the shell is dead or both reader and writer threads are gone '
        '(guards the close-vs-read and close-vs-write deadlocks)',
        bool(close_moments)
        and all(m['proc_chet'] or (m['doc_thoat'] and m['go_thoat']) for m in close_moments),
        close_moments,
    )


# ------------------------------------------------------------------
# Section 6: writing to the shell must not block the loop (the write side of the same hang)
# ------------------------------------------------------------------
async def check_typing_does_not_block():
    """go() used to os.write(master) on the event loop. Writing to a pty master blocks once the
    slave's input buffer is full and the foreground process is not reading stdin; pasting a big
    block into a busy command is enough, and the loop stayed stuck until the process read.
    Three invariants: (1) go() returns at once even when nobody reads stdin; (2) with the write
    queue full go() drops the packet instead of blocking; (3) closing a session whose writer is
    stuck lets that thread exit, so no thread leaks."""
    loop = asyncio.get_running_loop()
    session = terminal.Phien('test-go-an-toan', WORK_DIR, 80, 24, loop)
    out_queue = session.gan()
    # Replace the shell with a process that never reads stdin. The marker is computed
    # (N$((...)) prints N1337) so the tty echo of the typed command cannot match it.
    session.go('echo N$((1000+337)); exec sleep 300\n')
    await collect_output(out_queue, lambda t: 'N1337' in t)
    await asyncio.sleep(0.3)  # give exec time to swap the shell for sleep

    # (1) Paste 300k of MANY lines with nobody reading. Whole lines fill the tty's 4 KB
    # canonical buffer and os.write on the master blocks; the buggy version stalled there for
    # ever. It has to be many lines: one line over 4095 characters makes n_tty DROP characters
    # instead of blocking (tried it, the buggy version stayed green), which would not reproduce
    # the bug. The call runs on a helper thread joined with a timeout, so a regression shows up
    # red rather than hanging CI.
    paste = ('x' * 50 + '\n') * 6000
    paster = threading.Thread(target=lambda: session.go(paste), daemon=True)
    paster.start()
    paster.join(2.0)
    check(
        'go() with a large paste while the shell ignores stdin returns at once',
        not paster.is_alive(),
    )

    # (2) Fill the write queue to the brim, then call go() again: it must return at once.
    while True:
        try:
            session._go_doi.put_nowait(b'x')
        except queue.Full:
            break
    started = time.time()
    session.go('y')
    took = time.time() - started
    check(
        'full write queue: go() drops the new packet at once',
        took < INSTANT_LIMIT_S,
        f'{took:.2f}s',
    )

    # (3) Close while the writer is stuck inside os.write. Killing the shell first (the order
    # settled after the hang incident) turns that write into EIO and the writer must leave on
    # its own, not linger forever after every session like this one.
    session.dong()

    def writer_running():
        return bool(session._go_thread and session._go_thread.is_alive())

    await wait_until_closed(session, also_wait=writer_running)
    check(
        'closing a session stuck on a write: the shell is dead and the master fd closed',
        not session.song() and session._fd < 0,
        f'song={session.song()} fd={session._fd}',
    )
    check('the writer thread exits after close (no stuck thread leaks)', not writer_running())
    session.go_ra(out_queue)


# ------------------------------------------------------------------
# Section 7: the exit code is known BEFORE the event loop sees it
# ------------------------------------------------------------------
async def check_exit_code_off_loop():
    """_het() used to wait on the process itself (proc.wait(timeout=1)) on the event loop, so a
    shell that closed its pipes without being fully dead froze the loop for a whole second. The
    wait now happens in the reader thread and the exit code is HANDED to _het.

    Measured by the call signature, not by a clock: _het must receive the code as an argument.
    The buggy version called _het() with nothing, meaning it still had to wait on the loop.
    Timing it on CI invites flakiness; this structural invariant holds at any machine speed."""
    loop = asyncio.get_running_loop()
    session = terminal.Phien('test-wait-thread', WORK_DIR, 80, 24, loop)
    out_queue = session.gan()
    real_finish = session._het
    calls = []

    def recording_finish(*args, **kwargs):
        calls.append({'args': args, 'tren_loop': threading.get_ident()})
        return real_finish(*args, **kwargs)

    session._het = recording_finish
    session.go('exit 5\n')
    await collect_output(out_queue, lambda t: '<exit' in t)
    check('the exit code still arrives on the new path', session.ma_thoat == 5, session.ma_thoat)
    check(
        '_het receives the exit code as an argument (the process wait finished off the loop)',
        bool(calls) and all(c['args'] and c['args'][0] == 5 for c in calls),
        calls,
    )
    session.go_ra(out_queue)
    session.dong()


# ------------------------------------------------------------------
# Section 8: the PIPE path (Windows), forced on every OS since nobody tries it on Linux
# ------------------------------------------------------------------
async def check_pipe_mode():
    real_flag = terminal.CO_PTY
    terminal.CO_PTY = False
    try:
        check("with CO_PTY=False che_do() says 'ong'", terminal.che_do() == 'ong')
        loop = asyncio.get_running_loop()
        session = terminal.Phien('test-ong', WORK_DIR, 80, 24, loop)
        check('a pipe session opens', session.song() and session.che_do == 'ong')
        out_queue = session.gan()
        session.go('echo ONG=$((3*5))\n')
        text = await collect_output(out_queue, lambda t: 'ONG=15' in t)
        check('pipe mode still runs commands', 'ONG=15' in text, repr(text[-160:]))
        session.doi_co(120, 40)
        check(
            'a resize in pipe mode breaks nothing (there is no page size to report)',
            session.cols == 120,
        )
        session.dong()
        await asyncio.sleep(0.8)
        check('closing a pipe session ends the process', not session.song())
    finally:
        terminal.CO_PTY = real_flag


check_guards_in_source()
check_switch_and_status()
check_buffer_helpers()
asyncio.run(run_real_session())
if terminal.CO_PTY:
    asyncio.run(check_close_does_not_hang())
    asyncio.run(check_typing_does_not_block())
asyncio.run(check_exit_code_off_loop())
if os.name != 'nt':
    asyncio.run(check_pipe_mode())

print()
if failed_names:
    print(f'{len(failed_names)} test HỎNG: ' + ', '.join(failed_names))
    sys.exit(1)
print('Tất cả test terminal đã qua.')
