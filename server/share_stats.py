"""share_stats.py - how often each public share link (/s/<token>) is viewed.

The owner asked: "làm cho anh bộ đếm thống kê view của các link". What is counted, and the reason
behind each rule:

1. A VISIT counts once, not every request. Reloading the page, or an .html app pulling its data,
   is still one view: the same visitor within VISIT_WINDOW seconds is not counted again. Assets,
   neighbouring files and /raw are never counted.
2. BOTS are left out. Link previews (Facebook, Telegram, Zalo, Slack, Discord...) load the page
   as soon as a link is pasted in a chat, which would make every link look read. Browser
   prefetches are skipped for the same reason.
3. The OWNER is left out: a request with a valid dashboard session is the owner checking a link.
4. No IP address is kept. A visitor is a salted hash of address and browser, good only for telling
   "the same person again" from "someone new". The salt is random per install, so the hash means
   nothing anywhere else.

Kept away from share_links.json on purpose: that file is read on every public request and
rewritten whole, so a counter inside it would rewrite it on each view. Here the counts sit in
memory and go to disk at most once every FLUSH_DELAY seconds (and at exit); a crash costs a few
seconds of counts, never a link."""

from atexit import register as at_exit
from contextlib import suppress
from functools import wraps
from hashlib import sha256
from json import dumps, loads
from os import replace as replace_file
from re import IGNORECASE
from re import compile as compile_pattern
from secrets import token_hex
from threading import RLock, Timer
from time import localtime, strftime
from time import time as current_time

import config

STORE = config.STATE_DIR / 'share_stats.json'
# The same visitor again within 30 minutes is the same visit.
VISIT_WINDOW = 30 * 60
# Days of per-day counts kept for the chart.
KEEP_DAYS = 60
# Visitor hashes remembered per link, oldest dropped first; past it the unique count is approximate.
MAX_SEEN = 500
FLUSH_DELAY = 3.0
CHART_DAYS = 14
_DAY_S = 86400

_guard = RLock()
# {"salt": str, "links": {token: {...}}}, loaded on first use.
_data = None


class _Pending:
    """Unsaved changes and the timer that will save them."""

    unsaved = False
    timer: Timer | None = None


_pending = _Pending()

_BOT_WORDS = (
    r'bot\b',
    'bot/',
    'crawl',
    'spider',
    'slurp',
    'preview',
    'facebookexternalhit',
    'facebot',
    'whatsapp',
    'embedly',
    'vkshare',
    'pinterest',
    'headless',
    'lighthouse',
    'pagespeed',
    'curl/',
    'wget',
    'python-',
    'httpx',
    'go-http',
    'okhttp',
    'java/',
    'libwww',
    'scrapy',
    'uptime',
    'monitor',
)
_BOT_RE = compile_pattern('|'.join(_BOT_WORDS), IGNORECASE)


def is_bot(user_agent: str) -> bool:
    agent = str(user_agent or '').strip()
    return not agent or _BOT_RE.search(agent) is not None


def _read_store() -> dict:
    stored = None
    with suppress(Exception):
        stored = loads(STORE.read_text(encoding='utf-8'))
    return stored if isinstance(stored, dict) else {}


def _load() -> dict:
    global _data
    if _data is None:
        state = _read_store()
        if not isinstance(state.get('links'), dict):
            state['links'] = {}
        state['salt'] = state.get('salt') or token_hex(16)
        _data = state
    return _data


def _flush() -> None:
    """Write the counts if anything changed; on a disk error they stay marked unsaved."""
    payload = None
    with _guard:
        _pending.timer = None
        if _data is not None and _pending.unsaved:
            payload = dumps(_data, ensure_ascii=False, separators=(',', ':'))
            _pending.unsaved = False
    if payload is not None:
        _write(payload)


def _write(payload: str) -> None:
    staging = STORE.with_suffix('.json.tmp')
    try:
        STORE.parent.mkdir(exist_ok=True, parents=True)
        staging.write_text(payload, encoding='utf-8')
        replace_file(staging, STORE)
    except OSError:
        with _guard:
            _pending.unsaved = True


def _mark_dirty() -> None:
    _pending.unsaved = True
    if _pending.timer is not None:
        return
    saver = Timer(FLUSH_DELAY, _flush)
    saver.daemon = True
    _pending.timer = saver
    saver.start()


at_exit(_flush)


def _locked(function):
    """Run `function` holding the module lock."""

    @wraps(function)
    def holding(*args, **kwargs):
        with _guard:
            return function(*args, **kwargs)

    return holding


def _day(ts: float) -> str:
    return strftime('%Y-%m-%d', localtime(ts))


def visitor_key(ip: str, user_agent: str) -> str:
    """A salted hash standing for the reader; the raw values are never kept."""
    salt = _locked(_load)()['salt']
    material = '|'.join((salt, str(ip or ''), str(user_agent or '')))
    return sha256(material.encode()).hexdigest()[:16]


def _new_link(first_seen: float) -> dict:
    return dict(views=0, visitors=0, first=first_seen, last=0, days={}, seen={})


def _bump(counts: dict, key: str) -> None:
    counts[key] = int(counts.get(key) or 0) + 1


def _trim(stats: dict, seen: dict, when: float) -> None:
    """Drop per-day counts older than KEEP_DAYS and the oldest visitors past MAX_SEEN."""
    days = stats['days']
    oldest_kept = _day(when - KEEP_DAYS * _DAY_S)
    for expired in [day for day in days if day < oldest_kept]:
        days.pop(expired, None)
    surplus = len(seen) - MAX_SEEN
    if surplus > 0:
        for stale in sorted(seen, key=seen.get)[:surplus]:
            seen.pop(stale, None)


@_locked
def record_view(token: str, visitor: str, now: float = None) -> bool:
    """Count a view of `token` by `visitor` (a visitor_key); False when it is the same visit."""
    link = str(token or '').strip()
    when = current_time() if now is None else now
    return _count(_link_stats(link, when), visitor, when) if link else False


def _count(stats: dict, visitor: str, when: float) -> bool:
    seen = stats.setdefault('seen', {})
    previous = seen.get(visitor)
    seen[visitor] = when
    counted = previous is None or when - previous >= VISIT_WINDOW
    if counted:
        if previous is None:
            _bump(stats, 'visitors')
        _bump(stats, 'views')
        stats['last'] = when
        _bump(stats.setdefault('days', {}), _day(when))
        _trim(stats, seen, when)
    _mark_dirty()
    return counted


def _link_stats(link: str, when: float) -> dict:
    """The counts of one link, created on its first view."""
    links = _load()['links']
    if not isinstance(links.get(link), dict):
        links[link] = _new_link(when)
    return links[link]


def summary(token: str, now: float = None) -> dict:
    """What the Share links page shows for a link; `days` holds CHART_DAYS counts, oldest first,
    the last one being today."""
    when = current_time() if now is None else now
    with _guard:
        found = _load()['links'].get(str(token or ''))
        stats = found if isinstance(found, dict) else {}
        per_day = dict(stats.get('days') or {})
    chart = [
        int(per_day.get(_day(when - back * _DAY_S)) or 0) for back in reversed(range(CHART_DAYS))
    ]
    return dict(
        views=int(stats.get('views') or 0),
        visitors=int(stats.get('visitors') or 0),
        last=stats.get('last') or 0,
        week=sum(chart[-7:]),
        days=chart,
    )


@_locked
def forget(token: str) -> None:
    """Remove the counts of a link that was revoked."""
    if _load()['links'].pop(str(token or ''), None) is not None:
        _mark_dirty()
