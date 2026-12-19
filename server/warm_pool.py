"""A bounded pool of engine processes that stay open between the owner's chat turns.

Why (spec toc-do-luot-chat-spec): a turn that must launch `claude` from scratch took 3.4 to 4.9 s
for a one-word answer in our measurements, while a turn on an already running process took 1.3 to
1.6 s, and every MCP server the turn attaches makes the cold case slower still. Keeping one process
per chat forever is not an option either, because memory would grow with the chat count (about
228 MB for an idle `claude`, about 57 MB for an idle `codex app-server`). The rules:

- A chat owns at most one slot. The slot remembers a fingerprint of the engine settings it was
  opened with; a turn whose fingerprint differs throws the slot away and starts cold.
- All slots together may use a quarter of the free memory (or of the container limit), never more
  than 1,200 MB. NAOTA_WARM_BUDGET_MB overrides that, and 0 turns the pool off. To make room the
  pool evicts the idle slot that has waited longest; busy slots are never touched. If no idle slot
  can go, the new process is simply not kept and is closed after its turn, as it always was.
- An idle slot is closed after NAOTA_WARM_IDLE_S seconds (default 300, the lifetime of the
  provider's prompt cache; after that only the start-up time would still be saved).
- When an idle slot closes, the instructions for reopening it ("recipe") are kept, so `prewarm`
  can start the process again as soon as the owner starts typing.

Background jobs and customer bots never come here: they want parallel runs, not a few seconds.
Whenever the pool cannot help, the turn behaves exactly as it would without a pool."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import sys
import threading
import time

# Expected resident size of one warm process, per engine (agy measured at 248-271 MB on 1.5.15).
ENGINE_MB = {'claude': 300, 'codex': 80, 'agy': 300}
UNKNOWN_ENGINE_MB = 300
_IDLE_DEFAULT_S = 300.0
MAX_BUDGET_MB = 1200
# A recipe older than this is not worth a speculative launch. Twelve hours (once one) so a chat left
# over lunch or overnight still comes back warm; recipes are only held in memory, and a stale one
# wastes at most a single launch whose fingerprint no longer fits, paid from the same budget.
RECIPE_TTL_S = 12 * 3600.0
_SWEEP_PERIOD_S = 30.0
# Upper bound for the per-chat tables; one recipe carries engine options plus prompt text (tens of KB).
MAX_RECIPES = 200

_UNKNOWN_FREE_MB = 2048.0
_BYTES_PER_MB = 1024 * 1024
# cgroup v1 writes "unlimited" as a number near 2**63; anything this large means no limit.
_NO_LIMIT_FLOOR = 1 << 60
# Pairs of (limit, current usage) files: cgroup v2 first, v1 as the fallback.
_CGROUP_PATHS = (
    ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory.current'),
    ('/sys/fs/cgroup/memory/memory.limit_in_bytes', '/sys/fs/cgroup/memory/memory.usage_in_bytes'),
)
_POOL_OFF = 'pool_off'


def _float_setting(variable: str, default: float) -> float:
    """A number from the environment; unset, empty or unparsable means `default`."""
    text = os.getenv(variable)
    parsed = default
    if text not in (None, ''):
        with contextlib.suppress(ValueError):
            parsed = float(text)
    return parsed


def idle_s() -> float:
    return max(10.0, _float_setting('NAOTA_WARM_IDLE_S', _IDLE_DEFAULT_S))


def _first_line(path: str) -> str:
    with open(path) as source:
        return source.read().strip()


def _headroom_under(limit_path: str, usage_path: str) -> float | None:
    """MB left below one cgroup memory limit; None when that limit says "unlimited"."""
    limit_text = _first_line(limit_path)
    limit = None if limit_text == 'max' else int(limit_text)
    unlimited = limit is None or not 0 < limit < _NO_LIMIT_FLOOR
    # The usage file is only read when there is a real limit to compare it with.
    return None if unlimited else max(0.0, (limit - int(_first_line(usage_path))) / _BYTES_PER_MB)


def _container_room_mb() -> float | None:
    """Memory still free inside the container, or None when the container sets no limit.
    The first cgroup layout that can be read decides; an unreadable one passes to the next."""
    for limit_path, usage_path in _CGROUP_PATHS:
        with contextlib.suppress(OSError, ValueError):
            return _headroom_under(limit_path, usage_path)
    return None


def _available_on_linux() -> float | None:
    with open('/proc/meminfo') as meminfo:
        host = next(
            (int(row.split()[1]) / 1024 for row in meminfo if row.startswith('MemAvailable:')),
            None,
        )
    readings = [value for value in (host, _container_room_mb()) if value is not None]
    return min(readings) if readings else None


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ('dwLength', ctypes.c_ulong),
        ('dwMemoryLoad', ctypes.c_ulong),
        ('ullTotalPhys', ctypes.c_ulonglong),
        ('ullAvailPhys', ctypes.c_ulonglong),
        ('ullTotalPageFile', ctypes.c_ulonglong),
        ('ullAvailPageFile', ctypes.c_ulonglong),
        ('ullTotalVirtual', ctypes.c_ulonglong),
        ('ullAvailVirtual', ctypes.c_ulonglong),
        ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
    ]


def _available_on_windows() -> float | None:
    report = _MemoryStatusEx()
    report.dwLength = ctypes.sizeof(_MemoryStatusEx)
    filled = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(report))
    return report.ullAvailPhys / _BYTES_PER_MB if filled else None


def _memory_probe():
    """The function that reads free memory on this platform, None when there is none."""
    if sys.platform.startswith('linux'):
        return _available_on_linux
    return _available_on_windows if os.name == 'nt' else None


def free_ram_mb() -> float:
    """Free memory in MB, or 2048 when it cannot be read here. Never raises: a wrong figure only
    changes how big the pool gets, and a chat turn must not fail because of it."""
    reading = None
    with contextlib.suppress(Exception):
        probe = _memory_probe()
        reading = probe() if probe is not None else None
    return _UNKNOWN_FREE_MB if reading is None else float(reading)


def budget_mb(in_use_mb: float = 0.0) -> float:
    """The pool's memory allowance in MB. Free memory is measured with the pool's own processes
    already running, so `in_use_mb` (what they hold) is counted back in before the quarter."""
    if os.getenv('NAOTA_WARM_BUDGET_MB') in (None, ''):
        quarter = (free_ram_mb() + in_use_mb) / 4
        return min(float(MAX_BUDGET_MB), quarter)
    return max(0.0, _float_setting('NAOTA_WARM_BUDGET_MB', 0.0))


def _cost_mb(kind: str) -> int:
    return ENGINE_MB.get(kind, UNKNOWN_ENGINE_MB)


def _say(text: str) -> None:
    print(f'[warm pool] {text}', file=sys.stderr)


def _describe(error: Exception) -> str:
    return f'{type(error).__name__}: {error}'


class Handle:
    """The engine-specific object stored in a slot. Engines subclass it: claude_warm.ClaudeHandle,
    codex_steer.CodexHandle and agy_warm.AgyHandle."""

    kind = ''

    def alive(self) -> bool:
        """Whether the process can still take a turn; the base class has no process."""
        return False

    async def close(self) -> None:
        """Stop the process. The base class has nothing to stop."""


class Slot:
    __slots__ = (
        'key',
        'kind',
        'fingerprint',
        'handle',
        'busy',
        'last_used',
        'loop',
        'recipe',
        'turns',
    )

    def __init__(self, key: str, kind: str, fingerprint: str, handle: Handle, recipe=None):
        self.key, self.kind = key, kind
        self.fingerprint, self.handle = fingerprint, handle
        # `recipe` is an async factory that builds an equivalent Handle, used to reopen later.
        self.recipe = recipe
        # The turn that created the slot is still running on it, and nothing reused it yet.
        self.turns, self.busy = 0, True
        self.last_used = time.monotonic()
        self.loop = asyncio.get_running_loop()

    @property
    def weight(self) -> int:
        return _cost_mb(self.kind)


def _current_loop():
    """The event loop running the caller, or None from synchronous code or another thread."""
    with contextlib.suppress(RuntimeError):
        return asyncio.get_running_loop()
    return None


def _unfit_reason(slot: Slot, kind: str, fingerprint: str, loop) -> str:
    """Empty when this idle slot can serve the turn, otherwise one word saying why not."""
    checks = (
        (slot.kind == kind, 'engine_changed'),
        (slot.fingerprint == fingerprint, 'config_changed'),
        (loop is not None and slot.loop is loop, 'other_loop'),
    )
    for passed, reason in checks:
        if not passed:
            return reason
    return '' if slot.handle.alive() else 'process_died'


def _store_newest(table: dict, key, value) -> None:
    """Put `value` at the end of `table` (insertion order) and trim the oldest entries so that at
    most MAX_RECIPES remain."""
    if key in table:
        del table[key]
    table[key] = value
    surplus = len(table) - MAX_RECIPES
    for old_key in list(table)[: max(0, surplus)]:
        del table[old_key]


# asyncio only keeps weak references to tasks; this set keeps detached ones alive until done.
_BACKGROUND: set = set()


def _keep_alive(task) -> None:
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def _shut(slot: Slot) -> None:
    """Close the process held by `slot`, logging (not raising) any failure."""
    try:
        await slot.handle.close()
    except Exception as error:  # noqa: BLE001
        _say(f'close {slot.kind} {_describe(error)}')


class Pool:
    def __init__(self):
        self._slots: dict[str, Slot] = {}
        # chat key -> (kind, fingerprint, recipe, monotonic time it was saved)
        self._recipes: dict[str, tuple] = {}
        self._mutex = threading.Lock()
        self._sweeper: asyncio.Task | None = None
        # Chats whose process is being started ahead of their next turn.
        self._starting: set = set()
        # chat key -> how many turns have looked up the chat. A prewarm notes the value when it
        # begins and compares later, so it knows a turn overtook it.
        self._lookups: dict[str, int] = {}
        # chat key -> short reason the chat's process last left the pool; take() hands it out when
        # a turn has to run cold (once 65% of Claude turns went cold with no reason on record).
        self._gone: dict[str, str] = {}
        self.stats = dict.fromkeys(
            ('hits', 'misses', 'admitted', 'refused', 'evicted', 'expired', 'prewarmed'), 0
        )

    def _total_mb(self) -> int:
        return sum(held.weight for held in self._slots.values())

    @staticmethod
    def _active(key: str) -> bool:
        """True for a real chat key while the memory allowance is above zero."""
        return bool(key) and budget_mb() > 0

    def _forget_reason(self, key: str) -> None:
        if key in self._gone:
            del self._gone[key]

    # A chat turn picks up or hands back its process ----------------------------------------

    def take(self, key: str, kind: str, fingerprint: str, why: dict | None = None) -> Slot | None:
        """Hand this chat's warm slot to the turn (now marked busy) if it fits; None means start
        cold. A slot that cannot fit any more (settings changed, process gone, other event loop)
        is closed. When `why` is given, a miss writes the one-word reason to why["cold"]."""
        hit, reason, unfit = (
            self._lookup(key, kind, fingerprint) if self._active(key) else (None, _POOL_OFF, None)
        )
        if why is not None and hit is None:
            why['cold'] = reason
        if unfit is not None:
            self._close_soon(unfit)
        return hit

    def _lookup(self, key: str, kind: str, fingerprint: str) -> tuple:
        """Returns (slot, '', None) for a hit, or (None, reason, slot that must be closed or None)."""
        unfit = None
        with self._mutex:
            # Bumped first, so a prewarm that started earlier sees this turn and stands down.
            self._lookups[key] = self._lookups.get(key, 0) + 1
            current = self._slots.get(key)
            if current is not None and not current.busy:
                reason = _unfit_reason(current, kind, fingerprint, _current_loop())
                if reason == '':
                    current.busy = True
                    current.turns += 1
                    self.stats['hits'] += 1
                    return current, '', None
                unfit = self._slots.pop(key)
            elif current is not None:
                reason = 'busy'
            elif key in self._starting:
                reason = 'prewarm_not_ready'
            else:
                reason = self._gone.get(key) or 'not_held'
            # The reason has now been reported once; a later miss must find its own.
            self._forget_reason(key)
            self.stats['misses'] += 1
        return None, reason, unfit

    def _note_gone(self, key: str, reason: str) -> None:
        """Remember why the chat's process left the pool. Takes the lock itself."""
        with self._mutex:
            _store_newest(self._gone, key, reason)

    def peek(self, key: str) -> Slot | None:
        """The chat's slot without changing anything (callers use it to explain a miss)."""
        with self._mutex:
            return self._slots.get(key)

    def admit(
        self,
        key: str,
        kind: str,
        fingerprint: str,
        handle: Handle,
        recipe=None,
        may_evict: bool = True,
        gen: int | None = None,
    ) -> Slot | None:
        """Offer the process a cold turn just started so the next turn can reuse it. Idle slots
        may be evicted to make room. The result is the new (busy) slot, or None when it does not
        fit, in which case the caller closes the handle itself as usual.

        Prewarms call this with may_evict=False and `gen`, the lookup count seen when they began:
        they never push another chat out, never replace an existing slot, and back off when a turn
        has looked this chat up since (that turn already has the newer process)."""
        if not (key and handle.alive()):
            return None
        closing: list = []
        with self._mutex:
            previous = self._slots.get(key)
            overtaken = gen is not None and (
                previous is not None or self._lookups.get(key, 0) != gen
            )
            # A busy slot means the chat is mid-turn elsewhere; it may never hold two processes.
            if overtaken or (previous is not None and previous.busy):
                self.stats['refused'] += 1
                placed = None
            else:
                if previous is not None:
                    closing.append(self._slots.pop(key))
                placed = self._place(
                    key, kind, fingerprint, handle, recipe, may_evict, gen, closing
                )
        for victim in closing:
            self._save_recipe(victim)
            self._close_soon(victim)
        if placed is not None:
            self._start_sweeper()
        return placed

    def _place(
        self, key, kind, fingerprint, handle, recipe, may_evict, gen, closing
    ) -> Slot | None:
        """The budget part of admit(), run under the lock with the chat's old slot already out.
        Evicted slots are appended to `closing`; returns the new slot or None when it won't fit."""
        cost = _cost_mb(kind)
        total = self._total_mb()
        allowance = budget_mb(total)
        if may_evict:
            total = self._evict_until(total + cost, allowance, closing) - cost
        if total + cost > allowance:
            self.stats['refused'] += 1
            _store_newest(self._gone, key, 'no_room' if gen is None else 'prewarm_no_room')
            return None
        fresh_slot = Slot(key, kind, fingerprint, handle, recipe)
        self._slots[key] = fresh_slot
        self._forget_reason(key)
        self.stats['admitted'] += 1
        return fresh_slot

    def _evict_until(self, wanted: int, allowance: float, closing: list) -> int:
        """Evict idle slots, least recently used first, until `wanted` MB fits in `allowance` or
        no idle slot is left. Returns `wanted` reduced by what was freed. Caller holds the lock."""
        idle = [held for held in self._slots.values() if not held.busy]
        idle.sort(key=lambda held: held.last_used)
        for victim in idle:
            # Once enough is free nothing more is evicted; the rest of the loop is a no-op.
            if wanted <= allowance:
                continue
            del self._slots[victim.key]
            closing.append(victim)
            wanted -= victim.weight
            self.stats['evicted'] += 1
            _store_newest(self._gone, victim.key, 'evicted')
        return wanted

    def release(self, slot: Slot, keep: bool = True, fingerprint: str | None = None) -> None:
        """Called when the turn ends. keep=False (the turn failed, or the process must exit)
        closes the slot. A new `fingerprint` describes what the slot is now; a Claude slot moves to
        a new session id on every turn."""
        slot.fingerprint = fingerprint or slot.fingerprint
        slot.last_used = time.monotonic()
        with self._mutex:
            owned = self._slots.get(slot.key) is slot
            stays = owned and keep and slot.handle.alive()
            if stays:
                slot.busy = False
            elif owned:
                del self._slots[slot.key]
                cause = 'turn_not_clean' if not keep else 'process_died'
                _store_newest(self._gone, slot.key, cause)
        if not stays:
            self._save_recipe(slot)
            self._close_soon(slot)

    def detach(self, slot: Slot) -> None:
        """Take a busy slot out of the pool and leave its process running: the caller owns the
        handle from now on (claude_warm._linger keeps a Claude process for its background tasks).
        The chat's next turn starts a fresh process."""
        with self._mutex:
            if self._slots.get(slot.key) is slot:
                self._slots.pop(slot.key)
                _store_newest(self._gone, slot.key, 'background_tasks')

    # Reopening a chat's process before its turn arrives -------------------------------------

    def remember(self, key: str, kind: str, fingerprint: str, recipe) -> None:
        if recipe is not None and key:
            saved = (kind, fingerprint, recipe, time.monotonic())
            with self._mutex:
                _store_newest(self._recipes, key, saved)

    def _save_recipe(self, slot: Slot) -> None:
        factory = slot.recipe
        if factory is not None:
            self.remember(slot.key, slot.kind, slot.fingerprint, factory)

    def prewarm(self, key: str) -> bool:
        """The owner started typing in this chat: if it has no process, start its last one in the
        background. True when a start was scheduled. Never raises."""
        scheduled = False
        try:
            claim = self._claim_recipe(key) if self._active(key) else None
            if claim is not None:
                entry, seen = claim
                task = asyncio.get_running_loop().create_task(self._start_early(key, entry, seen))
                _keep_alive(task)
                scheduled = True
        except Exception as error:  # noqa: BLE001
            _say(f'prewarm {_describe(error)}')
            scheduled = False
        return scheduled

    def _claim_recipe(self, key: str) -> tuple | None:
        """For a prewarm: (saved recipe, current lookup count), with the chat marked as starting.
        None when the chat already has a process, one is starting, or there is no fresh recipe."""
        with self._mutex:
            blocked = key in self._starting or key in self._slots
            entry = None if blocked else self._recipes.get(key)
            if entry is not None and time.monotonic() - entry[3] <= RECIPE_TTL_S:
                self._starting.add(key)
                return entry, self._lookups.get(key, 0)
            if not blocked and key in self._recipes:
                # Too old to be worth a launch: drop it now rather than at the next lookup.
                del self._recipes[key]
        return None

    def swap_recipe(self, key: str, kind: str, fingerprint: str, recipe) -> bool:
        """The chat's idle process will not fit its next turn (its thread is about to change), so
        close it and start `recipe` in its place ahead of time. The old process is closed first,
        so the chat never has two at once. True when scheduled; a busy or absent slot is left as
        it is. Like any prewarm, the new process yields to a turn that arrives first."""
        scheduled = False
        try:
            replaced = (
                self._swap_out(key, kind, fingerprint, recipe) if recipe is not None else None
            )
            if replaced is not None:
                idle_slot, entry, seen = replaced
                starter = self._start_early(key, entry, seen, close_first=idle_slot)
                _keep_alive(asyncio.get_running_loop().create_task(starter))
                scheduled = True
        except Exception as error:  # noqa: BLE001
            _say(f'swap {_describe(error)}')
            with self._mutex:
                self._starting.discard(key)
        return scheduled

    def _swap_out(self, key: str, kind: str, fingerprint: str, recipe) -> tuple | None:
        """First half of swap_recipe(): take the idle slot out and store the new recipe.
        Returns (old slot, recipe entry, lookup count), or None when no swap applies."""
        if not self._active(key):
            return None
        with self._mutex:
            idle_slot = self._slots.get(key)
            usable = idle_slot is not None and not idle_slot.busy and idle_slot.kind == kind
            if not usable or key in self._starting:
                return None
            del self._slots[key]
            # Overwritten in place as the newest entry; deliberately not trimmed like remember().
            entry = (kind, fingerprint, recipe, time.monotonic())
            if key in self._recipes:
                del self._recipes[key]
            self._recipes[key] = entry
            self._starting.add(key)
            return idle_slot, entry, self._lookups.get(key, 0)

    async def _start_early(
        self, key: str, entry: tuple, seen: int, close_first: Slot | None = None
    ) -> None:
        kind, fingerprint, recipe = entry[0], entry[1], entry[2]
        started = None
        try:
            if close_first:
                await _shut(close_first)
            with self._mutex:
                total = self._total_mb()
            if total + _cost_mb(kind) > budget_mb(total):
                # Room would cost an eviction of a chat used recently: a guess is not worth that.
                self._note_gone(key, 'prewarm_no_room')
                return
            started = await recipe()
            placed = self.admit(key, kind, fingerprint, started, recipe, may_evict=False, gen=seen)
            if placed is not None:
                self.stats['prewarmed'] += 1
                _say(f'prewarmed {kind} {key[:12]}')
                self.release(placed)
            else:
                await started.close()
        except Exception as error:  # noqa: BLE001 - a wrong guess only wastes this one launch
            _say(f'prewarm {key[:12]} failed: {_describe(error)}')
            self._note_gone(key, 'prewarm_failed')
            if started is not None:
                with contextlib.suppress(Exception):
                    await started.close()
        finally:
            with self._mutex:
                self._starting.discard(key)

    # Upkeep: closing processes, sweeping idle ones, clearing tables -------------------------

    def _close_soon(self, slot: Slot) -> None:
        """Schedule the close on the event loop that owns the slot, without waiting for it."""
        here, owner = _current_loop(), slot.loop
        if here is not None and here is owner:
            _keep_alive(here.create_task(_shut(slot)))
        elif owner is not None and not owner.is_closed():
            # Another thread or loop: hand the coroutine over; a loop that just stopped is ignored.
            with contextlib.suppress(RuntimeError):
                asyncio.run_coroutine_threadsafe(_shut(slot), owner)

    def _start_sweeper(self) -> None:
        running = self._sweeper is not None and not self._sweeper.done()
        if running:
            return
        loop = _current_loop()
        self._sweeper = None if loop is None else loop.create_task(self._sweep_forever())

    async def _sweep_forever(self) -> None:
        empty = False
        while not empty:
            await asyncio.sleep(_SWEEP_PERIOD_S)
            self.reap()
            with self._mutex:
                empty = not self._slots

    def reap(self, now: float | None = None) -> int:
        """Close idle slots that waited past the idle limit and slots whose process died.
        Returns how many were closed."""
        clock = time.monotonic() if now is None else now
        max_wait = idle_s()
        with self._mutex:
            expired = [
                held
                for held in self._slots.values()
                if not held.busy and (clock - held.last_used > max_wait or not held.handle.alive())
            ]
            for held in expired:
                del self._slots[held.key]
                self.stats['expired'] += 1
                cause = 'idle_expired' if held.handle.alive() else 'process_died'
                _store_newest(self._gone, held.key, cause)
        for held in expired:
            _say(f'closed idle {held.kind} {held.key[:12]} after {held.turns + 1} turn(s)')
            self._save_recipe(held)
            self._close_soon(held)
        return len(expired)

    def drop_kind(self, kind: str) -> int:
        """Close all slots of one engine and drop its recipes, because a sign-in or sign-out
        changed the account behind it. A busy slot only leaves the table; its turn's release()
        then closes it. Safe from a worker thread."""
        with self._mutex:
            dropped = [held for held in self._slots.values() if held.kind == kind]
            for held in dropped:
                del self._slots[held.key]
                _store_newest(self._gone, held.key, 'account_changed')
            stale_keys = [key for key, entry in self._recipes.items() if entry[0] == kind]
            for key in stale_keys:
                del self._recipes[key]
        for held in dropped:
            if not held.busy:
                self._close_soon(held)
        return len(dropped)

    def forget(self, key: str) -> None:
        """The chat was deleted or reset: close its slot and drop what is remembered for it. A busy
        slot already left the table here, so release() at the end of its turn closes it."""
        with self._mutex:
            held = self._slots.pop(key, None)
            for table in (self._recipes, self._gone):
                table.pop(key, None)
        if held is not None and not held.busy:
            self._close_soon(held)

    async def close_all(self) -> None:
        with self._mutex:
            leftovers = list(self._slots.values())
            for table in (self._slots, self._recipes, self._gone):
                table.clear()
        for held in leftovers:
            with contextlib.suppress(Exception):
                await held.handle.close()

    def status(self) -> dict:
        with self._mutex:
            moment = time.monotonic()
            rows = []
            for held in self._slots.values():
                rows.append(
                    {
                        'kind': held.kind,
                        'busy': held.busy,
                        'turns': held.turns,
                        'idle_s': round(moment - held.last_used, 1),
                    }
                )
            total = self._total_mb()
        report = {'slots': rows, 'used_mb': total, 'budget_mb': round(budget_mb(total))}
        report['idle_s'] = idle_s()
        report.update(self.stats)
        return report


POOL = Pool()
