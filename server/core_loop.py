"""The single self-improvement loop of Naota Core, shared by every tunable setting ("knob").

The owner asked for improvements that grow on their own, cost no speed, and leave a system
that gets better with time and with how it is used. So no part of Naota ships its own tuning
machinery. A part that wants to tune itself registers a Knob here: its bounds, a getter and a
setter, and optionally a rule that reads counters the part already keeps and suggests a value.
This module applies the same discipline to all of them:

  - a rule moves its knob by one step, stays inside the bounds, never touches a knob the owner
    holds, and waits out a cool-down before the next move so two moves never chase each other;
  - each move is written to a log with its actor and reason, announced once, and can be undone
    by its number;
  - an undone move parks the knob for a while so the same rule does not redo it at once;
  - a value the owner set in chat is left alone by every rule for a month.

Actors, cheapest first:
  rule   plain code over counters (`tick` below): no model, no tokens;
  core   Naota Core suggesting a change after thinking, within its daily allowance (not wired
         yet: it only pays off once the other two have produced real data);
  owner  what the person said in chat (`naota_tune`): always applies and may skip steps.

The background scorecard (job_scorecard.py) is the first family of knobs, one per job, moved
by `job_scorecard.step` after every run, so it keeps its own table. `status` and `undo` here
cover both, giving the owner one list.

Cost: `tick` runs every few minutes and only calls small functions over in-memory numbers or
one small file; a move writes one row. Nothing here runs inside a chat turn.
"""

from __future__ import annotations

import dataclasses
import functools
import sys
import threading
import time
from collections.abc import Callable

import job_scorecard

ACTORS = frozenset({'owner', 'core', 'rule'})
DAY_S = 86400
COOLDOWN_S = DAY_S  # one rule move per knob per day at most
HOLD_AFTER_UNDO_S = 14 * DAY_S  # rules skip a knob for two weeks after one of their moves is undone
HOLD_AFTER_OWNER_S = 30 * DAY_S  # rules skip a knob for a month after the owner set it

_lock = threading.RLock()
_KNOBS: dict[str, Knob] = {}
_last_move: dict[str, float] = {}  # knob id -> when a rule last moved it
_held: dict[str, float] = {}  # knob id -> rules may not move it before this time
_loaded = [False]
# Receives the change dict after each move (main.py shows it as a notice). Errors are swallowed.
on_change: Callable[[dict], None] | None = None

_TABLE_SQL = (
    'CREATE TABLE IF NOT EXISTS knob_changes('
    'id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, knob TEXT, old INTEGER, '
    'new INTEGER, actor TEXT, why TEXT, reverted REAL)'
)
_LOG_FIELDS = ('id', 'ts', 'knob', 'old', 'new', 'actor', 'why', 'reverted')

Getter = Callable[[], int]
Setter = Callable[[int], None]
Rule = Callable[[int], 'tuple | None']


def _never_frozen() -> bool:
    return False


@dataclasses.dataclass
class Knob:
    id: str  # e.g. "learn.min_turns"
    title_vi: str
    title_en: str
    lo: int
    hi: int
    default: int
    read: Getter
    write: Setter
    # Pure code: given the current value, returns (new value, reason) or None.
    rule: Rule | None = None
    # True while the owner pins this value from somewhere else; rules then keep off.
    frozen: Callable[[], bool] = _never_frozen
    step: int = 1

    def clamp(self, value) -> int:
        return max(self.lo, min(int(value), self.hi))


def _warn(where: str, err: Exception) -> None:
    print(f'[core loop] {where}: {type(err).__name__}: {err}', file=sys.stderr)


def _hold(knob_id: str, until: float) -> None:
    """Extend the rule ban on a knob to `until`, never shortening one already in place."""
    _held[knob_id] = max(until, _held.get(knob_id, 0))


def _rules_barred(knob: Knob, now: float) -> bool:
    """The owner holds the knob, or it is parked after an undo or an owner change."""
    return knob.frozen() or now < _held.get(knob.id, 0)


def _cooling(knob_id: str, now: float) -> bool:
    return now - _last_move.get(knob_id, 0) < COOLDOWN_S


def _attempt(where: str, func, *args) -> tuple:
    """Call `func(*args)` and return (True, result). If it raises, log it under `where` (when
    given) and return (False, None): one broken part never stops the loop."""
    try:
        return True, func(*args)
    except Exception as err:  # noqa: BLE001
        if where:
            _warn(where, err)
        return False, None


def _write_ok(knob: Knob, value, where: str) -> bool:
    """Store `value` (clamped to the bounds) through the knob's setter; False on failure."""
    return _attempt(where, lambda: knob.write(knob.clamp(value)))[0]


def _synchronized(func):
    """Run the whole function while holding the module lock (re-entrant)."""

    @functools.wraps(func)
    def locked(*args, **kwargs):
        with _lock:
            return func(*args, **kwargs)

    return locked


@_synchronized
def _db_call(work, where: str = ''):
    """Run `work(connection)`. A failure is logged when `where` names the step, and gives None:
    a damaged log never stops the loop."""
    return _attempt(where, lambda: work(job_scorecard._db()))[1]


@_synchronized
def register(new_knob: Knob) -> Knob:
    _KNOBS[new_knob.id] = new_knob
    return new_knob


@_synchronized
def knobs() -> list[Knob]:
    return [*_KNOBS.values()]


def _restore_from_log(conn) -> None:
    """Rebuild cool-downs and holds from the latest log rows, so a restart neither lets a rule
    repeat a move it just made nor redo a move that was undone."""
    started = time.time()
    rows = conn.execute(
        'SELECT knob, ts, actor, reverted FROM knob_changes ORDER BY id DESC LIMIT 200'
    )
    for knob_id, moved_at, actor, reverted_at in rows:
        moved_at = float(moved_at or 0)
        by_rule = actor == 'rule'
        if by_rule:
            # Newest row comes first, so the first one seen is the last move.
            _last_move.setdefault(knob_id, moved_at)
        undo_end = float(reverted_at) + HOLD_AFTER_UNDO_S if reverted_at else 0.0
        owner_end = moved_at + HOLD_AFTER_OWNER_S
        if undo_end > started:
            _hold(knob_id, undo_end)
        elif actor == 'owner' and not reverted_at and owner_end > started:
            _hold(knob_id, owner_end)


def _create_and_restore(conn) -> None:
    conn.execute(_TABLE_SQL)
    conn.commit()
    _restore_from_log(conn)


@_synchronized
def _load_once() -> None:
    if not _loaded[0]:
        _db_call(_create_and_restore, 'table')
        _loaded[0] = True


def _ensure_table() -> None:
    # Checked once without the lock so the common case (already loaded) costs nothing.
    if not _loaded[0]:
        _load_once()


def _prepare(now: float | None = None) -> float:
    """Load the guards from the log once, then return the clock to use (`now` or the time)."""
    _ensure_table()
    return time.time() if now is None else now


def _one_step(knob: Knob, current: int, wanted: int) -> int:
    """Move at most one step from `current` towards `wanted`."""
    if wanted == current:
        return current
    direction = 1 if wanted > current else -1
    return knob.clamp(current + direction * knob.step)


@_synchronized
def _record(knob: Knob, entry: dict, actor: str, now: float) -> None:
    """Update the in-memory guards and append the move to the log; sets entry["id"]."""
    row = (now, knob.id, entry['old'], entry['new'], actor, entry['why'])

    def insert(conn):
        cursor = conn.execute(
            'INSERT INTO knob_changes(ts, knob, old, new, actor, why) VALUES(?,?,?,?,?,?)', row
        )
        conn.commit()
        return cursor.lastrowid

    if actor == 'owner':
        _hold(knob.id, now + HOLD_AFTER_OWNER_S)
    elif actor == 'rule':
        _last_move[knob.id] = now
    row_id = _db_call(insert, 'log')
    entry['id'] = '' if row_id is None else f'k{row_id}'


def _announce(entry: dict) -> None:
    if on_change is not None:
        _attempt('on_change', on_change, entry)


def _target(knob: Knob, actor: str, new, now: float):
    """(before, after) for a move, or None when the actor may not move this knob now."""
    ok, pair = _attempt(f'read {knob.id}', lambda: (knob.clamp(knob.read()), knob.clamp(new)))
    if not ok:
        return None
    before, wanted = pair
    if actor == 'owner':
        return before, wanted
    blocked = _rules_barred(knob, now) or (actor == 'rule' and _cooling(knob.id, now))
    return None if blocked else (before, _one_step(knob, before, wanted))


def change(knob_id: str, new, actor: str, why: str = '', now: float = None) -> dict | None:
    """Move one knob and return the change, or None when nothing moved (unknown knob or actor,
    same value, held, still cooling down).

    Rules and Naota Core move one step; the owner may jump. Bounds always apply."""
    now = _prepare(now)
    knob = _KNOBS.get(str(knob_id)) if actor in ACTORS else None
    plan = _target(knob, actor, new, now) if knob is not None else None
    if plan is None or plan[0] == plan[1] or not _write_ok(knob, plan[1], f'write {knob.id}'):
        return None
    before, after = plan
    entry = dict(
        ts=now,
        knob=knob.id,
        title_vi=knob.title_vi,
        title_en=knob.title_en,
        old=before,
        new=after,
        actor=actor,
        why=str(why or '')[:300],
    )
    _record(knob, entry, actor, now)
    _announce(entry)
    return entry


def _ask_rule(knob: Knob, now: float):
    """The rule's suggestion for one knob, or None when it may not move or has nothing to say."""
    may_move = knob.rule is not None and not _rules_barred(knob, now)
    if may_move and not _cooling(knob.id, now):
        suggestion = _attempt(f'rule {knob.id}', lambda: knob.rule(knob.clamp(knob.read())))[1]
        return suggestion or None
    return None


def tick(now: float = None) -> list[dict]:
    """Give every knob's rule one look at its counters. Rules are cheap by contract: they read
    counters, never scan history, never call a model. Returns the moves made."""
    now = _prepare(now)
    moves = []
    for knob in knobs():
        suggestion = _ask_rule(knob, now)
        if suggestion:
            reason = suggestion[1] if len(suggestion) > 1 else ''
            moved = change(knob.id, suggestion[0], 'rule', reason, now=now)
            if moved:
                moves.append(moved)
    return moves


@_synchronized
def _mark_reverted(knob_id: str, number: int, reverted_at: float) -> None:
    _held[knob_id] = reverted_at + HOLD_AFTER_UNDO_S

    def mark(conn):
        conn.execute('UPDATE knob_changes SET reverted = ? WHERE id = ?', (reverted_at, number))
        conn.commit()

    _db_call(mark)


def _undo_knob_move(number: int) -> dict | None:
    def lookup(conn):
        query = 'SELECT knob, old, reverted FROM knob_changes WHERE id = ?'
        return conn.execute(query, (number,)).fetchone()

    found = _db_call(lookup)
    knob = _KNOBS.get(found[0]) if found and not found[2] else None
    if knob is None or not _write_ok(knob, found[1], f'undo {knob.id}'):
        return None
    previous = knob.clamp(found[1])
    _mark_reverted(knob.id, number, time.time())
    return {'knob': knob.id, 'label': knob.title_vi, 'value': previous}


def undo(change_id) -> dict | None:
    """Revert one move by the number its notice showed. "k12" is a knob move logged here; a bare
    number is a model change of the background scorecard. Rules then skip that knob for
    HOLD_AFTER_UNDO_S."""
    ref = str(change_id or '').strip().lower()
    is_knob_move = ref.startswith('k')
    if is_knob_move:
        _prepare()
    try:
        number = int(ref[1:] if is_knob_move else ref)
        return _undo_knob_move(number) if is_knob_move else job_scorecard.undo(number)
    except (TypeError, ValueError):
        return None


def _knob_status(knob: Knob, now: float) -> dict:
    # A failing getter still lists the knob, at its default value.
    ok, value = _attempt('', lambda: knob.clamp(knob.read()))
    if not ok:
        value = knob.default
    tuning = knob.rule is not None and not knob.frozen() and _held.get(knob.id, 0) <= now
    return dict(
        knob=knob.id,
        label=knob.title_vi,
        value=value,
        default=knob.default,
        min=knob.lo,
        max=knob.hi,
        self_tuning=tuning,
    )


def _recent_moves() -> list[dict]:
    query = f'SELECT {", ".join(_LOG_FIELDS)} FROM knob_changes ORDER BY id DESC LIMIT 10'
    found = []

    def collect(conn):
        for row in conn.execute(query):
            item = dict(zip(_LOG_FIELDS, row))
            item['id'] = f'k{item["id"]}'
            found.append(item)

    _db_call(collect)
    return found


def status() -> dict[str, list]:
    """Each knob with its value, bounds and the latest moves, for `naota_tune op=status`."""
    now = _prepare()
    listing = [_knob_status(knob, now) for knob in knobs()]
    return {'knobs': listing, 'knob_changes': _recent_moves()}


@_synchronized
def reset_for_tests() -> None:
    for table in (_KNOBS, _last_move, _held):
        table.clear()
    _loaded[0] = False
