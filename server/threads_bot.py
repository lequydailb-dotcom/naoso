"""Threads (Meta) channel: replies under the owner's Threads posts reach the inbox, and the bot can
answer them in public. Built like `messenger_bot`: Threads POSTs each new reply to a webhook, and
Naota never polls.

The two parts:
  - `ThreadsBot` is the transport, with the `TelegramBot` contract (start/stop/send_text/send_file).
    `start()` holds no connection open: it checks the token, refreshes it when due, and registers
    the bot under its Threads user id.
  - `handle_webhook(payload)` runs from `/threads/webhook` in main.py after the signature passed.
    Each `replies` notification goes to the bot registered for the account it concerns.

What the platform permits, and therefore what happens here:
  - The Threads API has NO private messages, so only replies (comments) under the owner's posts are
    handled.
  - A top-level reply under a post is a conversation of its own, keyed by that reply's id; a reply
    to a reply joins the conversation of its parent. Naota answers with a reply to that id (a TEXT
    container with `reply_to_id`, then published). One reply holds 500 characters, so a longer
    answer is split.
  - The bot's own replies arrive on the webhook too and are skipped, so it never answers itself.
  - Moderation: a reply can be hidden (`/manage_reply`) but not deleted, which only its author can
    do.
  - Tokens: the long-lived user token lasts 60 days. The bot's hourly loop refreshes it
    (`th_refresh_token`) once it is a few weeks old, so a connected account keeps working past two
    months. Only the token of this channel account is refreshed and saved; another token for the
    same Threads profile (one a posting script keeps, say) is separate and never read or written
    here.

One account's credentials, as the channel-account store holds them:
"<threads user id> <access token> <app secret>". Its meta carries `username`, `app_id`, `comments`
("off" / "inbox" / "reply") and `token_at` (when the token was last issued or refreshed)."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections import deque
from contextlib import suppress

import httpx

import localefmt
from bot_gateway import HangLuot, parse_chat_ids, ten_tool, with_trace
from whatsapp_bot import verify_signature  # noqa: F401 - Meta signs the same way; re-exported

GRAPH_HOST = os.getenv('NAOTA_THREADS_GRAPH', 'https://graph.threads.net')
GRAPH = f'{GRAPH_HOST}/v1.0'
# Threads accepts 500 characters per post.
MAX_REPLY = 490
MAX_DEDUPE = 4000
COMMENT_MODES = ('off', 'inbox', 'reply')
COMMENT_MODE_DEFAULT = 'inbox'
REPLIES_FIELD = 'replies'
# A token is refreshed at 20 days old: it lives 60, and Meta wants it at least a day old.
REFRESH_AFTER = 20 * 86400

_APP_SECRET_FORM = re.compile(r'[0-9a-fA-F]{32}')
_SPACES = re.compile(r'\s+')
_POST_CACHE_LIMIT = 500
_TITLE_PREVIEW = 60
_WAKE_EVERY_S = 3600

# The ThreadsBot serving each Threads user id.
_REGISTRY: dict[str, ThreadsBot] = {}


def registered() -> dict:
    return _REGISTRY.copy()


def split_credentials(stored) -> dict:
    """Split "<user id> <access token> <app secret>". Extra spaces are fine, and so is either order
    of the last two (the app secret is 32 hex characters; the token is longer)."""
    found = {'user_id': '', 'access_token': '', 'app_secret': ''}
    pieces = [piece for piece in _SPACES.split(str(stored or '').strip()) if piece]
    for piece in pieces:
        if piece.isdigit() and not found['user_id']:
            found['user_id'] = piece
        elif _APP_SECRET_FORM.fullmatch(piece) and not found['app_secret']:
            found['app_secret'] = piece
        elif not found['access_token']:
            found['access_token'] = piece
    return found


def join_credentials(uid: str, access_token: str, secret: str) -> str:
    return f'{uid} {access_token} {secret}'


def md_to_plain(markdown: str) -> str:
    # Messenger already flattens Markdown for a plain-text channel; Threads shares it.
    from messenger_bot import md_to_plain as flatten

    return flatten(markdown)


def _cut_point(text: str, size: int) -> int:
    """Where to split text that is longer than size: a newline, else a space, else size."""
    half = size // 2
    for separator in ('\n', ' '):
        position = text.rfind(separator, 0, size)
        if position >= half:
            return position
    return size


def _chunks(body: str, limit: int = MAX_REPLY) -> list:
    rest = str(body or '').strip()
    parts = []
    while len(rest) > limit:
        cut = _cut_point(rest, limit)
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        parts.append(rest)
    return parts


def comment_mode(account: str) -> str:
    chosen = ''
    with suppress(Exception):
        import channel_accounts

        stored = channel_accounts.get_account(str(account or '')) or {}
        chosen = str((stored.get('meta') or {}).get('comments') or '')
    return chosen if chosen in COMMENT_MODES else COMMENT_MODE_DEFAULT


_NOTE_HEAD = '[Đây là BÌNH LUẬN CÔNG KHAI trên Threads, dưới một bài của tài khoản'
_NOTE_TAIL = (
    '. Câu trả lời của bạn hiện công khai ngay dưới bình luận này, ai cũng đọc được, tối đa 500'
    ' ký tự: trả lời ngắn gọn, lịch sự, không nêu số điện thoại, địa chỉ hay thông tin riêng của'
    ' khách. Threads không có tin nhắn riêng, cần trao đổi riêng thì mời khách nhắn qua kênh khác'
    ' của shop.]'
)


def comment_note(post: str = '') -> str:
    """The line the model reads before answering: its reply is public. It is a model prompt, so it
    stays in Vietnamese only."""
    excerpt = str(post or '').strip()
    quoted = f' (bài: "{excerpt[:300]}")' if excerpt else ''
    return _NOTE_HEAD + quoted + _NOTE_TAIL


def _nested_id(value: dict, key: str) -> str:
    return str((value.get(key) or {}).get('id') or '')


def _is_own(value: dict, author: str, own_username: str, own_id: str) -> bool:
    same_name = bool(own_username and author) and author.lower() == str(own_username).lower()
    return same_name or (bool(own_id) and _nested_id(value, 'from') == str(own_id))


def reply_event(value: dict, own_username: str = '', own_id: str = ''):
    """The reply one `replies` notification value carries, or None.

    The account's own replies are skipped (every answer Naota sends comes back this way). A
    top-level reply, whose parent is the root post, starts its own conversation; a reply to a
    reply joins its parent's."""
    body = value or {}
    reply_id = str(body.get('id') or '')
    author = str(body.get('username') or '')
    if not reply_id or _is_own(body, author, own_username, own_id):
        return None
    post_id = _nested_id(body, 'root_post')
    parent = _nested_id(body, 'replied_to')
    return dict(
        reply_id=reply_id,
        thread_id=parent if parent and parent != post_id else reply_id,
        post_id=post_id,
        username=author,
        text=str(body.get('text') or '').strip(),
        permalink=str(body.get('permalink') or ''),
        media_type=str(body.get('media_type') or ''),
    )


def _as_list(values) -> list:
    if isinstance(values, list):
        return values
    if isinstance(values, dict):
        return [values]
    return []


def _notifications(envelope: dict) -> list:
    """Every (account id, field, value) in a webhook payload. Threads sends one notification per
    request, shaped {"app_id", "topic", "target_id", "values": {"field", "value"}}. The `entry` /
    `changes` shape of the other Meta webhooks is read as well, so a new envelope drops no
    replies."""
    body = envelope or {}
    found = []
    for item in _as_list(body.get('values')):
        item = item or {}
        inner = item.get('value') or {}
        # The post owner is looked at only when the envelope names no target.
        target = body.get('target_id') or (inner.get('root_post') or {}).get('owner_id')
        found.append((str(target or ''), str(item.get('field') or ''), inner))
    for entry in body.get('entry') or []:
        for change in (entry or {}).get('changes') or []:
            change = change or {}
            found.append(
                (
                    str(entry.get('id') or ''),
                    str(change.get('field') or ''),
                    change.get('value') or {},
                )
            )
    return found


def _bot_for(account: str, value) -> ThreadsBot | None:
    serving = _REGISTRY.get(account)
    if not serving:
        owner = str(((value or {}).get('root_post') or {}).get('owner_id') or '')
        serving = _REGISTRY.get(owner)
    return serving


async def handle_webhook(envelope: dict) -> int:
    """Give each new reply to the bot of its account. Returns how many were given."""
    handed = 0
    for account, field, body in _notifications(envelope):
        # Only replies are handled; mentions and other fields are ignored.
        serving = _bot_for(account, body) if field == REPLIES_FIELD else None
        if serving:
            asyncio.create_task(serving._safe_reply(body))
            handed += 1
        elif field == REPLIES_FIELD:
            print(f'[threads] reply for account {account} but no bot runs for it', file=sys.stderr)
    return handed


def _err(answer: dict, default: str) -> str:
    problem = (answer or {}).get('error') or {}
    code = problem.get('code')
    text = str(problem.get('message') or default)
    if str(code) == '190':
        return localefmt.chu(
            'token Threads hết hạn hoặc bị thu hồi, đăng nhập Threads lại ở thẻ Kết nối Meta (190)',
            'the Threads token expired or was revoked, log in to Threads again on the Meta card (190)',
        )
    if str(code) in ('10', '200'):
        return localefmt.chu(
            f'app chưa có quyền này trên Threads ({code}): đăng nhập Threads lại và cấp đủ quyền',
            f'the app lacks this Threads permission ({code}): log in to Threads again and grant all',
        )
    return f'{text} ({code})' if code else text


async def whoami(http, access_token: str) -> dict:
    """The Threads account behind a token: {"ok", "id", "username", "name"}, or {"ok": False,
    "error"}."""
    query = {'fields': 'id,username,name', 'access_token': access_token}
    try:
        answer = (await http.get(f'{GRAPH}/me', params=query)).json() or {}
    except Exception as error:
        message = localefmt.chu(
            f'Không nối được Threads: {error}', f'Could not reach Threads: {error}'
        )
        return {'ok': False, 'error': message}
    if answer.get('error') or not answer.get('id'):
        return {'ok': False, 'error': _err(answer, 'invalid token')}
    return dict(
        ok=True,
        id=str(answer['id']),
        username=str(answer.get('username') or ''),
        name=str(answer.get('name') or ''),
    )


async def refresh_token(http, current: str) -> dict:
    """A new 60-day token for a long-lived one: {"ok", "access_token", "expires_in"} or
    {"ok": False, "error"}."""
    query = {'grant_type': 'th_refresh_token', 'access_token': current}
    try:
        answer = (await http.get(f'{GRAPH_HOST}/refresh_access_token', params=query)).json() or {}
    except Exception as error:
        return {'ok': False, 'error': f'{type(error).__name__}: {error}'}
    if answer.get('error') or not answer.get('access_token'):
        return {'ok': False, 'error': _err(answer, 'refresh failed')}
    lifetime = int(answer.get('expires_in') or 0)
    return {'ok': True, 'access_token': str(answer['access_token']), 'expires_in': lifetime}


def _short_client(seconds: float):
    return httpx.AsyncClient(timeout=httpx.Timeout(seconds))


def _json_or_empty(response) -> dict:
    body = {}
    with suppress(Exception):
        body = response.json() or {}
    return body


def _unpack(answer):
    """(text, quiet) of what answer_fn returned: a plain answer, or a dict that may ask silence."""
    if isinstance(answer, dict):
        return answer.get('text') or '', bool(answer.get('im_lang'))
    return answer, False


class ThreadsBot(HangLuot):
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
        parts = dict(token) if isinstance(token, dict) else split_credentials(token)
        self.user_id = str(parts.get('user_id') or '')
        self.token = str(parts.get('access_token') or '')
        self.app_secret = str(parts.get('app_secret') or '')
        self.giau_trang_thai, self.chat_ids = bool(giau_trang_thai), parse_chat_ids(chat_id)
        self.answer_fn, self.command_fn = answer_fn, command_fn
        # Threads has no buttons, so there is never a callback.
        self.callback_fn = None
        self.precheck_fn, self.event_fn = precheck_fn, event_fn
        self.commands, self.download_dir = list(commands or []), download_dir
        # Turn bookkeeping HangLuot expects: the running turn and the queued batch per chat.
        self._task, self._current, self._cho, self._stop = None, {}, {}, False
        self.status, self.last_error = 'off', ''
        self.bot_id, self.bot_username = self.user_id, ''
        self.loi_danh_tinh, self.doc_moi_tin_nhom, self.last_inbound = '', False, 0.0
        self._handled = set()
        self._handled_order = deque()
        self._post_texts: dict = {}
        self._client, self.account_id = None, ''

    def _has_login(self) -> bool:
        return bool(self.token and self.user_id)

    # ---- Graph calls ------------------------------------------------------------------------
    async def _post(self, http, endpoint, fields) -> dict:
        try:
            response = await http.post(
                f'{GRAPH}/{endpoint}', params={**fields, 'access_token': self.token}
            )
            answer = _json_or_empty(response)
            status = response.status_code
            if status < 300 and not answer.get('error'):
                answer['ok'] = True
                return answer
            code = (answer.get('error') or {}).get('code') or status
            return {'ok': False, 'code': code, 'error': _err(answer, f'HTTP {status}')}
        except Exception as error:
            return {'ok': False, 'error': f'{type(error).__name__}: {error}'}

    async def _reply(self, http, parent, body) -> dict:
        """Publish one TEXT reply under the post or reply `parent`: make the container, then
        publish it."""
        draft = {'media_type': 'TEXT', 'text': body, 'reply_to_id': str(parent)}
        container = await self._post(http, f'{self.user_id}/threads', draft)
        if not container.get('ok'):
            return container
        if not container.get('id'):
            missing = localefmt.chu('Threads không trả mã bài', 'Threads returned no container id')
            return {'ok': False, 'error': missing}
        publish = {'creation_id': str(container['id'])}
        return await self._post(http, f'{self.user_id}/threads_publish', publish)

    async def hide_reply(self, target, hide: bool = True) -> dict:
        flag = 'true' if hide else 'false'
        async with _short_client(30.0) as http:
            return await self._post(http, f'{target}/manage_reply', {'hide': flag})

    async def _send(self, http, conversation, body, reply_markup=None):
        if self.giau_trang_thai and not str(body or '').strip():
            return
        plain = md_to_plain(body or localefmt.chu('(không có nội dung)', '(no content)'))
        for piece in _chunks(plain):
            sent = await self._reply(http, conversation, piece)
            if not sent.get('ok'):
                self.last_error = sent.get('error', '')
                print(f'[threads send] {sent.get("error")}', file=sys.stderr)
                break

    async def send_text(self, chat, text):
        plain = md_to_plain(str(text or '').strip())
        if not plain:
            return False, 'empty message'
        if not self._has_login():
            missing = localefmt.chu(
                'thiếu tài khoản hoặc token Threads', 'missing the Threads account or token'
            )
            return False, missing
        async with _short_client(30.0) as http:
            for piece in _chunks(plain):
                sent = await self._reply(http, chat, piece)
                if not sent.get('ok'):
                    return False, sent.get('error', '')
        return True, ''

    async def send_file(self, path, caption='', chat=None):
        refusal = localefmt.chu(
            'Naota chỉ trả lời bình luận Threads bằng chữ',
            'Naota answers Threads replies with text only',
        )
        return False, refusal

    async def _fetch_post_text(self, http, post) -> str:
        words = ''
        with suppress(Exception):
            query = {'fields': 'text', 'access_token': self.token}
            response = await http.get(f'{GRAPH}/{post}', params=query)
            words = _SPACES.sub(' ', str((response.json() or {}).get('text') or '')).strip()
        return words

    async def _post_text(self, http, post) -> str:
        """The opening words of the post a reply belongs to, for the inbox title and the bot.
        Cached."""
        if post and post not in self._post_texts:
            fetched = await self._fetch_post_text(http, post)
            if len(self._post_texts) > _POST_CACHE_LIMIT:
                self._post_texts.clear()
            self._post_texts[post] = fetched
        return self._post_texts[post] if post else ''

    # ---- Incoming ---------------------------------------------------------------------------
    def _seen_before(self, reply_id) -> bool:
        key = str(reply_id or '')
        repeat = bool(key) and key in self._handled
        if key and not repeat:
            self._handled.add(key)
            self._handled_order.append(key)
            while len(self._handled_order) > MAX_DEDUPE:
                self._handled.discard(self._handled_order.popleft())
        return repeat

    async def _safe_reply(self, notification):
        try:
            await self._on_reply(notification)
        except Exception as error:
            print(f'[threads reply] {type(error).__name__}: {error}', file=sys.stderr)

    def _conversation_meta(self, event, post) -> dict:
        preview = post[:_TITLE_PREVIEW] + '...' if len(post) > _TITLE_PREVIEW else post
        handle = event['username']
        title = localefmt.chu('Bình luận Threads', 'Threads reply')
        if preview:
            title += f': {preview}'
        return {
            'platform': 'threads',
            'chat_id': event['thread_id'],
            'chat_type': 'private',
            'chat_title': title,
            'user_name': '@' + handle if handle else '',
            'username': handle,
            'user_id': handle or event['thread_id'],
            'message_id': event['reply_id'],
            'bot_username': self.bot_username,
            'mentioned': False,
            'reply_to_bot': False,
            'comment': True,
            'post_id': event['post_id'],
            'ghi_chu_dau': comment_note(post),
        }

    async def _on_reply(self, notification):
        event = reply_event(notification, self.bot_username, self.user_id)
        if not event or self._stop or self._seen_before(event['reply_id']):
            return
        setting = comment_mode(self.account_id)
        if setting == 'off' or not event['text']:
            return
        self.last_inbound = time.time()
        if not self._client:
            self._client = _short_client(60.0)
        http = self._client
        post = await self._post_text(http, event['post_id'])
        meta = self._conversation_meta(event, post)
        if setting == 'inbox':
            meta['log_only'] = True
            await self.answer_fn(event['text'], meta, None)
        else:
            await self._dispatch(http, event['thread_id'], event['text'], meta)

    # ---- A turn -----------------------------------------------------------------------------
    async def _handle_turn(self, http, conversation, prompt, context=None):
        tools: list[str] = []
        started = time.monotonic()

        async def progress(update):
            tool = ten_tool(update)
            if tool and tool not in tools:
                tools.append(tool)

        try:
            reply = await self.answer_fn(prompt, context, progress)
        except asyncio.CancelledError:
            return
        except Exception as error:
            print(f'[threads turn failed] {type(error).__name__}: {error}', file=sys.stderr)
            import telegram_bot

            hidden = self.giau_trang_thai
            reply = (
                telegram_bot.CAU_LOI_NGUOI_THAT if hidden else f'⚠ {type(error).__name__}: {error}'
            )
        reply, quiet = _unpack(reply)
        if quiet and not str(reply or '').strip():
            return
        if not self.giau_trang_thai:
            reply = with_trace(reply, tools, time.monotonic() - started)
        if str(reply or '').strip():
            await self._send(http, conversation, reply)

    # ---- Life cycle -------------------------------------------------------------------------
    async def _maybe_refresh(self, http) -> None:
        """Refresh the 60-day token once it is REFRESH_AFTER old, and save the new one."""
        try:
            import channel_accounts

            account = channel_accounts.get_account(self.account_id) or {}
        except Exception:
            return
        meta = account.get('meta') or {}
        if time.time() - float(meta.get('token_at') or 0) < REFRESH_AFTER:
            return
        renewed = await refresh_token(http, self.token)
        if renewed.get('ok'):
            self.token = renewed['access_token']
            saved_meta = {
                **meta,
                'token_at': time.time(),
                'token_expires': time.time() + (renewed.get('expires_in') or 0),
            }
            credentials = join_credentials(self.user_id, self.token, self.app_secret)
            update = {'token': credentials, 'meta': saved_meta}
            channel_accounts.update_account(self.account_id, update)
        else:
            print(f'[threads refresh] {renewed.get("error")}', file=sys.stderr)

    def _fail(self, reason: str) -> None:
        self.status = 'error'
        self.last_error = self.loi_danh_tinh = reason

    def _take_over(self) -> None:
        uid = self.user_id
        previous = _REGISTRY.get(uid)
        if previous is not None and previous is not self:
            print(
                f'[threads] account {uid} was served by another bot; the newest one takes over',
                file=sys.stderr,
            )
        _REGISTRY[uid] = self

    def _leave_registry(self) -> None:
        uid = self.user_id
        if _REGISTRY.get(uid) is self:
            del _REGISTRY[uid]

    async def _keep_fresh(self) -> None:
        while not self._stop:
            await asyncio.sleep(_WAKE_EVERY_S)
            async with _short_client(20.0) as http:
                await self._maybe_refresh(http)

    async def _watch(self):
        """There is no connection to hold, since Threads pushes. Check the token, then stay
        registered until stopped, refreshing the token when it is due."""
        if not self._has_login():
            self._fail(localefmt.chu('thiếu token Threads', 'missing the Threads token'))
            return
        async with _short_client(20.0) as http:
            await self._maybe_refresh(http)
            profile = await whoami(http, self.token)
        if not profile.get('ok'):
            self._fail(profile.get('error', ''))
            return
        self.bot_username = profile.get('username', '')
        self.loi_danh_tinh = ''
        self._take_over()
        self.status, self.last_error = 'polling', ''
        try:
            await self._keep_fresh()
        finally:
            self._leave_registry()

    def start(self):
        self._stop = False
        self.status = 'starting'
        idle = self._task is None or self._task.done()
        if idle:
            self._task = asyncio.create_task(self._watch())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        self._leave_registry()
        for running in list(self._current.values()):
            if running and not running.done():
                running.cancel()
        self._current.clear()
        self._cho.clear()
        task, self._task = self._task, None
        if task:
            task.cancel()
        closing, self._client = self._client, None
        if closing:
            with suppress(Exception):
                asyncio.get_event_loop().create_task(closing.aclose())
