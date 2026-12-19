"""limit_resume.py - rerun a chat turn by itself once a subscription plan's quota reopens.

The situation it solves: Claude Code, Codex, Grok Build or Antigravity answers "out of turns,
resets at 13:01". Before this module Naota only translated that sentence and stopped; the owner
had to remember the time, come back and press "Gửi lại" themselves. On a VPS or a phone that
mostly gets forgotten, and the question sits there unanswered.

How: whenever a turn hits a limit and the provider STATES the reset time, an entry is recorded
here together with a closure that reruns exactly that turn. A task sleeps until the reset (plus
a few seconds for clock drift) and then calls the closure. The rerun is an ordinary server-side
chat job (through `chat_runtime`), so it runs even with the tab closed or the phone screen off;
the result is saved in the session store and pushed to every open tab like any other turn.

Three deliberate limits:
  - Only rerun when the reset time is KNOWN. Without it the card offers just "Chạy lại ngay";
    guessing a time and calling the provider every ten minutes burns the next window's quota.
  - At most MAX_ATTEMPTS automatic reruns per question. The reset time a provider gives is
    sometimes wrong (the weekly window has not reopened); without a cap Naota would wait forever
    and the owner would not know why the question still hangs.
  - The registry lives in process memory. A server restart loses waiting entries; that is
    acceptable because the rerun closure belongs to the process, and the out-of-turns message
    is already in the session store, so no history is lost.

The module imports neither FastAPI nor main, only asyncio, so a bare event loop can test it.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

# Extra wait after the reset. Providers round the time to the minute and the two clocks drift;
# calling at second zero earns one more out-of-turns error and wastes an attempt.
GRACE_SECONDS = 45.0
# Beyond this no automatic rerun. Claude's weekly window can reopen four days later; the server
# almost surely restarts in between, so promising a rerun would be an empty promise.
MAX_WAIT_SECONDS = 24 * 3600
# Automatic reruns allowed for ONE question.
MAX_ATTEMPTS = 3
# How long an entry that will not run by itself (auto turned off) survives past its reset.
STALE_AFTER_SECONDS = 24 * 3600

# Closure that reruns the turn; receives the rerun number (1, 2, 3...).
Runner = Callable[[int], Awaitable[Any]]

# Reasons nothing the owner toggles can override.
_HARD_STOPS = frozenset({'no_reset', 'too_far', 'max_attempts', 'partial'})


def _clock(now: Optional[float]) -> float:
    return time.time() if now is None else float(now)


@dataclass
class PendingResume:
    session_id: str
    resume_at: float  # epoch seconds; 0 = the provider did not say
    engine: str
    notice: str  # the Vietnamese sentence already shown to the owner
    runner: Runner
    attempt: int = 0  # which rerun the failed turn was (0 = the original turn)
    auto: bool = True  # whether an automatic rerun is still scheduled
    reason: str = (
        ''  # why it will NOT run itself: no_reset | too_far | max_attempts | off | partial
    )
    scope: str = ''
    created: float = field(default_factory=time.time)
    task: Optional[asyncio.Task] = None

    def payload(self, now: Optional[float] = None) -> dict:
        """What the dashboard receives (the closure stays here)."""
        moment = _clock(now)
        remaining = max(0, int(self.resume_at - moment)) if self.resume_at else 0
        return {
            'session_id': self.session_id,
            'resume_at': self.resume_at,
            'wait_seconds': remaining,
            'engine': self.engine,
            'scope': self.scope,
            'auto': bool(self.auto),
            'reason': self.reason,
            'attempt': self.attempt,
            'max_attempts': MAX_ATTEMPTS,
            'notice': self.notice,
        }

    def _stop(self, reason: str) -> None:
        self.auto = False
        self.reason = reason


class LimitResumeRegistry:
    """Turns waiting to be rerun, at most one entry per session."""

    def __init__(
        self,
        grace: float = GRACE_SECONDS,
        max_wait: float = MAX_WAIT_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        self._items: dict[str, PendingResume] = {}
        self.grace = float(grace)
        self.max_wait = float(max_wait)
        self.max_attempts = int(max_attempts)

    def _blocking_reason(self, entry: PendingResume, moment: float, partial: bool) -> str:
        """The first rule that forbids an automatic rerun, or ""."""
        if partial:
            # Out of quota halfway through an answer: a tool may already have acted, so it never
            # runs by itself; the card only offers "Run again", which takes the route that has
            # quota now.
            return 'partial'
        if not entry.resume_at:
            return 'no_reset'
        if entry.resume_at - moment > self.max_wait:
            return 'too_far'
        if entry.attempt >= self.max_attempts:
            return 'max_attempts'
        return ''

    def schedule(
        self,
        session_id: str,
        resume_at: float,
        runner: Runner,
        *,
        engine: str = '',
        notice: str = '',
        scope: str = '',
        attempt: int = 0,
        auto_default: bool = True,
        now: Optional[float] = None,
        partial: bool = False,
    ) -> PendingResume:
        """Record the waiting entry of a session, replacing any earlier one.

        `auto_default` is the owner's choice (the "tự tiếp tục" box). The rules below can only
        switch it OFF, never back on, and each leaves a `reason` the card can state.
        """
        moment = _clock(now)
        self.cancel(session_id)
        entry = PendingResume(
            session_id=session_id,
            resume_at=float(resume_at or 0),
            engine=engine,
            notice=notice,
            runner=runner,
            attempt=int(attempt or 0),
            scope=scope,
            auto=bool(auto_default),
        )
        blocked = self._blocking_reason(entry, moment, partial)
        if blocked:
            entry._stop(blocked)
        elif not entry.auto:
            entry.reason = 'off'
        self._items[session_id] = entry
        if entry.auto:
            self._arm(entry)
        return entry

    def set_auto(self, session_id: str, enabled: bool) -> Optional[PendingResume]:
        """Switch the automatic rerun of a waiting entry on or off. Off keeps the entry so "Chạy
        lại ngay" still works."""
        entry = self._items.get(session_id)
        if entry is None:
            return None
        if not enabled:
            self._disarm(entry)
            entry._stop('off')
            return entry
        if entry.reason in _HARD_STOPS:
            return entry  # a hard stop cannot be switched on; keep the reason for the card
        if not entry.auto:
            entry.auto = True
            entry.reason = ''
            # If the reset passed while it was off, `_wait_then_run` sleeps only the grace and
            # then runs; nothing is scheduled in the past.
            self._arm(entry)
        return entry

    def cancel(self, session_id: str) -> Optional[PendingResume]:
        """Drop the waiting entry (the owner sent a new message, or the turn was rerun)."""
        entry = self._items.pop(session_id, None)
        if entry is not None:
            self._disarm(entry)
        return entry

    async def run_now(self, session_id: str) -> Optional[PendingResume]:
        """Rerun at once without waiting for the reset. Returns the entry run, None if none."""
        entry = self.cancel(session_id)
        if entry is None:
            return None
        await entry.runner(entry.attempt + 1)
        return entry

    def get(self, session_id: str) -> Optional[PendingResume]:
        return self._items.get(session_id)

    def snapshot(self, now: Optional[float] = None) -> list[dict]:
        """Waiting entries for the `hello` frame, entries long past their time removed."""
        moment = _clock(now)
        listed = []
        for session_id, entry in list(self._items.items()):
            reference = entry.resume_at or entry.created
            if not entry.auto and moment - reference > STALE_AFTER_SECONDS:
                del self._items[session_id]
                continue
            listed.append(entry.payload(moment))
        return listed

    def _arm(self, entry: PendingResume) -> None:
        self._disarm(entry)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No event loop (called from synchronous code or a test): nothing can be scheduled,
            # so say so.
            entry.task = None
            entry._stop('no_loop')
            return
        entry.task = loop.create_task(self._wait_then_run(entry))

    @staticmethod
    def _disarm(entry: PendingResume) -> None:
        pending = entry.task
        entry.task = None
        if pending is not None and not pending.done():
            pending.cancel()

    async def _wait_then_run(self, entry: PendingResume) -> None:
        pause = max(0.0, entry.resume_at - time.time()) + self.grace
        try:
            await asyncio.sleep(pause)
        except asyncio.CancelledError:
            return
        # While sleeping the session may have been given another entry or cancelled.
        if self._items.get(entry.session_id) is not entry:
            return
        del self._items[entry.session_id]
        entry.task = None
        try:
            await entry.runner(entry.attempt + 1)
        except Exception as error:  # noqa: BLE001 - background task, nobody above catches it
            import sys

            print(
                f'[limit_resume] chạy lại {entry.session_id[:12]} lỗi: '
                f'{type(error).__name__}: {error}',
                file=sys.stderr,
            )


REGISTRY = LimitResumeRegistry()
