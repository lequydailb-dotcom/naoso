"""Personal Zalo as a channel of the customer inbox.

A personal Zalo account signed in on the Connections page (QR scan) feeds the inbox like any other
channel. In Vietnam most shops talk to customers through a personal account rather than an Official
Account, so its chats belong in the inbox, not only behind a tool the owner has to ask about.

How it runs: one background loop asks the `naota-zalo` MCP for new messages (`zalo_get_messages`,
from the position reached by the previous read), turns each into the store's common event and
writes it with `conversations.ghi_su_kien`. The position only lives in memory for the MCP session
that issued it; reading a message twice is harmless because the store refuses a known message id.

Choices worth knowing:
  - Recording is switched on per account (inbox, Channels). The loop keeps the unofficial API
    session signed in around the clock, which is the account owner's call, not Naota's.
  - `zalo_mark_read` is never called: the MCP's own buffer is left for the owner's questions.
  - Old chats are not pulled in on their own; "Import old messages" (`nhap_lich_su`) is a separate,
    manual action.
  - MCP calls go straight to `mcp_client.pool`, not through the hub guard: this is a system loop on
    read tools, and an audit row every few seconds would be noise.

A dedicated bot can sit on the account (`dang_ky_bot`). It decides by itself whether a message
deserves an answer, steps aside while the owner types by hand, waits for a customer to finish
typing before it answers a private chat, and follows the group rules of
`channels.zalo_personal.Transport`. File messages keep their download link in
`metadata.attachment`; the bot downloads only after its permission checks. Voice notes and stickers
are never downloaded here."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import config as cfgmod
import conversations
import localefmt
import zalo_e2ee
import zalo_push
import zalo_sent_ledger

# Zalo's tag markup (`<a_mention href="zm://...">@Name</a_mention>`) is stripped both ways: on the
# way in (`chuan_hoa_tin`) and on the way out (`channels.zalo_personal.gui`). Re-exported here.
from zalo_markup import plain_text, strip_mention_markup  # noqa: F401

# Names for the shapes passed around, so a signature says what it carries.
AccountId = str  # a Zalo connection id from the Connections page
ChatId = str  # a Zalo thread id (one person or one group)
Conn = dict  # a resolved connection (`mcp_store.resolved`), env HOME included
Event = dict  # the store's common event (`conversations.ghi_su_kien`)
ZaloMsg = dict  # one raw message as naota-zalo hands it over
Moment = float | None  # seconds since the epoch; None stands for "now"


def _clock(value: Moment = None) -> float:
    """`value` as a float, or the current time when it is None."""
    return time.time() if value is None else float(value)


def _chat_key(conn_id: AccountId, thread: ChatId) -> tuple[str, str]:
    """The (account, chat) key of the per-chat memories below."""
    return str(conn_id), str(thread)


def _log_failure(what: str, subject: Any, err: BaseException) -> None:
    who = subject.get('label') if isinstance(subject, dict) else subject
    tag = f'zalo-personal {who}' if who else 'zalo-personal'
    print(f'[{tag}] {what}: {type(err).__name__}: {err}', file=sys.stderr)


def _never_raises(what: str, fallback: Any = None):
    """Decorator for side jobs that must never cost the read loop: a failure is written to stderr,
    named after the connection (or account) passed first, and `fallback` is returned instead."""

    def wrap(fn):
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def guarded_coroutine(*args, **kwargs):
                try:
                    return await fn(*args, **kwargs)
                except Exception as err:  # noqa: BLE001
                    _log_failure(what, args[0] if args else None, err)
                    return fallback

            return guarded_coroutine

        @functools.wraps(fn)
        def guarded_call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as err:  # noqa: BLE001
                _log_failure(what, args[0] if args else None, err)
                return fallback

        return guarded_call

    return wrap


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """The event loop of the calling thread, None outside one."""
    with contextlib.suppress(RuntimeError):
        return asyncio.get_running_loop()
    return None


_UNPARSED = object()


def _json_or(text: Any, fallback: Any = None) -> Any:
    """`text` parsed as JSON, or `fallback` when it is not JSON (or not text at all)."""
    with contextlib.suppress(Exception):
        return json.loads(text)
    return fallback


def _number_or(value: Any, fallback: float) -> float:
    with contextlib.suppress(TypeError, ValueError):
        return float(value)
    return fallback


CONNECTOR_ID = 'zalo'
KENH = 'zalo_personal'

# Read rhythm, in seconds.
NHIP = 20  # plain tick between two reads of an account
NHIP_NHANH = 2  # tick while a private chat of the account just had a customer message
NONG_GIAY = 60  # how long such a message keeps the account on the fast tick
ERROR_REST_S = 90  # pause after a failed read (MCP down, not signed in)
LIMIT = 100  # messages per page (the MCP accepts 1..100)
PAGES_PER_PASS = 5  # pages read back to back in one pass while the buffer says hasMore

# The thread table (`zalo_list_threads`): chat id -> name and kind.
NAMES_TTL_S = 300  # age at which the table is asked again
THU_LAI_TEN_GIAY = 15  # least gap between two forced refreshes (a chat missing from the table)
UNKNOWN_CHAT_RETRY_S = (
    600  # a chat still missing after a refresh is not asked about again before this
)
THREAD_TABLE_MAX = 2000

# Friend aliases, read with the CLI (`friend alias-list`).
ALIAS_TTL = 900  # between two reads
ALIAS_RETRY = 1800  # after a read that failed
ALIAS_FIRST = 60  # wait after an account's first read (naota-zalo is still starting)
ALIAS_PAGE_SIZE = 100
ALIAS_PAGES_MAX = 20

# Private chats whose customer has no name in the inbox yet.
NAMELESS_EVERY_S = 60
NAMELESS_RETRY_S = 900
NAMELESS_BATCH = 5

_task: asyncio.Task | None = None
_stop = False
# Per account: read position, last read, error, counters, thread table, timers. The keys are read by
# the inbox and by tests, so they keep their historical names ("lan_cuoi", "loi", "ten", ...).
_TT: dict[str, dict] = {}


# ---------------------------------------------------------------------------------------------
# Owner switches (per account)
# ---------------------------------------------------------------------------------------------
def _cau_hinh() -> dict:
    """The `conversations.zalo_personal` settings block: {connection id: recording on}."""
    inbox = cfgmod.read_settings().get('conversations') or {}
    block = inbox.get('zalo_personal') or {}
    return block if isinstance(block, dict) else {}


def dang_bat(conn_id: AccountId) -> bool:
    switches = _cau_hinh()
    return bool(switches.get(str(conn_id)))


def _child_dict(parent: dict, key: str) -> dict:
    """`parent[key]` as a dict, replaced by an empty one when it is missing or not a dict."""
    child = parent.get(key)
    if not isinstance(child, dict):
        child = parent[key] = {}
    return child


def bat(conn_id: AccountId, on: bool) -> dict:
    """Turn inbox recording on or off for one Zalo account and report the new state."""
    account = str(conn_id or '').strip()
    if not account:
        return {'ok': False, 'error': localefmt.chu('thiếu id kết nối', 'missing connection id')}
    if account not in {row['id'] for row in _ket_noi()}:
        problem = localefmt.chu(
            'không có kết nối Zalo nào id đó (hoặc đang tắt ở trang Kết nối)',
            'no Zalo connection has that id (or it is turned off on the Connections page)',
        )
        return {'ok': False, 'error': problem}
    settings = cfgmod.read_settings()
    _child_dict(_child_dict(settings, 'conversations'), 'zalo_personal')[account] = bool(on)
    cfgmod.write_settings(settings)
    lookup = _TT.get(account, {}).get('missing_name_task')
    if lookup is not None and not lookup.done():
        lookup.get_loop().call_soon_threadsafe(lookup.cancel)
    if on:
        # Recording starts now: forget the position of an earlier run, so its buffer is not replayed.
        _TT.pop(account, None)
        start()
    wake()
    return {'ok': True, 'id': account, 'theo_doi': bool(on)}


# ---------------------------------------------------------------------------------------------
# Zalo connections
# ---------------------------------------------------------------------------------------------
def _ket_noi() -> list[dict]:
    """Zalo connections switched on in Connections, resolved (env HOME included) for dialing."""
    try:
        import mcp_store as connections_store

        found = [
            row
            for row in connections_store.resolved(enabled_only=True)
            if row.get('connector_id') == CONNECTOR_ID
        ]
    except Exception as err:
        print(
            f'[zalo-personal] reading connections failed: {type(err).__name__}: {err}',
            file=sys.stderr,
        )
        return []
    return found


def ket_noi_theo_id(conn_id: AccountId) -> dict | None:
    """The resolved connection with this id, or None when it is gone or switched off."""
    wanted = str(conn_id or '')
    return next((row for row in _ket_noi() if row.get('id') == wanted), None)


def tai_khoan() -> list[dict]:
    """One row per Zalo account for the inbox: its recording switch and how its reads are going."""
    switches = _cau_hinh()
    rows = []
    for conn in _ket_noi():
        account = conn['id']
        state = _TT.get(account) or {}
        rows.append(
            {
                'id': account,
                'label': conn.get('label') or 'Zalo',
                'channel': KENH,
                'theo_doi': bool(switches.get(account)),
                'lan_cuoi': state.get('lan_cuoi') or 0,
                'loi': state.get('loi') or '',
                'so_tin': int(state.get('so_tin') or 0),
                # naota-zalo announces each message, so "last read" is no longer a heartbeat.
                'push': push_active(account),
            }
        )
    return rows


# ---------------------------------------------------------------------------------------------
# Talking to the MCP
# ---------------------------------------------------------------------------------------------
async def _goi(conn: Conn, tool: str, args: dict) -> Any:
    """Call one naota-zalo tool on the MCP pool; an `ERROR:` reply becomes a RuntimeError."""
    import mcp_client as pool_module

    reply = await pool_module.pool.call_tool(pool_module._conn_spec(conn), tool, args or {})
    if not (isinstance(reply, str) and reply.startswith('ERROR:')):
        return _parse_reply(reply)
    # naota-zalo prints why it quit at the very end, after a long "[mcp] Config loaded: {...}"
    # line. Drop that line and keep the tail, or the card shows config noise instead of the reason.
    reason = _CONFIG_LINE_RE.sub('', reply[6:].strip()).strip()
    if len(reason) > 1200:
        reason = f'{reason[:300]} ... {reason[-900:]}'
    raise RuntimeError(reason)


def _parse_reply(raw: Any) -> Any:
    """An MCP result as data: JSON is parsed, JSON wrapped in prose is dug out, else {'text': ...}."""
    if isinstance(raw, (dict, list)):
        return raw
    body = str(raw or '').strip()
    parsed = _json_or(body, _UNPARSED) if body else {}
    if parsed is not _UNPARSED:
        return parsed
    # Some servers wrap the JSON in a few lines of prose: take the outermost {...} or [...].
    for opener, closer in (('{', '}'), ('[', ']')):
        head, tail = body.find(opener), body.rfind(closer)
        if 0 <= head < tail:
            parsed = _json_or(body[head : tail + 1], _UNPARSED)
            if parsed is not _UNPARSED:
                return parsed
    return {'text': body}


# ---------------------------------------------------------------------------------------------
# Labels the owner put on chats in the Zalo app
# ---------------------------------------------------------------------------------------------
# One `zalo_get_labels` call (naota-zalo 1.6.0) returns every label with its chats, so the whole map
# is cached per connection and each message only looks it up. A connection that cannot answer (an
# older naota-zalo, an error) is asked again only after LABEL_RETRY_S: a bot never waits on Zalo for
# every message just to learn there are no labels.
LABEL_FRESH_S = 60
LABEL_RETRY_S = 600
_LABELS: dict[str, dict] = {}  # conn_id -> {'at', 'ok', 'names': [...], 'by_thread': {chat: [...]}}


def _label_map(data: Any) -> dict:
    """A `zalo_get_labels` reply -> {'names': [owner's order], 'by_thread': {chat id: [names]}}."""
    labels = data.get('labels') if isinstance(data, dict) else None
    order: list[str] = []
    per_chat: dict[str, list[str]] = {}
    for label in (
        lab for lab in (labels if isinstance(labels, list) else []) if isinstance(lab, dict)
    ):
        title = ' '.join(str(label.get('name') or '').split())[:60]
        if title and title not in order:
            order.append(title)
        chats = [
            str(chat.get('threadId') or '').strip()
            for chat in (label.get('threads') or [] if title else [])
            if isinstance(chat, dict)
        ]
        for chat_id in filter(None, chats):
            names = per_chat.setdefault(chat_id, [])
            if title not in names:
                names.append(title)
    return {'names': order, 'by_thread': per_chat}


async def _cached_labels(conn_id: AccountId) -> dict:
    """The label map of a connection, from cache when fresh enough. Never raises."""
    now = _clock()
    entry = _LABELS.get(conn_id)
    if entry and now - entry['at'] < (LABEL_FRESH_S if entry.get('ok') else LABEL_RETRY_S):
        return entry
    conn = ket_noi_theo_id(conn_id)
    if not conn:
        return {'names': [], 'by_thread': {}}
    try:
        reply = await asyncio.wait_for(_goi(conn, 'zalo_get_labels', {}), timeout=8)
        parsed = _label_map(reply)
        if not (isinstance(reply, dict) and 'labels' in reply):
            raise RuntimeError('no labels in the reply')
        entry = {**parsed, 'at': now, 'ok': True}
    except Exception as err:  # noqa: BLE001 - labels are a hint; without them the bot runs as before
        print(
            f'[zalo-personal {conn_id}] reading Zalo labels failed: '
            f'{type(err).__name__}: {str(err)[:160]}',
            file=sys.stderr,
        )
        entry = {**(entry or {'names': [], 'by_thread': {}}), 'at': now, 'ok': False}
    _LABELS[conn_id] = entry
    return entry


async def labels_of_chat(conn_id: AccountId, thread_id: ChatId) -> list[str]:
    """Label names on one chat of a connection (e.g. ['Gia đình']); [] when none or unknown."""
    per_chat = (await _cached_labels(str(conn_id or ''))).get('by_thread') or {}
    return list(per_chat.get(str(thread_id or ''), []))


async def label_names(conn_id: AccountId) -> list[str]:
    """Every label name of a connection, for the picker of the bot form; [] when unknown."""
    known = await _cached_labels(str(conn_id or ''))
    return list(known.get('names') or [])


# ---------------------------------------------------------------------------------------------
# Reading the fields of a Zalo message
# ---------------------------------------------------------------------------------------------
_CHAT_KEYS = ('threadId', 'thread_id', 'chatId')
_SENDER_ID_KEYS = ('from', 'senderId', 'sender_id', 'uidFrom')
_SENDER_NAME_KEYS = ('senderName', 'sender_name', 'fromName', 'dName')
_TYPE_KEYS = ('type', 'msgType', 'message_type')
_TIME_KEYS = ('ts', 'timestamp', 'time')
_THREAD_TYPE_KEYS = ('threadType', 'thread_type', 'type_thread')


def _first(row: dict, *keys: str, default: Any = None) -> Any:
    """Value of the first of `keys` that is set to something other than None or ''."""
    return next((row[key] for key in keys if row.get(key) not in (None, '')), default)


def _chat_id_of(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ''
    return str(_first(msg, *_CHAT_KEYS, default='') or '').strip()


def _sender_id_of(msg: ZaloMsg) -> str:
    return str(_first(msg, *_SENDER_ID_KEYS, default='') or '').strip()


def _sender_name_of(msg: ZaloMsg) -> str:
    return str(_first(msg, *_SENDER_NAME_KEYS, default='') or '').strip()


def _raw_type(msg: ZaloMsg) -> str:
    return str(_first(msg, *_TYPE_KEYS, default='') or '').lower()


def _raw_time(msg: ZaloMsg) -> Any:
    return _first(msg, *_TIME_KEYS, default=0)


def _attachment_of(msg: ZaloMsg) -> dict:
    att = msg.get('attachment')
    return att if isinstance(att, dict) else {}


def _seconds(value: Any) -> float:
    """A Zalo time (milliseconds or seconds) in seconds; the current time when unusable."""
    number = _number_or(value or 0, 0.0)
    if number <= 0:
        return _clock()
    return number / 1000.0 if number > 1e12 else number


_GROUP_MARKS = ('1', 'group', 'true')
_PRIVATE_MARKS = ('0', 'dm', 'user', 'private', 'false')


def _is_group(msg: ZaloMsg, row: dict) -> bool:
    declared = _first(msg, *_THREAD_TYPE_KEYS)
    mark = str(declared).strip().lower() if declared is not None else ''
    if mark in _GROUP_MARKS or mark in _PRIVATE_MARKS:
        return mark in _GROUP_MARKS
    flag = msg.get('isGroup')
    if isinstance(flag, bool):
        return flag
    return str((row or {}).get('type') or '').lower() == 'group'


_SELF_FLAGS = ('isSelf', 'fromMe', 'isOwn', 'self', 'is_self', 'from_me')


def _sent_by_account(msg: ZaloMsg) -> bool:
    """The message left from this very account (the owner's phone, the bot, the inbox)."""
    flags = (msg.get(name) for name in _SELF_FLAGS)
    return next((flag for flag in flags if isinstance(flag, bool)), False)


def _kind_unknown(msg: ZaloMsg, table: dict) -> bool:
    """Neither the message nor the thread table says whether its chat is a group.

    `zalo_get_messages` carries no `threadType` (the MCP's example has id, threadId, text, from,
    ts), so the kind mostly comes from `zalo_list_threads`. Taking an unknown chat for a private one
    would let the bot answer every message of a brand-new group."""
    chat = _chat_id_of(msg) if isinstance(msg, dict) else ''
    return bool(
        chat
        and _first(msg, *_THREAD_TYPE_KEYS) is None
        and not isinstance(msg.get('isGroup'), bool)
        and chat not in (table or {})
    )


_KIND_HINTS = (
    ('image', ('image', 'photo')),
    ('audio', ('voice', 'audio')),
    ('video', ('video',)),
    ('sticker', ('sticker',)),
    ('file', ('file', 'doc')),
)


def _message_kind(msg: ZaloMsg) -> str:
    raw = _raw_type(msg) or 'text'
    if raw in conversations.LOAI_TIN:
        return raw
    for kind, hints in _KIND_HINTS:
        if any(hint in raw for hint in hints):
            return kind
    return 'text' if raw in ('text', 'chat', 'webchat') else 'other'


def _as_mapping(value: Any) -> dict:
    """`value` as a dict: already one, or a JSON object written in a string; anything else is {}."""
    if isinstance(value, dict):
        return value
    looks_like_object = isinstance(value, str) and value.lstrip().startswith('{')
    parsed = _json_or(value) if looks_like_object else None
    return parsed if isinstance(parsed, dict) else {}


def _card_phone(card: dict) -> str:
    for where in (card, _as_mapping(card.get('description')), _as_mapping(card.get('params'))):
        digits = re.sub(r'[^\d+]', '', str(where.get('phone') or ''))[:20]
        if digits:
            return digits
    return ''


def _contact_card_of(msg: ZaloMsg) -> dict | None:
    """{'name', 'phone'} of a shared contact card, None for any other message.

    Zalo sends a card as `chat.recommended`, details in a JSON object (in `text` or `content`, the
    phone sometimes inside `description` or `params`). Shared links use the same type, so only a
    message with a phone, or whose action says `recommened.user` (Zalo's spelling), is a card."""
    if 'recommen' not in _raw_type(msg):
        return None
    for card in map(_as_mapping, (msg.get(f) for f in ('text', 'content', 'msg', 'message'))):
        phone = _card_phone(card) if card else ''
        is_person = 'user' in str(card.get('action') or '').lower()
        if card and (phone or is_person):
            title = _first(card, 'title', 'displayName', 'zaloName', 'name', default='')
            return {'name': ' '.join(str(title or '').split())[:100], 'phone': phone}
    return None


def _contact_card_line(card: dict) -> str:
    """How the inbox and the bot read a contact card."""
    who = card.get('name') or localefmt.chu('không rõ tên', 'no name')
    number = card.get('phone') or localefmt.chu('không hiện số', 'number hidden')
    return localefmt.chu(
        f'[Danh thiếp] {who}, SĐT {number}', f'[Contact card] {who}, phone {number}'
    )


# A link card (`chat.recommended`, what the Zalo app sends when a link is typed) is read as text:
# title, the page's description, then the link. Filed as "other" it was never answered, even when
# it tagged the bot, and the inbox kept only the page blurb, never the link.
# In naota-zalo's shape `text` is the description (or title, or link), `attachment.url` the link and
# `attachment.description` Zalo's `content.title`; an older MCP may hand the raw `content` object in
# `content` or `text`. A card without an http(s) link (a contact uses the same type) stays as it is.
_LINK_CARD_KINDS = ('chat.recommended', 'chat.link')
_URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)


def _first_url(*values: Any) -> str:
    for value in values:
        found = _URL_RE.search(str(value or ''))
        if found:
            return found.group(0).rstrip('.,;:!?)]}')
    return ''


def _content_object(msg: ZaloMsg) -> dict:
    """The raw Zalo `content` object, which older MCPs pass in `content` or in `text`."""
    return next((c for c in (msg.get('content'), msg.get('text')) if isinstance(c, dict)), {})


def link_card(msg: ZaloMsg) -> dict | None:
    """{'url', 'title', 'description'} of a link card message, None when `msg` is not one."""
    if not isinstance(msg, dict):
        return None
    att = _attachment_of(msg)
    if (
        _raw_type(msg) not in _LINK_CARD_KINDS
        and str(att.get('type') or '').lower() not in _LINK_CARD_KINDS
    ):
        return None
    content = _content_object(msg)
    if 'user' in str(content.get('action') or '').lower():
        return None  # a shared contact ("recommened.user"), not a web page
    plain = msg.get('text') if isinstance(msg.get('text'), str) else ''
    url = _first_url(
        att.get('url'), content.get('href'), msg.get('url'), plain, content.get('title')
    )
    if not url:
        return None
    title = att.get('description') or content.get('title') or ''
    summary = content.get('description') or content.get('desc') or plain or ''
    return {'url': url, 'title': str(title).strip(), 'description': str(summary).strip()}


def link_card_text(card: dict) -> str:
    """Title, description and link, one per line, skipping a part already said by an earlier one."""
    said = ''
    for raw in (card.get('title'), card.get('description'), card.get('url')):
        piece = str(raw or '').strip()
        if piece and piece.lower() not in said.lower():
            said = f'{said}\n{piece}' if said else piece
    return said


# A shared location (`chat.location.new`) becomes a text message with its coordinates, the same line
# the Telegram, WhatsApp and Zalo OA channels write, plus `metadata.location`. Filed as "other" it
# was never answered. Coordinates are looked for in everything naota-zalo hands over (flattened
# text, `attachment`, an older MCP's raw `content.params`). A number must end where its value ends
# ((?![\d.])), so a scaled 10776900 is refused rather than read as 10; a bare pair needs four
# decimals, so a price in a place name ("Kho 12.500, 30.000d") is not taken for coordinates.
_LAT_FIELD = re.compile(r'\blat(?:itude)?\\*"?\s*[:=]\s*\\*"?(-?\d{1,2}(?:\.\d+)?)(?![\d.])', re.I)
_LNG_FIELD = re.compile(
    r'\b(?:lng|lon|long|longitude)\\*"?\s*[:=]\s*\\*"?(-?\d{1,3}(?:\.\d+)?)(?![\d.])', re.I
)
_PAIR_RE = re.compile(
    r'(?:(?:[?&](?:q|query|ll|daddr|center)=|@)(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)'
    r'|(?:^|[\s(\[:])(-?\d{1,2}\.\d{4,})\s*,\s*(-?\d{1,3}\.\d{4,}))(?![\d.])'
)


def _pair_in(text: str) -> tuple | None:
    lat, lng = _LAT_FIELD.search(text), _LNG_FIELD.search(text)
    if lat and lng:
        return lat.group(1), lng.group(1)
    hit = _PAIR_RE.search(text)
    return (hit.group(1) or hit.group(3), hit.group(2) or hit.group(4)) if hit else None


def _coordinates(values: list[str]) -> tuple | None:
    for pair in filter(None, map(_pair_in, values)):
        north, east = float(pair[0]), float(pair[1])
        if abs(north) <= 90 and abs(east) <= 180 and (north, east) != (0, 0):
            return north, east
    return None


def location_of(msg: ZaloMsg) -> dict | None:
    """{'lat', 'lng', 'address'} of a shared location (lat/lng None when unreadable), else None."""
    if not isinstance(msg, dict):
        return None
    att = _attachment_of(msg)
    if 'location' not in _raw_type(msg) and 'location' not in str(att.get('type') or '').lower():
        return None
    content = _content_object(msg)
    params = content.get('params')
    plain = msg.get('text') if isinstance(msg.get('text'), str) else ''
    if isinstance(params, dict):
        params_text = json.dumps(params, ensure_ascii=False)
    else:
        params_text = str(params or '')
    others = {key: value for key, value in content.items() if key != 'params'}
    sources = [
        params_text,
        json.dumps(others, ensure_ascii=False),
        plain,
        str(att.get('url') or ''),
        str(att.get('description') or ''),
    ]
    coords = _coordinates([text for text in sources if text])
    address = ''
    for raw in (content.get('title'), content.get('description'), att.get('description'), plain):
        line = str(raw or '').strip()
        if line and not line.startswith('[') and not _first_url(line) and not _coordinates([line]):
            address = line
            break
    north, east = coords if coords else (None, None)
    return {'lat': north, 'lng': east, 'address': address}


def location_text(loc: dict) -> str:
    """`[location: <lat>, <lng> - <address>]` with whatever of it is known."""
    pieces = []
    if loc.get('lat') is not None:
        pieces.append(f"{loc['lat']}, {loc['lng']}")
    address = str(loc.get('address') or '')
    if address:
        pieces.append(address)
    return f"[location: {' - '.join(pieces)}]" if pieces else '[location]'


def _media_link(msg: ZaloMsg) -> str:
    """https link of the photo, clip or voice note of a message, or ''.

    naota-zalo normalizes media as `attachment: {type, url: content.href, description}`
    (`normalizeMessage`, src/mcp/message-normalize.js); a bare photo also carries its link as `text`.
    Without it the inbox and the bot only ever saw the caption."""
    att = _attachment_of(msg)
    for raw in (att.get('url'), msg.get('mediaUrl'), msg.get('url'), msg.get('text')):
        link = str(raw or '').strip()
        if link.startswith('https://'):
            return link
    return ''


def _feed_event(msg: ZaloMsg, msg_type: str, kind: str) -> dict | None:
    """The `event` object of a group feed entry of this type (or {}), None for anything else."""
    event = msg.get('event') if isinstance(msg.get('event'), dict) else {}
    if str(msg.get('type') or '').lower() != msg_type and event.get('kind') != kind:
        return None
    return event


def _join_event(msg: ZaloMsg) -> dict | None:
    """Someone joined the group (naota-zalo >= 1.1.0, `group.join` sent by the newcomer)."""
    event = _feed_event(msg, 'group.join', 'join')
    if event is None:
        return None
    return {
        'time': _seconds(event.get('time') or _raw_time(msg)),
        'added_by': str(event.get('addedBy') or ''),
        'added_by_me': bool(event.get('addedByMe')),
    }


def _join_request_event(msg: ZaloMsg) -> dict | None:
    """Someone asked to join a group that needs approval (naota-zalo >= 1.2.0)."""
    event = _feed_event(msg, 'group.join_request', 'join_request')
    if event is None:
        return None
    return {
        'time': _seconds(event.get('time') or _raw_time(msg)),
        'total_pending': event.get('totalPending'),
    }


# Set by `main` at start-up to tell the owner (bell inbox and Telegram). Left as None (tests, a bare
# run) nothing is announced; the events still land in the inbox.
NOTIFY_OWNER = None
JOIN_NOTICE_MAX_NAMES = 10


def _spawn(loop: asyncio.AbstractEventLoop, coro: Any) -> asyncio.Task:
    """Run `coro` on `loop`, holding a reference until it ends so it is not collected mid-way."""
    task = loop.create_task(coro)
    _VIEC.add(task)
    task.add_done_callback(_VIEC.discard)
    return task


def cau_bao_xin_vao(conn: Conn, chat_title: str, names: list[str]) -> str:
    """The owner's notice for one group: who asked to join, and how to answer."""
    named = [name for name in names if name]
    shown = named[:JOIN_NOTICE_MAX_NAMES]
    others = len(named) - len(shown)
    who = ', '.join(shown)
    if others > 0:
        who += localefmt.chu(f' và {others} người khác', f' and {others} more')
    group = chat_title or localefmt.chu('một nhóm', 'a group')
    account = conn.get('label') or 'Zalo'
    return localefmt.chu(
        f'Zalo ({account}): {who} đang xin vào nhóm "{group}". Nhắn Naota "duyệt" '
        f'hoặc "từ chối" để xử lý (tài khoản này phải là trưởng hoặc phó nhóm).',
        f'Zalo ({account}): {who} asked to join the group "{group}". Tell Naota "approve" '
        f'or "reject" to handle it (this account must be the group\'s owner or a deputy).',
    )


def _announce_join_requests(conn: Conn, by_group: dict[str, dict]) -> None:
    """One notice per group that got join requests in the batch just read."""
    loop = _running_loop() if by_group and NOTIFY_OWNER is not None else None
    for group in by_group.values() if loop is not None else ():
        notice = cau_bao_xin_vao(conn, group['ten'], group['nguoi'])
        _spawn(loop, NOTIFY_OWNER('', notice, kind='system', label='Zalo', source='zalo-group'))


def _reacted_text(target: dict) -> str:
    kind = str(target.get('message_type') or '')
    text = str(target.get('text') or '')
    if kind == 'image':
        return conversations.chu_thich_anh(text) or localefmt.chu('(ảnh)', '(photo)')
    if kind == 'reaction':
        return ''
    if kind and kind != 'text' and text.startswith('['):
        return f'({kind})'
    return text


def _reacted_side(target: dict, sender_id: str) -> str:
    author = str(target.get('sender_type') or '')
    if author in ('ai', 'human'):
        return 'ours'
    if author != 'customer':
        return ''
    if str(target.get('sender_id') or '') == str(sender_id or ''):
        return 'self'
    return str(target.get('sender_name') or '').strip() or 'self'


def _reaction_details(conn: Conn, msg: ZaloMsg, thread: ChatId, sender_id: str) -> dict:
    """A feed reaction (naota-zalo >= 1.7.0) -> `metadata.reaction`.

    The reacted message is looked up in the inbox so the line the judge and the Agent read says what
    was reacted to and whose it was: 'ours' (this account), 'self' (the reactor's own) or the
    member's name. A message the inbox never stored leaves `target_text` empty."""
    import bot_reaction as reactions

    raw = msg.get('reaction') if isinstance(msg.get('reaction'), dict) else {}
    name = str(raw.get('name') or '').strip().lower()
    target_id = str(raw.get('targetMsgId') or '').strip()
    target = conversations.tin_theo_id(KENH, conn['id'], thread, target_id) if target_id else {}
    return {
        'name': name,
        'emoji': str(raw.get('emoji') or '') or reactions.emoji_of(name),
        'code': str(raw.get('code') or ''),
        'removed': bool(raw.get('removed')),
        'target_msg_id': target_id,
        'target_cli_msg_id': str(raw.get('targetCliMsgId') or ''),
        'target_text': _reacted_text(target),
        'target_side': _reacted_side(target, sender_id),
    }


def _readable_quote(quote: Any) -> Any:
    """A quote from an end-to-end encrypted chat is ciphertext too: show the placeholder there."""
    if isinstance(quote, dict) and zalo_e2ee.is_ciphertext(quote.get('text')):
        return {**quote, 'text': zalo_e2ee.placeholder()}
    return quote


def _body_of(msg: ZaloMsg, card: dict | None, location: dict | None) -> str:
    if card:
        body: Any = link_card_text(card)
    elif location:
        body = location_text(location)
    else:
        body = _first(msg, 'text', 'content', 'msg', 'message', default='')
        if isinstance(body, dict):
            body = _first(body, 'text', 'title', 'description', 'href', default='')
    return strip_mention_markup(str(body or ''))


_PASSED_FIELDS = ('replyTo', 'mentions', 'mediaUrl', 'url', 'fileName', 'cliMsgId')
_MEDIA_FIELD = {'image': 'image_url', 'video': 'video_url', 'audio': 'audio_url'}


def chuan_hoa_tin(conn: Conn, msg: ZaloMsg, ten: dict[str, dict]) -> dict | None:
    """One `zalo_get_messages` item -> the store's common event; None when it names no chat."""
    if not isinstance(msg, dict):
        return None
    chat = _chat_id_of(msg)
    if not chat:
        return None
    row = ten.get(chat) or {}
    group = _is_group(msg, row)
    mine = _sent_by_account(msg)
    sender_id = _sender_id_of(msg)
    sender_name = _sender_name_of(msg) or ('' if group else str(row.get('name') or ''))
    card = link_card(msg)
    location = None if card else location_of(msg)
    kind = 'text' if card or location else _message_kind(msg)
    text = _body_of(msg, card, location)
    contact = _contact_card_of(msg)
    if contact is not None:
        # Plain text, so a merged turn keeps it and the bot sees the number ("other" is dropped).
        kind, text = 'text', _contact_card_line(contact)
    # End-to-end encrypted chats reach us as ciphertext only (`zalo_e2ee`): say so instead.
    sealed = kind == 'text' and zalo_e2ee.is_ciphertext(text)
    if sealed:
        text = zalo_e2ee.placeholder()
    if kind != 'text' and not text.strip():
        channel_name = conversations.KENH_NHAN[KENH]
        # The account's own photo (from the owner's phone) is not "the customer sent".
        if mine:
            text = f'[{channel_name}: gửi {kind}]'
        else:
            text = f'[{channel_name}: khách gửi {kind}]'
    joined = _join_event(msg) if group else None
    if joined is not None:
        who = sender_name or sender_id
        text = localefmt.chu(f'[{who} vừa vào nhóm]', f'[{who} joined the group]')
    asked = _join_request_event(msg) if group else None
    if asked is not None:
        who = sender_name or sender_id
        text = localefmt.chu(f'[{who} xin vào nhóm]', f'[{who} asked to join the group]')
    reaction = _reaction_details(conn, msg, chat, sender_id) if kind == 'reaction' else None
    if reaction is not None:
        import bot_reaction as reactions

        actor = localefmt.chu('Bên mình', 'We') if mine else (sender_name or sender_id)
        text = reactions.describe(actor, reaction)

    meta: dict[str, Any] = {}
    for field in _PASSED_FIELDS:
        value = msg.get(field)
        if value in (None, ''):
            continue
        meta[field] = _readable_quote(value) if field == 'replyTo' else value
    if reaction is not None:
        meta['reaction'] = reaction
    if card:
        meta['link_card'] = card
    if location:
        meta['location'] = location
    if sealed:
        meta['e2ee'] = True
    if _kind_unknown(msg, ten):
        meta['chua_ro_loai'] = True
    if joined is not None:
        meta['member_join'] = joined
    if asked is not None:
        meta['join_request'] = asked
    if kind == 'file':
        from zalo_attachments import normalize as normalize_attachment

        meta['attachment'] = normalize_attachment(msg)
    # Photo, clip or voice link: the bot looks at the photo, at the clip's frames, or listens.
    media_field = _MEDIA_FIELD.get(kind)
    if media_field and _media_link(msg):
        meta[media_field] = _media_link(msg)

    return {
        'channel': KENH,
        'account_id': conn['id'],
        'account_name': conn.get('label') or 'Zalo',
        'bot_id': '',
        'external_chat_id': chat,
        'chat_type': 'group' if group else 'private',
        'chat_title': str(row.get('name') or '') if group else '',
        # Sent by the account itself (the owner's phone): a real person, not a customer.
        'sender_type': 'human' if mine else 'customer',
        'sender_id': '' if mine else (sender_id or ('' if group else chat)),
        'sender_name': sender_name,
        'message_type': kind,
        'text': text,
        'external_message_id': str(_first(msg, 'id', 'msgId', 'message_id', default='') or ''),
        'created_at': _seconds(_raw_time(msg)),
        'metadata': meta,
    }


# ---------------------------------------------------------------------------------------------
# Importing old messages (the owner's "Import old messages" button)
# ---------------------------------------------------------------------------------------------
# Right after the first sign-in the inbox is empty although the phone holds a hundred chats.
# naota-zalo (1.1.0+) pulls about two weeks of history on every connect (Zalo's replay window) and
# keeps it searchable (`zalo_search_history`). The read loop never touches that store; importing
# is a separate, manual action with three rules:
#   1. A chat that already has messages only receives OLDER ones, placed above its first message
#      through `seq` (conversations.ORDER_KEY): their row ids are newer, so plain id order would
#      show them at the bottom. Gaps between stored messages are the catch-up's job (below).
#   2. Imported messages are never handed to the bot, never counted unread and never touch the
#      "owner typed by hand" clock: they are history, written to be read back.
#   3. A ceiling (NHAP_TOI_DA messages, NHAP_NGAY days) keeps a busy account from bloating the
#      store; groups still keep only `conversations.GIU_TIN_NHOM` recent messages.
NHAP_NGAY = 14
NHAP_TOI_DA = 5000
NHAP_TRANG = 200  # `zalo_search_history` accepts at most this `limit`
_DANG_NHAP: set = set()  # accounts being imported right now (a double click does not run twice)


async def _fetch_old_messages(conn: Conn, days: int) -> tuple[list[dict], bool, str | None]:
    """(messages, ceiling hit, error) from naota-zalo's history store, newest pages last."""
    since_ms = int((time.time() - days * 86400) * 1000)
    found: list[dict] = []
    before = None
    while True:
        query: dict[str, Any] = {'since': since_ms, 'limit': NHAP_TRANG}
        if before:
            query['before'] = before
        try:
            page = await _goi(conn, 'zalo_search_history', query)
        except Exception as err:
            # Pages already fetched are still worth importing; only a failure up front is reported.
            return (found, False, None) if found else ([], False, str(err)[:200])
        batch = (page.get('messages') if isinstance(page, dict) else None) or []
        found.extend(item for item in batch if isinstance(item, dict))
        if len(found) >= NHAP_TOI_DA:
            return found, True, None
        before = page.get('cursor') if isinstance(page, dict) else None
        if not (isinstance(page, dict) and page.get('hasMore') and before and batch):
            return found, False, None


def _store_old_chat(account: AccountId, chat: ChatId, events: list[dict]) -> int:
    """Write one chat's imported messages (rule 1 above); returns how many were new."""
    events.sort(key=lambda ev: float(ev.get('created_at') or 0))
    head = conversations.first_order(KENH, account, chat)
    if head is not None:
        events = [ev for ev in events if float(ev.get('created_at') or 0) < head['at']]
    total = len(events)
    written = 0
    for position, ev in enumerate(events):
        if head is None:
            result = conversations.ghi_su_kien(ev, dem_chua_doc=False)
        else:
            # Oldest first, each one step closer to the chat's first stored message.
            order = head['key'] - (total - position)
            result = conversations.ghi_su_kien(ev, dem_chua_doc=False, late=True, seq=order)
        if result.get('ok') and not result.get('trung'):
            written += 1
    return written


async def nhap_lich_su(conn_id: AccountId, days: int = NHAP_NGAY) -> dict:
    """Bring the old messages naota-zalo kept (`days` days, at most NHAP_TOI_DA) into the inbox.

    Returns {'ok', 'so_tin', 'so_cuoc_chat', 'het_tran'} or {'ok': False, 'loi'}."""
    account = str(conn_id or '')
    conn = ket_noi_theo_id(account)
    if not conn:
        gone = localefmt.chu(
            'Tài khoản Zalo này không còn ở trang Kết nối (hoặc đang tắt).',
            'This Zalo account is no longer on the Connections page (or is off).',
        )
        return {'ok': False, 'loi': gone}
    if account in _DANG_NHAP:
        busy = localefmt.chu(
            'Đang nhập tin cũ cho tài khoản này, chờ chút rồi xem lại Hộp thư.',
            'Old messages are already being imported for this account.',
        )
        return {'ok': False, 'loi': busy}
    _DANG_NHAP.add(account)
    try:
        days = max(1, min(int(days or NHAP_NGAY), 30))
        found, capped, error = await _fetch_old_messages(conn, days)
        if error is not None:
            failure = localefmt.chu(
                f'naota-zalo không trả được tin cũ: {error}. '
                'Bản naota-zalo cần từ 1.1.0 trở lên.',
                f'naota-zalo could not return old messages: {error}. '
                'naota-zalo 1.1.0 or newer is needed.',
            )
            return {'ok': False, 'loi': failure}
        if not found:
            return {'ok': True, 'so_tin': 0, 'so_cuoc_chat': 0, 'het_tran': False}
        names = await _nap_ten(conn, {})
        per_chat: dict[str, list[dict]] = {}
        for item in found:
            ev = chuan_hoa_tin(conn, item, names)
            if not ev or not ev.get('external_message_id'):
                continue
            ev['metadata'] = {**(ev.get('metadata') or {}), 'lich_su': True}
            per_chat.setdefault(ev['external_chat_id'], []).append(ev)
        stored = chats = 0
        for chat, events in per_chat.items():
            added = _store_old_chat(account, chat, events)
            if added:
                stored += added
                chats += 1
        return {'ok': True, 'so_tin': stored, 'so_cuoc_chat': chats, 'het_tran': capped}
    finally:
        _DANG_NHAP.discard(account)


# ---------------------------------------------------------------------------------------------
# Catching up from the history file (private chats)
# ---------------------------------------------------------------------------------------------
# A private chat once stopped in the inbox at 09:28 while the phone went on to 09:53: the messages
# reached naota-zalo's history but never its live buffer, the only thing the read loop sees.
# naota-zalo files every message in its history first, and also refills it from Zalo's replay after
# a reconnect, while the live feed only replays an outage it noticed.
# Driven by a signal, not by a schedule. naota-zalo (1.5.0+) appends each filed message to
# `<HOME>/.zalo-agent-cli/history.jsonl` and nothing else writes there, so after each read the
# loop only stats that file: unchanged costs one stat call, no MCP call, no query. When it grew,
# its private-chat lines wait in `history_pending`; once old enough only their ids are looked up
# in the inbox and the missing ones written. A silent chat is never looked at.
# Rules:
#   1. Private chats only (a group keeps GIU_TIN_NHOM messages; a trimmed one would come back).
#   2. A line waits RECONCILE_MIN_AGE seconds and is released only by a read that emptied the
#      buffer: a message still travelling through the live feed must arrive there, where the bot
#      gets it.
#   3. A recovered message is never handed to the bot (it is late; the owner sees it unread).
#      The owner's own recovered message still counts as typing by hand.
#   4. The account's own message is skipped when the inbox holds the same words from the bot or
#      the owner around that time (written before Zalo named it), and that row receives the id.
#      A long answer leaves as several messages but is ONE row keeping its first part's id, so a
#      later part is skipped when it lies inside a stored message of the account; so is an echo
#      the live feed already recognised (`_echo_id_seen`) or one the bot just sent (`_own_echo`).
#   5. Stickers and lone emoji stay out, as in the live feed (naota-zalo `ThreadFilter`).
#   6. A message from before this server started reading the account is written only when the
#      inbox holds an older message of that chat (a hole), so switching an account on never pulls
#      hours of old chats in through here. Nothing older than RECONCILE_WINDOW is written.
RECONCILE_WINDOW = 2 * 3600
RECONCILE_MIN_AGE = 90
OWN_MATCH_WINDOW_S = 600  # rule 4 looks this far either side of the message's time
RECONCILE_PART_MIN = 8  # rule 4: shortest text matched as a part of a longer stored message
_HISTORY_REL = ('.zalo-agent-cli', 'history.jsonl')
_HISTORY_CHUNK = 4 * 1024 * 1024  # bytes read per look at most; a large replay takes several looks
_HISTORY_TAIL_BYTES = 512 * 1024  # bytes looked at after a start or a rewrite of the file
_PENDING_CAP = 5000
_ONLY_EMOJI = re.compile(r'^[\s\U0001F000-\U0001FAFF\u2600-\u27bf\ufe0f\u200d]*$')


def history_path(conn: Conn) -> str:
    """naota-zalo's history file for this connection (its session HOME, else the user's home)."""
    env = (conn or {}).get('env') or {}
    home = str(env.get('HOME') or '') or os.path.expanduser('~')
    return os.path.join(home, *_HISTORY_REL)


def _private_in_history(msg: ZaloMsg, names: dict) -> bool:
    declared = str(_first(msg, 'threadType', 'thread_type', default='') or '').strip().lower()
    if declared:
        return declared in ('dm', '0', 'user', 'private')
    entry = (names or {}).get(_chat_id_of(msg)) or {}
    return str(entry.get('type') or '').lower() == 'dm'


def _worth_recovering(ev: Event) -> bool:
    """Rule 5: the noise the live feed drops anyway."""
    text = str(ev.get('text') or '')
    noise = ev.get('message_type') in ('sticker', 'reaction')
    return not noise and (not text or len(text) >= 3 or not _ONLY_EMOJI.match(text))


def _same_sentence(first: str, second: str) -> bool:
    """Equal, or one begins like the other: Zalo may trim or alter the end of a long message."""
    return first == second or second.startswith(first[:80]) or first.startswith(second[:80])


def _own_already_stored(conn_id: AccountId, ev: Event) -> bool:
    """Rule 4: the inbox already holds these words of the account near that time, whole or as a
    strict part of a longer message."""
    echo = _chuan(ev.get('text'))
    if not echo:
        return False
    at = float(ev.get('created_at') or time.time())
    window = (at - OWN_MATCH_WINDOW_S, at + OWN_MATCH_WINDOW_S)
    rows = conversations.own_messages_between(KENH, conn_id, ev['external_chat_id'], *window)
    # A row Zalo already named is another message, even with the same words.
    unnamed = (row for row in rows if not str(row.get('external_message_id') or ''))
    for row in unnamed:
        sent = _chuan(row.get('text'))
        if sent and _same_sentence(echo, sent):
            conversations.set_message_id(int(row['id']), str(ev.get('external_message_id') or ''))
            return True
    # A later part of an answer sent in pieces (`channels.zalo_personal.gui`): its row holds the
    # whole answer. Only a strict part counts, so the same words sent again stay their own message.
    wholes = [_chuan(row.get('text')) for row in rows] if len(echo) >= RECONCILE_PART_MIN else []
    return any(len(whole) > len(echo) and (echo in whole or echo[:80] in whole) for whole in wholes)


def _parse_lines(raw: bytes, names: dict, oldest_ms: int) -> list[dict]:
    """Private-chat messages among some complete history lines, none older than `oldest_ms`."""
    parsed = (_json_or(line) for line in raw.split(b'\n') if line.strip())
    return [
        item
        for item in parsed
        if isinstance(item, dict)
        and item.get('msgId') not in (None, '')
        and _private_in_history(item, names)
        and float(item.get('timestamp') or 0) >= oldest_ms
    ]


def _read_new_history(path: str, size: int, offset: int | None) -> tuple[bytes, int]:
    """(complete new lines, offset after them). Without an offset only the file's tail is read."""
    with open(path, 'rb') as fh:
        if offset is None:
            # First look in this lifetime, or naota-zalo compacted the file: only the tail matters,
            # what the inbox already has is filtered out later by id.
            start = max(0, size - _HISTORY_TAIL_BYTES)
            fh.seek(start)
            chunk = fh.read(size - start)
            if start:
                chunk = chunk.split(b'\n', 1)[1] if b'\n' in chunk else b''
            return chunk, size
        fh.seek(offset)
        chunk = fh.read(min(size - offset, _HISTORY_CHUNK))
        end = chunk.rfind(b'\n')
        # A line still being written waits for the next look.
        chunk = chunk[: end + 1] if end >= 0 else b''
        return chunk, offset + len(chunk)


def watch_history(conn: Conn, now: Moment = None) -> int:
    """The signal: queue the private-chat messages naota-zalo appended to its history file since
    the last look; returns how many. One stat call when nothing changed. Never raises."""
    now = _clock(now)
    state = _TT.setdefault(str(conn['id']), {})
    path = history_path(conn)
    try:
        info = os.stat(path)
    except OSError:
        return 0  # nothing filed yet, or naota-zalo older than 1.5.0
    size, ident = info.st_size, (info.st_dev, info.st_ino)
    offset = state.get('history_off')
    same_file = offset is not None and ident == state.get('history_id')
    if same_file and size == offset:
        return 0  # the usual case
    try:
        chunk, size = _read_new_history(
            path, size, offset if same_file and size >= offset else None
        )
    except OSError as err:
        print(f"[zalo-personal {conn.get('label')}] history file: {err}", file=sys.stderr)
        return 0
    state['history_off'], state['history_id'] = size, ident
    found = _parse_lines(chunk, state.get('ten') or {}, int((now - RECONCILE_WINDOW) * 1000))
    queue = state.setdefault('history_pending', [])
    queue.extend((now, item) for item in found)
    overflow = len(queue) - _PENDING_CAP
    if overflow > 0:
        del queue[:overflow]
    return len(found)


def _recoverable_by_chat(conn: Conn, messages: list[dict], names: dict, oldest: float) -> dict:
    grouped: dict[str, list[tuple]] = {}
    private = (m for m in messages if isinstance(m, dict) and _private_in_history(m, names))
    for item in private:
        ev = chuan_hoa_tin(conn, item, names)
        keep = (
            ev
            and ev.get('external_message_id')
            and ev['chat_type'] == 'private'
            and float(ev.get('created_at') or 0) >= oldest
            and _worth_recovering(ev)
        )
        if keep:
            grouped.setdefault(ev['external_chat_id'], []).append((ev, item))
    return grouped


def _recover_chat(account: AccountId, chat: ChatId, pairs: list[tuple], first_read: float) -> int:
    ids = [ev['external_message_id'] for ev, _item in pairs]
    known = conversations.known_message_ids(KENH, account, chat, ids)
    pairs.sort(key=lambda pair: float(pair[0].get('created_at') or 0))
    oldest_stored = None
    written = 0
    for ev, item in pairs:
        msg_id = ev['external_message_id']
        if known is not None and msg_id in known:
            continue
        if _echo_id_seen(account, chat, msg_id):
            continue  # rule 4: the live feed already took it for the bot's echo
        at = float(ev.get('created_at') or 0)
        if at < first_read:
            if oldest_stored is None:
                oldest_stored = conversations.first_message_at(KENH, account, chat) or float('inf')
            if at < oldest_stored:
                continue  # rule 6
        own = ev['sender_type'] == 'human'
        if own:
            # Rule 4, both checks on purpose: the first spends what the bot remembers sending, the
            # second gives the stored row its id. Only a message that is neither is typing by hand.
            echo = _own_echo(account, ev, item, blind=False)
            if _own_already_stored(account, ev) or echo:
                continue
        # An own message Naota sent with a Zalo tool is its own work, not the owner typing.
        by_naota = own and zalo_sent_ledger.take(account, ev)
        marks = zalo_sent_ledger.MARK if by_naota else {}
        ev['metadata'] = {**(ev.get('metadata') or {}), 'recovered': True, **marks}
        result = conversations.ghi_su_kien(ev, late=True)
        if not result.get('ok') or result.get('trung'):
            continue
        written += 1
        if known is None:
            known = set()
        known.add(msg_id)
        if own and not by_naota:
            key = (account, chat)
            _TAY[key] = max(float(_TAY.get(key) or 0), at)
    return written


def catch_up(conn: Conn, messages: list[dict], now: Moment = None) -> int:
    """Write the private-chat messages among `messages` (history shape) the inbox lacks; returns
    how many were written."""
    now = _clock(now)
    account = str(conn['id'])
    state = _TT.setdefault(account, {})
    names = state.get('ten') or {}
    grouped = _recoverable_by_chat(conn, messages, names, now - RECONCILE_WINDOW)
    first_read = float(state.get('first_read') or now)
    written = 0
    for chat, pairs in grouped.items():
        written += _recover_chat(account, chat, pairs, first_read)
    if written:
        print(
            f"[zalo-personal {conn.get('label')}] recovered {written} private message(s) "
            'from the history',
            file=sys.stderr,
        )
    state['recovered'] = int(state.get('recovered') or 0) + written
    return written


@_never_raises('history catch-up')
def _history_turn(conn: Conn, state: dict, now: Moment = None) -> None:
    """After a good read: look at the history file, then release the queued lines that are old
    enough, but only when that read emptied the buffer (rule 2). Never raises."""
    now = _clock(now)
    watch_history(conn, now)
    queue = state.get('history_pending')
    if queue and state.get('drained', True):
        ripe = [item for seen, item in queue if now - seen >= RECONCILE_MIN_AGE]
        if ripe:
            state['history_pending'] = [pair for pair in queue if now - pair[0] < RECONCILE_MIN_AGE]
            catch_up(conn, ripe, now)


# ---------------------------------------------------------------------------------------------
# The read loop
# ---------------------------------------------------------------------------------------------
def _epoch(conn: Conn) -> int:
    """Number of the live MCP session of this connection, 0 when there is none
    (`mcp_client.pool.epoch`)."""
    with contextlib.suppress(Exception):
        import mcp_client as pool_module

        return int(pool_module.pool.epoch(pool_module._conn_spec(conn)) or 0)
    return 0


async def _nap_ten(conn: Conn, tt: dict, cuong_buc: bool = False) -> dict[str, dict]:
    """The thread table, chat id -> {name, type}, asked again after NAMES_TTL_S; on a failure the
    old table stays.

    `cuong_buc` asks at once although the table is still fresh (at most once per
    THU_LAI_TEN_GIAY): a message came from a chat the table does not know (a group just joined, a
    new customer). The kind comes from `threadType` ("group" | "dm" | "unknown", the real key of
    MCP 1.6.2), else from `type` (the shape in the mcp-guide docs)."""
    table = tt.get('ten')
    if table is not None:
        age = time.time() - float(tt.get('ten_ts') or 0)
        forced = cuong_buc and age >= THU_LAI_TEN_GIAY
        if age < NAMES_TTL_S and not forced:
            return table
    # Counts real asks; Windows clocks step ~15 ms, so a timestamp could not tell two asks apart.
    tt['ten_lan'] = int(tt.get('ten_lan') or 0) + 1
    try:
        reply = await _goi(conn, 'zalo_list_threads', {'limit': 200})
        rows = reply.get('threads') if isinstance(reply, dict) else reply
        merged: dict[str, dict] = dict(tt.get('ten') or {})
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            chat = str(_first(row, 'threadId', 'id', default='') or '')
            if not chat:
                continue
            merged[chat] = {
                'name': str(row.get('name') or '')[:120],
                'type': str(row.get('threadType') or row.get('type') or ''),
            }
        if len(merged) > THREAD_TABLE_MAX:
            merged = dict(list(merged.items())[-THREAD_TABLE_MAX:])
        tt['ten'], tt['ten_ts'] = merged, time.time()
        _push_group_titles(conn, merged)
    except Exception as err:
        tt['ten_ts'] = time.time()  # a failing MCP is not asked again at once
        if tt.get('ten') is None:
            tt['ten'] = {}
        print(f"[zalo-personal {conn.get('label')}] list_threads: {err}", file=sys.stderr)
    return tt['ten']


@_never_raises('group names')
def _push_group_titles(conn: Conn, table: dict[str, dict]) -> None:
    """Carry group names from the thread table to the inbox right away, so a group renamed on Zalo
    is renamed in Naota even while nobody writes in it. Never raises."""
    titles = {
        chat: str(row.get('name') or '')
        for chat, row in (table or {}).items()
        if isinstance(row, dict) and str(row.get('type') or '').lower() == 'group'
    }
    if titles:
        conversations.sync_group_titles(KENH, str(conn.get('id') or ''), titles)


def note_thread_name(conn_id: AccountId, thread_id: ChatId, name: str) -> None:
    """Naota renamed group `thread_id` on Zalo: update the thread table at once, so the next
    message there is not read as Zalo still using the old name."""
    state = _TT.get(str(conn_id))
    if not state or not isinstance(state.get('ten'), dict):
        return None
    entry = dict(state['ten'].get(str(thread_id)) or {'type': 'group'})
    entry['name'] = str(name or '')[:120]
    state['ten'][str(thread_id)] = entry


def note_alias(conn_id: AccountId, user_id: str, alias: str) -> None:
    """Naota set a friend alias on Zalo: keep the last list read in step until the next read."""
    state = _TT.get(str(conn_id))
    if state and isinstance(state.get('aliases'), dict):
        state['aliases'][str(user_id)] = str(alias or '')


def _alias_items(data: Any) -> Any:
    return (data or {}).get('items') if isinstance(data, dict) else data


def parse_alias_page(data: Any) -> list[tuple]:
    """[(user id, alias)] from one `friend alias-list --json` reply (zca-js `getAliasList`)."""
    entries = [entry for entry in _alias_items(data) or [] if isinstance(entry, dict)]
    pairs = (
        (str(e.get('userId') or e.get('uid') or '').strip(), str(e.get('alias') or '').strip())
        for e in entries
    )
    return [(uid, nickname) for uid, nickname in pairs if uid and nickname]


async def read_aliases(conn: Conn) -> dict[str, str] | None:
    """Every friend alias of the account, {user id: alias}; None when Zalo could not be read.
    Never a partial list: a missing alias means "removed" to `conversations.sync_aliases`."""
    import zalo_cli as cli

    home = cli.home_of(conn)
    if not home:
        return None
    aliases: dict[str, str] = {}
    for page in range(1, ALIAS_PAGES_MAX + 1):
        ok, data, err = await cli.run_cli(
            {'home': home},
            ['friend', 'alias-list'],
            options=['-c', str(ALIAS_PAGE_SIZE), '-p', str(page)],
            timeout=60,
        )
        if not ok:
            print(f"[zalo-personal {conn.get('label')}] alias-list: {err}", file=sys.stderr)
            return None
        aliases.update(parse_alias_page(data))
        if len(_alias_items(data) or []) < ALIAS_PAGE_SIZE:
            break
    return aliases


@_never_raises('aliases')
async def _alias_turn(conn: Conn, state: dict, now: Moment = None) -> None:
    """Every ALIAS_TTL seconds: read the friend aliases and rename private chats whose alias
    changed on Zalo. A person's messages carry their own display name, never the nickname the owner
    gave them, so this list is the only way that nickname reaches Naota. Never raises."""
    now = _clock(now)
    if now < float(state.get('alias_due') or 0):
        return None
    state['alias_due'] = now + ALIAS_RETRY
    aliases = await read_aliases(conn)
    if aliases is not None:
        state['aliases'], state['alias_due'] = aliases, now + ALIAS_TTL
        account = str(conn.get('id') or '')
        await asyncio.to_thread(conversations.sync_aliases, KENH, account, aliases)


def _start_alias_turn(conn: Conn, state: dict, now: Moment = None) -> None:
    """Start `_alias_turn` beside the loop when due: a CLI run takes seconds (a minute on a slow
    machine) and the loop reading every account must not wait for it."""
    now = _clock(now)
    if 'alias_due' not in state:
        state['alias_due'] = now + ALIAS_FIRST
        return None
    running = state.get('alias_task')
    if running is not None and not running.done():
        return None
    if now < float(state.get('alias_due') or 0):
        return None
    state['alias_task'] = asyncio.create_task(_alias_turn(conn, state, now))


async def _fill_one_name(account: AccountId, uid: str, retries: dict) -> None:
    import conversation_actions as actions

    found = await actions.profile(
        {
            'channel': KENH,
            'channel_account_id': f'{KENH}:{account}',
            'external_chat_id': uid,
            'chat_type': 'private',
        }
    )
    name = str(found.get('name') or '').strip()
    if found.get('ok') and name and name not in (uid, '?'):
        await asyncio.to_thread(conversations.set_customer_name, KENH, account, uid, name)
        retries.pop(uid, None)


@_never_raises('missing names')
async def _fill_missing_names(conn: Conn, state: dict, now: float) -> None:
    """Ask Zalo for the names of private chats that have none in the inbox (including chats the
    owner opened). Tried again on the next pass when it fails."""
    account = str(conn['id'])
    retries = {
        uid: until for uid, until in state.get('missing_name_retries', {}).items() if until > now
    }
    state['missing_name_retries'] = retries
    nameless = await asyncio.to_thread(
        conversations.nameless_customers,
        KENH,
        account,
        NAMELESS_BATCH,
        private_only=True,
        exclude=tuple(retries),
    )
    for uid in nameless:
        retries[uid] = now + NAMELESS_RETRY_S
        # One closed profile must not block the other chats.
        await _never_raises('profile')(_fill_one_name)(account, uid, retries)


def _maybe_fill_missing_names(conn: Conn, state: dict, now: float) -> None:
    if now < state.get('missing_name_due', 0):
        return None
    state['missing_name_due'] = now + NAMELESS_EVERY_S
    running = state.get('missing_name_task')
    if running is None or running.done():
        state['missing_name_task'] = asyncio.create_task(_fill_missing_names(conn, state, now))


async def _refresh_names_for_strangers(conn: Conn, state: dict, batch: list, names: dict) -> dict:
    """Refresh the thread table at once when a message comes from a chat it does not know.

    Otherwise a group just joined has no title until the next refresh and the inbox names it after
    its first speaker. A chat still unknown after a refresh is left alone for
    UNKNOWN_CHAT_RETRY_S, instead of costing a `zalo_list_threads` call every tick."""
    now = _clock()
    tried = state.setdefault('da_thu_ten', {})
    unknown = [
        chat
        for chat in {_chat_id_of(item) for item in batch}
        if chat and chat not in names and now - float(tried.get(chat, 0)) > UNKNOWN_CHAT_RETRY_S
    ]
    if not unknown:
        return names
    asks_before = state.get('ten_lan')
    names = await _nap_ten(conn, state, cuong_buc=True)
    if state.get('ten_lan') == asks_before:
        return names  # held back by the minimum gap: nothing was really asked
    for chat in unknown:
        tried[chat] = now
    if len(tried) > THREAD_TABLE_MAX:
        for chat in list(tried)[: THREAD_TABLE_MAX // 2]:
            tried.pop(chat, None)
    return names


def _file_reaction(conn: Conn, ev: Event) -> str | None:
    """Store a reaction as it is. The account's own is the bot's when the bot just put it, else the
    owner's; a customer's goes to the bot like a message (whether it deserves anything is the
    judge's call). A reaction taken back is only recorded."""
    if ev['sender_type'] == 'human':
        reaction = (ev.get('metadata') or {}).get('reaction')
        bot = _take_bot_reaction(conn['id'], ev['external_chat_id'], reaction)
        if bot is not None:
            ev = dict(ev, sender_type='ai', sender_name=bot)
    result = conversations.ghi_su_kien(ev)
    if not result.get('ok'):
        return None
    if result.get('trung'):
        return 'dup'
    taken_back = ((ev.get('metadata') or {}).get('reaction') or {}).get('removed')
    if ev['sender_type'] == 'customer' and not taken_back:
        _giao_cho_bot(conn, ev)
    return 'new'


def _note_own_message(conn: Conn, ev: Event) -> None:
    """A message the account sent that is not an echo of the bot: Naota's tool work, or the owner."""
    account, chat = conn['id'], ev['external_chat_id']
    if zalo_sent_ledger.take(account, ev):
        # Sent by Naota itself with a Zalo tool (a schedule, a report, an admin chat turn): kept and
        # marked as Naota's work; the bot on duty neither steps aside nor drops what it holds.
        ev['metadata'] = {**(ev.get('metadata') or {}), **zalo_sent_ledger.MARK}
        return None
    _TAY[(account, chat)] = float(ev.get('created_at') or time.time())
    # The owner stepped in: what the customer typed meanwhile is the owner's now. This holds even
    # with a 0-minute yield, which means "do not go quiet", not "repeat what I just answered".
    _GOM.pop((account, chat), None)
    bo_cho_chu(account, chat)
    _note_staff_question(account, ev)


def _file_message(conn: Conn, ev: Event, item: dict, join_asks: dict) -> str | None:
    """Store one non-reaction message and route it. Returns 'new', 'dup' or None (not stored)."""
    account, chat = conn['id'], ev['external_chat_id']
    if ev['sender_type'] == 'human':
        _hoc_danh_tinh(account, item)
        if _own_echo(account, ev, item):
            return 'dup'  # the bot's own words coming back: already written by the bot
        _note_own_message(conn, ev)
    elif _la_tieng_vong(account, chat, ev['text'], ECHO_MIN_CHARS):
        # The MCP's documented shape has no "mine" flag, so the bot's sentence may come back as a
        # customer's. Only long texts count: a customer saying "ok" right after the bot is normal.
        attach_echo_id(account, ev)
        return 'dup'
    result = conversations.ghi_su_kien(ev)
    if not result.get('ok'):
        return None
    if result.get('trung'):
        return 'dup'
    if (ev.get('metadata') or {}).get('join_request'):
        # Approving members is the owner's decision: tell the owner, never the bot.
        group = join_asks.setdefault(chat, {'ten': ev.get('chat_title') or '', 'nguoi': []})
        group['nguoi'].append(ev.get('sender_name') or ev.get('sender_id') or '')
    else:
        _giao_cho_bot(conn, ev)
    return 'new'


def _ghi_lo(conn: Conn, tin: list, ten: dict) -> tuple:
    """Store one batch and hand fresh customer messages to the bot. Returns (new, duplicate)."""
    tally = {'new': 0, 'dup': 0}
    join_asks: dict[str, dict] = {}
    for ev, item in ((chuan_hoa_tin(conn, raw, ten), raw) for raw in tin):
        if ev and ev.get('message_type') == 'reaction':
            outcome = _file_reaction(conn, ev)
        elif ev:
            outcome = _file_message(conn, ev, item, join_asks)
        else:
            outcome = None
        if outcome:
            tally[outcome] += 1
    _announce_join_requests(conn, join_asks)
    return tally['new'], tally['dup']


@_never_raises('open question not noted')
def _note_staff_question(conn_id: AccountId, ev: Event) -> None:
    """The owner typed into a chat: when it asks someone something, the bot on duty remembers that
    the person's next message answers it (`chatbot_runtime.PolicyHooks.staff_wrote`)."""
    policy = getattr(_BOTS.get(str(conn_id)), 'policy', None)
    if policy is not None and hasattr(policy, 'staff_wrote'):
        policy.staff_wrote(ev)


def _cursor_number(value: Any) -> int | None:
    """The MCP's read position is a whole number. Anything else (the docs show "cursor_abc") is
    None: guessing at a position is worse than reading from the start."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


async def _fetch_messages(conn: Conn, since: int) -> tuple[dict, int]:
    """One `zalo_get_messages` page from position `since`; returns (reply, position used)."""
    session = _epoch(conn)
    query: dict[str, Any] = {'limit': LIMIT}
    if since:
        query['since'] = since
    reply = await _goi(conn, 'zalo_get_messages', query)
    if since and _epoch(conn) != session:
        # The MCP session was rebuilt during the call: the old position means nothing to the new
        # buffer, so read it from the start (the store drops what it already has).
        since = 0
        reply = await _goi(conn, 'zalo_get_messages', {'limit': LIMIT})
    if not isinstance(reply, dict):
        reply = {'messages': reply if isinstance(reply, list) else []}
    return reply, since


async def _names_for(conn: Conn, state: dict, batch: list) -> dict:
    if not batch:
        return state.get('ten') or {}
    names = await _nap_ten(conn, state)
    return await _refresh_names_for_strangers(conn, state, batch, names)


async def doc_mot_lan(conn: Conn) -> dict:
    """One read of one account. Returns {'moi': n, 'trung': n} or raises.

    `zalo_get_messages` takes `since` (a whole number, the buffer's global sequence) and `limit`,
    and answers oldest first with `cursor` and `hasMore`. The sequence restarts at 1 whenever the
    MCP process starts, so the position is kept in memory and used only while the session that
    issued it is alive (`_epoch`)."""
    state = _TT.setdefault(conn['id'], {})
    started = time.time()  # whatever arrived before this moment is covered by this read
    fresh = dup = 0
    since = 0
    if state.get('since') and state.get('ep') and state['ep'] == _epoch(conn):
        since = int(state['since'])
    # False when the page cap ends the read with messages still waiting in the buffer.
    drained = False
    for _page in range(PAGES_PER_PASS):
        reply, since = await _fetch_messages(conn, since)
        batch = reply.get('messages') or []
        names = await _names_for(conn, state, batch)
        added, repeated = _ghi_lo(conn, batch, names)
        fresh += added
        dup += repeated
        cursor = _cursor_number(reply.get('cursor'))
        if cursor is None:
            cursor = _cursor_number(reply.get('nextCursor'))
        if cursor is None:
            state['since'], state['ep'] = 0, 0  # an unreadable position: start over next time
            drained = True
            break
        state['since'], state['ep'] = cursor, _epoch(conn)
        if not (reply.get('hasMore') and batch and cursor > since):
            drained = True
            break
        since = cursor
    state['drained'] = drained
    state.setdefault('first_read', started)
    state['lan_cuoi'] = time.time()
    state['loi'] = ''
    state['so_tin'] = int(state.get('so_tin') or 0) + fresh
    # Released only after a successful read: it just confirmed nothing new came before `started`,
    # neither from the customer (waiting to finish) nor from the owner (asked to answer).
    xa_hang_cho(conn['id'], started)
    xa_cho_chu(conn['id'], started)
    return {'moi': fresh, 'trung': dup}


# naota-zalo prints "Not logged in" when its stored sign-in stopped working (autoLogin hides why).
_SIGNED_OUT = re.compile(
    r'not logged in|auto-login failed|re-login retry failed|re-login failed', re.I
)
SIGNED_OUT_BELL_GAP_S = 6 * 3600
# Fatal naota-zalo errors (src/commands/mcp.js) the owner can fix, told in plain words.
_KNOWN_FAILURES = (
    (
        re.compile(r'duplicate zalo web session', re.I),
        'Zalo đã ngắt phiên của Naota vì tài khoản này vừa được mở ở nơi khác: '
        'Zalo Web trên trình duyệt (chat.zalo.me) hoặc một máy Naota khác cũng đăng nhập '
        'tài khoản này. Mỗi tài khoản chỉ giữ được một phiên như vậy. '
        'Đóng nơi kia đi; Naota tự nối lại sau khoảng 2 phút.',
        "Zalo closed Naota's session because this account was just opened somewhere else: "
        'Zalo Web in a browser (chat.zalo.me) or another Naota machine signed in to the same '
        'account. An account keeps only one such session. '
        'Close the other one; Naota reconnects by itself in about 2 minutes.',
    ),
    (
        _SIGNED_OUT,
        'Phiên đăng nhập Zalo của tài khoản này đã hết hạn hoặc bị đăng xuất, '
        'cần đăng nhập lại. Vào trang Kết nối, bấm Kết nối lại trên thẻ Zalo này '
        'rồi quét mã QR bằng đúng nick đó: kết nối và bot được giữ nguyên.',
        "This account's Zalo sign-in has expired or was signed out, "
        'so you need to sign in again. On the Connections page, click Reconnect on this Zalo '
        'card and scan the QR code with the same account: the connection and its bot '
        'stay as they are.',
    ),
)
_CONFIG_LINE_RE = re.compile(r'\[mcp\] Config loaded: \{.*?\}\s*(\|\s*)?')


def mo_ta_loi(raw: str, cap: int = 300) -> str:
    """The failure line shown on the bot card and the Connections page.

    The start-up line "[mcp] Config loaded: {...}" used to fill the 300 characters kept, so the
    real reason printed after it (an evicted session, a lost sign-in) was cut away. Failures the
    owner can fix are told in plain words; anything else loses the config line and keeps its
    TAIL, where the process says why it stopped."""
    text = str(raw or '')
    for pattern, vi, en in _KNOWN_FAILURES:
        if pattern.search(text):
            return localefmt.chu(vi, en)
    text = _CONFIG_LINE_RE.sub('', text).strip()
    if len(text) <= cap:
        return text
    return '...' + text[-(cap - 3) :]


def _remembered_time(state: dict, field: str, store_key: str, reload_falsy: bool = False) -> float:
    """A notice time kept in the inbox store as well, so a restart does not ring again at once."""
    current = state.get(field)
    if current is None or (reload_falsy and not current):
        stored = conversations.doc_trang_thai(store_key, '0') or 0
        current = state[field] = _number_or(stored, 0.0)
    return current


def _signed_out_bell_time(conn: Conn) -> float:
    """When the owner was last told this account is signed out."""
    account = str(conn.get('id') or '')
    state = _TT.setdefault(account, {})
    return _remembered_time(state, 'signed_out_bell', f'zalo_signed_out_bell:{account}')


@_never_raises('signed-out notice')
def _ring_signed_out(conn: Conn, raw: str) -> None:
    """A read that failed because the account is signed out: the bot hears nothing until someone
    signs in again, so tell the owner, once per SIGNED_OUT_BELL_GAP_S while it lasts."""
    signed_out = NOTIFY_OWNER is not None and _SIGNED_OUT.search(str(raw or ''))
    if not signed_out or _clock() - _signed_out_bell_time(conn) < SIGNED_OUT_BELL_GAP_S:
        return None
    account = str(conn.get('id') or '')
    rung_at = _TT[account]['signed_out_bell'] = _clock()
    conversations.ghi_trang_thai(f'zalo_signed_out_bell:{account}', str(rung_at))
    notice = f"Zalo ({conn.get('label') or 'Zalo'}): {mo_ta_loi(raw)}"
    _spawn(
        asyncio.get_running_loop(),
        NOTIFY_OWNER('', notice, kind='system', label='Zalo', source='zalo'),
    )


@_never_raises('signed-out notice')
def _clear_signed_out(conn: Conn) -> None:
    """A good read: the next sign-out rings at once instead of after the gap."""
    if _signed_out_bell_time(conn):
        account = str(conn.get('id') or '')
        _TT[account]['signed_out_bell'] = 0.0
        conversations.ghi_trang_thai(f'zalo_signed_out_bell:{account}', '0')


def _next_turn(account: AccountId, now: float) -> float:
    # A little under one tick, so a loop that sleeps exactly one tick finds the account due.
    return now + min(NHIP, _nhip_cua(account)) * 0.9


async def _serve_account(conn: Conn) -> None:
    """One account's share of a loop pass: read it when it is due, or do its quiet chores."""
    account = conn['id']
    state = _TT.setdefault(account, {})
    now = _clock()
    if now < float(state.get('nghi_toi') or 0):
        return None
    # The loop may wake more often than NHIP (another account is busy): an account that is not
    # due yet is left alone, so one lively chat does not multiply every account's MCP calls.
    if now < float(state.get('doc_toi') or 0):
        return None
    # Live push: an account whose naota-zalo pushes is read only when a wake-up waits. `take` runs
    # before the read, so a wake-up that lands during the read is still pending afterwards.
    woken = zalo_push.take(account)
    if not woken and push_active(account):
        await _idle_turn(conn, state, now)
        state['doc_toi'] = _next_turn(account, now)
        return None
    try:
        await doc_mot_lan(conn)
    except asyncio.CancelledError:
        raise
    except Exception as err:
        state['loi'] = mo_ta_loi(f'{type(err).__name__}: {err}')
        state['nghi_toi'] = time.time() + ERROR_REST_S
        print(f"[zalo-personal {conn.get('label')}] {state['loi']}", file=sys.stderr)
        _ring_signed_out(conn, str(err))
    else:
        _clear_signed_out(conn)
        _nhan_loi_moi(conn)
        # Off the event loop: up to a few MB of history parsed and missed messages written to
        # SQLite. On the loop it once froze every request for 1.19 s on the owner's VPS.
        await asyncio.to_thread(_history_turn, conn, state)
        _start_alias_turn(conn, state)
        _maybe_fill_missing_names(conn, state, time.time())
    _soi_tranh_phien(conn)
    # A wake-up that came during this read is served on the next pass without waiting. The gap
    # never exceeds NHIP, so an account that pushed and then lost its process is seen again
    # within a tick (it is no longer "pushing", and the read restarts naota-zalo).
    state['doc_toi'] = 0 if zalo_push.pending(account) else _next_turn(account, now)


async def _one_pass() -> float | None:
    """Serve every account that is on; returns how long the loop may sleep (None: until woken)."""
    # A bot on duty needs the messages even when recording is off for its account.
    wanted = {account for account, on in _cau_hinh().items() if on} | set(_BOTS)
    conns = _ket_noi() if wanted else []
    for conn in [c for c in conns if c['id'] in wanted]:
        if not _stop:
            await _serve_account(conn)
    return _loop_wait(conns, wanted)


async def _vong() -> None:
    print('[zalo-personal] read loop started', file=sys.stderr)
    while not _stop:
        if _WAKE_EVENT is not None:
            # Cleared before the pass: a wake() from now on ends the sleep that follows it.
            _WAKE_EVENT.clear()
        try:
            pause = await _one_pass()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            print(f'[zalo-personal loop] {type(err).__name__}: {err}', file=sys.stderr)
            pause = NHIP  # a broken pass is retried on the plain tick, never left asleep
        await _doze(pause)
    print('[zalo-personal] read loop stopped', file=sys.stderr)


# ---------------------------------------------------------------------------------------------
# Live push: read when naota-zalo announces a message (see zalo_push.py)
# ---------------------------------------------------------------------------------------------
_WAKE_EVENT: asyncio.Event | None = None  # set by wake(), awaited between two passes
_EVENT_LOOP: asyncio.AbstractEventLoop | None = None  # the loop the reader runs on (set in start)


def wake() -> None:
    """Make the read loop run a pass now. Safe from any thread, and before the loop exists.

    With live push the loop does not tick while there is nothing to do, so whatever gives it work
    calls this: a wake-up from naota-zalo, an MCP process that ended, a turn put on hold, a bot
    taking or leaving its post, an account switched on, a connection saved."""
    event, loop = _WAKE_EVENT, _EVENT_LOOP
    if event is None or loop is None:
        return None
    if _running_loop() is loop:
        event.set()
    else:
        with contextlib.suppress(RuntimeError):  # that loop is closed: nobody is waiting
            loop.call_soon_threadsafe(event.set)


def _on_mcp_exit(key: Any) -> None:
    """A stdio MCP process ended (mcp_client.STDIO_EXIT_LISTENERS). For one of our accounts, read
    now: the read starts naota-zalo again and picks up what Zalo replays."""
    account = str(key or '')
    if account and (account in _TT or account in _BOTS):
        _TT.setdefault(account, {})['doc_toi'] = 0
        wake()


def _account_wait(account: AccountId, state: dict, now: float) -> float | None:
    """How long one account lets the loop sleep; None when only an event can give it work."""
    rest_until = float(state.get('nghi_toi') or 0)
    if rest_until > now:
        return rest_until - now  # a failed account is retried when its rest ends
    if zalo_push.pending(account):
        return 0.0
    if not push_active(account):
        return float(_nhip_cua(account))  # no push (older naota-zalo, not started): the old timer
    if any(key[0] == account for key in _GOM):
        return float(NHIP_NHANH)
    if any(key[0] == account for key in _CHO_CHU) or state.get('history_pending'):
        return float(NHIP)
    # Names changed on Zalo (aliases, group names) come back even in silence, but never before
    # the account's own next turn: a due beat must not spin the loop until then.
    next_turn = float(state.get('doc_toi') or 0)
    beats = [
        max(1.0, max(float(state[field]), next_turn) - now)
        for field in ('alias_due', 'missing_name_due')
        if state.get(field)
    ]
    return min(beats) if beats else None


def _loop_wait(conns: list[dict], on_ids: set, now: Moment = None) -> float | None:
    """How long the loop may sleep after a pass; None means until `wake()`.

    A pushing account needs no tick: a message, a dead process and a settings change each wake
    the loop. It gets a short tick only while a turn of its own is on hold (released by time, not
    by an event) or a history check is queued."""
    now = _clock(now)
    waits = []
    for account in [c['id'] for c in conns if c['id'] in on_ids]:
        wait = _account_wait(account, _TT.get(account) or {}, now)
        if wait == 0.0:
            return 0.0
        waits += [] if wait is None else [wait]
    return min(waits, default=None)


@_never_raises('push state', fallback=False)
def push_active(conn_id: AccountId) -> bool:
    """This account's naota-zalo pushes: a wake-up came from the MCP session alive right now.
    False for an older naota-zalo, a dead process (the next pass restarts it) or push switched
    off; unsure means "read on the timer", as before live push."""
    import mcp_client as pool_module

    account = str(conn_id or '')
    pool = pool_module.pool
    alive = bool(pool.session_pid(account))
    return alive and zalo_push.active(account, int(pool.epoch({'key': account}) or 0))


def on_push(conn_id: AccountId, body: dict) -> dict:
    """A wake-up from naota-zalo for one connection (POST /zalo/push, checked there).

    Unknown or disabled connections are answered ok so naota-zalo stops retrying, and nothing is
    recorded for them."""
    account = str(conn_id or '').strip()
    conn = ket_noi_theo_id(account) if account else None
    if conn is None:
        return {'ok': True, 'known': False}
    zalo_push.note(account, body, _epoch(conn))
    _TT.setdefault(account, {})['doc_toi'] = 0
    wake()
    return {'ok': True, 'known': True}


async def _doze(seconds: float | None) -> None:
    """Sleep `seconds` or until `wake()` (None: until `wake()` only). The event was cleared at the
    START of the pass, so a wake() that came during it returns at once: nothing is lost."""
    global _WAKE_EVENT
    if _WAKE_EVENT is None:
        _WAKE_EVENT = asyncio.Event()
    if seconds is None:
        await _WAKE_EVENT.wait()
        return None
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(_WAKE_EVENT.wait(), timeout=max(0.05, float(seconds)))


@_never_raises('idle pass')
async def _idle_turn(conn: Conn, tt: dict, now: float) -> None:
    """A pass over a pushing account with no wake-up waiting: the side chores of a read, without
    calling naota-zalo. No wake-up since the last read means no message since then, which is what
    releasing a held turn needs to know."""
    account = conn['id']
    xa_hang_cho(account, now)
    xa_cho_chu(account, now)
    if tt.get('history_pending'):
        await asyncio.to_thread(_history_turn, conn, tt)
    _maybe_fill_missing_names(conn, tt, now)
    alias_due = tt.get('alias_due')
    if alias_due and now >= float(alias_due):
        await _nap_ten(conn, tt)  # group names on the same quiet beat (NAMES_TTL_S: one call)
    _start_alias_turn(conn, tt, now)
    _soi_tranh_phien(conn)


# ---------------------------------------------------------------------------------------------
# Another session evicting ours
# ---------------------------------------------------------------------------------------------
# Zalo keeps ONE live socket per account. With a second session of the same account up (an old
# `mcp start` left behind, Zalo Web in a browser, another Naota or Claude client) ours is evicted
# right after every re-login and naota-zalo backs off for minutes. Reading still "works", so the
# bot card stayed green while the bot heard only a few seconds after each reconnect. naota-zalo
# logs each close as "Connection closed (code: N). Re-login in Ss... (reconnect #R, rapid #K)";
# K counts closes before the link was stable, so K >= RIVAL_RAPID_CLOSES means a rival.
RIVAL_RAPID_CLOSES = 3
EVICTED_SHOWN_S = 900  # the bot card says "evicted" this long after the last rapid close
RIVAL_BELL_GAP_S = 6 * 3600
_CLOSE_LINE_RE = re.compile(r'reconnect #(\d+), rapid #(\d+)')
_THRASH_HANDLED: dict[str, tuple] = {}  # conn_id -> (session pid, last reconnect number handled)


def thrash_of(lines: list[str]) -> tuple | None:
    """(reconnect number, rapid count) of the newest close line in a stderr tail, or None."""
    for line in reversed(lines or []):
        found = _CLOSE_LINE_RE.search(str(line))
        if found:
            return int(found.group(1)), int(found.group(2))
    return None


def _rival_notice(conn: Conn, killed: list) -> str:
    account = conn.get('label') or 'Zalo'
    cleaned = ''
    if killed:
        cleaned = localefmt.chu(
            f' Naota đã tắt {len(killed)} bản Zalo cũ còn chạy trên máy này.',
            f' Naota stopped {len(killed)} old Zalo copy(ies) still running on this machine.',
        )
    return localefmt.chu(
        f'Zalo ({account}) đang bị một phiên khác của cùng nick giành kết nối: '
        'bot chỉ nghe được tin vài giây sau mỗi lần nối lại, '
        f'tin tag và tin nhắn riêng ở giữa bị lỡ.{cleaned} Nếu vẫn tiếp diễn: '
        'đóng Zalo Web (chat.zalo.me) của nick này trên mọi trình duyệt, '
        'tắt Naota hoặc Claude khác đang dùng cùng nick, rồi bấm Kiểm tra ở trang Kết nối.',
        f'Zalo ({account}) is being evicted by another session of the same account: '
        'the bot only hears messages for a few seconds after each reconnect, '
        f'and tags and private messages in between are missed.{cleaned} If it goes on: '
        'close Zalo Web (chat.zalo.me) for this account in every browser, '
        'stop any other Naota or Claude client using it, then click Check on the Connections page.',
    )


def _soi_tranh_phien(conn: Conn) -> None:
    """After each read: a new rapid close in the MCP log means another session holds the account.
    Kill any other `mcp start` on the same HOME here, mark the bot card, tell the owner (at most
    every RIVAL_BELL_GAP_S)."""
    try:
        import mcp_client as pool_module
        import mcp_orphans as orphans

        account = str(conn.get('id') or '')
        pid = pool_module.pool.session_pid(account)
        latest = thrash_of(pool_module.pool.stderr_lines(account)) if pid else None
        if not latest:
            return None
        reconnect, rapid = latest
        seen_pid, seen_reconnect = _THRASH_HANDLED.get(account, (0, 0))
        if pid == seen_pid and reconnect <= seen_reconnect:
            return  # handled already (or the log went back)
        _THRASH_HANDLED[account] = (pid, reconnect)
        if rapid < RIVAL_RAPID_CLOSES:
            return None
        state = _TT.setdefault(account, {})
        state['tranh_phien'] = time.time()
        home = str((conn.get('env') or {}).get('HOME') or '')
        killed = orphans.reap_same_home(home, keep_pgids=(pid,)) if home else []
        print(
            f"[zalo-personal {conn.get('label')}] another session keeps evicting this one "
            f'(reconnect #{reconnect}, rapid #{rapid}); killed {len(killed)} local copy(ies)',
            file=sys.stderr,
        )
        store_key = f'zalo_thrash_bell:{account}'
        last_bell = _remembered_time(state, 'tranh_phien_bao', store_key, reload_falsy=True)
        if NOTIFY_OWNER is None or time.time() - float(last_bell or 0) < RIVAL_BELL_GAP_S:
            return None
        state['tranh_phien_bao'] = time.time()
        conversations.ghi_trang_thai(store_key, str(state['tranh_phien_bao']))
        notice = _rival_notice(conn, killed)
        _spawn(
            asyncio.get_running_loop(),
            NOTIFY_OWNER('', notice, kind='system', label='Zalo', source='zalo'),
        )
    except Exception as err:  # noqa: BLE001 - the watch must never cost a read
        print(
            f"[zalo-personal {conn.get('label')}] thrash watch: {type(err).__name__}: {err}",
            file=sys.stderr,
        )


def evicted_recently(conn_id: AccountId) -> bool:
    """Another session evicted this connection within EVICTED_SHOWN_S (see `_soi_tranh_phien`)."""
    state = _TT.get(str(conn_id or '')) or {}
    return time.time() - float(state.get('tranh_phien') or 0) < EVICTED_SHOWN_S


@_never_raises('friend intake')
def _nhan_loi_moi(conn: Conn) -> None:
    """Friend-request intake (`zalo_friend_intake`): start a round in its own task when due. Never
    awaited here, so a slow Zalo cannot pause reading or the release of held turns."""
    import zalo_friend_intake as intake

    intake.start_round(conn)


def start() -> bool:
    """Start the read loop unless it runs. With no account switched on it still runs lightly
    (reading settings each tick), so a switch flipped in the inbox works without a restart."""
    global _task, _stop, _WAKE_EVENT, _EVENT_LOOP
    if _task is not None and not _task.done():
        return True
    loop = _running_loop()
    if loop is None:
        return False
    _stop = False
    # An Event belongs to the event loop that first waits on it: a new one per loop lifetime.
    _WAKE_EVENT, _EVENT_LOOP = asyncio.Event(), loop
    _listen_for_exits()
    _listen_for_saves()
    _task = loop.create_task(_vong())
    return True


@_never_raises('exit listener not set')
def _listen_for_exits() -> None:
    """Have the MCP pool call `_on_mcp_exit` when a stdio process ends (registered once)."""
    import mcp_client as pool_module

    listeners = pool_module.STDIO_EXIT_LISTENERS
    if _on_mcp_exit not in listeners:
        listeners.append(_on_mcp_exit)


@_never_raises('connection listener not set')
def _listen_for_saves() -> None:
    """Have the Connections page wake the loop when a connection is saved (registered once)."""
    import mcp_store as connections_store

    hooks = connections_store.ON_SAVE
    if wake not in hooks:
        hooks.append(wake)


# The Zalo connection can restart without replaying an own message, so a self id that a real group
# echo confirmed is kept on disk for a while. Never the bot's name, never a guessed tag target.
_SELF_ID_PATH = cfgmod.STATE_DIR / 'zalo-personal-self-ids.json'
_SELF_UID_MAX_AGE = 30 * 86400
_UID_RE = re.compile(r'[0-9]{4,30}')


def _read_self_uids() -> dict:
    with contextlib.suppress(OSError, ValueError, TypeError):
        small = _SELF_ID_PATH.stat().st_size <= 65536
        data = json.loads(_SELF_ID_PATH.read_text(encoding='utf-8')) if small else {}
        return data if isinstance(data, dict) else {}
    return {}


def _cached_self_uid(conn_id: AccountId) -> str:
    entry = _read_self_uids().get(str(conn_id))
    if not isinstance(entry, dict):
        return ''
    uid = str(entry.get('uid') or '')
    stamp = entry.get('ts')
    if not _UID_RE.fullmatch(uid) or not isinstance(stamp, (int, float)):
        return ''
    return uid if 0 <= time.time() - stamp <= _SELF_UID_MAX_AGE else ''


def _store_self_uid(conn_id: AccountId, uid: str) -> None:
    """Keep a Zalo id only after a real outgoing group echo confirmed it ('' forgets it)."""
    if uid and not _UID_RE.fullmatch(uid):
        return None
    known = _read_self_uids()
    key = str(conn_id)
    if uid:
        old = known.get(key)
        stamp = old.get('ts') if isinstance(old, dict) else None
        if (
            isinstance(stamp, (int, float))
            and old.get('uid') == uid
            and 0 <= time.time() - stamp < 86400
        ):
            return  # confirmed less than a day ago: spare the disk
        known[key] = {'uid': uid, 'ts': time.time()}
    else:
        known.pop(key, None)
    staging = ''
    try:
        _SELF_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle, staging = tempfile.mkstemp(prefix='.zalo-self-', dir=str(_SELF_ID_PATH.parent))
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(known, out)
        os.replace(staging, _SELF_ID_PATH)
    except OSError:
        pass  # a read-only state folder must not stop the message loop
    finally:
        if staging:
            with contextlib.suppress(OSError):
                os.unlink(staging)


def stop() -> None:
    global _task, _stop
    _stop = True
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
    for state in _TT.values():
        lookup = state.pop('missing_name_task', None)
        if lookup is not None:
            lookup.cancel()
    with contextlib.suppress(Exception):
        import zalo_friend_intake

        zalo_friend_intake.cancel_all()


def trang_thai() -> dict:
    return {
        'dang_chay': bool(_task and not _task.done()),
        'nhip': NHIP,
        'nhip_nhanh': NHIP_NHANH,
        'cho_khach_im': CHO_KHACH_IM,
        'cho_chu_tra_loi': CHO_CHU_TRA_LOI,
        'tai_khoan': tai_khoan(),
    }


# ---------------------------------------------------------------------------------------------
# The bot on duty
# ---------------------------------------------------------------------------------------------
# The read loop is the ONLY reader of an account (one position, never two readers). A dedicated
# bot does not read; it registers here and gets each fresh customer message once it is stored.
# The guards against the bot writing nonsense under the owner's name live in
# `channels.zalo_personal.Transport.xu_ly` and in the constants below.
TUOI_TOI_DA = 180  # seconds; an older message is never answered (the buffer may hold yesterday's)
TAY_IM = 600  # seconds the bot keeps quiet in a chat after the owner typed there by hand
ECHO_TTL = 900  # seconds what the bot sent is remembered, to recognise its echo
ECHO_MIN_CHARS = 25  # a customer message shorter than this is never taken for an echo
NHUONG_GIAY = 20  # seconds the bot waits before answering an untagged group message (self-judge
# mode); if someone types by hand from this account meanwhile, the bot yields

_BOTS: dict[str, Any] = {}  # conn_id -> the Transport on duty
_DA_GUI: dict[tuple, list] = {}  # (conn_id, chat) -> [(time, normalized text)] the bot sent
_DA_GUI_ANH: dict[tuple, list] = {}  # (conn_id, chat) -> [time of each image the bot sent]
_LINK_ECHOES: dict[tuple, list] = {}  # (conn_id, chat) -> [(time, link)] cards the bot sent
_TAY: dict[tuple, float] = {}  # (conn_id, chat) -> last time the owner typed there by hand
# The customer's latest photo in a PRIVATE chat, shown again with the next text turns. A teacher
# sent a photo of homework, then "check xem đúng chưa"; the bot asked who she was, and once she
# answered the photo was a message back, so the bot said it could not read it. Groups have their
# own mechanism (the judge and `_nho_anh_tron`).
ANH_RIENG_GIAY = 600  # seconds a private photo still rides along with later text turns
_ANH_RIENG: dict[tuple, tuple] = {}  # (conn_id, chat) -> (time, link)
_VIDEO_RIENG: dict[tuple, tuple] = {}  # (conn_id, chat) -> (time, link, message id)
_VIEC: set = set()  # running tasks, referenced so they are not collected mid-way
_GOM: dict[tuple, dict] = {}  # (conn_id, chat) -> {'evs', 'cuoi'}: waiting for the customer
_NONG: dict[str, float] = {}  # conn_id -> last private customer message (fast reading)
_SEQ: dict[tuple, int] = {}  # (conn_id, chat) -> private customer messages with words seen
_BO_DO: dict[tuple, dict] = {}  # (conn_id, chat) -> {'texts', 'n', 'luc'} of answers dropped
_ID_MINH: dict[str, dict] = {}  # conn_id -> {'uid', 'ten'} of the account itself, learned
_ID_MINH_NAP = False


def _trim(store: dict) -> None:
    """Rough cap for the in-memory per-chat records: past 500 keys the 250 oldest go (forgetting
    one echo is better than growing forever)."""
    if len(store) > 500:
        for key in list(store)[:250]:
            store.pop(key, None)


def _recent(entries: list, now: float) -> list:
    """Entries (time first) younger than ECHO_TTL."""
    return [entry for entry in entries if now - entry[0] < ECHO_TTL]


def _put_or_drop(store: dict, key: tuple, entries: list) -> None:
    if entries:
        store[key] = entries
    else:
        store.pop(key, None)


def _still_fresh(store: dict, key: tuple, now: float | None) -> tuple:
    """The entry under `key` while younger than ANH_RIENG_GIAY, else () (and it is dropped)."""
    entry = store.get(key)
    if not entry:
        return ()
    if _clock(now) - entry[0] > ANH_RIENG_GIAY:
        store.pop(key, None)
        return ()
    return entry


def nho_anh_rieng(conn_id: AccountId, thread: ChatId, url: str, now: Moment = None) -> None:
    if not url:
        return None
    _ANH_RIENG[_chat_key(conn_id, thread)] = (_clock(now), url)
    _trim(_ANH_RIENG)


def remember_private_video(
    conn_id: AccountId, thread: ChatId, url: str, msg_id: str = '', now: Moment = None
) -> None:
    """The private chat's latest clip rides along with the customer's next messages for
    ANH_RIENG_GIAY, like a photo ("anh xem hỗ trợ em với" right after a clip is about it).
    Frames are cached per link, so nothing is downloaded twice."""
    if not url:
        return None
    stamp = _clock(now)
    _VIDEO_RIENG[_chat_key(conn_id, thread)] = (stamp, url, str(msg_id or ''))
    _trim(_VIDEO_RIENG)


def recent_private_video(conn_id: AccountId, thread: ChatId, now: Moment = None) -> tuple:
    """(time, link, message id) of the customer's latest clip in this private chat, or ()."""
    return _still_fresh(_VIDEO_RIENG, _chat_key(conn_id, thread), now)


def anh_rieng_gan_day(conn_id: AccountId, thread: ChatId, now: Moment = None) -> tuple:
    """(time, link) of the customer's latest photo in this private chat, or ()."""
    return _still_fresh(_ANH_RIENG, _chat_key(conn_id, thread), now)


def _identity_file() -> Path:
    return Path(cfgmod.STATE_DIR) / 'zalo_self.json'


def _read_identities() -> None:
    """Load the learned identities from disk, once per process.

    They used to live in memory only: after a restart an account that had not sent anything yet
    did not know its own Zalo name, so a group tag "@<Zalo name>" matched nothing (connection
    labels are usually named differently) and the bot stayed silent."""
    global _ID_MINH_NAP
    if _ID_MINH_NAP:
        return None
    _ID_MINH_NAP = True
    try:
        path = _identity_file()
        saved = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    except Exception as err:  # noqa: BLE001 - a broken file: learn again from messages
        print(
            f'[zalo-personal] reading learned identity failed: {type(err).__name__}',
            file=sys.stderr,
        )
        return None
    if not isinstance(saved, dict):
        return None
    for account, entry in saved.items():
        account = str(account)
        if not isinstance(entry, dict) or account in _ID_MINH:
            continue
        learned: dict = {}
        uid = str(entry.get('uid') or '').strip()
        if uid:
            learned['uid'], learned['_da_thay'] = uid, {uid}
        name = str(entry.get('ten') or '').strip()
        if name:
            learned['ten'] = name
        if learned:
            _ID_MINH[account] = learned


@_never_raises('saving identity')
def _write_identities() -> None:
    """Persist what was learned; on failure the copy in memory is still used."""
    snapshot = {
        account: {field: entry[field] for field in ('uid', 'ten') if entry.get(field)}
        for account, entry in _ID_MINH.items()
    }
    target = _identity_file()
    staging = target.with_suffix('.tmp')
    staging.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding='utf-8')
    staging.replace(target)


def identity(conn_id: AccountId) -> dict:
    """{'uid', 'ten'} learned for account `conn_id` (read from disk after a restart)."""
    _read_identities()
    return _ID_MINH.get(str(conn_id)) or {}


def _signed_in_account(conn_id: AccountId) -> tuple:
    """(uid, display name) the connection is signed in as, from the CLI's `accounts.json` in its
    session folder; ('', '') unless that folder holds exactly one account.

    The identity learned from echoes is empty after a restart and stays empty for a bot that has
    not spoken in a group yet, so a real tag of the bot read as someone else's. The session folder
    records who signed in, which is not a guess. A connection without a folder of its own (the
    user's home, maybe several accounts) is not used."""
    try:
        import zalo_cli as cli
        import zalo_login as login

        home = cli.home_of(ket_noi_theo_id(conn_id))
        registry = login._registry(home) if home else {}
    except Exception as err:  # noqa: BLE001 - unreadable just means unknown, as before
        print(
            f'[zalo-personal {conn_id}] own account registry: {type(err).__name__}: {err}',
            file=sys.stderr,
        )
        return '', ''
    if len(registry) != 1:
        return '', ''
    uid, name = next(iter(registry.items()))
    return (uid, name) if _UID_RE.fullmatch(uid) else ('', '')


def _hoc_danh_tinh(conn_id: AccountId, msg: ZaloMsg) -> None:
    """Learn the account's own Zalo id and name from a message it sent.

    Needed to tell whether a group message tags it (`mentions` carry ids, a tag in the text only a
    display name). A wrong id is worse than none: `Transport.xu_ly` ignores every message carrying
    it, so if a private echo's `from` were the OTHER person's id, that customer would be abandoned.
    Two guards: an id equal to the chat id is not ours, and the id is trusted only while every
    own message gives the same one."""
    uid = _sender_id_of(msg)
    chat = _chat_id_of(msg)
    name = _sender_name_of(msg)
    _read_identities()
    me = _ID_MINH.setdefault(str(conn_id), {})
    before = (me.get('uid'), me.get('ten'))
    if uid and uid != chat:
        seen = me.setdefault('_da_thay', set())
        seen.add(uid)
        me['uid'] = uid if len(seen) == 1 else ''
        # A private echo may report the other person as sender: only a numeric id seen on a group
        # echo flagged isSelf is cached on disk.
        if msg.get('isSelf') is True and str(msg.get('threadType') or '') in ('1', 'group'):
            _store_self_uid(conn_id, me['uid'])
    if name:
        me['ten'] = name
    if (me.get('uid'), me.get('ten')) != before:
        _write_identities()


def _name_key(value: Any) -> str:
    import chatbot_grounding as grounding

    return ' '.join(grounding._bo_dau(str(value or '')).lower().split())


def _as_list(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    return [] if value in (None, '') else [value]


def _known_self(conn_id: AccountId) -> dict:
    """The account's own identity, recovered after a restart from the disk cache or, failing that,
    from the session folder (only when it agrees with the ids echoes showed)."""
    me = identity(conn_id)
    if not me.get('uid') and not me.get('_da_thay'):
        cached = _cached_self_uid(conn_id)
        if cached:
            me = _ID_MINH.setdefault(str(conn_id), {})
            me['uid'], me['_da_thay'] = cached, {cached}
    if me.get('uid'):
        return me
    reg_uid, reg_name = _signed_in_account(conn_id)
    seen = me.get('_da_thay') or set()
    if reg_uid and (not seen or reg_uid in seen):
        me = _ID_MINH.setdefault(str(conn_id), {})
        me['uid'] = reg_uid
        me.setdefault('_da_thay', set()).add(reg_uid)
        if reg_name and not me.get('ten'):
            me['ten'] = reg_name
    return me


_REPLY_UID_KEYS = ('uid', 'uidFrom', 'senderId', 'from', 'idTo', 'userId')


def _is_tagged(ev: Event, meta: dict, names: set, uid: str) -> bool:
    text = _name_key(ev.get('text'))
    if any(re.search('@' + re.escape(name) + r'(?!\w)', text) for name in names):
        return True
    if not uid:
        return False
    for mention in _as_list(meta.get('mentions')):
        who = (
            _first(mention, 'uid', 'id', 'userId', default='')
            if isinstance(mention, dict)
            else mention
        )
        if str(who).strip() == uid:
            return True
    return False


def _is_reply_to_me(meta: dict, names: set, uid: str) -> bool:
    quote = meta.get('replyTo')
    if not isinstance(quote, dict):
        return False
    if uid and any(str(quote.get(key) or '').strip() == uid for key in _REPLY_UID_KEYS):
        return True
    author = _name_key(_first(quote, 'senderName', 'dName', 'name', 'fromName', default=''))
    return bool(author) and author in names


def nhan_dien_goi(conn_id: AccountId, ev: Event, ten_khac=()) -> tuple:
    """(tagged, replied to) for a group message, as seen by account `conn_id`.

    Three ways in, since the group shape of `zalo_get_messages` was never checked on a real group:
    "@Name" in the text (the connection label and the learned display name), `mentions` holding the
    account's id, or `replyTo` pointing at one of its messages. The Agent's name is NOT used:
    "@Lan" in a group usually means a member called Lan. Missed calls are still caught by the
    self-judge mode when the question is about the documents."""
    me = _known_self(conn_id)
    uid = str(me.get('uid') or '').strip()
    names = {_name_key(name) for name in [*(ten_khac or ()), me.get('ten')] if name}
    names.discard('')
    meta = ev.get('metadata') or {}
    return _is_tagged(ev, meta, names, uid), _is_reply_to_me(meta, names, uid)


def _https_in(mapping: dict, keys: tuple) -> str:
    for key in keys:
        link = str(mapping.get(key) or '').strip()
        if link.startswith('https://'):
            return link
    return ''


def _photo_in_quote(quote: dict) -> str:
    """A photo link the quote itself carries, or ''. naota-zalo 1.4 gives `replyTo` only
    {senderId, senderName, text, msgId}; for a quoted photo Zalo may serialize the photo payload in
    `text`. Plain text is never read as a link: a quoted line holding a URL is not a photo."""
    found = _https_in(quote, ('imageUrl', 'image_url', 'mediaUrl'))
    for raw in (quote.get('attachment'), quote.get('attach'), quote.get('text')):
        if found:
            break
        serialized = isinstance(raw, str) and raw.strip().startswith('{')
        payload = _json_or(raw) if serialized else raw
        if isinstance(payload, dict):
            found = _https_in(payload, ('url', 'href', 'hdUrl', 'normalUrl', 'thumb'))
    return found


def _quoted_row(conn_id: AccountId, thread: ChatId, quote: dict) -> dict:
    """The inbox row of the quoted message, found by Zalo's global id ({} when unknown)."""
    msg_id = str(_first(quote, 'msgId', 'globalMsgId', 'id', default='') or '').strip()
    if not msg_id:
        return {}
    return conversations.tin_theo_id(KENH, str(conn_id), str(thread), msg_id)


def anh_duoc_quote(conn_id: AccountId, thread: ChatId, md: dict) -> str:
    """Link of the photo a message quotes, or ''.

    Someone in a group quoted a product photo and tagged the bot to look at it; the bot got only
    the words. The quote names the photo's message (`replyTo.msgId`, the id it was stored under),
    so the stored row gives the link; a link inside the quote covers a photo sent before Naota
    started reading this account."""
    quote = (md or {}).get('replyTo')
    if not isinstance(quote, dict):
        return ''
    stored = _quoted_row(conn_id, thread, quote)
    if stored.get('message_type') == 'image':
        link = str((stored.get('metadata') or {}).get('image_url') or '').strip()
        if link.startswith('https://'):
            return link
    return _photo_in_quote(quote)


# Files in a group: a PDF sent to a group and a tag of the bot right after it ("read this") got
# "I cannot read PDFs", since a file nobody addressed to the bot is never downloaded. Like bare
# photos, the file (only its link) is remembered and handed to the sender's next message that calls
# the bot; a message QUOTING a file gets that file.
BARE_FILE_TTL = 600  # seconds a bare group file waits for its sender to call the bot
BARE_FILE_KEEP = 3  # newest files kept per sender
_BARE_FILES: dict[tuple, list] = {}  # (account, chat, sender) -> [(time, attachment)]


def remember_bare_file(
    conn_id: AccountId, thread: ChatId, sender: str, att, ts: float | None = None
) -> None:
    if (
        not sender
        or not isinstance(att, dict)
        or not str(att.get('url') or '').startswith('https://')
    ):
        return None
    now = _clock()
    key = (str(conn_id), str(thread), str(sender))
    kept = [entry for entry in _BARE_FILES.get(key, []) if now - entry[0] < BARE_FILE_TTL]
    kept.append((float(ts or now), dict(att)))
    _BARE_FILES[key] = kept[-BARE_FILE_KEEP:]
    _trim(_BARE_FILES)


def take_bare_files(conn_id: AccountId, thread: ChatId, sender: str, now: Moment = None) -> list:
    """The sender's recent bare files in this group, oldest first, used up."""
    now = _clock(now)
    stash = _BARE_FILES.pop((str(conn_id), str(thread), str(sender)), [])
    return [att for when, att in stash if now - when < BARE_FILE_TTL]


# A file sent before the call still reaches it when it came from someone else, after
# BARE_FILE_TTL, or before a restart: the bot already sees its name in the group context, so the
# newest files among the group's stored messages (the same window as that context) are fetched,
# each handed to the bot once.
GROUP_LOOKBACK = 30  # messages looked through: the group context the bot sees (`ngu_canh_nhom`)
HISTORY_FILE_TTL = 3600  # seconds; an older file is only read when a message quotes it
_HANDED_FILES: dict[tuple, list] = {}  # (account, chat) -> links already handed to the bot


def mark_files_given(conn_id: AccountId, thread: ChatId, files: list) -> None:
    key = _chat_key(conn_id, thread)
    links = [str(att.get('url') or '') for att in files if isinstance(att, dict)]
    _HANDED_FILES[key] = (_HANDED_FILES.get(key, []) + links)[-100:]
    _trim(_HANDED_FILES)


# A call reaches into the group's history for files only when it talks about one: an unrelated
# "@bot what time do you open?" should not pull other members' files into its turn.
_FILE_TERMS = (
    'file',
    'tệp',
    'tep',
    'tài liệu',
    'tai lieu',
    'pdf',
    'docx?',
    'word',
    'excel',
    'xlsx?',
    'csv',
    'pptx?',
    'slide',
    'hợp đồng',
    'hop dong',
    'báo giá',
    'bao gia',
    'văn bản',
    'van ban',
    'đính kèm',
    'dinh kem',
    'attachment',
    'document',
)
_FILE_WORDS = re.compile(r'(?<!\w)(' + '|'.join(_FILE_TERMS) + r')(?!\w)', re.I)


def asks_for_file(text: str) -> bool:
    """The words of a call point at a file or a document."""
    return _FILE_WORDS.search(str(text or '')) is not None


def _usable_group_file(row: dict, message_id: str, now: float) -> bool:
    if row.get('message_type') != 'file' or row.get('sender_type') not in ('customer', 'human'):
        return False
    if message_id and str(row.get('external_message_id') or '') == str(message_id):
        return False
    return now - float(row.get('created_at') or 0) <= HISTORY_FILE_TTL


def recent_group_files(
    conn_id: AccountId, thread: ChatId, message_id: str = '', now: Moment = None
) -> list:
    """Files sent to this group shortly before message `message_id`, oldest first, not yet handed
    to the bot."""
    now = _clock(now)
    handed = set(_HANDED_FILES.get(_chat_key(conn_id, thread), []))
    found = []
    for row in conversations.tin_gan_day(KENH, str(conn_id), str(thread), GROUP_LOOKBACK + 1):
        if not _usable_group_file(row, message_id, now):
            continue
        att = conversations._loads(row.get('metadata_json'), {}).get('attachment')
        link = str((att or {}).get('url') or '') if isinstance(att, dict) else ''
        if link.startswith('https://') and link not in handed:
            handed.add(link)
            found.append(dict(att))
    return found[-BARE_FILE_KEEP:]


def quoted_file(conn_id: AccountId, thread: ChatId, md: dict) -> list:
    """The file a message quotes, from its inbox row: [attachment] or []."""
    quote = (md or {}).get('replyTo')
    if not isinstance(quote, dict):
        return []
    stored = _quoted_row(conn_id, thread, quote)
    att = (
        (stored.get('metadata') or {}).get('attachment')
        if stored.get('message_type') == 'file'
        else None
    )
    if isinstance(att, dict) and str(att.get('url') or '').startswith('https://'):
        return [dict(att)]
    return []


def dang_ky_bot(conn_id: AccountId, tb: Any) -> None:
    _BOTS[str(conn_id)] = tb
    wake()
    start()


def huy_dang_ky_bot(conn_id: AccountId, tb: Any = None) -> None:
    account = str(conn_id)
    if tb is not None and _BOTS.get(account) is not tb:
        return None
    _BOTS.pop(account, None)
    # Messages being gathered are NOT dropped here: saving the bot's settings passes through here
    # too (stop, then register again at once), and a customer writing in those seconds would go
    # unanswered. With the bot really gone `xa_hang_cho` drops them, and TUOI_TOI_DA drops old ones.
    _NONG.pop(account, None)
    wake()


def co_bot(conn_id: AccountId) -> bool:
    return str(conn_id) in _BOTS


def _chuan(text: str) -> str:
    """Text as Zalo shows it, spaces collapsed: a reply sent as "**85.000đ**" comes back as
    "85.000đ" in bold and must still be recognised as the bot's own echo."""
    return ' '.join(plain_text(str(text or '')).split())


def ghi_da_gui(conn_id: AccountId, thread: ChatId, text: str) -> None:
    """The bot just sent `text`: remember it so the read loop recognises its echo."""
    key = _chat_key(conn_id, thread)
    now = _clock()
    entries = _recent(_DA_GUI.get(key, []), now)
    entries.append((now, _chuan(text)))
    _DA_GUI[key] = entries[-20:]
    _trim(_DA_GUI)


def ghi_da_gui_anh(conn_id: AccountId, thread: ChatId, count: int = 1) -> None:
    """The bot is about to send `count` images: remember them so their echoes are not taken for
    the owner's hand. naota-zalo keeps the account's own messages in the feed (`isSelf`), and an
    image has no text to match; without this the inbox shows it twice and the bot believes the
    owner just stepped in."""
    key = _chat_key(conn_id, thread)
    now = _clock()
    stamps = [stamp for stamp in _DA_GUI_ANH.get(key, []) if now - stamp < ECHO_TTL]
    stamps += [now] * max(0, int(count or 0))
    _DA_GUI_ANH[key] = stamps[-20:]
    _trim(_DA_GUI_ANH)


_ECHO_IDS: dict[tuple, float] = {}  # (account, chat, Zalo message id) -> when taken for an echo
ECHO_ID_CAP = 5000


def _note_echo_id(conn_id: AccountId, thread: ChatId, msg_id: str) -> None:
    """The live feed took this message for the bot's echo. The history catch-up sees it again
    ~90 s later; a long answer is one inbox row holding only its first part's id, so the id of a
    later part (or of an image) is stored nowhere and would be written as the owner typing. Kept
    while the catch-up may still write a message (RECONCILE_WINDOW)."""
    if not msg_id:
        return None
    now = _clock()
    _ECHO_IDS[(str(conn_id), str(thread), str(msg_id))] = now
    if len(_ECHO_IDS) <= ECHO_ID_CAP:
        return None
    for key in [key for key, seen in _ECHO_IDS.items() if now - seen >= RECONCILE_WINDOW]:
        del _ECHO_IDS[key]
    # Still too many: the oldest go first (a dict keeps insertion order).
    for key in list(_ECHO_IDS)[: max(0, len(_ECHO_IDS) - ECHO_ID_CAP // 2)]:
        del _ECHO_IDS[key]


def _echo_id_seen(conn_id: AccountId, thread: ChatId, msg_id: str) -> bool:
    seen = _ECHO_IDS.get((str(conn_id), str(thread), str(msg_id or '')))
    return seen is not None and time.time() - seen < RECONCILE_WINDOW


@_never_raises('attaching a message id', fallback=False)
def attach_echo_id(conn_id: AccountId, ev: Event) -> bool:
    """An echo of what this account sent came back with Zalo's id: give the inbox row of that
    message the id (`conversations.own_messages_without_id`), matched like the echo itself. A
    customer's reaction names the message by it. Every echo passes here, so its id is also
    remembered for the history catch-up. Never raises."""
    msg_id = str((ev or {}).get('external_message_id') or '')
    if msg_id:
        chat = str(ev.get('external_chat_id') or '')
        _note_echo_id(conn_id, chat, msg_id)
        echo = _chuan(ev.get('text'))
        since = _clock() - ECHO_TTL
        for row in conversations.own_messages_without_id(KENH, str(conn_id), chat, since):
            sent = _chuan(row.get('text'))
            if echo and sent and _same_sentence(echo, sent):
                return conversations.set_message_id(int(row['id']), msg_id)
    return False


_BOT_REACTS: dict[tuple, list] = {}  # (account, chat) -> [(time, target id, reaction, bot name)]


def remember_bot_reaction(
    conn_id: AccountId, thread: ChatId, target_msg_id: str, name: str, bot_name: str
) -> None:
    """The bot is about to react: remember it, so the echo is filed as the bot's, not the owner's."""
    key = _chat_key(conn_id, thread)
    now = _clock()
    entries = _recent(_BOT_REACTS.get(key, []), now)
    entries.append((now, str(target_msg_id), str(name or ''), str(bot_name or '')))
    _BOT_REACTS[key] = entries[-20:]
    _trim(_BOT_REACTS)


def _take_bot_reaction(conn_id: AccountId, thread: ChatId, reaction: Any) -> str | None:
    """The bot's name when this account's reaction is one the bot just put (used up), else None."""
    wanted = reaction if isinstance(reaction, dict) else {}
    target = str(wanted.get('target_msg_id') or '')
    name = str(wanted.get('name') or '')
    key = _chat_key(conn_id, thread)
    entries = _recent(_BOT_REACTS.get(key, []), time.time())
    match = next(
        (i for i, entry in enumerate(entries) if entry[1] == target and entry[2] == name), None
    )
    if match is None:
        _BOT_REACTS[key] = entries
        return None
    bot = entries.pop(match)[3]
    _BOT_REACTS[key] = entries
    return bot or 'Bot'


def forget_sent_images(conn_id: AccountId, thread: ChatId, count: int = 1) -> None:
    """The `count` images just remembered by `ghi_da_gui_anh` did not go out: drop those records.

    A record matches any own image of the chat (no text to compare), so one left by a failed send
    swallowed the next own image within ECHO_TTL, which then never reached the inbox. Called only
    when the send surely failed: a send that may have reached Zalo keeps its record."""
    key = _chat_key(conn_id, thread)
    stamps = list(_DA_GUI_ANH.get(key, []))
    if count > 0:
        del stamps[-count:]
    _put_or_drop(_DA_GUI_ANH, key, stamps)


_BARE_LINK = re.compile(r'https?://\S+')


def _image_caption(ev: Event) -> str:
    """The words sent WITH an image, '' for a bare one. naota-zalo gives a bare photo its own link
    as text, and `chuan_hoa_tin` writes a bracketed placeholder where there is no text at all."""
    text = str((ev or {}).get('text') or '').strip()
    own_link = str(((ev or {}).get('metadata') or {}).get('image_url') or '').strip()
    if not text or text == own_link or _BARE_LINK.fullmatch(text):
        return ''
    if text.startswith('[') and text.endswith(']') and '\n' not in text:
        return ''
    return text


def _la_vong_anh(conn_id: AccountId, thread: ChatId, ev: Event | None = None) -> bool:
    """Use up one remembered image echo of this chat; False when the bot sent none lately.

    Never for an image with a caption: whatever remembers an image here sends it bare with its
    words apart, so a captioned own image came from elsewhere (a Zalo tool, the owner's phone),
    and swallowing it would lose it, since no inbox row was ever written for it."""
    if ev is not None and _image_caption(ev):
        return False
    key = _chat_key(conn_id, thread)
    now = _clock()
    stamps = [stamp for stamp in _DA_GUI_ANH.get(key, []) if now - stamp < ECHO_TTL]
    if not stamps:
        _DA_GUI_ANH.pop(key, None)
        return False
    _DA_GUI_ANH[key] = stamps[1:]
    return True


# A link card's echo is matched by its link, not its text: Zalo fills the text from the page's
# preview as much as from what was typed. A non-text own message with no readable link counts as
# the card only shortly after it went out (LINK_ECHO_BLIND).
LINK_ECHO_BLIND = 120


def _url_key(url: Any) -> str:
    return str(url or '').strip().rstrip('/').lower()


def remember_link_echo(conn_id: AccountId, thread: ChatId, url: str) -> None:
    """The bot is about to send a card for `url`: remember it, so the echo is not taken for the
    owner typing (the bot would go quiet, the inbox would show it twice)."""
    key = _chat_key(conn_id, thread)
    now = _clock()
    entries = _recent(_LINK_ECHOES.get(key, []), now)
    entries.append((now, _url_key(url)))
    _LINK_ECHOES[key] = entries[-20:]
    _trim(_LINK_ECHOES)


def forget_link_echo(conn_id: AccountId, thread: ChatId, url: str) -> None:
    """No card went out after all (older MCP, refused, sent as text): drop its record."""
    key = _chat_key(conn_id, thread)
    wanted = _url_key(url)
    entries = list(_LINK_ECHOES.get(key, []))
    for index in reversed(range(len(entries))):
        if entries[index][1] == wanted:
            del entries[index]
            break
    _put_or_drop(_LINK_ECHOES, key, entries)


def _is_link_echo(
    conn_id: AccountId, thread: ChatId, ev: Event, msg: Any = None, blind: bool = True
) -> bool:
    """True, with the record used up, when this own message is the echo of a card the bot sent.

    Matched by the link appearing in the text or the attachment. With `blind`, a non-text message
    (or a link card, read as text) without a matching link also counts within LINK_ECHO_BLIND
    seconds of a card sent in this chat."""
    key = _chat_key(conn_id, thread)
    now = _clock()
    entries = _recent(_LINK_ECHOES.get(key, []), now)
    if not entries:
        _LINK_ECHOES.pop(key, None)
        return False
    raw = msg if isinstance(msg, dict) else {}
    att = _attachment_of(raw)
    haystack = ' '.join(
        str(part or '') for part in (ev.get('text'), att.get('url'), raw.get('url'))
    ).lower()
    hit = next((i for i, (_, link) in enumerate(entries) if link and link in haystack), None)
    if hit is None and blind:
        card_like = str(ev.get('message_type') or 'text') != 'text' or (
            ev.get('metadata') or {}
        ).get('link_card')
        if card_like:
            hit = next(
                (i for i, (sent_at, _) in enumerate(entries) if now - sent_at < LINK_ECHO_BLIND),
                None,
            )
    if hit is None:
        _LINK_ECHOES[key] = entries
        return False
    del entries[hit]
    _put_or_drop(_LINK_ECHOES, key, entries)
    return True


def _la_tieng_vong(conn_id: AccountId, thread: ChatId, text: str, min_chars: int = 0) -> bool:
    """Use up the remembered sentence this text echoes; False when it echoes none."""
    said = _chuan(text)
    if len(said) < min_chars:
        return False
    key = _chat_key(conn_id, thread)
    entries = _recent(_DA_GUI.get(key, []), time.time())
    if not entries:
        _DA_GUI.pop(key, None)
        return False
    match = next(
        (i for i, (_, sent) in enumerate(entries) if said and sent and _same_sentence(said, sent)),
        None,
    )
    if match is not None:
        del entries[match]
    _DA_GUI[key] = entries
    return match is not None


def _own_echo(conn_id: AccountId, ev: Event, msg: Any = None, blind: bool = True) -> bool:
    """This own message echoes what the bot (or the inbox) just sent: a sentence or a part of a long
    answer (`ghi_da_gui`), an image (`ghi_da_gui_anh`) or a link card (`remember_link_echo`). The
    record is used up and the inbox row gets Zalo's id (`attach_echo_id`). The history catch-up
    passes `blind=False`: it runs long after any card went out."""
    chat = ev['external_chat_id']
    if _la_tieng_vong(conn_id, chat, ev['text']):
        _is_link_echo(conn_id, chat, ev, msg, blind=False)  # its card record goes too
    else:
        image_echo = ev.get('message_type') == 'image' and _la_vong_anh(conn_id, chat, ev)
        if not image_echo and not _is_link_echo(conn_id, chat, ev, msg, blind=blind):
            return False
    attach_echo_id(conn_id, ev)
    return True


def _bot_setting(conn_id: AccountId, name: str, convert: Any, fallback: Any) -> Any:
    """A setting the bot on duty exposes as a method, converted; `fallback` when absent or broken
    (a broken bot record must never stop the read loop)."""
    getter = getattr(_BOTS.get(str(conn_id)), name, None)
    if callable(getter):
        with contextlib.suppress(Exception):
            return convert(getter())
    return fallback


def tay_im_cua(conn_id: AccountId) -> int:
    """Seconds this account's bot yields after the owner typed by hand: the bot's "yield when you
    type by hand" setting (0 = never), TAY_IM without a bot or a setting."""
    return _bot_setting(conn_id, 'tay_im', lambda value: max(0, int(value)), TAY_IM)


def yield_explicit(conn_id: AccountId) -> bool:
    """The bot on duty saved `nhuong_tay_phut` explicitly. Only then do groups get the newer yield
    rules (a direct tag is answered at once, other messages are held and released per person);
    otherwise a group stays silent for the whole window with nothing held."""
    return _bot_setting(conn_id, 'yield_explicit', bool, False)


def chu_vua_nhan_tay(conn_id: AccountId, thread: ChatId, now: Moment = None) -> bool:
    """The owner typed in this chat within `tay_im_cua` seconds, so the bot yields (never with a
    0-minute yield)."""
    typed_at = _TAY.get(_chat_key(conn_id, thread))
    if not typed_at:
        return False  # most chats never had a hand-typed message: skip reading the bot setting
    window = tay_im_cua(conn_id)
    if window <= 0:
        return False
    return (_clock(now) - typed_at) < window


def owner_typed_after(conn_id: AccountId, thread: ChatId, ts: float) -> bool:
    """The owner typed in this chat after a customer message sent at `ts`. With a 0-minute yield
    the bot stays talkative, but a message the owner already answered is not answered again."""
    typed_at = _TAY.get(_chat_key(conn_id, thread))
    return bool(typed_at) and float(typed_at) > float(ts or 0)


def _calls_account(account: AccountId, ev: Event) -> bool:
    label = (ket_noi_theo_id(account) or {}).get('label') or ''
    tagged, replied = nhan_dien_goi(account, ev, (label,))
    return bool(tagged or replied)


def _giao_cho_bot(conn: Conn, ev: Event) -> None:
    account = str(conn.get('id') or '')
    bot = _BOTS.get(account)
    if not bot or ev.get('sender_type') != 'customer':
        return None
    if (ev.get('metadata') or {}).get('e2ee'):
        # Encrypted end to end: nobody here can read it. The inbox row tells the owner it came.
        return None
    chat = str(ev.get('external_chat_id') or '')
    group = ev.get('chat_type') == 'group'
    owner_busy = (
        CHO_CHU_TRA_LOI > 0
        and (not group or yield_explicit(account))
        and chu_vua_nhan_tay(account, chat)
    )
    if owner_busy:
        # In a group (only with explicit yield minutes) a direct tag or a reply to the account is
        # answered at once. A bot without the setting never gets here for groups, and
        # `Transport.xu_ly` stays silent for the whole window.
        if group and _calls_account(account, ev):
            _chay(bot, ev)
            return None
        _giu_cho_chu(account, ev)  # the owner is talking: wait and see whether they answer
        return None
    if (account, chat) in _CHO_CHU:
        # The yield just ended while messages are still held: join them, so `xa_cho_chu` answers
        # once for all instead of twice in a row.
        _giu_cho_chu(account, ev)
        return None
    if ev.get('chat_type') == 'private' and _cho_cua(bot, chat) > 0:
        _xep_cho(account, ev)
        return None
    _chay(bot, ev)


def _cho_cua(tb: Any, thread: ChatId) -> float:
    """Seconds this private chat must stay quiet before the bot answers: the chat's own exception
    (`bot_store.ngoai_le_cua`), then the bot's "wait for the customer" setting (the same one
    `bot_gateway` reads for every other channel), else CHO_KHACH_IM. The exception must name this
    very account (`tb.account_id`, set by `chatbot_runtime.start_bot`)."""
    try:
        import chatbot_store as bot_store

        cfg = (tb.cfg_fn() if getattr(tb, 'cfg_fn', None) else None) or {}
        scope = {
            'chat_type': 'private',
            'chat_id': thread,
            'account_id': str(getattr(tb, 'account_id', '') or ''),
        }
        return bot_store.quiet_wait_of(cfg, scope, default=CHO_KHACH_IM)
    except Exception:  # noqa: BLE001 - a broken bot record must not stop the read loop
        return CHO_KHACH_IM


def _chay(tb: Any, ev: Event) -> None:
    loop = _running_loop()
    if loop is not None:
        _spawn(loop, tb.xu_ly(ev))


# ---------------------------------------------------------------------------------------------
# Waiting for the customer to finish typing (private chats)
# ---------------------------------------------------------------------------------------------
# Customers split one thought over several messages ("Thầy ơi" / "cho em hỏi" / "lớp 9 còn chỗ
# không ạ"). Answering each at once greets before the question arrives and then answers every
# piece: obviously a machine. A person reads everything and answers once.
# Private customer messages are gathered per chat in `_GOM`. After each successful read, a chat
# whose last customer message is older than the quiet wait is handed to the bot as ONE merged turn
# (`gop_tin`, the same shape as `bot_gateway`'s queue). Released after a read, never by a timer:
# only a read can confirm the customer really wrote nothing more.
# A 20-second tick would make a customer who writes at the end of it wait up to 30 seconds, so an
# account with a private customer message in the last NONG_GIAY seconds reads every NHIP_NHANH
# seconds (`_nhip_cua`); `zalo_get_messages` reads the local MCP buffer, not Zalo's servers.
# Groups are not gathered: every group message goes through tag detection and the judge (context
# per message, in order between several people), which merging one person's messages would change.
CHO_KHACH_IM = 5  # seconds of customer silence before a private answer; 0 = hand each at once
HELD_MAX = 50  # messages kept per gathering chat (a stranger pasting a hundred lines stays small)
MAX_FILE_GOP = 5  # files a merged turn carries for download (the newest)
MAX_AUDIO_GOP = (
    3  # voice notes heard in one merged turn (newest kept): each is a speech-to-text call
)


def _append_capped(events: list, ev: Event) -> None:
    """Keep the first messages (the real question) and the LAST one (its id and time)."""
    if len(events) >= HELD_MAX:
        events[-1] = ev
    else:
        events.append(ev)


def _xep_cho(conn_id: AccountId, ev: Event, now: Moment = None) -> None:
    """Queue one private customer message on its chat's waiting list."""
    now = _clock(now)
    # Zalo's time, but never ahead of this machine: a slow server clock would hold the chat forever.
    sent_at = min(float(ev.get('created_at') or now), now)
    if now - sent_at > TUOI_TOI_DA:
        return  # an old buffer message: the bot drops it anyway, so it must not keep reading fast
    key = (str(conn_id), str(ev.get('external_chat_id') or ''))
    bucket = _GOM.setdefault(key, {'evs': [], 'cuoi': 0.0})
    wake()  # a turn is on hold from now on: the loop ticks until it is released
    _append_capped(bucket['evs'], ev)
    bucket['cuoi'] = max(float(bucket['cuoi']), sent_at)
    _NONG[str(conn_id)] = now
    if _co_chu(ev):
        _SEQ[key] = _SEQ.get(key, 0) + 1


def _co_chu(ev: Event) -> bool:
    """The message becomes WORDS in a merged turn (text, or a captioned photo). Stickers, voice and
    files do not: a turn of them alone may have no words and never gets a follow-up answer."""
    kind = ev.get('message_type')
    if kind == 'text':
        return bool(str(ev.get('text') or '').strip())
    if kind == 'image':
        return bool(conversations.chu_thich_anh(ev.get('text')))
    return False


def _merged_kind(
    has_photo: bool, kinds: set, clip: str, voices: list, words: list, files: list
) -> str:
    if has_photo:
        return 'image'
    if kinds == {'reaction'}:
        return 'reaction'
    if kinds == {'sticker'}:
        return 'sticker'  # a private sticker-only turn, which `xu_ly` answers
    if words:
        return 'text'
    if files:
        return 'file'
    if clip:
        return 'video'
    return 'audio' if voices else 'text'


def gop_tin(evs: list[dict]) -> dict:
    """Several consecutive customer messages of ONE private chat -> one event for
    `Transport.xu_ly`.

    The frame is the LAST message (its id for the inbox, its time for TUOI_TOI_DA). The words are
    the texts and photo captions in order, joined by `gateway.noi_tin`. With photos the turn is
    an image turn carrying the NEWEST photo (earlier ones in `more_images`), so "photo, then
    'xem giúp em'" becomes one question with a photo. Files ride in `metadata.attachments` (the
    newest MAX_FILE_GOP); a files-only turn is a file turn. The latest clip and the newest voice
    notes ride along too. Stickers only show the customer is still typing; a stickers-only turn is
    a sticker turn. A reaction contributes its describing line; a reactions-only turn is a reaction
    turn. `metadata.gop` = messages merged (`xu_ly` takes the words as they are);
    `metadata.react_to` = id of the last customer message with content ('' when only reactions)."""
    import bot_gateway as gateway

    last = evs[-1]
    words: list[str] = []
    has_photo, photo_link = False, ''
    photos: list[dict] = []
    clip, clip_msg = '', ''
    voices: list[str] = []
    files: list[dict] = []
    react_to = react_cli = ''
    for ev in evs:
        kind = ev.get('message_type')
        meta = ev.get('metadata') or {}
        if kind in ('text', 'image', 'file', 'video', 'audio') and ev.get('external_message_id'):
            # The bot reacts to a message, never to a reaction.
            react_to = str(ev['external_message_id'])
            react_cli = str(meta.get('cliMsgId') or '')
        if kind == 'file':
            if isinstance(meta.get('attachment'), dict):
                files.append(meta['attachment'])
        elif kind == 'audio':
            if meta.get('audio_url'):
                voices.append(str(meta['audio_url']))
        elif kind == 'video':
            if meta.get('video_url'):
                clip, clip_msg = str(meta['video_url']), str(ev.get('external_message_id') or '')
        elif kind in ('text', 'reaction'):
            piece = str(ev.get('text') or '').strip()
            if piece:
                words.append(piece)
        elif kind == 'image':
            has_photo = True
            if meta.get('image_url'):
                photo_link = str(meta['image_url'])
                photos.append({'url': photo_link, 'msg': str(ev.get('external_message_id') or '')})
            caption = conversations.chu_thich_anh(ev.get('text'))
            if caption:
                words.append(caption)
    dropped = ('image_url', 'attachment', 'video_url', 'audio_url')
    meta = {key: value for key, value in (last.get('metadata') or {}).items() if key not in dropped}
    if photo_link:
        meta['image_url'] = photo_link
        meta['more_images'] = photos[:-1]  # an album shows every photo, not only the last
    if clip:
        meta['video_url'], meta['video_msg'] = clip, clip_msg
    if voices:
        meta['audio_urls'] = voices[-MAX_AUDIO_GOP:]
    if files:
        meta['attachments'] = files[-MAX_FILE_GOP:]
    meta['gop'] = len(evs)
    meta.pop('reaction', None)
    meta['react_to'], meta['react_to_cli'] = react_to, react_cli
    kinds = {ev.get('message_type') for ev in evs}
    turn_kind = _merged_kind(has_photo, kinds, clip, voices, words, files)
    return dict(last, message_type=turn_kind, text=gateway.noi_tin(words), metadata=meta)


def xa_hang_cho(conn_id: AccountId, at: Moment = None) -> int:
    """Hand the bot every chat of this account whose customer has been quiet long enough by `at`
    (the start of the read that just ended). Returns how many turns were handed over."""
    account = str(conn_id)
    at = _clock(at)
    bot = _BOTS.get(account)
    released = 0
    for key in [key for key in _GOM if key[0] == account]:
        bucket = _GOM.get(key) or {}
        if not bot:
            _GOM.pop(key, None)
            continue
        if at - float(bucket.get('cuoi') or 0) < _cho_cua(bot, key[1]):
            continue
        _GOM.pop(key, None)
        alive = [
            ev
            for ev in bucket.get('evs') or []
            if at - min(float(ev.get('created_at') or at), at) <= TUOI_TOI_DA
        ]
        if alive:
            _chay(bot, _stamp_seq(gop_tin(alive), key))
            released += 1
    return released


# ---------------------------------------------------------------------------------------------
# Answers that went stale while being written
# ---------------------------------------------------------------------------------------------
# Parents wrote 8 to 15 seconds apart while the bot needed 8 to 18 seconds to answer: the next
# message arrived DURING the writing, the answer went out stale ("send your phone number" right
# after it was sent), and the next message got an answer of its own.
# Each private customer message with words bumps `_SEQ`; a merged turn carries `seq_cuoi` from when
# it was handed over. If `_SEQ` moved on by the time the answer is ready, the answer is stale: it
# is NOT sent nor logged as the bot's words, and the customer's words are kept (`bo_do_gui`) for
# the next turn, already waiting on the chat lock, to read with the new message and answer ONCE
# (`lay_bo_do`). At most MAX_BO_DO times in a row, so a customer who keeps typing still hears back.
MAX_BO_DO = 3
BO_DO_TUOI = 300  # seconds; kept words older than this are dropped, the talk has gone cold


def _stamp_seq(ev: Event, key: tuple) -> dict:
    """Mark a private merged turn with `seq_cuoi`: messages with words seen when it was handed."""
    return dict(ev, metadata={**(ev.get('metadata') or {}), 'seq_cuoi': _SEQ.get(key, 0)})


def co_tin_moi(conn_id: AccountId, thread: ChatId, seq_cuoi: int) -> bool:
    """The customer wrote more words in this chat since the turn marked `seq_cuoi`."""
    return _SEQ.get(_chat_key(conn_id, thread), 0) > int(seq_cuoi)


def bo_do_gui(conn_id: AccountId, thread: ChatId, texts: list[str], n: int) -> None:
    """Keep the customer's words of a turn whose answer was dropped, for the next turn."""
    kept = [text for text in texts if str(text or '').strip()]
    if kept:
        _BO_DO[_chat_key(conn_id, thread)] = {
            'texts': kept[-HELD_MAX:],
            'n': int(n),
            'luc': time.time(),
        }


def lay_bo_do(conn_id: AccountId, thread: ChatId, now: Moment = None) -> dict:
    """Take (and forget) the words of this chat's dropped answers; {} when none or gone cold."""
    entry = _BO_DO.pop(_chat_key(conn_id, thread), None) or {}
    if not entry:
        return {}
    now = _clock(now)
    return {} if now - float(entry.get('luc') or 0) > BO_DO_TUOI else entry


# ---------------------------------------------------------------------------------------------
# When the owner does not answer, the bot does
# ---------------------------------------------------------------------------------------------
# The owner's request: "nếu tôi không rep sau 10 phút thì cứ tự động trả lời sao cho hợp lí nhất".
# Before, a customer message that came while the bot yielded to the owner was simply lost: when
# the yield ended it was older than TUOI_TOI_DA. (The owner typed at 11:51, the customer sent a
# file and a photo at 11:52, nobody ever answered.)
# Such messages are now HELD per chat. The owner answering by hand or from the inbox drops them.
# Once the yield has run out, counted from the owner's LAST hand-typed message plus the bot's yield
# minutes ("có nhắn tay thì 3 phút sau tin nhắn tay đó chủ động nhắn tiếp"), the bot gets ONE
# merged turn with a note telling the Agent the customer waited and what was sent along, so it
# answers to the situation instead of keeping quiet over a message with no words. Released after
# a successful read, like `xa_hang_cho`. Groups get this only with explicitly saved yield minutes
# (`yield_explicit`): a direct tag is answered at once, the rest is released per person through the
# bot's group rules. The hold lives in RAM: a restart may lose a turn, never answer one twice.
CHO_CHU_TRA_LOI = 600  # seconds to wait for the owner; 0 = off (drop the messages as before)
_CHO_CHU: dict[tuple, dict] = {}  # (conn_id, chat) -> {'evs', 'dau': first unanswered message}


def _giu_cho_chu(conn_id: AccountId, ev: Event, now: Moment = None) -> None:
    """Hold a customer message that arrived while the owner was typing, to see if they answer."""
    now = _clock(now)
    sent_at = min(float(ev.get('created_at') or now), now)
    if now - sent_at > TUOI_TOI_DA:
        return  # an old buffer message, as in `_xep_cho`
    key = (str(conn_id), str(ev.get('external_chat_id') or ''))
    held = _CHO_CHU.setdefault(key, {'evs': [], 'dau': sent_at})
    wake()  # held from now on: the loop ticks until the yield is over
    _append_capped(held['evs'], ev)
    held['dau'] = min(float(held['dau']), sent_at)


def bo_cho_chu(conn_id: AccountId, thread: ChatId) -> None:
    """The owner (or the inbox, a drafted reply included) answered this chat: nothing held is the
    bot's business any more."""
    _CHO_CHU.pop(_chat_key(conn_id, thread), None)


_KIND_PHRASES = {'audio': 'một tin thoại', 'video': 'một video', 'sticker': 'một sticker'}


def _attachment_phrase(ev: Event) -> str:
    """A few words telling the Agent what a non-text message was."""
    kind = str(ev.get('message_type') or '')
    if kind == 'image':
        return 'một ảnh'
    if kind != 'file':
        return _KIND_PHRASES.get(kind, 'một tin không phải chữ')
    meta = ev.get('metadata') or {}
    # The file name sits in `metadata.attachment` (`zalo_attachments.normalize`).
    name = (
        (meta.get('attachment') or {}).get('name') or meta.get('fileName') or ev.get('text') or ''
    )
    name = str(name).strip()
    return f'file {name}' if name and not name.startswith('[') else 'một file'


def _sent_along(ev: Event) -> bool:
    kind = ev.get('message_type')
    if kind == 'image':
        return not conversations.chu_thich_anh(ev.get('text'))
    return kind != 'text'


def gop_cho_chu(evs: list[dict], cho: int = 0, tay: float = 0) -> dict:
    """The messages that waited for the owner -> one turn for `Transport.xu_ly` (built on
    `gop_tin`) plus a note: when the customer wrote, how long they waited, what came along.
    `metadata.sau_chu_im` tells `xu_ly` this turn is late on purpose.

    Files ride along as in any merged turn; `xu_ly` downloads them when allowed and writes the
    result into the turn itself, so the note only names them. Times follow the time zone of the
    Settings (`localefmt.tz`), not the server clock (a VPS usually runs on UTC). `cho` is the
    configured wait in seconds and `tay` the owner's last hand-typed message, when the clock runs
    from it."""
    from datetime import datetime

    merged = gop_tin(evs)
    extras = [_attachment_phrase(ev) for ev in evs if _sent_along(ev)]
    first_at = min(float(ev.get('created_at') or time.time()) for ev in evs)
    minutes = max(1, round((cho or CHO_CHU_TRA_LOI) / 60))
    zone = localefmt.tz()
    asked_at = datetime.fromtimestamp(first_at, zone).strftime('%H:%M')
    if tay:
        typed_at = datetime.fromtimestamp(float(tay), zone).strftime('%H:%M')
        reason = (
            f'chủ nick nhắn tay lần cuối lúc {typed_at} rồi {minutes} phút '
            'không nhắn thêm gì nên tới lượt bạn'
        )
    else:
        reason = f'chủ nick chưa trả lời sau {minutes} phút nên tới lượt bạn'
    along = f"; khách gửi kèm {', '.join(extras)}" if extras else ''
    note = f'[Ghi chú của Naota, không phải lời khách: khách nhắn lúc {asked_at}, {reason}{along}.]'
    body = (str(merged.get('text') or '').strip() + '\n' + note).strip()
    return dict(merged, text=body, metadata={**(merged.get('metadata') or {}), 'sau_chu_im': True})


GROUP_PEOPLE_MAX = 5  # when a group's yield ends, at most this many people (the latest) get a turn


def _latest_people(events: list[dict]) -> list[list[dict]]:
    """Group messages split per sender, ordered by each sender's last message, newest last."""
    by_person: dict[str, list[dict]] = {}
    for ev in events:
        by_person.setdefault(str(ev.get('sender_id') or ''), []).append(ev)
    ordered = sorted(by_person.values(), key=lambda run: float(run[-1].get('created_at') or 0))
    return ordered[-GROUP_PEOPLE_MAX:]


def xa_cho_chu(conn_id: AccountId, at: Moment = None) -> int:
    """Hand the bot the chats of this account whose yield is over: `tay_im_cua` seconds after the
    owner's LAST hand-typed message. A private chat gets one merged turn; in a group each person
    gets one, through the bot's group rules. Returns how many turns were handed over."""
    account = str(conn_id)
    at = _clock(at)
    keys = [key for key in _CHO_CHU if key[0] == account]
    if not keys:
        return 0  # runs after every read: nothing held, no need to read the bot setting
    bot = _BOTS.get(account)
    # Wait exactly as long as the bot yields (5 minutes set, 5 minutes waited), else CHO_CHU_TRA_LOI.
    wait = tay_im_cua(account) or CHO_CHU_TRA_LOI
    released = 0
    for key in keys:
        held = _CHO_CHU.get(key) or {}
        if not bot or CHO_CHU_TRA_LOI <= 0:
            _CHO_CHU.pop(key, None)
            continue
        typed_at = _TAY.get(key) or 0
        if at - float(typed_at or held.get('dau') or at) < wait:
            continue
        _CHO_CHU.pop(key, None)
        # A message the owner wrote after is already answered; one too old (clock skew, a stuck
        # queue) is let go.
        pending = [
            ev
            for ev in held.get('evs') or []
            if float(ev.get('created_at') or 0) > typed_at
            and at - float(ev.get('created_at') or at) <= wait + TUOI_TOI_DA
        ]
        if not pending:
            continue
        if pending[-1].get('chat_type') == 'group':
            for person in _latest_people(pending):
                _chay(bot, gop_cho_chu(person, wait, typed_at))
                released += 1
        else:
            # Private: marked, so this turn notices words typed while the bot writes (`_stamp_seq`).
            _chay(bot, _stamp_seq(gop_cho_chu(pending, wait, typed_at), key))
            released += 1
    return released


def _nhip_cua(conn_id: AccountId, now: Moment = None) -> int:
    """The next read gap of an account: short while a chat waits for its customer or a private
    customer message just came, NHIP otherwise. Only with a bot on duty."""
    account = str(conn_id)
    if account not in _BOTS:
        return NHIP
    # A gathering chat reads fast even with CHO_KHACH_IM = 0: only its own wait put it there.
    if any(key[0] == account for key in _GOM):
        return NHIP_NHANH
    now = _clock(now)
    hot = now - float(_NONG.get(account) or 0) < NONG_GIAY
    # The hot window is there to hear the NEXT message quickly; a pushing account hears it at once.
    if CHO_KHACH_IM > 0 and hot and not push_active(account):
        return NHIP_NHANH
    return NHIP


def _nhip_vong() -> int:
    """The loop's tick: the fastest account's gap, NHIP when none is hot."""
    return min([NHIP, *(_nhip_cua(account) for account in list(_BOTS))])
