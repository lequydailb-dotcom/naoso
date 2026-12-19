"""NAOSO's Telegram channel: a long-polling Bot API client with an optional chat_id whitelist.

What the class does, in the order a message travels:

- Polls `getUpdates`, drops chats outside the whitelist (one id or several; empty means anyone),
  and hands every accepted message to the shared turn queue in `bot_gateway.HangLuot`. A turn runs
  as its own task, so `/stop` still gets through while an answer is being written.
- Commands go to `command_fn(cmd, arg, chat, meta)`; `chat` is whoever typed, so /reset, /stop and
  /retry only touch that person's session.
- `answer_fn(text, meta, progress)` receives the channel meta (chat, sender, chat type, topic) and
  may return `{"text": ..., "files": [...]}`; the files follow the answer as attachments.
- Outgoing text is tried as MarkdownV2 first and resent as plain text when Telegram cannot parse it.
- Incoming files and photos are saved to `download_dir` and their path goes into the turn text.
  Voice notes are transcribed through `stt_fn(bytes, name)` and run as if typed; without it the
  turn explains that a Groq key is needed on the Models page.
- `precheck_fn(text, meta)` can veto a message before any turn starts (dedicated bots use it to stay
  silent in groups they were not allowed into). `event_fn(kind, info)` hears group service
  messages: joined, removed, upgraded to a supergroup with a new id.

Telegram details handled here (see the 2026-11-20 parity audit with Slack, WhatsApp, Messenger):
forum topics keep the answer in the topic it was asked in; group answers quote their question;
an album is gathered for `ALBUM_WAIT` seconds into one turn; location, venue, contact, sticker and
poll arrive as text; customer videos up to 20MB are saved and passed as `meta["video_path"]`;
HTTP 429 waits for `retry_after`; long answers split at paragraph breaks; .mp4 goes out as a
playable video; NAOSO's own voice notes go out as real voice messages (Ogg Opus via sendVoice).
"""

import asyncio
import contextlib
import re
import sys
import time
from pathlib import Path

import httpx

import bot_split
import inbound_media
import stt
import localefmt
import voice_note
from bot_gateway import HangLuot, dong_vet, ten_tool, trace_wanted


def parse_chat_ids(raw) -> list[str]:
    """Turn the whitelist setting into a clean list of id strings.

    Accepts a list/tuple or one string separated by commas, semicolons or whitespace. Blank items
    and repeats are dropped, first occurrence wins. Group ids are negative numbers, so the values
    stay strings and the minus sign is left alone. An empty result means nobody is filtered out.
    """
    if isinstance(raw, (list, tuple)):
        pieces = raw
    elif raw is None:
        pieces = ()
    else:
        pieces = re.split(r'[,;\s]+', str(raw))
    seen = []
    for piece in pieces:
        cleaned = str(piece).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


TG_API = 'https://api.telegram.org/bot{token}/{method}'
TG_FILE_URL = 'https://api.telegram.org/file/bot{token}/{path}'
TG_TEXT_MAX = 4096  # hard ceiling of one Telegram text message

# The "/" menu Telegram shows. Command names allow only a-z, 0-9 and "_" (skills with "-" are typed).
BOT_COMMANDS: list[dict[str, str]] = [
    {'command': 'help', 'description': 'Trợ giúp'},
    {'command': 'status', 'description': 'Engine, model, vault, trạng thái'},
    {'command': 'skills', 'description': 'Liệt kê skill có sẵn'},
    {'command': 'notes', 'description': 'Lưu tin nhắn (kèm ảnh) vào Sources của brain'},
    {'command': 'agents', 'description': 'Liệt kê agent + việc đang chạy'},
    # /agent picks the partner that answers this chat; "@<agent name> ..." does it for one message.
    {'command': 'agent', 'description': 'Chọn cộng sự trả lời chat này (/agent off: về NAOSO)'},
    {'command': 'workflows', 'description': 'Liệt kê workflow'},
    {'command': 'model', 'description': 'Xem hoặc đổi model'},
    {'command': 'brain', 'description': 'Xem hoặc đổi brain (vault) của phiên này'},
    {'command': 'retry', 'description': 'Gửi lại câu hỏi gần nhất'},
    {'command': 'usage', 'description': 'Token và chi phí đã dùng'},
    {'command': 'tasks', 'description': 'Việc nền đang chạy hoặc xếp hàng'},
    {'command': 'memory', 'description': 'Mục lục bộ nhớ dài hạn của brain'},
    {'command': 'plan', 'description': 'Chỉ lập kế hoạch, chưa làm gì ra ngoài'},
    {'command': 'stop', 'description': 'Dừng câu đang trả lời'},
    {'command': 'reset', 'description': 'Bắt đầu hội thoại mới'},
    {'command': 'cli', 'description': 'Engine Claude Code (MCP NAOSO + lệnh máy)'},
    {'command': 'or', 'description': 'Engine OpenRouter (MCP NAOSO, không lệnh máy)'},
]

MB = 1024 * 1024
IMG_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
VIDEO_EXTS = {'.mp4', '.mov', '.m4v'}
# Audio is sent with sendAudio so the chat shows a player rather than a file; NAOSO's own voice
# notes try sendVoice first (see `_send_voice`).
AUDIO_EXTS = {'.mp3', '.m4a'}
MAX_DOC_MB = 50  # sendDocument ceiling for bots
MAX_PHOTO_MB = 10  # sendPhoto ceiling
MAX_VIDEO_MB = 50  # sendVideo ceiling
MAX_DOWNLOAD_MB = 20  # a bot may only download files up to this size
# One message's worth of characters, leaving headroom for MarkdownV2 escaping.
MAX_CHUNK = bot_split.CHANNELS['telegram'].max_len
ALBUM_WAIT = 1.5  # seconds of quiet before the parts of an album are answered together
RETRIES_ON_429 = 2  # how often one call sits out Telegram's flood limit before giving up
LONGEST_429_WAIT_S = 30  # cap on a single `retry_after`, so one call never stalls for minutes

# Human mode (giau_trang_thai=True). A dedicated bot once posted "busy with the previous question,
# send /stop" in the middle of a group conversation: that both outed it as a machine and taught
# strangers an admin command. In this mode no status text is ever sent; Telegram's own "typing..."
# dots stand in for it, and messages that arrive while busy are queued, never refused.
# Telegram hides the dots after about five seconds, so they are refreshed a little sooner.
TYPING_REFRESH_S = 4.0
# The turn queue, /stop rules, the precheck gate and the tool trail live in `bot_gateway` because
# they are NAOSO behaviour shared with Zalo, not Telegram specifics.

# Old apology for a broken turn in human mode. No channel sends it any more (a technical failure is
# the owner's business and the customer receives nothing, see chatbot_runtime.CAU_LUOT_HONG), but
# other modules still import the name.
CAU_LOI_NGUOI_THAT = (
    'Dạ em xin lỗi, chỗ này em đang trục trặc nên chưa trả lời ngay được ạ. '
    'Anh chị nhắn lại giúp em một chút nữa nhé.'
)


def _im_khi_hong() -> dict[str, object]:
    """The reply of a broken turn in human mode: flagged silent, so the channel sends nothing."""
    return {'text': '', 'files': [], 'im_lang': True}


# First line of a transcribed voice block. Defined in `stt` because every channel uses it, and
# `_caption_command_text` (Zalo borrows it) must recognise the block whichever channel made it.
MARK_THOAI = stt.MARK_THOAI


def _caption_command_text(ingested: str | None, caption: str | None) -> str:
    """Build the turn text for a message that is only an attachment (photo, file, voice).

    A caption that is a command (e.g. "/notes ...") has to come first, or the dispatcher never sees
    it as a command; that broke the main use of /notes, saving a snapped photo to Sources. The
    attachment marker is then placed under it. The marker of a file is always its first line (the
    caption was appended after it), so only that line is kept. A voice block is different: it spans
    several lines and the transcript is the point, so it follows the command whole. Any other
    caption leaves the ingested text unchanged.
    """
    command = (caption or '').strip()
    body = ingested or ''
    if not (command.startswith('/') and body):
        return body
    if body.startswith(MARK_THOAI):
        tail = body
    else:
        tail = body.split('\n', 1)[0]
    return f'{command}\n{tail}'


# ---- Plain markdown to Telegram MarkdownV2 ----
_MDV2_SPECIALS = re.compile(r'([_*\[\]()~`>#+\-=|{}.!\\])')


def _escape_v2(raw: str) -> str:
    return _MDV2_SPECIALS.sub(r'\\\1', raw)


def _escape_code(raw: str) -> str:
    """Inside code entities MarkdownV2 only wants backslash and backtick escaped."""
    return raw.replace('\\', '\\\\').replace('`', '\\`')


class _Vault:
    """Parks finished MarkdownV2 fragments behind NUL-delimited tokens so the final escaping pass
    cannot touch them. Tokens are restored in the order they were made."""

    def __init__(self):
        self.parked = []

    def park(self, fragment):
        token = f'\x00{len(self.parked)}\x00'
        self.parked.append(fragment)
        return token

    def restore(self, text):
        for number, fragment in enumerate(self.parked):
            text = text.replace(f'\x00{number}\x00', fragment)
        return text


def md_to_mdv2(text: str | None) -> str:
    """Convert common markdown to MarkdownV2: code and links are kept, headings and **bold** turn
    into bold, and every other special character is escaped."""
    vault = _Vault()
    work = text or ''

    def fenced(match):
        lang = match.group(1) or ''
        return vault.park(f'```{lang}\n{_escape_code(match.group(2) or "")}```')

    def inline(match):
        return vault.park(f'`{_escape_code(match.group(1))}`')

    def link(match):
        # In a URL only ")" and "\" need escaping. One level of nested parentheses is allowed,
        # for addresses like .../Python_(language).
        target = match.group(2).replace('\\', '\\\\').replace(')', '\\)')
        return vault.park(f'[{_escape_v2(match.group(1))}]({target})')

    def bold(match):
        return vault.park(f'*{_escape_v2(match.group(1))}*')

    work = re.sub(r'```([^\n`]*)\n?([\s\S]*?)```', fenced, work)
    work = re.sub(r'`([^`\n]+)`', inline, work)
    work = re.sub(r'\[([^\]\n]+)\]\((https?://(?:[^()\s]|\([^()\s]*\))+)\)', link, work)
    work = re.sub(r'^#{1,6}\s+(.+?)\s*$', bold, work, flags=re.M)
    work = re.sub(r'\*\*([^*\n]+)\*\*', bold, work)
    return vault.restore(_escape_v2(work))


def _cut_point(text: str, size: int) -> int:
    """Where to cut a too-long text: the last paragraph break, else line break, else space, as
    long as it is past half the size; otherwise a hard cut at `size`."""
    floor = size // 2
    for separator in ('\n\n', '\n', ' '):
        position = text.rfind(separator, 0, size)
        if position >= floor:
            return position
    return size


def _chunks(text: str, size: int = MAX_CHUNK) -> list[str]:
    """Split text into message-sized pieces without cutting words or markup in half (a cut inside
    `**bold**` made that piece fail MarkdownV2 and go out as plain text)."""
    rest = str(text or '')
    if len(rest) <= size:
        return [rest]
    pieces = []
    while len(rest) > size:
        cut = _cut_point(rest, size)
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        pieces.append(rest)
    return pieces


def other_text(msg: dict) -> str | None:
    """Describe a message that carries neither text nor a file, or return None.

    These used to be dropped without a word, so a customer sharing a delivery address or a phone
    number got no answer at all.
    """
    for describe in (_describe_place, _describe_contact, _describe_sticker, _describe_poll):
        line = describe(msg)
        if line:
            return line
    return None


def _describe_place(msg: dict) -> str | None:
    """A shared venue (with its name and address) or a bare location pin."""
    venue = msg.get('venue') or {}
    spot = (venue.get('location') if venue else None) or msg.get('location') or {}
    if not venue and not spot:
        return None
    coords = f'{spot.get("latitude")}, {spot.get("longitude")}'
    if not venue:
        return f'[location: {coords}]'
    labels = (str(venue.get('title') or ''), str(venue.get('address') or ''))
    place = ' - '.join(label for label in labels if label)
    return f'[location: {coords} {place}]'.replace(' ]', ']')


def _describe_contact(msg: dict) -> str | None:
    card = msg.get('contact') or {}
    if not card:
        return None
    names = (card.get('first_name'), card.get('last_name'))
    who = ' '.join(part for part in names if part)
    phone = card.get('phone_number') or ''
    return localefmt.chu(
        f'[Người dùng gửi danh bạ: {who}: {phone}]',
        f'[The user shared a contact: {who}: {phone}]',
    )


def _describe_sticker(msg: dict) -> str | None:
    sticker = msg.get('sticker') or {}
    if not sticker:
        return None
    emoji = sticker.get('emoji') or ''
    return localefmt.chu(
        f'[Người dùng gửi một sticker {emoji}]'.replace(' ]', ']'),
        f'[The user sent a sticker {emoji}]'.replace(' ]', ']'),
    )


def _describe_poll(msg: dict) -> str | None:
    vote = msg.get('poll') or {}
    if not vote:
        return None
    question = vote.get('question') or ''
    choices = '; '.join(str(choice.get('text') or '') for choice in (vote.get('options') or []))
    return localefmt.chu(
        f'[Người dùng tạo bình chọn: {question} ({choices})]',
        f'[The user posted a poll: {question} ({choices})]',
    )


def _retry_after(response) -> int:
    """Seconds Telegram asks a 429 to wait (`parameters.retry_after`), clamped to 1..30."""
    try:
        hint = (response.json() or {}).get('parameters') or {}
        delay = int(hint.get('retry_after') or 1)
    except Exception:
        delay = 1
    return min(max(delay, 1), LONGEST_429_WAIT_S)


def _upload_size_problem(size: int) -> str:
    """Why a file of `size` bytes cannot be sent at all, or '' when it can."""
    if size <= 0:
        return 'File rỗng'
    if size > MAX_DOC_MB * MB:
        return f'File {size // MB}MB vượt trần {MAX_DOC_MB}MB của Telegram bot'
    return ''


def _place(payload: dict, thread_id=None, reply_to=None) -> dict:
    """Put the forum topic and the quoted message (both optional) on a send payload."""
    quoted = {'message_id': reply_to, 'allow_sending_without_reply': True}
    payload.update({'message_thread_id': thread_id} if thread_id else {})
    payload.update({'reply_parameters': quoted} if reply_to else {})
    return payload


def _json_ok(response) -> bool:
    """True when a Bot API response parses and says ok; a body that is not JSON counts as failed."""
    try:
        return bool(response.json().get('ok'))
    except Exception:
        return False


def _unpack_reply(reply):
    """Split what answer_fn returned into (text, files, buttons, silent on purpose).

    A plain value is the text itself. A dict may carry files, tap buttons for the last message,
    and `im_lang`: silence on purpose (the bot may not speak in this group). That is not the same
    as an empty answer from a broken turn; treating them alike both leaks "(không có nội dung)" to
    outsiders and hides real failures.
    """
    if not isinstance(reply, dict):
        return reply, [], None, False
    text = reply.get('text') or ''
    return text, reply.get('files') or [], reply.get('reply_markup'), bool(reply.get('im_lang'))


class TelegramBot(HangLuot):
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
    ):
        self.token = token
        # Human mode hides every NAOSO status line so the chat reads like a person typing. The
        # owner's bot keeps it off (the owner wants "calling a tool..." and /stop); a dedicated
        # bot talking to customers turns it on.
        self.giau_trang_thai = bool(giau_trang_thai)
        # One id or several ("id1,id2" or a list): several people can share one bot.
        self.chat_ids = parse_chat_ids(chat_id)
        # Commands pushed to the "/" menu. A dedicated bot passes its own list: with the owner's
        # menu hard-wired, a customer bot once advertised "/brain" and friends to its customers.
        self.commands = BOT_COMMANDS if commands is None else list(commands)
        # async (text, meta, progress) -> str | {"text", "files", ...}; progress(txt) reports a step
        self.answer_fn = answer_fn
        self.command_fn = command_fn  # async (cmd, arg, chat, meta) -> dict | None
        self.callback_fn = callback_fn  # async (data, chat) -> dict | None, for inline buttons
        # Gate checked before a turn is spent: sync (text, meta) -> None | dict. Only None lets the
        # turn run; ANY dict ends it, `{}` included (silent refusal). Do not test truthiness: `{}`
        # is falsy, which is exactly the bug that once lived here. A "reply" key is sent as a
        # normal message. The gate sits here rather than in answer_fn because a turn posts its
        # "thinking..." status before calling answer_fn; refusing later still flashed a message at
        # strangers and ended with "(không có nội dung)". Silence has to be decided up front.
        self.precheck_fn = precheck_fn
        self.event_fn = event_fn  # async (kind, info) for group service messages, see _bao_su_kien
        # Where uploads go: a path, or callable(chat) -> path.
        self.download_dir = download_dir
        # Voice transcription, async (bytes, file name) -> dict like `stt.groq_nghe`. Passed in
        # rather than read from settings: this module knows nothing about NAOSO's config. None
        # means voice notes get the "add a Groq key" answer.
        self.stt_fn = stt_fn
        self._task = None
        # One running turn per chat: different chats run side by side, one chat stays sequential.
        self._current = {}  # chat id -> asyncio.Task
        # Messages that came in while their chat was busy, merged into the next turn. Human mode
        # queues them here; owner mode first offers them to the running turn
        # (bot_gateway._steer) and whatever it never read lands here too.
        self._cho = {}  # chat id -> {"texts": [str], "meta": dict}
        self._stop = False
        self.offset = 0
        self.status = 'off'  # off | starting | polling | conflict | error | stopped
        self.last_error = ''
        # The bot's own identity from getMe; needed to tell whether a group message names it or
        # replies to it (see _build_meta).
        self.bot_id = 0
        self.bot_username = ''
        # Telegram privacy mode as getMe reports it (`can_read_all_group_messages`). True means
        # privacy was switched off in BotFather and every group message arrives; False (the
        # default) means only mentions, replies to the bot and commands. Exposed because privacy
        # silently defeats "answer every group message": Telegram filters before NAOSO sees it.
        self.doc_moi_tin_nhom = False
        # Why getMe failed, if it did. Without a username the bot cannot recognise its name and is
        # deaf in every group while private chats work fine. Kept apart from `last_error`, which
        # the poll loop clears after every good poll.
        self.loi_danh_tinh = ''
        self._identity_checked_at = 0.0
        # Why the "/" menu could not be set, if it could not (see _day_menu_lenh).
        self.loi_menu_lenh = ''
        self._topic = {}  # chat -> forum topic of its latest message, the default for sends
        self._albums = {}  # media_group_id -> {"msgs": [...], "task": Task}

    def _url(self, method):
        return TG_API.format(token=self.token, method=method)

    def _topic_of(self, chat) -> int | None:
        """Forum topic of the chat's latest message. Uses getattr because some callers create the
        bot without running __init__."""
        topics = getattr(self, '_topic', None) or {}
        return topics.get(str(chat))

    async def _post(self, client, method, **request):
        """POST to a Bot API method and sit out HTTP 429 (`parameters.retry_after`) up to
        RETRIES_ON_429 times. Without this a 429 on the MarkdownV2 attempt fell through to the plain
        attempt, got the same 429, and the piece was lost."""
        response = await client.post(self._url(method), **request)
        for _ in range(RETRIES_ON_429):
            if response.status_code != 429:
                break
            await asyncio.sleep(_retry_after(response))
            response = await client.post(self._url(method), **request)
        return response

    async def _day_menu_lenh(self, client):
        """Publish the "/" command menu, checking the answer, for every scope.

        Two silent failures this guards against:
        1. Telegram refuses with HTTP 200 and `{"ok": false, ...}`, not a network error, so a bare
           post inside try/except never noticed. The bot kept working and typing "/" simply showed
           nothing, without a single log line.
        2. Telegram shows the menu of the narrowest scope that has one. A stale list set earlier
           for `all_private_chats` (by BotFather or another app sharing the token) hides the
           default list for good, so the narrow scopes are overwritten too.
        A failure is kept in `loi_menu_lenh` (not `last_error`, which polling clears) so the
        Chatbot page and the Telegram status can say it.
        """
        problems = []
        for scope in ('default', 'all_private_chats', 'all_group_chats'):
            problem = await self._push_menu(client, scope)
            if problem:
                problems.append(problem)
        summary = '; '.join(problems)
        self.loi_menu_lenh = summary and localefmt.chu(
            f'Không đặt được menu lệnh / trên Telegram ({summary}). '
            'Bot vẫn hiểu lệnh khi gõ tay, chỉ là danh sách không tự sổ ra.',
            f'Could not set the / command menu on Telegram ({summary}). '
            'The bot still understands typed commands, the list just does not pop up.',
        )
        if summary:
            print(f'[telegram command menu] {summary}', file=sys.stderr)

    async def _push_menu(self, client, scope):
        """Publish the menu for one scope: '' when Telegram took it, else '<scope>: <why>'."""
        body = {'commands': self.commands}
        if scope != 'default':
            body['scope'] = {'type': scope}
        try:
            response = await client.post(self._url('setMyCommands'), json=body)
            answer = response.json() or {}
            if answer.get('ok'):
                return ''
            reason = answer.get('description') or f'HTTP {response.status_code}'
        except Exception as exc:
            return f'{scope}: {type(exc).__name__}: {exc}'
        return f'{scope}: {reason}'

    async def _send(self, client, chat, text, reply_markup=None, thread_id=None, reply_to=None):
        # "(không có nội dung)" is a debugging line; in human mode saying nothing is better.
        if self.giau_trang_thai and not str(text or '').strip():
            return
        text = text or '(không có nội dung)'
        topic = thread_id or self._topic_of(chat)
        # A dedicated bot's answer may be split by the Agent into short messages (bot_split): one
        # Telegram message per part with a short pause in between. The owner's bot never splits.
        human = self.giau_trang_thai
        parts = bot_split.outgoing(text, bot_split.splits('telegram')) if human else [text]
        pieces = []
        for part_no, part in enumerate(parts):
            for piece in _chunks(part) or [part]:
                pieces.append((part_no, piece))
        last = len(pieces) - 1
        for index, (part_no, piece) in enumerate(pieces):
            if index and part_no != pieces[index - 1][0]:
                await asyncio.sleep(bot_split.PART_PAUSE_S)
            # Only the first piece quotes the question; the rest simply follow it.
            payload = _place(
                {'chat_id': chat, 'text': piece}, topic, reply_to if index == 0 else None
            )
            if reply_markup is not None and index == last:
                payload['reply_markup'] = reply_markup  # buttons ride on the last message only
            await self._deliver_piece(client, payload, piece)

    async def _deliver_piece(self, client, payload, piece):
        """Send one piece as MarkdownV2, and again as plain text if Telegram rejects the markup.
        A network error ends it: the plain attempt would fail the same way."""
        for formatted in (True, False):
            attempt = dict(payload)
            if formatted:
                attempt['text'] = md_to_mdv2(piece)
                attempt['parse_mode'] = 'MarkdownV2'
            try:
                response = await self._post(client, 'sendMessage', json=attempt)
                try:
                    delivered = bool(response.json().get('ok'))
                except Exception:
                    delivered = response.status_code == 200
                if delivered:
                    return
                if not formatted:
                    print(
                        f'[telegram send] plain text refused too: {response.text[:200]}',
                        file=sys.stderr,
                    )
            except Exception as exc:
                print(f'[telegram send] {exc}', file=sys.stderr)
                return

    async def send_text(self, chat, text):
        """Send one text message and report the outcome as (ok, error).

        `_send` swallows errors because nobody is there to tell during a turn. The conversation
        inbox is different: the owner is watching the compose box, and a false "sent" is worse
        than an error. Works without the poller by opening its own client.
        """
        message = str(text or '').strip()
        if message == '':
            return False, 'tin rỗng'
        async with httpx.AsyncClient(timeout=30.0) as client:
            for piece in _chunks(message):
                problem = await self._send_checked(client, chat, piece)
                if problem:
                    return False, problem
        return True, ''

    async def _send_checked(self, client, chat, piece) -> str:
        """Send one piece (MarkdownV2 first, then plain): '' once Telegram accepts it, else why."""
        reason = ''
        for formatted in (True, False):
            body = {'chat_id': chat, 'text': piece}
            if formatted:
                body.update(text=md_to_mdv2(piece), parse_mode='MarkdownV2')
            try:
                response = await self._post(client, 'sendMessage', json=body)
                answer = response.json() if response.content else {}
            except Exception as exc:
                return f'{type(exc).__name__}: {exc}'
            if answer.get('ok'):
                return ''
            reason = str(answer.get('description') or f'HTTP {response.status_code}')
        return reason or 'Telegram từ chối'

    async def send_file(self, path, caption='', chat=None, thread_id=None):
        """Send one file, by default to the first whitelisted id (the owner). Returns (ok, error).

        Small images go as photos, videos as playable videos, NAOSO voice notes as voice messages,
        other audio with sendAudio. Everything else, and anything Telegram refused in those forms,
        goes as a document.
        """
        target = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not target:
            return False, 'Chưa cấu hình chat_id'
        try:
            file = Path(str(path))
            if not file.is_file():
                return False, f'File không tồn tại: {path}'
            size = file.stat().st_size
            refusal = _upload_size_problem(size)
            if refusal:
                return False, refusal
            content = file.read_bytes()
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}'

        form = {'chat_id': target}
        topic = thread_id or self._topic_of(target)
        if topic:
            form['message_thread_id'] = str(topic)
        note = (caption or '')[:1000]
        if note:
            form['caption'] = note
        suffix = file.suffix.lower()

        def as_field(field):
            return {field: (file.name, content)}

        async with httpx.AsyncClient(timeout=300.0) as client:
            try:
                if suffix in IMG_EXTS and size <= MAX_PHOTO_MB * MB:
                    # An odd size or format gets refused; it then goes as a document below.
                    response = await client.post(
                        self._url('sendPhoto'), data=form, files=as_field('photo')
                    )
                    if _json_ok(response):
                        return True, ''
                elif suffix in VIDEO_EXTS and size <= MAX_VIDEO_MB * MB:
                    # Plays inside the chat instead of arriving as a download.
                    response = await self._post(
                        client, 'sendVideo', data=form, files=as_field('video')
                    )
                    if _json_ok(response):
                        return True, ''
                elif suffix in AUDIO_EXTS:
                    if voice_note.is_voice_note(file) and await self._send_voice(
                        client, form, file
                    ):
                        return True, ''
                    response = await client.post(
                        self._url('sendAudio'), data=form, files=as_field('audio')
                    )
                    if _json_ok(response):
                        return True, ''
                response = await client.post(
                    self._url('sendDocument'), data=form, files=as_field('document')
                )
                try:
                    answer = response.json()
                except Exception:
                    answer = {}
                if answer.get('ok'):
                    return True, ''
                fallback = f'sendDocument HTTP {response.status_code}'
                return False, str(answer.get('description') or fallback)
            except Exception as exc:
                return False, f'{type(exc).__name__}: {exc}'


    async def _send_voice(self, client, data, path) -> bool:
        """Send a NAOSO voice note as a Telegram voice message. True when Telegram took it.

        Telegram draws the waveform and the playback speed button only for Ogg Opus sent through sendVoice; an mp3
        arrives as a music track. False (the caller then sends the mp3 with sendAudio, as before) when ffmpeg cannot
        make the Opus file, or Telegram refuses it, for example a Premium user who turned voice messages off."""
        try:
            opus = await voice_note.as_opus(path)
        except Exception as e:  # noqa: BLE001 - never lose the note over the Opus copy
            print(f"[telegram] voice message not made, sending the mp3: {type(e).__name__}: {e}", file=sys.stderr)
            return False
        if not opus:
            return False
        form = dict(data)
        seconds = voice_note.opus_seconds(opus)
        if seconds:
            form["duration"] = str(seconds)
        try:
            r = await self._post(client, "sendVoice", data=form,
                                 files={"voice": (Path(path).with_suffix(".ogg").name, opus, "audio/ogg")})
            if r.json().get("ok"):
                return True
            print(f"[telegram] voice message refused, sending the mp3: {r.json().get('description')}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - the mp3 still goes out
            print(f"[telegram] voice message failed, sending the mp3: {type(e).__name__}: {e}", file=sys.stderr)
        return False

    async def _typing(self, client, chat, thread_id=None):
        body = _place({'chat_id': chat, 'action': 'typing'}, thread_id)
        with contextlib.suppress(Exception):
            await client.post(self._url('sendChatAction'), json=body)

    async def _keep_typing(self, client, chat, topic=None):
        """Keep the "typing..." dots lit for the whole turn (human mode).

        This replaces the "NAOSO is working..." message: the person waiting sees the other side is
        busy, in the way a person would show it. Telegram drops the dots after a few seconds, hence
        the loop.
        """
        while True:
            await self._typing(client, chat, topic)
            await asyncio.sleep(TYPING_REFRESH_S)

    # ---- Status message: sent silently, edited as the turn moves, left behind as the trail ----
    async def _send_status(self, client, chat, text, thread_id=None, reply_to=None):
        """Post a plain status message and return its message_id for later edits.

        `disable_notification` matters: each question used to ring the phone twice, once for a
        meaningless "NAOSO is working..." and once for the answer. The status is something to
        glance at, not something to be called over for, and edits never ring, so a turn now rings
        exactly once, when the real answer arrives.
        """
        body = _place(
            {'chat_id': chat, 'text': text, 'disable_notification': True}, thread_id, reply_to
        )
        try:
            response = await self._post(client, 'sendMessage', json=body)
            answer = response.json()
            if answer.get('ok'):
                return answer['result']['message_id']
        except Exception as exc:
            print(f'[telegram status send] {exc}', file=sys.stderr)
        return None

    async def _update_status(self, client, chat, message_id, text):
        if not message_id:
            return
        try:
            body = {'chat_id': chat, 'message_id': message_id, 'text': text}
            await client.post(self._url('editMessageText'), json=body)
        except Exception as exc:
            print(f'[telegram status edit] {exc}', file=sys.stderr)

    def _dong_vet(self, tools, seconds):
        """Final wording of the status message. The rule is `bot_gateway.dong_vet`, shared with
        Zalo; this method stays as the hook tests and callers use."""
        return dong_vet(tools, seconds)

    # ---- Channel meta: where the message came from (private or group, who sent it) ----
    def _build_meta(self, message):
        chat_info = message.get('chat') or {}
        sender = message.get('from') or {}
        full_name = ' '.join(
            part for part in (sender.get('first_name', ''), sender.get('last_name', '')) if part
        ).strip()
        meta = {
            'platform': 'telegram',
            'chat_id': str(chat_info.get('id', '')),
            'chat_type': chat_info.get('type', ''),
            'chat_title': chat_info.get('title', ''),
            'user_name': full_name,
            'username': sender.get('username', ''),
            # The SENDER's id (differs from chat_id in groups); the inbox keys customers on it.
            'user_id': str(sender.get('id') or ''),
            'message_id': message.get('message_id'),
            'bot_username': self.bot_username,
            'mentioned': self._co_nhac_ten(message),
            'reply_to_bot': self._replies_to_me(message),
            # The forum topic, so the answer goes back into it. Only for a real topic message: a
            # plain supergroup also puts message_thread_id on replies, and sending with it fails.
            'thread_id': message.get('message_thread_id')
            if message.get('is_topic_message')
            else None,
        }
        if message.get('_video_path'):
            meta['video_path'] = message['_video_path']
        # The text being replied to: staff answering the bot's question name its request code
        # there (staff_requests.pick).
        quoted = self._reply_to_text(message)
        if quoted:
            meta['reply_to_text'] = quoted
        return meta

    @staticmethod
    def _reply_to_text(message) -> str:
        """Text (or caption) of the message this one replies to, capped at 1000 characters."""
        replied = message.get('reply_to_message') or {}
        return str(replied.get('text') or replied.get('caption') or '')[:1000]

    def _co_nhac_ten(self, message):
        """Does this message name this very bot?

        Dedicated bots in groups only speak when called, so this must be right: while nothing set
        the flag, the rule read None and the bot was mute in every group, with no log.

        Telegram has two ways to name someone and both count: `mention` ("@name" typed; the entity
        only gives offset/length, so the text is sliced and compared) and `text_mention` (picked
        from the member list, no "@" in the text; the identity is `entity.user.id`).
        """
        if not self.bot_username and not self.bot_id:
            return False
        handle = '@' + str(self.bot_username or '').lower()
        for text_key, entity_key in (('text', 'entities'), ('caption', 'caption_entities')):
            body = message.get(text_key) or ''
            for entity in message.get(entity_key) or []:
                kind = entity.get('type')
                if kind == 'mention' and self.bot_username:
                    start = entity.get('offset') or 0
                    end = start + (entity.get('length') or 0)
                    if body[start:end].lower() == handle:
                        return True
                elif kind == 'text_mention' and self.bot_id:
                    if (entity.get('user') or {}).get('id') == self.bot_id:
                        return True
        if not self.bot_username:
            return False
        # No entity matched, so search the raw text too: entities are extra information, not a
        # promise. Forwards, messages rebuilt by other bots and some clients arrive without any,
        # and dropping this fallback brings back the silent "named but mute" bug. The lookahead
        # stops "@shopbot" from claiming every call meant for "@shopbotvn".
        pattern = re.compile(re.escape(handle) + r'(?![A-Za-z0-9_])', re.I)
        return any(pattern.search(str(message.get(key) or '')) for key in ('text', 'caption'))

    def _anh_cua_tin_duoc_tra_loi(self, message):
        """If this message replies to a photo (or an image sent as a file) AND calls the bot, return
        a stand-in message carrying just that image for `_ingest_attachment` to download.

        Telegram includes the whole replied-to message in `reply_to_message`, even when the
        original never reached the bot (privacy mode on), which makes this the surest way for the
        bot to see an image in a group. No call to the bot in a group means None: other people's
        pictures are not downloaded for nothing.
        """
        replied = message.get('reply_to_message') or {}
        document = replied.get('document') or {}
        image_file = str(document.get('mime_type') or '').startswith('image/')
        if not replied.get('photo') and not image_file:
            return None
        private = str((message.get('chat') or {}).get('type') or '') == 'private'
        called = private or self._co_nhac_ten(message) or self._replies_to_me(message)
        if not called:
            return None
        return {
            'photo': replied.get('photo') or [],
            'document': document if image_file else None,
            'chat': message.get('chat') or {},
            'message_id': replied.get('message_id'),
        }

    def _replies_to_me(self, msg):
        """Is this a reply to one of THIS bot's messages? Compared by id, not by `is_bot`: a group
        can hold several bots, and treating a reply to another bot as a call would butt in."""
        replied = msg.get('reply_to_message') or {}
        if not self.bot_id:
            return False
        return (replied.get('from') or {}).get('id') == self.bot_id

    async def _hoi_danh_tinh(self, client, attempts=3):
        """Ask getMe for the bot's own id and @username; without them the bot is deaf in groups.

        When this fails the bot still polls and answers private chats perfectly, it just never
        recognises its name in a group. From outside that looks exactly like Telegram privacy mode,
        and neither leaves a trace. One network hiccup at startup is enough to cause it, so the call
        is retried and a final failure is kept for the Chatbot page instead of a stderr line only.
        """
        self._identity_checked_at = time.monotonic()
        reason = ''
        for round_no in range(max(1, attempts)):
            try:
                response = await client.get(self._url('getMe'))
                answer = response.json() or {}
                me = answer.get('result') or {}
                if me.get('id'):
                    self.bot_id = me['id']
                    self.bot_username = me.get('username') or ''
                    self.doc_moi_tin_nhom = bool(me.get('can_read_all_group_messages'))
                    self.loi_danh_tinh = ''
                    return True
                reason = str(answer.get('description') or f'getMe HTTP {response.status_code}')
            except Exception as exc:
                reason = f'{type(exc).__name__}: {exc}'
            if round_no < attempts - 1:
                await asyncio.sleep(2**round_no)
        self.loi_danh_tinh = localefmt.chu(
            f'Không hỏi được danh tính bot từ Telegram ({reason}). Bot vẫn trả lời tin nhắn RIÊNG, '
            'nhưng trong nhóm nó không nhận ra được ai đang gọi tên mình nên sẽ im. '
            'Tắt rồi bật lại bot để thử lại.',
            f"Could not get the bot's identity from Telegram ({reason}). The bot still answers "
            'PRIVATE messages, but in groups it cannot tell who is calling it, so it stays '
            'silent. Turn the bot off and on again to retry.',
        )
        print(f'[telegram getMe] {reason}', file=sys.stderr)
        return False

    def _group_event_kind(self, msg):
        """Classify a group service message, or '' when it is not one worth reporting."""
        mine = self.bot_id
        if mine and any(
            (member or {}).get('id') == mine for member in msg.get('new_chat_members') or []
        ):
            return 'vao_nhom'
        if mine and (msg.get('left_chat_member') or {}).get('id') == mine:
            return 'roi_nhom'
        if msg.get('migrate_to_chat_id'):
            return 'nhom_nang_cap'
        if str((msg.get('chat') or {}).get('type') or 'private') != 'private':
            return 'thay_nhom'
        return ''

    async def _bao_su_kien(self, message):
        """Report group service messages, which NAOSO hears whatever Telegram's privacy mode says.

        Each kind is a case where silence means breakage:
          - vao_nhom: someone just added the bot to a group, the only moment the group id is known
            without making the owner type /id and copy it to the dashboard by hand.
          - roi_nhom: the bot was removed; otherwise the Chatbot page keeps listing a dead group.
          - nhom_nang_cap: a group became a supergroup and Telegram gave it a new id (prefix -100),
            so the saved list points at an id that no longer exists and the bot goes quiet there.
          - thay_nhom: any message from a group. With privacy on, commands always arrive while
            mentions may not, so this is the dependable way to learn about a group; without it,
            typing /id in a group still left the dashboard empty.
        """
        notify = self.event_fn
        if not notify:
            return
        kind = self._group_event_kind(message)
        if not kind:
            return
        chat_info = message.get('chat') or {}
        info = {
            'chat_id': str(chat_info.get('id', '')),
            'chat_title': chat_info.get('title', ''),
            'chat_type': chat_info.get('type', ''),
            'chat_id_moi': str(message.get('migrate_to_chat_id') or ''),
        }
        try:
            await notify(kind, info)
        except Exception as exc:
            print(f'[telegram group event] {type(exc).__name__}: {exc}', file=sys.stderr)

    # ---- Downloads ----
    async def _fetch(self, client, file_id):
        """getFile then the bytes. None when Telegram gave no path; network errors propagate."""
        response = await client.get(self._url('getFile'), params={'file_id': file_id})
        remote = ((response.json() or {}).get('result') or {}).get('file_path')
        if not remote:
            return None
        download = await client.get(
            TG_FILE_URL.format(token=self.token, path=remote), timeout=httpx.Timeout(180.0)
        )
        download.raise_for_status()
        return download.content

    async def _tai_ve_ram(self, client, file_id):
        """Download into memory only, returning (bytes, error). Used for voice notes and videos."""
        try:
            data = await self._fetch(client, file_id)
        except Exception as exc:
            # The message can contain the file URL, which contains the bot token: log it safely
            # and hand back only the exception type.
            inbound_media.log_failure('telegram', 'file', exc)
            return b'', type(exc).__name__
        if data is None:
            return b'', 'Telegram không trả đường dẫn file'
        return data, ''

    def _inbox_for(self, msg):
        """Folder for this sender's uploads (download_dir may depend on the chat, which routes the
        file into the brain of that chat's session). Created if missing."""
        chat = str((msg.get('chat') or {}).get('id', ''))
        configured = self.download_dir(chat) if callable(self.download_dir) else self.download_dir
        folder = Path(configured) if configured else Path('telegram-inbox')
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    # ---- Voice note: transcribe (Whisper via Groq), then treat as typed text ----
    async def _hear_voice(self, client, media, caption):
        """Text for the turn from a voice note. `stt_fn` comes from main.py.

        Every failure (no stt_fn, no key, download or transcription broken) returns an instruction
        for NAOSO rather than a canned reply, so the engine words it for whoever is listening,
        owner or customer. Swallowing a voice note silently is the one outcome not allowed.
        """
        transcriber = self.stt_fn
        if not transcriber:
            return stt.loi_thanh_dong('thieu_key')
        size = media.get('file_size') or 0
        if size and size > MAX_DOWNLOAD_MB * MB:
            detail = f'({size // MB}MB, trần tải về của Telegram bot là {MAX_DOWNLOAD_MB}MB)'
            return stt.loi_thanh_dong('qua_lon', detail)
        name = media.get('file_name') or f'voice_{int(time.time())}.ogg'
        audio, problem = await self._tai_ve_ram(client, media.get('file_id'))
        if problem:
            return stt.loi_thanh_dong('loi', f'không tải được tin thoại về ({problem})')
        try:
            result = await transcriber(audio, name) or {}
        except Exception as exc:
            result = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(exc).__name__}: {exc}'),
            }
        if not result.get('ok'):
            return result.get('noi_voi_naota') or stt.loi_thanh_dong('loi')
        block = stt.khoi_thoai(result.get('text'), 'Telegram')
        # A command caption is moved to the front by `_caption_command_text`; adding it here too
        # would put the command in the turn twice.
        if caption and not caption.startswith('/'):
            return f'{block}\n{caption}'
        return block

    # ---- Uploads: save the file and describe it (with its path) for the engine ----
    async def _ingest_attachment(self, client, message):
        caption = (message.get('caption') or '').strip()

        def with_caption(line):
            return f'{line}\n{caption}' if caption else line

        voice = message.get('voice') or message.get('audio')
        if voice:
            # A recording is an instruction, not a file to store: it is heard and run as a question.
            return await self._hear_voice(client, voice, caption)
        document = message.get('document')
        sizes = message.get('photo') or []
        if document:
            kind, wanted = 'file', document
            name = document.get('file_name') or f'file_{message.get("message_id")}'
        elif sizes:
            # Telegram lists the sizes smallest first: the last one is the sharpest.
            kind, wanted = 'ảnh', sizes[-1]
            name = f'photo_{message.get("message_id")}.jpg'
        else:
            video = message.get('video') or message.get('video_note')
            if video:
                return await self._save_video(client, message, video, with_caption)
            return other_text(message)

        size = wanted.get('file_size') or 0
        if size and size > MAX_DOWNLOAD_MB * MB:
            return with_caption(
                f"[Người dùng gửi {kind} '{name}' ({size // MB}MB) nhưng "
                f'Telegram bot chỉ cho tải file dưới {MAX_DOWNLOAD_MB}MB - không tải về được. '
                'Hãy báo user và gợi ý cách gửi khác.]'
            )
        media_kind = 'image' if sizes else 'file'
        try:
            data = await self._fetch(client, wanted.get('file_id'))
            if data is None:
                inbound_media.log_failure('telegram', media_kind, 'getFile returned no file_path')
                return inbound_media.failed_note(media_kind, 'Telegram', caption)
            target = self._free_name(self._inbox_for(message), name)
            target.write_bytes(data)
            return with_caption(
                f'[Người dùng gửi {kind} qua Telegram, gateway đã tải về: {target}]'
            )
        except Exception as exc:
            inbound_media.log_failure('telegram', media_kind, exc)
            return inbound_media.failed_note(media_kind, 'Telegram', caption)

    @staticmethod
    def _free_name(folder, name):
        """A path in `folder` for `name` with unsafe characters replaced, numbered if taken."""
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip() or 'file'
        stem, suffix = Path(safe).stem, Path(safe).suffix
        candidate = folder / safe
        counter = 1
        while candidate.exists():
            candidate = folder / f'{stem}_{counter}{suffix}'
            counter += 1
        return candidate

    async def _save_video(self, client, msg, media, with_caption):
        """A video or round video note. Saved to the inbox and handed on as `msg["_video_path"]`
        (picked up by `_build_meta`) so the runtime can watch it, as with Zalo and Messenger. The
        owner's chat gets the usual download line; a customer bot's text never shows a server path.
        """
        size = media.get('file_size') or 0
        if size and size > MAX_DOWNLOAD_MB * MB:
            return with_caption(
                f'[Người dùng gửi video ({size // MB}MB) nhưng Telegram bot chỉ cho tải file '
                f'dưới {MAX_DOWNLOAD_MB}MB, NAOSO không xem được. Hãy nhờ người dùng gửi đoạn ngắn '
                'hơn hoặc tả lại bằng chữ.]'
            )
        data, problem = await self._tai_ve_ram(client, media.get('file_id'))
        if problem:
            return inbound_media.failed_note('video', 'Telegram', msg.get('caption') or '')
        target = self._inbox_for(msg) / f'video_{msg.get("message_id")}_{int(time.time())}.mp4'
        await asyncio.to_thread(target.write_bytes, data)  # up to 20MB, keep it off the event loop
        msg['_video_path'] = str(target)
        if self.giau_trang_thai:
            return with_caption('[Người dùng gửi một video qua Telegram]')
        return with_caption(f'[Người dùng gửi video qua Telegram, gateway đã tải về: {target}]')

    async def _handle_turn(self, client, chat, text, meta=None):
        meta_in = meta or {}
        thread = meta_in.get('thread_id')
        in_group = str(meta_in.get('chat_type') or '') in ('group', 'supergroup')
        quote = meta_in.get('message_id') if in_group else None
        await self._typing(client, chat, thread)
        # A long wait with nothing happening reads as broken. The owner's bot shows a status
        # message, sent silently, edited as the turn progresses and finally left in place as a
        # short trail. Human mode sends nothing and keeps Telegram's "typing..." dots alive.
        # The status used to be deleted before the answer; people saw a message flash and vanish
        # (and lost what they were reading), and every turn rang twice. Telegram has no surface
        # for free text other than a message (sendChatAction takes a fixed set of actions), so
        # the fix is to never delete and never ring twice.
        # When the owner switched the tool trail off there is nothing for a status to end as, so
        # it is skipped and the dots carry the wait, as in human mode.
        quiet_status = self.giau_trang_thai or not trace_wanted()
        typing_task = None
        status_id = None
        if quiet_status:
            typing_task = asyncio.create_task(self._keep_typing(client, chat, thread))
        else:
            status_id = await self._send_status(client, chat, '🤔 NAOSO đang xử lý…', thread, quote)
        started = time.monotonic()
        tools_used = []  # tool names of this turn, in order, no repeats
        last_edit = 0.0

        async def progress(update):
            nonlocal last_edit
            if quiet_status:
                return  # the typing dots already show life
            # Record the tool before the throttle: the throttle protects Telegram from spam, it
            # must not forget work. Two quick tools in the same second would otherwise vanish
            # from the trail, and the trail is what stays.
            tool = ten_tool(update)
            if tool and tool not in tools_used:
                tools_used.append(tool)
            now = time.monotonic()
            if now - last_edit < 2.5:  # at most one edit every ~2.5s, under Telegram's rate limit
                return
            last_edit = now
            await self._typing(client, chat, thread)
            # Show the short label for a tool, never the raw string an engine sent (Codex once
            # sent a multi-line shell command as the "name").
            shown = f'⚙ {tool}…' if tool else (update or 'Đang xử lý…')
            await self._update_status(client, chat, status_id, '⏳ ' + shown)

        try:
            try:
                reply = await self.answer_fn(text, meta, progress)
            except asyncio.CancelledError:
                # /stop: the status says the turn was cut instead of silently disappearing.
                # /stop sends its own reply, so nothing else is sent here.
                await self._update_status(client, chat, status_id, '⏹ Đã dừng.')
                return
            except Exception as exc:
                print(f'[telegram turn failed] {type(exc).__name__}: {exc}', file=sys.stderr)
                # Human mode: a technical failure sends the customer nothing. The error is in
                # stderr and chatbot_runtime tells the owner and the staff on duty.
                if self.giau_trang_thai:
                    reply = _im_khi_hong()
                else:
                    reply = f'⚠ Lỗi: {type(exc).__name__}: {exc}'
            reply, files, buttons, deliberate_silence = _unpack_reply(reply)
            # Freeze the status as the trail and leave it. The answer follows as a new message,
            # the only one that rings, so the phone notification shows the actual answer.
            await self._update_status(
                client, chat, status_id, self._dong_vet(tools_used, time.monotonic() - started)
            )
            has_text = bool(str(reply or '').strip())
            if deliberate_silence and not has_text and not files:
                return
            # Topic, quote and buttons are only passed when present: older callers and tests swap
            # in `_send` / `send_file` with their pre-2026-11-20 signatures.
            where = {'thread_id': thread} if thread else {}
            answer_where = dict(where)
            if quote and self.giau_trang_thai:
                # The owner's status already quotes the question; in human mode the answer does.
                answer_where['reply_to'] = quote
            if buttons:
                answer_where['reply_markup'] = buttons
            # An answer that was only ![](local-path), with the file split off, sends no
            # "(không có nội dung)" ahead of the picture.
            if has_text or not files:
                await self._send(client, chat, reply, **answer_where)
            # Attachments after the text, so the chat reads in a natural order.
            for item in files:
                if isinstance(item, dict):
                    file_path, file_caption = item.get('path'), item.get('caption', '')
                else:
                    file_path, file_caption = item, ''
                ok, err = await self.send_file(file_path, file_caption, chat=chat, **where)
                if ok:
                    continue
                print(f'[telegram file send] {file_path}: {err}', file=sys.stderr)
                if not self.giau_trang_thai:
                    notice = f'⚠ Không gửi được file {Path(str(file_path)).name}: {err}'
                    await self._send(client, chat, notice, **where)
        finally:
            if typing_task:
                typing_task.cancel()

    async def _prepare_polling(self, client):
        """Skip the backlog, clear any webhook, learn who we are and publish the menu."""
        with contextlib.suppress(Exception):
            response = await client.get(
                self._url('getUpdates'), params={'offset': -1, 'timeout': 0}
            )
            backlog = response.json().get('result', [])
            if backlog:
                self.offset = backlog[-1]['update_id'] + 1
        try:
            # With a webhook set getUpdates answers 409, so remove it first (harmless if none).
            await client.post(self._url('deleteWebhook'))
        except Exception as exc:
            print(f'[telegram deleteWebhook] {exc}', file=sys.stderr)
        await self._hoi_danh_tinh(client)
        await self._day_menu_lenh(client)
        audience = ','.join(self.chat_ids) or 'mọi người'
        print(f'[telegram] bot started (chat_id={audience})', file=sys.stderr)
        self.status = 'polling'

    async def _poll_failed(self, answer):
        """Record a getUpdates refusal and wait before the next try."""
        description = answer.get('description')
        if answer.get('error_code') == 409:
            self.status = 'conflict'
            self.last_error = description or localefmt.chu(
                '409 - token bị poll nơi khác hoặc còn webhook.',
                '409 - the token is being polled elsewhere or a webhook is still set.',
            )
            print(
                '[telegram] 409 conflict: this token is polled somewhere else. Run it in one place.',
                file=sys.stderr,
            )
            pause = 20
        else:
            self.status = 'error'
            self.last_error = description or localefmt.chu('getUpdates lỗi', 'getUpdates failed')
            print(f'[telegram] getUpdates refused: {description}', file=sys.stderr)
            pause = 10
        await asyncio.sleep(pause)

    async def _loop(self):
        async with httpx.AsyncClient(timeout=40.0) as client:
            await self._prepare_polling(client)
            while not self._stop:
                try:
                    response = await client.get(
                        self._url('getUpdates'), params={'offset': self.offset, 'timeout': 25}
                    )
                    answer = response.json()
                    if not answer.get('ok'):
                        await self._poll_failed(answer)
                        continue
                    self.status = 'polling'
                    self.last_error = ''
                    # Identity lost at startup is asked again every minute: a network blip at
                    # boot is common, and otherwise the bot stays deaf in groups until someone
                    # thinks of restarting it.
                    if not self.bot_id and time.monotonic() - self._identity_checked_at > 60:
                        await self._hoi_danh_tinh(client, attempts=1)
                    for update in answer.get('result', []):
                        self.offset = update['update_id'] + 1
                        await self._take_update(client, update)
                except Exception as exc:
                    print(f'[telegram loop] {type(exc).__name__}: {exc}', file=sys.stderr)
                    await asyncio.sleep(5)
            print('[telegram] bot stopped', file=sys.stderr)

    async def _take_update(self, client, update):
        """Route one update: button taps, service events, the whitelist, then a turn."""
        tap = update.get('callback_query')
        if tap:
            await self._handle_callback(client, tap)
            return
        message = update.get('message') or update.get('edited_message') or {}
        chat = str((message.get('chat') or {}).get('id', ''))
        if chat == '':
            return
        if update.get('edited_message') and message.get('location'):
            return  # a live location moving: many edits, none of them a new question
        # Service events come before the whitelist: which group the bot was just dropped into
        # matters most precisely when that group is not allowed yet.
        await self._bao_su_kien(message)
        allowed = not self.chat_ids or chat in self.chat_ids
        if not allowed:
            await self._send(client, chat, 'Bạn không có quyền dùng bot NAOSO này.')
            return
        if message.get('is_topic_message') and message.get('message_thread_id'):
            self._topic[chat] = message['message_thread_id']
        else:
            self._topic.pop(chat, None)
        body = (message.get('text') or '').strip()
        if not body:
            if message.get('media_group_id'):
                self._album_add(client, chat, message)
                return
            # Attachment only. The caption may be a command ("/notes ..."): it goes first so the
            # dispatcher sees it, followed by the "[downloaded: path]" line for the skill.
            ingested = await self._ingest_attachment(client, message) or ''
            body = _caption_command_text(ingested, message.get('caption'))
        else:
            # Replying to a photo while calling the bot ("@bot look at this"): fetch that photo as
            # if it were attached to this message.
            stand_in = self._anh_cua_tin_duoc_tra_loi(message)
            if stand_in:
                extra = await self._ingest_attachment(client, stand_in) or ''
                if extra:
                    body = f'{body}\n{extra}'
        if body:
            await self._dispatch(client, chat, body, self._build_meta(message))

    # ---- Albums: photos sent together arrive as separate messages ----
    def _album_add(self, client, chat, message):
        group_id = str(message.get('media_group_id'))
        album = self._albums.setdefault(group_id, {'msgs': [], 'task': None})
        album['msgs'].append(message)
        pending = album['task']
        if pending and not pending.done():
            pending.cancel()
        album['task'] = asyncio.create_task(self._flush_album(client, chat, group_id))

    async def _flush_album(self, client, chat, group_id):
        """ALBUM_WAIT seconds after the latest part, answer the whole album as ONE turn: every
        download line, the caption once (Telegram puts it on a single part), and the meta of the
        part that carries the caption."""
        try:
            await asyncio.sleep(ALBUM_WAIT)
        except asyncio.CancelledError:
            return
        parts = (self._albums.pop(group_id, None) or {}).get('msgs') or []
        if not parts or self._stop:
            return
        try:
            lead = next((part for part in parts if (part.get('caption') or '').strip()), parts[0])
            caption = (lead.get('caption') or '').strip()
            lines = []
            for part in parts:
                without_caption = {key: value for key, value in part.items() if key != 'caption'}
                line = await self._ingest_attachment(client, without_caption)
                if line:
                    lines.append(line)
                if part.get('_video_path') and not lead.get('_video_path'):
                    lead['_video_path'] = part['_video_path']
            ingested = '\n'.join(lines)
            if caption.startswith('/'):
                text = f'{caption}\n{ingested}' if ingested else caption
            else:
                text = f'{ingested}\n{caption}'.strip() if caption else ingested.strip()
            if text:
                await self._dispatch(client, chat, text, self._build_meta(lead))
        except Exception as exc:
            print(f'[telegram album] {type(exc).__name__}: {exc}', file=sys.stderr)

    async def _answer_tap(self, client, tap_id, notice):
        await client.post(
            self._url('answerCallbackQuery'), json={'callback_query_id': tap_id, 'text': notice}
        )

    async def _handle_callback(self, client, tap):
        """An inline button was tapped: acknowledge it (stops the spinner) and edit the message to
        show the next step."""
        tap_id = tap.get('id')
        message = tap.get('message') or {}
        chat = str((message.get('chat') or {}).get('id', ''))
        if self.chat_ids and chat not in self.chat_ids:
            with contextlib.suppress(Exception):
                await self._answer_tap(client, tap_id, 'Không có quyền')
            return
        outcome = await self.callback_fn(tap.get('data') or '', chat) if self.callback_fn else None
        # Always acknowledge so Telegram stops the spinner; an alert shows as a toast.
        try:
            await self._answer_tap(client, tap_id, (outcome or {}).get('alert', ''))
        except Exception as exc:
            print(f'[telegram answerCallback] {exc}', file=sys.stderr)
        if outcome and 'chosen' in outcome:
            await self._retire_keyboard(client, message, outcome.get('chosen') or '')
            spoken = str(outcome.get('as_message') or '').strip()
            if spoken:
                # The tap stands for the person sending this reply, so it takes the typed path.
                meta = self._build_meta(dict(message, **{'from': tap.get('from') or {}}))
                meta['reply_to_bot'] = True
                await self._dispatch(client, chat, spoken, meta)
            return
        if not outcome or 'text' not in outcome:
            return
        edit = {'chat_id': chat, 'message_id': message.get('message_id'), 'text': outcome['text']}
        keyboard = outcome.get('reply_markup')
        if keyboard is not None:
            edit['reply_markup'] = keyboard  # an empty one removes the buttons once done
        try:
            await client.post(self._url('editMessageText'), json=edit)
        except Exception as exc:
            print(f'[telegram editMessage] {exc}', file=sys.stderr)

    async def _retire_keyboard(self, client, msg, chosen):
        """Remove the keyboard from a message whose button was tapped and note which one it was.

        The text goes back with its own entities so bold and links survive; the note is appended at
        the end where it shifts no entity offset. If that edit is refused (too long, a caption),
        the message just loses its keyboard.
        """
        chat, message_id = (msg.get('chat') or {}).get('id'), msg.get('message_id')
        original = msg.get('text') or ''
        note = localefmt.chu('✓ Đã chọn: ', '✓ Chosen: ') + chosen if chosen else ''
        try:
            fits = len(original) + len(note) + 2 <= TG_TEXT_MAX
            if note and original and fits:
                edit = {'chat_id': chat, 'message_id': message_id, 'text': f'{original}\n\n{note}'}
                if msg.get('entities'):
                    edit['entities'] = msg['entities']
                response = await client.post(self._url('editMessageText'), json=edit)
                if _json_ok(response):
                    return
            await client.post(
                self._url('editMessageReplyMarkup'),
                json={
                    'chat_id': chat,
                    'message_id': message_id,
                    'reply_markup': {'inline_keyboard': []},
                },
            )
        except Exception as exc:
            print(f'[telegram reply buttons] {exc}', file=sys.stderr)

    async def _close_reply_buttons(self, client, msg, chosen):
        """Take the keyboard off a message whose button was tapped, and add which one it was.

        The text is sent back with its own entities, so bold and links stay; the new line goes at the end, where it
        moves no entity offset. When that edit is refused (too long, a caption), the message only loses its keyboard."""
        chat, mid = (msg.get("chat") or {}).get("id"), msg.get("message_id")
        text = msg.get("text") or ""
        line = localefmt.chu("✓ Đã chọn: ", "✓ Chosen: ") + chosen if chosen else ""
        try:
            if line and text and len(text) + len(line) + 2 <= TG_TEXT_MAX:
                payload = {"chat_id": chat, "message_id": mid, "text": text + "\n\n" + line}
                if msg.get("entities"):
                    payload["entities"] = msg["entities"]
                r = await client.post(self._url("editMessageText"), json=payload)
                try:
                    if r.json().get("ok"):
                        return
                except Exception:
                    pass
            await client.post(self._url("editMessageReplyMarkup"),
                              json={"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": []}})
        except Exception as e:
            print(f"[telegram reply buttons] {e}", file=sys.stderr)

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        for turn in [task for task in self._current.values() if task and not task.done()]:
            turn.cancel()
        for registry in (self._current, self._cho):
            registry.clear()
        poller, self._task = self._task, None
        if poller:
            poller.cancel()
