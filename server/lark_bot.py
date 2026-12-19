"""Owner control channel over Lark (international) or Feishu (mainland China).

Transport choice: Lark's persistent connection rather than its event webhook.
Naota dials out over a WebSocket, so nothing has to be reachable from the
internet and there is no encrypt key to set up; it behaves like Telegram long
polling or Slack Socket Mode. In the developer console the owner enables
"Receive events through persistent connection" and subscribes to
`im.message.receive_v1`.

Credentials: the App ID (`cli_...`) and App Secret of one custom app, plus a
choice of cloud. Feishu (open.feishu.cn) and Lark (open.larksuite.com) are two
separate platforms, so an app created on one is unknown to the other.

Frames on the socket are protobuf `pbbp2.Frame` messages. Rather than pull in
the whole `lark-oapi` SDK (with an event loop of its own in a thread) for a
handful of fields, `encode_frame` and `decode_frame` handle the one message
type by hand:

    Frame  { 1 SeqID uint64, 2 LogID uint64, 3 service int32, 4 method int32,
             5 headers repeated Header, 6 payload_encoding string, 7 payload_type string,
             8 payload bytes, 9 LogIDNew string }
    Header { 1 key string, 2 value string }

Method 0 is a control frame (ping and pong), method 1 carries data. A data
frame has headers `type` (event or card), `message_id`, and `sum`/`seq` when a
big event arrives in pieces. Lark resends any data frame that is not echoed
back with the payload `{"code": 200}`.

LarkBot follows the same transport contract as TelegramBot and SlackBot
(see `bot_gateway`).
"""

from __future__ import annotations

import asyncio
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

MAX_MSG = 3800
MAX_DEDUPE = 2000
MAX_DOWNLOAD_MB = 20
RECONNECT_MAX = 120
PING_DEFAULT = 120.0

METHOD_CONTROL = 0
METHOD_DATA = 1

_MESSAGES_PATH = '/open-apis/im/v1/messages'
_IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ---- protobuf encoding of pbbp2.Frame ----

_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_LENGTH = 2
_WIRE_FIXED32 = 5

# Numeric fields, always written in this order (the SDK does the same).
_NUMERIC_FIELDS = (('seq_id', 1), ('log_id', 2), ('service', 3), ('method', 4))
# Optional string fields written after the headers, and the payload slot.
_TEXT_FIELDS = (('payload_encoding', 6), ('payload_type', 7))
_PAYLOAD_FIELD = 8
_LOG_ID_NEW_FIELD = 9
_HEADER_FIELD = 5


def _encode_varint(value: int) -> bytes:
    remaining = value & 0xFFFFFFFFFFFFFFFF  # negative numbers wrap like uint64
    encoded = bytearray()
    while remaining > 0x7F:
        encoded.append((remaining & 0x7F) | 0x80)
        remaining >>= 7
    encoded.append(remaining)
    return bytes(encoded)


def _decode_varint(data: bytes, pos: int):
    value = 0
    for shift in range(0, 71, 7):
        if pos >= len(data):
            raise ValueError('truncated varint')
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
    raise ValueError('varint too long')


def _tag(field_number: int, wire_type: int) -> bytes:
    return _encode_varint(field_number << 3 | wire_type)


def _length_delimited(field_number: int, blob: bytes) -> bytes:
    return b''.join((_tag(field_number, _WIRE_LENGTH), _encode_varint(len(blob)), blob))


def _utf8(value) -> bytes:
    return str(value).encode()


def encode_frame(f: dict) -> bytes:
    pieces = [
        _tag(number, _WIRE_VARINT) + _encode_varint(int(f.get(name) or 0))
        for name, number in _NUMERIC_FIELDS
    ]
    for key, value in (f.get('headers') or {}).items():
        header = _length_delimited(1, _utf8(key)) + _length_delimited(2, _utf8(value))
        pieces.append(_length_delimited(_HEADER_FIELD, header))
    for name, number in _TEXT_FIELDS:
        if f.get(name):
            pieces.append(_length_delimited(number, _utf8(f[name])))
    if f.get('payload') is not None:
        pieces.append(_length_delimited(_PAYLOAD_FIELD, bytes(f['payload'])))
    if f.get('log_id_new'):
        pieces.append(_length_delimited(_LOG_ID_NEW_FIELD, _utf8(f['log_id_new'])))
    return b''.join(pieces)


# Bytes taken by fixed-width wire types.
_FIXED_WIDTH = {_WIRE_FIXED64: 8, _WIRE_FIXED32: 4}


def _iter_fields(data: bytes):
    """Yield (field number, raw value) for every field of a protobuf message."""
    pos = 0
    end = len(data)
    while pos < end:
        key, pos = _decode_varint(data, pos)
        field_number, wire_type = key >> 3, key & 7
        if wire_type == _WIRE_VARINT:
            value, pos = _decode_varint(data, pos)
        elif wire_type == _WIRE_LENGTH:
            size, pos = _decode_varint(data, pos)
            value = data[pos : pos + size]
            pos += size
        elif wire_type in _FIXED_WIDTH:
            width = _FIXED_WIDTH[wire_type]
            value = data[pos : pos + width]
            pos += width
        else:
            raise ValueError(f'unsupported wire type {wire_type}')
        yield field_number, value


def _as_text(raw) -> str:
    return bytes(raw).decode('utf-8', 'replace')


def decode_frame(buf: bytes) -> dict:
    frame = {name: 0 for name, _ in _NUMERIC_FIELDS}
    frame.update(headers={}, payload=b'', payload_encoding='', payload_type='', log_id_new='')
    numeric_by_number = {number: name for name, number in _NUMERIC_FIELDS}
    text_by_number = {number: name for name, number in _TEXT_FIELDS}
    text_by_number[_LOG_ID_NEW_FIELD] = 'log_id_new'
    for number, value in _iter_fields(bytes(buf)):
        if number in numeric_by_number:
            frame[numeric_by_number[number]] = value
        elif number == _HEADER_FIELD:
            parts = dict(_iter_fields(value))
            frame['headers'][_as_text(parts.get(1, b''))] = _as_text(parts.get(2, b''))
        elif number in text_by_number:
            frame[text_by_number[number]] = _as_text(value)
        elif number == _PAYLOAD_FIELD:
            frame['payload'] = bytes(value)
    return frame


# ---- outgoing text ----


def _split_text(text: str, size: int = MAX_MSG) -> list:
    """Cut a long reply into pieces Lark accepts, preferring paragraph breaks,
    then line breaks, and only then a hard cut."""
    rest = str(text or '')
    if len(rest) <= size:
        return [rest]
    pieces = []
    half = size // 2
    while len(rest) > size:
        cut = rest.rfind('\n\n', 0, size)
        if cut < half:
            cut = rest.rfind('\n', 0, size)
        if cut < half:
            cut = size
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip('\n')
    if rest.strip():
        pieces.append(rest)
    return pieces


def card_content(md: str) -> str:
    """Wrap Markdown in a one-element message card. Cards are the only Lark
    message kind that renders the Markdown engines produce (bold, links, lists,
    code); a plain `text` message would show the raw asterisks."""
    card = {
        'config': {'wide_screen_mode': True},
        'elements': [{'tag': 'markdown', 'content': md}],
    }
    return json.dumps(card, ensure_ascii=False)


# Lark ids say what they are in the prefix: oc_ chat, ou_ open_id, on_ union_id.
_ID_KIND_BY_PREFIX = {'ou_': 'open_id', 'on_': 'union_id'}


def receive_id_type(target: str) -> str:
    return _ID_KIND_BY_PREFIX.get(str(target or '')[:3], 'chat_id')


class LarkBot(HangLuot):
    """Implements the TelegramBot contract (start, stop, status, last_error,
    _task, send_text, send_file) plus what `bot_gateway.HangLuot` expects."""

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
        credentials = token if isinstance(token, dict) else {}
        self.app_id = str(credentials.get('app_id') or '').strip()
        self.app_secret = str(credentials.get('app_secret') or '').strip()
        chosen_cloud = credentials.get('domain')
        self.domain = chosen_cloud if chosen_cloud in DOMAINS else 'lark'
        self.base = DOMAINS[self.domain]
        self.giau_trang_thai = bool(giau_trang_thai)
        self.chat_ids = parse_chat_ids(chat_id)
        self.commands = list(commands or [])
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.callback_fn = None  # Lark has no inline buttons to call back from
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.download_dir = download_dir
        self.stt_fn = stt_fn

        # run state
        self._task = None
        self._current = {}
        self._cho = {}
        self._stop = False
        self.status = 'off'  # off | starting | polling | error | stopped
        self.last_error = ''

        # identity, filled by _whoami
        self.bot_id = ''  # the bot's open_id, which mentions refer to
        self.bot_username = ''
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False

        # message bookkeeping
        self._seen = set()
        self._seen_order = deque()
        self._reply_to = {}  # chat -> message id to thread the answer under (groups)
        self._parts = {}  # message_id -> {seq: bytes} while a split event arrives
        self._names = {}  # "u:<open_id>" / "c:<chat_id>" -> display name (customer bots)

        # auth and socket
        self._token = ''
        self._token_exp = 0.0
        self._ping_every = PING_DEFAULT
        self._service_id = 0

    # ---- authentication and Open API calls ----

    async def _tenant_token(self, client) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        try:
            reply = await client.post(
                f'{self.base}/open-apis/auth/v3/tenant_access_token/internal',
                json={'app_id': self.app_id, 'app_secret': self.app_secret},
            )
            body = reply.json() or {}
        except Exception as exc:
            raise RuntimeError(f'{type(exc).__name__}: {exc}')
        granted = body.get('tenant_access_token')
        if body.get('code') != 0 or not granted:
            raise RuntimeError(_explain(body))
        self._token = str(granted)
        self._token_exp = time.time() + float(body.get('expire') or 3600)
        return self._token

    async def _auth_header(self, client) -> dict:
        return {'Authorization': f'Bearer {await self._tenant_token(client)}'}

    async def _api(self, client, method, path, **kw):
        """Call the Open API once. The result is always a dict; any failure has a
        non-zero `code`."""
        try:
            headers = await self._auth_header(client)
        except Exception as exc:
            return {'code': -1, 'msg': str(exc)}
        try:
            reply = await client.request(method, self.base + path, headers=headers, **kw)
        except Exception as exc:
            return {'code': -1, 'msg': f'{type(exc).__name__}: {exc}'}
        try:
            body = reply.json()
        except Exception:
            status = reply.status_code
            return {'code': status or -1, 'msg': f'HTTP {status}', 'raw': reply.content}
        if isinstance(body, dict):
            return body
        return {'code': -1, 'msg': 'bad response'}

    async def _create_message(self, client, chat, msg_type, content):
        """Start a new message in `chat` (not a reply)."""
        return await self._api(
            client,
            'POST',
            _MESSAGES_PATH,
            params={'receive_id_type': receive_id_type(chat)},
            json={'receive_id': chat, 'msg_type': msg_type, 'content': content},
        )

    async def _deliver_chunk(self, client, chat, text, reply_to=None):
        """Send one piece as a Markdown card, falling back to plain text when the
        card is refused. Returns the last API answer."""
        attempts = (
            ('interactive', card_content(text)),
            ('text', json.dumps({'text': text}, ensure_ascii=False)),
        )
        for msg_type, content in attempts:
            if reply_to:
                answer = await self._api(
                    client,
                    'POST',
                    f'{_MESSAGES_PATH}/{reply_to}/reply',
                    json={'msg_type': msg_type, 'content': content},
                )
            else:
                answer = await self._create_message(client, chat, msg_type, content)
            if answer.get('code') == 0:
                break
        return answer

    async def _send(self, client, chat, text, reply_markup=None):
        if self.giau_trang_thai and not str(text or '').strip():
            return
        body = text or localefmt.chu('(không có nội dung)', '(no content)')
        thread_under = self._reply_to.get(chat)
        for index, piece in enumerate(_split_text(body)):
            answer = await self._deliver_chunk(
                client, chat, piece, thread_under if index == 0 else None
            )
            if answer.get('code') != 0:
                print(f'[lark send] {_explain(answer)}', file=sys.stderr)

    async def send_text(self, chat, text):
        """Send a single message outside a turn, to a chat id (oc_) seen in a turn
        or an open_id (ou_) from the allow-list. Returns (ok, error)."""
        message = str(text or '').strip()
        if not message:
            return False, 'empty message'
        if not self.app_id or not self.app_secret:
            return False, localefmt.chu(
                'thiếu App ID hoặc App Secret của Lark', 'missing Lark App ID or App Secret'
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            for piece in _split_text(message):
                answer = await self._deliver_chunk(client, chat, piece)
                if answer.get('code') != 0:
                    return False, _explain(answer)
        return True, ''

    async def _upload(self, client, name, data, as_image):
        """Upload a file and return (API answer, message type, content dict)."""
        if as_image:
            answer = await self._api(
                client,
                'POST',
                '/open-apis/im/v1/images',
                data={'image_type': 'message'},
                files={'image': (name, data)},
            )
            key = (answer.get('data') or {}).get('image_key') or ''
            return answer, key, 'image', {'image_key': key}
        answer = await self._api(
            client,
            'POST',
            '/open-apis/im/v1/files',
            data={'file_type': 'stream', 'file_name': name},
            files={'file': (name, data)},
        )
        key = (answer.get('data') or {}).get('file_key') or ''
        return answer, key, 'file', {'file_key': key}

    async def send_file(self, path, caption='', chat=None):
        """Upload, then post it: pictures as `image`, anything else as `file`.
        Returns (ok, error)."""
        if not chat:
            chat = self.chat_ids[0] if self.chat_ids else ''
        if not chat:
            return False, 'no chat to send to'
        source = Path(str(path))
        try:
            if not source.is_file():
                return False, f'file not found: {path}'
            data = source.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        as_image = source.suffix.lower() in _IMAGE_SUFFIXES
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            uploaded, key, msg_type, content = await self._upload(
                client, source.name, data, as_image
            )
            if uploaded.get('code') != 0 or not key:
                return False, _explain(uploaded)
            posted = await self._create_message(client, chat, msg_type, json.dumps(content))
            if posted.get('code') != 0:
                return False, _explain(posted)
            if caption:
                await self._deliver_chunk(client, chat, str(caption))
        return True, ''

    # ---- incoming messages ----

    def _is_duplicate(self, key) -> bool:
        """Remember the last MAX_DEDUPE message ids so a redelivery is answered once."""
        if not key:
            return False
        already = key in self._seen
        if not already:
            self._remember(key)
        return already

    def _remember(self, key) -> None:
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > MAX_DEDUPE:
            self._seen.discard(self._seen_order.popleft())

    def _addresses_bot(self, msg) -> bool:
        if not self.bot_id:
            return False
        for mention in msg.get('mentions') or []:
            mentioned_id = ((mention or {}).get('id') or {}).get('open_id') or ''
            if str(mentioned_id) == self.bot_id:
                return True
        return False

    @staticmethod
    def _drop_mention_keys(text, msg) -> str:
        """Remove the `@_user_N` placeholders Lark puts where mentions were."""
        for mention in msg.get('mentions') or []:
            placeholder = str((mention or {}).get('key') or '')
            if placeholder:
                text = text.replace(placeholder, '')
        return re.sub(r'\s{2,}', ' ', text).strip()

    def build_meta(self, ev) -> dict:
        message = ev.get('message') or {}
        sender_ids = (ev.get('sender') or {}).get('sender_id') or {}
        is_direct = str(message.get('chat_type') or '') == 'p2p'
        return {
            'platform': 'lark',
            'chat_id': str(message.get('chat_id') or ''),
            'chat_type': 'private' if is_direct else 'group',
            'chat_title': '',
            'user_name': '',
            'username': '',
            'user_id': str(sender_ids.get('open_id') or ''),
            'message_id': str(message.get('message_id') or ''),
            'bot_username': self.bot_username,
            'mentioned': self._addresses_bot(message),
            'reply_to_bot': False,
        }

    async def _cached_name(self, client, cache_key, path, pick):
        """Look a display name up once; misses (say, a missing permission) are
        cached too, so they cost one call per person rather than per message."""
        cache = self._names
        if cache_key not in cache:
            if len(cache) > 500:
                cache.clear()
            answer = await self._api(client, 'GET', path)
            found = pick(answer.get('data') or {}) if answer.get('code') == 0 else ''
            cache[cache_key] = str(found or '')
        return cache[cache_key]

    async def _resolve_names(self, client, meta) -> None:
        """Customer bots: fill in who wrote and which group it was, so the inbox
        shows names instead of `ou_...` ids. Without the contact/chat read
        permissions the lookups fail quietly and the ids stay."""
        sender = meta.get('user_id') or ''
        if sender and not meta.get('user_name'):
            name = await self._cached_name(
                client,
                f'u:{sender}',
                f'/open-apis/contact/v3/users/{sender}?user_id_type=open_id',
                lambda data: (data.get('user') or {}).get('name'),
            )
            meta['user_name'] = meta['username'] = name
        group = meta.get('chat_id') or ''
        if group and meta.get('chat_type') == 'group' and not meta.get('chat_title'):
            meta['chat_title'] = await self._cached_name(
                client,
                f'c:{group}',
                f'/open-apis/im/v1/chats/{group}',
                lambda data: data.get('name'),
            )

    async def _fetch_resource(self, client, message_id, key, kind) -> bytes:
        reply = await client.get(
            f'{self.base}/open-apis/im/v1/messages/{message_id}/resources/{key}',
            params={'type': kind},
            headers=await self._auth_header(client),
            timeout=httpx.Timeout(180.0),
        )
        reply.raise_for_status()
        if len(reply.content) > MAX_DOWNLOAD_MB * 1024 * 1024:
            raise ValueError(f'> {MAX_DOWNLOAD_MB}MB')
        return reply.content

    @staticmethod
    def _rich_text(content) -> str:
        """Flatten a `post` message: a title plus lines of text and link runs.
        The body sits under "content", or under a locale key when there is none."""
        if 'content' in content:
            rows = content.get('content')
        else:
            rows = next(iter(content.values()), {}).get('content', [])
        lines = [str(content.get('title') or '')]
        for row in rows or []:
            runs = (
                str(run.get('text') or run.get('href') or '')
                for run in row or []
                if isinstance(run, dict)
            )
            lines.append(''.join(runs))
        return '\n'.join(line for line in lines if line)

    async def _transcribe(self, data, name) -> str:
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            result = await self.stt_fn(data, name)
        except Exception as exc:
            result = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        result = result or {}
        if result.get('ok'):
            return stt.khoi_thoai(result.get('text'), 'Lark')
        return result.get('noi_voi_naota') or stt.loi_thanh_dong('loi')

    def _inbox_folder(self, chat) -> Path:
        """Where attachments from `chat` are stored (download_dir may be per chat)."""
        folder = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        return Path(folder) if folder else Path('lark-inbox')

    async def message_text(self, client, msg, meta) -> str:
        """What the user said: text as is, attachments downloaded, voice transcribed."""
        kind = str(msg.get('message_type') or '')
        try:
            content = json.loads(msg.get('content') or '{}')
        except Exception:
            content = {}
        if kind == 'text':
            return self._drop_mention_keys(str(content.get('text') or ''), msg)
        if kind == 'post':
            return self._drop_mention_keys(self._rich_text(content), msg)
        if kind not in ('image', 'file', 'audio', 'media'):
            return ''

        is_image = kind == 'image'
        key = content.get('image_key') if is_image else content.get('file_key')
        name = str(content.get('file_name') or f'{kind}_{int(time.time())}')
        default_suffix = {'image': '.jpg', 'audio': '.opus'}.get(kind)
        if default_suffix and '.' not in name:
            name += default_suffix
        try:
            data = await self._fetch_resource(
                client,
                str(msg.get('message_id') or ''),
                key,
                'image' if is_image else 'file',
            )
        except Exception as exc:
            return f'[{name}: download failed, {type(exc).__name__}]'
        if kind == 'audio':
            return await self._transcribe(data, name)
        inbox = self._inbox_folder(meta.get('chat_id', ''))
        inbox.mkdir(parents=True, exist_ok=True)
        dest = inbox / _UNSAFE_FILENAME_CHARS.sub('_', f'lark_{int(time.time())}_{name}')
        dest.write_bytes(data)
        return localefmt.chu(
            f'[Người dùng gửi file qua Lark, đã tải về: {dest}]',
            f'[The user sent a file on Lark, downloaded to: {dest}]',
        )

    async def _on_event(self, client, envelope):
        header = envelope.get('header') or {}
        if header.get('event_type') != 'im.message.receive_v1':
            return
        event = envelope.get('event') or {}
        sender_type = str((event.get('sender') or {}).get('sender_type') or '')
        if sender_type not in ('', 'user'):
            return  # our own messages, or another app's
        meta = self.build_meta(event)
        chat = meta['chat_id']
        if not chat or self._is_duplicate(meta['message_id'] or header.get('event_id')):
            return
        in_group = meta['chat_type'] != 'private'
        if in_group and not meta['mentioned'] and not self.giau_trang_thai:
            return  # owner channel in a group: only answer when @mentioned
        allowed = self.chat_ids
        if allowed and meta['user_id'] not in allowed and chat not in allowed:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot Naota này.',
                'You are not allowed to use this Naota bot.',
            )
            await self._send(client, chat, refusal)
            return
        if self.giau_trang_thai:
            await self._resolve_names(client, meta)
        text = await self.message_text(client, event.get('message') or {}, meta)
        # "!cmd" works as "/cmd", since Lark clients grab a leading slash
        if len(text) > 1 and text[0] == '!' and text[1].isalpha():
            text = '/' + text[1:]
        if not text:
            return
        self._reply_to[chat] = meta['message_id'] if in_group else None
        await self._dispatch(client, chat, text, meta)

    # ---- a single turn ----

    async def _react_working(self, client, message_id):
        """Bots get no typing indicator on Lark, so a reaction on the question
        shows the turn is under way. Returns the reaction id to remove later."""
        answer = await self._api(
            client,
            'POST',
            f'{_MESSAGES_PATH}/{message_id}/reactions',
            json={'reaction_type': {'emoji_type': 'OnIt'}},
        )
        if answer.get('code') != 0:
            return None
        return (answer.get('data') or {}).get('reaction_id')

    async def _handle_turn(self, client, chat, text, meta=None):
        tools_used = []
        began = time.monotonic()
        message_id = (meta or {}).get('message_id')
        reaction = None
        if message_id and not self.giau_trang_thai:
            reaction = await self._react_working(client, message_id)

        async def progress(update):
            tool = ten_tool(update)
            if tool and tool not in tools_used:
                tools_used.append(tool)

        try:
            reply = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f'[lark turn failed] {type(exc).__name__}: {exc}', file=sys.stderr)
            from telegram_bot import CAU_LOI_NGUOI_THAT

            if self.giau_trang_thai:
                reply = CAU_LOI_NGUOI_THAT
            else:
                reply = f'⚠ {type(exc).__name__}: {exc}'
        finally:
            if reaction:
                await self._api(
                    client, 'DELETE', f'{_MESSAGES_PATH}/{message_id}/reactions/{reaction}'
                )

        attachments = []
        quiet = False
        if isinstance(reply, dict):
            attachments = reply.get('files') or []
            quiet = bool(reply.get('im_lang'))
            reply = reply.get('text') or ''
        has_words = bool(str(reply or '').strip())
        if quiet and not has_words and not attachments:
            return
        if tools_used and not self.giau_trang_thai and trace_wanted():
            trail = dong_vet(tools_used, time.monotonic() - began)
            reply = f"{reply}\n\n<font color='grey'>{trail}</font>"
            has_words = True
        if has_words or not attachments:
            await self._send(client, chat, reply)
        for item in attachments:
            if isinstance(item, dict):
                file_path, caption = item.get('path'), item.get('caption', '')
            else:
                file_path, caption = item, ''
            ok, err = await self.send_file(file_path, caption, chat=chat)
            if ok:
                continue
            print(f'[lark send file] {file_path}: {err}', file=sys.stderr)
            if not self.giau_trang_thai:
                await self._send(client, chat, f'⚠ {Path(str(file_path)).name}: {err}')

    # ---- persistent connection ----

    async def _whoami(self, client) -> bool:
        answer = await self._api(client, 'GET', '/open-apis/bot/v3/info')
        bot = answer.get('bot') or {}
        if answer.get('code') != 0 or not bot.get('open_id'):
            reason = _explain(answer)
            self.loi_danh_tinh = localefmt.chu(
                f'Lark từ chối App ID / App Secret ({reason}).',
                f'Lark refused the App ID / App Secret ({reason}).',
            )
            return False
        self.bot_id = str(bot['open_id'])
        self.bot_username = str(bot.get('app_name') or '')
        self.loi_danh_tinh = ''
        return True

    def _adopt_ping_interval(self, client_config) -> None:
        if client_config.get('PingInterval'):
            self._ping_every = float(client_config['PingInterval'])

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
        if body.get('code') != 0 or not data.get('URL'):
            raise RuntimeError(_explain(body))
        self._adopt_ping_interval(data.get('ClientConfig') or {})
        socket_url = str(data['URL'])
        try:
            service = parse_qs(urlparse(socket_url).query).get('service_id') or ['0']
            self._service_id = int(service[0])
        except ValueError:
            self._service_id = 0
        return socket_url

    def _ping_frame(self) -> bytes:
        return encode_frame(
            {'service': self._service_id, 'method': METHOD_CONTROL, 'headers': {'type': 'ping'}}
        )

    async def _keepalive(self, ws):
        """Ping on Lark's schedule until cancelled or the socket fails."""
        try:
            while True:
                await ws.send(self._ping_frame())
                await asyncio.sleep(self._ping_every)
        except (asyncio.CancelledError, Exception):
            pass

    def ack_frame(self, frame: dict, started: float) -> bytes:
        """Echo the frame back with payload {"code": 200}, which is what Lark waits for."""
        elapsed_ms = int((time.monotonic() - started) * 1000)
        headers = {**(frame.get('headers') or {}), 'biz_rt': str(elapsed_ms)}
        ok_payload = json.dumps({'code': 200}).encode()
        return encode_frame({**frame, 'headers': headers, 'payload': ok_payload})

    def assemble(self, frame: dict):
        """Put a split event (`sum` > 1) back together. Returns the whole payload,
        or None while pieces are still missing."""
        headers = frame.get('headers') or {}
        try:
            total, seq = int(headers.get('sum') or 1), int(headers.get('seq') or 0)
        except ValueError:
            total, seq = 1, 0
        piece = frame.get('payload') or b''
        if total <= 1:
            return piece
        message_id = headers.get('message_id') or ''
        pieces = self._parts.setdefault(message_id, {})
        pieces[seq] = piece
        if len(pieces) >= total:
            del self._parts[message_id]
            return b''.join(pieces[index] for index in sorted(pieces))
        if len(self._parts) > 100:  # drop the oldest unfinished event
            self._parts.pop(next(iter(self._parts)), None)
        return None

    def _on_control(self, frame) -> None:
        """A pong may carry a new ping interval; nothing else needs handling."""
        if frame['headers'].get('type') != 'pong' or not frame['payload']:
            return
        try:
            self._adopt_ping_interval(json.loads(frame['payload']))
        except Exception:
            pass

    async def _on_socket_message(self, ws, client, raw) -> None:
        """Handle one message from the socket: pings, event pieces, whole events."""
        if not isinstance(raw, (bytes, bytearray)):
            return
        try:
            frame = decode_frame(raw)
        except Exception as exc:
            print(f'[lark frame] {type(exc).__name__}: {exc}', file=sys.stderr)
            return
        if frame['method'] == METHOD_CONTROL:
            self._on_control(frame)
            return
        received = time.monotonic()
        payload = self.assemble(frame)
        # Like the official SDK we ack events only; a card callback belongs to
        # whoever handles cards.
        is_event = frame['headers'].get('type') == 'event'
        if payload is None or not is_event:
            return
        # Ack straight away: the engine turn takes far longer than Lark waits.
        await ws.send(self.ack_frame(frame, received))
        try:
            envelope = json.loads(payload)
        except Exception:
            return
        asyncio.create_task(self._guarded_event(client, envelope))

    async def _run_socket(self, client, url: str):
        import websockets

        limit = 16 * 1024 * 1024
        async with websockets.connect(url, max_size=limit, ping_interval=None) as ws:
            self.status, self.last_error = 'polling', ''
            print(f'[lark] connected as {self.bot_username} ({self.domain})', file=sys.stderr)
            keepalive = asyncio.create_task(self._keepalive(ws))
            try:
                async for raw in _frames(ws):
                    if self._stop:
                        break
                    await self._on_socket_message(ws, client, raw)
            finally:
                keepalive.cancel()

    async def _sign_in(self, client) -> bool:
        """Check credentials and identity before opening any socket."""
        if not (self.app_id and self.app_secret):
            self.status = 'error'
            self.last_error = localefmt.chu(
                'Cần đủ App ID và App Secret.', 'Both App ID and App Secret are needed.'
            )
            return False
        try:
            known = await self._whoami(client)
        except Exception as exc:
            known, self.loi_danh_tinh = False, f'{type(exc).__name__}: {exc}'
        if not known:
            self.status = 'error'
            self.last_error = self.loi_danh_tinh
        return known

    async def _supervise(self):
        """Keep a socket open, reconnecting with exponential backoff (2 s up to RECONNECT_MAX)."""
        delay = 2
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            if not await self._sign_in(client):
                return
            while not self._stop:
                try:
                    await self._run_socket(client, await self._endpoint(client))
                    delay = 2
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stop:
                        break
                    self.status = 'error'
                    described = handshake_error(exc) or f'{type(exc).__name__}: {exc}'
                    self.last_error = described[:300]
                    print(f'[lark socket] {self.last_error}', file=sys.stderr)
                if self._stop:
                    break
                await asyncio.sleep(delay)
                delay = min(RECONNECT_MAX, delay * 2)
        print('[lark] stopped', file=sys.stderr)

    async def _guarded_event(self, client, envelope):
        try:
            await self._on_event(client, envelope)
        except Exception as exc:
            print(f'[lark event] {type(exc).__name__}: {exc}', file=sys.stderr)

    def start(self):
        self._stop = False
        self.status = 'starting'
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._supervise())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        running = [task for task in self._current.values() if task and not task.done()]
        for task in running:
            task.cancel()
        self._current.clear()
        self._cho.clear()
        if self._task:
            self._task.cancel()
            self._task = None


def handshake_error(e) -> str:
    """Lark turns a socket down with `handshake-status` / `handshake-msg` headers,
    for example when the app already has as many connections as it is allowed
    (a second Naota on the same app counts). Returns that reason for the owner,
    or "" for any other kind of error."""
    headers = getattr(e, 'headers', None)
    if headers is None:
        headers = getattr(getattr(e, 'response', None), 'headers', None)
    if headers is None:
        return ''
    try:
        status = headers.get('handshake-status')
        detail = headers.get('handshake-msg') or ''
    except Exception:
        return ''
    if not status:
        return ''
    return localefmt.chu(
        f'Lark từ chối kết nối ({status}): {detail}',
        f'Lark refused the connection ({status}): {detail}',
    ).strip()


async def _frames(ws):
    """Yield socket messages until the socket closes, however it closes
    (same approach as discord_bot._frames)."""
    import websockets

    try:
        async for raw in ws:
            yield raw
    except websockets.exceptions.ConnectionClosed:
        return


# Lark error codes, explained in words the owner can act on.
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
    answer = d if isinstance(d, dict) else {}
    code = answer.get('code')
    if code in _ERRORS:
        vi, en = _ERRORS[code]
        return localefmt.chu(f'{vi} ({code})', f'{en} ({code})')
    detail = str(answer.get('msg') or answer.get('message') or '')[:200]
    if code in (None, 0):
        return detail or 'unknown error'
    return f'{code}: {detail}'
