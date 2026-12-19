"""Minimal Chrome DevTools Protocol plumbing for the Browser page (browser_panel.py).

Playwright is not used here on purpose: the page needs only a few CDP commands (tabs, screencast, input,
cookies), the Python Playwright package is not one of Naota's dependencies, and the Playwright MCP that the AI
drives is meant to be a different browser (docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt, D1 and D6).

How Naota reaches Chromium:
- PipeTransport, on Linux and macOS, with `--remote-debugging-pipe`: commands go in on fd 3, replies come out on
  fd 4, every message is JSON text closed by a NUL byte. There is no network port, so no other local process can
  attach and read the profile's cookies.
- WebSocketTransport, on Windows (a child there cannot inherit fd 3 and 4): `--remote-debugging-port=0` bound to
  127.0.0.1, the port taken from DevToolsActivePort in the profile folder.

A single CdpConnection serves every tab in "flat" mode, where tab traffic is tagged with its sessionId.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Awaitable, Callable

# Upper bound for one message: a 2x phone screencast frame is a few hundred KB of base64, a full cookie dump of
# a busy profile a few MB.
MAX_MESSAGE = 64 << 20
DEFAULT_TIMEOUT: float = 20.0

_CLOSED = 'connection closed'


class CdpError(Exception):
    """A CDP command did not succeed: an error reply, no reply in time, or a dead connection."""

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code: int = code


def _ignore(*_args) -> None:
    """Placeholder callback until a CdpConnection installs its own."""


class _NulFramedReader(asyncio.Protocol):
    """Cuts the byte stream of the reply pipe into NUL-terminated messages."""

    def __init__(self, deliver: Callable[[bytes], None], hang_up: Callable[[], None]) -> None:
        self._pending = bytearray()
        self._deliver = deliver
        self._hang_up = hang_up

    def data_received(self, data: bytes) -> None:
        pieces = data.split(b'\0')
        if len(pieces) == 1:
            # No terminator in this chunk; the unfinished message only grows.
            self._pending.extend(data)
        else:
            pieces[0] = bytes(self._pending) + pieces[0]
            self._pending = bytearray(pieces.pop())
            for frame in pieces:
                if frame:
                    self._deliver(frame)
        if len(self._pending) > MAX_MESSAGE:
            # No terminator after this much means a broken peer, not a large frame: drop it instead of growing.
            self._pending = bytearray()

    def connection_lost(self, exc: Exception | None) -> None:
        self._hang_up()


class PipeTransport:
    """Chromium launched with --remote-debugging-pipe, spoken to over two OS pipes."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self._fds = (read_fd, write_fd)
        self._out = None
        self._in = None
        self.on_message: Callable[[bytes], None] = _ignore
        self.on_close: Callable[[], None] = _ignore

    async def start(self) -> None:
        running = asyncio.get_running_loop()
        read_fd, write_fd = self._fds
        reader_file = os.fdopen(read_fd, 'rb', buffering=0)
        writer_file = os.fdopen(write_fd, 'wb', buffering=0)

        # Look the callbacks up at call time: the connection installs them after the transport is built.
        def make_reader() -> _NulFramedReader:
            return _NulFramedReader(lambda frame: self.on_message(frame), lambda: self.on_close())

        self._in, _protocol = await running.connect_read_pipe(make_reader, reader_file)
        self._out, _protocol = await running.connect_write_pipe(asyncio.Protocol, writer_file)

    async def send(self, text: str) -> None:
        out = self._out
        if out is None or out.is_closing():
            raise CdpError(_CLOSED)
        out.write(text.encode('utf-8') + b'\0')

    async def close(self) -> None:
        for pipe in (self._out, self._in):
            if pipe is None:
                continue
            # The child may have closed its end already.
            with contextlib.suppress(Exception):
                pipe.close()


class WebSocketTransport:
    """Chromium launched with --remote-debugging-port=0 (the Windows path)."""

    def __init__(self, url: str) -> None:
        self._endpoint = url
        self._socket = None
        self._reader_task: asyncio.Task | None = None
        self.on_message: Callable[[bytes], None] = _ignore
        self.on_close: Callable[[], None] = _ignore

    async def start(self) -> None:
        import websockets

        self._socket = await websockets.connect(
            self._endpoint, max_size=MAX_MESSAGE, ping_interval=None, open_timeout=10
        )
        self._reader_task = asyncio.create_task(self._read_forever())

    async def _read_forever(self) -> None:
        try:
            async for frame in self._socket:
                if isinstance(frame, str):
                    frame = frame.encode('utf-8')
                self.on_message(frame)
        except Exception:  # noqa: BLE001 - however the socket ends, the browser is gone
            return
        finally:
            self.on_close()

    async def send(self, text: str) -> None:
        if self._socket is None:
            raise CdpError(_CLOSED)
        try:
            await self._socket.send(text)
        except Exception as exc:  # noqa: BLE001
            raise CdpError(f'{_CLOSED}: {type(exc).__name__}') from exc

    async def close(self) -> None:
        if self._socket is not None:
            with contextlib.suppress(Exception):
                await self._socket.close()
        if self._reader_task is not None:
            self._reader_task.cancel()


EventHandler = Callable[[str, dict, str], Awaitable[None] | None]


def _log(text: str) -> None:
    print(f'[browser] {text}', file=sys.stderr)


class CdpConnection:
    """Pairs replies with their commands by id and hands every event to one callback.

    `on_event(method, params, session_id)` sees events in the order they arrive. When it returns a coroutine,
    that coroutine runs as a separate task, so a slow handler cannot hold up reading.
    """

    def __init__(self, transport, on_event: EventHandler | None = None) -> None:
        self._transport = transport
        self._last_id = 0
        self._pending: dict = {}
        self._handler = on_event
        self._handler_tasks: set = set()
        self.closed = asyncio.Event()
        transport.on_message = self._on_frame
        transport.on_close = self._on_hang_up

    async def start(self) -> None:
        await self._transport.start()

    def _on_frame(self, raw: bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError:  # not JSON: nothing to route
            return
        reply_id = message.get('id')
        if reply_id is not None:
            waiter = self._pending.pop(reply_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(message)
            return
        method = message.get('method')
        if method and self._handler is not None:
            self._dispatch(method, message.get('params') or {}, message.get('sessionId') or '')

    def _dispatch(self, method: str, params: dict, session_id: str) -> None:
        try:
            outcome = self._handler(method, params, session_id)
        except Exception as exc:  # noqa: BLE001 - a single bad event must not stop the reader
            _log(f'event {method} failed: {type(exc).__name__}: {exc}')
            return
        if not asyncio.iscoroutine(outcome):
            return
        task = asyncio.ensure_future(outcome)
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_finished)

    def _handler_finished(self, task: asyncio.Task) -> None:
        self._handler_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        # A CdpError inside a handler only means its tab went away meanwhile.
        if exc is not None and not isinstance(exc, CdpError):
            _log(f'event handler failed: {type(exc).__name__}: {exc}')

    def _on_hang_up(self) -> None:
        if not self.closed.is_set():
            self._fail_pending()

    def _fail_pending(self) -> None:
        self.closed.set()
        waiters, self._pending = list(self._pending.values()), {}
        for waiter in waiters:
            if not waiter.done():
                waiter.set_exception(CdpError(_CLOSED))

    async def call(
        self,
        method: str,
        params: dict | None = None,
        session: str = '',
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        if self.closed.is_set():
            raise CdpError(_CLOSED)
        self._last_id += 1
        command_id = self._last_id
        command = {'id': command_id, 'method': method, 'params': params or {}}
        if session:
            command['sessionId'] = session
        waiter = asyncio.get_running_loop().create_future()
        self._pending[command_id] = waiter
        try:
            await self._transport.send(json.dumps(command, ensure_ascii=False))
            reply = await asyncio.wait_for(waiter, timeout)
        except asyncio.TimeoutError as exc:
            raise CdpError(f'{method}: no answer in {timeout:g}s') from exc
        finally:
            self._pending.pop(command_id, None)
        failure = reply.get('error')
        if not failure:
            return reply.get('result') or {}
        detail = failure.get('message') or failure
        raise CdpError(f'{method}: {detail}', int(failure.get('code') or 0))

    async def call_quiet(
        self,
        method: str,
        params: dict | None = None,
        session: str = '',
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict | None:
        """call() that answers None on failure, for commands that can only fail because the tab is gone."""
        try:
            result = await self.call(method, params, session, timeout)
        except CdpError:
            result = None
        return result

    async def close(self) -> None:
        await self._transport.close()
        self._on_hang_up()
        for leftover in tuple(self._handler_tasks):
            leftover.cancel()


# Executed by a fresh interpreter between the fork and Chromium. Both pipe ends are first copied to numbers of 10
# or more, so placing one on fd 3 or 4 can never clobber the other; then the originals are closed and the
# browser replaces this process.
_FD_SHIM = '\n'.join(
    [
        'import fcntl, os, sys',
        'src_in, src_out = int(sys.argv[1]), int(sys.argv[2])',
        'hi_in = fcntl.fcntl(src_in, fcntl.F_DUPFD, 10)',
        'hi_out = fcntl.fcntl(src_out, fcntl.F_DUPFD, 10)',
        'os.dup2(hi_in, 3)',
        'os.dup2(hi_out, 4)',
        'for spare in {src_in, src_out, hi_in, hi_out} - {3, 4}:',
        '    os.close(spare)',
        'os.execv(sys.argv[3], sys.argv[3:])',
        '',
    ]
)


def pipe_launch_args(executable: str, flags: list) -> tuple[list, int, int, int, int]:
    """Build the argv and the four pipe ends for a --remote-debugging-pipe launch, without preexec_fn.

    Chromium expects its pipes on exactly fd 3 and fd 4. Outside preexec_fn (unsafe in a threaded server) Python
    cannot put an fd on a chosen number in the child, so a small Python shim does it and then execs Chromium,
    which keeps the shim's pid and inherits nothing else. A shell one-liner is not an option: dash, the /bin/sh of
    Debian and Ubuntu, refuses fd numbers above 9 ("Bad fd number") once the server holds a few files.

    Returns (argv, child_read, child_write, parent_read, parent_write). The caller lists child_read and
    child_write in pass_fds and closes them once the child is started.
    """
    # Commands flow parent -> child (fd 3 there); replies flow child (fd 4) -> parent.
    command_read, command_write = os.pipe()
    reply_read, reply_write = os.pipe()
    shim = [sys.executable, '-I', '-S', '-c', _FD_SHIM, str(command_read), str(reply_write)]
    argv = shim + [executable, *flags]
    return argv, command_read, reply_write, reply_read, command_write
