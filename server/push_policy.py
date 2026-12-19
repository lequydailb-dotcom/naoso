"""Which notices are allowed to make the owner's phone buzz.

notify_policy.py already decides whether a notice is loud at all. This module adds the parts that
need memory across pushes:

* Learning (A). Each push gets an id. dashboard/sw.js reports back a tap ("open") or a swipe
  ("close"); a push left alone for a day is treated as ignored. A kind that was ignored `STREAK`
  times running, or opened under `LOW_RATE` of the time across `MIN_RESOLVED` settled pushes,
  becomes a mute candidate. main.py turns a candidate into a notify_policy rule owned by Naota
  Core, which the owner can revert from the bell filter. Urgent pushes are never candidates.
* Daily budget (C). `push.daily_budget` (default 8, 0 means unlimited). Once spent, anything not
  urgent stays silent and waits for the digest.
* Digest (D). At each of `DIGEST_TIMES` the important notices that stayed silent are summed up in
  one push, e.g. "5 notices worth a look: Job results 3, Assistant suggestions 2". Setting
  `push.digest` to "off" disables it.
* Urgent check (E). An urgent claim without an accepted reason, or from a job that claims urgent
  on most of its runs, is downgraded to important.
* Chat answers buzz at most once per chat every `CHAT_GAP_S` seconds, so a conversation does not
  ring on every turn.

Everything is kept in STATE_DIR/push_policy.json behind a single lock. Sending is main.py's job;
nothing here sends.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from config import STATE_DIR

STORE = STATE_DIR / 'push_policy.json'
_LOCK = threading.RLock()

_DAY_S = 86400

DEFAULT_BUDGET = 8
BUDGET_MAX = 50
CHAT_GAP_S = 600  # ten minutes between two buzzes of the same chat
IGNORE_AFTER_S = _DAY_S  # untouched for this long means ignored
STREAK = 5  # consecutive ignores that make a kind a mute candidate
MIN_RESOLVED = 10  # settled pushes needed before the open rate is judged
LOW_RATE = 0.2  # open rate below this makes a kind a mute candidate
SENT_KEEP = 800
DIGEST_TIMES = ('11:30', '17:30')
DIGEST_KEEP_S = _DAY_S
DIGEST_MAX = 200
URGENT_WHY = ('error', 'money', 'customer', 'question', 'deadline')
ACT_WINDOW = 8  # how many recent runs of a job are weighed
ACT_MIN = 6  # fewer runs than this and the share is not judged yet
ACT_SHARE = 0.5  # claiming urgent on a bigger share than this is crying wolf

ANSWER_KEY = 'answer|chat answer'  # notify_policy key for chat answers (group "answer")
DIGEST_KEY = 'digest'
NO_LEARN = ('digest', 'test')

_CHAT_LAST_MAX = 300  # remembered chats before the oldest are dropped
_CHAT_LAST_DROP = 100
_ACT_JOBS_MAX = 500  # remembered jobs before the earliest are dropped
_ACT_JOBS_DROP = 100
_DECISIVE = ('open', 'close', 'ignore')


_now = time.time


def _when(now: float | None) -> float:
    return _now() if now is None else now


@contextmanager
def _editing():
    """Hold the lock around a read-modify-write; the state is saved when the block ends cleanly."""
    with _LOCK:
        state = _read_state()
        yield state
        _write_state(state)


def _snapshot() -> dict:
    with _LOCK:
        return _read_state()


def _empty_state() -> dict:
    """A fresh state document; also the type template that `_load` repairs against."""
    return {
        'version': 1,
        'day': {'date': '', 'count': 0},
        'sent': [],
        'chat_last': {},
        'digest': {'queue': [], 'last_slot': ''},
        'act': {},
        'learned': {},
    }


def _read_state() -> dict:
    try:
        state = json.loads(STORE.read_text(encoding='utf-8'))
    except OSError:
        return _empty_state()
    except ValueError as exc:  # bad JSON, or bytes that are not UTF-8
        print(f'[push policy] broken {STORE.name}: {exc}', file=sys.stderr)
        return _empty_state()
    if not isinstance(state, dict):
        return _empty_state()
    # Any section with the wrong shape is replaced by its empty default.
    for section, default in _empty_state().items():
        if not isinstance(state.get(section), type(default)):
            state[section] = default
    return state


def _write_state(state: dict) -> None:
    staging = STORE.with_suffix('.json.tmp')
    try:
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        staging.replace(STORE)
    except OSError as exc:
        print(f'[push policy] cannot save: {exc}', file=sys.stderr)


def _owner_time(ts: float) -> datetime:
    """Timestamp in the owner's timezone from Settings, so "today" and 11:30 mean their clock."""
    import localefmt

    return datetime.fromtimestamp(ts, tz=localefmt.tz())


def _owner_date(ts: float) -> str:
    return _owner_time(ts).strftime('%Y-%m-%d')


def _speaks_vi() -> bool:
    try:
        import localefmt

        return localefmt.chu('vi', 'en') == 'vi'
    except Exception:
        return True  # unknown setting: default to Vietnamese


def _clip(value, limit: int) -> str:
    return str(value or '')[:limit]


def _ts(entry: dict) -> float:
    return float(entry.get('ts') or 0)


# Settings ------------------------------------------------------------------------------------------


def _push_settings(settings: dict | None) -> dict:
    return (settings or {}).get('push') or {}


def budget(settings: dict | None) -> int:
    """How many pushes a day may ring before non-urgent notices go quiet; 0 means no cap."""
    configured = _push_settings(settings).get('daily_budget')
    wanted = DEFAULT_BUDGET
    if configured not in (None, ''):
        try:
            wanted = min(BUDGET_MAX, max(0, int(configured)))
        except (TypeError, ValueError):
            wanted = DEFAULT_BUDGET
    return wanted


def digest_on(settings: dict | None) -> bool:
    mode = _push_settings(settings).get('digest') or 'on'
    return str(mode) != 'off'


# C: daily budget -----------------------------------------------------------------------------------


def _today(state: dict, now: float) -> int:
    """Today's push count, rolling the counter over when the owner's date changed."""
    today = _owner_date(now)
    if state['day'].get('date') != today:
        state['day'] = {'date': today, 'count': 0}
    return int(state['day'].get('count') or 0)


def count_today(now: float | None = None) -> int:
    moment = _when(now)
    return _today(_snapshot(), moment)


def over_budget(level: str, settings: dict | None, now: float | None = None) -> bool:
    """Whether a notice at `level` has to stay silent for the rest of today (urgent never does)."""
    if level == 'urgent':
        return False
    cap = budget(settings)
    if not cap:
        return False
    return count_today(now) >= cap


# Chat answers --------------------------------------------------------------------------------------


def chat_throttled(sid: str, now: float | None = None) -> bool:
    moment = _when(now)
    previous = _snapshot()['chat_last'].get(str(sid or ''))
    return moment - float(previous or 0) < CHAT_GAP_S


# A: sent pushes and the owner's reaction ------------------------------------------------------------


def _forget_oldest_chats(chat_last: dict) -> None:
    if len(chat_last) <= _CHAT_LAST_MAX:
        return
    by_age = sorted(chat_last, key=chat_last.get)
    for sid in by_age[:_CHAT_LAST_DROP]:
        chat_last.pop(sid, None)


def record_push(
    key: str,
    kind: str,
    label: str = '',
    sid: str = '',
    level: str = '',
    now: float | None = None,
) -> str:
    """Charge one push to today's budget and keep it for learning. The id goes along to sw.js."""
    moment = _when(now)
    push_id = uuid.uuid4().hex[:12]
    entry = {
        'id': push_id,
        'ts': moment,
        'key': _clip(key, 140),
        'kind': _clip(kind, 12),
        'label': _clip(label, 120),
        'sid': _clip(sid, 64),
        'level': _clip(level, 12),
        'ev': '',
    }
    with _editing() as state:
        state['day']['count'] = _today(state, moment) + 1
        sent = state['sent']
        sent.append(entry)
        state['sent'] = sent[-SENT_KEEP:]
        if kind == 'answer' and sid:
            state['chat_last'][str(sid)] = moment
            _forget_oldest_chats(state['chat_last'])
    return push_id


def engage(nid: str, ev: str) -> dict | None:
    """Record a tap ("open") or swipe ("close") on one push; a later swipe never replaces a tap."""
    if not nid or ev not in ('open', 'close'):
        return None
    found = None
    with _LOCK:
        state = _read_state()
        match = next((p for p in reversed(state['sent']) if p.get('id') == nid), None)
        if match is not None:
            if match.get('ev') != 'open':
                match.update(ev=ev, ev_ts=_now())
                _write_state(state)
            found = dict(match)
    return found


def _outcome(push: dict, now: float, seen: Callable[[dict], bool] | None) -> str:
    """Classify one push.

    "open" or "close" when the owner reacted, "" while it is under a day old, "neutral" when the
    `seen` callback says it was read somewhere else, otherwise "ignore".
    """
    reaction = push.get('ev') or ''
    if reaction in ('open', 'close'):
        return reaction
    if now - _ts(push) < IGNORE_AFTER_S:
        return ''
    try:
        read_elsewhere = bool(seen and seen(push))
    except Exception:  # noqa: BLE001
        read_elsewhere = False
    return 'neutral' if read_elsewhere else 'ignore'


def _mute_reason(outcomes: list, vi: bool) -> str:
    """Why a kind should be muted, or '' when its history does not justify it."""
    total = len(outcomes)
    if total >= STREAK and 'open' not in outcomes[-STREAK:]:
        if vi:
            return f'{STREAK} lần gần nhất tin này báo lên điện thoại, bạn đều không mở.'
        return f'You did not open the last {STREAK} of these on your phone.'
    taps = outcomes.count('open')
    if total >= MIN_RESOLVED and taps / total < LOW_RATE:
        if vi:
            return f'Bạn chỉ mở {taps}/{total} lần tin này báo lên điện thoại.'
        return f'You opened only {taps} of {total} of these on your phone.'
    return ''


def learn(now: float | None = None, seen: Callable[[dict], bool] | None = None) -> list[dict]:
    """Kinds the owner keeps ignoring, as [{"key", "label", "reason"}].

    Only pushes newer than the last decision on a kind are weighed, so after an undone mute the
    kind must earn a new streak. Urgent pushes are left out.
    """
    moment = _when(now)
    state = _snapshot()
    decided_at = state['learned']
    history: dict = {}
    for push in state['sent']:
        key = push.get('key') or ''
        if not key or key in NO_LEARN or push.get('level') == 'urgent':
            continue
        if _ts(push) <= float(decided_at.get(key) or 0):
            continue
        result = _outcome(push, moment, seen)
        if result in _DECISIVE:
            history.setdefault(key, []).append((result, push.get('label') or ''))

    vi = _speaks_vi()
    candidates = []
    for key, rows in history.items():
        reason = _mute_reason([result for result, _ in rows], vi)
        if reason:
            candidates.append({'key': key, 'label': rows[-1][1], 'reason': reason})
    return candidates


def mark_learned(key: str, now: float | None = None) -> None:
    moment = _when(now)
    with _editing() as state:
        state['learned'][str(key)] = moment


def stats(days: int = 7, now: float | None = None, settings: dict | None = None) -> dict:
    """Numbers for the bell filter over the last `days`: pushes, taps and the least opened kinds."""
    moment = _when(now)
    state = _snapshot()
    pushed_today = _today(state, moment)
    cutoff = moment - days * _DAY_S
    window = [p for p in state['sent'] if _ts(p) >= cutoff and p.get('key') != 'test']
    taps = len([p for p in window if p.get('ev') == 'open'])

    per_kind: dict = {}
    for push in window:
        key = push.get('key') or ''
        tally = per_kind.get(key)
        if tally is None:
            tally = per_kind[key] = {
                'key': key,
                'label': push.get('label') or key,
                'sent': 0,
                'opened': 0,
            }
        tally['sent'] += 1
        if push.get('ev') == 'open':
            tally['opened'] += 1
        tally['label'] = push.get('label') or tally['label']

    eligible = [t for t in per_kind.values() if t['sent'] >= 3 and t['key'] != DIGEST_KEY]
    eligible.sort(key=lambda t: (t['opened'] / t['sent'], -t['sent']))

    return {
        'days': days,
        'sent': len(window),
        'opened': taps,
        'open_rate': round(taps / len(window), 2) if window else 0.0,
        'today': pushed_today,
        'budget': budget(settings),
        'digest': digest_on(settings),
        'digest_times': list(DIGEST_TIMES),
        'least_opened': eligible[:3],
    }


# D: digest -----------------------------------------------------------------------------------------


def _fresh(queue: list, now: float) -> list:
    return [item for item in queue if now - _ts(item) < DIGEST_KEEP_S]


def queue_digest(item_id: str, group: str, title: str, now: float | None = None) -> None:
    moment = _when(now)
    with _editing() as state:
        pending = _fresh(state['digest']['queue'], moment)
        known = {item.get('id') for item in pending}
        if item_id not in known:
            pending.append(
                {
                    'id': str(item_id or ''),
                    'group': str(group or 'other'),
                    'title': _clip(title, 90),
                    'ts': moment,
                }
            )
        state['digest']['queue'] = pending[-DIGEST_MAX:]


def digest_due(now: float | None = None) -> str:
    """The digest slot ("YYYY-MM-DD HH:MM") that is due and unsent, or an empty string."""
    local = _owner_time(_when(now))
    clock = local.strftime('%H:%M')
    reached = [slot_time for slot_time in DIGEST_TIMES if slot_time <= clock]
    if not reached:
        return ''
    slot = local.strftime('%Y-%m-%d') + ' ' + reached[-1]
    already_sent = _snapshot()['digest'].get('last_slot') == slot
    return '' if already_sent else slot


def take_digest(slot: str, now: float | None = None) -> list[dict]:
    """Mark `slot` as sent and return the queued items younger than a day."""
    moment = _when(now)
    with _editing() as state:
        waiting = _fresh(state['digest']['queue'], moment)
        state['digest'] = {'queue': [], 'last_slot': slot}
    return waiting


def digest_text(items: list[dict]) -> tuple:
    """Title and body of the digest push: the total, then a count per group, biggest first."""
    import notify_policy

    per_group: dict = {}
    for item in items:
        group = item.get('group') or 'other'
        per_group[group] = per_group.get(group, 0) + 1
    ranked = sorted(per_group.items(), key=lambda pair: -pair[1])
    body = ', '.join(f'{notify_policy.group_name(group)} {n}' for group, n in ranked)
    total = len(items)
    if _speaks_vi():
        return f'{total} tin đáng xem trong chuông', body
    plural = '' if total == 1 else 's'
    return f'{total} notice{plural} worth a look in the bell', body


# E: urgent claims ----------------------------------------------------------------------------------


def act_check(key: str, claimed: bool, why: str = '') -> bool:
    """Log one run's urgent claim and say whether it stands.

    It stands when `why` is one of URGENT_WHY and the job has not claimed urgent on more than
    ACT_SHARE of its last ACT_WINDOW runs (judged only once ACT_MIN runs exist).
    """
    job = _clip(key, 140)
    with _editing() as state:
        jobs = state['act']
        history = list(jobs.get(job) or [])
        history.append(1 if claimed else 0)
        recent = history[-ACT_WINDOW:]
        jobs[job] = recent
        if len(jobs) > _ACT_JOBS_MAX:
            for stale in list(jobs)[:_ACT_JOBS_DROP]:
                jobs.pop(stale, None)
    if not claimed or str(why or '') not in URGENT_WHY:
        return False
    if len(recent) < ACT_MIN:
        return True
    return sum(recent) / len(recent) <= ACT_SHARE


def reset() -> None:
    """Wipe all state (used by tests)."""
    with _LOCK:
        _write_state(_empty_state())
