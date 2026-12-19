"""After a dropped connection on Windows, the server has to go on answering.

    python tests/run.py accept_guard        (no network, no grok binary needed)

One incident with two halves. The event loop stalled for a few seconds, a browser abandoned a
connection that was still waiting, accept failed with WinError 64, and asyncio shut the listening
port. The process stayed alive yet turned away every new connection until it was restarted.

1. `accept_guard`: a single failed accept must leave the listener open (Windows only).
2. `GrokCLI.query`: `grok --help` has to run on a worker thread, never on the event loop.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import inspect
import io
import os
import sys
import tempfile
import threading
from asyncio import base_events, proactor_events

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-accepttest-')

import accept_guard  # noqa: E402
import grok_cli  # noqa: E402

failed_labels = []


def record(label, passed, extra=''):
    detail = f'  [{extra}]' if extra and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{detail}')
    if not passed:
        failed_labels.append(label)


# --- Part 1: a WinError 64 style accept failure leaves the port open and serving --------------
WINERROR_64 = OSError(22, 'The specified network name is no longer available', None, 64, None)


async def _fetch_reply(port):
    """Open one connection and say whether the server answered b'ok'."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), 2)
        answer = await asyncio.wait_for(reader.read(2), 2)
        writer.close()
    except Exception:  # noqa: BLE001
        return False
    return answer == b'ok'


async def _say_ok(reader, writer):
    writer.write(b'ok')
    await writer.drain()
    writer.close()


async def serve_across_one_failed_accept():
    from asyncio import windows_events

    proactor = windows_events.IocpProactor
    stock_accept = proactor.accept
    calls = 0

    def second_accept_fails(self, listener):
        nonlocal calls
        calls += 1
        if calls != 2:
            return stock_accept(self, listener)
        failed = asyncio.get_running_loop().create_future()
        failed.set_exception(WINERROR_64)
        return failed

    proactor.accept = second_accept_fails
    try:
        server = await asyncio.start_server(_say_ok, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        replies = []
        for _attempt in range(4):
            replies.append(await _fetch_reply(port))
            await asyncio.sleep(0.2)
        listening = bool(server.sockets) and server.sockets[0].fileno() != -1
        server.close()
        return replies, listening
    finally:
        proactor.accept = stock_accept


if sys.platform != 'win32':
    record('accept_guard is a no-op off Windows', accept_guard.install() is False)
else:
    record('accept_guard installs on Windows', accept_guard.install() is True)
    replies, listening = asyncio.run(serve_across_one_failed_accept())
    record('every connection is served across one failed accept', replies == [True] * 4, replies)
    record('the listening socket is still open', listening)


# --- Part 2: the `grok --help` probe runs on a worker thread ---------------------------------
class SpawnReached(Exception):
    """Raised where the real CLI would be started, so nothing is ever launched."""


async def thread_of_help_probe():
    probed_on = []
    stock_help = grok_cli._help_text

    def note_thread():
        probed_on.append(threading.current_thread())
        return ''

    def refuse_to_spawn(*_args, **_kwargs):
        raise SpawnReached()

    grok = grok_cli.GrokCLI(cwd=tempfile.gettempdir())
    grok.cli_path = 'grok-not-installed'
    grok._build_args = refuse_to_spawn
    grok_cli._help_text = note_thread
    try:
        with contextlib.suppress(SpawnReached):
            async for _event in grok.query('hi'):
                pass
    finally:
        grok_cli._help_text = stock_help
    return probed_on[0] if probed_on else None


probe_thread = asyncio.run(thread_of_help_probe())
record('GrokCLI.query probes `--help` before building the command line', probe_thread is not None)
record(
    'the `--help` probe runs in a worker thread',
    probe_thread is not None and probe_thread is not threading.main_thread(),
    getattr(probe_thread, 'name', None),
)


# --- Part 3: a failed accept FUTURE backs off, like a synchronous failure --------------------
# The guard once accepted again straight away. A listener that is itself broken fails every
# future at once, so that became a busy loop eating CPU. The fakes below cover just enough of
# the proactor loop for `_start_serving` (accept, call_soon/call_later, transports) to run on any
# platform.
class FakeFuture:
    def __init__(self):
        self.error = None
        self.value = None
        self.done_callbacks = []

    def result(self):
        if self.error is None:
            return self.value
        raise self.error

    def exception(self):
        return self.error

    def cancelled(self):
        return False

    def add_done_callback(self, callback):
        self.done_callbacks.append(callback)

    def finish(self, exc=None, value=None):
        self.error = exc
        self.value = value
        for callback in self.done_callbacks:
            callback(self)


class FakeListenSocket:
    def fileno(self):
        return 7


class FakeConnection:
    def close(self):
        return None


class FakeProactorLoop:
    """Stands in for both the loop and its proactor."""

    def __init__(self):
        self._proactor = self
        self._accept_futures = {}
        self.pending = []
        self.soon = []
        self.later = []
        self.served = []

    def accept(self, sock):
        self.pending.append(FakeFuture())
        return self.pending[-1]

    def call_soon(self, callback):
        self.soon.append(callback)

    def call_later(self, wait, callback):
        self.later.append((wait, callback))

    def is_closed(self):
        return False

    def _make_socket_transport(self, conn, protocol, extra=None, server=None):
        self.served.append(conn)


def run_backoff_scenario():
    loop = FakeProactorLoop()
    accept_guard._last_log = 0.0
    accept_guard._dropped = 0
    stderr_text = io.StringIO()
    waits = []
    immediate_retries = 0
    with contextlib.redirect_stderr(stderr_text):
        accept_guard._start_serving(loop, lambda: object(), FakeListenSocket())
        loop.soon.pop()()
        for _failure in range(8):
            before = len(loop.pending)
            loop.pending[-1].finish(
                OSError(22, 'The specified network name is no longer available')
            )
            immediate_retries += len(loop.pending) - before
            if not loop.later:
                break
            wait, retry = loop.later.pop()
            waits.append(wait)
            retry()
        before = len(loop.pending)
        loop.pending[-1].finish(value=(FakeConnection(), ('127.0.0.1', 5000)))
        accepted_next = bool(loop.served) and len(loop.pending) == before + 1 and not loop.later
        loop.pending[-1].finish(OSError(64, 'dropped'))
        wait_after_serve = loop.later[-1][0] if loop.later else None
    guard_lines = [line for line in stderr_text.getvalue().splitlines() if '[accept guard]' in line]
    return waits, immediate_retries, accepted_next, wait_after_serve, guard_lines


waits, immediate_retries, accepted_next, wait_after_serve, guard_lines = run_backoff_scenario()
record(
    'a failed accept future is not followed by an immediate accept',
    immediate_retries == 0,
    immediate_retries,
)
record(
    'it waits, doubling up to the cap',
    waits == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0, 1.0],
    waits,
)
record('a served connection accepts the next one at once', accepted_next)
record(
    'the backoff starts again from the minimum after a served connection',
    wait_after_serve == accept_guard.RETRY_MIN_S,
    wait_after_serve,
)
record(
    'the log line is rate limited across those failures', len(guard_lines) == 1, len(guard_lines)
)


# --- Part 4: the replacement takes every argument this Python's asyncio passes ---------------
# An earlier guard stopped every Windows server on Python 3.15 at start-up: asyncio's
# Server._start_serving passes `context=`, the guard's copy did not accept it, and a TypeError
# followed. install() now compares signatures before it swaps anything.
stock_serving = proactor_events.BaseProactorEventLoop._start_serving
if stock_serving is not accept_guard._start_serving:
    record(
        "the guard takes every parameter of this Python's stock accept loop",
        accept_guard.unknown_params(stock_serving) == [],
        accept_guard.unknown_params(stock_serving),
    )

# Read the exact call from this Python's own asyncio source rather than assuming it.
server_passes_context = 'context=' in inspect.getsource(base_events.Server._start_serving)
context_kwarg = {'context': None} if server_passes_context else {}
try:
    loop = FakeProactorLoop()
    positional = (loop, lambda: object(), FakeListenSocket(), None, None, 100, None, None)
    accept_guard._start_serving(*positional, **context_kwarg)
    call_outcome = len(loop.soon) == 1
except TypeError as exc:
    call_outcome = exc
record("the guard accepts the call this Python's Server makes", call_outcome is True, call_outcome)
record(
    'the guard accepts context= (3.15) on every Python',
    'context' in inspect.signature(accept_guard._start_serving).parameters,
)


def future_stock_serving(
    self,
    protocol_factory,
    sock,
    sslcontext=None,
    server=None,
    backlog=100,
    ssl_handshake_timeout=None,
    ssl_shutdown_timeout=None,
    context=None,
    new_thing=None,
):
    """A stock accept loop from some later Python, with one parameter the guard does not know."""


record(
    'a parameter the guard does not know is reported',
    accept_guard.unknown_params(future_stock_serving) == ['new_thing'],
    accept_guard.unknown_params(future_stock_serving),
)


@contextlib.contextmanager
def pretend_windows_with(serving):
    """Make the platform look like Windows and swap the proactor's accept loop for a while."""
    real_platform = sys.platform
    real_serving = proactor_events.BaseProactorEventLoop._start_serving
    sys.platform = 'win32'
    proactor_events.BaseProactorEventLoop._start_serving = serving
    try:
        yield
    finally:
        sys.platform = real_platform
        proactor_events.BaseProactorEventLoop._start_serving = real_serving


# install() on a Windows Python whose asyncio has a parameter the guard does not know: the guard
# steps aside and the stock asyncio method stays put.
why_text = io.StringIO()
with pretend_windows_with(future_stock_serving):
    with contextlib.redirect_stderr(why_text):
        installed = accept_guard.install()
    stock_kept = proactor_events.BaseProactorEventLoop._start_serving is future_stock_serving
record(
    'install() stands aside on an asyncio it does not know',
    installed is False and stock_kept,
    (installed, stock_kept),
)
record('and says why in one line', 'new_thing' in why_text.getvalue(), why_text.getvalue())


# install() must never raise, whatever breaks inside it: starting without the guard beats not
# starting at all.
try:
    with pretend_windows_with(property(lambda self: None)):
        with contextlib.redirect_stderr(io.StringIO()):
            install_result = accept_guard.install()
    install_error = None
except Exception as exc:  # noqa: BLE001
    install_result = None
    install_error = exc
record(
    'install() never raises',
    install_error is None and install_result is False,
    (install_result, install_error),
)


print()
if failed_labels:
    print(f'RED {len(failed_labels)}: ' + '; '.join(failed_labels))
else:
    print('GREEN: all passed')
sys.exit(1 if failed_labels else 0)
