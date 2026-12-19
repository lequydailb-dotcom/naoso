"""Hold a Claude Code chat turn open for as long as its background work keeps running.

This sits in its own module deliberately. ``claude_sdk_engine.py`` must stay byte-identical to the source the
native trial path was qualified against (tests/python/test_plan_limits.py and test_improvement_view_reservations.py
check it), so the wait is plugged into the owner's chat lane instead: ``claude_warm.py``, which every dashboard turn
uses while the warm pool has room. The plain lane in ``claude_sdk_engine.py`` (background lanes, or a machine with
the warm pool switched off) still stops at the first ResultMessage until it is qualified again.
"""

from __future__ import annotations

import localefmt

# Without this, a turn that launched background work (a background shell, a sub-agent) would finish at its first
# ResultMessage: Naota disconnects, Claude Code exits together with its tasks, and the follow-up that should read
# their results never happens. Windows cannot adopt leftover processes (tien_trinh_nen) to soften the blow. So the
# turn stays connected while Claude Code reports running tasks, then reads the follow-up turn Claude Code opens on
# its own, nudging it once if it stays silent.

# NAOTA_CLAUDE_BG_WAIT in seconds; 0 switches the wait off (the old behaviour)
BG_WAIT_DEFAULT = '1800'
# once the tasks are done and Claude Code has been quiet this long, Naota asks it to continue
BG_NUDGE_S = 20.0
# a follow-up may start new background work again; a turn waits at most this many times
BG_MAX_ROUNDS = 5
BG_NUDGE = (
    '[Naota] Các việc chạy nền của lượt này đã xong. Đọc kết quả của chúng, làm nốt phần việc đang dở rồi báo '
    'kết quả cho người dùng. Đừng bật thêm việc nền mới nếu không thật cần.'
)


class BackgroundWait:
    """Bookkeeping for keeping a turn open during background tasks (see BG_WAIT_DEFAULT); it does no I/O itself.
    The read loop asks ``due`` for its next timeout, passes each message to ``observe`` and each event to ``merge``,
    and calls ``keep_going`` on a ResultMessage. Running tasks come from ``_CompletionWatch.tasks``: the ids Claude
    Code reported as started and not yet finished."""

    def __init__(self, cap, nudge_after=None, max_rounds=None):
        self._limit_s = cap
        self._nudge_delay = BG_NUDGE_S if nudge_after is None else nudge_after
        self._round_cap = BG_MAX_ROUNDS if max_rounds is None else max_rounds
        self._stop_at = None
        self._waits = 0
        # text of the answer before the current wait, and of the latest final event
        self._earlier = ''
        self._latest_final = ''
        self._reset_round(waiting=False)

    def _reset_round(self, waiting: bool) -> None:
        self._holding = waiting
        self._follow_up_seen = False
        self._nudge_sent = False
        self._quiet_from = None

    def _may_wait(self, msg, completion) -> bool:
        if not self._limit_s or getattr(msg, 'is_error', False):
            return False
        return bool(completion.tasks) and self._waits < self._round_cap

    def keep_going(self, msg, completion, now) -> bool:
        """Called on a ResultMessage. True while background tasks still run, so the loop reads the next turn."""
        if not self._may_wait(msg, completion):
            self._holding = False
            return False
        if self._stop_at is None:
            self._stop_at = now + self._limit_s
        self._waits += 1
        # the first answer's end_turn timer must not cut this wait short
        completion.deadline = None
        self._earlier = self._latest_final
        self._reset_round(waiting=True)
        return True

    def due(self, completion, now):
        """While waiting, (seconds, reason) for the loop's longest wait, else None. The reason is "bg" for the
        overall cap or "bg_nudge" when the tasks are done and Claude Code has stayed silent, so it is time to nudge."""
        if not self._holding:
            return None
        remaining = max(0.0, self._stop_at - now)
        if completion.tasks or self._follow_up_seen or self._nudge_sent:
            self._quiet_from = None
            return remaining, 'bg'
        if self._quiet_from is None:
            self._quiet_from = now
        until_nudge = max(0.0, self._quiet_from + self._nudge_delay - now)
        if until_nudge < remaining:
            return until_nudge, 'bg_nudge'
        return remaining, 'bg'

    def observe(self, msg) -> bool:
        """True for the first message of the follow-up turn (the loop then adds a paragraph break to the stream)."""
        if not self._holding or self._follow_up_seen:
            return False
        from claude_agent_sdk import AssistantMessage, StreamEvent

        if isinstance(msg, StreamEvent):
            is_ping = (msg.event or {}).get('type') == 'ping'
            counts = not is_ping and not msg.parent_tool_use_id
        else:
            counts = isinstance(msg, AssistantMessage) and not msg.parent_tool_use_id
        if not counts:
            return False
        self._follow_up_seen = True
        return True

    def nudge(self) -> None:
        self._nudge_sent = True

    def merge(self, ev: dict) -> dict:
        """Prefix the follow-up's final with the first answer, because the chat saves the LAST final as the answer."""
        if ev.get('type') != 'final':
            return ev
        content = str(ev.get('content') or '')
        if self._earlier:
            if not content:
                ev = dict(ev, content=self._earlier)
            elif content != self._earlier:
                ev = dict(ev, content=f'{self._earlier}\n\n{content}')
        self._latest_final = str(ev.get('content') or '')
        return ev

    def gave_up_text(self) -> str:
        minutes = int((self._limit_s or 0) // 60)
        # The process stays alive for its tasks (claude_warm._linger) and on POSIX Naota adopts them when the turn
        # ends (tien_trinh_nen), so the line after this one says what is being watched and that a report follows.
        import tien_trinh_nen

        if not tien_trinh_nen.POSIX:
            return localefmt.chu(
                f'\n\n_(Naota đã chờ việc chạy nền {minutes} phút mà chưa xong nên ngừng chờ. Nhắn "làm tiếp" khi '
                f'muốn xem kết quả; NAOTA_CLAUDE_BG_WAIT đổi thời gian chờ.)_',
                f'\n\n_(Naota waited {minutes} minutes for the background work and it is still not done, so it '
                f'stopped waiting. Send "carry on" when you want the result; NAOTA_CLAUDE_BG_WAIT changes the wait.)_',
            )
        return localefmt.chu(
            f'\n\n_(Naota đã chờ việc chạy nền {minutes} phút. Việc vẫn đang chạy tiếp, nên lượt này ngừng chờ để '
            f'khung chat không bị giữ. NAOTA_CLAUDE_BG_WAIT đổi thời gian chờ.)_',
            f'\n\n_(Naota waited {minutes} minutes for the background work. It is still running, so this turn stops '
            f'waiting and frees the chat. NAOTA_CLAUDE_BG_WAIT changes the wait.)_',
        )


def bg_wait_cap():
    """How many seconds a turn may stay open for background work; None when the wait is off."""
    from claude_sdk_engine import tran_watchdog

    return tran_watchdog('NAOTA_CLAUDE_BG_WAIT', BG_WAIT_DEFAULT)
