"""The server must keep answering after a dropped connection on Windows.

    python tests/run.py accept_guard        (no network, no grok binary needed)

One incident, two halves: the event loop froze for a few seconds, a browser gave up on a pending
connection, accept failed with WinError 64 and asyncio closed the listening port. The process was
still alive but refused every new connection until restarted.

1. `accept_guard`: one failed accept must not close the listener (Windows only, skipped elsewhere).
2. `GrokCLI.query`: `grok --help` must run in a worker thread, never on the event loop."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import threading

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-accepttest-')

import accept_guard  # noqa: E402
import grok_cli  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


# Part 1: one failed accept (WinError 64 style) must leave the listening port open and serving.
async def _serve_through_failed_accept():
    from asyncio import windows_events

    real_accept = windows_events.IocpProactor.accept
    hits = {'n': 0}

    def flaky_accept(self, listener):
        hits['n'] += 1
        if hits['n'] == 2:
            future = asyncio.get_running_loop().create_future()
            future.set_exception(
                OSError(22, 'The specified network name is no longer available', None, 64, None)
            )
            return future
        return real_accept(self, listener)

    async def handle(reader, stream_writer):
        stream_writer.write(b'ok')
        await stream_writer.drain()
        stream_writer.close()

    async def connect(port):
        try:
            reader, stream_writer = await asyncio.wait_for(
                asyncio.open_connection('127.0.0.1', port), 2
            )
            data = await asyncio.wait_for(reader.read(2), 2)
            stream_writer.close()
            return data == b'ok'
        except Exception:  # noqa: BLE001
            return False

    windows_events.IocpProactor.accept = flaky_accept
    try:
        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        results = []
        for _ in range(4):
            results.append(await connect(port))
            await asyncio.sleep(0.2)
        still_open = bool(server.sockets) and server.sockets[0].fileno() != -1
        server.close()
        return results, still_open
    finally:
        windows_events.IocpProactor.accept = real_accept


if sys.platform == 'win32':
    record('accept_guard installs on Windows', accept_guard.install() is True)
    _replies, _still_open = asyncio.run(_serve_through_failed_accept())
    record('every connection is served across one failed accept', _replies == [True] * 4, _replies)
    record('the listening socket is still open', _still_open)
else:
    record('accept_guard is a no-op off Windows', accept_guard.install() is False)


# Part 2: the `grok --help` probe must run in a worker thread, never on the event loop.
class _StopBeforeSpawn(Exception):
    pass


async def _help_probe_thread():
    seen = {}
    real_help = grok_cli._help_text

    def record_help():
        seen['thread'] = threading.current_thread()
        return ''

    def stop(*_a, **_k):
        raise _StopBeforeSpawn()

    grok = grok_cli.GrokCLI(cwd=tempfile.gettempdir())
    grok.cli_path = 'grok-not-installed'
    grok._build_args = stop
    grok_cli._help_text = record_help
    try:
        async for _ in grok.query('hi'):
            pass
    except _StopBeforeSpawn:
        pass
    finally:
        grok_cli._help_text = real_help
    return seen.get('thread')


_probe_thread = asyncio.run(_help_probe_thread())
record('GrokCLI.query probes `--help` before building the command line', _probe_thread is not None)
record(
    'the `--help` probe runs in a worker thread',
    _probe_thread is not None and _probe_thread is not threading.main_thread(),
    getattr(_probe_thread, 'name', None),
)


# Part 3: when an accept FUTURE fails, the guard has to back off like it does for a synchronous
# failure. It used to accept again immediately; a listener that is itself broken fails every future
# at once, so that turned into a busy loop burning CPU. These fakes are just enough of the proactor
# loop for `_start_serving` (accept, call_soon/call_later, transports), so it runs on any platform.
class _FakeFuture:
    def __init__(self):
        self.exc, self.value, self.callbacks = None, None, []

    def result(self):
        if self.exc is not None:
            raise self.exc
        return self.value

    def exception(self):
        return self.exc

    def cancelled(self):
        return False

    def add_done_callback(self, callback):
        self.callbacks.append(callback)

    def finish(self, exc=None, value=None):
        self.exc, self.value = exc, value
        for callback in self.callbacks:
            callback(self)


class _FakeSock:
    def fileno(self):
        return 7


class _FakeConn:
    def close(self):
        pass


class _FakeLoop:
    def __init__(self):
        self._proactor = self
        self._accept_futures = {}
        self.pending, self.soon, self.later, self.served = [], [], [], []

    def accept(self, sock):
        future = _FakeFuture()
        self.pending.append(future)
        return future

    def call_soon(self, callback):
        self.soon.append(callback)

    def call_later(self, wait, callback):
        self.later.append((wait, callback))

    def is_closed(self):
        return False

    def _make_socket_transport(self, conn, protocol, extra=None, server=None):
        self.served.append(conn)


def _drive_backoff():
    import contextlib
    import io

    fake_loop = _FakeLoop()
    accept_guard._last_log, accept_guard._dropped = 0.0, 0
    log_buf = io.StringIO()
    waits, sync_reaccepts = [], 0
    with contextlib.redirect_stderr(log_buf):
        accept_guard._start_serving(fake_loop, lambda: object(), _FakeSock())
        fake_loop.soon.pop()()
        for _ in range(8):
            count = len(fake_loop.pending)
            fake_loop.pending[-1].finish(
                OSError(22, 'The specified network name is no longer available')
            )
            sync_reaccepts += len(fake_loop.pending) - count
            if not fake_loop.later:
                break
            wait, callback = fake_loop.later.pop()
            waits.append(wait)
            callback()
        count = len(fake_loop.pending)
        fake_loop.pending[-1].finish(value=(_FakeConn(), ('127.0.0.1', 5000)))
        served_then_accepted = (
            bool(fake_loop.served) and len(fake_loop.pending) == count + 1 and not fake_loop.later
        )
        fake_loop.pending[-1].finish(OSError(64, 'dropped'))
        reset = fake_loop.later[-1][0] if fake_loop.later else None
    lines = [x for x in log_buf.getvalue().splitlines() if '[accept guard]' in x]
    return waits, sync_reaccepts, served_then_accepted, reset, lines


_wait_times, _loop_spins, _was_served, _was_reset, _log_lines = _drive_backoff()
record(
    'a failed accept future is not followed by an immediate accept', _loop_spins == 0, _loop_spins
)
record(
    'it waits, doubling up to the cap',
    _wait_times == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0, 1.0],
    _wait_times,
)
record('a served connection accepts the next one at once', _was_served)
record(
    'the backoff starts again from the minimum after a served connection',
    _was_reset == accept_guard.RETRY_MIN_S,
    _was_reset,
)
record('the log line is rate limited across those failures', len(_log_lines) == 1, len(_log_lines))


# Part 4: the replacement method must take every argument this Python's asyncio passes. An earlier
# guard stopped every Windows server on Python 3.15 at startup: asyncio's Server._start_serving
# passes `context=`, the guard's copy did not accept it and raised TypeError. install() now compares
# signatures before swapping anything.
import inspect  # noqa: E402
from asyncio import base_events, proactor_events  # noqa: E402

_orig_serving = proactor_events.BaseProactorEventLoop._start_serving
if _orig_serving is accept_guard._start_serving:
    _orig_serving = None
if _orig_serving is not None:
    record(
        "the guard takes every parameter of this Python's stock accept loop",
        accept_guard.unknown_params(_orig_serving) == [],
        accept_guard.unknown_params(_orig_serving),
    )


# The exact call asyncio makes on this Python, read from its source instead of assumed.
_src = inspect.getsource(base_events.Server._start_serving)
_passes_context = 'context=' in _src
fake_loop = _FakeLoop()
try:
    accept_guard._start_serving(
        fake_loop,
        lambda: object(),
        _FakeSock(),
        None,
        None,
        100,
        None,
        None,
        **({'context': None} if _passes_context else {}),
    )
    _was_called = len(fake_loop.soon) == 1
except TypeError as exc:
    _was_called = exc
record("the guard accepts the call this Python's Server makes", _was_called is True, _was_called)
record(
    'the guard accepts context= (3.15) on every Python',
    'context' in inspect.signature(accept_guard._start_serving).parameters,
)


def _stock_from_the_future(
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
    pass


record(
    'a parameter the guard does not know is reported',
    accept_guard.unknown_params(_stock_from_the_future) == ['new_thing'],
    accept_guard.unknown_params(_stock_from_the_future),
)


# install() on a Windows Python whose asyncio has a parameter the guard does not know: the guard
# stands aside and the stock asyncio method stays in place.
_saved_platform, _saved_serving = sys.platform, proactor_events.BaseProactorEventLoop._start_serving
_stderr_buf = __import__('io').StringIO()
try:
    sys.platform = 'win32'
    proactor_events.BaseProactorEventLoop._start_serving = _stock_from_the_future
    with __import__('contextlib').redirect_stderr(_stderr_buf):
        _was_applied = accept_guard.install()
    _was_kept = proactor_events.BaseProactorEventLoop._start_serving is _stock_from_the_future
finally:
    sys.platform = _saved_platform
    proactor_events.BaseProactorEventLoop._start_serving = _saved_serving
record(
    'install() stands aside on an asyncio it does not know',
    _was_applied is False and _was_kept,
    (_was_applied, _was_kept),
)
record('and says why in one line', 'new_thing' in _stderr_buf.getvalue(), _stderr_buf.getvalue())


# install() must never raise, whatever goes wrong inside it: the server should start without the
# guard rather than not start at all.
try:
    sys.platform = 'win32'
    proactor_events.BaseProactorEventLoop._start_serving = property(lambda self: None)
    with __import__('contextlib').redirect_stderr(__import__('io').StringIO()):
        _install_result = accept_guard.install()
    _error_seen = None
except Exception as exc:  # noqa: BLE001
    _install_result, _error_seen = None, exc
finally:
    sys.platform = _saved_platform
    proactor_events.BaseProactorEventLoop._start_serving = _saved_serving
record(
    'install() never raises',
    _error_seen is None and _install_result is False,
    (_install_result, _error_seen),
)


print()
print(f'RED {len(_failures)}: ' + '; '.join(_failures) if _failures else 'GREEN: all passed')
sys.exit(1 if _failures else 0)
