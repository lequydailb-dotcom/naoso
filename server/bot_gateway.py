"""Turn handling shared by every chat-bot transport (Telegram, Zalo, Slack, Messenger and the rest).

The per-chat turn queue, the /stop rule, the precheck gate and the tool trail under an answer are
Naota behaviour, not provider detail. Keeping one copy here stops the channels drifting apart,
which would hurt most on the customer bots that talk to strangers.

Nothing here knows about HTTP or any provider's payloads. A transport class supplies `_send`,
`_handle_turn`, its own receive loop and message parsing, and mixes in `HangLuot` for the rest."""

from __future__ import annotations

import asyncio
import contextlib
import re
import sys
import time
from typing import Any, Callable, Iterable, Optional

import localefmt
import steer_inbox

Meta = Optional[dict]

# ---- Tool trail ------------------------------------------------------------------------------

TRAIL_MAX_NAMES = 6  # names listed on a trail; the rest collapse into "+n"
LABEL_MAX_CHARS = 40  # a longer "name" is almost surely not a tool name

# Progress strings from main.py look like "⚙ Đang gọi: X" or "⚙ Đang dùng công cụ: X": a gear,
# some words, a colon, then the tool. One loose pattern keeps new engines working unchanged.
RE_TEN_TOOL = re.compile(r'^⚙[^:]*:\s*(.+)$')

_MCP_PREFIX = re.compile(r'^mcp__.+?__(.+)$')

# Kinds of work shown under a friendly label (same families as LOAI in dashboard/chat-steps.js).
_KIND_LABELS = (
    (
        re.compile(
            r'^(bash|shell|command_execution|local_shell_call|run_shell_command|'
            r'run_terminal_command|run_command|exec)$'
        ),
        'Chạy lệnh',
    ),
    (
        re.compile(r'^(websearch|web_search|web_search_call|google_search|search_web)$'),
        'Tìm trên web',
    ),
    (re.compile(r'^(webfetch|web_fetch|read_url_content|fetch_url)$'), 'Đọc web'),
)

# A whole command line rather than a name: it has whitespace or starts like a path.
_LOOKS_LIKE_COMMAND = re.compile(r'\s|^[/\\~.]')


def nhan_ngan(ten: Any) -> str:
    """Short label of one tool for a bot's status line and trail.

    Codex reports the shell command itself as the tool name, so a trail once showed a full
    `/bin/sh -lc "sed -n ..."` forever in the chat. The trail names the kind of work only.
    Ordinary names pass through; an MCP name loses its server prefix."""
    name = str(ten or '').strip().strip('`').strip()
    if not name:
        return ''
    prefixed = _MCP_PREFIX.match(name)
    if prefixed:
        name = prefixed.group(1)
    lowered = name.lower()
    label = next((text for pattern, text in _KIND_LABELS if pattern.match(lowered)), None)
    if label:
        return label
    if _LOOKS_LIKE_COMMAND.search(name):
        return 'Chạy lệnh'
    if len(name) > LABEL_MAX_CHARS:
        return name[: LABEL_MAX_CHARS - 1] + '…'
    return name


def ten_tool(txt: Any) -> str:
    """The short tool label inside one progress string, or '' when it names no tool."""
    found = RE_TEN_TOOL.match(str(txt or '').strip())
    return nhan_ngan(found.group(1)) if found is not None else ''


# Owner channels may print the tool trail under each answer (settings.chat.tool_trace). It is off
# by default: owners logging a meal on their phone found it noisy, and Zalo turned underscores in
# tool names into italics. main.py points the source at the settings; customer bots never show it.
def _trace_default() -> bool:
    return False


trace_on: Callable[[], Any] = _trace_default


def set_trace_source(fn: Optional[Callable[[], Any]]) -> None:
    """Install the callable that says whether owner channels show the trail."""
    global trace_on
    trace_on = fn if callable(fn) else _trace_default


def trace_wanted() -> bool:
    try:
        switch = trace_on()
    except Exception:  # noqa: BLE001 - an unreadable setting means the default: off
        switch = False
    return bool(switch)


def with_trace(reply: Any, tools: list, giay: float) -> str:
    """`reply` followed by its tool trail, or `reply` unchanged while the trail is switched off."""
    body = str(reply or '')
    if trace_wanted():
        lead = body.rstrip() + '\n\n' if body.strip() else ''
        body = lead + dong_vet(tools, giay)
    return body


def _elapsed_label(seconds: float) -> str:
    if seconds < 60:
        return f'{seconds:.0f}s'
    minutes, rest = divmod(int(seconds), 60)
    return f'{minutes}m{rest:02d}s'


def dong_vet(tools: list, giay: float) -> str:
    """Closing line of one turn, which stays in the chat for good.

    So it states something true: the tools the turn touched (proof the answer came from real
    data), or plainly that it answered without any, which tells the reader how far to trust it."""
    took = _elapsed_label(max(0.0, float(giay)))
    if not tools:
        return f'✓ Trả lời trực tiếp · {took}'
    shown = list(tools)[:TRAIL_MAX_NAMES]
    hidden = len(tools) - len(shown)
    more = f' +{hidden}' if hidden > 0 else ''
    return f'⚙ {" · ".join(shown)}{more} · {took}'


# ---- Allowed chats ---------------------------------------------------------------------------


def parse_chat_ids(raw: Any) -> list:
    """ "111, 222" or [111, 222] becomes ["111", "222"]. An empty value means anyone may talk."""
    if not raw:
        return []
    if not isinstance(raw, (list, tuple, set)):
        raw = str(raw).replace(';', ',').split(',')
    cleaned = (str(item).strip() for item in raw)
    return [item for item in cleaned if item]


# ---- Turn queue ------------------------------------------------------------------------------

MAX_CHO_TIN = 5  # messages held for a busy chat (the inbox is open to strangers)
MAX_CHO_KY_TU = 4000  # characters held for one turn
QUEUE_MAX_SENDERS = 5  # senders of one group who may wait at once, each with a batch of their own


def _sender(meta: Meta) -> str:
    """`user_id` of the message `meta` describes, '' when the channel does not tell."""
    return str(meta.get('user_id') or '') if isinstance(meta, dict) else ''


def noi_tin(texts: Optional[Iterable]) -> str:
    """Join one person's messages into a single turn, oldest first, within MAX_CHO_KY_TU.

    Used by channels that gather outside this queue (personal Zalo waits until a customer stops).
    Unlike the busy queue, which keeps the FIRST messages, this keeps the NEWEST that fit:
    customers open with a few greetings and ask last, so keeping the head would drop the question."""
    kept = []
    used = 0
    for piece in reversed([str(item or '') for item in (texts or [])]):
        if used + len(piece) <= MAX_CHO_KY_TU:
            kept.append(piece)
            used += len(piece)
    kept.reverse()
    return '\n'.join(kept)


def _as_float(value: Any) -> Optional[float]:
    """`value` as a float, None when it is missing or not a number."""
    if value is None or value == '':
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stamp(meta: Meta) -> Optional[float]:
    """When the message of `meta` reached Naota (`received_at`), None when unknown."""
    return _as_float((meta or {}).get('received_at'))


# A clip carried by one message of a turn (Messenger `video_url`, Telegram `video_path`). A video
# followed by "what is wrong here" must still reach the turn; the newest clip wins, as in the
# merged turns of personal Zalo (`zalo_personal_channel.gop_tin`).
_CLIP_KEYS = ('video_url', 'video_path')

RECEIVED_TIMES_MAX = 40  # arrival times one merged turn remembers


def received_times(meta: Meta) -> list:
    """Arrival time of every message in one turn: `received_times` when merged, else `received_at`."""
    if not isinstance(meta, dict):
        return []
    stamps = meta.get('received_times')
    if not isinstance(stamps, list):
        stamps = [meta.get('received_at')]
    parsed = (_as_float(stamp) for stamp in stamps)
    return [moment for moment in parsed if moment is not None]


def merge_meta(old: Meta, new: Meta) -> Meta:
    """Meta of a merged turn: `new` (the latest message), plus what only an earlier one carried.

    Conversation-wide facts survive the merge (the ad a customer tapped, the conversation metadata,
    a clip), so writing again within the quiet wait no longer loses the ad card. `received_times`
    keeps every arrival, because the staff step-aside check (`chatbot_runtime.staff_yielding`)
    needs the first message of the turn, which is what an automatic reply answers."""
    if not (isinstance(old, dict) and old):
        return new
    if not (isinstance(new, dict) and new):
        return old
    merged = dict(new)
    for key in ('ad', *_CLIP_KEYS):
        if old.get(key) and not merged.get(key):
            merged[key] = old[key]
    earlier_conv = old.get('conversation_metadata')
    if isinstance(earlier_conv, dict) and earlier_conv:
        merged['conversation_metadata'] = {
            **earlier_conv,
            **(merged.get('conversation_metadata') or {}),
        }
    moments = sorted(set(received_times(old)) | set(received_times(new)))
    if len(moments) > RECEIVED_TIMES_MAX:
        # Keep the first arrival (the one an automatic reply answers) and the newest ones.
        moments = [moments[0], *moments[len(moments) - RECEIVED_TIMES_MAX + 1 :]]
    if moments:
        merged['received_times'] = moments
    return merged


GATHER_MAX_TEXTS = 20  # messages one quiet wait collects (noi_tin then trims by characters)
GATHER_CAP_S = 60  # longest total wait, however often the customer keeps sending
_ARRIVAL_POLL_S = 0.25  # re-check interval while a message of the chat is still being received


def _arrival_order(meta: Meta) -> float:
    """Sort key of a gathered message: when it reached Naota. A photo that is still downloading
    joins late but is read before the words typed after it. Without a timestamp the dispatch
    order stands (equal keys, stable sort)."""
    moment = _stamp(meta)
    return float('inf') if moment is None else moment


def sent_earlier(meta: Meta, than: Meta) -> bool:
    """True when `meta`'s message reached Naota before `than`'s, both carrying a timestamp."""
    mine, other = _stamp(meta), _stamp(than)
    return mine is not None and other is not None and mine < other


class _PerChat:
    """A per-instance dict created on first use, since every channel class writes its own __init__."""

    def __set_name__(self, owner: type, name: str) -> None:
        self.slot = f'{name}_map'

    def __get__(self, instance: Any, owner: Optional[type] = None) -> Any:
        if instance is None:
            return self
        return instance.__dict__.setdefault(self.slot, {})


class HangLuot:
    """Mixin that runs answer turns one chat at a time.

    The host class provides `_send(client, chat, text)`, `_handle_turn(client, chat, text, meta)`
    and the attributes `command_fn`, `precheck_fn`, `giau_trang_thai`, `_current`, `_cho`, `_stop`."""

    _held_meta = _PerChat()  # chat -> meta of the newest message handed to its running turn
    _queued_others = _PerChat()  # chat -> other senders' batches behind `_cho[chat]`, oldest first
    _quiet_waits = _PerChat()  # chat -> open quiet wait {texts: [(order, text)], meta, last, start}
    _arriving = _PerChat()  # chat -> messages accepted but not dispatched yet (see `arriving`)

    @contextlib.contextmanager
    def arriving(self, chat: Any):
        """Hold this around one incoming message, from acceptance to dispatch.

        Downloading a photo or transcribing a voice note can outlast the quiet wait, and the words
        typed after it were then answered on their own, with a second reply for the photo. An open
        quiet wait of the same chat now waits for it (never past GATHER_CAP_S)."""
        pending = self._arriving
        pending[chat] = pending.get(chat, 0) + 1
        try:
            yield
        finally:
            remaining = pending.get(chat, 0) - 1
            if remaining <= 0:
                pending.pop(chat, None)
            else:
                pending[chat] = remaining

    def _quiet_seconds(self, chat: Any, meta: Meta) -> float:
        """How long a customer bot lets this chat go quiet before answering. Only customer bots get a
        `quiet_wait_fn` (from chatbot_runtime); owner bots and bare transports answer at once."""
        wait_fn = getattr(self, 'quiet_wait_fn', None)
        if not self.giau_trang_thai or not callable(wait_fn):
            return 0.0
        try:
            wanted = float(wait_fn(chat, meta or {}) or 0)
        except Exception as exc:  # noqa: BLE001 - a broken setting answers now, never "never"
            print(f'[bot quiet wait] {type(exc).__name__}: {exc}', file=sys.stderr)
            wanted = 0.0
        return max(0.0, min(float(GATHER_CAP_S), wanted))

    def _busy(self, chat: Any) -> bool:
        running = self._current.get(chat)
        return bool(running) and not running.done()

    async def _dispatch(self, client: Any, chat: Any, text: str, meta: Meta = None) -> None:
        if text.startswith('/'):
            parts = text.split(maxsplit=1)
            cmd = parts[0][1:].lower()
            arg = parts[1].strip() if len(parts) > 1 else ''
            if cmd == 'stop':
                await self._stop_chat(client, chat, meta)
                return
            if self.command_fn:
                result = await self.command_fn(cmd, arg, chat, meta)
                if result and 'reply' in result:
                    await self._send(client, chat, result['reply'], result.get('reply_markup'))
                    return
                if result and 'ask' in result:
                    text = result['ask']  # the command turns into a question for Naota
                # None: not a command this bot knows, so the text goes on as a normal message
        # The gate sits after the commands on purpose: /id is how an owner learns a group's id.
        if self.precheck_fn and not text.startswith('/'):
            if await self._precheck_blocked(client, chat, text, meta):
                return
        if self._busy(chat):
            await self._while_busy(client, chat, text, meta)
            return
        wait = self._quiet_seconds(chat, meta)
        if wait <= 0:
            self._chay_luot(client, chat, text, meta)
            return
        self._start_quiet_wait(client, chat, text, meta, wait)

    async def _stop_chat(self, client: Any, chat: Any, meta: Meta) -> None:
        """/stop ends this chat's turn at once (never another chat's) and everything queued for it.

        The queue must go too: `_handle_turn` swallows CancelledError (so the stop notice is not sent
        twice), so the cancelled task ends normally and `_turn_done` would otherwise run the rest."""
        if self._busy(chat):
            self._current[chat].cancel()
        for queue in (self._cho, self._queued_others):
            queue.pop(chat, None)
        steer_inbox.INBOX.drop(self._steer_sid(chat))  # messages sent mid-turn go as well
        result = await self.command_fn('stop', '', chat, meta) if self.command_fn else None
        # A human-mode bot has no stock line ("⏹ Đã dừng." sounds like a machine); its own
        # command_fn may still word one.
        fallback = '' if self.giau_trang_thai else '⏹ Đã dừng.'
        await self._send(client, chat, (result or {}).get('reply', fallback))

    async def _precheck_blocked(self, client: Any, chat: Any, text: str, meta: Meta) -> bool:
        """Run the precheck gate; True when it stopped the message before it costs a turn.

        The verdict is compared with None, not for truth: a customer bot blocks SILENTLY by
        returning {}, and an empty dict is falsy. Testing truth once let every group message
        through, each showing "typing…" and burning a real engine turn only to be thrown away."""
        try:
            verdict = self.precheck_fn(text, meta or {})
        except Exception as exc:
            print(f'[bot precheck] {type(exc).__name__}: {exc}', file=sys.stderr)
            verdict = None
        if verdict is None:
            return False
        notice = str((verdict or {}).get('reply') or '')
        if notice:
            await self._send(client, chat, notice)
        return True

    async def _while_busy(self, client: Any, chat: Any, text: str, meta: Meta) -> None:
        """A message for a chat whose turn is still running."""
        if not self.giau_trang_thai:
            await self._steer(client, chat, text, meta)
            return
        waiting = self._quiet_waits.get(chat)
        if waiting is None:
            # A person-like bot reads the extra line and answers once, in the next turn, rather
            # than saying it is still busy with the previous one.
            self._xep_hang(chat, text, meta)
            return
        # Still in the quiet wait: the message joins the same turn.
        if len(waiting['texts']) < GATHER_MAX_TEXTS:
            waiting['texts'].append((_arrival_order(meta), str(text or '')))
        # The turn runs with the meta of the message SENT last, even if a slow one lands later.
        if sent_earlier(meta, waiting['meta']):
            waiting['meta'] = merge_meta(meta, waiting['meta'])
        else:
            waiting['meta'] = merge_meta(waiting['meta'], meta)
        waiting['last'] = time.monotonic()

    def _xep_hang(self, chat: Any, text: Optional[str], meta: Meta = None) -> None:
        """Hold a message that came in while busy; the next turn answers it with the others.

        Capped because strangers can write here: past MAX_CHO_TIN messages or MAX_CHO_KY_TU
        characters the rest is dropped, keeping the first lines (the real question is nearly
        always there, the tail is impatience). In a group each sender has their own batch
        (`_batch_of_sender`), since one turn speaks to one sender's meta."""
        current = self._cho.get(chat)
        if current is not None:
            batch = self._batch_of_sender(chat, current, meta)
            if batch is None:
                return
        else:
            self._queued_others.pop(chat, None)  # stale: the queue was cleared with no turn ending
            batch = self._cho[chat] = {'texts': [], 'meta': meta}
        batch['meta'] = merge_meta(batch.get('meta'), meta)
        held = batch['texts']
        body = str(text or '')
        too_many = len(held) >= MAX_CHO_TIN
        if too_many or sum(map(len, held)) + len(body) > MAX_CHO_KY_TU:
            return
        held.append(body)

    def _batch_of_sender(self, chat: Any, head: dict, meta: Meta) -> Optional[dict]:
        """Batch the sender of `meta` joins: `head` (`_cho[chat]`) when it is theirs or a sender is
        unknown, else their own batch in `_queued_others`, new ones going last. None once
        QUEUE_MAX_SENDERS senders are waiting, so strangers cannot grow the queue.

        Adapted from Hermes Agent (MIT, Nous Research): gateway/platforms/event.py, per-sender text batches."""
        who = _sender(meta)
        if not who or _sender(head.get('meta')) in ('', who):
            return head
        others = self._queued_others.setdefault(chat, [])
        mine = next((batch for batch in others if _sender(batch.get('meta')) == who), None)
        if mine is None and len(others) + 1 < QUEUE_MAX_SENDERS:
            mine = {'texts': [], 'meta': meta}
            others.append(mine)
        return mine

    # ---- Writing to Naota while it works (owner chats) ----

    def _steer_sid(self, chat: Any) -> str:
        """steer_inbox key for one chat of THIS bot (two bots may see the same chat id)."""
        return f'kenh:{id(self)}:{chat}'

    async def _steer(self, client: Any, chat: Any, text: str, meta: Meta = None) -> None:
        """The owner wrote again during a turn. The running turn reads it at its next step (Claude
        Code after a tool call, API engines before the next model round). A one-shot engine, or a
        turn already writing its answer, leaves it to the turn right after (see `_turn`)."""
        key = self._steer_sid(chat)
        read_now = False
        if steer_inbox.INBOX.put(key, text) is None:
            # The turn has not opened its inbox yet, or too much is waiting there.
            self._xep_hang(chat, text, meta)
        else:
            self._held_meta[chat] = merge_meta(self._held_meta.get(chat), meta)
            read_now = steer_inbox.INBOX.live(key)
        ack = (
            localefmt.chu(
                '↪ Đã nhận, Naota đọc tin này ngay ở bước kế tiếp của việc đang làm.',
                '↪ Got it, Naota reads this at the next step of the current work.',
            )
            if read_now
            else localefmt.chu(
                '📥 Đã nhận, Naota làm tin này ngay sau câu đang trả lời.',
                '📥 Got it, Naota handles this right after the current answer.',
            )
        )
        await self._send(client, chat, ack)

    async def _turn(self, client: Any, chat: Any, text: str, meta: Meta = None) -> Any:
        answering = self._handle_turn(client, chat, text, meta)
        if self.giau_trang_thai:
            # Customer bots merge what arrives meanwhile into the next turn instead.
            return await answering
        key = self._steer_sid(chat)
        token = steer_inbox.INBOX.open(key)
        try:
            return await answering
        finally:
            unread = steer_inbox.INBOX.close(key, token=token)
            latest_meta = self._held_meta.pop(chat, None)
            if unread:
                queued = self._cho.setdefault(chat, {'texts': [], 'meta': latest_meta or meta})
                queued['texts'][:0] = [item['text'] for item in unread]

    def _track(self, client: Any, chat: Any, work) -> None:
        """Run `work` as the chat's current task; whatever queued up runs when it ends."""
        task = asyncio.create_task(work)
        self._current[chat] = task
        task.add_done_callback(lambda finished, c=chat: self._turn_done(client, c, finished))

    def _chay_luot(self, client: Any, chat: Any, text: str, meta: Meta = None) -> None:
        self._track(client, chat, self._turn(client, chat, text, meta))

    def _start_quiet_wait(self, client: Any, chat: Any, text: str, meta: Meta, wait: float) -> None:
        """Customers often split one thought over several messages (an ad's prefilled question,
        then two quick-reply taps). Wait until the chat has been quiet for `wait` seconds and answer
        them all in ONE turn, as personal Zalo does."""
        self._track(client, chat, self._wait_then_answer(client, chat, text, meta, wait))

    def _quiet_delay(self, chat: Any, waiting: dict, wait: float) -> float:
        """Seconds left before an open quiet wait answers (0 or less: answer now)."""
        now = time.monotonic()
        deadline = waiting['start'] + GATHER_CAP_S
        due = min(waiting['last'] + wait, deadline)
        if due <= now < deadline and self._arriving.get(chat):
            due = min(now + _ARRIVAL_POLL_S, deadline)  # a message is still coming in
        return due - now

    async def _wait_then_answer(self, client: Any, chat: Any, text: str, meta: Meta, wait: float):
        opened = time.monotonic()
        waiting = {
            'texts': [(_arrival_order(meta), str(text or ''))],
            'meta': meta,
            'last': opened,
            'start': opened,
        }
        self._quiet_waits[chat] = waiting
        try:
            delay = self._quiet_delay(chat, waiting, wait)
            while delay > 0:
                await asyncio.sleep(delay)
                delay = self._quiet_delay(chat, waiting, wait)
        finally:
            self._quiet_waits.pop(chat, None)
        if self._stop:
            return None
        ordered = sorted(waiting['texts'], key=lambda entry: entry[0])
        joined = noi_tin([body for _, body in ordered])
        return await self._turn(client, chat, joined, waiting['meta'])

    def _turn_done(self, client: Any, chat: Any, finished: asyncio.Task) -> None:
        """Forget the finished task, then start whatever is queued for the chat."""
        if self._current.get(chat) is finished:
            del self._current[chat]
        head = self._cho.pop(chat, None)
        others = self._queued_others.pop(chat, None) or []
        # A /stop means stop, not "answer what is left".
        if self._stop or finished.cancelled():
            return
        # Another sender's batch moves up when this one is empty.
        while others and not (head and head.get('texts')):
            head = others.pop(0)
        if not (head and head.get('texts')):
            return
        if others:
            self._cho[chat] = others.pop(0)
        if others:
            self._queued_others[chat] = others
        self._chay_luot(client, chat, '\n'.join(head['texts']), head.get('meta'))
