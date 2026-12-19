"""Optional keep-alive for a Claude Code chat's prompt cache over a short pause (off unless enabled).

The idea comes from OpenMausBot, which took it from Cache Tax (MIT, Karan Bansal,
github.com/karanb192/claude-code-mods). On a Pro or Max plan the prompt cache of Claude Code expires
after an hour. Come back after 70 minutes and the next message has to write the whole prefix again
(system prompt, tools, all earlier turns), tens of thousands of tokens of the plan on a long chat.
A tiny request sent shortly before the hour runs out reads that prefix instead, which buys another
hour for the price of a few output tokens.

A ping (see claude_sdk_engine.ClaudeSDK.warm_ping) reuses the chat's own engine and resumes its
Claude session with `fork_session` and `--no-session-persistence`, so the conversation is never
written to. All tool calls are refused and the prompt asks for a single word.

Limits that keep this from becoming background use of the plan:
  - It runs only after the person turns on `cache_keepwarm.enabled`, and only for chats on the
    Claude Code subscription engine. With an API key the cache lasts five minutes, so pings would
    cost more than they save.
  - A chat is pinged only during WINDOW_MIN minutes after its last real message, no more often
    than PING_AFTER_S, and never in the middle of a turn.
  - A cold ping (it wrote the prefix rather than reading it) closes that chat's window: the cache
    was already lost and further pings would only spend tokens.
  - A usage-limit reply pauses every window until someone sends a real message again.
Nothing is persisted. After a restart the next message misses the cache anyway.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

PING_AFTER_S = 50 * 60
DEFAULT_WINDOW_MIN = 120
MAX_WINDOW_MIN = 8 * 60
MAX_WRITE_RATIO = 0.1
MIN_PREFIX_TOKENS = 20_000

# What each log entry copies from a ping result, in this order.
_LOGGED_RESULT_FIELDS = ('ok', 'cache_read', 'cache_write', 'reason', 'limit')
_LOG_KEEP = 50


def ping_was_warm(cache_read: int, cache_write: int) -> bool:
    """True when the ping read the cached prefix and only wrote its own handful of tokens."""
    if not cache_read > 0:
        return False
    return cache_write < MAX_WRITE_RATIO * cache_read


@dataclass
class _Window:
    """Keep-warm bookkeeping for one chat, opened by its latest real turn."""

    key: str
    engine: Any
    last_real_at: float
    last_ping_at: float = 0.0
    prefix_tokens: int = 0
    pings: int = 0
    # Why pinging this chat ended ('' while it is still live).
    stopped: str = ''
    last_warm_at: float = 0.0


@dataclass
class KeepWarm:
    enabled: Callable[[], bool] = lambda: False
    window_min: Callable[[], int] = lambda: DEFAULT_WINDOW_MIN
    busy: Callable[[str], bool] = lambda key: False
    now: Callable[[], float] = time.time
    windows: Dict[str, _Window] = field(default_factory=dict)
    limited_until_real: bool = False
    log: list = field(default_factory=list)

    def note_turn(self, key: str, engine: Any, prefix_tokens: int = 0) -> None:
        """A real turn finished on the subscription engine, so the chat gets a fresh window."""
        if not key or engine is None:
            return
        self.limited_until_real = False
        self.windows[key] = _Window(
            key=key,
            engine=engine,
            last_real_at=self.now(),
            prefix_tokens=int(prefix_tokens or 0),
        )

    def forget(self, key: str) -> None:
        self.windows.pop(key, None)

    def _window_seconds(self) -> int:
        minutes = int(self.window_min() or DEFAULT_WINDOW_MIN)
        return max(1, min(minutes, MAX_WINDOW_MIN)) * 60

    def due(self) -> list:
        """The windows that ought to be pinged right now. Expired windows are dropped on the way."""
        switched_on = self.enabled()
        if not switched_on or self.limited_until_real:
            return []
        moment = self.now()
        lifetime = self._window_seconds()
        ready = []
        for window in list(self.windows.values()):
            if window.stopped:
                continue
            if moment - window.last_real_at > lifetime:
                self.windows.pop(window.key, None)
                continue
            # A known prefix that is small is cheap to rebuild, so it is not worth a ping.
            if window.prefix_tokens and window.prefix_tokens < MIN_PREFIX_TOKENS:
                continue
            quiet_for = moment - max(window.last_real_at, window.last_ping_at)
            if quiet_for < PING_AFTER_S or self.busy(window.key):
                continue
            ready.append(window)
        return ready

    def _record(self, window: _Window, result: dict) -> None:
        entry = {'key': window.key, 'at': window.last_ping_at}
        for name in _LOGGED_RESULT_FIELDS:
            entry[name] = result.get(name)
        self.log.append(entry)
        self.log = self.log[-_LOG_KEEP:]

    def _judge(self, window: _Window, result: dict) -> None:
        """Close the window after a failed or cold ping, or note when it was last warm."""
        if not result.get('ok'):
            if result.get('limit'):
                self.limited_until_real = True
            window.stopped = str(result.get('reason') or 'ping failed')[:200]
            return
        read = int(result.get('cache_read') or 0)
        written = int(result.get('cache_write') or 0)
        if ping_was_warm(read, written):
            window.last_warm_at = window.last_ping_at
        else:
            window.stopped = 'cold'

    async def tick(self) -> int:
        """Send one ping to each due window and return how many went out. It does not raise."""
        count = 0
        for window in self.due():
            try:
                result = await window.engine.warm_ping()
            except Exception as exc:  # noqa: BLE001
                result = {'ok': False, 'reason': f'{type(exc).__name__}: {exc}'}
            window.last_ping_at = self.now()
            window.pings += 1
            count += 1
            self._record(window, result)
            self._judge(window, result)
        return count

    def last_warm(self, key: str) -> float:
        """The last moment this chat's cache was known to be warm, or 0.0 without a window.

        That is its last real turn or a later ping that read the prefix. No window means keep-warm is
        off, the server restarted, or the chat runs on another engine. The cold-cache rule
        (compaction.cold_cache_rotates) checks this so a chat kept warm here is never rotated.
        """
        window: Optional[_Window] = self.windows.get(key)
        if window is None:
            return 0.0
        return max(window.last_real_at, window.last_warm_at)

    def status(self) -> dict:
        return {
            'enabled': bool(self.enabled()),
            'windows': len(self.windows),
            'limited': self.limited_until_real,
            'recent': self.log[-10:],
        }
