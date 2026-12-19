"""A short memory of what Naota itself sent into a personal Zalo chat with a Zalo tool.

When an engine calls `zalo_send_message` (or any other `zalo_send_*` tool: link card, tag, file,
image), the message goes out as the Zalo account itself, and the read loop later receives it as
one of that account's own messages. Without this module each of them was taken for the owner
typing by hand: the Stats tab of the Chatbot page counted scheduled Zalo scans, admin chat turns
and staff reports as manual replies (82 "manual" against 52 A.I. on an account nobody types on),
and the bot on duty backed off in that chat as if the owner had joined (`nhuong_tay_phut`).

Each send is recorded just BEFORE it leaves, because naota-zalo may push the echo before the
tool call returns. For a connection tool that is done by the hub (`mcp_hub._guard`), for a pack
tool by the plugin host (`plugins_host._make_call`). A send that fails is dropped again. Before
the read loop (`zalo_personal_channel`) treats one of the account's own messages as the owner's,
it calls `take`: a match goes to the inbox flagged with `MARK` (which `conversations.insights`
counts as A.I.) and does not start the "owner typed" timer.

Everything is bounded: an entry lives ECHO_TTL seconds, each chat keeps its newest PER_CHAT
entries, and no more than MAX_CHATS chats are tracked. It is memory only, so a restart forgets,
and the worst outcome is one message filed as the owner's, which is how it used to be. Like
zalo_markup (its only import) it avoids heavy imports, as it runs on every Zalo send a model makes.
"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from threading import Lock

import zalo_markup

ECHO_TTL = 900  # seconds an entry waits for its echo (matches the bot's own echo memory)
PER_CHAT = 20  # newest entries kept for one chat
MAX_CHATS = 500  # chats tracked at once
# A sent text found INSIDE a longer echo (a tag adds "@Lan ") counts from this length upward.
MIN_INSIDE = 12
# Seconds during which a link card may return as a non-text message that lost its link.
LINK_BLIND = 120
# Flag stored on the inbox row of such a message. `routes.conversations.owner_reply` puts the same
# one on what an engine sent with `inbox_reply`, so a single stats rule handles both.
MARK = {'tu_naota': True, 'via': 'tool'}

_PREFIX_CHARS = 80  # a long text may come back cut, so only this much of the start is compared
_MAX_IDS = 20
_MAX_ID_DEPTH = 2
_NOT_A_MESSAGE = frozenset({'zalo_send_typing'})  # the "typing..." hint leaves nothing in the chat
_THREAD_KEYS = 'threadId thread_id threadID thread chatId chat_id groupId group_id'.split()
_MEDIA_KEYS = (
    'paths files images image_paths file_paths attachments path file image image_path file_path'
).split()
_URL_KEYS = ['url', 'link']
_ID_KEYS = 'messageId msgId message_id msg_id globalMsgId'.split()

_lock = Lock()
_sent: dict[str, list[dict]] = {}  # chat id -> entries, oldest first


def _synchronized(fn):
    """Run `fn` while holding the ledger lock."""

    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)

    return locked


def is_send_tool(name: object) -> bool:
    """Whether this Zalo tool leaves a message in a chat (typing hints do not)."""
    tool = str(name or '')
    return tool not in _NOT_A_MESSAGE and tool.startswith('zalo_send')


def _displayed(text: object) -> str:
    """Text as Zalo displays it, normalised like the bot's own echoes
    (`zalo_personal_channel._chuan`)."""
    bare = zalo_markup.strip_mention_markup(str(text or ''))
    return ' '.join(zalo_markup.plain_text(bare).split())


def _scalar(value: object) -> str:
    """A non-blank string or number as stripped text, '' for anything else (booleans included)."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ''
    return str(value).strip()


def _first_value(args: dict, names) -> str:
    found = (_scalar(args.get(name)) for name in names)
    return next((value for value in found if value), '')


def _media_items(tool: str, args: dict) -> int:
    total = 0
    for name in _MEDIA_KEYS:
        value = args.get(name)
        if isinstance(value, (list, tuple)):
            total += sum(1 for item in value if item)
        elif isinstance(value, str):
            total += bool(value.strip())
    # An image or file tool sends at least one item even when the paths sit under another key.
    sends_media = 'image' in tool or 'file' in tool
    return total or int(sends_media)


def _json_from_text(raw: str) -> object:
    """Parse the whole text, or failing that its outermost {...} part; None when neither works."""
    start, end = raw.find('{'), raw.rfind('}')
    attempts = [raw] if raw else []
    if raw and 0 <= start < end:
        attempts.append(raw[start : end + 1])
    parsed = None
    for candidate in attempts:
        with suppress(ValueError):
            parsed = json.loads(candidate)
            break
    return parsed


def _as_json(result: object) -> object:
    """A tool result as JSON data: already structured, or parsed out of its text."""
    structured = isinstance(result, (dict, list))
    return result if structured else _json_from_text(str(result or '').strip())


def failed(result: object) -> bool:
    """Whether the tool reports that nothing went out: an `ERROR:` text, or `success: false`."""
    if isinstance(result, str) and result.lstrip().startswith('ERROR:'):
        return True
    reply = _as_json(result)
    return isinstance(reply, dict) and reply.get('success') is False


def _ids_in(data: object, depth: int = 0) -> list[str]:
    """Zalo message ids named by a send result, at the top level and up to two levels deeper."""
    is_map = isinstance(data, dict)
    if depth > _MAX_ID_DEPTH or not (is_map or isinstance(data, list)):
        return []
    if is_map:
        found = [value for value in (_scalar(data.get(name)) for name in _ID_KEYS) if value]
        children = [value for value in data.values() if isinstance(value, (dict, list))]
    else:
        found, children = [], data[:_MAX_IDS]
    for child in children:
        found.extend(_ids_in(child, depth + 1))
    return found[:_MAX_IDS]


def _has_payload(entry: dict) -> bool:
    return bool(entry['text'] or entry['url'] or entry['media'] > 0)


def _alive(entries: list[dict], now: float) -> list[dict]:
    return [item for item in entries if now - item['at'] < ECHO_TTL and _has_payload(item)]


def _store(chat: str, entries: list[dict]) -> None:
    """Keep `entries` for `chat` in place, or drop the chat when none are left. Lock held."""
    if entries:
        _sent[chat] = entries  # assigned in place, so the chat keeps its position
    if not entries:
        _sent.pop(chat, None)


def _sent_text(args: dict) -> str:
    for name in zalo_markup.TEXT_KEYS:
        value = args.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ''


@_synchronized
def _remember(entry: dict) -> None:
    chat = entry['chat']
    # Popping and re-inserting moves the chat to the end, so the busiest chats survive pruning.
    kept = _alive(_sent.pop(chat, []), entry['at']) + [entry]
    _sent[chat] = kept[-PER_CHAT:]
    if len(_sent) - MAX_CHATS > 0:
        for oldest in list(_sent)[: MAX_CHATS // 2]:
            _sent.pop(oldest, None)


def note(account: str, tool: str, args: object, now: float | None = None) -> dict | None:
    """Record a send that is about to leave. `account` is the Zalo connection id, or "" when the
    caller cannot tell (a pack tool), in which case the entry matches that chat on any account.
    Returns the entry (for `confirm`/`forget`), or None for a non-message tool or one naming no
    chat."""
    usable = is_send_tool(tool) and isinstance(args, dict)
    target = _first_value(args, _THREAD_KEYS) if usable else ''
    if not target:
        return None
    entry = {
        'at': time.time() if now is None else float(now),
        'account': str(account or ''),
        'chat': target,
        'text': _displayed(_sent_text(args)),
        'url': _first_value(args, _URL_KEYS).lower().rstrip('/'),
        'media': _media_items(str(tool), args),
        'msg_ids': [],
    }
    if not (entry['text'] or entry['url'] or entry['media']):
        return None
    _remember(entry)
    return entry


@_synchronized
def _drop_entry(entry: dict) -> None:
    chat = entry['chat']
    _store(chat, [item for item in _sent.get(chat) or [] if item is not entry])


def forget(entry: dict | None) -> None:
    """The send did not go out: drop what `note` recorded."""
    if entry:
        _drop_entry(entry)


@_synchronized
def _add_ids(entry: dict, fresh: list[str]) -> None:
    entry['msg_ids'] = list(dict.fromkeys([*entry['msg_ids'], *fresh]))


def confirm(entry: dict | None, result: object) -> None:
    """The send went out: keep the message ids Zalo assigned, the surest way to spot its echo."""
    fresh = _ids_in(_as_json(result)) if entry else []
    if fresh:
        _add_ids(entry, fresh)


def _note_quietly(account: str, tool: str, args: object) -> dict | None:
    # Bookkeeping must never cost the send itself.
    with suppress(Exception):
        return note(account, tool, args)
    return None


def _settle(entry: dict, outcome: object) -> None:
    with suppress(Exception):
        if failed(outcome):
            _drop_entry(entry)
            return
        confirm(entry, outcome)


async def sending(account: str, tool: str, args, call: Callable[..., Awaitable]) -> object:
    """Run `call(args)`, a Zalo send, recording its echo first and dropping it again when nothing
    went out. Other tools pass straight through. What `call` returns or raises is never changed."""
    entry = _note_quietly(account, tool, args)
    if not entry:
        return await call(args)
    try:
        outcome = await call(args)
    except BaseException:
        _drop_entry(entry)
        raise
    _settle(entry, outcome)
    return outcome


def _text_matches(sent: str, echo: str) -> bool:
    head = _PREFIX_CHARS
    return bool(sent and echo) and (
        sent == echo
        or echo.startswith(sent[:head])
        or sent.startswith(echo[:head])
        or (len(sent) >= MIN_INSIDE and sent in echo)
    )


def _is_echo(entry: dict, kind: str, msg_id: str, echo: str, seen: str, now: float) -> bool:
    """Whether one recorded send explains the echo described by the other arguments."""
    link = entry['url']
    if msg_id and msg_id in entry['msg_ids']:
        verdict = True
    elif kind == 'text':
        verdict = _text_matches(entry['text'], echo) or bool(link and link in seen)
    else:
        # An image or a file; a link card read as one is known only by its link, or by arriving
        # right after the card was sent.
        recent = now - entry['at'] < LINK_BLIND
        verdict = entry['media'] > 0 or (bool(link) and (link in seen or recent))
    return verdict


def _use_up(hit: dict, kind: str, msg_id: str) -> None:
    """Spend the part of `hit` that this echo accounts for."""
    if msg_id in hit['msg_ids']:
        hit['msg_ids'].remove(msg_id)
    if kind == 'text':
        hit['text'] = hit['url'] = ''
    elif hit['media'] > 0:
        hit['media'] -= 1
    else:
        hit['url'] = ''  # a link card that came back as a non-text message


@_synchronized
def _consume(chat: str, owner: str, ev: dict, moment: float) -> bool:
    kind = str(ev.get('message_type') or 'text')
    msg_id = str(ev.get('external_message_id') or '')
    echo = _displayed(ev.get('text'))
    meta = ev.get('metadata')
    meta_text = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False, default=str)
    seen = f"{ev.get('text') or ''} {meta_text}".lower()
    pending = _alive(_sent.get(chat) or [], moment)
    hit = next(
        (
            item
            for item in pending
            if item['account'] in ('', owner) and _is_echo(item, kind, msg_id, echo, seen, moment)
        ),
        None,
    )
    if hit:
        _use_up(hit, kind, msg_id)
        pending = _alive(pending, moment)
    _store(chat, pending)
    return bool(hit)


def take(account: str, ev: dict, now: float | None = None) -> bool:
    """True, consuming the matching part, when `ev` (one of the account's own messages, normalised
    by the read loop) is the echo of something Naota sent with a Zalo tool. Matching uses Zalo's
    message id; failing that the text (equal, or one starting with the other, since long texts
    come back cut), a link card's link, or for an image or file a send of that kind to the same
    chat. Never raises."""
    try:
        chat = str((ev or {}).get('external_chat_id') or '')
        moment = time.time() if now is None else float(now)
        return bool(chat) and _consume(chat, str(account or ''), ev, moment)
    except Exception:  # noqa: BLE001 - worst case the message is filed as the owner's, as before
        return False


@_synchronized
def clear() -> None:
    """Empty the ledger (used by tests)."""
    _sent.clear()
