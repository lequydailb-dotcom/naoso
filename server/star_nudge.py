"""When and how Naota invites the owner to star the project on GitHub.

The invitation should show up rarely and at a good moment, worded for people who have never
heard of GitHub. Three decisions live here:

- The FIRST heart on an answer is the easiest moment to ask: a heart is the clearest "I like
  this", so the `heart` reason skips the usage threshold.
- Other moments (a background job just finished, the first open after an update) only invite
  people who REALLY use Naota: installed 7+ days ago, active on 3+ different days, ~20 chats.
- The star count is never hard-coded. The real number is read from GitHub once a day and the next
  milestone is a rounded step above it; with no number, none is shown.

The state (starred, later, never ask again) lives in the server's settings.json rather than the
browser, so an owner using both a computer and a phone is not asked twice.

Nothing here knows FastAPI: every function takes `now` and its inputs, so tests call them directly.
The HTTP routes are in routes/star_nudge.py.
"""

import json
import time
import urllib.request
from pathlib import Path

REPO = 'vuongtex/naota'
REPO_URL = f'https://github.com/{REPO}'
API_URL = f'https://api.github.com/repos/{REPO}'

NGAY = 24 * 3600  # one day in seconds (name kept: callers and tests import it)
_HOUR = 3600

MIN_AGE_S = 7 * NGAY  # first chat at least a week ago
MIN_ACTIVE_DAYS = 3
MIN_TURNS = 20
LATER_DELAY_S = 7 * NGAY  # "Later" asks again after a week
CLOSE_DELAY_S = 3 * NGAY  # closing with X asks again after three days
TOI_DA_HOAN = 6  # after this many "Later"/X, never ask again (name kept for tests)
QUIET_GAP_S = 20 * _HOUR  # once shown, stay quiet for about a day unless opened by hand

STARS_TTL_S = NGAY
STARS_RETRY_S = _HOUR  # GitHub failed: retry after an hour, not on every card open

TURN_MILESTONES = (50, 100, 200, 500, 1000, 2000, 5000)
DAY_MILESTONES = (30, 100, 365, 730, 1095)

LY_DO = ('heart', 'work', 'load', 'manual')  # reasons the dashboard may give
HANH_DONG = ('opened', 'later', 'dismiss', 'never', 'done')  # buttons on the card

_SETTLED = ('done', 'never')
_USAGE_TTL_S = 600


def moc_tiep(n: int) -> int:
    """The next round milestone strictly above `n`. The step grows with the count so the goal
    always feels reachable: 286 -> 300, 1240 -> 1500, 7300 -> 8000, 23000 -> 25000."""
    count = max(0, int(n))
    if count < 1000:
        step = 100
    elif count < 5000:
        step = 500
    elif count < 20000:
        step = 1000
    else:
        step = 5000
    return step * (count // step + 1)


def trang_thai(cfg_block) -> dict:
    """The `star_nudge` settings block with every field present and typed. A hand-edited or old
    file with missing or odd fields reads as neutral values instead of breaking."""
    block = cfg_block if isinstance(cfg_block, dict) else {}

    def number(field: str) -> float:
        try:
            return float(block.get(field) or 0)
        except (TypeError, ValueError):
            return 0.0

    state = block.get('state')
    return {
        'state': state if state in _SETTLED else '',
        'later_until': number('later_until'),
        'later_count': int(number('later_count')),
        'shown_at': number('shown_at'),
        'opened_at': number('opened_at'),
        'seen_version': str(block.get('seen_version') or ''),
        'turns_seen': int(number('turns_seen')),
        'days_seen': int(number('days_seen')),
    }


def du_lau(dung: dict, now: float) -> bool:
    """True when the owner really uses Naota. `dung` is {'turns', 'first_ts', 'days'}."""
    try:
        first = float(dung.get('first_ts') or 0)
        if first <= 0 or now - first < MIN_AGE_S:
            return False
        if int(dung.get('days') or 0) < MIN_ACTIVE_DAYS:
            return False
        return int(dung.get('turns') or 0) >= MIN_TURNS
    except (TypeError, ValueError):
        return False


def _highest_reached(value, milestones) -> int:
    """The largest milestone `value` has reached, or 0."""
    reached = 0
    for mark in milestones:
        if value >= mark:
            reached = mark
    return reached


def _quiet_now(state: dict, now: float) -> bool:
    """True while the owner must not be bothered."""
    if state['state'] in _SETTLED or state['later_until'] > now:
        return True
    return now - state['shown_at'] < QUIET_GAP_S


def _on_load(state: dict, usage: dict, version: str, now: float):
    """Opening the app: celebrate a new milestone, or a fresh update for a real user.

    A milestone already proves real use (50 chats, 30 days), so it skips the usage threshold."""
    turns = int(usage.get('turns') or 0)
    turn_mark = _highest_reached(turns, TURN_MILESTONES)
    if turn_mark > state['turns_seen']:
        return ('milestone', turn_mark)
    first = float(usage.get('first_ts') or 0)
    day_mark = _highest_reached(int((now - first) // NGAY), DAY_MILESTONES) if first > 0 else 0
    if day_mark > state['days_seen'] and turns >= MIN_TURNS:
        return ('anniversary', day_mark)
    updated = state['seen_version'] and state['seen_version'] != version
    if updated and du_lau(usage, now):
        return ('update', 0)
    return None


def chon_khoanh_khac(st: dict, ly_do: str, dung: dict, phien_ban: str, now: float):
    """Decide whether to invite now and with which greeting: (kind, n) or None.

    kind is heart | work | milestone (n = chats) | anniversary (n = days) | update | manual.
    `manual` (opened by hand from the Updates page or the star button) is always granted."""
    if ly_do == 'manual':
        return ('manual', 0)
    if _quiet_now(st, now):
        return None
    if ly_do == 'heart':
        return ('heart', 0)
    if ly_do == 'work':
        return ('work', 0) if du_lau(dung, now) else None
    if ly_do == 'load':
        return _on_load(st, dung, phien_ban, now)
    return None


def danh_dau_da_hien(st: dict, kind: str, n: int, phien_ban: str, now: float) -> dict:
    """Record the invitation just handed to the dashboard: when it showed, and which milestone
    was celebrated so it is not celebrated again. Returns a copy."""
    updated = {**st, 'seen_version': phien_ban}
    if kind != 'manual':
        updated['shown_at'] = now
    if kind == 'milestone':
        updated['turns_seen'] = max(st['turns_seen'], n)
    elif kind == 'anniversary':
        updated['days_seen'] = max(st['days_seen'], n)
    return updated


def ap_hanh_dong(st: dict, hanh_dong: str, now: float) -> dict:
    """The state after one button press. Returns a copy; `st` is untouched."""
    updated = dict(st)
    if hanh_dong == 'opened':
        updated['opened_at'] = now
    elif hanh_dong in ('later', 'dismiss'):
        delay = LATER_DELAY_S if hanh_dong == 'later' else CLOSE_DELAY_S
        updated['later_until'] = now + delay
        updated['later_count'] = st['later_count'] + 1
        if updated['later_count'] >= TOI_DA_HOAN:
            updated['state'] = 'never'
    elif hanh_dong in _SETTLED:
        updated['state'] = hanh_dong
    return updated


# ---- star count on GitHub ----


def _fetch_star_count(timeout: float = 5.0) -> int:
    """Ask GitHub's public API (no sign-in; 60 calls an hour per IP, plenty for once a day).
    urllib honours the machine's HTTPS_PROXY on its own."""
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'naota'}
    request = urllib.request.Request(API_URL, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
        payload = json.loads(response.read().decode('utf-8'))
    count = payload.get('stargazers_count')
    if isinstance(count, int) and count >= 0:
        return count
    raise ValueError('stargazers_count không hợp lệ')


def _read_cache(cache_path) -> dict:
    try:
        return json.loads(Path(cache_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def so_sao(cache_path: Path, now: float, hoi=_fetch_star_count):
    """The current star count, or None. The answer is cached in a file so a restart does not ask
    GitHub again; failures are cached for an hour so a dead network does not stall every card."""
    cached = _read_cache(cache_path)
    fetched_at = cached.get('at') if isinstance(cached.get('at'), (int, float)) else 0
    count = cached.get('n') if isinstance(cached.get('n'), int) else None
    ttl = STARS_RETRY_S if count is None else STARS_TTL_S
    if fetched_at and 0 <= now - fetched_at < ttl:
        return count
    try:
        count = hoi()
    except Exception:  # noqa: BLE001 - offline, blocked, odd JSON: all mean "no number"
        count = None
    try:
        Path(cache_path).write_text(json.dumps({'n': count, 'at': now}), encoding='utf-8')
    except OSError:
        pass
    return count


def goi_sao(n):
    """The number part of the card, {stars, milestone, remaining}, or None without a number."""
    if not isinstance(n, int):
        return None
    target = moc_tiep(n)
    return {'stars': n, 'milestone': target, 'remaining': target - n}


# Cache of dem_dung's answer (tests reset it directly).
_DUNG_CACHE = {'at': 0.0, 'v': None}

_USAGE_SQL = (
    'SELECT COUNT(*) AS n, MIN(m.ts) AS t0, COUNT(DISTINCT CAST(m.ts / 86400 AS INTEGER)) AS d '
    'FROM messages m JOIN sessions s ON s.id = m.session_id '
    "WHERE m.role = 'user' AND s.channel IN ('web', 'dashboard')"
)


def dem_dung(read, now: float = None) -> dict:
    """Measure usage from the conversation store: owner turns typed in the dashboard, the first
    one, and how many distinct days had any. Dashboard only, because that is where the card shows
    and automatic messages from background jobs are not "the owner used it". Cached ten minutes
    since the messages table can be large."""
    moment = time.time() if now is None else now
    if _DUNG_CACHE['v'] is not None and moment - _DUNG_CACHE['at'] < _USAGE_TTL_S:
        return _DUNG_CACHE['v']
    usage = {'turns': 0, 'first_ts': 0.0, 'days': 0}
    try:
        rows = read(_USAGE_SQL)
        if rows:
            top = rows[0]
            usage = {
                'turns': int(top['n'] or 0),
                'first_ts': float(top['t0'] or 0),
                'days': int(top['d'] or 0),
            }
    except Exception:  # noqa: BLE001 - a broken store counts as "not long enough": no invite
        pass
    _DUNG_CACHE.update(at=moment, v=usage)
    return usage
