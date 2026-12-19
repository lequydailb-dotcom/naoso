"""Keeps engine processes alive between the owner's chat turns, under a memory ceiling.

Spec: toc-do-luot-chat-spec. A turn that has to start a fresh `claude` process was measured at
3.4 to 4.9 s for a one-word reply; the same turn on a process left running took 1.3 to 1.6 s, and
every MCP the turn connects adds to the cold figure. One idle process per conversation forever
would make RAM grow with the number of chats (an idle `claude` is about 228 MB, an idle
`codex app-server` about 57 MB), so the pool is bounded:

- each conversation has at most one slot, tagged with a fingerprint of the engine configuration
  that opened it. A turn with a different fingerprint closes the slot and runs cold.
- the pool holds at most a quarter of free RAM (or of the container's own limit), capped at
  1,200 MB, unless NAOTA_WARM_BUDGET_MB says otherwise (0 switches the pool off). When it is full
  the idle slot used longest ago is evicted, never a busy one; if nothing is idle the new turn
  runs cold and its process is closed as before.
- an idle slot is closed after NAOTA_WARM_IDLE_S (300 s by default, the provider's prompt cache
  lifetime: after that the next turn reloads the context anyway and only start-up is saved).
- a slot that closed while idle leaves its recipe behind, so `prewarm` (the owner began typing)
  can reopen the process before the message arrives.

Only owner chat turns use the pool. Background work and customer bots keep one process per run,
since they need parallel runs more than seconds. A miss always means: run exactly as before."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import sys
import threading
import time

SLOT_MB = {'claude': 300, 'codex': 80, 'agy': 300}  # agy measured at 248-271 MB RSS on 1.5.15
DEFAULT_IDLE_S = 300.0
MAX_BUDGET_MB = 1200
# Past this age a recipe is not worth a speculative start. 12 hours (it was 1) so a chat left over
# lunch or most of a night still reopens warm. Recipes live only in memory, and a stale one costs
# at most one start that is thrown away (its fingerprint no longer matches), inside the same budget.
RECIPE_TTL_S = 12 * 3600.0
REAP_EVERY_S = 30.0
MAX_RECIPES = 200  # one recipe holds a chat's engine options and prompt text, tens of KB

_FALLBACK_FREE_MB = 2048.0
_MIB = 2**20
# (limit file, usage file) for cgroup v2, then v1.
_CGROUP_FILES = (
    ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory.current'),
    ('/sys/fs/cgroup/memory/memory.limit_in_bytes', '/sys/fs/cgroup/memory/memory.usage_in_bytes'),
)


def _env_number(name: str, fallback: float) -> float:
    value = os.getenv(name)
    if value in (None, ''):
        return fallback
    try:
        return float(value)
    except ValueError:
        return fallback


def idle_s() -> float:
    return max(10.0, _env_number('NAOTA_WARM_IDLE_S', DEFAULT_IDLE_S))


def _read_int(path: str) -> int:
    with open(path) as handle:
        return int(handle.read().strip())


def _cgroup_free_mb() -> float | None:
    """Room left under the container's memory limit, or None when no limit is set."""
    for limit_file, usage_file in _CGROUP_FILES:
        try:
            with open(limit_file) as handle:
                limit_text = handle.read().strip()
            if limit_text == 'max':
                return None
            limit = int(limit_text)
            # cgroup v1 reports "no limit" as an enormous number.
            if limit <= 0 or limit >= 1 << 60:
                return None
            return max(0.0, (limit - _read_int(usage_file)) / _MIB)
        except (OSError, ValueError):
            continue
    return None


def _linux_free_mb() -> float | None:
    available = None
    with open('/proc/meminfo') as meminfo:
        for line in meminfo:
            if line.startswith('MemAvailable:'):
                available = int(line.split()[1]) / 1024
                break
    container = _cgroup_free_mb()
    if container is None:
        return available
    return container if available is None else min(available, container)


def _windows_free_mb() -> float | None:
    class MemoryStatus(ctypes.Structure):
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

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status.ullAvailPhys / _MIB


def free_ram_mb() -> float:
    """Free RAM in MB; 2048 when the platform cannot tell. Never raises."""
    try:
        if sys.platform.startswith('linux'):
            measured = _linux_free_mb()
        elif os.name == 'nt':
            measured = _windows_free_mb()
        else:
            measured = None
    except Exception:  # noqa: BLE001 - a bad guess only sizes the pool; a turn must never break
        measured = None
    return _FALLBACK_FREE_MB if measured is None else float(measured)


def budget_mb(in_use_mb: float = 0.0) -> float:
    """How many MB the pool may hold. Free RAM already leaves out the pool's own processes, so their
    share is added back before taking a quarter."""
    if os.getenv('NAOTA_WARM_BUDGET_MB') not in (None, ''):
        return max(0.0, _env_number('NAOTA_WARM_BUDGET_MB', 0.0))
    return min(float(MAX_BUDGET_MB), (free_ram_mb() + in_use_mb) * 0.25)


def _weight_of(kind: str) -> int:
    return SLOT_MB.get(kind, 300)


def _log(message: str) -> None:
    print(f'[warm pool] {message}', file=sys.stderr)


def _failure(error: Exception) -> str:
    return f'{type(error).__name__}: {error}'


class Handle:
    """What an engine leaves in a slot. Implemented by claude_warm.ClaudeHandle,
    codex_steer.CodexHandle and agy_warm.AgyHandle."""

    kind = ''

    def alive(self) -> bool:
        return False

    async def close(self) -> None:
        return None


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
        self.key, self.kind, self.fingerprint, self.handle = key, kind, fingerprint, handle
        # Coroutine factory returning a Handle: reopens the same process later (prewarm).
        self.recipe = recipe
        # A new slot belongs to the turn that opened it, so it starts out busy, with no reuse yet.
        self.busy, self.turns = True, 0
        self.last_used, self.loop = time.monotonic(), asyncio.get_running_loop()

    @property
    def weight(self) -> int:
        return _weight_of(self.kind)


def _running_loop():
    """The loop of the calling coroutine, or None when called from plain sync code or a thread."""
    with contextlib.suppress(RuntimeError):
        return asyncio.get_running_loop()
    return None


def _mismatch(slot: Slot, kind: str, fingerprint: str, same_loop: bool) -> str:
    """Why an idle slot cannot serve this turn, "" when it can."""
    if slot.kind != kind:
        return 'engine_changed'
    if slot.fingerprint != fingerprint:
        return 'config_changed'
    if not same_loop:
        return 'other_loop'
    if not slot.handle.alive():
        return 'process_died'
    return ''


def _push_capped(table: dict, key, value) -> None:
    """Store `value` as the newest entry and drop the oldest ones past MAX_RECIPES (dicts keep
    insertion order)."""
    table.pop(key, None)
    table[key] = value
    while len(table) > MAX_RECIPES:
        table.pop(next(iter(table)))


# Strong references to fire-and-forget tasks until they finish; asyncio keeps only weak ones.
_PENDING: set = set()


async def _close_logged(slot: Slot) -> None:
    """Close a slot's process; a failure is logged, never raised."""
    try:
        await slot.handle.close()
    except Exception as error:  # noqa: BLE001
        _log(f'close {slot.kind} {_failure(error)}')


def _hold(task) -> None:
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


class Pool:
    def __init__(self):
        self._slots: dict[str, Slot] = {}
        # key -> (kind, fingerprint, recipe, saved_at)
        self._recipes: dict[str, tuple] = {}
        self._guard = threading.Lock()
        self._reaper: asyncio.Task | None = None
        self._opening: set = set()
        # key -> counter raised by every turn that looks up its slot, so a prewarm started earlier
        # can tell that a turn came in after it.
        self._looked_up: dict[str, int] = {}
        # key -> one word on why that conversation's process last left the pool. take() reports it
        # when a turn runs cold (65% of Claude turns once ran cold with no reason recorded).
        self._gone: dict[str, str] = {}
        self.stats = {
            'hits': 0,
            'misses': 0,
            'admitted': 0,
            'refused': 0,
            'evicted': 0,
            'expired': 0,
            'prewarmed': 0,
        }

    def _held_mb(self) -> int:
        return sum(slot.weight for slot in self._slots.values())

    @staticmethod
    def _enabled_for(key: str) -> bool:
        """A conversation key was given and the budget leaves the pool switched on."""
        return bool(key) and budget_mb() > 0

    # Turns ---------------------------------------------------------------------------------

    def take(self, key: str, kind: str, fingerprint: str, why: dict | None = None) -> Slot | None:
        """This conversation's warm slot, marked busy, when it fits the turn; None means run cold.
        A slot that no longer fits (other config, dead process, other event loop) is closed.
        A `why` dict, when given, gets why["cold"]: one word naming the reason for a miss."""
        found, cause, discarded = None, 'pool_off', None
        if self._enabled_for(key):
            found, cause, discarded = self._claim(key, kind, fingerprint)
        if found is None and why is not None:
            why['cold'] = cause
        if discarded is not None:
            self._close_soon(discarded)
        return found

    def _claim(self, key: str, kind: str, fingerprint: str) -> tuple:
        """(slot, "", None) on a hit; on a miss (None, cause, slot to close or None)."""
        discarded = None
        with self._guard:
            # Counted before anything else: a prewarm begun before this turn must not land after it.
            self._looked_up[key] = self._looked_up.get(key, 0) + 1
            slot = self._slots.get(key)
            if slot is None:
                cause = 'prewarm_not_ready' if key in self._opening else self._gone.get(key)
                cause = cause or 'not_held'
            elif slot.busy:
                cause = 'busy'
            else:
                current = _running_loop()
                cause = _mismatch(
                    slot, kind, fingerprint, current is not None and slot.loop is current
                )
                if not cause:
                    slot.busy, slot.turns = True, slot.turns + 1
                    self.stats['hits'] += 1
                    return slot, '', None
                discarded = self._slots.pop(key)
            # A later miss must not repeat a cause that no longer applies.
            self._gone.pop(key, None)
            self.stats['misses'] += 1
        return None, cause, discarded

    def _note_gone(self, key: str, reason: str) -> None:
        """Record why this conversation's process left the pool; the caller holds no lock."""
        with self._guard:
            _push_capped(self._gone, key, reason)

    def peek(self, key: str) -> Slot | None:
        """This conversation's slot, left as it is (used to explain a miss)."""
        with self._guard:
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
        """Keep the `handle` a cold turn just opened for the next turn, if the budget allows (idle
        slots may be evicted for it). Returns the new slot, busy, or None when it did not fit; the
        caller then closes the handle as before.

        A prewarm passes may_evict=False plus the lookup count it started at: it pushes nobody out,
        replaces no slot, and gives up when a turn looked for this conversation in the meantime
        (that turn's own process is the newer one)."""
        if not key or not handle.alive():
            return None
        needed = _weight_of(kind)
        to_close = []
        with self._guard:
            existing = self._slots.get(key)
            late = gen is not None and (existing is not None or self._looked_up.get(key, 0) != gen)
            # A busy slot means the conversation is running elsewhere: never two warm processes.
            if late or (existing is not None and existing.busy):
                self.stats['refused'] += 1
                return None
            if existing is not None:
                to_close.append(self._slots.pop(key))
            held = self._held_mb()
            ceiling = budget_mb(held)
            if may_evict:
                idle = sorted(
                    (slot for slot in self._slots.values() if not slot.busy),
                    key=lambda slot: slot.last_used,
                )
                for victim in idle:
                    if held + needed <= ceiling:
                        break
                    self._slots.pop(victim.key, None)
                    to_close.append(victim)
                    held -= victim.weight
                    self.stats['evicted'] += 1
                    _push_capped(self._gone, victim.key, 'evicted')
            if held + needed > ceiling:
                self.stats['refused'] += 1
                kept = None
                _push_capped(self._gone, key, 'no_room' if gen is None else 'prewarm_no_room')
            else:
                kept = Slot(key, kind, fingerprint, handle, recipe)
                self._slots[key] = kept
                self._gone.pop(key, None)
                self.stats['admitted'] += 1
        for slot in to_close:
            self._keep_recipe(slot)
            self._close_soon(slot)
        if kept is not None:
            self._ensure_reaper()
        return kept

    def release(self, slot: Slot, keep: bool = True, fingerprint: str | None = None) -> None:
        """The turn is over. keep=False (an error, a process that has to exit) closes the slot.
        `fingerprint` replaces what the slot now is (a Claude slot's session id advances each turn)."""
        slot.fingerprint = fingerprint or slot.fingerprint
        slot.last_used = time.monotonic()
        with self._guard:
            listed = self._slots.get(slot.key) is slot
            if listed and keep and slot.handle.alive():
                slot.busy = False
                return
            if listed:
                self._slots.pop(slot.key, None)
                _push_capped(self._gone, slot.key, 'process_died' if keep else 'turn_not_clean')
        self._keep_recipe(slot)
        self._close_soon(slot)

    def detach(self, slot: Slot) -> None:
        """Remove a busy slot from the pool WITHOUT closing its process; the caller now owns the
        handle (a Claude process kept alive for its background tasks, see claude_warm._linger).
        The next turn starts a new process."""
        with self._guard:
            if self._slots.get(slot.key) is slot:
                del self._slots[slot.key]
                _push_capped(self._gone, slot.key, 'background_tasks')

    # Prewarm -------------------------------------------------------------------------------

    def remember(self, key: str, kind: str, fingerprint: str, recipe) -> None:
        if recipe is None or not key:
            return
        with self._guard:
            _push_capped(self._recipes, key, (kind, fingerprint, recipe, time.monotonic()))

    def _keep_recipe(self, slot: Slot) -> None:
        if slot.recipe is not None:
            self.remember(slot.key, slot.kind, slot.fingerprint, slot.recipe)

    def prewarm(self, key: str) -> bool:
        """The owner began typing in this conversation: reopen its last process in the background
        when it has none. True when a start was scheduled. Never raises."""
        try:
            reserved = self._reserve_recipe(key) if self._enabled_for(key) else None
            if reserved is not None:
                _hold(asyncio.get_running_loop().create_task(self._open_ahead(key, *reserved)))
            return reserved is not None
        except Exception as error:  # noqa: BLE001
            _log(f'prewarm {_failure(error)}')
            return False

    def _reserve_recipe(self, key: str) -> tuple | None:
        """(recipe entry, lookup count) for a prewarm, the key marked as opening; None when the
        conversation already has a process, one is opening, or its recipe is missing or stale."""
        with self._guard:
            if key in self._slots or key in self._opening:
                return None
            saved = self._recipes.get(key)
            if saved is None or time.monotonic() - saved[3] > RECIPE_TTL_S:
                self._recipes.pop(key, None)
                return None
            self._opening.add(key)
            return saved, self._looked_up.get(key, 0)

    def swap_recipe(self, key: str, kind: str, fingerprint: str, recipe) -> bool:
        """This conversation's idle process cannot serve its next turn (the thread is about to be
        replaced): close it and open `recipe` instead, ahead of that turn. The old process is
        closed BEFORE the new one starts, so the conversation never holds two. True when the swap
        was scheduled; a busy or missing slot is left alone. As with any prewarm, the new process
        yields if a turn arrives before it is ready."""
        try:
            if recipe is None or not self._enabled_for(key):
                return False
            with self._guard:
                current = self._slots.get(key)
                movable = current is not None and not current.busy and current.kind == kind
                if not movable or key in self._opening:
                    return False
                del self._slots[key]
                # Replaced in place, newest last; unlike remember() this does not trim the table.
                entry = (kind, fingerprint, recipe, time.monotonic())
                self._recipes.pop(key, None)
                self._recipes[key] = entry
                self._opening.add(key)
                seen = self._looked_up.get(key, 0)
            opening = self._open_ahead(key, entry, seen, close_first=current)
            _hold(asyncio.get_running_loop().create_task(opening))
            return True
        except Exception as error:  # noqa: BLE001
            _log(f'swap {_failure(error)}')
            with self._guard:
                self._opening.discard(key)
            return False

    async def _open_ahead(
        self, key: str, saved: tuple, seen: int, close_first: Slot | None = None
    ) -> None:
        kind, fingerprint, recipe = saved[:3]
        handle = None
        try:
            if close_first is not None:
                await _close_logged(close_first)
            with self._guard:
                held = self._held_mb()
            if held + _weight_of(kind) > budget_mb(held):
                # Making room would evict someone who used the pool recently: not worth a guess.
                self._note_gone(key, 'prewarm_no_room')
                return
            handle = await recipe()
            slot = self.admit(key, kind, fingerprint, handle, recipe, may_evict=False, gen=seen)
            if slot is None:
                await handle.close()
                return
            self.stats['prewarmed'] += 1
            _log(f'prewarmed {kind} {key[:12]}')
            self.release(slot)
        except Exception as error:  # noqa: BLE001 - a failed guess costs only the attempt
            _log(f'prewarm {key[:12]} failed: {_failure(error)}')
            self._note_gone(key, 'prewarm_failed')
            if handle is not None:
                with contextlib.suppress(Exception):
                    await handle.close()
        finally:
            with self._guard:
                self._opening.discard(key)

    # Housekeeping --------------------------------------------------------------------------

    def _close_soon(self, slot: Slot) -> None:
        """Close the slot's process on the loop that owns it, without waiting for it."""
        here = _running_loop()
        if here is not None and here is slot.loop:
            _hold(here.create_task(_close_logged(slot)))
        elif slot.loop is not None and not slot.loop.is_closed():
            with contextlib.suppress(RuntimeError):
                asyncio.run_coroutine_threadsafe(_close_logged(slot), slot.loop)

    def _ensure_reaper(self) -> None:
        if self._reaper is not None and not self._reaper.done():
            return
        loop = _running_loop()
        self._reaper = loop.create_task(self._reap_periodically()) if loop else None

    async def _reap_periodically(self) -> None:
        while True:
            await asyncio.sleep(REAP_EVERY_S)
            self.reap()
            with self._guard:
                if not self._slots:
                    return

    def reap(self, now: float | None = None) -> int:
        """Close idle slots that waited too long and slots whose process died. Returns the count."""
        moment = time.monotonic() if now is None else now
        max_idle = idle_s()
        closed = []
        with self._guard:
            for key, slot in list(self._slots.items()):
                if slot.busy:
                    continue
                if moment - slot.last_used > max_idle or not slot.handle.alive():
                    closed.append(self._slots.pop(key))
                    self.stats['expired'] += 1
                    reason = 'idle_expired' if slot.handle.alive() else 'process_died'
                    _push_capped(self._gone, key, reason)
        for slot in closed:
            _log(f'closed idle {slot.kind} {slot.key[:12]} after {slot.turns + 1} turn(s)')
            self._keep_recipe(slot)
            self._close_soon(slot)
        return len(closed)

    def drop_kind(self, kind: str) -> int:
        """Close every slot of one engine and forget its recipes (a sign-in or sign-out changed the
        account it runs as). A busy slot is only removed from the table, so the release() of its
        turn closes it. Safe to call from a worker thread."""
        with self._guard:
            removed = [slot for slot in self._slots.values() if slot.kind == kind]
            for slot in removed:
                self._slots.pop(slot.key, None)
                _push_capped(self._gone, slot.key, 'account_changed')
            for key in [key for key, saved in self._recipes.items() if saved[0] == kind]:
                del self._recipes[key]
        for slot in removed:
            if not slot.busy:
                self._close_soon(slot)
        return len(removed)

    def forget(self, key: str) -> None:
        """The conversation was deleted or reset: close its slot and drop its recipe. A busy slot
        is already out of the table, so its turn's release() closes it."""
        with self._guard:
            slot = self._slots.pop(key, None)
            for table in (self._recipes, self._gone):
                table.pop(key, None)
        if slot and not slot.busy:
            self._close_soon(slot)

    async def close_all(self) -> None:
        with self._guard:
            remaining = list(self._slots.values())
            for table in (self._slots, self._recipes, self._gone):
                table.clear()
        for slot in remaining:
            with contextlib.suppress(Exception):
                await slot.handle.close()

    def status(self) -> dict:
        with self._guard:
            now = time.monotonic()
            listing = [
                {
                    'kind': slot.kind,
                    'busy': slot.busy,
                    'turns': slot.turns,
                    'idle_s': round(now - slot.last_used, 1),
                }
                for slot in self._slots.values()
            ]
            held = self._held_mb()
        summary = {'slots': listing, 'used_mb': held, 'budget_mb': round(budget_mb(held))}
        return {**summary, 'idle_s': idle_s(), **self.stats}


POOL = Pool()
