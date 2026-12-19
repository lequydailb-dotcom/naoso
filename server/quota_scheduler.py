"""One shared tokens-per-minute ledger for every caller that talks to a model.

Why: a TPM limit belongs to the ACCOUNT, not to one code path. Before this module `admit_quota`
only saw the reservations of the four canary paths, while `usage_store.record` is reached from
ten places (legacy chat, background loops, Kanban tasks, reminders, Telegram, CLI, Codex). Every
non-canary turn therefore spent real quota without anyone seeing it.

The concrete failure: a canary asked "how many tokens went out in the last 60 seconds", got a
number lower than the truth, and let through exactly the request that broke the limit. A
background loop running while the owner chats is the textbook case.

How double counting is avoided (the easy part to get wrong):
  - this ledger records the REAL usage of every turn, whatever path it took;
  - `quota_reservations` now only counts what is IN FLIGHT (status ADMITTED), the estimates of
    requests that have not reported their true numbers yet;
  - so used = real (here) + in flight (reservations). A canary turn passes through both, but at
    different moments, never both at once.

State is kept in memory (deques), never on disk. The window is at most an hour, so losing it on a
restart is fine, and having no dependencies lets anyone import this module without import cycles."""

import time
from collections import defaultdict, deque
from threading import Lock

# Longest window anyone may ask for; equal to admit_quota's ceiling so both sides agree.
WINDOW_MAX_SECONDS: int = 3600

_DEFAULT_WINDOW = 60
_guard = Lock()
# (provider, model) -> deque of (timestamp, tokens) or (timestamp, tokens, observation id), by time.
_entries: dict[tuple[str, str], deque] = defaultdict(deque)


def _bucket_key(provider: str | None, model: str | None) -> tuple[str, str]:
    provider_name = str(provider or '?').strip().casefold()
    model_name = str(model or '?').strip()
    return provider_name, model_name


def _clock(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _drop_expired(rows: deque, moment: float) -> None:
    """Remove rows older than the longest window, counted back from `moment`."""
    oldest_allowed = moment - WINDOW_MAX_SECONDS
    while rows and rows[0][0] < oldest_allowed:
        rows.popleft()


def observe(provider: str, model: str, tokens: int | str | None, now: float | None = None) -> None:
    """Record the real token count of one turn. Every path that calls a model calls this.

    It never raises: quota bookkeeping is secondary, and breaking a chat turn over it would be the
    wrong trade."""
    try:
        spent = max(0, int(tokens or 0))
        if spent:
            moment = _clock(now)
            with _guard:
                rows = _entries[_bucket_key(provider, model)]
                rows.append((moment, spent))
                _drop_expired(rows, moment)
    except Exception:  # noqa: BLE001 - see the docstring
        pass


def observe_snapshot(
    provider: str, model: str, observation_id: str, points, now: float | None = None
) -> None:
    """Swap in a fresh projection of one attributed observation, keeping each point's own time.

    Rows earlier written for `observation_id` are replaced by `points` ((time, tokens) pairs);
    everything else in the ledger stays. Never raises."""
    try:
        moment = _clock(now)
        fresh = [(float(at), max(0, int(count)), observation_id) for at, count in points]
        with _guard:
            rows = _entries[_bucket_key(provider, model)]
            kept = [row for row in rows if len(row) < 3 or row[2] != observation_id]
            kept.extend(row for row in fresh if row[1] > 0)
            kept.sort(key=lambda row: row[0])
            rows.clear()
            rows.extend(kept)
            _drop_expired(rows, moment)
    except Exception:  # noqa: BLE001 - same reason as observe
        pass


def used(provider: str, model: str, window_seconds: int = 60, now: float | None = None) -> int:
    """Real tokens spent for this provider and model within the last `window_seconds`."""
    total = 0
    try:
        span = min(int(window_seconds or _DEFAULT_WINDOW), WINDOW_MAX_SECONDS)
        moment = _clock(now)
        since = moment - max(1, span)
        with _guard:
            rows = _entries.get(_bucket_key(provider, model))
            if rows:
                _drop_expired(rows, moment)
                total = sum(row[1] for row in rows if row[0] >= since)
    except Exception:  # noqa: BLE001 - unreadable input counts as nothing spent
        total = 0
    return total


def snapshot(window_seconds: int = 60, now: float | None = None) -> dict[str, int]:
    """Usage per "provider|model" inside the window, for the Diagnostics page.

    This answers "why was the canary refused when I was not even chatting": a background loop
    had just burned the quota."""
    totals: dict[str, int] = {}
    try:
        moment = _clock(now)
        with _guard:
            pairs = list(_entries)
        for provider, model in pairs:
            spent = used(provider, model, window_seconds, moment)
            if spent > 0:
                totals[provider + '|' + model] = spent
    except Exception:  # noqa: BLE001 - keep whatever was gathered so far
        pass
    return totals


def reset() -> None:
    """Empty the ledger (tests only)."""
    with _guard:
        _entries.clear()
