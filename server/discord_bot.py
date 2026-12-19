"""Discord as a control channel for the owner.

NAOSO connects OUT to Discord's Gateway over a WebSocket rather than waiting for an
Interactions webhook. That way it runs on a laptop or behind NAT with no public address (just
like Telegram long polling and Slack Socket Mode), and it hears plain messages, not only slash
commands.

The only credential is the bot token from the Developer Portal's Bot tab. The bot subscribes to
GUILDS, GUILD_MESSAGES and DIRECT_MESSAGES and nothing privileged. Even without MESSAGE_CONTENT,
Discord hands over the text of direct messages and of server messages that @mention the bot,
which are precisely the turns this channel answers. So the owner never has to enable a
privileged intent, a switch that also triggers a review once a bot sits in 100+ servers.

`DiscordBot` follows the same transport contract as `TelegramBot` and `SlackBot` (see
`bot_gateway`), which lets `owner_channels` run it without caring which platform it is.

Where Discord behaves differently from Slack:
  1. Keeping the socket alive is our job. HELLO gives a heartbeat interval and Discord drops
     clients that miss beats; a beat that never got its ACK means the socket is dead, so we
     reconnect.
  2. After a drop we RESUME (op 6) when Discord permits it, so messages sent meanwhile are
     replayed rather than lost. Otherwise we IDENTIFY from scratch.
  3. A message holds at most 2000 characters; longer answers are split.
  4. Discord renders Markdown on its own, so text is sent untouched.
  5. Writing to a user directly first needs a DM channel (POST /users/@me/channels). That is
     how background results reach an owner listed by user id.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import sys
import time
from pathlib import Path

import httpx

import localefmt
import stt
from bot_gateway import HangLuot, dong_vet, parse_chat_ids, ten_tool, trace_wanted

API = 'https://discord.com/api/v10'
GATEWAY_QS = '/?v=10&encoding=json'

# Bits for GUILDS (0), GUILD_MESSAGES (9) and DIRECT_MESSAGES (12); none of them privileged.
INTENTS = sum(1 << bit for bit in (0, 9, 12))

# Discord refuses anything over 2000 characters; the margin leaves space for a code fence.
MAX_MSG = 1900
_SEEN_IDS_CAP = 2000
_INBOUND_FILE_MB = 20
# Upload cap of a server that has no boosts.
MAX_UPLOAD_MB = 10
# The typing indicator fades after roughly ten seconds.
TYPING_EVERY = 8.0
_BACKOFF_CAP_S = 60

# Gateway opcodes this client reacts to.
_OP_DISPATCH = 0
_OP_HEARTBEAT = 1
_OP_IDENTIFY = 2
_OP_RESUME = 6
_OP_RECONNECT = 7
_OP_INVALID_SESSION = 9
_OP_HELLO = 10
_OP_HEARTBEAT_ACK = 11

# Message types that count as a turn: a normal message (0) and a reply (19). Joins, pins and
# thread notices are left alone.
_TURN_MESSAGE_TYPES = (0, 19)

_BAD_TOKEN = (
    'Discord từ chối bot token (token sai hoặc đã đổi).',
    'Discord rejected the bot token (wrong or regenerated token).',
)

# Socket close codes where retrying is pointless until the owner changes something.
_CLOSE_NEEDS_OWNER = {
    4004: _BAD_TOKEN,
    4010: ('Discord báo shard không hợp lệ.', 'Discord reported an invalid shard.'),
    4011: (
        'Bot đã ở quá nhiều server, cần chia shard.',
        'The bot is in too many servers and needs sharding.',
    ),
    4012: ('Phiên bản Gateway không hợp lệ.', 'Invalid Gateway version.'),
    4013: ('Intent không hợp lệ.', 'Invalid intents.'),
    4014: (
        'Bot đang xin một intent chưa được bật trong Developer Portal.',
        'The bot asks for an intent that is not enabled in the Developer Portal.',
    ),
}
# Close codes meaning the old session cannot be resumed (bad sequence, session timed out).
_CLOSE_FORGETS_SESSION = (4007, 4009)
# Our own close code when we drop a socket on purpose; it keeps the session resumable.
_CLOSE_FOR_RESUME = 4000

_MENTION_TAG = re.compile(r'<@!?(\d+)>')
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SENT_OK = (200, 201)
# Errors on a first send that mean the id is a user, not a channel the bot can post in.
_NOT_A_CHANNEL_CODES = (10003, 50001)
_FENCE = '```'


def _cut_point(text: str, size: int) -> int:
    """Where to split: the last paragraph break, line break or space past the halfway mark."""
    half = size // 2
    for separator in ('\n\n', '\n', ' '):
        position = text.rfind(separator, 0, size)
        if position >= half:
            return position
    return size


def _chunks(text: str, size: int = MAX_MSG) -> list:
    """Split a long answer into messages Discord accepts.

    Breaks fall on paragraphs or lines where possible and never inside a word. When a cut lands
    inside a ``` block, the block is closed before the cut and reopened after it, so both halves
    still render as code.
    """
    remaining = str(text or '')
    if len(remaining) <= size:
        return [remaining]
    pieces = []
    while len(remaining) > size:
        cut = _cut_point(remaining, size)
        head = remaining[:cut].rstrip()
        remaining = remaining[cut:].lstrip('\n')
        if head.count(_FENCE) % 2:
            head = f'{head}\n{_FENCE}'
            remaining = f'{_FENCE}\n{remaining}'
        pieces.append(head)
    if remaining.strip():
        pieces.append(remaining)
    return pieces


def _clean_token(raw) -> str:
    """The bare token, also when it was pasted with Discord's "Bot " prefix."""
    token = str(raw or '').strip()
    if token.lower().startswith('bot '):
        token = token[4:].strip()
    return token


def _retry_after(response) -> float:
    try:
        return float((response.json() or {}).get('retry_after') or 1)
    except Exception:
        return 1.0


class DiscordBot(HangLuot):
    """A Discord transport with the `TelegramBot` contract.

    It offers start(), stop(), status, last_error, _task, send_text and send_file, plus the
    attributes `bot_gateway.HangLuot` relies on.
    """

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
        self.token = _clean_token(token)
        self.bot_id = ''
        self.bot_username = ''
        # Callbacks the gateway drives; there are no buttons, so no callback handler.
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.callback_fn = None
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.stt_fn = stt_fn
        self.download_dir = download_dir
        self.commands = list(commands or [])
        self.chat_ids = parse_chat_ids(chat_id)
        self.giau_trang_thai = bool(giau_trang_thai)
        self.doc_moi_tin_nhom = False
        # Lifecycle, read by HangLuot and the supervisor. status moves through
        # off, starting, polling, error and stopped.
        self.status = 'off'
        self.last_error = ''
        self.loi_danh_tinh = ''
        self._stop = False
        self._task = None
        self._current = {}
        self._cho = {}
        # Message ids already handled, oldest first (dicts keep insertion order).
        self._recent_ids = {}
        # In server channels the answer quotes the message it answers: channel -> message id.
        self._reply_to = {}
        # Ids of the bot's own recent messages, to notice when someone replies to the bot.
        self._own_message_ids = {}
        # user id -> id of the DM channel opened with that user.
        self._dm = {}
        # What a RESUME needs after a dropped connection.
        self._last_seq = None
        self._session_id = ''
        self._resume_url = ''
        self._beat_answered = True

    # REST calls

    def _auth_headers(self) -> dict:
        return {
            'Authorization': f'Bot {self.token}',
            'User-Agent': 'DiscordBot (https://github.com/vuongtex/naota, 1.0)',
        }

    async def _api(self, client, method, path, **kw):
        """Make one REST call and return (status, parsed body or {}).

        On a 429 it sleeps as long as Discord asks (ten seconds at most) and tries once more.
        A network failure is reported as status 0.
        """
        for retried in (False, True):
            try:
                response = await client.request(
                    method, API + path, headers=self._auth_headers(), **kw
                )
            except Exception as exc:
                return 0, {'message': f'{type(exc).__name__}: {exc}'}
            if response.status_code == 429 and not retried:
                await asyncio.sleep(min(_retry_after(response), 10))
                continue
            try:
                parsed = response.json() if response.content else {}
            except Exception:
                parsed = {}
            if not isinstance(parsed, (dict, list)):
                parsed = {}
            return response.status_code, parsed
        return 429, {'message': 'rate limited'}

    def _remember_own_message(self, message_id: str) -> None:
        self._own_message_ids[message_id] = None
        if len(self._own_message_ids) > 500:
            del self._own_message_ids[next(iter(self._own_message_ids))]

    async def _post_chunk(self, client, channel, text, reply_to=None):
        body = {'content': text, 'allowed_mentions': {'parse': []}}
        if reply_to:
            body['message_reference'] = {'message_id': reply_to, 'fail_if_not_exists': False}
        status, answer = await self._api(client, 'POST', f'/channels/{channel}/messages', json=body)
        if status in _SENT_OK and isinstance(answer, dict) and answer.get('id'):
            self._remember_own_message(str(answer['id']))
        return status, answer

    async def _open_dm(self, client, user_id) -> str:
        user = str(user_id or '')
        if user in self._dm:
            return self._dm[user]
        status, answer = await self._api(
            client, 'POST', '/users/@me/channels', json={'recipient_id': user}
        )
        channel = str((answer or {}).get('id') or '') if status in _SENT_OK else ''
        if channel:
            self._dm[user] = channel
        return channel

    async def _send(self, client, chat, text, reply_markup=None):
        """Post an answer in as many messages as it needs.

        `reply_markup` is taken and dropped so `bot_gateway._dispatch` can call every channel
        with the same arguments.
        """
        if self.giau_trang_thai and not str(text or '').strip():
            return
        outgoing = text or localefmt.chu('(không có nội dung)', '(no content)')
        quote = self._reply_to.get(chat)
        for index, piece in enumerate(_chunks(outgoing)):
            status, answer = await self._post_chunk(
                client, chat, piece, quote if index == 0 else None
            )
            if status not in _SENT_OK:
                detail = str((answer or {}).get('message'))[:200]
                print(f'[discord send] HTTP {status} {detail}', file=sys.stderr)

    async def send_text(self, chat, text):
        """Send one message outside a turn, such as a background result or the test button.

        `chat` is either a channel id seen in a turn or a user id from the allow-list, in which
        case a DM is opened. Gives (ok, error).
        """
        body = str(text or '').strip()
        if not body:
            return False, 'empty message'
        if not self.token:
            return False, localefmt.chu('thiếu bot token Discord', 'missing Discord bot token')
        pieces = _chunks(body)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            target = str(chat or '')
            status, answer = await self._post_chunk(client, target, pieces[0])
            if self._looks_like_user(status, answer):
                # The bot cannot post there, so read the id as a person and write to them privately.
                target = await self._open_dm(client, target)
                if not target:
                    return False, localefmt.chu(
                        'không mở được tin nhắn riêng với người này (họ phải chung ít nhất một '
                        'server với bot, và không chặn tin nhắn riêng)',
                        'could not open a DM with this user (they must share a server with the '
                        'bot and allow direct messages)',
                    )
                status, answer = await self._post_chunk(client, target, pieces[0])
            if status not in _SENT_OK:
                return False, _describe_failure(status, answer)
            for piece in pieces[1:]:
                status, answer = await self._post_chunk(client, target, piece)
                if status not in _SENT_OK:
                    return False, _describe_failure(status, answer)
        return True, ''

    @staticmethod
    def _looks_like_user(status, answer) -> bool:
        if status == 404:
            return True
        return (
            status in (400, 403)
            and isinstance(answer, dict)
            and answer.get('code') in _NOT_A_CHANNEL_CODES
        )

    async def send_file(self, path, caption='', chat=None):
        """Send a file as a multipart attachment. Gives (ok, error)."""
        channel = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not channel:
            return False, 'no channel to send to'
        file_path = Path(str(path))
        try:
            if not file_path.is_file():
                return False, f'file not found: {path}'
            if file_path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
                return False, localefmt.chu(
                    f'file lớn hơn {MAX_UPLOAD_MB}MB, Discord không nhận',
                    f'file over {MAX_UPLOAD_MB}MB, Discord refuses it',
                )
            content = file_path.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        description = {
            'content': str(caption or '')[:MAX_MSG],
            'allowed_mentions': {'parse': []},
            'attachments': [{'id': 0, 'filename': file_path.name}],
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            status, answer = await self._api(
                client,
                'POST',
                f'/channels/{channel}/messages',
                data={'payload_json': json.dumps(description)},
                files={'files[0]': (file_path.name, content)},
            )
        if status in _SENT_OK:
            return True, ''
        return False, _describe_failure(status, answer)

    # Incoming messages

    def _already_handled(self, key) -> bool:
        """True for a message id met before; a new id is remembered (capped, oldest dropped)."""
        if key and key not in self._recent_ids:
            self._recent_ids[key] = None
            while len(self._recent_ids) > _SEEN_IDS_CAP:
                self._recent_ids.pop(next(iter(self._recent_ids)))
            return False
        return bool(key)

    def _mentions_me(self, message) -> bool:
        me = self.bot_id
        if not me:
            return False
        tagged = {str((user or {}).get('id')) for user in message.get('mentions') or []}
        return me in tagged or me in _MENTION_TAG.findall(str(message.get('content') or ''))

    def _without_my_mention(self, text) -> str:
        words = str(text or '')
        if self.bot_id:
            words = re.sub(rf'<@!?{re.escape(self.bot_id)}>', '', words)
        return words.strip()

    def _turn_meta(self, message) -> dict:
        author = message.get('author') or {}
        replied_to = (message.get('message_reference') or {}).get('message_id')
        in_dm = not message.get('guild_id')
        return {
            'platform': 'discord',
            'chat_id': str(message.get('channel_id') or ''),
            'chat_type': 'private' if in_dm else 'group',
            'chat_title': '',
            'user_name': str(author.get('global_name') or author.get('username') or ''),
            'username': str(author.get('username') or ''),
            'user_id': str(author.get('id') or ''),
            'message_id': str(message.get('id') or ''),
            'bot_username': self.bot_username,
            'mentioned': self._mentions_me(message),
            'reply_to_bot': bool(replied_to) and str(replied_to) in self._own_message_ids,
        }

    async def _voice_note(self, audio: bytes, name: str) -> str:
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            heard = await self.stt_fn(audio, name)
        except Exception as exc:
            heard = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        if (heard or {}).get('ok'):
            return stt.khoi_thoai(heard.get('text'), 'Discord')
        return (heard or {}).get('noi_voi_naota') or stt.loi_thanh_dong('loi')

    def _save_attachment(self, chat, name: str, data: bytes) -> Path:
        setting = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        folder = Path(setting) if setting else Path('discord-inbox')
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / _UNSAFE_FILENAME_CHARS.sub('_', f'discord_{int(time.time())}_{name}')
        target.write_bytes(data)
        return target

    async def _ingest_files(self, client, message, meta) -> str:
        """Fetch what the user attached (four files at most); voice clips go to speech-to-text."""
        lines = []
        for attachment in (message.get('attachments') or [])[:4]:
            name = str(attachment.get('filename') or 'file')
            link = attachment.get('url')
            mime = str(attachment.get('content_type') or '')
            if not link:
                continue
            if int(attachment.get('size') or 0) > _INBOUND_FILE_MB << 20:
                lines.append(f'[{name}: > {_INBOUND_FILE_MB}MB, not downloaded]')
                continue
            try:
                download = await client.get(
                    link, timeout=httpx.Timeout(180.0), follow_redirects=True
                )
                download.raise_for_status()
                data = download.content
            except Exception as exc:
                lines.append(f'[{name}: download failed, {type(exc).__name__}]')
                continue
            if mime.startswith('audio/') or attachment.get('duration_secs') is not None:
                lines.append(await self._voice_note(data, name))
                continue
            saved_at = self._save_attachment(meta.get('chat_id', ''), name, data)
            lines.append(
                localefmt.chu(
                    f'[Người dùng gửi file qua Discord, đã tải về: {saved_at}]',
                    f'[The user sent a file on Discord, downloaded to: {saved_at}]',
                )
            )
        return '\n'.join(lines)

    async def _on_message(self, client, message):
        author = message.get('author') or {}
        if author.get('bot') or str(author.get('id') or '') == self.bot_id:
            return
        if int(message.get('type') or 0) not in _TURN_MESSAGE_TYPES:
            return
        chat = str(message.get('channel_id') or '')
        if not chat or self._already_handled(str(message.get('id') or '')):
            return
        meta = self._turn_meta(message)
        in_server = meta['chat_type'] != 'private'
        addressed = meta['mentioned'] or meta['reply_to_bot']
        # Members chatting among themselves in a server channel are not talking to the owner bot.
        if in_server and not addressed and not self.giau_trang_thai:
            return
        allowed = meta['user_id'] in self.chat_ids or chat in self.chat_ids
        if self.chat_ids and not allowed:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot NAOSO này.',
                'You are not allowed to use this NAOSO bot.',
            )
            await self._send(client, chat, refusal)
            return
        text = self._without_my_mention(message.get('content'))
        # "/" belongs to Discord's registered slash commands, so "!stop", "!new" and the like
        # stand for the slash commands other channels use (Slack follows the same rule).
        if len(text) > 1 and text[0] == '!' and text[1].isalpha():
            text = '/' + text[1:]
        if message.get('attachments'):
            from_files = await self._ingest_files(client, message, meta)
            if from_files:
                text = f'{text}\n{from_files}'.strip()
        if not text:
            return
        self._reply_to[chat] = meta['message_id'] if in_server else None
        await self._dispatch(client, chat, text, meta)

    # One answering turn

    async def _keep_typing(self, client, chat):
        """Refresh the typing indicator until the turn cancels this task."""
        with contextlib.suppress(asyncio.CancelledError):
            while True:
                await self._api(client, 'POST', f'/channels/{chat}/typing')
                await asyncio.sleep(TYPING_EVERY)

    async def _handle_turn(self, client, chat, text, meta=None):
        used_tools: list = []
        files = []
        started = time.monotonic()
        typing_task = asyncio.create_task(self._keep_typing(client, chat))

        async def progress(line):
            tool_name = ten_tool(line)
            if tool_name and tool_name not in used_tools:
                used_tools.append(tool_name)

        try:
            reply = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            typing_task.cancel()
            return
        except Exception as exc:
            print(f'[discord turn failed] {type(exc).__name__}: {exc}', file=sys.stderr)
            from telegram_bot import CAU_LOI_NGUOI_THAT

            if self.giau_trang_thai:
                reply = CAU_LOI_NGUOI_THAT
            else:
                reply = f'⚠ {type(exc).__name__}: {exc}'
        finally:
            typing_task.cancel()
        quiet = False
        if isinstance(reply, dict):
            files = reply.get('files') or []
            quiet = bool(reply.get('im_lang'))
            reply = reply.get('text') or ''
        has_words = bool(str(reply or '').strip())
        if quiet and not has_words and not files:
            return
        if used_tools and not self.giau_trang_thai and trace_wanted():
            # A small line above the answer listing the tools used, so the owner sees what ran.
            trail = dong_vet(used_tools, time.monotonic() - started)
            reply = f'-# {trail}\n{reply}'
        if str(reply or '').strip() or not files:
            await self._send(client, chat, reply)
        for item in files:
            if isinstance(item, dict):
                file_path, file_caption = item.get('path'), item.get('caption', '')
            else:
                file_path, file_caption = item, ''
            ok, err = await self.send_file(file_path, file_caption, chat=chat)
            if ok:
                continue
            print(f'[discord send file] {file_path}: {err}', file=sys.stderr)
            if not self.giau_trang_thai:
                await self._send(client, chat, f'⚠ {Path(str(file_path)).name}: {err}')

    # The Gateway connection

    async def _whoami(self, client) -> bool:
        status, answer = await self._api(client, 'GET', '/users/@me')
        if status == 200 and isinstance(answer, dict) and answer.get('id'):
            self.bot_id = str(answer['id'])
            self.bot_username = str(answer.get('username') or '')
            self.loi_danh_tinh = ''
            return True
        if status == 401:
            self.loi_danh_tinh = localefmt.chu(*_BAD_TOKEN)
        else:
            self.loi_danh_tinh = _describe_failure(status, answer)
        return False

    async def _gateway_url(self, client) -> str:
        status, answer = await self._api(client, 'GET', '/gateway/bot')
        if status == 200 and isinstance(answer, dict) and answer.get('url'):
            return str(answer['url'])
        raise RuntimeError(_describe_failure(status, answer))

    async def _send_frame(self, ws, op, data):
        await ws.send(json.dumps({'op': op, 'd': data}))

    async def _beat(self, ws, interval_s: float):
        """Heartbeat for one socket, starting at a random point of the first interval."""
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.sleep(random.random() * interval_s)
            while self._beat_answered:
                self._beat_answered = False
                await self._send_frame(ws, _OP_HEARTBEAT, self._last_seq)
                await asyncio.sleep(interval_s)
            # No ACK came for the last beat, so the socket is dead: close it.
            await ws.close(code=_CLOSE_FOR_RESUME)

    async def _log_in(self, ws):
        """RESUME the previous session when there is one, otherwise IDENTIFY afresh."""
        if self._session_id:
            await self._send_frame(
                ws,
                _OP_RESUME,
                {'token': self.token, 'session_id': self._session_id, 'seq': self._last_seq},
            )
            return
        properties = {'os': sys.platform, 'browser': 'naota', 'device': 'naota'}
        await self._send_frame(
            ws,
            _OP_IDENTIFY,
            {'token': self.token, 'intents': INTENTS, 'properties': properties},
        )

    def _forget_session(self):
        self._session_id, self._last_seq, self._resume_url = '', None, ''

    def _on_event(self, client, name, data: dict):
        if name == 'READY':
            self._session_id = str(data.get('session_id') or '')
            self._resume_url = str(data.get('resume_gateway_url') or '')
            me = data.get('user') or {}
            self.bot_id = str(me.get('id') or self.bot_id)
            self.bot_username = str(me.get('username') or self.bot_username)
            self.status = 'polling'
            self.last_error = ''
            print(f'[discord] connected as @{self.bot_username}', file=sys.stderr)
        elif name == 'RESUMED':
            self.status = 'polling'
            self.last_error = ''
        elif name == 'MESSAGE_CREATE':
            asyncio.create_task(self._safe_message(client, data))

    async def _run_socket(self, client, url: str):
        """Run one Gateway connection until it closes, then let `_supervise` decide what next.

        Raises `_NeedsOwnerFix` when the close code says retrying cannot help.
        """
        import websockets

        heartbeat = None
        async with websockets.connect(
            url + GATEWAY_QS, max_size=16 * 1024 * 1024, ping_interval=None
        ) as ws:
            try:
                async for packet in _frames(ws):
                    if self._stop:
                        break
                    frame = _decode(packet)
                    if frame is _NOT_JSON:
                        continue
                    opcode = frame.get('op')
                    if frame.get('s') is not None:
                        self._last_seq = frame['s']
                    if opcode == _OP_HELLO:
                        self._beat_answered = True
                        interval_ms = (frame.get('d') or {}).get('heartbeat_interval') or 41250
                        heartbeat = asyncio.create_task(self._beat(ws, float(interval_ms) / 1000))
                        await self._log_in(ws)
                    elif opcode == _OP_HEARTBEAT_ACK:
                        self._beat_answered = True
                    elif opcode == _OP_HEARTBEAT:
                        # Discord wants a beat right away.
                        await self._send_frame(ws, _OP_HEARTBEAT, self._last_seq)
                    elif opcode == _OP_RECONNECT:
                        # Discord asks us to move: close and resume on a new socket.
                        await ws.close(code=_CLOSE_FOR_RESUME)
                        break
                    elif opcode == _OP_INVALID_SESSION:
                        if not frame.get('d'):
                            self._forget_session()
                        await asyncio.sleep(random.uniform(1, 5))
                        await self._log_in(ws)
                    elif opcode == _OP_DISPATCH:
                        self._on_event(client, frame.get('t'), frame.get('d') or {})
            finally:
                if heartbeat:
                    heartbeat.cancel()
            close_code = ws.close_code
        if close_code in _CLOSE_NEEDS_OWNER:
            raise _NeedsOwnerFix(localefmt.chu(*_CLOSE_NEEDS_OWNER[close_code]))
        if close_code in _CLOSE_FORGETS_SESSION:
            self._forget_session()

    def _fail(self, reason: str) -> None:
        self.status, self.last_error = 'error', reason

    async def _supervise(self):
        delay = 2
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            if not self.token:
                self._fail(localefmt.chu('Chưa có bot token Discord.', 'No Discord bot token yet.'))
                return
            if not await self._whoami(client):
                self._fail(self.loi_danh_tinh)
                return
            while not self._stop:
                try:
                    if self._session_id and self._resume_url:
                        url = self._resume_url
                    else:
                        url = await self._gateway_url(client)
                    await self._run_socket(client, url)
                    delay = 2
                except asyncio.CancelledError:
                    raise
                except _NeedsOwnerFix as exc:
                    self._fail(str(exc))
                    print(f'[discord] {exc}', file=sys.stderr)
                    return
                except Exception as exc:
                    if self._stop:
                        break
                    problem = f'{type(exc).__name__}: {exc}'[:300]
                    self._fail(problem)
                    print(f'[discord gateway] {problem}', file=sys.stderr)
                if self._stop:
                    break
                await asyncio.sleep(delay)
                delay = min(_BACKOFF_CAP_S, delay * 2)
        print('[discord] stopped', file=sys.stderr)

    async def _safe_message(self, client, message):
        try:
            await self._on_message(client, message)
        except Exception as exc:
            print(f'[discord message] {type(exc).__name__}: {exc}', file=sys.stderr)

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervise())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        for running in list(self._current.values()):
            if running and not running.done():
                running.cancel()
        self._current.clear()
        self._cho.clear()
        task, self._task = self._task, None
        if task:
            task.cancel()


class _NeedsOwnerFix(Exception):
    """The socket closed for a reason only the owner can fix (bad token, missing intent)."""


async def _frames(ws):
    """Yield a socket's messages and finish without raising however it closes.

    websockets raises ConnectionClosedError for codes such as 4004. Swallowing it here lets the
    caller treat clean and failed closes the same way, by reading `ws.close_code` afterwards.
    """
    import websockets

    with contextlib.suppress(websockets.exceptions.ConnectionClosed):
        async for packet in ws:
            yield packet


_NOT_JSON = object()


def _decode(packet):
    """The parsed Gateway frame, or `_NOT_JSON` when the text does not parse."""
    try:
        return json.loads(packet)
    except Exception:
        return _NOT_JSON


# Discord error codes, explained in words the owner can act on.
_API_ERRORS = {
    10003: ('không tìm thấy kênh', 'unknown channel'),
    10013: ('không tìm thấy người dùng', 'unknown user'),
    50001: ('bot không có quyền vào kênh này', 'the bot has no access to this channel'),
    50007: ('người này chặn tin nhắn riêng từ bot', 'this user does not accept DMs from the bot'),
    50013: (
        'bot thiếu quyền (Send Messages / Attach Files) trong kênh này',
        'the bot lacks a permission (Send Messages / Attach Files) in this channel',
    ),
}


def _describe_failure(status, body) -> str:
    details = body if isinstance(body, dict) else {}
    code = details.get('code')
    if code in _API_ERRORS:
        vietnamese, english = _API_ERRORS[code]
        return localefmt.chu(f'{vietnamese} ({code})', f'{english} ({code})')
    if status == 401:
        return localefmt.chu('token Discord không hợp lệ (401)', 'invalid Discord token (401)')
    reason = str(details.get('message') or '')[:200]
    return f'HTTP {status}: {reason}' if reason else f'HTTP {status}'
