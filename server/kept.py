"""Answers the event loop takes from memory rather than waiting on the disk.

Why: GET /health/loop on the owner's VPS (2026-11-09 and 2026-11-13) showed a single `stat` or a
tiny file read now and then taking seconds, once 93 of them, mostly just after an update while the
disk is busy with everything restarting. Anything that asks the disk from the event loop freezes
every page, every bot and the hub for that whole time, and then the container fails its health
check.

A `Value` stands for one such read (a few files' signature, a small JSON store), with these rules:

- Every caller reuses a value younger than `fresh_s` and the disk is not touched.
- The event loop also reuses one younger than RECHECK_S. Past that, a helper thread reads again and
  the loop waits WAIT_S at most: a healthy disk answers well inside it and the caller gets the new
  value, a stalled one does not, so the caller gets the previous value while the read finishes
  behind it. Calls that come while that read is still out take the previous value with no wait.
- The loop reads for itself only when there is nothing to fall back on: the very first call, or the
  first one after `drop()`.
- Any other thread reads for itself every time, as it did before this module.
- `drop()` forgets the value; code that has just changed the files calls it, so the next call reads.

The upshot: a change made through Naota shows immediately. One made behind its back (a hand edit,
another process) reaches the event loop within RECHECK_S, and other threads immediately.

NAOTA_KEPT_OFF=1 turns the event-loop rules off, so every caller reads for itself again.
"""

from __future__ import annotations

import functools
import os
import sys
from asyncio import events
from collections.abc import Callable
from pathlib import Path as _Path
from queue import SimpleQueue
from threading import Event, Lock, Thread
from time import monotonic
from weakref import WeakSet

# The event loop reuses a value this young without asking. It is also the quiet time after a failed
# helper read, so a read that keeps failing is not retried on every single call.
RECHECK_S = 1.0
# How long the event loop gives a helper read before going on with the previous value. On a healthy
# disk a stat or a small read, thread hand-over included, is far below a millisecond.
WAIT_S = 0.02
# Helper threads shared by all values. A value never has more than one read queued or running, so
# the queue stays as short as the number of values; several threads mean one stalled folder cannot
# hold up the others.
HELPERS = 4

# `report()` lists a read this slow even when no caller had to go on without it.
SLOW_READ_S = 0.3

_queued_reads: SimpleQueue = SimpleQueue()
_helper_threads: list[Thread] = []
_helpers_lock = Lock()
# Every Value still alive, for `report()`.
_live_values: WeakSet = WeakSet()
_live_lock = Lock()


def _helper_main() -> None:
    # Nothing ever queues None, so this runs for as long as the process does.
    for task in iter(_queued_reads.get, None):
        try:
            task()
        except BaseException as exc:  # noqa: BLE001 - a helper outlives anything one read does
            print(f'[kept] helper: {type(exc).__name__}: {exc}', file=sys.stderr)


def _behind(task: Callable[[], None]):
    """Hand `task` to a helper thread. They are daemons, so a read stuck on the disk never blocks
    shutdown."""
    with _helpers_lock:
        if len(_helper_threads) < HELPERS:
            worker = Thread(
                target=_helper_main, name=f'naota-kept-{len(_helper_threads)}', daemon=True
            )
            worker.start()
            _helper_threads.append(worker)
    _queued_reads.put(task)


def on_loop() -> bool:
    """Whether the calling thread is running an asyncio event loop at this moment."""
    if os.environ.get('NAOTA_KEPT_OFF') == '1':
        return False
    # The non-raising form of asyncio.get_running_loop(): None when no loop runs here.
    return events._get_running_loop() is not None


Seconds = float | Callable[[], float]


def _within(age: float, limit: float) -> bool:
    """A kept value `age` seconds old still counts under `limit`; a negative age (the clock went
    back) never does."""
    return 0 <= age < limit


class Value:
    """One disk read, `read()`, whose result is kept for the event loop (see the module text).

    `fresh_s` is how long any caller reuses the value without looking: a number, or a function
    returning one so a module constant can still be changed after import. `key` returns what must
    match for the kept value to count, such as the path being read, so pointing a module at another
    folder never hands back the old folder's value."""

    def __init__(
        self,
        read: Callable[[], object],
        fresh_s: Seconds = 0.0,
        key: Callable[[], object] | None = None,
        name: str = '',
    ):
        self._reader = read
        self._fresh_for = fresh_s
        self._key_of = key
        self.name = name or getattr(read, '__name__', 'value')
        self._guard = Lock()
        # (key, value, monotonic time the read began), always swapped whole and never edited.
        self._state: tuple | None = None
        # Bumped by drop(): a read that began before it must not be kept.
        self._epoch = 0
        # Whether a helper read is queued or running, and when the last one was asked for.
        self._busy, self._last_ask = False, 0.0
        # Diagnostics: helper reads the loop gave up waiting for, disk reads on any thread, the
        # slowest of those.
        self.late = 0
        self.reads = 0
        self.slowest_s = 0.0
        with _live_lock:
            _live_values.add(self)

    def _freshness(self) -> float:
        setting = self._fresh_for
        return float(setting() if callable(setting) else setting)

    def get(self) -> object:
        wanted = None if self._key_of is None else self._key_of()
        snapshot = self._state
        if snapshot is None or snapshot[0] != wanted:
            return self._read_here(wanted)
        _, last, read_at = snapshot
        age = monotonic() - read_at
        fresh = self._freshness()
        if _within(age, fresh):
            return last
        if not on_loop():
            # Off the loop a thread may wait for the disk itself.
            return self._read_here(wanted)
        if _within(age, max(fresh, RECHECK_S)):
            return last
        finished = self._start_helper_read(wanted)
        if finished is None:
            # A helper is already on it, or failed a moment ago: no second wait.
            return last
        if not finished.wait(WAIT_S):
            self.late += 1
            return last
        current = self._state
        if current is None:
            # Dropped while the helper read, so there is nothing to fall back on: as a first call.
            return self._read_here(wanted)
        return current[1] if current[0] == wanted else last

    def _store(self, key: object, value: object, read_at: float, epoch: int) -> None:
        with self._guard:
            if epoch != self._epoch:
                return  # dropped during this read: it may have seen the old files
            current = self._state
            if current is None or current[0] != key or current[2] <= read_at:
                self._state = (key, value, read_at)

    def _count_read(self, started: float) -> None:
        self.reads += 1
        self.slowest_s = max(self.slowest_s, monotonic() - started)

    def _timed_read(self) -> tuple[object, float]:
        """(what the read returned, when it began); counted even when the read raises."""
        started = monotonic()
        try:
            return self._reader(), started
        finally:
            self._count_read(started)

    def _read_here(self, key: object) -> object:
        epoch = self._epoch
        fetched, started = self._timed_read()
        self._store(key, fetched, started, epoch)
        return fetched

    def _start_helper_read(self, key: object) -> Event | None:
        """Queue one read on a helper thread. Returns an event set when it is over, or None when
        no read was queued."""
        asked_at = monotonic()
        with self._guard:
            refused = self._busy or asked_at - self._last_ask < RECHECK_S
            if not refused:
                self._busy, self._last_ask = True, asked_at
        finished = None if refused else Event()
        if finished is not None:
            _behind(functools.partial(self._helper_read, key, finished))
        return finished

    def _helper_read(self, key: object, finished: Event) -> None:
        epoch = self._epoch
        try:
            fetched, started = self._timed_read()
        except Exception as exc:  # noqa: BLE001 - keep the old value; ask again after RECHECK_S
            print(f'[kept] {self.name}: {type(exc).__name__}: {exc}', file=sys.stderr)
        else:
            self._store(key, fetched, started, epoch)
        finally:
            self._busy = False
            finished.set()

    def drop(self):
        """Forget the value, so the next call reads the disk on whatever thread makes it."""
        with self._guard:
            self._state, self._epoch = None, self._epoch + 1

    def age(self) -> float | None:
        """Seconds since the kept value was read, or None when nothing is kept (tests,
        diagnostics)."""
        snapshot = self._state
        if snapshot is None:
            return None
        return monotonic() - snapshot[2]


class Keyed:
    """One `Value` per argument, for a read that takes one (a path); `get(arg)` applies the same
    rules argument by argument.

    It holds `limit` arguments at most and starts over past that, so a caller passing endless
    different paths cannot make it grow without bound."""

    def __init__(
        self,
        read: Callable[[object], object],
        fresh_s: Seconds = 0.0,
        limit: int = 256,
        name: str = '',
    ):
        # `_read` is looked up on every read, so replacing it later still takes effect.
        self._read, self._fresh = read, fresh_s
        self._limit = max(int(limit), 1)
        self.name = name or getattr(read, '__name__', 'values')
        self._values: dict[object, Value] = {}
        self._mutex = Lock()

    def _value_for(self, arg: object) -> Value:
        with self._mutex:
            found = self._values.get(arg)
            if found is not None:
                return found
            created = Value(lambda: self._read(arg), self._fresh, name=f'{self.name}[{arg}]')
            # Full: start over rather than grow.
            table = self._values if len(self._values) < self._limit else {}
            table[arg] = created
            self._values = table
            return created

    def get(self, arg: object) -> object:
        known = self._values.get(arg)
        return (known or self._value_for(arg)).get()

    def drop(self, arg: object = None) -> None:
        """Forget the value of one argument, or of all of them when none is given."""
        with self._mutex:
            doomed = list(self._values) if arg is None else [arg]
            for each in doomed:
                self._values.pop(each, None)


_RESOLVED = Keyed(lambda target: str(_Path(target).resolve()), name='resolved path')


def resolved(path: object) -> str:
    """`str(Path(path).resolve())` under the rules above. Resolving visits every folder of the path
    on disk, and the scheduler does it for every brain on each 30-second beat, on the event loop."""
    return _RESOLVED.get(f'{path}')


def forget_resolved() -> None:
    """Naota created, removed or renamed folders: resolve paths afresh from now on."""
    _RESOLVED.drop(None)


def _row(value: Value) -> dict:
    return {
        'what': value.name,
        'late': value.late,
        'slowest_s': round(value.slowest_s, 3),
        'reads': value.reads,
    }


def report() -> dict:
    """What the disk did behind the event loop, for GET /health/loop: the reads the loop went on
    without (`late`) and the slow ones. An empty `slow` list on a machine that used to freeze means
    the disk has been fine since start; a long one without freezes means the disk was slow but the
    loop did not wait for it."""
    with _live_lock:
        snapshot = list(_live_values)
    noted = [_row(value) for value in snapshot if value.late or value.slowest_s >= SLOW_READ_S]
    noted.sort(key=lambda row: (-row['late'], -row['slowest_s']))
    return {
        'wait_s': WAIT_S,
        'recheck_s': RECHECK_S,
        'late_total': sum(row['late'] for row in noted),
        'slow': noted[:15],
    }
