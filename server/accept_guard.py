"""Keep the port listening on Windows after an accept fails.

When a browser drops a connection while it is being accepted, asyncio's proactor loop receives an
OSError (WinError 64) and CLOSES the listening socket: the process keeps running but refuses every
new connection until it is restarted. With this guard a failed accept is logged and the loop
accepts again after a short pause (doubling up to RETRY_MAX_S, back to the minimum after the next
connection served); only a socket closed on purpose ends it. Nothing changes off Windows.

The patch replaces a private asyncio method, so its signature has to match the running Python's.
Python 3.15 added `context=` and every server died at startup with a TypeError. Since then
`install()` compares both signatures first: a parameter unknown here means a newer asyncio, and the
guard steps aside (stock asyncio keeps serving, just without the retry) instead of dropping an
argument whose meaning it cannot know."""

from __future__ import annotations

import contextlib
import sys
from inspect import Parameter, signature
from time import monotonic, strftime

RETRY_MIN_S = 0.05
RETRY_MAX_S = 1.0
LOG_EVERY_S = 10.0
# Read and reset by the tests: when the last line was printed, and how many accepts failed so far.
_last_log: float = 0.0
_dropped: int = 0


def _note_failure(exc) -> None:
    """Count a failed accept and print a line about it, at most once per LOG_EVERY_S."""
    global _last_log, _dropped
    _dropped += 1
    moment = monotonic()
    if not _last_log or moment - _last_log >= LOG_EVERY_S:
        _last_log = moment
        # A log line must never stop the accept loop, not even an exception that cannot be printed.
        with contextlib.suppress(Exception):
            stamp = strftime('%Y-%m-%d %H:%M:%S')
            detail = f'{type(exc).__name__}: {exc!a}; total {_dropped}'
            print(
                f'[accept guard] {stamp} accept failed, still listening ({detail})',
                file=sys.stderr,
                flush=True,
            )


def _start_serving(
    self,
    protocol_factory,
    sock,
    sslcontext=None,
    server=None,
    backlog=100,
    ssl_handshake_timeout=None,
    ssl_shutdown_timeout=None,
    context=None,
):
    """The proactor accept loop, kept alive through failed accepts."""
    # `context` (3.15+) is taken and ignored, as the stock proactor loop does: it only feeds the
    # selector loop's per-connection tasks, while the proactor builds transports straight from the
    # accept callback.
    from asyncio.exceptions import CancelledError

    pause = [RETRY_MIN_S]
    tls_timeouts = {
        'ssl_handshake_timeout': ssl_handshake_timeout,
        'ssl_shutdown_timeout': ssl_shutdown_timeout,
    }

    def stopped() -> bool:
        return sock.fileno() == -1 or self.is_closed()

    def later(exc) -> None:
        """Accept again after the current pause, which then doubles up to RETRY_MAX_S."""
        _note_failure(exc)
        if not stopped():
            self.call_later(pause[0], accept_next)
            pause[0] = min(pause[0] * 2, RETRY_MAX_S)

    def attach(connection, addr):
        """Give an accepted connection its protocol and transport."""
        handler = protocol_factory()
        peer = {'peername': addr}
        if sslcontext is None:
            return self._make_socket_transport(connection, handler, extra=peer, server=server)
        return self._make_ssl_transport(
            connection,
            handler,
            sslcontext,
            server_side=True,
            extra=peer,
            server=server,
            **tls_timeouts,
        )

    def serve(connection, addr) -> None:
        pause[0] = RETRY_MIN_S
        try:
            attach(connection, addr)
        except Exception as exc:  # noqa: BLE001 - a broken connection must not end the listener
            connection.close()
            _note_failure(exc)

    def collect(done) -> None:
        """Serve what a finished accept produced, then accept the next connection."""
        try:
            connection, addr = done.result()
        except CancelledError:
            sock.close()
        except OSError as error:
            # Only this connection is lost. The next accept waits the same pause as a failed
            # direct accept: one dropped connection waits RETRY_MIN_S, while a listener that is
            # itself broken fails every future at once, and accepting again immediately would
            # spin the CPU (the log line is rate limited in `_note_failure`).
            later(error)
        else:
            if connection is not None:
                serve(connection, addr)
            listen()

    def listen() -> None:
        try:
            pending = self._proactor.accept(sock)
        except OSError as error:
            later(error)
        else:
            self._accept_futures[sock.fileno()] = pending
            pending.add_done_callback(accept_next)

    def accept_next(done=None) -> None:
        if stopped():
            # Read the exception of a finished future so asyncio does not warn it was never retrieved.
            if done is not None and not done.cancelled():
                done.exception()
        elif done is None:
            listen()
        else:
            collect(done)

    self.call_soon(accept_next)


def _parameters(function):
    """The signature parameters of `function`, or None when they cannot be read."""
    with contextlib.suppress(TypeError, ValueError):
        return signature(function).parameters
    return None


def unknown_params(stock) -> list[str]:
    """Parameters of the stock `_start_serving` ours does not take; empty means it is safe to swap."""
    known, offered = _parameters(_start_serving), _parameters(stock)
    if known is None or offered is None:
        # A signature that cannot be read counts as unsafe.
        return ['<signature unreadable>']
    catch_all = (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD)
    return [
        name for name, param in offered.items() if name not in known and param.kind not in catch_all
    ]


def _swap() -> bool:
    from asyncio.proactor_events import BaseProactorEventLoop

    stock = BaseProactorEventLoop._start_serving
    unknown = [] if stock is _start_serving else unknown_params(stock)
    if unknown:
        version = sys.version.split()[0]
        print(
            f"[accept guard] not applied: this Python ({version}) passes {', '.join(unknown)} to "
            "asyncio's accept loop, which the guard does not know yet; "
            'stock asyncio serves instead',
            file=sys.stderr,
            flush=True,
        )
    else:
        BaseProactorEventLoop._start_serving = _start_serving
    return not unknown


def install() -> bool:
    """Patch the proactor loop; True when applied. main.py calls it at import, before serving."""
    # It never raises: a guard that cannot be applied must not keep the server from starting.
    applies = sys.platform == 'win32' and sys.version_info >= (3, 11)
    try:
        applied = applies and _swap()
    except Exception as exc:  # noqa: BLE001 - see above
        message = f'[accept guard] not applied: {type(exc).__name__}: {exc}'
        print(message, file=sys.stderr, flush=True)
        applied = False
    return applied
