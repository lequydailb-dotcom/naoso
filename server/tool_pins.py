"""Pinned tools: tools a brain really uses are shown directly instead of behind a search.

With many tools the hub hides most of them behind `naota_search_tools` and `naota_run_tool`
(mcp_hub's lazy tier). Requests stay small, but a tool the brain needs every day then costs an
extra model round each time (search, then run), and every round re-reads the whole context.

Here we count which hidden tools each brain calls and pin the few it calls most. A pinned tool is
listed next to the core tools, so the model can call it straight away; the rest stay hidden.

This is a knob of Naota Core's improvement loop (core_loop.py), not a separate machine:

  * The KNOB is how many tools a brain may pin (`tools.pin_limit`, 0 to 8, 0 = off). The owner
    sets it in chat; a rule nudges it by one when some brain has a tool waiting for a slot, or
    when no brain uses all its slots.
  * Each brain's LIST follows usage, in plain code. A tool earns a slot with enough recent calls
    and a real share of them, keeps it until it falls well below that bar (so the list does not
    flicker), and its count fades every day it is not called. A list changes at most once a day,
    since the tool list sits at the start of the prompt and each change costs a cold cache read.

Fixed limits that no rule moves: one tool's schema at most MAX_TOOL_CHARS, all pins of a brain
together at most BUDGET_CHARS, so even the models with the tightest quotas still fit.

Cost: a tool call is one in-memory dict update and writes nothing. `tick` (every ten minutes, in
a worker thread) writes one small JSON file when something changed. No model is ever involved.

The owner's chats and a brain's background work share one list (loops start cold every time and
gain the most); customer-facing bots of that brain keep a separate one, so what customers trigger
does not crowd the owner's list. The Naota Gate (outside AIs such as ChatGPT or claude.ai) gets
none: no pins are listed and its calls are not counted (mcp_hub `use_pins=False`), because pins
name single accounts (one Zalo account out of three) and a door for the whole system must not
present one of them as its own tool.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkstemp
from threading import RLock

from config import STATE_DIR

LIMIT_LO = 0
LIMIT_HI = 8
LIMIT_DEFAULT = 4
MIN_CALLS = 5.0  # weighted recent calls needed before a tool can be pinned
MIN_SHARE = 0.03  # ...and the minimum share of the brain's calls
KEEP_FACTOR = 0.5  # a pinned tool is kept until it drops under half of both bars
REPLACE_FACTOR = 2.0  # with every slot taken, a tool this many times busier evicts the weakest pin
MAX_TOOL_CHARS = 2000  # one tool's name, description and schema
BUDGET_CHARS = 5000  # every pin of one brain together (about 1,400 tokens)
DECAY = 0.9  # daily weight factor: a call counts half after about a week
REPICK_S = 24 * 3600  # minimum time between two list changes of one brain
MAX_TRACKED = 120  # tools counted per brain; the least used beyond this are forgotten
BOT_SUFFIX = '#bot'

_DAY_S = 86400
_FORGET_BELOW = 0.05  # faded counts under this are dropped
_MAX_DECAY_DAYS = 365
_USAGE_COUNTERS = ('direct', 'lazy', 'searches')

_lock = RLock()
_state: dict[str, object] = {'limit': LIMIT_DEFAULT, 'brains': {}}
_loaded = [False]  # tests flip this to force a reload from disk
_flags = {'dirty': False}  # True while memory holds changes the file does not have yet
# Receives {"key", "brain", "bot", "pins", "added", "removed"} whenever a brain's list changes.
# Errors it raises are logged and swallowed.
on_change: Callable[[dict], None] | None = None


def _path():
    return Path(STATE_DIR) / 'tool-pins.json'


def _log(where: str, exc: Exception) -> None:
    print(f'[tool pins] {where}: {type(exc).__name__}: {exc}', file=sys.stderr)


def _clamp_limit(value) -> int:
    return min(LIMIT_HI, max(LIMIT_LO, int(value)))


def _current_limit() -> int:
    return int(_state.get('limit', LIMIT_DEFAULT))


def _brains() -> dict:
    return _state['brains']


def _mark_dirty(value: bool = True) -> None:
    _flags['dirty'] = value


def key(vault_root: str | None, bot: bool = False) -> str:
    """Counter id for a call: one per brain, plus a separate one for that brain's customer bots."""
    root = str(vault_root or '').strip()
    suffix = BOT_SUFFIX if bot else ''
    return os.path.normpath(root) + suffix if root else ''


def _is_bot(counter: str) -> bool:
    return counter.endswith(BOT_SUFFIX)


def brain_name(k: str | None) -> str:
    counter = str(k or '')
    if _is_bot(counter):
        counter = counter[: -len(BOT_SUFFIX)]
    return Path(counter).name


def _read_file() -> None:
    """Fill the state from disk; a missing or broken file simply starts the counts over."""
    try:
        stored = json.loads(_path().read_text(encoding='utf-8'))
        if isinstance(stored, dict):
            _state['limit'] = _clamp_limit(stored.get('limit', LIMIT_DEFAULT))
            brains = stored.get('brains')
            _state['brains'] = brains if isinstance(brains, dict) else {}
    except Exception as exc:  # noqa: BLE001 - a broken file only restarts the counting
        if not isinstance(exc, FileNotFoundError):
            _log('load', exc)


def _load() -> None:
    """Read the state file once per process (double-checked, so the fast path takes no lock)."""
    if _loaded[0]:
        return
    with _lock:
        if not _loaded[0]:
            _read_file()
            _loaded[:] = [True]


@contextmanager
def _guarded():
    """Hold the lock over state that has been read from disk at least once."""
    _load()
    with _lock:
        yield


def _record_for(counter: str) -> dict:
    """The record of one counter, created and repaired on demand."""
    brains = _brains()
    record = brains.get(counter)
    if not isinstance(record, dict):
        record = {}
        brains[counter] = record
    for name, empty in (('runs', dict), ('sizes', dict), ('pins', list)):
        record.setdefault(name, empty())
    return record


def _bump(record: dict, name: str) -> None:
    record[name] = float(record.get(name, 0.0)) + 1.0


def note_run(k: str, fn: str, size: int = 0, direct: bool = False):
    """Count one call of a hidden tool. direct=True means it was pinned, so no search was needed."""
    if not (k and fn):
        return
    with _guarded():
        record = _record_for(k)
        _bump(record['runs'], fn)
        if size:
            record['sizes'][fn] = int(size)
        _bump(record, 'direct' if direct else 'lazy')
        _mark_dirty()


def note_search(k: str):
    """Count one search round through the lazy tier."""
    if k:
        with _guarded():
            _bump(_record_for(k), 'searches')
            _mark_dirty()


def limit():
    """The knob: how many tools one brain may pin."""
    with _guarded():
        return _current_limit()


def set_limit(value: int) -> None:
    """Set the knob. Every list is reconsidered on the next tick; a lower limit applies at once."""
    with _guarded():
        _state['limit'] = _clamp_limit(value)
        for record in _brains().values():
            if isinstance(record, dict):
                record['picked'] = 0
        _mark_dirty()


def pinned(k: str) -> tuple[str, ...]:
    """Tools this brain lists directly, in a stable order. Memory only, so fine on the chat path."""
    shown: tuple[str, ...] = ()
    if k:
        with _guarded():
            record = _brains().get(k)
            if isinstance(record, dict):
                slots = max(0, _current_limit())
                shown = tuple((record.get('pins') or [])[:slots])
    return shown


def pick(runs: dict, sizes: dict, current: list, lim: int) -> tuple[list[str], str]:
    """Return (pins, waiting); pure function. `waiting` is the best tool that earned a slot but
    found none free.

    Pins that stay keep their order and newcomers are appended, so the start of the prompt
    changes as little as possible.
    """
    all_calls = float(sum(runs.values()))
    if all_calls <= 0 or lim <= 0:
        return [], ''

    def calls(fn) -> float:
        return float(runs.get(fn, 0.0))

    def chars(fn) -> int:
        declared = sizes.get(fn)
        return int(declared) if declared else 0

    def qualifies(fn, factor=1.0) -> bool:
        count = calls(fn)
        return count >= MIN_CALLS * factor and count / all_calls >= MIN_SHARE * factor

    def eligible(fn, factor=1.0) -> bool:
        # A schema of unknown size (0) or one over the per-tool cap is never pinned.
        width = chars(fn)
        return qualifies(fn, factor) and 0 < width <= MAX_TOOL_CHARS

    pins = [fn for fn in current if eligible(fn, KEEP_FACTOR)]
    if len(pins) > lim:
        ranked = sorted(pins, key=lambda fn: (-calls(fn), fn))
        survivors = set(ranked[:lim])
        pins = [fn for fn in pins if fn in survivors]
    room = BUDGET_CHARS - sum(map(chars, pins))
    waiting = ''

    for fn in sorted(runs, key=lambda name: (-float(runs[name]), name)):
        if fn in pins or not eligible(fn):
            continue
        width = chars(fn)
        if len(pins) < lim:
            if width <= room:
                pins.append(fn)
                room -= width
            continue
        weakest = min(pins, key=lambda name: (calls(name), name))
        room_after_swap = room + chars(weakest) - width
        if float(runs[fn]) >= REPLACE_FACTOR * calls(weakest) and room_after_swap >= 0:
            pins[pins.index(weakest)] = fn
            room = room_after_swap
        elif not waiting and width <= room:
            waiting = fn
    return pins, waiting


def _decay(record: dict, today: int) -> None:
    """Fade every count by DECAY per day elapsed since the record was last aged."""
    previous = int(record.get('day') or 0)
    if previous and today <= previous:
        return
    if previous:
        factor = DECAY ** min(today - previous, _MAX_DECAY_DAYS)
        faded = {}
        for fn, count in record.get('runs', {}).items():
            weight = float(count) * factor
            if weight >= _FORGET_BELOW:
                faded[fn] = weight
        if len(faded) > MAX_TRACKED:
            busiest = sorted(faded.items(), key=lambda item: -item[1])[:MAX_TRACKED]
            faded = dict(busiest)
        record['runs'] = faded
        keep = set(faded) | set(record.get('pins', []))
        record['sizes'] = {fn: n for fn, n in record.get('sizes', {}).items() if fn in keep}
        for counter in _USAGE_COUNTERS:
            if counter in record:
                record[counter] = float(record[counter]) * factor
    record['day'] = today


def _write_state() -> None:
    """Write the state atomically (temp file plus rename); a failed write is only logged."""
    with _lock:
        payload = json.dumps(_state, ensure_ascii=False)
        _mark_dirty(False)
    target = _path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, staging = mkstemp(dir=str(target.parent), prefix='.tool-pins-', suffix='.tmp')
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write(payload)
        os.replace(staging, target)
    except Exception as exc:  # noqa: BLE001 - counts lost here are simply counted again
        _log('save', exc)


def _change_record(counter: str, before: list, after: list) -> dict:
    return {
        'key': counter,
        'brain': brain_name(counter),
        'bot': _is_bot(counter),
        'pins': list(after),
        'added': [fn for fn in after if fn not in before],
        'removed': [fn for fn in before if fn not in after],
    }


def _notify(changes: list) -> None:
    listener = on_change
    for change in changes if listener else ():
        try:
            listener(change)
        except Exception as exc:  # noqa: BLE001
            _log('on_change', exc)


def _refresh(counter: str, record: dict, moment: float, today: int, slots: int):
    """Age one record and rethink its list once its day has passed; the change or None."""
    if int(record.get('day') or 0) != today:
        _decay(record, today)
        _mark_dirty()
    if moment - float(record.get('picked') or 0) < REPICK_S:
        return None
    before = list(record.get('pins') or [])
    after, waiting = pick(record['runs'], record['sizes'], before, slots)
    if waiting != (record.get('waiting') or ''):
        record['waiting'] = waiting
        _mark_dirty()
    # An unchanged list does not start the daily wait, so a first list is not delayed.
    if after == before:
        return None
    record['pins'] = after
    record['picked'] = moment
    _mark_dirty()
    return _change_record(counter, before, after)


def tick(now: float = None) -> list[dict]:
    """Age the counts, rethink each brain's list once its day has passed, save when changed.

    Returns the list changes. Cheap: a few dict passes over at most MAX_TRACKED tools per brain.
    """
    moment = time.time() if now is None else now
    today = int(moment // _DAY_S)
    found: list[dict] = []
    with _guarded():
        slots = _current_limit()
        for counter, raw in list(_brains().items()):
            if isinstance(raw, dict):
                change = _refresh(counter, _record_for(counter), moment, today, slots)
                if change:
                    found.append(change)
        needs_save = _flags['dirty']
    if needs_save:
        _write_state()
    _notify(found)
    return found


def limit_rule(current: int) -> tuple[int, str] | None:
    """Rule for the knob (core_loop): one slot more when a brain has a tool waiting for one, one
    fewer when the limit is above its default and no brain fills it. A limit of 0 means the owner
    switched pinning off, and only the owner switches it back on."""
    if current <= 0:
        return None
    with _guarded():
        records = [(k, b) for k, b in _brains().items() if isinstance(b, dict)]
        queued = [(k, b.get('waiting')) for k, b in records if b.get('waiting')]
        fullest = max((len(b.get('pins') or []) for _k, b in records), default=0)
    verdict = None
    if queued and current < LIMIT_HI:
        counter, tool = queued[0]
        verdict = current + 1, f'brain {brain_name(counter)} hay gọi {tool} nhưng đã hết chỗ ghim'
    elif current > LIMIT_DEFAULT and fullest < current:
        verdict = current - 1, 'không brain nào dùng hết số chỗ ghim'
    return verdict


def _brain_status(counter: str, record: dict, slots: int) -> dict:
    counts = record.get('runs') or {}
    top = sorted(counts.items(), key=lambda item: -float(item[1]))[:5]

    def rounded(name: str) -> float:
        return round(float(record.get(name, 0.0)), 1)

    return {
        'brain': brain_name(counter),
        'audience': 'bot' if _is_bot(counter) else 'owner',
        'pinned': list((record.get('pins') or [])[:slots]),
        'calls_direct': rounded('direct'),
        'calls_after_search': rounded('lazy'),
        'searches': rounded('searches'),
        'most_called': [{'tool': fn, 'calls': round(float(n), 1)} for fn, n in top],
    }


def status() -> list[dict]:
    """Per brain: what is pinned and what the counters say, for `naota_tune op=status`."""
    with _guarded():
        slots = _current_limit()
        return [
            _brain_status(counter, record, slots)
            for counter, record in sorted(_brains().items())
            if isinstance(record, dict)
        ]


def reset_for_tests():
    with _lock:
        _state.clear()
        _state.update({'limit': LIMIT_DEFAULT, 'brains': {}})
        _loaded[:] = [True]
        _mark_dirty(False)
