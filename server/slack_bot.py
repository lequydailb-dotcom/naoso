"""Slack transport, connected through Socket Mode.

Socket Mode rather than an Events API webhook: Naota dials OUT to Slack over a WebSocket, so it runs on a
laptop or behind NAT without a public URL, just like the Telegram and Zalo long-poll loops. The Events API
would need a public HTTPS endpoint plus a signing secret for each install.

A Slack app gives two tokens and both are needed:
  - the bot token `xoxb-...` does all the talking and reading (chat.postMessage, auth.test, files);
  - the app-level token `xapp-...`, scope `connections:write`, is used only to open the socket.

`SlackBot` honours the same transport contract as `TelegramBot` and `ZaloBot` (see `bot_gateway`), so the
owner's control channel in main.py and the customer bots in `chatbot_runtime` drive it without caring which
platform is behind it.

Where Slack behaves differently from Telegram (behaviour, not just naming):
  1. Slack resends any envelope that is not ACKed within 3 seconds. The ACK is sent before any work, and
     redeliveries are dropped by the dedupe set anyway.
  2. With both subscriptions on, a channel mention arrives twice (`message` plus `app_mention`), so the
     dedupe key is (channel, ts) and not the event id.
  3. In a channel the bot replies only when mentioned or inside a thread it has already answered; in a DM it
     replies to everything. Channel replies go into the message's thread, never flooding a busy channel.
  4. Bots have no typing indicator. The owner gets one status message that is edited while tools run and
     ends as the tool-trail line; customer bots show nothing.
  5. Slack writes mrkdwn, not Markdown (`*bold*`, `_italic_`, `<url|text>`). `md_to_mrkdwn` covers the usual
     cases and whatever it misses still reads as plain text. Slack escapes `&`, `<`, `>` both ways: outgoing
     text escapes them (a bare `<` would start a control sequence) and `inbound_text` decodes incoming text,
     so the model sees `a < b`, `@Kim`, `#sales` instead of `a &lt; b`, `<@U123>`, `<#C123|sales>`.

Parity pass of 2026-11-20 (against Telegram, Discord and Lark):
  - A turn answers in the thread of ITS OWN message (`meta["thread_ts"]`). Keeping one slot per chat let a
    newer message in another thread of the same channel steal a running answer.
  - "A thread the bot already answered" survives a restart: an unknown thread is looked up once with
    conversations.replies, so a customer picking up an old thread is not ignored.
  - Channels carry a name (`chat_title`, from conversations.info) in the bot inbox and group list, and the bot
    reports being added to or removed from a channel, as on Telegram.
  - An HTTP 429 waits for Retry-After and retries instead of losing the answer.
  The scopes these need (channels:read, groups:read, mpim:*) are optional: an app made from the older
  manifest still works, just without channel names or join and leave events.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections import deque
from pathlib import Path

import httpx

import localefmt
import stt
from bot_gateway import HangLuot, dong_vet, parse_chat_ids, ten_tool, trace_wanted

SLACK_API = 'https://slack.com/api/{method}'

# Slack would take 40k characters in one message, but a chat wall is unreadable and Slack folds long posts
# behind "Show more". Answers are cut at a length people actually read.
MAX_MSG = 3900
MAX_DEDUPE = 2000
MAX_DOWNLOAD_MB = 20
STATUS_EDIT_EVERY = 2.5  # minimum seconds between two edits of the owner's status message
RECONNECT_MAX = 60  # longest pause between reconnect attempts, seconds
MAX_CACHE = 500  # entries kept per cache (user names, channel names, thread lookups)
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_MAX_WAIT = 30  # seconds; a longer Retry-After is not worth holding an answer for

_RE_MENTION = re.compile(r'<@([A-Z0-9]+)(?:\|[^>]*)?>')
_ANGLE_REFERENCE = re.compile(r'<([^<>\n]+)>')
_TOKEN_SEPARATORS = re.compile(r'[\s,;]+')
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CODE_FENCE = re.compile(r'(```.*?```)', re.S)

# Markdown -> mrkdwn rewrites for prose (code fences are left alone), applied in this order.
_MRKDWN_RULES = (
    (re.compile(r'!\[([^\]]*)\]\(([^)]+)\)'), r'\1'),  # an image keeps only its alt text
    (re.compile(r'\[([^\]]+)\]\((https?://[^)\s]+)\)'), r'<\2|\1>'),  # [text](url) -> <url|text>
    (re.compile(r'^#{1,6}\s+(.+?)\s*#*$', re.M), r'*\1*'),  # a heading becomes a bold line
    (re.compile(r'\*\*(.+?)\*\*'), r'*\1*'),
    (re.compile(r'__(.+?)__'), r'*\1*'),
    (re.compile(r'~~(.+?)~~'), r'~\1~'),
)

# Subtypes of `message` that are a person writing; every other subtype (edits, deletes, joins) is skipped.
_TURN_SUBTYPES = (None, 'file_share', 'thread_broadcast')
_MEMBERSHIP_EVENTS = ('member_joined_channel', 'member_left_channel', 'channel_left', 'group_left')


def split_tokens(raw) -> tuple:
    """Pull (bot_token, app_token) out of one string holding "xoxb-..." and "xapp-..." in any order,
    separated by spaces, commas or semicolons.

    They share one string because the channel-account store keeps a single encrypted secret per
    account, and both tokens are secret."""
    found = {'xoxb-': '', 'xapp-': ''}
    for piece in _TOKEN_SEPARATORS.split(str(raw or '').strip()):
        for prefix in found:
            if piece.startswith(prefix):
                found[prefix] = piece
    return found['xoxb-'], found['xapp-']


def escape(text: str) -> str:
    """Escape Slack's three control characters. A `>` opening a line stays: that is a quote."""
    escaped = str(text or '').replace('&', '&amp;').replace('<', '&lt;')
    return re.sub(r'(?<!^)(?<!\n)>', '&gt;', escaped)


def md_to_mrkdwn(text: str) -> str:
    """Turn the Markdown engines write into Slack mrkdwn. Inside code fences nothing changes except the
    escaping Slack needs everywhere."""
    converted = []
    for index, segment in enumerate(_CODE_FENCE.split(str(text or ''))):
        segment = escape(segment)
        if index % 2 == 0:
            for pattern, replacement in _MRKDWN_RULES:
                segment = pattern.sub(replacement, segment)
        converted.append(segment)
    return ''.join(converted)


def _readable_reference(body: str, names: dict) -> str:
    """One `<...>` reference of Slack's wire format, as a person would have typed it."""
    target, _, label = body.partition('|')
    sigil, rest = target[:1], target[1:]
    if sigil == '@':
        return '@' + (label or names.get(rest) or rest)
    if sigil == '#':
        return '#' + (label or rest)
    if sigil == '!':
        if target.startswith('!subteam^'):
            return label or '@team'
        return '@' + (label or rest.split('^')[0])
    if target.startswith('mailto:'):
        return label or target[len('mailto:') :]
    bare = re.sub(r'^https?://', '', target)
    if label and label not in (target, bare):
        return f'{label} ({target})'
    return target


def inbound_text(text: str, names=None) -> str:
    """Slack's wire text back into what the person typed; `names` maps user id -> display name.

    `<@U1>` -> `@Kim`, `<#C1|sales>` -> `#sales`, `<!here>` -> `@here`, `<url|label>` -> `label (url)`,
    `<url>` -> `url`, and finally `&lt; &gt; &amp;` -> `< > &`."""
    lookup = names or {}
    plain = _ANGLE_REFERENCE.sub(
        lambda match: _readable_reference(match.group(1), lookup), str(text or '')
    )
    for entity, char in (('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&')):
        plain = plain.replace(entity, char)
    return plain


def _chunks(text: str, size: int = MAX_MSG) -> list:
    """Cut a long answer into pieces of at most `size`, at a blank line or line break when one falls in the
    second half of the piece, so no message stops mid-word."""
    remaining = str(text or '')
    if len(remaining) <= size:
        return [remaining]
    pieces = []
    half = size // 2
    while len(remaining) > size:
        cut = remaining.rfind('\n\n', 0, size)
        if cut < half:
            cut = remaining.rfind('\n', 0, size)
        if cut < half:
            cut = size
        pieces.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip('\n')
    if remaining.strip():
        pieces.append(remaining)
    return pieces


def _log(line: str) -> None:
    print(line, file=sys.stderr)


def _bounded_put(cache: dict, key, value) -> None:
    """Store into a small cache, emptying it first once it has grown past MAX_CACHE."""
    if len(cache) > MAX_CACHE:
        cache.clear()
    cache[key] = value


class SlackBot(HangLuot):
    """Honours the `TelegramBot` contract: start(), stop(), status, last_error, _task, send_text,
    send_file, and the attributes `bot_gateway.HangLuot` relies on."""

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
        self.token, self.app_token = split_tokens(token)
        self.giau_trang_thai = bool(giau_trang_thai)
        self.chat_ids = parse_chat_ids(chat_id)
        self.commands = list(commands or [])
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        # Buttons would need an Interactivity request URL, which Socket Mode apps do not set up.
        self.callback_fn = None
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.download_dir = download_dir
        self.stt_fn = stt_fn
        self._task = None
        self._current = {}
        self._cho = {}
        self._stop = False
        self.status = 'off'  # off | starting | polling | error | stopped
        self.last_error = ''
        self.bot_id = ''  # the bot's USER id (U...), the id mentions point at
        self.bot_username = ''
        self.team = ''
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False
        self._seen_keys = set()
        self._seen_queue = deque()
        self._thread = {}  # chat -> thread_ts the latest message there asked to be answered in
        self._joined_threads = set()  # (chat, thread_ts) pairs the bot has posted in
        self._user_names = {}  # user id -> display name
        self._channel_titles = {}  # channel id -> "#name", "" for a DM or when unknown
        self._thread_lookups = {}  # (chat, thread_ts) -> whether the bot has a reply there

    # ---- Web API ------------------------------------------------------------------------

    async def _request(self, client, method, token=None, json_body=None, form=None):
        """POST one Web API method and always return a dict. A network failure comes back as
        `{"ok": False, "error": ..., "net_error": True}`, so callers only handle one shape.

        On HTTP 429 (Slack allows about one message per second per channel) it sleeps for
        Retry-After and tries again; previously a burst of chunks or a busy channel lost the rest of
        the answer, leaving only a log line."""
        headers = {'Authorization': f'Bearer {token or self.token}'}
        as_json = json_body is not None
        if as_json:
            headers['Content-Type'] = 'application/json; charset=utf-8'
        endpoint = SLACK_API.format(method=method)
        body = {'json': json_body} if as_json else {'data': form or {}}
        attempt = 0
        while attempt <= RATE_LIMIT_RETRIES:
            try:
                response = await client.post(endpoint, headers=headers, **body)
            except Exception as exc:
                return {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'net_error': True}
            throttled = response.status_code == 429
            if throttled and attempt < RATE_LIMIT_RETRIES:
                await asyncio.sleep(_retry_delay(response))
                attempt += 1
                continue
            try:
                return response.json() or {}
            except Exception:
                code = 'ratelimited' if throttled else f'HTTP {response.status_code}'
                return {'ok': False, 'error': code}
        return {'ok': False, 'error': 'ratelimited'}

    async def _api(self, client, method, token=None, **payload):
        """A Web API call with a JSON body."""
        return await self._request(client, method, token=token, json_body=payload or {})

    async def _api_fields(self, client, method, **fields):
        """A call sent as form fields; users.info, conversations.* and files.getUploadURLExternal
        accept nothing else."""
        return await self._request(client, method, form=fields)

    async def _post(self, client, chat, text, thread_ts=None):
        message = {'channel': chat, 'text': md_to_mrkdwn(text), 'unfurl_links': False}
        if thread_ts:
            message['thread_ts'] = thread_ts
        return await self._api(client, 'chat.postMessage', **message)

    async def _send(self, client, chat, text, reply_markup=None, thread_ts=None):
        """Post an answer in readable pieces. `reply_markup` is taken and ignored so that
        `bot_gateway._dispatch` can call every channel alike. `thread_ts` is the thread of the turn
        being answered; when absent, the thread of the chat's latest message is used."""
        if self.giau_trang_thai and not str(text or '').strip():
            return
        body = text or localefmt.chu('(không có nội dung)', '(no content)')
        thread = thread_ts or self._thread.get(chat)
        for piece in _chunks(body):
            sent = await self._post(client, chat, piece, thread)
            if not sent.get('ok'):
                _log(f'[slack send] {str(sent.get("error"))[:200]}')
            elif thread:
                self._joined_threads.add((chat, thread))

    async def send_text(self, chat, text):
        """Post ONE message outside any turn (reminders, the owner answering from the inbox) and
        return (ok, error). It opens its own HTTP client, so the socket need not be running."""
        body = str(text or '').strip()
        if not body:
            return False, 'empty message'
        if not self.token:
            return False, localefmt.chu(
                'thiếu bot token Slack (xoxb-...)', 'missing Slack bot token (xoxb-...)'
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            for piece in _chunks(body):
                sent = await self._post(client, chat, piece)
                if not sent.get('ok'):
                    return False, _explain_error(sent.get('error'))
        return True, ''

    async def send_file(self, path, caption='', chat=None, thread_ts=None):
        """Upload through Slack's current three-step flow (files.upload was retired in 2025):
        getUploadURLExternal, PUT the bytes to that URL, then completeUploadExternal.
        Returns (ok, error)."""
        target = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not target:
            return False, 'no channel to send to'
        source = Path(str(path))
        try:
            if not source.is_file():
                return False, f'file not found: {path}'
            content = source.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            slot = await self._api_fields(
                client,
                'files.getUploadURLExternal',
                filename=source.name,
                length=str(len(content)),
            )
            if not slot.get('ok'):
                return False, _explain_error(slot.get('error'))
            try:
                uploaded = await client.post(slot['upload_url'], content=content)
            except Exception as exc:
                return False, f'{type(exc).__name__}: {exc}'
            if uploaded.status_code >= 300:
                return False, f'upload HTTP {uploaded.status_code}'
            finish = {
                'files': [{'id': slot.get('file_id'), 'title': source.name}],
                'channel_id': target,
            }
            if caption:
                finish['initial_comment'] = md_to_mrkdwn(str(caption))[:3000]
            thread = thread_ts or self._thread.get(target)
            if thread:
                finish['thread_ts'] = thread
            done = await self._api(client, 'files.completeUploadExternal', **finish)
            if not done.get('ok'):
                return False, _explain_error(done.get('error'))
        return True, ''

    # ---- Who is who ---------------------------------------------------------------------

    async def _identify(self, client) -> bool:
        """auth.test: learn the bot's own user id, name and workspace."""
        info = await self._api(client, 'auth.test')
        if not info.get('ok'):
            reason = _explain_error(info.get('error'))
            self.loi_danh_tinh = localefmt.chu(
                f'Slack từ chối bot token ({reason}).', f'Slack refused the bot token ({reason}).'
            )
            return False
        self.bot_id = str(info.get('user_id') or '')
        self.bot_username = str(info.get('user') or '')
        self.team = str(info.get('team') or '')
        self.loi_danh_tinh = ''
        return True

    async def _display_name(self, client, uid) -> str:
        user_id = str(uid or '')
        if not user_id:
            return ''
        if user_id in self._user_names:
            return self._user_names[user_id]
        info = await self._api_fields(client, 'users.info', user=user_id)
        user = info.get('user') or {}
        profile = user.get('profile') or {}
        shown = profile.get('display_name') or profile.get('real_name') or user.get('name') or ''
        _bounded_put(self._user_names, user_id, str(shown))
        return self._user_names[user_id]

    async def _channel_title(self, client, chat) -> str:
        """ "#sales" for a channel; "" for a DM, or when the app lacks channels:read / groups:read
        (apps made from the manifest before 2026-11-20). Failures are cached too, so a missing scope
        costs one call per channel rather than one per message."""
        channel_id = str(chat or '')
        if not channel_id or channel_id.startswith('D'):
            return ''
        if channel_id in self._channel_titles:
            return self._channel_titles[channel_id]
        info = await self._api_fields(client, 'conversations.info', channel=channel_id)
        channel = info.get('channel') or {}
        title = ''
        # A group DM gets a machine name ("mpdm-kim--an-1"); the inbox shows its people instead.
        is_named_channel = channel.get('name') and not (
            channel.get('is_im') or channel.get('is_mpim')
        )
        if info.get('ok') and is_named_channel:
            title = '#' + str(channel['name'])
        if len(self._channel_titles) > MAX_CACHE:
            self._channel_titles.clear()
        # A network failure is worth retrying later; an API answer (even a refusal) is final.
        if info.get('ok') or not info.get('net_error'):
            self._channel_titles[channel_id] = title
        return title

    async def _bot_spoke_in(self, client, chat, thread) -> bool:
        """Has the bot posted in this thread? Threads seen this run answer from memory; any other
        one (the bot restarted, or the thread is old) is read once through conversations.replies,
        so continuing a thread the bot answered still works after a restart."""
        key = (str(chat or ''), str(thread or ''))
        if not (key[0] and key[1]):
            return False
        if key in self._joined_threads:
            return True
        if key in self._thread_lookups:
            return self._thread_lookups[key]
        history = await self._api_fields(
            client, 'conversations.replies', channel=key[0], ts=key[1], limit='200'
        )
        spoke = False
        if self.bot_id:
            authors = (str(item.get('user') or '') for item in history.get('messages') or [])
            spoke = self.bot_id in authors
        if spoke:
            self._joined_threads.add(key)
        if len(self._thread_lookups) > MAX_CACHE:
            self._thread_lookups.clear()
        if not history.get('net_error'):
            self._thread_lookups[key] = spoke
        return spoke

    async def _readable(self, client, text) -> str:
        """The message as the person meant it (see `inbound_text`), with other people's mentions
        turned into their names."""
        names = {}
        for user_id in set(_RE_MENTION.findall(str(text or ''))):
            if user_id != self.bot_id:
                names[user_id] = await self._display_name(client, user_id)
        return inbound_text(text, names)

    # ---- Incoming events ----------------------------------------------------------------

    def _already_seen(self, key) -> bool:
        """Remember `key`; True when it was already remembered (a redelivery or a double event)."""
        if not key:
            return False
        if key in self._seen_keys:
            return True
        self._seen_keys.add(key)
        self._seen_queue.append(key)
        while len(self._seen_queue) > MAX_DEDUPE:
            self._seen_keys.discard(self._seen_queue.popleft())
        return False

    def _addressed(self, event) -> bool:
        if event.get('type') == 'app_mention':
            return True
        if not self.bot_id:
            return False
        return self.bot_id in _RE_MENTION.findall(str(event.get('text') or ''))

    def _without_own_mention(self, text) -> str:
        raw = str(text or '')
        if self.bot_id:
            raw = re.sub(rf'<@{re.escape(self.bot_id)}(?:\|[^>]*)?>', '', raw)
        return raw.strip()

    async def _turn_meta(self, client, event) -> dict:
        chat = str(event.get('channel') or '')
        private = str(event.get('channel_type') or '') == 'im' or chat.startswith('D')
        user_id = str(event.get('user') or '')
        name = await self._display_name(client, user_id)
        thread = str(event.get('thread_ts') or '')
        mentioned = self._addressed(event)
        in_bot_thread = False
        if thread and not private:
            in_bot_thread = (chat, thread) in self._joined_threads
            if not (in_bot_thread or mentioned):
                in_bot_thread = await self._bot_spoke_in(client, chat, thread)
        title = '' if private else await self._channel_title(client, chat)
        return {
            'platform': 'slack',
            'chat_id': chat,
            'chat_type': 'private' if private else 'group',
            'chat_title': title,
            'user_name': name,
            'username': name,
            'user_id': user_id,
            'message_id': str(event.get('ts') or ''),
            'bot_username': self.bot_username,
            'mentioned': mentioned,
            'reply_to_bot': in_bot_thread,
        }

    def _download_folder(self, chat) -> Path:
        chosen = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        return Path(chosen) if chosen else Path('slack-inbox')

    async def _transcribe(self, data, name) -> str:
        """A voice clip as the line the turn reads: its transcript, or why there is none."""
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
            return stt.khoi_thoai(result.get('text'), 'Slack')
        return result.get('noi_voi_naota') or stt.loi_thanh_dong('loi')

    async def _attachments_note(self, client, event, meta) -> str:
        """Fetch what the user attached (at most four files). Voice clips are transcribed, other
        files saved to the download folder; the result is a few lines for the turn's text."""
        lines = []
        limit_bytes = MAX_DOWNLOAD_MB * 1024 * 1024
        for item in (event.get('files') or [])[:4]:
            name = str(item.get('name') or item.get('title') or 'file')
            url = item.get('url_private_download') or item.get('url_private')
            size = int(item.get('size') or 0)
            if not url:
                continue
            if size > limit_bytes:
                lines.append(f'[{name}: > {MAX_DOWNLOAD_MB}MB, not downloaded]')
                continue
            try:
                response = await client.get(
                    url,
                    headers={'Authorization': f'Bearer {self.token}'},
                    timeout=httpx.Timeout(180.0),
                    follow_redirects=True,
                )
                response.raise_for_status()
                data = response.content
            except Exception as exc:
                lines.append(f'[{name}: download failed, {type(exc).__name__}]')
                continue
            is_voice = str(item.get('mimetype') or '').startswith('audio/')
            if is_voice or item.get('subtype') == 'slack_audio':
                lines.append(await self._transcribe(data, name))
                continue
            folder = self._download_folder(meta.get('chat_id', ''))
            folder.mkdir(parents=True, exist_ok=True)
            saved = folder / _UNSAFE_FILENAME.sub('_', f'slack_{int(time.time())}_{name}')
            saved.write_bytes(data)
            lines.append(
                localefmt.chu(
                    f'[Người dùng gửi file qua Slack, đã tải về: {saved}]',
                    f'[The user sent a file on Slack, downloaded to: {saved}]',
                )
            )
        return '\n'.join(lines)

    def _is_person_message(self, event) -> bool:
        """A plain message (or file share) written by someone other than this bot. The bot's own
        posts, edits, deletes and joins also arrive as `message`, with a subtype or a bot_id."""
        if event.get('bot_id') or event.get('subtype') not in _TURN_SUBTYPES:
            return False
        return str(event.get('user') or '') != self.bot_id

    async def _on_event(self, client, ev):
        kind = ev.get('type')
        if kind in _MEMBERSHIP_EVENTS:
            await self._membership_changed(client, ev)
            return
        if kind not in ('message', 'app_mention') or not self._is_person_message(ev):
            return
        chat = str(ev.get('channel') or '')
        if not chat or self._already_seen(f'{chat}:{ev.get("ts")}'):
            return
        meta = await self._turn_meta(client, ev)
        in_channel = meta['chat_type'] != 'private'
        if in_channel:
            await self._announce_group(meta)
            # In a channel the owner bot speaks only when called, or when someone continues a
            # thread it answered; the rest is people talking to each other. A customer bot gets
            # the message anyway, flags included, and its reply policy decides in the precheck.
            if not (meta['mentioned'] or meta['reply_to_bot']) and not self.giau_trang_thai:
                return
        allowed = not self.chat_ids or meta['user_id'] in self.chat_ids or chat in self.chat_ids
        if not allowed:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot Naota này.',
                'You are not allowed to use this Naota bot.',
            )
            await self._send(client, chat, refusal)
            return
        text = await self._readable(client, self._without_own_mention(ev.get('text')))
        # Slack grabs anything starting with "/" as one of its own slash commands and rejects it
        # ("not a valid command") before Naota sees it, so "!stop", "!new"... stand in for the
        # bot commands other channels type with a slash.
        if len(text) > 1 and text[0] == '!' and text[1].isalpha():
            text = '/' + text[1:]
        if ev.get('files'):
            attached = await self._attachments_note(client, ev, meta)
            if attached:
                text = f'{text}\n{attached}'.strip()
        if not text:
            return
        thread = str(ev.get('thread_ts') or '')
        if in_channel and not thread:
            thread = str(ev.get('ts') or '')
        self._thread[chat] = thread or None
        # The turn holds on to ITS thread: `_thread[chat]` moves as soon as someone writes in
        # another thread of the channel, and this answer must not follow it.
        meta['thread_ts'] = thread
        await self._dispatch(client, chat, text, meta)

    async def _announce_group(self, meta, kind='thay_nhom'):
        if not self.event_fn:
            return
        details = {
            'chat_id': meta.get('chat_id', ''),
            'chat_title': meta.get('chat_title', ''),
            'chat_type': meta.get('chat_type', ''),
            'chat_id_moi': '',
        }
        try:
            await self.event_fn(kind, details)
        except Exception as exc:
            _log(f'[slack group event] {type(exc).__name__}: {exc}')

    async def _membership_changed(self, client, event):
        """The bot joined or left a channel (Telegram's `vao_nhom` / `roi_nhom`). Joining puts the
        channel on the Chatbot page at once, before anyone calls the bot; leaving takes it off so
        the page stops offering a channel the bot is no longer in."""
        kind = event.get('type')
        chat = str(event.get('channel') or '')
        if not chat:
            return
        about_a_member = kind in ('member_joined_channel', 'member_left_channel')
        if about_a_member and (not self.bot_id or str(event.get('user') or '') != self.bot_id):
            return  # another member came or went; nothing to do with the bot
        if kind == 'member_joined_channel':
            await self._announce_group(
                {
                    'chat_id': chat,
                    'chat_title': await self._channel_title(client, chat),
                    'chat_type': 'group',
                },
                'vao_nhom',
            )
            return
        self._channel_titles.pop(chat, None)
        self._joined_threads = {pair for pair in self._joined_threads if pair[0] != chat}
        self._thread_lookups = {
            pair: spoke for pair, spoke in self._thread_lookups.items() if pair[0] != chat
        }
        await self._announce_group(
            {'chat_id': chat, 'chat_title': '', 'chat_type': 'group'}, 'roi_nhom'
        )

    # ---- A turn -------------------------------------------------------------------------

    async def _handle_turn(self, client, chat, text, meta=None):
        tools_used = []
        started = time.monotonic()
        thread = str((meta or {}).get('thread_ts') or '') or self._thread.get(chat)
        status_ts = None
        edited_at = 0.0

        # With the trail switched off there is no status message, so nothing is left in the chat.
        if not self.giau_trang_thai and trace_wanted():
            first = await self._post(
                client, chat, localefmt.chu('⏳ Đang làm...', '⏳ Working...'), thread
            )
            if first.get('ok'):
                status_ts = first.get('ts')

        async def progress(line):
            nonlocal edited_at
            tool = ten_tool(line)
            if tool and tool not in tools_used:
                tools_used.append(tool)
            if not status_ts or time.monotonic() - edited_at <= STATUS_EDIT_EVERY:
                return
            edited_at = time.monotonic()
            label = '⏳ ' + ' · '.join(tools_used[-4:]) if tools_used else '⏳'
            await self._api(client, 'chat.update', channel=chat, ts=status_ts, text=label)

        try:
            reply = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            if status_ts:
                await self._api(client, 'chat.delete', channel=chat, ts=status_ts)
            return
        except Exception as exc:
            _log(f'[slack turn failed] {type(exc).__name__}: {exc}')
            from telegram_bot import CAU_LOI_NGUOI_THAT

            reply = CAU_LOI_NGUOI_THAT if self.giau_trang_thai else f'⚠ {type(exc).__name__}: {exc}'

        attachments = []
        silent = False
        if isinstance(reply, dict):
            attachments = reply.get('files') or []
            silent = bool(reply.get('im_lang'))
            reply = reply.get('text') or ''
        if status_ts:
            # The status message turns into the tool trail, a record of what Naota touched that
            # stays in the conversation, as on Telegram.
            trail = escape(dong_vet(tools_used, time.monotonic() - started))
            await self._api(client, 'chat.update', channel=chat, ts=status_ts, text=trail)
        has_text = bool(str(reply or '').strip())
        if silent and not has_text and not attachments:
            return
        if has_text or not attachments:
            await self._send(client, chat, reply, thread_ts=thread)
        for item in attachments:
            if isinstance(item, dict):
                file_path, file_caption = item.get('path'), item.get('caption', '')
            else:
                file_path, file_caption = item, ''
            ok, error = await self.send_file(file_path, file_caption, chat=chat, thread_ts=thread)
            if ok:
                continue
            _log(f'[slack send file] {file_path}: {error}')
            if not self.giau_trang_thai:
                warning = f'⚠ {Path(str(file_path)).name}: {error}'
                await self._send(client, chat, warning, thread_ts=thread)

    # ---- Socket Mode --------------------------------------------------------------------

    async def _socket_url(self, client) -> str:
        opened = await self._api(client, 'apps.connections.open', token=self.app_token)
        if opened.get('ok') and opened.get('url'):
            return str(opened['url'])
        raise RuntimeError(_explain_error(opened.get('error')))

    async def _serve_socket(self, client, websockets, on_connected) -> None:
        """One socket session, until Slack asks for a reconnect or the bot is stopped."""
        url = await self._socket_url(client)
        async with websockets.connect(url, max_size=8 * 1024 * 1024, ping_interval=30) as socket:
            on_connected()
            async for frame in socket:
                if self._stop:
                    break
                try:
                    envelope = json.loads(frame)
                except Exception:
                    continue
                # ACK before anything else: Slack resends whatever is not acknowledged within 3
                # seconds, and an engine turn takes much longer than that.
                if envelope.get('envelope_id'):
                    await socket.send(json.dumps({'envelope_id': envelope['envelope_id']}))
                kind = envelope.get('type')
                if kind == 'disconnect':
                    break  # Slack rotates sockets; open a new one
                if kind == 'hello':
                    self.status = 'polling'
                    self.last_error = ''
                    _log(f'[slack] connected as @{self.bot_username} ({self.team})')
                elif kind == 'events_api':
                    event = (envelope.get('payload') or {}).get('event') or {}
                    asyncio.create_task(self._guarded_event(client, event))

    async def _run(self):
        import websockets

        pause = 2

        def connected():
            nonlocal pause
            pause = 2

        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            if not (self.token and self.app_token):
                self.status = 'error'
                self.last_error = localefmt.chu(
                    'Cần đủ hai token: bot token (xoxb-...) và app token (xapp-...).',
                    'Both tokens are needed: the bot token (xoxb-...) and the app token (xapp-...).',
                )
                return
            if not await self._identify(client):
                self.status = 'error'
                self.last_error = self.loi_danh_tinh
                return
            while not self._stop:
                try:
                    await self._serve_socket(client, websockets, connected)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stop:
                        break
                    problem = f'{type(exc).__name__}: {exc}'[:300]
                    self.status = 'error'
                    self.last_error = problem
                    _log(f'[slack socket] {problem}')
                    await asyncio.sleep(pause)
                    pause = min(RECONNECT_MAX, pause * 2)
        _log('[slack] stopped')

    async def _guarded_event(self, client, event):
        try:
            await self._on_event(client, event)
        except Exception as exc:
            _log(f'[slack event] {type(exc).__name__}: {exc}')

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        for running in list(self._current.values()):
            if running and not running.done():
                running.cancel()
        self._current.clear()
        self._cho.clear()
        if self._task:
            self._task.cancel()
            self._task = None


def _retry_delay(response) -> int:
    """Seconds to wait after a 429: Retry-After, kept between 1 and RATE_LIMIT_MAX_WAIT."""
    try:
        asked = int(response.headers.get('Retry-After') or 1)
    except (TypeError, ValueError):
        asked = 1
    return max(1, min(asked, RATE_LIMIT_MAX_WAIT))


# Slack error codes the owner can do something about, put into words (Vietnamese, English).
# Any other code is shown as it is.
_ERRORS = {
    'invalid_auth': ('token không hợp lệ', 'invalid token'),
    'not_authed': ('thiếu token', 'no token sent'),
    'account_inactive': ('app hoặc workspace đã bị gỡ', 'the app or workspace was removed'),
    'token_revoked': ('token đã bị thu hồi', 'the token was revoked'),
    'missing_scope': (
        'app thiếu quyền (scope), xem hướng dẫn cài app Slack',
        'the app is missing a scope, see the Slack app setup guide',
    ),
    'not_in_channel': (
        'bot chưa được mời vào kênh này (/invite @bot)',
        'the bot is not in this channel (/invite @bot)',
    ),
    'channel_not_found': (
        'không tìm thấy kênh, hoặc bot chưa được mời vào',
        'channel not found, or the bot was not invited',
    ),
    'ratelimited': (
        'Slack đang giới hạn tần suất, thử lại sau',
        'Slack is rate limiting, try again later',
    ),
}


def _explain_error(code) -> str:
    code = str(code or 'unknown_error')
    words = _ERRORS.get(code)
    if not words:
        return code
    vietnamese, english = words
    return localefmt.chu(f'{vietnamese} ({code})', f'{english} ({code})')
