"""Naota's Slack channel, spoken over Socket Mode.

Why Socket Mode: the bot opens an outgoing WebSocket to Slack, so nothing has to listen on a public
address. A laptop or a box behind NAT works the same way the Telegram and Zalo pollers do, with no
HTTPS endpoint and no per-install signing secret as the Events API would demand.

Two tokens come with every Slack app and the bot uses both:
  - `xoxb-...` (bot token): every Web API call, i.e. posting, auth.test, file transfer;
  - `xapp-...` (app-level token with `connections:write`): only for opening the socket.

The class keeps the transport contract of `TelegramBot` and `ZaloBot` (described in `bot_gateway`),
so main.py's owner channel and `chatbot_runtime`'s customer bots can drive it like any other.

Slack quirks this module deals with:
  1. An envelope that is not ACKed inside 3 seconds is delivered again. We ACK first and work after;
     a repeat is caught by the dedupe memory regardless.
  2. A channel mention shows up as both `message` and `app_mention` when both are subscribed, so
     duplicates are keyed on (channel, ts) rather than on the event id.
  3. In channels the bot only speaks when mentioned or inside a thread it already took part in; a DM
     always gets an answer. Channel answers go to the thread of the message, keeping channels tidy.
  4. There is no typing indicator for bots. The owner sees a single status post that is edited while
     tools run and finally becomes the tool-trail line. Customer bots show nothing.
  5. Slack speaks mrkdwn (`*bold*`, `_italic_`, `<url|text>`), not Markdown; `md_to_mrkdwn`
     handles the common cases and anything left over still reads fine as plain text. `&`, `<` and
     `>` are escaped in both directions: outgoing so a stray `<` cannot open a control sequence,
     incoming (`inbound_text`) so the engine reads `a < b`, `@Kim`, `#sales`.

Behaviour aligned with Telegram, Discord and Lark (2026-11-20):
  - Each turn answers inside the thread its own message came from (`meta["thread_ts"]`), so a newer
    message elsewhere in the channel cannot pull a running answer into another thread.
  - Whether the bot already answered a thread is remembered across restarts: a thread it has not
    seen yet is checked once via conversations.replies.
  - Channel names (`chat_title`, from conversations.info) appear in the bot inbox and group list,
    and joining or leaving a channel is reported like on Telegram.
  - HTTP 429 is waited out (Retry-After) and the call repeated, instead of dropping the answer.
  These features use optional scopes (channels:read, groups:read, mpim:*). Apps built from the
  older manifest keep working, only without channel names and join/leave notices.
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

# Slack accepts up to 40k characters per post, but nobody reads a wall like that and Slack folds
# long posts behind "Show more", so answers are split well below it.
MAX_MSG = 3900
SEEN_WINDOW = 2000  # how many (channel, ts) keys the dedupe memory holds
DOWNLOAD_LIMIT_MB = 20
STATUS_EDIT_EVERY = 2.5  # seconds that must pass between two edits of the owner's status post
RECONNECT_MAX = 60  # cap, in seconds, on the backoff between socket reconnects
MAX_CACHE = 500  # size at which a lookup cache (names, titles, threads) is emptied
RETRIES_ON_429 = 2
RATE_LIMIT_MAX_WAIT = 30  # a Retry-After longer than this is cut down to it

_MENTION = re.compile(r'<@([A-Z0-9]+)(?:\|[^>]*)?>')
_WIRE_REFERENCE = re.compile(r'<([^<>\n]+)>')
_TOKEN_SPLIT = re.compile(r'[\s,;]+')
_BAD_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_FENCED_CODE = re.compile(r'(```.*?```)', re.S)
_GT_NOT_AT_LINE_START = re.compile(r'(?<!^)(?<!\n)>')
_WEB_SCHEME = re.compile(r'^https?://')

# Markdown to mrkdwn, applied one after another to text outside code fences.
_PROSE_REWRITES = (
    (re.compile(r'!\[([^\]]*)\]\(([^)]+)\)'), r'\1'),  # image: keep the alt text only
    (re.compile(r'\[([^\]]+)\]\((https?://[^)\s]+)\)'), r'<\2|\1>'),  # link to <url|text>
    (re.compile(r'^#{1,6}\s+(.+?)\s*#*$', re.M), r'*\1*'),  # heading to a bold line
    (re.compile(r'\*\*(.+?)\*\*'), r'*\1*'),
    (re.compile(r'__(.+?)__'), r'*\1*'),
    (re.compile(r'~~(.+?)~~'), r'~\1~'),
)

# `message` subtypes that mean a person wrote something; edits, deletions, joins and the rest are
# ignored.
_HUMAN_SUBTYPES = (None, 'file_share', 'thread_broadcast')
_CHANNEL_MEMBERSHIP = ('member_joined_channel', 'member_left_channel', 'channel_left', 'group_left')
_ENTITY_DECODING = (('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&'))


def _describe(exc: BaseException) -> str:
    return f'{type(exc).__name__}: {exc}'


def split_tokens(raw: object) -> tuple[str, str]:
    """Find the bot token ("xoxb-...") and the app token ("xapp-...") in one string, whatever their
    order and whether spaces, commas or semicolons separate them.

    The channel-account store keeps one encrypted secret per account, which is why both tokens
    travel together. When a prefix repeats, the last piece carrying it wins."""
    bot_token = app_token = ''
    for piece in _TOKEN_SPLIT.split(str(raw or '').strip()):
        if piece.startswith('xoxb-'):
            bot_token = piece
        elif piece.startswith('xapp-'):
            app_token = piece
    return bot_token, app_token


def escape(text: object) -> str:
    """Escape the characters Slack treats as markup. A `>` at the start of a line is a quote and is
    left alone."""
    out = str(text or '').replace('&', '&amp;').replace('<', '&lt;')
    return _GT_NOT_AT_LINE_START.sub('&gt;', out)


def _prose_to_mrkdwn(prose: str) -> str:
    for rule, target in _PROSE_REWRITES:
        prose = rule.sub(target, prose)
    return prose


def md_to_mrkdwn(text: object) -> str:
    """Convert engine Markdown to Slack mrkdwn. Code fences only get the escaping Slack needs."""
    parts = _FENCED_CODE.split(str(text or ''))
    # re.split with one group alternates prose (even index) and fenced code (odd index).
    return ''.join(
        escape(part) if position % 2 else _prose_to_mrkdwn(escape(part))
        for position, part in enumerate(parts)
    )


def _readable_reference(body: str, names: dict) -> str:
    """Render one `<...>` wire reference the way a person would have typed it."""
    target, _, label = body.partition('|')
    head, tail = target[:1], target[1:]
    if head == '@':
        return '@' + (label or names.get(tail) or tail)
    if head == '#':
        return '#' + (label or tail)
    if head == '!':
        if target.startswith('!subteam^'):
            return label or '@team'
        return '@' + (label or tail.split('^')[0])
    if target.startswith('mailto:'):
        return label or target.removeprefix('mailto:')
    same_as_target = label in (target, _WEB_SCHEME.sub('', target))
    return f'{label} ({target})' if label and not same_as_target else target


def inbound_text(text: object, names: dict | None = None) -> str:
    """Undo Slack's wire encoding; `names` maps a user id to the name to show.

    Examples: `<@U1>` becomes `@Kim`, `<#C1|sales>` becomes `#sales`, `<!here>` becomes `@here`,
    `<url|label>` becomes `label (url)`, `<url>` becomes `url`; entities are decoded last."""
    known = names or {}
    decoded = _WIRE_REFERENCE.sub(
        lambda hit: _readable_reference(hit.group(1), known), str(text or '')
    )
    for entity, char in _ENTITY_DECODING:
        decoded = decoded.replace(entity, char)
    return decoded


def _break_point(text: str, size: int) -> int:
    """Where to cut `text` so the first piece fits in `size`: a paragraph break, else a line break,
    as long as it lies in the second half; otherwise hard at `size`."""
    floor = size // 2
    for separator in ('\n\n', '\n'):
        position = text.rfind(separator, 0, size)
        if position >= floor:
            return position
    return size


def _chunks(text: object, size: int = MAX_MSG) -> list[str]:
    """Split a long answer into posts no longer than `size`, never mid-word when it can help it."""
    rest = str(text or '')
    if len(rest) <= size:
        return [rest]
    pieces = []
    while len(rest) > size:
        at = _break_point(rest, size)
        pieces.append(rest[:at].rstrip())
        rest = rest[at:].lstrip('\n')
    if rest.strip():
        pieces.append(rest)
    return pieces


def _log(line: str) -> None:
    print(line, file=sys.stderr)


def _bounded_put(cache: dict, key, value) -> None:
    """Write into a lookup cache; a cache past MAX_CACHE entries is wiped before the write."""
    if len(cache) > MAX_CACHE:
        cache.clear()
    cache[key] = value


def _forget_channel(pairs, chat):
    """Drop the (chat, thread) keys that belong to `chat` from a set or a dict."""
    if isinstance(pairs, dict):
        return {key: value for key, value in pairs.items() if key[0] != chat}
    return {key for key in pairs if key[0] != chat}


class SlackBot(HangLuot):
    """Slack side of the shared bot contract: start(), stop(), status, last_error, _task,
    send_text, send_file, plus what `bot_gateway.HangLuot` expects to find."""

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
        bot_token, app_token = split_tokens(token)
        self.token = bot_token
        self.app_token = app_token
        self.chat_ids = parse_chat_ids(chat_id)
        self.giau_trang_thai = bool(giau_trang_thai)
        self.commands = list(commands or [])

        # Hooks handed in by the gateway.
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.stt_fn = stt_fn
        # Buttons need an Interactivity request URL, which a Socket Mode app does not have.
        self.callback_fn = None
        self.download_dir = download_dir

        # Lifecycle, read by the gateway and the Channels page.
        self.status = 'off'  # off | starting | polling | error | stopped
        self.last_error = ''
        self._stop = False
        self._task = None
        self._current = {}
        self._cho = {}

        # Who the bot is, filled by auth.test.
        self.bot_id = ''  # the bot's USER id (U...); mentions point at this one
        self.bot_username = ''
        self.team = ''
        self.loi_danh_tinh = ''
        self.doc_moi_tin_nhom = False

        # Per-run memory.
        self._seen_keys = set()
        self._seen_queue = deque()
        self._thread = {}  # chat -> thread_ts the newest message there wants its answer in
        self._joined_threads = set()  # (chat, thread_ts) where the bot has posted
        self._user_names = {}  # user id -> display name
        self._channel_titles = {}  # channel id -> "#name", or "" for a DM / unknown
        self._thread_lookups = {}  # (chat, thread_ts) -> whether the bot replied there

    # ---- Web API ------------------------------------------------------------------------

    async def _request(self, client, method, token=None, json_body=None, form=None):
        """POST a Web API method. The result is always a dict; a transport failure becomes
        `{"ok": False, "error": ..., "net_error": True}` so callers deal with one shape only.

        A 429 (Slack allows roughly one post per second per channel) is waited out using
        Retry-After and the request is sent again, so bursts of chunks are no longer lost."""
        headers = {'Authorization': 'Bearer ' + str(token or self.token)}
        if json_body is None:
            payload = {'data': form or {}}
        else:
            headers['Content-Type'] = 'application/json; charset=utf-8'
            payload = {'json': json_body}
        url = SLACK_API.format(method=method)
        for attempt in range(RETRIES_ON_429 + 1):
            try:
                response = await client.post(url, headers=headers, **payload)
            except Exception as exc:
                return {'ok': False, 'error': _describe(exc), 'net_error': True}
            limited = response.status_code == 429
            if limited and attempt < RETRIES_ON_429:
                await asyncio.sleep(_retry_delay(response))
                continue
            try:
                return response.json() or {}
            except Exception:
                reason = 'ratelimited' if limited else f'HTTP {response.status_code}'
                return {'ok': False, 'error': reason}
        return {'ok': False, 'error': 'ratelimited'}

    async def _api(self, client, method, token=None, **payload):
        """Web API call whose arguments go out as a JSON body."""
        return await self._request(client, method, token, dict(payload))

    async def _api_fields(self, client, method, **fields):
        """Web API call sent as form fields, the only encoding users.info, conversations.* and
        files.getUploadURLExternal take."""
        return await self._request(client, method, form=fields)

    async def _post(self, client, chat, text, thread_ts=None):
        in_thread = {'thread_ts': thread_ts} if thread_ts else {}
        return await self._api(
            client,
            'chat.postMessage',
            channel=chat,
            text=md_to_mrkdwn(text),
            unfurl_links=False,
            **in_thread,
        )

    async def _send(self, client, chat, text, reply_markup=None, thread_ts=None):
        """Post an answer as one or more readable pieces. `reply_markup` exists only so that
        `bot_gateway._dispatch` can call every channel the same way. Without `thread_ts` the
        thread of the chat's newest message is used."""
        blank = not str(text or '').strip()
        if blank and self.giau_trang_thai:
            return
        where = thread_ts or self._thread.get(chat)
        content = text or localefmt.chu('(không có nội dung)', '(no content)')
        for piece in _chunks(content):
            result = await self._post(client, chat, piece, where)
            if result.get('ok'):
                if where:
                    self._joined_threads.add((chat, where))
            else:
                _log(f'[slack send] {str(result.get("error"))[:200]}')

    async def send_text(self, chat, text):
        """Send ONE message outside a turn (a reminder, the owner replying from the inbox) and
        return (ok, error). Uses its own HTTP client, so the socket does not have to be up."""
        message = str(text or '').strip()
        if not message:
            return False, 'empty message'
        if not self.token:
            return False, localefmt.chu(
                'thiếu bot token Slack (xoxb-...)', 'missing Slack bot token (xoxb-...)'
            )
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as http:
            for piece in _chunks(message):
                result = await self._post(http, chat, piece)
                if not result.get('ok'):
                    return False, _explain_error(result.get('error'))
        return True, ''

    async def send_file(self, path, caption='', chat=None, thread_ts=None):
        """Upload with Slack's three-call flow (files.upload was retired in 2025): ask
        getUploadURLExternal for a slot, PUT the bytes there, then completeUploadExternal.
        Returns (ok, error)."""
        destination = chat or next(iter(self.chat_ids), '')
        if not destination:
            return False, 'no channel to send to'
        local = Path(str(path))
        try:
            if not local.is_file():
                return False, f'file not found: {path}'
            data = local.read_bytes()
        except Exception as exc:
            return False, _describe(exc)
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as http:
            slot = await self._api_fields(
                http, 'files.getUploadURLExternal', filename=local.name, length=str(len(data))
            )
            if not slot.get('ok'):
                return False, _explain_error(slot.get('error'))
            try:
                put = await http.post(slot['upload_url'], content=data)
            except Exception as exc:
                return False, _describe(exc)
            if put.status_code >= 300:
                return False, f'upload HTTP {put.status_code}'
            completion = {
                'files': [{'id': slot.get('file_id'), 'title': local.name}],
                'channel_id': destination,
            }
            if caption:
                completion['initial_comment'] = md_to_mrkdwn(str(caption))[:3000]
            where = thread_ts or self._thread.get(destination)
            if where:
                completion['thread_ts'] = where
            finished = await self._api(http, 'files.completeUploadExternal', **completion)
            if not finished.get('ok'):
                return False, _explain_error(finished.get('error'))
        return True, ''

    # ---- Who is who ---------------------------------------------------------------------

    async def _identify(self, client) -> bool:
        """Call auth.test to learn the bot's user id, its name and the workspace."""
        me = await self._api(client, 'auth.test')
        if me.get('ok'):
            self.bot_id = str(me.get('user_id') or '')
            self.bot_username = str(me.get('user') or '')
            self.team = str(me.get('team') or '')
            self.loi_danh_tinh = ''
            return True
        why = _explain_error(me.get('error'))
        refusal = localefmt.chu(
            f'Slack từ chối bot token ({why}).', f'Slack refused the bot token ({why}).'
        )
        self.loi_danh_tinh = refusal
        return False

    async def _display_name(self, client, user_id) -> str:
        wanted = str(user_id or '')
        if wanted == '':
            return ''
        cached = self._user_names.get(wanted)
        if cached is not None:
            return cached
        found = await self._api_fields(client, 'users.info', user=wanted)
        account = found.get('user') or {}
        profile = account.get('profile') or {}
        name = profile.get('display_name') or profile.get('real_name') or account.get('name') or ''
        _bounded_put(self._user_names, wanted, str(name))
        return self._user_names[wanted]

    async def _channel_title(self, client, chat) -> str:
        """ "#sales" for a channel. Empty for a DM, or when the app has no channels:read /
        groups:read (manifests older than 2026-11-20). Refusals are cached as well, so a missing
        scope costs one call per channel instead of one per message."""
        channel_id = str(chat or '')
        if channel_id.startswith('D') or not channel_id:
            return ''
        if channel_id in self._channel_titles:
            return self._channel_titles[channel_id]
        found = await self._api_fields(client, 'conversations.info', channel=channel_id)
        channel = found.get('channel') or {}
        # Group DMs carry a machine name like "mpdm-kim--an-1"; the inbox lists the people instead.
        direct = channel.get('is_im') or channel.get('is_mpim')
        named = found.get('ok') and channel.get('name') and not direct
        title = '#' + str(channel['name']) if named else ''
        # Only a network failure deserves another try later; any API answer, even a no, sticks.
        if found.get('ok') or not found.get('net_error'):
            _bounded_put(self._channel_titles, channel_id, title)
        elif len(self._channel_titles) > MAX_CACHE:
            self._channel_titles.clear()
        return title

    async def _bot_spoke_in(self, client, chat, thread) -> bool:
        """Did the bot post in this thread? Threads met during this run are answered from memory;
        any other (after a restart, or an old thread) is read once through conversations.replies,
        so a thread the bot answered keeps working across restarts."""
        pair = (str(chat or ''), str(thread or ''))
        if '' in pair:
            return False
        if pair in self._joined_threads:
            return True
        if pair in self._thread_lookups:
            return self._thread_lookups[pair]
        replies = await self._api_fields(
            client, 'conversations.replies', channel=pair[0], ts=pair[1], limit='200'
        )
        posters = {str(entry.get('user') or '') for entry in replies.get('messages') or []}
        spoke = bool(self.bot_id) and self.bot_id in posters
        if spoke:
            self._joined_threads.add(pair)
        if replies.get('net_error'):
            if len(self._thread_lookups) > MAX_CACHE:
                self._thread_lookups.clear()
        else:
            _bounded_put(self._thread_lookups, pair, spoke)
        return spoke

    async def _readable(self, client, text) -> str:
        """The message as its writer meant it (see `inbound_text`), with other people's mentions
        replaced by their names."""
        others = set(_MENTION.findall(str(text or ''))) - {self.bot_id}
        lookup = {}
        for user_id in others:
            lookup[user_id] = await self._display_name(client, user_id)
        return inbound_text(text, lookup)

    # ---- Incoming events ----------------------------------------------------------------

    def _already_seen(self, key) -> bool:
        """Record `key`; answer True when it was recorded before (a redelivery or twin event)."""
        if not key:
            return False
        if key in self._seen_keys:
            return True
        self._seen_keys.add(key)
        self._seen_queue.append(key)
        while len(self._seen_queue) > SEEN_WINDOW:
            self._seen_keys.discard(self._seen_queue.popleft())
        return False

    def _addressed(self, event) -> bool:
        if event.get('type') == 'app_mention':
            return True
        return bool(self.bot_id) and self.bot_id in _MENTION.findall(str(event.get('text') or ''))

    def _without_own_mention(self, text) -> str:
        cleaned = str(text or '')
        if self.bot_id:
            own = re.compile(rf'<@{re.escape(self.bot_id)}(?:\|[^>]*)?>')
            cleaned = own.sub('', cleaned)
        return cleaned.strip()

    async def _turn_meta(self, client, event) -> dict:
        chat = str(event.get('channel') or '')
        is_dm = chat.startswith('D') or str(event.get('channel_type') or '') == 'im'
        sender = str(event.get('user') or '')
        sender_name = await self._display_name(client, sender)
        thread = str(event.get('thread_ts') or '')
        mentioned = self._addressed(event)
        replying = False
        if thread and not is_dm:
            replying = (chat, thread) in self._joined_threads
            if not mentioned and not replying:
                replying = await self._bot_spoke_in(client, chat, thread)
        meta = dict(platform='slack', chat_id=chat, chat_type='private' if is_dm else 'group')
        meta['chat_title'] = '' if is_dm else await self._channel_title(client, chat)
        meta.update(user_name=sender_name, username=sender_name, user_id=sender)
        meta.update(message_id=str(event.get('ts') or ''), bot_username=self.bot_username)
        meta.update(mentioned=mentioned, reply_to_bot=replying)
        return meta

    def _download_folder(self, chat) -> Path:
        where = self.download_dir
        if callable(where):
            where = where(chat)
        return Path(where) if where else Path('slack-inbox')

    async def _transcribe(self, data, name) -> str:
        """A voice clip turned into the line the turn reads: the transcript, or why there is none."""
        transcriber = self.stt_fn
        if not transcriber:
            return stt.loi_thanh_dong('thieu_key')
        try:
            heard = await transcriber(data, name) or {}
        except Exception as exc:
            heard = {'ok': False, 'noi_voi_naota': stt.loi_thanh_dong('loi', _describe(exc))}
        if heard.get('ok'):
            return stt.khoi_thoai(heard.get('text'), 'Slack')
        return heard.get('noi_voi_naota') or stt.loi_thanh_dong('loi')

    async def _fetch_private(self, client, url) -> bytes:
        response = await client.get(
            url,
            headers={'Authorization': f'Bearer {self.token}'},
            timeout=httpx.Timeout(180.0),
            follow_redirects=True,
        )
        response.raise_for_status()
        return response.content

    async def _attachments_note(self, client, event, meta) -> str:
        """Take care of what the user attached (first four files): voice clips are transcribed,
        anything else lands in the download folder. Returns lines to add to the turn's text."""
        added = []
        ceiling = DOWNLOAD_LIMIT_MB * 1024 * 1024
        for attached in (event.get('files') or [])[:4]:
            label = str(attached.get('name') or attached.get('title') or 'file')
            link = attached.get('url_private_download') or attached.get('url_private')
            too_big = int(attached.get('size') or 0) > ceiling
            if not link:
                continue
            if too_big:
                added.append(f'[{label}: > {DOWNLOAD_LIMIT_MB}MB, not downloaded]')
                continue
            try:
                blob = await self._fetch_private(client, link)
            except Exception as exc:
                added.append(f'[{label}: download failed, {type(exc).__name__}]')
                continue
            audio = str(attached.get('mimetype') or '').startswith('audio/')
            if audio or attached.get('subtype') == 'slack_audio':
                added.append(await self._transcribe(blob, label))
                continue
            inbox = self._download_folder(meta.get('chat_id', ''))
            inbox.mkdir(parents=True, exist_ok=True)
            target = inbox / _BAD_FILENAME_CHARS.sub('_', f'slack_{int(time.time())}_{label}')
            target.write_bytes(blob)
            added.append(
                localefmt.chu(
                    f'[Người dùng gửi file qua Slack, đã tải về: {target}]',
                    f'[The user sent a file on Slack, downloaded to: {target}]',
                )
            )
        return '\n'.join(added)

    def _is_person_message(self, event) -> bool:
        """A plain message or file share from someone other than this bot. The bot's own posts,
        and edits, deletions and joins, arrive as `message` too, marked by a subtype or bot_id."""
        from_a_bot = bool(event.get('bot_id'))
        if from_a_bot or event.get('subtype') not in _HUMAN_SUBTYPES:
            return False
        return str(event.get('user') or '') != self.bot_id

    def _may_use(self, meta, chat) -> bool:
        allowed = self.chat_ids
        return not allowed or meta['user_id'] in allowed or chat in allowed

    async def _on_event(self, client, ev):
        kind = ev.get('type')
        if kind in _CHANNEL_MEMBERSHIP:
            await self._membership_changed(client, ev)
            return
        wanted = kind in ('message', 'app_mention') and self._is_person_message(ev)
        if not wanted:
            return
        chat = str(ev.get('channel') or '')
        if not chat or self._already_seen(f'{chat}:{ev.get("ts")}'):
            return
        meta = await self._turn_meta(client, ev)
        group_chat = meta['chat_type'] != 'private'
        if group_chat:
            await self._announce_group(meta)
            # The owner bot answers in a channel only when called, or when a thread it answered
            # goes on; anything else is people talking among themselves. A customer bot sees the
            # message regardless, flags attached, and its own reply policy decides in precheck.
            called = meta['mentioned'] or meta['reply_to_bot']
            if not called and not self.giau_trang_thai:
                return
        if not self._may_use(meta, chat):
            await self._send(
                client,
                chat,
                localefmt.chu(
                    'Bạn không có quyền dùng bot Naota này.',
                    'You are not allowed to use this Naota bot.',
                ),
            )
            return
        body = await self._readable(client, self._without_own_mention(ev.get('text')))
        # Slack claims every message starting with "/" as its own slash command and rejects it
        # before Naota sees it, so "!stop", "!new"... stand in for the slash commands of other
        # channels.
        if body[:1] == '!' and body[1:2].isalpha():
            body = '/' + body[1:]
        if ev.get('files'):
            extra = await self._attachments_note(client, ev, meta)
            if extra:
                body = f'{body}\n{extra}'.strip()
        if body == '':
            return
        own_thread = str(ev.get('thread_ts') or '')
        if not own_thread and group_chat:
            own_thread = str(ev.get('ts') or '')
        self._thread[chat] = own_thread or None
        # The turn keeps ITS OWN thread: `_thread[chat]` moves as soon as someone writes in another
        # thread of the channel, and this answer must stay put.
        meta['thread_ts'] = own_thread
        await self._dispatch(client, chat, body, meta)

    async def _announce_group(self, meta, kind='thay_nhom'):
        notify = self.event_fn
        if not notify:
            return
        info = {key: meta.get(key, '') for key in ('chat_id', 'chat_title', 'chat_type')}
        info['chat_id_moi'] = ''
        try:
            await notify(kind, info)
        except Exception as exc:
            _log(f'[slack group event] {_describe(exc)}')

    async def _membership_changed(self, client, event):
        """The bot joined or left a channel (Telegram's `vao_nhom` / `roi_nhom`). A join puts the
        channel on the Chatbot page right away, before anyone calls the bot; a leave removes it so
        the page no longer offers a channel the bot has left."""
        kind = event.get('type')
        channel = str(event.get('channel') or '')
        if channel == '':
            return
        if kind in ('member_joined_channel', 'member_left_channel'):
            someone_else = not self.bot_id or str(event.get('user') or '') != self.bot_id
            if someone_else:
                return
        if kind == 'member_joined_channel':
            title = await self._channel_title(client, channel)
            joined = {'chat_id': channel, 'chat_title': title, 'chat_type': 'group'}
            await self._announce_group(joined, 'vao_nhom')
            return
        self._channel_titles.pop(channel, None)
        self._joined_threads = _forget_channel(self._joined_threads, channel)
        self._thread_lookups = _forget_channel(self._thread_lookups, channel)
        left = {'chat_id': channel, 'chat_title': '', 'chat_type': 'group'}
        await self._announce_group(left, 'roi_nhom')

    # ---- A turn -------------------------------------------------------------------------

    async def _deliver_files(self, client, chat, files, thread):
        for entry in files:
            if isinstance(entry, dict):
                file_path, note = entry.get('path'), entry.get('caption', '')
            else:
                file_path, note = entry, ''
            ok, error = await self.send_file(file_path, note, chat=chat, thread_ts=thread)
            if ok:
                continue
            _log(f'[slack send file] {file_path}: {error}')
            if self.giau_trang_thai:
                continue
            warning = f'⚠ {Path(str(file_path)).name}: {error}'
            await self._send(client, chat, warning, thread_ts=thread)

    async def _handle_turn(self, client, chat, text, meta=None):
        used = []
        began = time.monotonic()
        thread = str((meta or {}).get('thread_ts') or '') or self._thread.get(chat)
        status = {'ts': None, 'edited': 0.0}

        # With the trail switched off no status post is made, so nothing stays behind in the chat.
        show_status = not self.giau_trang_thai and trace_wanted()
        if show_status:
            working = localefmt.chu('⏳ Đang làm...', '⏳ Working...')
            posted = await self._post(client, chat, working, thread)
            if posted.get('ok'):
                status['ts'] = posted.get('ts')

        async def progress(line):
            name = ten_tool(line)
            if name and name not in used:
                used.append(name)
            now = time.monotonic()
            if not status['ts'] or now - status['edited'] <= STATUS_EDIT_EVERY:
                return
            status['edited'] = now
            shown = '⏳ ' + ' · '.join(used[-4:]) if used else '⏳'
            await self._api(client, 'chat.update', channel=chat, ts=status['ts'], text=shown)

        try:
            answer = await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            if status['ts']:
                await self._api(client, 'chat.delete', channel=chat, ts=status['ts'])
            return
        except Exception as exc:
            _log(f'[slack turn failed] {_describe(exc)}')
            from telegram_bot import CAU_LOI_NGUOI_THAT

            answer = CAU_LOI_NGUOI_THAT if self.giau_trang_thai else f'⚠ {_describe(exc)}'

        files, quiet = [], False
        if isinstance(answer, dict):
            files = answer.get('files') or []
            quiet = bool(answer.get('im_lang'))
            answer = answer.get('text') or ''
        if status['ts']:
            # The status post becomes the tool trail: a lasting record, as on Telegram, of what
            # Naota touched during the turn.
            trail = escape(dong_vet(used, time.monotonic() - began))
            await self._api(client, 'chat.update', channel=chat, ts=status['ts'], text=trail)
        wrote = bool(str(answer or '').strip())
        if quiet and not (wrote or files):
            return
        if wrote or not files:
            await self._send(client, chat, answer, thread_ts=thread)
        await self._deliver_files(client, chat, files, thread)

    # ---- Socket Mode --------------------------------------------------------------------

    async def _socket_url(self, client) -> str:
        answer = await self._api(client, 'apps.connections.open', token=self.app_token)
        if not (answer.get('ok') and answer.get('url')):
            raise RuntimeError(_explain_error(answer.get('error')))
        return str(answer['url'])

    async def _on_envelope(self, client, socket, envelope) -> bool:
        """Handle one socket frame; True means Slack asked for a fresh socket."""
        # ACK comes first: Slack redelivers anything unacknowledged after 3 seconds, and a turn
        # takes far longer than that.
        envelope_id = envelope.get('envelope_id')
        if envelope_id:
            await socket.send(json.dumps({'envelope_id': envelope_id}))
        kind = envelope.get('type')
        if kind == 'disconnect':
            return True  # Slack rotates its sockets; reconnect
        if kind == 'hello':
            self.status = 'polling'
            self.last_error = ''
            _log(f'[slack] connected as @{self.bot_username} ({self.team})')
        elif kind == 'events_api':
            event = (envelope.get('payload') or {}).get('event') or {}
            asyncio.create_task(self._guarded_event(client, event))
        return False

    async def _serve_socket(self, client, websockets, on_connected) -> None:
        """Run one socket session until Slack wants a new one or the bot stops."""
        url = await self._socket_url(client)
        async with websockets.connect(url, max_size=8 * 1024 * 1024, ping_interval=30) as socket:
            on_connected()
            async for frame in socket:
                if self._stop:
                    return
                try:
                    envelope = json.loads(frame)
                except Exception:
                    continue
                if await self._on_envelope(client, socket, envelope):
                    return

    def _missing_tokens(self) -> str:
        if self.token and self.app_token:
            return ''
        return localefmt.chu(
            'Cần đủ hai token: bot token (xoxb-...) và app token (xapp-...).',
            'Both tokens are needed: the bot token (xoxb-...) and the app token (xapp-...).',
        )

    async def _run(self):
        import websockets

        backoff = {'seconds': 2}

        def connected():
            backoff['seconds'] = 2

        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as http:
            problem = self._missing_tokens()
            if not problem and not await self._identify(http):
                problem = self.loi_danh_tinh
            if problem:
                self.status = 'error'
                self.last_error = problem
                return
            while not self._stop:
                try:
                    await self._serve_socket(http, websockets, connected)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stop:
                        break
                    reason = _describe(exc)[:300]
                    self.status, self.last_error = 'error', reason
                    _log(f'[slack socket] {reason}')
                    await asyncio.sleep(backoff['seconds'])
                    backoff['seconds'] = min(RECONNECT_MAX, backoff['seconds'] * 2)
        _log('[slack] stopped')

    async def _guarded_event(self, client, event):
        try:
            await self._on_event(client, event)
        except Exception as exc:
            _log(f'[slack event] {_describe(exc)}')

    def start(self):
        self.status = 'starting'
        self._stop = False
        idle = self._task is None or self._task.done()
        if idle:
            self._task = asyncio.create_task(self._run())

    def stop(self):
        self.status = 'stopped'
        self._stop = True
        turns = [task for task in self._current.values() if task and not task.done()]
        for task in turns:
            task.cancel()
        for registry in (self._current, self._cho):
            registry.clear()
        main_loop, self._task = self._task, None
        if main_loop:
            main_loop.cancel()


def _retry_delay(response) -> int:
    """How long to sleep after a 429: Retry-After, held between 1 and RATE_LIMIT_MAX_WAIT."""
    raw = response.headers.get('Retry-After') or 1
    try:
        wait = int(raw)
    except (TypeError, ValueError):
        wait = 1
    return min(max(wait, 1), RATE_LIMIT_MAX_WAIT)


# Slack error codes put into words the owner can act on, as (Vietnamese, English). Codes missing
# here are shown unchanged.
_ERROR_WORDS = {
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


def _explain_error(code: object) -> str:
    code_text = str(code or 'unknown_error')
    words = _ERROR_WORDS.get(code_text)
    if words is None:
        return code_text
    vi_words, en_words = words
    return localefmt.chu(f'{vi_words} ({code_text})', f'{en_words} ({code_text})')
