"""Talk to the owner (or a shop's customers) through a Lark or Feishu custom app.

How messages arrive: over Lark's "persistent connection", not its event webhook. NAOTA opens the WebSocket itself,
so the machine needs no public address and no encrypt key, much like Telegram long polling or Slack Socket Mode.
In the developer console the owner turns on "Receive events through persistent connection" and subscribes to
`im.message.receive_v1`.

What the owner provides: the App ID (`cli_...`) and App Secret of one custom app, and which cloud it lives on.
Feishu (open.feishu.cn) and Lark (open.larksuite.com) are separate platforms; an app made on one does not exist
on the other.

The socket speaks protobuf `pbbp2.Frame`. Pulling in the whole `lark-oapi` SDK (which also runs its own event
loop in a thread) for a few fields is not worth it, so `encode_frame` / `decode_frame` below handle this one
message type directly:

    Frame:  1 SeqID (uint64), 2 LogID (uint64), 3 service (int32), 4 method (int32),
            5 headers (repeated Header), 6 payload_encoding (string), 7 payload_type (string),
            8 payload (bytes), 9 LogIDNew (string)
    Header: 1 key (string), 2 value (string)

method 0 is control (ping / pong) and method 1 is data. A data frame carries the headers `type` (event or card),
`message_id`, and `sum` / `seq` when a large event is split. Lark keeps resending a data frame until it is echoed
back with the payload `{"code": 200}`.

LarkBot keeps the transport contract shared with TelegramBot and SlackBot (see `bot_gateway`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

import localefmt
import stt
from bot_gateway import HangLuot, dong_vet, parse_chat_ids, ten_tool, trace_wanted

DOMAINS = {'feishu': 'https://open.feishu.cn', 'lark': 'https://open.larksuite.com'}

MAX_MSG = 3800  # characters per outgoing message
MAX_DEDUPE = 2000  # message ids remembered against redelivery
MAX_DOWNLOAD_MB = 20
RECONNECT_MAX = 120  # seconds, ceiling of the reconnect backoff
PING_DEFAULT = 120.0  # seconds between pings until Lark names its own interval

METHOD_CONTROL = 0
METHOD_DATA = 1

_MAX_FRAME = 16 * 1024 * 1024  # largest socket message accepted, bytes
_MESSAGES_PATH = '/open-apis/im/v1/messages'
_IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _log(line: str) -> None:
    print(line, file=sys.stderr)


# ---- pbbp2.Frame on the wire ----

_VARINT, _I64, _LEN, _I32 = 0, 1, 2, 5
_SKIP_BYTES = {_I64: 8, _I32: 4}

# (frame key, field number). The numbers go out first, always, in this order, as the SDK writes them.
_NUMBERS = (('seq_id', 1), ('log_id', 2), ('service', 3), ('method', 4))
_HEADERS_NO = 5
# Optional strings that follow the headers, then the payload, then the new-style log id.
_STRINGS = (('payload_encoding', 6), ('payload_type', 7))
_PAYLOAD_NO = 8
_LOG_ID_NEW_NO = 9


def _varint(number: int) -> bytes:
    rest = number & 0xFFFFFFFFFFFFFFFF  # a negative value wraps the way uint64 does
    groups = []
    while rest > 0x7F:
        groups.append(0x80 | (rest & 0x7F))
        rest >>= 7
    groups.append(rest)
    return bytes(groups)


def _read_varint(buf: bytes, at: int):
    """(value, next offset) for the varint that starts at `at`."""
    total = 0
    for step in range(11):
        if at >= len(buf):
            raise ValueError('truncated varint')
        octet = buf[at]
        at += 1
        total |= (octet & 0x7F) << (7 * step)
        if not octet & 0x80:
            return total, at
    raise ValueError('varint too long')


def _field(number: int, wire: int) -> bytes:
    return _varint(number << 3 | wire)


def _bytes_field(number: int, data: bytes) -> bytes:
    return _field(number, _LEN) + _varint(len(data)) + data


def _str_field(number: int, value) -> bytes:
    return _bytes_field(number, str(value).encode())


def encode_frame(f: dict) -> bytes:
    chunks = [_field(number, _VARINT) + _varint(int(f.get(key) or 0)) for key, number in _NUMBERS]
    for name, value in (f.get('headers') or {}).items():
        chunks.append(_bytes_field(_HEADERS_NO, _str_field(1, name) + _str_field(2, value)))
    chunks.extend(_str_field(number, f[key]) for key, number in _STRINGS if f.get(key))
    if f.get('payload') is not None:
        chunks.append(_bytes_field(_PAYLOAD_NO, bytes(f['payload'])))
    if f.get('log_id_new'):
        chunks.append(_str_field(_LOG_ID_NEW_NO, f['log_id_new']))
    return b''.join(chunks)


def _fields(buf: bytes):
    """Walk a protobuf message, yielding (field number, value) with the value still raw."""
    at = 0
    while at < len(buf):
        tag, at = _read_varint(buf, at)
        number, wire = tag >> 3, tag & 0x07
        if wire == _VARINT:
            value, at = _read_varint(buf, at)
        elif wire == _LEN:
            length, at = _read_varint(buf, at)
            value, at = buf[at : at + length], at + length
        elif wire in _SKIP_BYTES:
            width = _SKIP_BYTES[wire]
            value, at = buf[at : at + width], at + width
        else:
            raise ValueError(f'unsupported wire type {wire}')
        yield number, value


def _text(raw) -> str:
    return bytes(raw).decode('utf-8', 'replace')


_NUMBER_KEYS = {number: key for key, number in _NUMBERS}
_STRING_KEYS = {**{number: key for key, number in _STRINGS}, _LOG_ID_NEW_NO: 'log_id_new'}


def decode_frame(buf: bytes) -> dict:
    frame = dict.fromkeys(_NUMBER_KEYS.values(), 0)
    frame.update(headers={}, payload=b'', payload_encoding='', payload_type='', log_id_new='')
    for number, value in _fields(bytes(buf)):
        if number in _NUMBER_KEYS:
            frame[_NUMBER_KEYS[number]] = value
        elif number == _HEADERS_NO:
            pair = dict(_fields(value))
            frame['headers'][_text(pair.get(1, b''))] = _text(pair.get(2, b''))
        elif number in _STRING_KEYS:
            frame[_STRING_KEYS[number]] = _text(value)
        elif number == _PAYLOAD_NO:
            frame['payload'] = bytes(value)
    return frame


# ---- outgoing text ----


def _cut_point(text: str, size: int) -> int:
    """Where to break `text` at most `size` characters in: a blank line, else a newline, else hard."""
    floor = size // 2
    for separator in ('\n\n', '\n'):
        at = text.rfind(separator, 0, size)
        if at >= floor:
            return at
    return size


def _split_text(text: str, size: int = MAX_MSG) -> list:
    """Break a long reply into messages Lark will take, on paragraph breaks where possible."""
    left = str(text or '')
    if len(left) <= size:
        return [left]
    chunks = []
    while len(left) > size:
        at = _cut_point(left, size)
        chunks.append(left[:at].rstrip())
        left = left[at:].lstrip('\n')
    if left.strip():
        chunks.append(left)
    return chunks


def card_content(md: str) -> str:
    """Markdown packed into a single-element message card. Only a card renders the Markdown engines write
    (bold, links, lists, code); a plain `text` message shows the raw asterisks."""
    element = {'tag': 'markdown', 'content': md}
    return json.dumps(
        {'config': {'wide_screen_mode': True}, 'elements': [element]}, ensure_ascii=False
    )


def _plain_content(text: str) -> str:
    return json.dumps({'text': text}, ensure_ascii=False)


# A Lark id names its kind in its first three characters: oc_ chat, ou_ open_id, on_ union_id.
_ID_KIND_BY_PREFIX = {'ou_': 'open_id', 'on_': 'union_id'}


def receive_id_type(target: str) -> str:
    prefix = str(target or '')[:3]
    return _ID_KIND_BY_PREFIX.get(prefix, 'chat_id')


_UNREADABLE = object()


def _loads(text, fallback):
    """json.loads, or `fallback` when the text is not valid JSON."""
    try:
        return json.loads(text)
    except Exception:
        return fallback


def _http(timeout_s: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout_s))


def _response_dict(reply) -> dict:
    """The JSON body of an Open API reply as a dict; a failure is described with a non-zero code."""
    try:
        parsed = reply.json()
    except Exception:
        code = reply.status_code
        return {'code': code or -1, 'msg': f'HTTP {code}', 'raw': reply.content}
    return parsed if isinstance(parsed, dict) else {'code': -1, 'msg': 'bad response'}


def _attachment(item):
    """(path, caption) of one file an engine attached to its answer."""
    if isinstance(item, dict):
        return item.get('path'), item.get('caption', '')
    return item, ''


class LarkBot(HangLuot):
    """The TelegramBot contract (start, stop, status, last_error, _task, send_text, send_file) on Lark, plus
    the hooks `bot_gateway.HangLuot` relies on."""

    # Scalar state starts from these class values; each instance overwrites its own copy as it runs.
    status = 'off'  # off | starting | polling | error | stopped, read by the host
    last_error = ''
    _stop = False
    _task = None
    # Who the bot is, filled in by _whoami.
    bot_id = ''  # the bot's open_id; mentions point at it
    bot_username = ''
    # Tenant token and socket settings.
    _token = ''
    _token_until = 0.0
    _ping_every = PING_DEFAULT
    _service_id = 0

    def __init__(
        self,
        token,
        chat_id,
        answer_fn,
        command_fn=None,
        callback_fn=None,
        download_dir=None,
        commands=None,
        precheck_fn=None,
        event_fn=None,
        giau_trang_thai=False,
        stt_fn=None,
        **_ignored,
    ):
        app = token if isinstance(token, dict) else {}
        self.app_id = str(app.get('app_id') or '').strip()
        self.app_secret = str(app.get('app_secret') or '').strip()
        self.domain = app.get('domain') if app.get('domain') in DOMAINS else 'lark'
        self.base = DOMAINS[self.domain]
        # Customer mode: no status chatter, answer every group message, show names in the inbox.
        self.giau_trang_thai = bool(giau_trang_thai)
        self.chat_ids = parse_chat_ids(chat_id)
        self.commands = list(commands or [])

        # Callbacks supplied by the host.
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.callback_fn = None  # nothing to call back: Lark messages carry no inline buttons
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.stt_fn = stt_fn
        self.download_dir = download_dir

        # Turns in flight and messages waiting, per chat (bot_gateway.HangLuot works on these).
        self._current = {}
        self._cho = {}

        # Why the identity check failed (shown by the host), and the group read-all flag.
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False

        # Per-message bookkeeping.
        self._seen_ids = set()
        self._seen_queue = deque()
        self._reply_to = {}  # chat -> message id the answer is threaded under (groups only)
        self._parts = {}  # message_id -> {seq: bytes} while a split event comes in
        self._names = {}  # "u:<open_id>" or "c:<chat_id>" -> display name (customer bots)

    @property
    def _has_credentials(self) -> bool:
        return bool(self.app_id and self.app_secret)

    # ---- Open API ----

    async def _tenant_token(self, client) -> str:
        still_valid = self._token and time.time() < self._token_until - 60
        if still_valid:
            return self._token
        try:
            granted = await client.post(
                f'{self.base}/open-apis/auth/v3/tenant_access_token/internal',
                json={'app_id': self.app_id, 'app_secret': self.app_secret},
            )
            body = granted.json() or {}
        except Exception as exc:
            raise RuntimeError(f'{type(exc).__name__}: {exc}')
        token = body.get('tenant_access_token')
        if not token or body.get('code') != 0:
            raise RuntimeError(_explain(body))
        self._token = str(token)
        self._token_until = time.time() + float(body.get('expire') or 3600)
        return self._token

    async def _auth_header(self, client) -> dict:
        token = await self._tenant_token(client)
        return {'Authorization': f'Bearer {token}'}

    async def _api(self, client, method, path, **kw):
        """One Open API call. Always returns a dict, whose `code` is non-zero on any failure."""
        try:
            auth = await self._auth_header(client)
        except Exception as exc:
            return {'code': -1, 'msg': str(exc)}
        try:
            reply = await client.request(method, self.base + path, headers=auth, **kw)
        except Exception as exc:
            return {'code': -1, 'msg': f'{type(exc).__name__}: {exc}'}
        return _response_dict(reply)

    async def _create_message(self, client, chat, msg_type, content):
        """Post a fresh message to `chat` (not threaded under anything)."""
        query = {'receive_id_type': receive_id_type(chat)}
        body = {'receive_id': chat, 'msg_type': msg_type, 'content': content}
        return await self._api(client, 'POST', _MESSAGES_PATH, params=query, json=body)

    async def _post_one(self, client, chat, msg_type, content, reply_to):
        if not reply_to:
            return await self._create_message(client, chat, msg_type, content)
        return await self._api(
            client,
            'POST',
            f'{_MESSAGES_PATH}/{reply_to}/reply',
            json={'msg_type': msg_type, 'content': content},
        )

    async def _deliver_chunk(self, client, chat, text, reply_to=None):
        """Send one piece as a Markdown card, or as plain text if the card is rejected. Returns the API
        answer of the last attempt."""
        answer = await self._post_one(client, chat, 'interactive', card_content(text), reply_to)
        if answer.get('code') != 0:
            answer = await self._post_one(client, chat, 'text', _plain_content(text), reply_to)
        return answer

    async def _send(self, client, chat, text, reply_markup=None):
        blank = not str(text or '').strip()
        if blank and self.giau_trang_thai:
            return
        message = text or localefmt.chu('(không có nội dung)', '(no content)')
        thread_root = self._reply_to.get(chat)
        for n, chunk in enumerate(_split_text(message)):
            sent = await self._deliver_chunk(client, chat, chunk, None if n else thread_root)
            if sent.get('code') != 0:
                _log(f'[lark send] {_explain(sent)}')

    async def send_text(self, chat, text):
        """A message outside any turn, to a chat id (oc_) met during a turn or an open_id (ou_) from the
        allow-list. Returns (ok, error)."""
        body = str(text or '').strip()
        if not body:
            return False, 'empty message'
        if not self._has_credentials:
            return False, localefmt.chu(
                'thiếu App ID hoặc App Secret của Lark', 'missing Lark App ID or App Secret'
            )
        async with _http(30.0) as client:
            for chunk in _split_text(body):
                sent = await self._deliver_chunk(client, chat, chunk)
                if sent.get('code') != 0:
                    return False, _explain(sent)
        return True, ''

    async def _upload(self, client, name, data, as_image):
        """Upload a file. Returns (API answer, key, message type, content dict)."""
        if as_image:
            kind, path, form = 'image', '/open-apis/im/v1/images', {'image_type': 'message'}
        else:
            kind, path, form = (
                'file',
                '/open-apis/im/v1/files',
                {'file_type': 'stream', 'file_name': name},
            )
        answer = await self._api(client, 'POST', path, data=form, files={kind: (name, data)})
        key_name = f'{kind}_key'
        key = (answer.get('data') or {}).get(key_name) or ''
        return answer, key, kind, {key_name: key}

    async def send_file(self, path, caption='', chat=None):
        """Upload, then post: pictures as `image`, anything else as `file`. Returns (ok, error)."""
        target = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not target:
            return False, 'no chat to send to'
        local = Path(str(path))
        try:
            if not local.is_file():
                return False, f'file not found: {path}'
            data = local.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        picture = local.suffix.lower() in _IMAGE_SUFFIXES
        async with _http(300.0) as client:
            uploaded, key, msg_type, content = await self._upload(client, local.name, data, picture)
            if not key or uploaded.get('code') != 0:
                return False, _explain(uploaded)
            posted = await self._create_message(client, target, msg_type, json.dumps(content))
            if posted.get('code') != 0:
                return False, _explain(posted)
            if caption:
                await self._deliver_chunk(client, target, str(caption))
        return True, ''

    # ---- incoming messages ----

    def _is_duplicate(self, key) -> bool:
        """True for an id among the last MAX_DEDUPE seen, so a redelivered message gets one answer."""
        if not key or key in self._seen_ids:
            return bool(key)
        self._seen_ids.add(key)
        self._seen_queue.append(key)
        while len(self._seen_queue) > MAX_DEDUPE:
            self._seen_ids.discard(self._seen_queue.popleft())
        return False

    def _addresses_bot(self, msg) -> bool:
        if not self.bot_id:
            return False
        mentioned = (
            str(((m or {}).get('id') or {}).get('open_id') or '') for m in msg.get('mentions') or []
        )
        return self.bot_id in mentioned

    @staticmethod
    def _drop_mention_keys(text, msg) -> str:
        """Strip the `@_user_N` placeholders Lark leaves where people were mentioned."""
        for mention in msg.get('mentions') or []:
            marker = str((mention or {}).get('key') or '')
            if marker:
                text = text.replace(marker, '')
        return re.sub(r'\s{2,}', ' ', text).strip()

    def build_meta(self, ev) -> dict:
        msg = ev.get('message') or {}
        sender = (ev.get('sender') or {}).get('sender_id') or {}
        private = str(msg.get('chat_type') or '') == 'p2p'
        # Names start empty; customer bots fill them in later (_resolve_names).
        return dict(
            platform='lark',
            chat_id=str(msg.get('chat_id') or ''),
            chat_type='private' if private else 'group',
            chat_title='',
            user_name='',
            username='',
            user_id=str(sender.get('open_id') or ''),
            message_id=str(msg.get('message_id') or ''),
            bot_username=self.bot_username,
            mentioned=self._addresses_bot(msg),
            reply_to_bot=False,
        )

    async def _cached_name(self, client, cache_key, path, pick):
        """Look a display name up a single time. Misses (a missing permission, say) are cached as well,
        so they cost one call per person, not one per message."""
        known = self._names
        if cache_key in known:
            return known[cache_key]
        if len(known) > 500:
            known.clear()
        answer = await self._api(client, 'GET', path)
        name = pick(answer.get('data') or {}) if answer.get('code') == 0 else ''
        known[cache_key] = str(name or '')
        return known[cache_key]

    async def _resolve_names(self, client, meta) -> None:
        """Customer bots: fill in the writer's and the group's names so the inbox shows names, not `ou_...`
        ids. Without the contact/chat read permissions the lookups fail silently and the ids remain."""
        writer = meta.get('user_id') or ''
        if writer and not meta.get('user_name'):
            name = await self._cached_name(
                client,
                f'u:{writer}',
                f'/open-apis/contact/v3/users/{writer}?user_id_type=open_id',
                lambda data: (data.get('user') or {}).get('name'),
            )
            meta['user_name'] = name
            meta['username'] = name
        group = meta.get('chat_id') or ''
        wants_title = meta.get('chat_type') == 'group' and not meta.get('chat_title')
        if group and wants_title:
            meta['chat_title'] = await self._cached_name(
                client,
                f'c:{group}',
                f'/open-apis/im/v1/chats/{group}',
                lambda data: data.get('name'),
            )

    async def _fetch_resource(self, client, message_id, key, kind) -> bytes:
        got = await client.get(
            f'{self.base}{_MESSAGES_PATH}/{message_id}/resources/{key}',
            params={'type': kind},
            headers=await self._auth_header(client),
            timeout=httpx.Timeout(180.0),
        )
        got.raise_for_status()
        if len(got.content) > MAX_DOWNLOAD_MB * 1024 * 1024:
            raise ValueError(f'> {MAX_DOWNLOAD_MB}MB')
        return got.content

    @staticmethod
    def _rich_text(content) -> str:
        """A `post` message as plain lines: its title, then each row's text and link runs. The rows sit
        under "content", or under a locale key when that is missing."""
        if 'content' in content:
            rows = content.get('content')
        else:
            rows = next(iter(content.values()), {}).get('content', [])
        out = [str(content.get('title') or '')]
        for row in rows or []:
            runs = [r for r in row or [] if isinstance(r, dict)]
            out.append(''.join(str(r.get('text') or r.get('href') or '') for r in runs))
        return '\n'.join(filter(None, out))

    async def _transcribe(self, data, name) -> str:
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            outcome = await self.stt_fn(data, name) or {}
        except Exception as exc:
            spoken = stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}')
            outcome = {'ok': False, 'noi_voi_naota': spoken}
        if not outcome.get('ok'):
            return outcome.get('noi_voi_naota') or stt.loi_thanh_dong('loi')
        return stt.khoi_thoai(outcome.get('text'), 'Lark')

    def _inbox_folder(self, chat) -> Path:
        """Folder for attachments from `chat` (download_dir may be a function of the chat)."""
        where = self.download_dir
        if callable(where):
            where = where(chat)
        return Path(where) if where else Path('lark-inbox')

    async def message_text(self, client, msg, meta) -> str:
        """What the person said: text as it is, attachments saved to disk, voice turned into text."""
        kind = str(msg.get('message_type') or '')
        content = _loads(msg.get('content') or '{}', {})
        if kind in ('text', 'post'):
            said = str(content.get('text') or '') if kind == 'text' else self._rich_text(content)
            return self._drop_mention_keys(said, msg)
        if kind not in ('image', 'file', 'audio', 'media'):
            return ''
        picture = kind == 'image'
        key = content.get('image_key' if picture else 'file_key')
        name = str(content.get('file_name') or f'{kind}_{int(time.time())}')
        suffix = {'image': '.jpg', 'audio': '.opus'}.get(kind)
        if suffix and '.' not in name:
            name += suffix
        message_id = str(msg.get('message_id') or '')
        try:
            data = await self._fetch_resource(
                client, message_id, key, 'image' if picture else 'file'
            )
        except Exception as exc:
            return f'[{name}: download failed, {type(exc).__name__}]'
        if kind == 'audio':
            return await self._transcribe(data, name)
        folder = self._inbox_folder(meta.get('chat_id', ''))
        folder.mkdir(parents=True, exist_ok=True)
        saved = folder / _UNSAFE_FILENAME_CHARS.sub('_', f'lark_{int(time.time())}_{name}')
        saved.write_bytes(data)
        return localefmt.chu(
            f'[Người dùng gửi file qua Lark, đã tải về: {saved}]',
            f'[The user sent a file on Lark, downloaded to: {saved}]',
        )

    def _wanted_event(self, envelope):
        """The message event if it is a person's new message we should look at, otherwise None."""
        head = envelope.get('header') or {}
        if head.get('event_type') != 'im.message.receive_v1':
            return None
        event = envelope.get('event') or {}
        author_kind = str((event.get('sender') or {}).get('sender_type') or '')
        # Anything not from a user is ours or another app's.
        return event if author_kind in ('', 'user') else None

    async def _on_event(self, client, envelope):
        event = self._wanted_event(envelope)
        if event is None:
            return
        meta = self.build_meta(event)
        chat = meta['chat_id']
        event_key = meta['message_id'] or (envelope.get('header') or {}).get('event_id')
        if not chat or self._is_duplicate(event_key):
            return
        group = meta['chat_type'] != 'private'
        # As the owner's channel, a group message counts only when it @mentions the bot.
        if group and not (meta['mentioned'] or self.giau_trang_thai):
            return
        allow = self.chat_ids
        if allow and chat not in allow and meta['user_id'] not in allow:
            await self._send(
                client,
                chat,
                localefmt.chu(
                    'Bạn không có quyền dùng bot Naota này.',
                    'You are not allowed to use this Naota bot.',
                ),
            )
            return
        if self.giau_trang_thai:
            await self._resolve_names(client, meta)
        said = await self.message_text(client, event.get('message') or {}, meta)
        # Lark clients swallow a leading slash, so "!cmd" stands in for "/cmd".
        if len(said) > 1 and said[0] == '!' and said[1].isalpha():
            said = '/' + said[1:]
        if said:
            self._reply_to[chat] = meta['message_id'] if group else None
            await self._dispatch(client, chat, said, meta)

    # ---- one turn ----

    async def _react_working(self, client, message_id):
        """Lark shows no typing indicator for bots, so a reaction on the question marks the turn as under
        way. Returns the reaction id, to remove it afterwards."""
        answer = await self._api(
            client,
            'POST',
            f'{_MESSAGES_PATH}/{message_id}/reactions',
            json={'reaction_type': {'emoji_type': 'OnIt'}},
        )
        if answer.get('code') == 0:
            return (answer.get('data') or {}).get('reaction_id')
        return None

    def _failure_reply(self, exc) -> str:
        _log(f'[lark turn failed] {type(exc).__name__}: {exc}')
        from telegram_bot import CAU_LOI_NGUOI_THAT

        return CAU_LOI_NGUOI_THAT if self.giau_trang_thai else f'⚠ {type(exc).__name__}: {exc}'

    async def _send_attachments(self, client, chat, attachments) -> None:
        for item in attachments:
            file_path, caption = _attachment(item)
            ok, err = await self.send_file(file_path, caption, chat=chat)
            if not ok:
                _log(f'[lark send file] {file_path}: {err}')
                if not self.giau_trang_thai:
                    await self._send(client, chat, f'⚠ {Path(str(file_path)).name}: {err}')

    async def _handle_turn(self, client, chat, text, meta=None):
        used_tools = []
        turn_began = time.monotonic()
        message_id = (meta or {}).get('message_id')
        working = None
        if message_id and not self.giau_trang_thai:
            working = await self._react_working(client, message_id)

        async def progress(update):
            name = ten_tool(update)
            if name and name not in used_tools:
                used_tools.append(name)

        try:
            answer = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            answer = self._failure_reply(exc)
        finally:
            if working:
                await self._api(
                    client, 'DELETE', f'{_MESSAGES_PATH}/{message_id}/reactions/{working}'
                )

        files, silent = [], False
        if isinstance(answer, dict):
            files = answer.get('files') or []
            silent = bool(answer.get('im_lang'))
            answer = answer.get('text') or ''
        has_text = bool(str(answer or '').strip())
        if silent and not (has_text or files):
            return
        if used_tools and not self.giau_trang_thai and trace_wanted():
            trail = dong_vet(used_tools, time.monotonic() - turn_began)
            answer = f"{answer}\n\n<font color='grey'>{trail}</font>"
            has_text = True
        if has_text or not files:
            await self._send(client, chat, answer)
        await self._send_attachments(client, chat, files)

    # ---- the persistent connection ----

    async def _whoami(self, client) -> bool:
        answer = await self._api(client, 'GET', '/open-apis/bot/v3/info')
        me = answer.get('bot') or {}
        if answer.get('code') == 0 and me.get('open_id'):
            self.bot_id = str(me['open_id'])
            self.bot_username = str(me.get('app_name') or '')
            self.loi_danh_tinh = ''
            return True
        why = _explain(answer)
        self.loi_danh_tinh = localefmt.chu(
            f'Lark từ chối App ID / App Secret ({why}).',
            f'Lark refused the App ID / App Secret ({why}).',
        )
        return False

    def _adopt_ping_interval(self, client_config) -> None:
        every = client_config.get('PingInterval')
        if every:
            self._ping_every = float(every)

    async def _endpoint(self, client) -> str:
        reply = await client.post(
            f'{self.base}/callback/ws/endpoint',
            json={'AppID': self.app_id, 'AppSecret': self.app_secret},
            headers={'locale': 'zh'},
        )
        try:
            body = reply.json() or {}
        except Exception:
            body = {'code': reply.status_code, 'msg': f'HTTP {reply.status_code}'}
        data = body.get('data') or {}
        if not data.get('URL') or body.get('code') != 0:
            raise RuntimeError(_explain(body))
        self._adopt_ping_interval(data.get('ClientConfig') or {})
        url = str(data['URL'])
        try:
            ids = parse_qs(urlparse(url).query).get('service_id') or ['0']
            self._service_id = int(ids[0])
        except ValueError:
            self._service_id = 0
        return url

    def _ping_frame(self) -> bytes:
        ping = {'service': self._service_id, 'method': METHOD_CONTROL, 'headers': {'type': 'ping'}}
        return encode_frame(ping)

    async def _keepalive(self, ws):
        """Send pings at Lark's interval until cancelled or the socket breaks."""
        with contextlib.suppress(asyncio.CancelledError, Exception):
            while True:
                await ws.send(self._ping_frame())
                await asyncio.sleep(self._ping_every)

    def ack_frame(self, frame: dict, started: float) -> bytes:
        """The frame sent back with payload {"code": 200}: the reply Lark waits for."""
        took_ms = int((time.monotonic() - started) * 1000)
        echoed = dict(frame)
        echoed['headers'] = {**(frame.get('headers') or {}), 'biz_rt': str(took_ms)}
        echoed['payload'] = json.dumps({'code': 200}).encode()
        return encode_frame(echoed)

    def assemble(self, frame: dict):
        """Rebuild a split event (`sum` > 1). Returns the full payload, or None while parts are missing."""
        headers = frame.get('headers') or {}
        try:
            count = int(headers.get('sum') or 1)
            index = int(headers.get('seq') or 0)
        except ValueError:
            count, index = 1, 0
        chunk = frame.get('payload') or b''
        if count < 2:
            return chunk
        msg_id = headers.get('message_id') or ''
        got = self._parts.setdefault(msg_id, {})
        got[index] = chunk
        if len(got) < count:
            if len(self._parts) > 100:  # forget the oldest event still incomplete
                self._parts.pop(next(iter(self._parts)), None)
            return None
        del self._parts[msg_id]
        return b''.join(got[i] for i in sorted(got))

    def _on_control(self, frame) -> None:
        """Only a pong matters here, since it may bring a new ping interval."""
        if frame['headers'].get('type') == 'pong' and frame['payload']:
            with contextlib.suppress(Exception):
                self._adopt_ping_interval(json.loads(frame['payload']))

    async def _on_socket_message(self, ws, client, raw) -> None:
        """One message off the socket: control frames, event pieces, complete events."""
        if not isinstance(raw, (bytes, bytearray)):
            return
        try:
            frame = decode_frame(raw)
        except Exception as exc:
            _log(f'[lark frame] {type(exc).__name__}: {exc}')
            return
        if frame['method'] == METHOD_CONTROL:
            self._on_control(frame)
            return
        arrived = time.monotonic()
        whole = self.assemble(frame)
        # As in the official SDK only events are acked; card callbacks are someone else's business.
        if whole is None or frame['headers'].get('type') != 'event':
            return
        # Ack at once: an engine turn runs far longer than Lark is willing to wait.
        await ws.send(self.ack_frame(frame, arrived))
        envelope = _loads(whole, _UNREADABLE)
        if envelope is _UNREADABLE:
            return
        asyncio.create_task(self._guarded_event(client, envelope))

    async def _run_socket(self, client, url: str):
        import websockets

        async with websockets.connect(url, max_size=_MAX_FRAME, ping_interval=None) as ws:
            self.status = 'polling'
            self.last_error = ''
            _log(f'[lark] connected as {self.bot_username} ({self.domain})')
            ping_task = asyncio.create_task(self._keepalive(ws))
            try:
                async for raw in _frames(ws):
                    if self._stop:
                        break
                    await self._on_socket_message(ws, client, raw)
            finally:
                ping_task.cancel()

    async def _sign_in(self, client) -> bool:
        """Verify the credentials and the bot identity before any socket is opened."""
        if not self._has_credentials:
            self.status = 'error'
            self.last_error = localefmt.chu(
                'Cần đủ App ID và App Secret.', 'Both App ID and App Secret are needed.'
            )
            return False
        try:
            identified = await self._whoami(client)
        except Exception as exc:
            identified = False
            self.loi_danh_tinh = f'{type(exc).__name__}: {exc}'
        if not identified:
            self.status = 'error'
            self.last_error = self.loi_danh_tinh
        return identified

    async def _connect_once(self, client) -> bool:
        """One socket session: True when it ended cleanly, None after a failure (retry with backoff),
        False when the failure came because the bot is stopping."""
        try:
            await self._run_socket(client, await self._endpoint(client))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._stop:
                return False
            self.status = 'error'
            self.last_error = (handshake_error(exc) or f'{type(exc).__name__}: {exc}')[:300]
            _log(f'[lark socket] {self.last_error}')
            return None
        return True

    async def _supervise(self):
        """Hold a socket open, reconnecting with exponential backoff from 2 s up to RECONNECT_MAX."""
        pause = 2
        async with _http(60.0) as client:
            if not await self._sign_in(client):
                return
            while not self._stop:
                outcome = await self._connect_once(client)
                if outcome is False or self._stop:
                    break
                if outcome:
                    pause = 2
                await asyncio.sleep(pause)
                pause = min(RECONNECT_MAX, pause * 2)
        _log('[lark] stopped')

    async def _guarded_event(self, client, envelope):
        try:
            await self._on_event(client, envelope)
        except Exception as exc:
            _log(f'[lark event] {type(exc).__name__}: {exc}')

    def start(self):
        self._stop = False
        self.status = 'starting'
        running = self._task is not None and not self._task.done()
        if not running:
            self._task = asyncio.create_task(self._supervise())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        for turn in list(self._current.values()):
            if turn and not turn.done():
                turn.cancel()
        self._current.clear()
        self._cho.clear()
        supervisor, self._task = self._task, None
        if supervisor:
            supervisor.cancel()


def handshake_error(e) -> str:
    """Lark refuses a socket with `handshake-status` / `handshake-msg` headers, for instance when the app
    already holds all the connections it may have (a second NAOTA on the same app counts). Returns that
    reason for the owner, or "" for any other error."""
    for holder in (e, getattr(e, 'response', None)):
        headers = getattr(holder, 'headers', None)
        if headers is not None:
            break
    else:
        return ''
    try:
        code = headers.get('handshake-status')
        detail = headers.get('handshake-msg') or ''
    except Exception:
        return ''
    if not code:
        return ''
    refused = localefmt.chu(
        f'Lark từ chối kết nối ({code}): {detail}',
        f'Lark refused the connection ({code}): {detail}',
    )
    return refused.strip()


async def _frames(ws):
    """Socket messages until the socket closes, however it closes (as in discord_bot._frames)."""
    import websockets

    try:
        async for raw in ws:
            yield raw
    except websockets.exceptions.ConnectionClosed:
        return


# Lark error codes, put in words the owner can act on: (Vietnamese, English).
_ERRORS = {
    10003: ('App ID hoặc App Secret sai', 'wrong App ID or App Secret'),
    10014: ('App Secret sai', 'wrong App Secret'),
    99991663: ('token hết hạn hoặc sai', 'expired or invalid token'),
    99991672: (
        'app thiếu quyền, thêm quyền im:message trong console rồi phát hành phiên bản mới',
        'the app lacks a permission: add im:message in the console and publish a new version',
    ),
    230002: ('bot không ở trong nhóm này', 'the bot is not in this chat'),
    230013: (
        'người này chưa thấy được bot (app chưa phát hành tới họ)',
        'this user cannot see the bot (the app is not available to them)',
    ),
}


def _explain(d) -> str:
    body = d if isinstance(d, dict) else {}
    code = body.get('code')
    known = _ERRORS.get(code)
    if known:
        return localefmt.chu(f'{known[0]} ({code})', f'{known[1]} ({code})')
    detail = str(body.get('msg') or body.get('message') or '')[:200]
    if code is None or code == 0:
        return detail or 'unknown error'
    return f'{code}: {detail}'
