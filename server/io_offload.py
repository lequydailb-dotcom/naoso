"""Blocking I/O (SQLite, files) moved onto worker threads so the event loop is never held (review T1 R5, GOAL 10).

``run_io`` started life in ``team_runner`` (T1). It lives here since the T3 performance pass so the judge
(``agent_judge``) and the layer-3 pulse can share it without importing ``team_runner``; ``team_runner.run_io`` is
still this very function.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import threading
from typing import Any, Callable, Optional


async def run_io(fn: Callable, *args, undo: Optional[Callable[[Any], Any]] = None, **kwargs) -> Any:
    """Run one blocking unit of I/O on a worker thread without blocking the event loop (review T1, R5).

    A cancellation (repeated ones included) that arrives while the thread is still writing does NOT abandon it.
    The call waits for the thread to finish, runs ``undo(result)`` when given (for example to hand back a slot just
    reserved or release a lock just taken), and only then raises CancelledError. So nothing is left half written,
    no lock is released before its write ends, and no reserved slot is orphaned."""
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    interrupted = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            if work.cancelled():
                # The worker task itself was cancelled (a closing loop cancels every task), so there is nothing left
                # to wait for. Shielding an already cancelled future raises at once, which used to spin here forever.
                raise
            interrupted = True
        except BaseException:  # noqa: BLE001 - the work failed; work.result() below re-raises its error
            break
    if not interrupted:
        return work.result()
    # Cancelled while the thread ran: its outcome is only used to undo it, and the caller sees the cancel.
    if work.exception() is not None:
        raise asyncio.CancelledError()
    if undo is not None:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await run_io(undo, work.result())
    raise asyncio.CancelledError()


async def run_io_quiet(fn: Callable, *args, **kwargs) -> Any:
    """``run_io`` for clean-up on a cancel or error path (handing back or settling a slot). A further cancel still
    waits for the write, then swallows CancelledError so the caller re-raises its own original error. Returns None
    when cancelled."""
    try:
        return await run_io(fn, *args, **kwargs)
    except asyncio.CancelledError:
        return None


def _running_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _is_coroutine_callable(fn) -> bool:
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(
        getattr(fn, '__call__', None)
    )


async def call_hook(fn: Callable, *args, **kwargs) -> Any:
    """Call a host hook (a sender, a handler) without blocking the loop. Coroutine functions run on the loop; plain
    functions, which usually do I/O, run on a worker thread, and a coroutine they hand back is awaited on the loop."""
    if _is_coroutine_callable(fn):
        return await fn(*args, **kwargs)
    value = await run_io(fn, *args, **kwargs)
    return (await value) if inspect.isawaitable(value) else value


class LoopMarker:
    """Records a mark (for example ``ledger.mark_engine``) from the SYNCHRONOUS callback an engine fires right before
    calling the model, without blocking the event loop. On the loop's own thread the write goes to a worker thread
    and its future is kept; on any other thread it is written straight away. Callers ``await marker.wait()`` before
    settling the ledger row, so the mark is always written before the settle."""

    def __init__(self, write: Callable[[], Any]):
        self._record = write
        self.marked = False
        self._in_flight: Optional[asyncio.Future] = None
        self._home_loop = _running_loop()
        self._home_thread = threading.get_ident() if self._home_loop is not None else None

    def _on_home_thread(self) -> bool:
        return self._home_loop is not None and threading.get_ident() == self._home_thread

    def __call__(self) -> None:
        if not self.marked:
            self.marked = True
            if self._on_home_thread():
                self._in_flight = self._home_loop.run_in_executor(None, self._record)
            else:
                self._record()

    async def wait(self) -> None:
        in_flight = self._in_flight
        if in_flight is None:
            return
        try:
            await asyncio.shield(in_flight)
        except asyncio.CancelledError:
            # cancelled while the mark was being written: let the write end (a failure ends the wait), then pass on
            # the cancel
            with contextlib.suppress(Exception):
                while not in_flight.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.shield(in_flight)
            raise
        except Exception:  # noqa: BLE001 - a failed mark must not stop the ledger row from settling
            return
