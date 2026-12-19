"""Messages the owner sends while Naota is still working.

A message typed during a running turn used to be dropped by the dashboard and refused by the
server. Claude Code folds a mid-turn message into the work at its next step; Codex calls that
"steer" (Enter) and also offers "queue" (Tab, runs afterwards). Naota does both with any brain:

- A turn that accepts input along the way reads the waiting messages at its next step (Claude
  Code after each tool call through a PostToolUse hook; the API engines before the next model
  round, appended to the last tool result).
- Whatever the turn never read (a one-shot CLI engine, or a turn already writing its final
  answer) runs as the next turn of the same chat right after it ends, so nothing is lost.

The message itself is stored as a normal user message on arrival; this module only holds it
until a turn reads it. Memory only: a restart loses the waiting notes, but their user messages
are already in the chat history.
"""

from __future__ import annotations

import contextvars
import itertools
import threading
import time
from typing import Callable, Dict, List, Optional

MAX_PENDING = 10
MAX_CHARS = 8000

_TURN_SID: contextvars.ContextVar[str] = contextvars.ContextVar('naota_steer_sid', default='')

# The model reads these in Vietnamese.
_GOAL_LINE = (
    'Đây là lời bổ sung cho mục tiêu đang theo đuổi (khối [MỤC TIÊU:] của lượt này): gộp nó '
    'vào điều kiện mục tiêu, làm tiếp mục tiêu theo hướng đã chỉnh, và khi báo dòng NAOTA_GOAL '
    'thì tính cả phần bổ sung này.\n'
)
_HOW_TO_USE = (
    'Nếu đó là sửa hướng hay bổ sung cho việc đang làm, áp dụng ngay từ bước kế tiếp. Nếu là '
    'một việc mới, độc lập, hãy nhận luôn: làm song song (giao việc nền hoặc sub-agent nếu có) '
    'hoặc làm ngay sau phần đang dở, rồi trả lời cả hai trong câu trả lời cuối. Đừng bỏ qua tin '
    'này.\n'
)
_AFTER_TURN = 'trong lúc lượt trước còn đang chạy; lượt trước đã xong.'


def note_for(texts: List[str], goal: bool = False) -> str:
    """What a running turn reads: the owner's words, fenced off, plus how to treat them.

    `goal`: the turn is a /goal round (2026-11-16), so the message is folded into the goal
    instead of standing on its own."""
    if not texts:
        return ''
    fenced = '\n\n'.join('<<<\n' + text + '\n>>>' for text in texts)
    how_many = 'một tin' if len(texts) == 1 else f'{len(texts)} tin'
    parts = [
        '\n\n[Naota] Người dùng vừa gửi thêm ',
        how_many,
        ' trong lúc bạn đang làm. Đây là lời của chính họ:\n',
        fenced,
        '\n',
        _GOAL_LINE if goal else '',
        _HOW_TO_USE,
    ]
    return ''.join(parts)


def followup_prompt(texts: List[str]) -> str:
    """Prompt of the turn that runs the leftovers once the previous turn has ended."""
    joined = '\n\n'.join(texts)
    count = len(texts)
    if count != 1:
        head = f'[Naota] {count} tin dưới đây người dùng gửi {_AFTER_TURN} '
        return head + 'Giờ làm theo các tin này, theo đúng thứ tự:\n\n' + joined
    head = f'[Naota] Tin dưới đây người dùng gửi {_AFTER_TURN} '
    return head + 'Giờ làm theo tin này:\n\n' + joined


def _safe_call(callback: Optional[Callable], *args) -> None:
    # A listener that fails must never take the read messages away from the turn.
    if callback is None:
        return
    try:
        callback(*args)
    except Exception:
        pass


class SteerInbox:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._guard = threading.Lock()
        self._waiting: Dict[str, List[dict]] = {}
        # sid -> whether the running turn can take input mid-way. Present means a turn is running.
        self._turns: Dict[str, bool] = {}
        self._tag_owner: Dict[str, str] = {}
        self._next_id = itertools.count(1)
        self._now = clock
        self.on_read: Optional[Callable[[str, List[int]], None]] = None
        # Per turn, where a message it read goes into the chat history (chat channels). The web
        # dashboard stores the message on arrival; a channel turn only learns its stored session
        # after it starts.
        self._history_writers: Dict[str, Callable[[List[str]], None]] = {}
        # Per turn, who hears the ids of the held messages it read (the inbox agent panel stream).
        self._id_listeners: Dict[str, Callable[[List[int]], None]] = {}

    # One turn's lifetime.
    def open(self, sid: str, tag: str = '') -> contextvars.Token:
        """A turn of this chat begins; it accepts input mid-way until an engine says otherwise."""
        with self._guard:
            self._turns[sid] = True
            if tag:
                self._tag_owner[tag] = sid
        return _TURN_SID.set(sid)

    def attach_tag(self, sid: str, tag: str) -> None:
        """Record the engine tag of `sid`'s turn once the engine exists (a Team step, 18/11/2026),
        so the Claude Code hook can find the turn. Forgotten when the turn closes."""
        with self._guard:
            if tag and sid in self._turns:
                self._tag_owner[tag] = sid

    def has_tag(self, tag: str) -> bool:
        with self._guard:
            if not tag:
                return False
            return self._tag_owner.get(tag, '') in self._turns

    def set_live(self, sid: str, live: bool) -> None:
        with self._guard:
            if sid in self._turns:
                self._turns[sid] = bool(live)

    def close(
        self, sid: str, tag: str = '', token: Optional[contextvars.Token] = None
    ) -> List[dict]:
        """The turn is over: forget it and return what it never read, to run as the next turn."""
        with self._guard:
            for registry in (self._turns, self._history_writers, self._id_listeners):
                registry.pop(sid, None)
            if tag:
                self._tag_owner.pop(tag, None)
            # Tags added later through attach_tag point at the same sid.
            for stale in [name for name, owner in self._tag_owner.items() if owner == sid]:
                del self._tag_owner[stale]
            # Goal messages (put goal=True) are never handed back: the dashboard folds them into
            # the next goal round, so running one as its own turn would do it twice and race it.
            unread = [item for item in self._waiting.pop(sid, []) if not item.get('goal')]
        if token is not None:
            try:
                _TURN_SID.reset(token)
            except ValueError:
                pass
        return unread

    def set_sink(self, sid: str, sink: Optional[Callable[[List[str]], None]]) -> None:
        """While `sid`'s turn runs, `sink(texts)` receives every message the turn reads."""
        with self._guard:
            if sink is not None and sid in self._turns:
                self._history_writers[sid] = sink

    def watch(self, sid: str, fn: Optional[Callable[[List[int]], None]]) -> None:
        """While `sid`'s turn runs, `fn(ids)` hears the ids of the held messages it reads. It is
        called from whatever thread the engine reads in and forgotten when the turn closes."""
        with self._guard:
            if fn is not None and sid in self._turns:
                self._id_listeners[sid] = fn

    def drop(self, sid: str) -> List[dict]:
        """Discard what waits for `sid`'s turn without ending the turn (a /stop on a channel)."""
        with self._guard:
            return self._waiting.pop(sid, [])

    def requeue(self, sid: str, items: List[dict]) -> bool:
        """Return messages an engine took but could not deliver (Codex refused a steer because its
        turn had just ended), ahead of anything newer so the next turn keeps the order. False once
        the turn is over."""
        with self._guard:
            if not items or sid not in self._turns:
                return False
            self._waiting[sid] = [*items, *self._waiting.get(sid, [])]
            return True

    def running(self, sid: str) -> bool:
        with self._guard:
            return sid in self._turns

    def live(self, sid: str) -> bool:
        with self._guard:
            return self._turns.get(sid) is True

    # The owner sends.
    def put(self, sid: str, text: str, goal: bool = False) -> Optional[dict]:
        """Hold one message for `sid`'s running turn; None without a running turn or when the
        queue is full.

        `goal`: typed during a /goal; the turn reads it as part of the goal and it never becomes
        a turn of its own."""
        cleaned = str(text or '').strip()[:MAX_CHARS]
        if not cleaned:
            return None
        with self._guard:
            if sid not in self._turns:
                return None
            queue = self._waiting.setdefault(sid, [])
            if len(queue) >= MAX_PENDING:
                return None
            held = dict(id=next(self._next_id), text=cleaned, at=self._now())
            if goal:
                held['goal'] = True
            queue.append(held)
            return dict(held)

    # A running turn reads.
    def take(self, sid: str) -> List[dict]:
        with self._guard:
            items = self._waiting.pop(sid, [])
            sink = self._history_writers.get(sid)
            watcher = self._id_listeners.get(sid)
        if not items:
            return items
        ids = [item['id'] for item in items]
        _safe_call(sink, [item['text'] for item in items])
        _safe_call(watcher, ids)
        if self.on_read:
            _safe_call(self.on_read, sid, list(ids))
        return items

    def take_note(self, sid: str) -> str:
        if not sid:
            return ''
        items = self.take(sid)
        wants_goal = any(item.get('goal') for item in items)
        return note_for([item['text'] for item in items], goal=wants_goal)

    def take_note_current(self) -> str:
        """For the API engines' tool loops: the note of the chat turn running in this context."""
        return self.take_note(_TURN_SID.get())

    def take_note_for_tag(self, tag: str) -> str:
        """For the Claude Code hook, which knows its turn tag but not the chat id."""
        with self._guard:
            sid = self._tag_owner.get(tag or '', '')
        return self.take_note(sid)


def current_sid() -> str:
    """The chat whose turn runs in this context, "" outside one."""
    return _TURN_SID.get()


INBOX = SteerInbox()
