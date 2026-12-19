"""Mute (and the old read marks) of private partner chats, kept per (brain, partner).

The Teams list had an unread count and a mute switch, while private partner chats on the Partners
page had neither and their list only re-sorted on page load. Each record here holds:

    read_at       when the owner last had that partner's chat open (later messages were unread)
    muted_until   0 means notifications on, a timestamp means off until then, and MUTE_FOREVER
                  means off until switched back on

A partner seen for the first time starts with read_at = now, so an existing history does not turn
"unread" all at once after the upgrade (the rule teams use too). Reports from a muted partner still
reach its chat and the bell, filed as read and without a push (server/main.py `_bo_vao_hom_thu`).

The file is <STATE_DIR>/agent_notify.json: small, and always replaced atomically.

Only the mute still matters. The unread count of a partner's row now comes from its chats' own read
marks (SessionStore.channel_unread), the same marks behind the red dots in its history: the
`read_at` kept here cleared the count the moment any single chat of the partner was opened, while
its other chats kept their dots."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from threading import Lock
from time import time as _now

FILE = 'agent_notify.json'
MUTE_FOREVER = -1.0
CHOICES = ('1h', '4h', '8am', 'forever', 'off')

_FIXED = {'off': 0.0, 'forever': MUTE_FOREVER}
_SPANS = {'1h': dt.timedelta(hours=1), '4h': dt.timedelta(hours=4)}


def mute_until(choice: str, now: dt.datetime | None = None) -> float:
    """The muted_until value of a mute menu choice; ValueError for an unknown one."""
    # `now` is an aware datetime in the owner's time zone. "8am" means the next 08:00 there, which
    # is tomorrow once 08:00 has passed.
    picked = str(choice or '').strip().lower()
    if picked not in CHOICES:
        raise ValueError(f'unknown mute choice: {choice}')
    if picked in _FIXED:
        return _FIXED[picked]
    moment = now if now is not None else dt.datetime.now().astimezone()
    if picked in _SPANS:
        return (moment + _SPANS[picked]).timestamp()
    morning = moment.replace(hour=8, minute=0, second=0, microsecond=0)
    if morning <= moment:
        morning += dt.timedelta(days=1)
    return morning.timestamp()


def is_muted(muted_until: float, now_ts: float | None = None) -> bool:
    """Whether a muted_until value still silences the partner at `now_ts` (default: now)."""
    until = float(muted_until or 0)
    current = _now() if now_ts is None else now_ts
    return until == MUTE_FOREVER or until > current


def _fresh(read_at: float) -> dict:
    return {'read_at': read_at, 'muted_until': 0.0}


def _partner_key(brain: str, slug: str) -> str:
    """The record name of one partner of one brain."""
    return f'{brain}|{slug}'


class AgentNotify:
    """The per-partner store; every read-modify-write holds one lock."""

    key = staticmethod(_partner_key)

    def __init__(self, state_dir: Callable[[], Path], clock: Callable[[], float] = _now):
        self._dir, self._clock = state_dir, clock
        self._lock = Lock()

    def _file(self) -> Path:
        return Path(self._dir(), FILE)

    def _read_all(self) -> dict[str, dict]:
        loaded = None
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(self._file().read_text(encoding='utf-8'))
        return loaded if isinstance(loaded, dict) else {}

    def _write_all(self, data: dict[str, dict]) -> None:
        """Write `data` through a temp file in the same folder, then swap it in."""
        target = self._file()
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, scratch = tempfile.mkstemp(prefix='.agent_notify-', dir=str(target.parent))
        try:
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                json.dump(data, out, ensure_ascii=False)
            os.replace(scratch, target)
        finally:
            # Still there only when the write failed; after os.replace it is already gone.
            with contextlib.suppress(OSError):
                os.unlink(scratch)

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict[str, dict]]:
        """The whole store, read under the lock; the caller writes it back when it changed it."""
        with self._lock:
            yield self._read_all()

    def _update(self, brain: str, slug: str, change: Callable[[dict], None]) -> None:
        """Apply `change` to one partner's record (created empty when missing) and save."""
        with self._held() as data:
            name = _partner_key(brain, slug)
            record = data.get(name) or {}
            change(record)
            data[name] = record
            self._write_all(data)

    def records(self, brain: str, slugs: Iterable[str]) -> dict[str, dict]:
        """{slug: {read_at, muted_until}} for these partners; a new partner starts as read now."""
        stamp = self._clock()
        result: dict[str, dict] = {}
        with self._held() as data:
            added = False
            for slug in slugs:
                name = _partner_key(brain, slug)
                record = data.get(name)
                if not isinstance(record, dict):
                    record = data[name] = _fresh(stamp)
                    added = True
                result[slug] = {
                    field: float(record.get(field) or 0) for field in ('read_at', 'muted_until')
                }
            if added:
                self._write_all(data)
        return result

    def mark_read(self, brain: str, slug: str) -> float:
        """Record that the partner's chat was read now; returns that time."""
        stamp = self._clock()

        def opened(record: dict) -> None:
            record['read_at'] = stamp
            record.setdefault('muted_until', 0.0)

        self._update(brain, slug, opened)
        return stamp

    def set_mute(self, brain: str, slug: str, until: float) -> float:
        """Store a mute deadline (see mute_until) and return it as a float."""
        deadline = float(until)

        def silenced(record: dict) -> None:
            if not record:
                record['read_at'] = self._clock()
            record['muted_until'] = deadline

        self._update(brain, slug, silenced)
        return deadline

    def muted(self, brain: str, slug: str) -> bool:
        record = self._read_all().get(_partner_key(brain, slug)) or {}
        return is_muted(record.get('muted_until') or 0, self._clock())
