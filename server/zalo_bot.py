"""The owner's Zalo Bot channel, over Zalo's official bot API (bot.zaloplatforms.com).

Naota talks to people through the dashboard, Telegram, the CLI and this channel. It lives next to
`naota-zalo` (docs/12-zalo.md) instead of replacing it, because the two are different animals:

  - `naota-zalo` signs in AS the owner on an unofficial API. It sees real conversations and can
    message anyone, at the price of a ban risk on that account.
  - A Zalo Bot is a separate, official identity that cannot be banned, but it only ever sees what
    people send to it directly.

The first lets Naota act for the owner, the second lets other people talk to Naota.

The API is shaped almost exactly like Telegram's (`{ok, result, description, error_code}` replies,
`bot<TOKEN>/method` URLs, getUpdates or a webhook), so `ZaloBot` keeps the `TelegramBot` contract
and shares `bot_gateway`. Where Zalo differs, behaviour differs too:

  1. Messages can be neither edited nor deleted, so there is no status message at all. The typing
     dots are the only "working" signal, and the tool trail rides on the answer itself.
  2. No inline buttons and no callbacks, hence no `callback_fn`.
  3. One message holds at most 2000 characters.
  4. getUpdates takes only `timeout`: no offset, no update_id, no way to acknowledge. Duplicates
     are filtered here by `message_id`.
  5. No getFile. A photo or voice message is reachable only through a link inside the payload,
     whose layout Zalo has not published, so `_lay_url` tries several field names and says so on
     stderr when none matches.
  6. No file event. A PDF, a sheet or a video arrives as `message.unsupported.received`, which by
     Zalo's own wording carries no content. `find_file` looks for a link on every unknown event,
     and a message without one still gets an answer.

Voice messages are transcribed like on Telegram (`server/stt.py`). main.py passes `stt_fn`; without
a Groq key the sender is told to paste one on the Models page. See zalo-bot-spec.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

import localefmt
import stt
from bot_gateway import HangLuot, parse_chat_ids, ten_tool, with_trace

ZALO_API = 'https://bot-api.zaloplatforms.com/bot{token}/{method}'

# sendMessage refuses anything past 2000 characters and then nothing reaches the asker, so a
# piece stops short of that: room for the trail line and for multi-byte characters.
MAX_TIN = 1900
TYPING_MOI_GIAY = 4.0  # how long Zalo keeps the dots is unknown; Telegram's pace is a safe bet
MAX_DEDUPE = 2000  # message ids remembered for duplicate filtering
MAX_TAI_MB = 20  # our own cap on downloads (Zalo publishes none)

# A bot name only counts as said when no letter or digit is glued to its end:
# "BotShopVN" is not a call to "BotShop".
_NAME_END = r'(?![A-Za-zÀ-ỹ0-9_])'

# Event names. `unsupported` is the one Zalo sends on purpose without the content.
SK_TEXT = 'message.text.received'
SK_ANH = 'message.image.received'
SK_STICKER = 'message.sticker.received'
SK_VOICE = 'message.voice.received'
SK_UNSUPPORTED = 'message.unsupported.received'
_HANDLED_EVENTS = frozenset({SK_TEXT, SK_ANH, SK_STICKER, SK_VOICE})

# Where a photo or a voice recording link may sit in a payload, best guess first.
_PHOTO_FIELDS = ('photo_url', 'photo', 'image_url', 'url', 'file_url')
_VOICE_FIELDS = ('voice_url', 'voice', 'audio_url', 'audio', 'file_url', 'url')
_NESTED_URL_KEYS = ('url', 'download_url', 'file_url', 'link')

# Files (anything but text, photo, sticker or voice). Up to 2026-11-12 such a message vanished:
# the owner sent the bot a PDF and heard nothing back. Since Zalo documents no file event and no
# payload for the unsupported one, every place a file could travel is searched, on every event
# outside the four handled ones. A plain `url` field is deliberately absent: on an unknown message
# it is as likely a shared web page as a file. A value may be a link, an object with one, or a
# list of either.
_FILE_CARRIERS = (
    'file_url',
    'document_url',
    'video_url',
    'attachment_url',
    'media_url',
    'download_url',
    'file',
    'document',
    'video',
    'attachment',
    'attachments',
    'media',
)
_URL_KEYS = ('url', 'file_url', 'download_url', 'href', 'link')
_FILENAME_KEYS = ('file_name', 'filename', 'name', 'title')
_FILESIZE_KEYS = ('file_size', 'size')
_PHOTO_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
_SIGNATURES = (
    (b'%PDF', '.pdf'),
    (b'\x89PNG', '.png'),
    (b'\xff\xd8\xff', '.jpg'),
    (b'GIF8', '.gif'),
)
_ZIP_OFFICE_DIRS = (('word/', '.docx'), ('xl/', '.xlsx'), ('ppt/', '.pptx'))
_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TEXTUAL_MIMES = frozenset({'application/json', 'application/xml', 'application/problem+json'})

# ---- Telling an idle long-poll from a failure -------------------------------------------------
# When nobody writes for the whole wait, Telegram answers `ok: true` with an empty list, but Zalo
# answers `ok: false` with "Request timeout". That is the normal heartbeat of a quiet bot. Reading
# it as an error once painted the bot's card red nearly all the time and, worse, sent the loop to
# a 10 second nap after every quiet round, during which new messages waited unread.
_IDLE_WORDS = ('request timeout', 'timeout', 'no update', 'no new update', 'empty')
# Codes the owner has to act on (bad token, deleted bot, too many calls). Only these turn the
# card red at once, since only they point at something the owner can fix.
_OWNER_ACTION_CODES = frozenset({401, 403, 404, 429})
# Codes an idle reply might carry. Zalo does not say whether it sends one, so both shapes pass:
# guessing a single shape wrong would silently undo the whole fix.
_IDLE_CODES = frozenset({408, 504})
# A failure of unknown cause must repeat this many rounds before the card goes red; a lone one
# is a network hiccup, not the owner's business.
_FAILS_BEFORE_RED = 3

# ---- Photo and voice downloads ------------------------------------------------------------------
# Three photos in a row once landed as 0-byte .jpg files that the model was told it could read:
# Zalo's file server answered 202, or 200 with no body, before the photo was ready, and the raw
# GET kept whatever came back. The cure is the one Zalo OA uses (`zalo_oa_bot.ZaloOABot._download`):
# ask plainly, then with the Zalo web app's headers, and treat 202 or an empty body as "not ready",
# asking again after each wait below. The waits are short because the poll loop sits behind them.
#
# Downloads go through the gateway's own client, which honours HTTPS_PROXY, so a server that only
# reaches the internet through a proxy still gets its media.
MEDIA_RETRY_WAITS = (1.0, 2.0)
MEDIA_BUDGET_SECONDS = 180.0  # whole download, retries included
_sleep = asyncio.sleep  # tests replace it so the retry waits cost nothing


def _la_het_gio_cho(reply: dict) -> bool:
    """Is this getUpdates reply Zalo saying "nothing arrived during the wait"?

    Only an answer that really came from Zalo qualifies. A dict built from our own exception is
    marked `loi_mang` and is refused: a ReadTimeout here means this machine could not get out,
    which looks alike but is a real fault. A reply with an error code qualifies only when the code
    is one of the idle codes, so the owner-action codes (401/403/404/429) never do.
    """
    if not isinstance(reply, dict) or reply.get('loi_mang'):
        return False
    code = reply.get('error_code')
    if code is not None and (code in _OWNER_ACTION_CODES or code not in _IDLE_CODES):
        return False
    said = str(reply.get('description') or '').strip().casefold()
    return any(word in said for word in _IDLE_WORDS)


def _is_http(value) -> bool:
    return isinstance(value, str) and value.startswith('http')


def _lay_url(msg: dict, fields) -> str:
    """The first http link found under `fields` of a Zalo payload, or "".

    Zalo leaves the image and voice payloads undocumented (zalo-bot-spec), so the caller passes
    every field name seen so far rather than betting on one. A field may hold the link itself or
    an object with the link inside.
    """
    payload = msg or {}
    for field in fields:
        value = payload.get(field)
        if isinstance(value, dict):
            value = next((value[k] for k in _NESTED_URL_KEYS if _is_http(value.get(k))), None)
        if _is_http(value):
            return value
    return ''


def _first_scalar(holder: dict, keys):
    """The first value under `keys` that is a non-empty string or a number (never a bool)."""
    for key in keys:
        value = holder.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        if value != '':
            return value
    return None


def find_file(message) -> dict:
    """The file a message carries, as {url, name, size} for `zalo_attachments.fetch_file`.

    {} when no link is found. Without a name in the payload the last part of the link is used,
    and "file" when even that is empty. `size` is None when absent or unreadable.
    """
    payload = message if isinstance(message, dict) else {}
    for field in _FILE_CARRIERS:
        carried = payload.get(field)
        if isinstance(carried, list):
            carried = next((item for item in carried if isinstance(item, (dict, str))), None)
        if isinstance(carried, dict):
            holder, link = carried, _first_scalar(carried, _URL_KEYS)
        else:
            holder, link = {}, carried
        if not _is_http(link):
            continue
        link_name = Path(unquote(urlparse(link).path)).name
        name = (
            _first_scalar(holder, _FILENAME_KEYS)
            or _first_scalar(payload, _FILENAME_KEYS)
            or link_name
            or 'file'
        )
        declared = _first_scalar(holder, _FILESIZE_KEYS) or _first_scalar(payload, _FILESIZE_KEYS)
        return {'url': link, 'name': str(name), 'size': _as_size(declared)}
    return {}


def _as_size(declared):
    """A declared byte count as a non-negative int, or None when it is not a number."""
    try:
        return max(0, int(declared))
    except (TypeError, ValueError, OverflowError):
        return None


def _sniff_suffix(path: Path) -> str:
    """Extension guessed from the first bytes of `path`, "" when the content is unknown."""
    with path.open('rb') as fh:
        head = fh.read(16)
    for magic, suffix in _SIGNATURES:
        if head.startswith(magic):
            return suffix
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return '.webp'
    if head[:4] != b'PK\x03\x04':
        return ''
    import zipfile

    with zipfile.ZipFile(path) as archive:
        members = archive.namelist()
    for prefix, suffix in _ZIP_OFFICE_DIRS:
        if any(member.startswith(prefix) for member in members):
            return suffix
    return '.zip'


def _name_by_content(downloaded: Path) -> Path:
    """Give an extension-less download one from its content, so the document reader and the photo
    path recognise it (links often carry no file name). Unknown content keeps its name."""
    if downloaded.suffix:
        return downloaded
    try:
        suffix = _sniff_suffix(downloaded)
        better = downloaded.with_name(downloaded.name + suffix) if suffix else None
        return downloaded.rename(better) if better else downloaded
    except Exception:  # noqa: BLE001 - an oddly named file is still worth mentioning to the turn
        return downloaded


def _bare_mime(value) -> str:
    """A Content-Type header without its parameters, lower case."""
    return str(value or '').split(';')[0].strip().lower()


async def _media_tries(client, url: str, seen: dict) -> tuple[bytes | None, str]:
    """Fetch `url` until a non-empty 2xx answer other than 202 arrives: (bytes, "") or
    (None, reason). `seen` keeps the last answer's status, type and size for the failure log."""
    import zalo_oa_bot

    failure = ''
    for pause in (0.0, *MEDIA_RETRY_WAITS):
        if pause:
            await _sleep(pause)
        still_preparing = False
        for extra_headers in (None, zalo_oa_bot.BROWSER_HEADERS):
            try:
                resp = await client.get(
                    url,
                    headers=extra_headers,
                    timeout=httpx.Timeout(MEDIA_BUDGET_SECONDS),
                    follow_redirects=True,
                )
            except Exception as exc:  # noqa: BLE001 - the reason must not quote the signed link
                failure = f'network error ({type(exc).__name__})'
                continue
            body = resp.content or b''
            code = resp.status_code
            seen.update(
                status=code, bytes=len(body), type=_bare_mime(resp.headers.get('content-type'))[:80]
            )
            success = 200 <= code < 300
            if code == 202 or (success and not body):
                still_preparing = True
            elif success:
                return body, ''
            else:
                failure = f"Zalo's file server answered HTTP {code}"
        if not still_preparing:
            return None, failure or 'no answer'
    return (
        None,
        "Zalo's file server answered HTTP 202 or an empty file on every try (the file was not ready)",
    )


async def fetch_media(client, url: str, kind: str) -> tuple[bytes | None, str, str]:
    """Download one photo or voice link: (bytes, content type, "") or (None, "", reason).

    The body is never empty. `client` is the gateway's proxy-aware client. The link is signed, so
    a failure log names only host, status, type and size, and the reason never contains the link
    (an httpx error text would).
    """
    seen = {'status': None, 'type': '', 'bytes': 0}
    try:
        # wait_for rather than asyncio.timeout: install.sh still allows Python 3.10, which lacks
        # asyncio.timeout and whose asyncio.TimeoutError is not the builtin one.
        body, failure = await asyncio.wait_for(
            _media_tries(client, url, seen), MEDIA_BUDGET_SECONDS
        )
    except (asyncio.TimeoutError, TimeoutError):
        body, failure = None, f'no file within {MEDIA_BUDGET_SECONDS:g} seconds'
    if body is not None:
        return body, seen['type'], ''
    host = urlparse(url).hostname or '?'
    shown_type = seen['type'] or '?'
    print(
        f'[zalo {kind}] download failed: {failure} (host={host}, status={seen["status"]}, '
        f'type={shown_type}, bytes={seen["bytes"]})',
        file=sys.stderr,
    )
    return None, '', failure


def not_a_recording(body: bytes, content_type: str) -> bool:
    """True when what should be a voice recording is an error page or an API message instead.

    Anything `stt` recognises as audio passes whatever its label. Unknown binary passes too:
    speech-to-text understands more formats than the sniffer does.
    """
    if stt._sniff_audio(body):
        return False
    if body[:64].lstrip()[:1] in (b'<', b'{', b'['):
        return True
    mime = _bare_mime(content_type)
    return mime.startswith('text/') or mime in _TEXTUAL_MIMES


def _write_fresh(directory: Path, stem: str, ext: str, content: bytes) -> Path:
    """Store `data` as a new `<stem><ext>` in `folder`, adding `_1`, `_2`... on a name clash.

    The bytes land in a `.part` file that is renamed once complete, so a file is whole or absent,
    and empty data is refused. Blocking: call it off the event loop.
    """
    if not content:
        raise ValueError('empty file')
    directory.mkdir(exist_ok=True, parents=True)
    target = directory / f'{stem}{ext}'
    clash = 0
    while target.exists():
        clash += 1
        target = directory / f'{stem}_{clash}{ext}'
    staging = target.with_name(f'{target.name}.part')
    try:
        staging.write_bytes(content)
        staging.replace(target)
    finally:
        staging.unlink(missing_ok=True)
    return target


def _too_big(data: bytes) -> bool:
    return len(data) > MAX_TAI_MB * 1024 * 1024


def _chat_type(raw, chat_id: str = '', sender_id: str = '') -> str:
    """Map Zalo's PRIVATE/GROUP onto the private/group the rest of Naota uses
    (`chatbot_runtime._ly_do_im`), once, at the door.

    No type at all is not trusted as private (review of #653): a private Zalo Bot chat has the
    sender's id as its chat id, so a different chat id means a group. Otherwise a group listed as
    a per-chat exception could match a group message that came without its type.
    """
    kind = str(raw or '').strip().lower()
    if kind:
        return 'group' if kind.startswith('group') else 'private'
    differs = bool(chat_id) and bool(sender_id) and str(chat_id) != str(sender_id)
    return 'group' if differs else 'private'


def _raw_events(result) -> list:
    """Items of a getUpdates `result`, whatever its shape.

    Only the webhook shape (one event per `result`) is documented. getUpdates may also come back
    as a list, or as an object holding a list, so all of them are accepted: a wrong guess would
    leave a green, polling bot that never answers anyone.
    """
    if isinstance(result, list):
        return result
    if not isinstance(result, dict):
        return []
    if result.get('message') or result.get('event_name'):
        return [result]
    for key in ('updates', 'messages', 'events', 'data'):
        if isinstance(result.get(key), list):
            return result[key]
    return []


def _pieces(text: str) -> list:
    """`text` split into chunks Zalo accepts."""
    return [text[start : start + MAX_TIN] for start in range(0, len(text), MAX_TIN)] or [text]


class ZaloBot(HangLuot):
    """Same contract as `TelegramBot`, so `chatbot_runtime` never needs to know which channel it
    holds. There is no `callback_fn` to speak of: Zalo has no buttons."""

    def __init__(
        self,
        token,
        chat_id,
        answer_fn,
        command_fn=None,
        download_dir=None,
        commands=None,
        precheck_fn=None,
        event_fn=None,
        giau_trang_thai=False,
        stt_fn=None,
        cfg_fn=None,
        download_ok_fn=None,
    ):
        self.token = token
        self.chat_ids = parse_chat_ids(chat_id)
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn
        self.callback_fn = None  # nothing to click on Zalo
        self.giau_trang_thai = bool(giau_trang_thai)
        self.download_dir = download_dir
        # chat id -> may we download its photos, voice and files? The owner's bot (main.py) hands
        # in its allow-list so a stranger awaiting approval cannot make the server fetch, transcribe
        # or parse anything. None means a customer bot, where every sender may.
        self.download_ok_fn = download_ok_fn
        # The live chatbot config, read per message so a rename on the Chatbot page applies at
        # once. None on the owner's bot, which only knows its handle.
        self.cfg_fn = cfg_fn
        # async (bytes, file name) -> dict like `stt.groq_nghe`. None until a key is wired; a
        # voice message then gets the "paste a Groq key on the Models page" answer.
        self.stt_fn = stt_fn
        # Zalo has no setMyCommands. The list is accepted so callers share one shape, but no menu
        # ever shows up in the app: people type commands by hand.
        self.commands = list(commands or [])

        self._task = None
        self._stop = False
        self._current = {}
        self._cho = {}
        self.status = 'off'  # off | starting | polling | error | stopped
        self.last_error = ''
        self._gay_lien_tiep = 0  # getUpdates rounds failed in a row for an unclear reason

        # Who this bot is, from getMe.
        self.bot_id = ''
        self.bot_username = ''  # Zalo's `account_name`, under Telegram's field name
        self.account_type = ''
        # A BASIC bot cannot join groups. The Chatbot page has a whole group section, and turning
        # it on for a bot that can never be in a group would be an empty promise.
        self.vao_duoc_nhom = False
        self.doc_moi_tin_nhom = False  # meaningless on Zalo, kept for the contract
        self.loi_danh_tinh = ''
        self._lan_hoi_danh_tinh = 0.0

        # getUpdates cannot be acknowledged, so handled message ids are remembered here.
        self._da_xu_ly = set()
        self._seen_order = deque()

        # One-time stderr warnings about payloads we could not read.
        self._da_bao_khuon_la = False  # an update list we could not unpack
        self._da_bao_khuon_thoai = False  # a voice message without a recording link
        self._warned_no_file_link = False  # a non-text message without a file link

    # ---- HTTP ------------------------------------------------------------------------------------
    def _endpoint(self, method):
        return ZALO_API.format(token=self.token, method=method)

    async def _api(self, client, method, **payload):
        """Call one method and always get a dict back, network failures included.

        A dict made from an exception carries `loi_mang: True`. Zalo's own "Request timeout" is
        the ordinary end of a long-poll, while our machine failing to connect also reads like a
        timeout yet is a real fault; this flag is how the two are told apart.
        """
        try:
            resp = await client.post(self._endpoint(method), json=payload or {})
        except Exception as exc:
            return {'ok': False, 'description': f'{type(exc).__name__}: {exc}', 'loi_mang': True}
        try:
            return resp.json() or {}
        except Exception:
            code = resp.status_code
            return {'ok': False, 'description': f'HTTP {code}', 'error_code': code}

    async def _post_piece(self, client, chat, piece, give_up_offline=False) -> dict:
        """Send one chunk as Zalo markdown, falling back to plain text; return the last reply.

        The fallback matters: Zalo markdown has colour tags like {red}...{/red}, so one stray
        brace in an answer is enough for the whole message to be refused.
        """
        answer = {}
        for markdown in (True, False):
            payload = {'chat_id': chat, 'text': piece}
            if markdown:
                payload['parse_mode'] = 'markdown'
            answer = await self._api(client, 'sendMessage', **payload)
            if answer.get('ok') or (give_up_offline and answer.get('loi_mang')):
                break
        return answer

    async def _send(self, client, chat, text, reply_markup=None):
        """Send an answer in as many messages as the 2000-character cap needs.

        `reply_markup` is ignored (no buttons on Zalo); it is accepted so `bot_gateway._dispatch`
        can call every channel the same way.
        """
        if self.giau_trang_thai and not str(text or '').strip():
            return
        for piece in _pieces(text or '(không có nội dung)'):
            answer = await self._post_piece(client, chat, piece)
            if not answer.get('ok'):
                reason = str(answer.get('description'))[:200]
                print(f'[zalo send] chữ trơn vẫn lỗi: {reason}', file=sys.stderr)

    async def _typing(self, client, chat):
        await self._api(client, 'sendChatAction', chat_id=chat, action='typing')

    async def _keep_typing(self, client, chat):
        """Refresh the typing dots for the whole turn: on Zalo they are the only sign that Naota
        is working, since there is no editable status message."""
        while True:
            await self._typing(client, chat)
            await asyncio.sleep(TYPING_MOI_GIAY)

    # ---- Identity --------------------------------------------------------------------------------
    async def _hoi_danh_tinh(self, client, attempts=3):
        self._lan_hoi_danh_tinh = time.monotonic()
        reason = ''
        for attempt in range(max(1, attempts)):
            answer = await self._api(client, 'getMe')
            me = answer.get('result') or {}
            if me.get('id'):
                self.bot_id = str(me.get('id') or '')
                self.bot_username = str(me.get('account_name') or '')
                self.account_type = str(me.get('account_type') or '')
                self.vao_duoc_nhom = bool(me.get('can_join_groups'))
                self.loi_danh_tinh = ''
                return True
            reason = str(answer.get('description') or 'getMe lỗi')
            if attempt + 1 < attempts:
                await asyncio.sleep(2**attempt)
        self.loi_danh_tinh = localefmt.chu(
            f'Không hỏi được danh tính bot từ Zalo ({reason}). Bot vẫn trả lời tin nhắn RIÊNG, '
            'nhưng trong nhóm nó không nhận ra được ai đang gọi tên mình nên sẽ im. '
            'Tắt rồi bật lại bot để thử lại.',
            f"Could not get the bot's identity from Zalo ({reason}). The bot still answers PRIVATE "
            'messages, but in groups it cannot tell who is calling it, so it stays silent. '
            'Turn the bot off and on again to retry.',
        )
        print(f'[zalo getMe] {reason}', file=sys.stderr)
        return False

    # ---- Reading incoming updates ----------------------------------------------------------------
    def _boc_su_kien(self, reply):
        """A getUpdates reply as [(event_name, message)].

        When items exist but none could be read, the reply is printed once to stderr, so the first
        real run tells us what to fix instead of failing silently forever.
        """
        items = _raw_events(reply.get('result'))
        events = []
        for item in (entry for entry in items if isinstance(entry, dict)):
            message = item.get('message')
            if not isinstance(message, dict):
                # A flat item may be the message itself.
                message = item if item.get('message_id') else None
            if message:
                events.append((str(item.get('event_name') or SK_TEXT), message))
        if items and not events:
            self._warn_once(
                '_da_bao_khuon_la',
                '[zalo getUpdates] khuôn phản hồi lạ, không bóc được tin nào: ' + str(reply)[:400],
            )
        return events

    def _warn_once(self, flag: str, line: str) -> None:
        """Print `line` to stderr the first time only; `flag` names the attribute remembering it."""
        if getattr(self, flag):
            return
        setattr(self, flag, True)
        print(line, file=sys.stderr)

    def _da_thay(self, message_id) -> bool:
        """True when this message id was handled already; otherwise remember it and say False."""
        key = str(message_id or '')
        if key == '':
            return False  # nothing to filter on: answering twice beats never answering
        if key in self._da_xu_ly:
            return True
        self._da_xu_ly.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > MAX_DEDUPE:
            self._da_xu_ly.discard(self._seen_order.popleft())
        return False

    def _build_meta(self, message):
        chat = message.get('chat') or {}
        sender = message.get('from') or {}
        own_chat_id = chat.get('id', '') or ''
        shown_name = sender.get('display_name') or ''
        return {
            'platform': 'zalo',
            'chat_id': str(own_chat_id or sender.get('id', '')),
            'chat_type': _chat_type(
                chat.get('chat_type') or chat.get('type'),
                str(own_chat_id),
                str(sender.get('id') or ''),
            ),
            'chat_title': chat.get('name') or chat.get('title') or '',
            'user_name': shown_name,
            'username': shown_name,
            'user_id': str(sender.get('id') or ''),
            'message_id': message.get('message_id'),
            'bot_username': self.bot_username,
            'mentioned': self._co_nhac_ten(message),
            'reply_to_bot': False,  # Zalo does not say what a message replies to
        }

    def _co_nhac_ten(self, message):
        """Was this bot called by name? Zalo sends no `entities`, so it is a text match.

        Telegram has one-word "@username" handles with clear edges. Zalo only has display names,
        which contain spaces, so "Bot Shop" sits inside "Bot Shop VN cho hỏi" even when another
        bot is meant. The match leans generous: a name glued to more letters does not count, but
        a name followed by a space does. A false hit costs one extra reply people ignore; a miss
        is a bot that stays silent when called by its right name, which nobody would ever notice.
        Known limit: two bots sharing a name prefix in one group both answer. No one has hit it,
        since basic Zalo bots cannot join groups.

        #885: getMe only gives the handle (`account_name`, e.g. "bot.VDKyGxQvc"), yet people tag
        the display name ("@Bot Lila ABC Piano"), which no Zalo API returns. So "@" followed by a
        name the owner gave the bot in Naota counts too. Those names need the "@": a bare "Nori"
        in a group is often a person, and the reply policy treats bare names by its own rules.
        """
        said = ' '.join(str(message.get('text') or message.get('caption') or '').split())
        return any(
            re.search(pattern + _NAME_END, said, re.I) for pattern in self._mention_patterns()
        )

    def _mention_patterns(self):
        handle = str(self.bot_username or '').strip()
        if handle:
            yield re.escape(handle)
        for name in self._tag_names():
            yield '@ ?' + re.escape(name)

    def _tag_names(self):
        """Names a group tag may use for this bot: its Naota name, that name with the "Bot " prefix
        Zalo forces on bot names, and the owner's call names. Spaces collapsed."""
        try:
            reader = self.cfg_fn
            config = (reader() if reader else None) or {}
        except Exception:  # noqa: BLE001 - without the config we only lose the extra names
            config = {}
        policy = config.get('reply_policy')
        aliases = policy.get('aliases') if isinstance(policy, dict) else None
        names = []
        for raw in [config.get('name'), *(aliases or [])]:
            name = ' '.join(str(raw or '').split())
            if not name:
                continue
            names.append(name)
            if not name.lower().startswith('bot '):
                names.append(f'Bot {name}')
        return names

    # ---- What people send besides text -----------------------------------------------------------
    async def _hear_voice(self, client, msg, caption):
        """Turn a Zalo voice message into the line the turn runs on, as if it had been typed.

        Unlike Telegram, the recording can only be reached through a link in the payload (there is
        no getFile, nor any download method), and Zalo has not documented that payload. So several
        field names are tried, and when all miss, the payload is printed once to stderr so the
        first real run reveals the right field.
        """
        transcriber = self.stt_fn
        if not transcriber:
            return stt.loi_thanh_dong('thieu_key')
        link = _lay_url(msg, _VOICE_FIELDS)
        if link == '':
            self._warn_once(
                '_da_bao_khuon_thoai',
                '[zalo voice] không tìm ra đường dẫn file thoại trong payload: ' + str(msg)[:400],
            )
            return stt.loi_thanh_dong(
                'loi', 'Zalo không kèm đường dẫn file ghi âm nên Naota không tải về nghe được'
            )
        # Speech-to-text must never get an empty body or an error page: it would fail or hear
        # nothing, and the note would blame listening for a download that brought no recording.
        recording, ctype, why = await fetch_media(client, link, 'voice')
        if recording is None:
            return (
                f'[The user sent a voice message on Zalo, but Naota could NOT download the '
                f'recording ({why}). Naota has not heard it: do not guess what it says; ask them '
                'to send it again or type it.]'
            )
        if not_a_recording(recording, ctype):
            print(
                f"[zalo voice] downloaded body is not a recording (type={ctype or '?'}, "
                f'{len(recording)} bytes), dropped',
                file=sys.stderr,
            )
            return (
                "[The user sent a voice message on Zalo, but Zalo's file server returned an error "
                'page instead of the recording. Naota has not heard it: do not guess what it '
                'says; ask them to send it again or type it.]'
            )
        if _too_big(recording):
            megabytes = len(recording) // (1024 * 1024)
            return stt.loi_thanh_dong(
                'qua_lon', f'({megabytes}MB, trần tải về của Naota là {MAX_TAI_MB}MB)'
            )
        file_name = f'zalo_{msg.get("message_id") or int(time.time())}.ogg'
        try:
            heard = await transcriber(recording, file_name) or {}
        except Exception as exc:
            heard = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        if not heard.get('ok'):
            return heard.get('noi_voi_naota') or stt.loi_thanh_dong('loi')
        block = stt.khoi_thoai(heard.get('text'), 'Zalo')
        # A caption that is a command is put first by `_caption_command_text`; adding it here
        # as well would put the command in the turn twice.
        if caption and not caption.startswith('/'):
            return f'{block}\n{caption}'
        return block

    def _inbox_for(self, msg) -> Path:
        """Folder for this chat's incoming files: the inbox of the brain its session runs on."""
        chat = str((msg.get('chat') or {}).get('id', ''))
        folder = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        return Path(folder) if folder else Path('zalo-inbox')

    async def _take_file(self, ev, msg, captioned):
        """Lines for the engine about a message that is no text, photo, sticker or voice.

        With a link, the file is downloaded (public https only, size-capped, see
        `zalo_attachments`) and a PDF, Word or Excel file becomes text every brain can read.
        Without one, the turn still runs on a note saying the content never reached the bot, so
        the model asks for a photo or typed text instead of the old silence.
        """
        found = find_file(msg)
        if not found:
            self._warn_once(
                '_warned_no_file_link',
                f'[zalo file] no file link in the payload of {ev}: ' + str(msg)[:400],
            )
            return captioned(
                '[Người dùng vừa gửi qua Zalo một file hoặc một loại tin mà Zalo Bot KHÔNG chuyển '
                'nội dung cho bot. Naota không nhận được nó và không biết bên trong có gì. Hãy nói '
                'thật điều đó trong một câu ngắn, rồi nhờ họ dán nội dung thành chữ hoặc gửi ảnh '
                'chụp. Không đoán nội dung.]'
            )
        import zalo_attachments

        stored_path, why = await zalo_attachments.fetch_file(found, self._inbox_for(msg))
        if not stored_path:
            return captioned(
                f"[Người dùng gửi file '{found['name']}' qua Zalo nhưng Naota không tải về được: "
                f'{why}. Hãy nói thật điều đó, không đoán nội dung.]'
            )
        stored_path = _name_by_content(stored_path)
        if stored_path.suffix.lower() in _PHOTO_EXTS:
            return captioned(f'[Người dùng gửi một ảnh qua Zalo, đã tải về: {stored_path}]')
        return captioned(await asyncio.to_thread(zalo_attachments.turn_text, stored_path))

    async def _take_photo(self, client, message, captioned):
        """Download a photo into the inbox and point the turn at it.

        Nothing is saved or announced unless it really is an image: an empty body, an error page
        or a 202 used to become a 0-byte .jpg the model was told to look at.
        """
        link = _lay_url(message, _PHOTO_FIELDS)
        if link == '':
            return captioned(
                '[Người dùng gửi một ảnh qua Zalo nhưng Naota không lấy được đường dẫn ảnh.]'
            )
        image, ctype, why = await fetch_media(client, link, 'photo')
        if image is None:
            return captioned(
                f'[The user sent a photo on Zalo, but Naota could NOT download it ({why}). Naota '
                'has not seen this photo: do not claim to have seen it; say the download failed '
                'and ask them to send it again.]'
            )
        if _too_big(image):
            return captioned(
                f'[Người dùng gửi một ảnh lớn hơn {MAX_TAI_MB}MB, Naota không tải về.]'
            )
        import image_vision

        if not image_vision.sniff_image_type(image[:16]):
            print(
                f"[zalo photo] downloaded body is not JPEG/PNG/GIF/WebP (type={ctype or '?'}, "
                f'{len(image)} bytes), dropped',
                file=sys.stderr,
            )
            return captioned(
                "[The user sent a photo on Zalo, but what Zalo's file server returned is NOT a "
                'readable image (an error page or an unsupported format). Naota has not seen this '
                'photo: do not claim to have seen it; ask them to send it again or send a '
                'screenshot.]'
            )
        import zalo_oa_bot

        # The extension follows the bytes: a PNG behind a ".jpg" link is stored as .png, so the
        # vision path reads it correctly.
        stem = _UNSAFE_NAME_CHARS.sub('_', f'zalo_{message.get("message_id") or int(time.time())}')
        ext = zalo_oa_bot.file_extension(image, ctype, link, image=True)
        inbox = self._inbox_for(message)
        try:
            stored = await asyncio.to_thread(_write_fresh, inbox, stem, ext, image)
        except OSError as exc:
            return captioned(
                f'[The user sent a photo on Zalo, but Naota could not save it '
                f'({type(exc).__name__}). Naota has not seen this photo: do not claim to have '
                'seen it.]'
            )
        return captioned(f'[Người dùng gửi một ảnh qua Zalo, đã tải về: {stored}]')

    async def _ingest_attachment(self, client, event, msg):
        """What a non-text message becomes for the engine: a downloaded photo or file, a heard
        voice message, or a note explaining why there is nothing to read. None for plain text."""
        if event == SK_TEXT:
            return None
        caption = str(msg.get('caption') or msg.get('text') or '').strip()

        def captioned(line):
            return f'{line}\n{caption}' if caption else line

        chat = str((msg.get('chat') or {}).get('id', ''))
        if self.download_ok_fn and not self.download_ok_fn(chat):
            # Not allowed yet, so nothing is fetched. The line only keeps the turn going so the
            # precheck can answer (the owner's bot replies with the pairing code).
            return captioned(
                '[Người dùng gửi một tin đính kèm qua Zalo. Naota chưa tải về vì chat này chưa '
                'được cho phép.]'
            )
        if event == SK_STICKER:
            return captioned('[Người dùng gửi một sticker Zalo. Không có nội dung chữ để đọc.]')
        if event == SK_VOICE:
            # Heard and run as a request, never stored as an .ogg "downloaded to path": people
            # record a voice message to give an order, not to hand Naota a file.
            return await self._hear_voice(client, msg, caption)
        if event == SK_ANH:
            return await self._take_photo(client, msg, captioned)
        return await self._take_file(event, msg, captioned)

    # ---- Sending outside a turn ------------------------------------------------------------------
    async def send_text(self, chat, text):
        """Send ONE text and report how it went: (ok, error). Same reason as
        `TelegramBot.send_text`."""
        message = str(text or '').strip()
        if message == '':
            return False, 'tin rỗng'
        async with httpx.AsyncClient(timeout=30.0) as client:
            for piece in _pieces(message):
                answer = await self._post_piece(client, chat, piece, give_up_offline=True)
                if not answer.get('ok'):
                    return False, str(answer.get('description') or 'Zalo từ chối')
        return True, ''

    async def send_file(self, path, caption='', chat=None):
        """Send a file to Zalo: (ok, error).

        Zalo Bot only has sendPhoto, documented as taking a "path to the image" without saying
        whether an upload works or a public URL is required. So a multipart upload is tried and a
        failure is reported as it is. There is no sendDocument, so PDFs, sheets and documents
        cannot go out at all, and that is said plainly rather than swallowing the file.
        """
        target = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not target:
            return False, 'Chưa cấu hình chat_id'
        file_path = Path(str(path))
        try:
            if not file_path.is_file():
                return False, f'File không tồn tại: {path}'
            content = file_path.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'
        if file_path.suffix.lower() not in _PHOTO_EXTS:
            return False, (
                'Zalo Bot chưa có API gửi tài liệu (chỉ có sendPhoto), nên không gửi '
                f'được {file_path.name} qua Zalo'
            )
        form = {'chat_id': target, **({'caption': str(caption)[:2000]} if caption else {})}
        async with httpx.AsyncClient(timeout=300.0) as http:
            try:
                resp = await http.post(
                    self._endpoint('sendPhoto'),
                    data=form,
                    files={'photo': (file_path.name, content)},
                )
                try:
                    answer = resp.json() or {}
                except Exception:
                    answer = {}
                if answer.get('ok'):
                    return True, ''
                reason = str(answer.get('description') or f'sendPhoto HTTP {resp.status_code}')
                return False, reason + ' (Zalo có thể chỉ nhận ảnh qua URL công khai)'
            except Exception as exc:
                return False, f'{type(exc).__name__}: {exc}'

    # ---- One turn --------------------------------------------------------------------------------
    async def _handle_turn(self, client, chat, text, meta=None):
        # No editable status message exists on Zalo, so the typing dots carry the "working"
        # signal and the tool trail travels inside the answer: one message, nothing to clean up.
        await self._typing(client, chat)
        dots = asyncio.create_task(self._keep_typing(client, chat))
        started = time.monotonic()
        used_tools = []

        async def progress(line):
            tool = ten_tool(line)
            if tool and tool not in used_tools:
                used_tools.append(tool)

        try:
            try:
                answer = await self.answer_fn(text, meta, progress)
            except asyncio.CancelledError:
                return  # /stop announces itself; do not answer twice
            except Exception as exc:
                answer = self._failure_reply(exc)
            await self._deliver_reply(client, chat, answer, used_tools, started)
        finally:
            dots.cancel()

    def _failure_reply(self, exc):
        print(f'[zalo lượt hỏng] {type(exc).__name__}: {exc}', file=sys.stderr)
        if self.giau_trang_thai:
            # A customer-facing bot sends nothing about a technical fault.
            from telegram_bot import _im_khi_hong

            return _im_khi_hong()
        return f'⚠ Lỗi: {type(exc).__name__}: {exc}'

    async def _deliver_reply(self, client, chat, reply, tools, started):
        files, silent = [], False
        if isinstance(reply, dict):
            files = reply.get('files') or []
            silent = bool(reply.get('im_lang'))
            reply = reply.get('text') or ''
        if silent and not files and not str(reply or '').strip():
            return
        # Only the owner's bot shows the trail and file errors; a bot talking to customers never
        # reveals tools.
        owner_view = not self.giau_trang_thai
        if owner_view:
            reply = with_trace(reply, tools, time.monotonic() - started)
        if not files or str(reply or '').strip():
            await self._send(client, chat, reply)
        for item in files:
            if isinstance(item, dict):
                file_path, file_caption = item.get('path'), item.get('caption', '')
            else:
                file_path, file_caption = item, ''
            ok, err = await self.send_file(file_path, file_caption, chat=chat)
            if ok:
                continue
            print(f'[zalo gửi file] {file_path}: {err}', file=sys.stderr)
            if owner_view:
                shown = Path(str(file_path)).name
                await self._send(client, chat, f'⚠ Không gửi được file {shown}: {err}')

    # ---- Polling ---------------------------------------------------------------------------------
    async def _loop(self):
        async with httpx.AsyncClient(timeout=60.0) as client:
            # A webhook, if set, starves long-polling. Removing a missing one is harmless.
            await self._api(client, 'deleteWebhook')
            await self._hoi_danh_tinh(client)
            await self._skip_backlog(client)
            allowed = ','.join(self.chat_ids) or 'mọi người'
            print(f'[zalo] bot started (chat_id={allowed})', file=sys.stderr)
            self.status = 'polling'
            while not self._stop:
                try:
                    await self._poll_round(client)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f'[zalo loop] {type(exc).__name__}: {exc}', file=sys.stderr)
                    await asyncio.sleep(5)
            print('[zalo] bot stopped', file=sys.stderr)

    async def _skip_backlog(self, client):
        """Mark what queued up while the bot was off as seen, so switching it on does not answer
        yesterday's questions as if they had just been asked."""
        try:
            backlog = await self._api(client, 'getUpdates', timeout=1)
            for _event, message in self._boc_su_kien(backlog):
                self._da_thay(message.get('message_id'))
        except Exception:
            pass

    def _identity_age(self) -> float:
        """Seconds since getMe was last asked."""
        return time.monotonic() - self._lan_hoi_danh_tinh

    def _mark_healthy(self):
        self.status = 'polling'
        self.last_error = ''
        self._gay_lien_tiep = 0

    async def _poll_round(self, client):
        began = time.monotonic()
        answer = await self._api(client, 'getUpdates', timeout=25)
        if not answer.get('ok'):
            if _la_het_gio_cho(answer):
                await self._quiet_round(time.monotonic() - began)
            else:
                await self._failed_round(answer)
            return
        self._mark_healthy()
        if not self.bot_id and self._identity_age() > 60:
            await self._hoi_danh_tinh(client, attempts=1)
        for event, message in self._boc_su_kien(answer):
            await self._take_message(client, event, message)

    async def _quiet_round(self, waited):
        """Nobody wrote during the wait. The server answered and the token works, so the card goes
        clean, clearing any older error too. Poll again at once if Zalo really held the request;
        if it answered almost instantly (ignoring `timeout`), slow down a little instead of hitting
        the API several times a second until a real 429 arrives."""
        self._mark_healthy()
        if waited < 5:
            await asyncio.sleep(2)

    async def _failed_round(self, answer):
        code = answer.get('error_code')
        reason = str(
            answer.get('description') or localefmt.chu('getUpdates lỗi', 'getUpdates failed')
        )
        if code in _OWNER_ACTION_CODES:
            # Something the owner must fix: show it now. A 429 is a rate limit, not a fault, so
            # it gets a much longer pause (Zalo publishes no limits; this is where we learn them).
            self._gay_lien_tiep = 0
            self.status = 'error'
            self.last_error = reason
            await asyncio.sleep(60 if code == 429 else 10)
            return
        # Unclear cause. Only a streak turns the card red; a red card for every hiccup would be
        # as worthless as the old red card for every quiet round.
        self._gay_lien_tiep += 1
        streak = self._gay_lien_tiep
        if streak >= _FAILS_BEFORE_RED:
            self.status = 'error'
            self.last_error = localefmt.chu(
                f'{reason} (gãy {streak} vòng liên tiếp)',
                f'{reason} (failed {streak} rounds in a row)',
            )
        else:
            print(f'[zalo] getUpdates gãy vòng {streak}: {reason[:160]}', file=sys.stderr)
        await asyncio.sleep(min(10, 2 * streak))

    async def _take_message(self, client, event, message):
        if (message.get('from') or {}).get('is_bot'):
            return  # our own message coming back
        if self._da_thay(message.get('message_id')):
            return
        meta = self._build_meta(message)
        chat = meta['chat_id']
        if chat == '':
            return
        if meta['chat_type'] != 'private':
            await self._bao_su_kien(meta)
        allowed = not self.chat_ids or chat in self.chat_ids
        if not allowed:
            await self._send(client, chat, 'Bạn không có quyền dùng bot Naota này.')
            return
        body = str(message.get('text') or '').strip()
        # A file event may carry its caption as `text`; the file must not get lost behind it.
        if not body or (event not in _HANDLED_EVENTS and find_file(message)):
            from telegram_bot import _caption_command_text

            ingested = await self._ingest_attachment(client, event, message) or ''
            body = _caption_command_text(ingested, message.get('caption') or body)
        if body:
            await self._dispatch(client, chat, body, meta)

    async def _bao_su_kien(self, meta):
        """Report a group to the Chatbot page's approval queue. Zalo sends no "bot was added to a
        group" service message, so a message from the group is the only way to learn it exists."""
        notify = self.event_fn
        if not notify:
            return
        group = {
            'chat_id': meta.get('chat_id', ''),
            'chat_title': meta.get('chat_title', ''),
            'chat_type': meta.get('chat_type', ''),
            'chat_id_moi': '',
        }
        try:
            await notify('thay_nhom', group)
        except Exception as exc:
            print(f'[zalo sự kiện nhóm] {type(exc).__name__}: {exc}', file=sys.stderr)

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        running = [turn for turn in self._current.values() if turn and not turn.done()]
        for turn in running:
            turn.cancel()
        for registry in (self._current, self._cho):
            registry.clear()
        poller, self._task = self._task, None
        if poller:
            poller.cancel()
