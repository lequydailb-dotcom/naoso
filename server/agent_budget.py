"""Per-agent daily allowance of self-started turns, `agent_daily_calls` (T3 part L).

Design: team-adaptive section 9; contract team-chat-t3-contract section 3; notes in
team-chat-t3-learn.

- Default 6 turns a day per agent. ONLY the owner changes it ("Không giới hạn" = None
  included); a team lead, even one with full access, cannot.
- Counting reads the shared turn ledger `agent_calls` directly (there is no second ledger): the
  agent's rows for the day (machine clock), `refunded` rows excluded, whose purpose is
  self-started (`proactive`, `scan`, `review`, `reaction_review`), plus proactive judging in a
  PRIVATE chat (`judge_batch` with an `agent_key` and a `dm:` context). Batch judging in a team
  counts towards that team's `judge_daily`, not here.
- Priority: `reaction_review` > `related_review` > `wait_unblocked` > proactive/scan/self-review.
  Two turns a day are always held back for the first two kinds: any other kind may only use up
  to `cap - (2 - turns of those two kinds used today)`.
- `try_spend` only CHECKS and writes no turn: the real turn is counted when the caller reserves
  the ledger right after, so a refunded turn (never reached the model) gives the allowance back.
  When the allowance is used up the caller keeps the reason `pending` and shows "Chờ hạn mức".
- Once the day rolls over, each reason that had to wait gets at most ONE turn per day (no mass
  catch-up).
- Learning, feedback or an agent's own instructions never raise the allowance.
"""

from __future__ import annotations

import time
from contextlib import closing
from typing import Any, Callable, Optional

DEFAULT_DAILY = 6
RESERVED = 2
MAX_DAILY = 200
PRIORITY = {
    'reaction_review': 0,
    'related_review': 1,
    'wait_unblocked': 2,
    'proactive': 3,
    'proactive_judge': 3,
    'scan': 3,
    'review': 3,
}
RESERVED_FOR = ('reaction_review', 'related_review')
LEDGER_PURPOSES = ('proactive', 'scan', 'review', 'reaction_review')

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_budget(
  agent_key TEXT PRIMARY KEY, daily_calls INTEGER, unlimited INTEGER NOT NULL DEFAULT 0,
  by TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS agent_budget_waits(
  agent_key TEXT NOT NULL, reason_ref TEXT NOT NULL, day TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY(agent_key, reason_ref, day));
"""
_UPSERT_CAP = (
    'INSERT INTO agent_budget(agent_key,daily_calls,unlimited,by,updated_at) VALUES(?,?,?,?,?) '
    'ON CONFLICT(agent_key) DO UPDATE SET daily_calls=excluded.daily_calls, '
    'unlimited=excluded.unlimited, by=excluded.by, updated_at=excluded.updated_at'
)
_UNLIMITED_WORDS = ('unlimited', 'none')
_LIVE_STATUSES = "('reserved','running')"
_WAIT_RETENTION = 7 * 24 * 60 * 60
_READY: set = set()
_STORE: list = [None]


def _now(at: Optional[float]) -> float:
    return time.time() if at is None else float(at)


def wire(store_fn: Optional[Callable[[], Any]]) -> None:
    """`main.py` plugs in the default resonance store (a function returning a store or None),
    used when P and J call `try_spend(agent_key, purpose)` without one."""
    _STORE[0] = store_fn


def _default_store():
    provider = _STORE[0]
    if provider is None:
        return None
    try:
        return provider()
    except Exception:  # noqa: BLE001
        return None


def ensure(store, force: bool = False) -> None:
    """Create the two tables once per store path (again when `force`)."""
    marker = str(getattr(store, 'path', id(store)))
    if force or marker not in _READY:
        with closing(store._conn()) as connection:
            connection.executescript(_SCHEMA)
        _READY.add(marker)


def day_start(at: float) -> float:
    """Local midnight of the day containing `at`."""
    parts = time.localtime(at)
    return time.mktime((parts.tm_year, parts.tm_mon, parts.tm_mday, 0, 0, 0, 0, 0, -1))


def day_tag(at: float) -> str:
    return time.strftime('%Y-%m-%d', time.localtime(at))


def get_cap(store, agent_key: str) -> Optional[int]:
    """The agent's daily cap: a number, or None when the owner chose "Không giới hạn".
    Never set: the default of 6."""
    ensure(store)
    with closing(store._conn()) as connection:
        stored = connection.execute(
            'SELECT daily_calls, unlimited FROM agent_budget WHERE agent_key=?', (str(agent_key),)
        ).fetchone()
    if stored is None:
        return DEFAULT_DAILY
    if stored['unlimited']:
        return None
    calls = stored['daily_calls']
    return DEFAULT_DAILY if calls is None else int(calls)


def _parse_cap(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = None
    if number is None:
        raise ValueError('hạn mức phải là số hay Không giới hạn')
    if number < 0 or number > MAX_DAILY:
        raise ValueError(f'hạn mức phải trong 0 tới {MAX_DAILY}')
    return number


def set_cap(
    store, agent_key: str, value: Any, by: str = 'owner', at: Optional[float] = None
) -> Optional[int]:
    """The owner sets the daily cap: a number 0..200, or "unlimited"/None for no limit.

    Anyone else gets PermissionError: learning, feedback, a team lead or full access cannot raise
    this cap.
    """
    if str(by) != 'owner':
        raise PermissionError('chỉ chủ mới đổi được hạn mức lượt mỗi ngày của trợ lý')
    # An empty string is NOT "no limit" (review T3 L P3): an empty box is an input error (400),
    # never a silent removal of the cap.
    unlimited = value is None or str(value).strip().lower() in _UNLIMITED_WORDS
    cap = None if unlimited else _parse_cap(value)
    ensure(store)
    stamp = _now(at)
    with store._Tx(store) as connection:
        connection.execute(_UPSERT_CAP, (str(agent_key), cap, int(unlimited), 'owner', stamp))
    return cap


def _counted_where() -> str:
    """SQL condition selecting exactly the ledger rows that count against the allowance."""
    listed = ','.join(f"'{purpose}'" for purpose in LEDGER_PURPOSES)
    return (
        "agent_key=? AND created_at>=? AND status<>'refunded' AND "
        f"(purpose IN ({listed}) OR (purpose='judge_batch' AND context_ref LIKE 'dm:%'))"
    )


def usage(store, agent_key: str, at: Optional[float] = None) -> dict:
    """Today's allowance: {cap, used, reserved_used, left, by_purpose, day_start}; `cap` None
    means no limit."""
    stamp = _now(at)
    ensure(store)
    midnight = day_start(stamp)
    agent = str(agent_key)
    with closing(store._conn()) as connection:
        counted = connection.execute(
            f'SELECT purpose, reason_ref FROM agent_calls WHERE {_counted_where()}',
            (agent, midnight),
        ).fetchall()
        related_refs = {
            f'wr:{row["id"]}'
            for row in connection.execute(
                "SELECT id FROM agent_wake_reasons WHERE agent_key=? AND code='related_review'",
                (agent,),
            ).fetchall()
        }
    per_purpose: dict = {}
    held_kinds = 0
    for row in counted:
        purpose = row['purpose']
        if purpose == 'judge_batch':
            is_related = row['reason_ref'] in related_refs
            purpose = 'related_review' if is_related else 'proactive_judge'
        per_purpose[purpose] = per_purpose.get(purpose, 0) + 1
        held_kinds += purpose in RESERVED_FOR
    cap = get_cap(store, agent)
    spent = len(counted)
    return {
        'agent_key': agent,
        'cap': cap,
        'used': spent,
        'reserved_used': held_kinds,
        'left': None if cap is None else max(0, cap - spent),
        'reserved': RESERVED,
        'by_purpose': per_purpose,
        'day_start': midnight,
    }


def runs(store, agent_key: str, finished_limit: int = 40) -> list:
    """The agent's self-started turns: the same rows `usage` counts (same condition, no day
    limit). Every turn still in flight, then the newest `finished_limit` settled ones (by start
    time, the order the tab lists cards in). The assistant's Work tab reads this so the "did it
    N times today" number and the list never disagree."""
    ensure(store)
    agent = str(agent_key or '')
    if not agent:
        return []
    select = (
        'SELECT id, purpose, context_ref, reason_ref, status, created_at, settled_at '
        f'FROM agent_calls WHERE {_counted_where()} AND status '
    )
    newest_first = ' ORDER BY created_at DESC, id DESC'
    with closing(store._conn()) as connection:
        in_flight = connection.execute(
            f'{select}IN {_LIVE_STATUSES}{newest_first}', (agent, 0)
        ).fetchall()
        settled = connection.execute(
            f'{select}NOT IN {_LIVE_STATUSES}{newest_first} LIMIT ?',
            (agent, 0, max(0, int(finished_limit))),
        ).fetchall()
    return [dict(row) for row in (*in_flight, *settled)]


def _purpose_of(purpose: str) -> str:
    name = str(purpose or '')
    return name if name in PRIORITY else 'proactive'


def _ran_after_waiting(store, agent: str, reason_ref: str, stamp: float, midnight: float) -> bool:
    """True when this reason waited on an earlier day AND already got its one turn today."""
    with closing(store._conn()) as connection:
        waited_before = connection.execute(
            'SELECT 1 FROM agent_budget_waits WHERE agent_key=? AND reason_ref=? AND day<?',
            (agent, reason_ref, day_tag(stamp)),
        ).fetchone()
        ran_today = connection.execute(
            "SELECT 1 FROM agent_calls WHERE reason_ref=? AND created_at>=? AND status<>'refunded'",
            (reason_ref, midnight),
        ).fetchone()
    return bool(waited_before and ran_today)


def try_spend(
    agent_key: str,
    purpose: str,
    at: Optional[float] = None,
    *,
    store: Any = None,
    reason_ref: Optional[str] = None,
    units: int = 1,
) -> tuple:
    """May ONE more self-started turn of `purpose` run today: (True, "") or (False, reason).

    Call it BEFORE reserving the ledger. `reason_ref` (`wr:<id>`): a reason that already had to
    wait gets only one turn per day after that. `units`: how many turns must still be free (a
    reaction review in a private chat needs 2, the review and the judging of the new message,
    review T3 L P2-1). No store wired or available: allowed (then no self-started turn can run at
    all; the server-wide cap still applies at the ledger).
    """
    target = _default_store() if store is None else store
    if target is None:
        return True, ''
    stamp = _now(at)
    kind = _purpose_of(purpose)
    agent = str(agent_key or '')
    if not agent:
        return True, ''
    today = usage(target, agent, stamp)
    if reason_ref and _ran_after_waiting(target, agent, str(reason_ref), stamp, today['day_start']):
        return False, 'backlog_once'
    cap = today['cap']
    if cap is None:
        return True, ''
    needed_beyond_one = max(0, int(units or 1) - 1)
    ceiling = cap
    if kind not in RESERVED_FOR:
        ceiling -= max(0, RESERVED - today['reserved_used'])
    if today['used'] + needed_beyond_one < ceiling:
        return True, ''
    if reason_ref:
        note_wait(target, agent, str(reason_ref), stamp)
    return False, 'agent_daily_calls'


def note_wait(store, agent_key: str, reason_ref: str, at: Optional[float] = None) -> None:
    """Remember that this reason waited on the allowance today (so the next day does not catch up
    in bulk). Marks older than 7 days are pruned."""
    stamp = _now(at)
    ensure(store)
    with store._Tx(store) as connection:
        connection.execute(
            'INSERT OR IGNORE INTO agent_budget_waits(agent_key,reason_ref,day,at) VALUES(?,?,?,?)',
            (str(agent_key), str(reason_ref), day_tag(stamp), stamp),
        )
        connection.execute('DELETE FROM agent_budget_waits WHERE at<?', (stamp - _WAIT_RETENTION,))


def sort_by_priority(reasons: list) -> list:
    """Order layer-3 reasons by who spends the allowance first (`code`), oldest first within a
    kind."""

    def rank(reason):
        return PRIORITY.get(str(reason.get('code') or ''), 9), int(reason.get('id') or 0)

    return sorted(reasons or [], key=rank)


def limits_row(store: Any = None, agent_key: Optional[str] = None) -> dict:
    """The row of the T1 limits table ("owner" group): default 6, "no limit" allowed; the owner
    tunes each assistant in the Lessons and allowance table."""
    value: Optional[int] = DEFAULT_DAILY
    if store is not None and agent_key:
        try:
            value = get_cap(store, agent_key)
        except Exception:  # noqa: BLE001
            value = DEFAULT_DAILY
    return {
        'key': 'agent_daily_calls',
        'category': 'owner',
        'value': value,
        'unit': 'count',
        'unlimited_ok': True,
        'reserved': RESERVED,
    }
