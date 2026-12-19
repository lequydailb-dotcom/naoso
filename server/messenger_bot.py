"""Messenger channel for Facebook Pages, built on Meta's official Messenger Platform.

Meta pushes, NAOSO never polls: every customer message reaches us as a webhook POST, the same
model `whatsapp_bot` follows. The module has two sides.

  * `MessengerBot` is the transport. It honours the `TelegramBot` contract (start, stop,
    status, send_text, send_file). Starting it opens no socket: it validates the credentials,
    subscribes the Page to the app's webhook and files itself under the Page id.
  * `handle_webhook(payload)` is what main.py's `/messenger/webhook` route calls after the
    signature check. Each event goes to the bot filed under its Page, so a single URL serves
    every Page.

A Page needs three values (developers.facebook.com, app -> Messenger -> API settings): the Page
id (digits), a long-lived Page access token, and the App secret (App settings -> Basic), which
is used for nothing but checking `X-Hub-Signature-256`.

Platform rules the code works around:
  1. Replies are only free inside 24 hours of the person's last message. Later sends fail with
     10 / 2018278 or 1545041; `_explain_error` turns that into words. The inbox keeps the chat.
  2. No markdown on Messenger: answers are flattened by `md_to_plain`.
  3. A text message holds 2000 characters, so longer answers are cut into several.
  4. Only one-to-one chats with the Page exist; there are no groups.
  5. Before App Review grants `pages_messaging`, only people with a role on the app (admin,
     developer, tester) get answers, and a send fails with 200/10 saying so.

Page comments work like Pancake shows them. A top-level comment under a post opens its own
inbox conversation, replies beneath it join that conversation, and anything NAOSO sends there
is posted as a reply under the top-level comment. The conversation id is
`cmt:<top-level comment id>`, so replying needs no saved state and survives restarts. Comments
come in as `feed` changes on the same webhook. Each account's meta picks a mode (`comments`):
"off", "inbox" (listed in the inbox for the owner to answer, the default) or "reply" (the bot
answers publicly as well).

Instagram rides on the same Page connection. The professional Instagram account linked to the
Page delivers its DMs and comments to this webhook as `object: "instagram"`, keyed by the
Instagram account id, and the Page's bot handles them under separate conversation ids:
`ig:<Instagram-scoped user id>` for a DM and `igc:<top-level comment id>` for a comment thread.
Everything is sent with the Page token: DMs through `/<page id>/messages`, public replies through
`/<comment id>/replies`, private replies through `/<page id>/messages` with `recipient.comment_id`
just like Facebook. Instagram comments follow the Page's comment mode. The account meta stores
`ig_id`, `ig_username` and `instagram` ("on" / "off").

Brought level with WhatsApp, Telegram and Slack on 2026-11-20:
  * The bot learns where a customer came from: a click-to-Messenger ad (its title), an m.me
    link carrying a `ref`, a "Get started" with a referral. A referral arriving alone (an old
    chat reopened from an ad) waits for that person's next message. The Page also subscribes
    `messaging_referrals` now.
  * Customer videos are watched (frames, plus speech when a speech-to-text key exists) via
    `meta["video_url"]`, the path Zalo uses, instead of handing the bot an unreadable link.
  * Stickers and the thumbs-up "like" are described in words, not downloaded as photos.
  * On Instagram, replies to the account's story and story mentions are labelled as such.
  * Rate limits and Meta's temporary send failures (HTTP 429, codes 613 and 1200) are retried.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import statistics
import sys
import time
from collections import deque
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

import bot_split
import chat_files
import inbound_media
import localefmt
import stt
import whatsapp_bot
from bot_gateway import HangLuot, parse_chat_ids, ten_tool, with_trace

# Meta signs Messenger webhooks exactly like WhatsApp ones; main.py reaches the check through here.
verify_signature = whatsapp_bot.verify_signature

GRAPH_VERSION = os.getenv(
    'NAOTA_MESSENGER_GRAPH_VERSION', os.getenv('NAOTA_WHATSAPP_GRAPH_VERSION', 'v23.0')
)
GRAPH = f'https://graph.facebook.com/{GRAPH_VERSION}'

# Meta's limit is 2000; bot_split keeps some room because characters are counted in bytes there.
MAX_MSG = bot_split.CHANNELS['messenger'].max_len
MAX_DEDUPE = 4000
MAX_DOWNLOAD_MB = 20
TYPING_EVERY = 15.0  # Meta drops the typing dots after roughly 20 seconds
CHANNEL = 'messenger'

# ---- Webhook subscription fields --------------------------------------------------------------
SUBSCRIBED_FIELDS = 'messages,messaging_postbacks'
# Opening an existing chat from an ad or an m.me link (2026-11-20). Same permission as messages,
# yet subscribed with a fallback like every optional field, so an older app never loses messages.
REFERRAL_FIELD = 'messaging_referrals'
# Messages the Page itself sends come back as echoes (2026-11-18). Optional like `feed`: without it
# the bot still hears customers, it only misses files staff send from the Page inbox.
ECHO_FIELD = 'message_echoes'
FEED_FIELD = 'feed'  # Page comments; the bot runs fine without them
# Chats owned by another app or the Page inbox (handover protocol, Conversation Routing) reach us
# only as `standby` events. They are filed in the inbox and the bot keeps quiet. Optional too.
STANDBY_FIELD = 'standby'

# Meta's own refusals that a retry cannot turn into a double send: rate limit, temporary failure.
RETRY_CODES = (613, 1200)
RETRIES = 2
MAX_REFERRALS = 2000
# Sticker ids behind the thumbs-up "like" button, in its small, medium and large sizes.
LIKE_STICKERS = {'369239263222822', '369239343222814', '369239383222810'}
# Tag put on every message the bot sends. Meta repeats it on the echo, which separates the bot's
# own sends from a person typing in the Page inbox.
ECHO_TAG = 'naota'

# ---- Conversation ids and comments -------------------------------------------------------------
COMMENT_PREFIX = 'cmt:'  # Facebook comment thread: cmt:<top-level comment id>
IG_PREFIX = 'ig:'  # Instagram DM: ig:<Instagram-scoped user id>
IG_COMMENT_PREFIX = 'igc:'  # Instagram comment thread: igc:<top-level comment id>
IG_OBJECT = 'instagram'
IG_COMMENT_FIELD = 'comments'
IG_WEBHOOK_FIELDS = 'messages,messaging_postbacks,comments'
COMMENT_MODES = ('off', 'inbox', 'reply')
COMMENT_MODE_DEFAULT = 'inbox'
MAX_COMMENT = 7900  # Meta accepts 8000 characters in a comment
# What Graph is asked for to draw the post card on top of a comment thread, as Pancake does.
POST_FIELDS = 'message,permalink_url,full_picture,attachments{title,description}'
IG_MEDIA_FIELDS = 'media{id,caption,permalink,media_url,thumbnail_url,media_type}'
POST_CARD_TTL = 3 * 86400  # picture links Meta hands out die after a few days, so re-read then
MAX_POST_TEXT = 500
MAX_POSTS = 500

# ---- Customer names ----------------------------------------------------------------------------
NAME_RETRY_S = 600  # a failed name lookup waits ten minutes before Graph is asked again
MAX_NAMES = 2000
BACKFILL_PAUSE_S = 0.2  # gap between lookups when naming old chats at start

# ---- Messages Meta never delivers (field report), see `DeliveryWatch` --------------------------
DELIVERY_WINDOW_S = 24 * 3600
DELIVERY_MIN_SILENT = 3
DELIVERY_QUIET_S = 12 * 3600
DELIVERY_CHECK_EVERY_S = 600
DELIVERY_MAX_CONFIRM = 20
DELIVERY_MAX_IDS = 2000
# When another app or the Page inbox holds a chat (handover protocol, Conversation Routing), Meta sends the
# customer's messages only as `standby` events. NAOSO files them in the inbox and the bot stays out: it does not own
# the chat. Optional like `feed`.
STANDBY_FIELD = "standby"
# A webhook delivered this long after the customer wrote (Meta retrying after NAOSO was down) is filed, not answered:
# staff may have handled it meanwhile, and a reply hours late reads as a bot gone wrong.
LATE_REPLY_S = 3600
LATE_MAX_S = 7 * 86400        # an older `timestamp` is no real delivery time (a broken clock or value): judged fresh
START_RETRY_S = (30, 60, 120, 300, 600)   # Meta unreachable at start: try again, never stay deaf until a restart
# How far this server's clock is from Meta's, read from the `Date` header of Graph answers.
CLOCK_SAMPLES = 5             # the median of the latest answers: one slow answer does not move it
CLOCK_FRESH_S = 900           # an older reading is taken again before a message is judged late
CLOCK_WARN_S = 300            # the bot card asks the owner to turn on time sync past this

# ---- Timing ------------------------------------------------------------------------------------
# Meta re-delivering a webhook this long after the customer wrote (we were down) gets filed, not
# answered: staff may have stepped in, and an answer hours late looks like a broken bot.
LATE_REPLY_S = 3600
# A `timestamp` further back than this is not a real delivery time (bad clock, bad value).
LATE_MAX_S = 7 * 86400
# Back-off when Meta cannot be reached at start; the bot keeps trying instead of going deaf.
START_RETRY_S = (30, 60, 120, 300, 600)
# Offset between our clock and Meta's, read off the `Date` header of Graph answers.
CLOCK_SAMPLES = 5  # median of the last few readings, so one slow answer cannot skew it
CLOCK_FRESH_S = 900  # a reading older than this is refreshed before calling a message late
CLOCK_WARN_S = 300  # past this gap the bot card asks the owner to enable time sync


def _log(line: str) -> None:
    print(line, file=sys.stderr)


# Page id -> the MessengerBot serving it right now.
_REGISTRY: dict = {}
# Page id -> a bot that is switched on but whose start check keeps failing. Meta still delivers
# that Page's webhooks in the meantime; they go to the inbox rather than being thrown away.
_WAITING: dict = {}


class MetaClock:
    """How far this server's wall clock sits from Meta's, learnt from the `Date` header of the
    bots' own Graph answers. A single instance per process, since all Pages share both clocks.

    Meta stamps events with its own time. With the server running an hour fast, every customer
    message looked an hour old and the bot went silent; subtracting this offset fixes that.
    Readings are tagged with `time.monotonic`, which ignores the wall clock being reset. Nothing
    here raises."""

    def __init__(self):
        # Pairs of (monotonic time of the reading, local minus Meta in seconds).
        self.samples = deque(maxlen=CLOCK_SAMPLES)

    def note(self, response, now=None) -> None:
        """Take one reading from a Graph response; skip it when the `Date` header is unusable."""
        try:
            header = str(response.headers.get('date') or '')
            meta_seconds = parsedate_to_datetime(header).timestamp()
            local_seconds = time.time() if now is None else float(now)
            self.samples.append((time.monotonic(), local_seconds - meta_seconds))
        except Exception:  # noqa: BLE001 - missing header, test double, garbled date
            pass

    def offset(self) -> float:
        """Seconds our clock is ahead of Meta's (negative when behind); 0.0 with no reading yet."""
        if not self.samples:
            return 0.0
        return statistics.median(gap for _when, gap in self.samples)

    def fresh(self) -> bool:
        if not self.samples:
            return False
        newest_at = self.samples[-1][0]
        return time.monotonic() - newest_at < CLOCK_FRESH_S

    def warning(self) -> str:
        """Line for the bot card once the gap exceeds CLOCK_WARN_S; empty otherwise."""
        gap = self.offset()
        if abs(gap) <= CLOCK_WARN_S:
            return ''
        minutes = round(abs(gap) / 60)
        if minutes < 120:
            size_vi, size_en = f'{minutes} phút', f'{minutes} minutes'
        else:
            hours = round(minutes / 60)
            size_vi, size_en = f'{hours} tiếng', f'{hours} hours'
        fast = gap > 0
        direction_vi = 'nhanh' if fast else 'chậm'
        direction_en = 'ahead of' if fast else 'behind'
        vietnamese = (
            f'Đồng hồ máy chủ đang {direction_vi} hơn giờ của Meta khoảng {size_vi}. '
            'NAOSO đã tự bù để bot vẫn trả lời khách, nhưng giờ trong Hộp thư và lịch nhắc '
            'có thể lệch: hãy bật tự đồng bộ giờ (NTP) trên máy chủ.'
        )
        english = (
            f"The server clock is about {size_en} {direction_en} Meta's. "
            'NAOSO makes up for it so the bot still answers customers, but times in the inbox '
            'and reminders may be off: turn on automatic time sync (NTP) on the server.'
        )
        return localefmt.chu(vietnamese, english)


META_CLOCK = MetaClock()


class DeliveryWatch:
    """Spots a Meta app that passes on only some people's messages (field report). Kept in
    memory, one per Page.

    An app lacking Advanced Access for `pages_messaging` receives only the Page's own messages
    (echoes) and messages from people holding a role on the app or Page. Real customers write,
    the Page's auto replies and staff answer them, yet NAOSO hears none of it, while the card
    stays green and the owner's test messages get answers. It went unnoticed for a whole day.

    The signal, over the last 24 hours: the Page wrote to at least `DELIVERY_MIN_SILENT` people
    who were never heard from, they outnumber (or equal) those it wrote to who were heard, and
    either someone else's messages still come in (people with a role) or nothing at all came in
    for `DELIVERY_QUIET_S` while the Page kept writing. A private reply to a comment reaches
    somebody who never wrote, so that recipient is left out (`exempt`). The warning lifts when a
    message arrives from someone not already writing when it was raised. Never raises."""

    def __init__(self, now=None):
        self.started = self._clock(now)
        self.sent_at: dict = {}  # PSID -> when the Page last wrote to them
        self.inbound_at: dict = {}  # PSID -> when their last message reached us
        self.exempt_at: dict = {}  # PSID -> when they last got a private reply to a comment
        self.warned = False
        # People already writing in when the warning went up; their messages do not lift it.
        self.known_senders: set = set()

    @staticmethod
    def _clock(now) -> float:
        return time.time() if now is None else float(now)

    def _forget_old(self, now: float) -> None:
        oldest_kept = now - DELIVERY_WINDOW_S
        for book in (self.sent_at, self.inbound_at, self.exempt_at):
            for who in [who for who, at in book.items() if at < oldest_kept]:
                del book[who]
            overflow = len(book) - DELIVERY_MAX_IDS
            if overflow > 0:
                for who in sorted(book, key=book.get)[:overflow]:
                    del book[who]

    def sent(self, psid, now=None) -> None:
        who = str(psid or '')
        if who and who not in self.exempt_at:
            at = self._clock(now)
            self.sent_at[who] = at
            if len(self.sent_at) > DELIVERY_MAX_IDS:
                self._forget_old(at)

    def exempt(self, psid, now=None) -> None:
        who = str(psid or '')
        if not who:
            return
        self.exempt_at[who] = self._clock(now)
        # The echo of that private reply may already have been counted as a normal send.
        self.sent_at.pop(who, None)

    def inbound(self, psid, now=None) -> bool:
        """Record a message from `psid`; True when that lifts the warning."""
        who = str(psid or '')
        if not who:
            return False
        at = self._clock(now)
        self.inbound_at[who] = at
        if len(self.inbound_at) > DELIVERY_MAX_IDS:
            self._forget_old(at)
        if not self.warned or who in self.known_senders:
            return False
        # A real customer got through: reset, and only sends from here on count again.
        self.warned = False
        self.known_senders = set()
        self.sent_at.clear()
        return True

    def suspects(self, now=None) -> list:
        """People the Page wrote to and never heard from, newest first, if the signal holds."""
        at = self._clock(now)
        self._forget_old(at)
        unheard = [who for who in self.sent_at if who not in self.inbound_at]
        unheard.sort(key=self.sent_at.get, reverse=True)
        heard_count = len(self.sent_at) - len(unheard)
        if len(unheard) < max(DELIVERY_MIN_SILENT, heard_count):
            return []
        if self.inbound_at:
            return unheard
        # Silence for the whole window (or since we started watching) while the Page writes on.
        watched_long_enough = at - self.started >= DELIVERY_QUIET_S
        page_still_writing = at - max(self.sent_at.values()) < DELIVERY_QUIET_S
        return unheard if watched_long_enough and page_still_writing else []

    def warn(self) -> None:
        self.warned = True
        self.known_senders = set(self.inbound_at)


def split_credentials(raw) -> dict:
    """Pull the Page id, access token and app secret out of one string, in any order.

    The channel-account store holds a single encrypted secret per account, hence one string.
    Each part is recognised by its shape: digits only is the Page id, 32 hex characters is the
    app secret, and anything longer than 40 characters is the access token (EAA...)."""
    found = {'page_id': '', 'access_token': '', 'app_secret': ''}
    pieces = [p for p in re.split(r'[\s,;|]+', str(raw or '').strip()) if p]
    for piece in pieces:
        if re.fullmatch(r'\d{5,25}', piece):
            found['page_id'] = piece
        elif re.fullmatch(r'[0-9a-fA-F]{32}', piece):
            found['app_secret'] = piece
        elif len(piece) > 40:
            found['access_token'] = piece
    return found


# Markdown rewrites applied in order; Messenger shows the result exactly as written.
_PLAIN_RULES = (
    (r'```[a-zA-Z0-9_-]*\n?(.*?)```', r'\1', re.S),  # fenced code keeps its body
    (r'!\[([^\]]*)\]\(([^)]+)\)', r'\1', 0),  # image -> its alt text
    (r'\[([^\]]+)\]\((https?://[^)\s]+)\)', r'\1 (\2)', 0),  # link -> "label (url)"
    (r'^#{1,6}\s+(.+?)\s*#*$', r'\1', re.M),  # heading
    (r'\*\*(.+?)\*\*', r'\1', 0),
    (r'__(.+?)__', r'\1', 0),
    (r'~~(.+?)~~', r'\1', 0),
    (r'(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])', r'\1', 0),  # *italic*, not 2 * 3
    (r'`([^`\n]+)`', r'\1', 0),
    (r'^(\s*)[-*]\s+', r'\1• ', re.M),  # list bullet
)


def md_to_plain(text: str) -> str:
    """Flatten markdown for Messenger. Code fences only lose their backticks."""
    plain = str(text or '')
    for pattern, replacement, flags in _PLAIN_RULES:
        plain = re.sub(pattern, replacement, plain, flags=flags)
    return plain


def _break_point(text: str, size: int) -> int:
    """Where to cut `text` so the head fits in `size`: a newline, else a space, in the back half."""
    for separator in ('\n', ' '):
        at = text.rfind(separator, 0, size)
        if at >= size // 2:
            return at
    return size


def _chunks(text: str, size: int = MAX_MSG) -> list:
    rest = str(text or '')
    if len(rest) <= size:
        return [rest]
    pieces = []
    while len(rest) > size:
        cut = _break_point(rest, size)
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        pieces.append(rest)
    return pieces


def profile_name(d: dict) -> str:
    """Name out of a User Profile API answer: `name`, then `@username` (Instagram), then the
    first and last name joined."""
    profile = d if isinstance(d, dict) else {}
    if profile.get('name'):
        return str(profile['name']).strip()
    if profile.get('username'):
        return ('@' + str(profile['username'])).strip()
    parts = [str(x) for x in (profile.get('first_name'), profile.get('last_name')) if x]
    return ' '.join(parts).strip()


def participant_name(conversations: dict, psid: str) -> str:
    """Name of `psid` among the participants of a `/<page>/conversations` answer, or ""."""
    wanted = str(psid)
    threads = (conversations if isinstance(conversations, dict) else {}).get('data') or []
    for thread in threads:
        people = ((thread or {}).get('participants') or {}).get('data') or []
        for person in people:
            if str((person or {}).get('id') or '') == wanted:
                return str(person.get('name') or '').strip()
    return ''


def is_ad_referral(ref: dict) -> bool:
    """True for a click-to-Messenger ad; false for an m.me link or the website chat box."""
    if not isinstance(ref, dict):
        return False
    return bool(ref.get('ad_id')) or str(ref.get('source') or '').upper() == 'ADS'


def ad_post_id(ref: dict, page_id: str = '') -> str:
    """Graph id (`<page id>_<post id>`) of the post an ad promotes, or "". Meta sends
    `ads_context_data.post_id` either bare or with the Page prefix already on it."""
    context = (ref if isinstance(ref, dict) else {}).get('ads_context_data') or {}
    post = str(context.get('post_id') or '').strip()
    if not re.fullmatch(r'\d+(?:_\d+)?', post):
        return ''
    needs_prefix = '_' not in post and str(page_id or '').isdigit()
    return f'{page_id}_{post}' if needs_prefix else post


def ad_card_of(ref: dict, post: dict = None, page_id: str = '') -> dict:
    """Card for the ad that opened the chat: {ad_id, title, id, url, text, image, ref, at} with
    empty parts dropped, or {} when `ref` is no ad.

    `title` is the ad's Ads Manager name, often a generic "Quảng cáo Lượt tương tác mới" that
    says nothing about the product. The words and picture the customer actually saw live on the
    post (`post`, as returned by `post_card_of`). If the post could not be read, the referral's
    picture and a link made from the post id take its place."""
    if not is_ad_referral(ref):
        return {}
    context = ref.get('ads_context_data') or {}
    post = post if isinstance(post, dict) else {}
    post_id = str(post.get('id') or '') or ad_post_id(ref, page_id)
    link = str(post.get('url') or '')
    if not link and post_id:
        link = f'https://www.facebook.com/{post_id}'
    picture = str(post.get('image') or '') or str(context.get('photo_url') or '')
    fields = (
        ('ad_id', str(ref.get('ad_id') or '')),
        ('title', re.sub(r'\s+', ' ', str(context.get('ad_title') or '')).strip()[:200]),
        ('id', post_id),
        ('url', link if link.startswith('https://') else ''),
        ('text', str(post.get('text') or '')),
        ('image', picture if picture.startswith('https://') else ''),
        ('ref', str(ref.get('ref') or '').strip()[:100]),
    )
    card = {key: value for key, value in fields if value}
    if card:
        card['at'] = time.time()
    return card


def referral_note(ref: dict, card: dict = None) -> str:
    """One line telling the model where the person came from, or "" (2026-11-20).

    `source` is ADS for a click-to-Messenger ad (its `ads_context_data.ad_title`, plus the ad
    post's words from `card`, see `ad_card_of`), SHORTLINK for an m.me link whose `ref` the shop
    picked (say "sale-11"), and CUSTOMER_CHAT_PLUGIN for the chat box on a website."""
    if not isinstance(ref, dict) or not ref:
        return ''
    tag = str(ref.get('ref') or '').strip()
    tag_part = f' (ref {tag})' if tag else ''
    if is_ad_referral(ref):
        context = ref.get('ads_context_data') or {}
        title = str(context.get('ad_title') or '').strip()
        line = localefmt.chu('[Khách nhắn tới từ quảng cáo', '[The customer came from an ad')
        if title:
            line += f': {title}'
        line += tag_part
        product = context.get('product_id')
        if product:
            line += localefmt.chu(f', sản phẩm {product}', f', product {product}')
        words = str((card or {}).get('text') or '').strip()[:300]
        if words:
            line += localefmt.chu(
                f'. Nội dung bài quảng cáo: "{words}"', f'. The ad post says: "{words}"'
            )
        return line + ']'
    if str(ref.get('source') or '').upper() == 'CUSTOMER_CHAT_PLUGIN':
        opener = localefmt.chu(
            '[Khách nhắn từ khung chat trên website',
            '[The customer wrote from the chat box on the website',
        )
        return opener + tag_part + ']'
    if not tag:
        return ''
    return localefmt.chu(
        f'[Khách mở chat qua link m.me có mã: {tag}]',
        f'[The customer opened the chat from an m.me link with ref: {tag}]',
    )


def registered() -> dict:
    return dict(_REGISTRY)


def is_comment_chat(chat) -> bool:
    """A public comment thread, Facebook (`cmt:`) or Instagram (`igc:`)."""
    return str(chat or '').startswith((COMMENT_PREFIX, IG_COMMENT_PREFIX))


def is_instagram_chat(chat) -> bool:
    return str(chat or '').startswith((IG_PREFIX, IG_COMMENT_PREFIX))


def raw_chat_id(chat) -> str:
    """Strip our prefix off a conversation id, leaving the user or comment id Meta knows."""
    text = str(chat or '')
    # `igc:` is tested before `ig:`, which is a prefix of it.
    prefix = next(
        (p for p in (IG_COMMENT_PREFIX, IG_PREFIX, COMMENT_PREFIX) if text.startswith(p)), ''
    )
    return text[len(prefix) :]


def ig_comment_event(value: dict, ig_id: str):
    """The new comment inside one Instagram `comments` change, or None.

    Comments by the account itself (every reply NAOSO posts among them) are ignored. A reply to
    a comment is filed under its top-level comment through `parent_id`."""
    change = value or {}
    comment_id = str(change.get('id') or '')
    if not comment_id:
        return None
    author = change.get('from') or {}
    author_id = str(author.get('id') or '')
    if author_id and author_id == str(ig_id):
        return None
    return {
        'comment_id': comment_id,
        'root_id': str(change.get('parent_id') or '') or comment_id,
        'post_id': str((change.get('media') or {}).get('id') or ''),
        'from_id': author_id,
        'from_name': str(author.get('username') or ''),
        'message': str(change.get('text') or '').strip(),
        'photo': '',
        'video': '',
        'permalink': '',
        'instagram': True,
    }




def is_top_level_comment(parent_id: str, post_id: str) -> bool:
    """True when a Page comment sits directly under the post, False when it answers another comment.

    Meta does not always send the post's own id as `parent_id`. On a photo post a top-level comment
    `<object>_<n>` came with `parent_id` `<photo>_<object>` and `post_id` `<page>_<object>`: same object after the
    `_`, different prefix. The plain `parent == post_id` test took it for a reply to a comment with that id, so the
    bot's answer became a new comment on the photo instead of a reply under the customer's, and every commenter on
    the photo shared one inbox thread. A reply has the parent comment's id there, whose part after the `_` is that
    comment's number, never the post's object id."""
    if not parent_id or parent_id == post_id:
        return True
    tail = parent_id.rsplit("_", 1)[-1]
    post_object = post_id.rsplit("_", 1)[-1]
    return bool(tail) and tail == post_object


def comment_event(value: dict, page_id: str):
    """The new comment inside one `feed` change, or None.

    Only fresh comments count (`item` comment, `verb` add): edits, deletions, reactions and
    posts are ignored, as are the Page's own comments, which covers every reply NAOSO posts.
    Replies at any depth belong to their top-level comment: `parent_id` holds the post for a
    top-level comment (on a photo post, the photo with the same object id, see
    `is_top_level_comment`) and the parent comment otherwise."""
    change = value or {}
    if (change.get('item'), change.get('verb')) != ('comment', 'add'):
        return None
    comment_id = str(change.get('comment_id') or '')
    if not comment_id:
        return None
    author = change.get('from') or {}
    author_id = str(author.get('id') or '')
    if author_id and author_id == str(page_id):
        return None
    post_id = str(change.get('post_id') or '')
    parent = str(change.get('parent_id') or '')
    return {
        'comment_id': comment_id,
        'root_id': comment_id if is_top_level_comment(parent, post_id) else parent,
        'post_id': post_id,
        'from_id': author_id,
        'from_name': str(author.get('name') or ''),
        'message': str(change.get('message') or '').strip(),
        'photo': str(change.get('photo') or ''),
        'video': str(change.get('video') or ''),
        'permalink': str((change.get('post') or {}).get('permalink_url') or ''),
    }


def comment_note(post: str = '', instagram: bool = False, private_reply: bool = False) -> str:
    """Instructions given to the model ahead of answering a comment: the answer is public, and
    whether a private message to the person is possible.

    Bots used to tell commenters "I've sent you the details on Messenger" with no means of
    doing so, leaving the customer waiting and the owner unsure whether anything went out.
    Without `private_reply` the note rules that claim out. With it (the Page lets its bot send
    private replies, see `bot_private_reply`) the note explains how, and the claim is only
    allowed together with an actual private reply. This is a model prompt, so it is English for
    every language (docs/quy-uoc-dev.md)."""
    post = str(post or '').strip()
    if private_reply:
        import bot_private_reply

        privately = ' ' + bot_private_reply.prompt_note(instagram)
    else:
        privately = (
            ' You cannot send them a private message from here, so never say you have'
            ' messaged, inboxed or sent them anything privately.'
        )
    place = 'an Instagram post' if instagram else 'a post of the Facebook Page'
    owner = 'the Instagram account' if instagram else 'the Page'
    quoted = f' (post: "{post[:300]}")' if post else ''
    return (
        f'[This is a PUBLIC COMMENT under {place}{quoted}. Your answer appears publicly right'
        ' under this comment, for anyone to read: keep it short and polite, and never write'
        " the customer's phone number, address or other private details. To talk privately,"
        f' invite the customer to message {owner}.{privately}]'
    )


def private_reply_note(name: str = '', instagram: bool = False) -> str:
    """Instructions for writing the private message to a commenter (Meta's Private Reply), the
    reverse of `comment_note` so the model does not write it like a public reply. Model prompt,
    Vietnamese only."""
    person = ' '.join(str(name or '').split())[:60] or 'người bình luận'
    sender = 'tài khoản Instagram' if instagram else 'Page'
    via = 'tin nhắn Instagram' if instagram else 'Messenger'
    return (
        f'[Đây là TIN NHẮN RIÊNG từ {sender} gửi qua {via} tới {person}, người vừa bình luận'
        ' dưới bài viết (bình luận ở dưới). Chỉ người đó đọc được, không phải trả lời công'
        ' khai: viết như tin mở đầu cuộc trò chuyện riêng, nhắc tới bình luận của họ, đưa'
        ' thông tin họ cần; đừng mời họ nhắn tin cho Page vì đây chính là tin nhắn đó.]'
    )


def post_id_of_comment(comment_id: str, page_id: str) -> str:
    """Post id from a Page comment id alone. Comments on Page posts look like
    `<post>_<comment>` and the full post id is `<page id>_<post>`; any other shape gives ""."""
    pieces = str(comment_id or '').split('_')
    well_formed = len(pieces) == 2 and all(p.isdigit() for p in pieces)
    if not well_formed or not str(page_id or '').isdigit():
        return ''
    return f'{page_id}_{pieces[0]}'


def post_card_of(d: dict, instagram: bool = False) -> dict:
    """Turn a Graph post (Facebook) or media object (Instagram) into {id, url, text, image},
    dropping what is missing. A post without its own words (shared link, video) borrows the
    title or description of its attachment."""
    item = d if isinstance(d, dict) else {}
    if instagram:
        is_video = str(item.get('media_type') or '').upper() == 'VIDEO'
        words, link = item.get('caption'), item.get('permalink')
        picture = item.get('thumbnail_url')
        if not is_video:
            picture = item.get('media_url') or picture
    else:
        words, link, picture = (
            item.get('message'),
            item.get('permalink_url'),
            item.get('full_picture'),
        )
        if not str(words or '').strip():
            first = ((item.get('attachments') or {}).get('data') or [{}])[0] or {}
            words = first.get('title') or first.get('description') or ''
    card = {
        'id': str(item.get('id') or ''),
        'url': str(link or ''),
        'text': re.sub(r'\s+', ' ', str(words or '')).strip()[:MAX_POST_TEXT],
        'image': str(picture or ''),
    }
    return {key: value for key, value in card.items() if value}


def _account_meta(account_id) -> dict:
    """The meta dict of a channel account; {} when it cannot be read."""
    try:
        import channel_accounts

        account = channel_accounts.get_account(str(account_id or '')) or {}
        return account.get('meta') or {}
    except Exception:
        return {}


def comment_mode(account_id: str) -> str:
    """Comment mode stored on a Messenger account; anything unknown falls back to the default."""
    chosen = str(_account_meta(account_id).get('comments') or '').strip()
    return chosen if chosen in COMMENT_MODES else COMMENT_MODE_DEFAULT


# main.py fills this in at start with its way of telling the owner something (bell, inbox,
# Telegram). It stays None in tests and stand-alone runs, where failures are only logged.
NOTIFY_OWNER = None
_PENDING_NOTICES: set = set()  # owner notices still running, referenced so they are not collected






# Set by `main` at start: how a channel tells the owner something (the bell, the inbox and the owner's Telegram).
# None in tests and stand-alone runs: nothing is told, the failure is still logged.
NOTIFY_OWNER = None
_OWNER_NOTES: set = set()     # notices in flight, held so the loop does not drop them


def private_reply_already_sent(r: dict) -> bool:
    """Meta refused a private reply because the comment already has its one: 10900, or (seen on Instagram) code -1
    with an "already replied" message in the account's language."""
    r = r if isinstance(r, dict) else {}
    err = str(r.get("error") or "").casefold()
    return (str(r.get("code") or "").strip() == "10900" or "already replied" in err or "already been replied" in err
            or "đã phản hồi" in err)


def private_reply_failed_notice(name: str, instagram: bool, page: str, error: str) -> str:
    """What the owner is told when a bot's private message to a commenter did not go out."""
    who = " ".join(str(name or "").split())[:60]
    where = ("Instagram" if instagram else "Facebook") + (f", {page}" if page else "")
    err = " ".join(str(error or "").split())[:200]
    return localefmt.chu(
        f"Bot chưa gửi được tin nhắn riêng cho {who or 'người bình luận'} dưới bình luận ({where}). Lỗi Meta: "
        f"{err or 'không rõ'}. Mở Hộp thư để nhắn riêng bằng tay nếu cần.",
        f"The bot could not send its private message to {who or 'the commenter'} under a comment ({where}). Meta "
        f"said: {err or 'unknown'}. Open the inbox to message them yourself if needed.")


def private_reply_on(account_id: str) -> bool:
    """Whether the owner allowed this Messenger account's bot one private message per commenter
    (`bot_private_reply`). Off by default."""
    return str(_account_meta(account_id).get('private_reply') or '').strip().lower() == 'on'


def record_private_reply(
    account_id: str,
    chat: str,
    comment_id: str,
    text: str,
    sent: dict,
    instagram: bool = False,
    name: str = '',
) -> int:
    """File a bot private reply in the inbox and return the id of the private chat (0 if none).

    Mirrors what the owner's "Message privately" stores (routes/conversations.py): the message
    in the private chat it starts (on Instagram under the `ig:` id the answer will arrive with),
    plus `private_sent` / `private_dm` on the comment. That chat keeps the bot's mode, so the
    bot answers when the person writes back."""
    import conversations

    sent = sent or {}
    comment = conversations.tin_theo_id(CHANNEL, account_id, chat, comment_id)
    thread = {}
    if comment:
        thread = conversations.chi_tiet(int(comment.get('conversation_id') or 0)) or {}
    recipient = str(sent.get('recipient_id') or '')
    private_chat = 0
    if recipient:
        page_name = thread.get('account_name') or ''
        event = {
            'channel': CHANNEL,
            'account_id': account_id,
            'account_name': page_name,
            'bot_id': thread.get('bot_id') or '',
            'sender_type': 'ai',
            'sender_name': page_name,
            'message_type': 'text',
            'text': text,
            'external_chat_id': f'ig:{recipient}' if instagram else recipient,
            'chat_type': 'private',
            'chat_title': str(
                comment.get('sender_name') or name or thread.get('customer_name') or ''
            ),
            'external_message_id': str(sent.get('message_id') or ''),
            'metadata': {
                'from_comment': comment_id,
                'from_comment_text': str(comment.get('text') or '')[:300],
                'from_comment_chat': int(thread.get('id') or 0) or None,
            },
        }
        stored = conversations.ghi_su_kien(event, dem_chua_doc=False)
        private_chat = int((stored or {}).get('conversation_id') or 0)
    if comment.get('id'):
        marks = {'private_sent': True, 'private_dm': private_chat or None}
        conversations.set_message_meta(int(comment['id']), marks)
    return private_chat


def instagram_of(account_id: str) -> dict:
    """Instagram account tied to a Messenger account, from its meta: {"id", "username", "on"}."""
    meta = _account_meta(account_id)
    ig_id = str(meta.get('ig_id') or '')
    return {
        'id': ig_id,
        'username': str(meta.get('ig_username') or ''),
        'on': bool(ig_id) and meta.get('instagram') != 'off',
    }


# Instagram account id -> the MessengerBot of the Page it is linked to.
_IG_REGISTRY: dict = {}


def _spawn(coro) -> None:
    asyncio.create_task(coro)


async def handle_webhook(payload: dict) -> int:
    """Hand a signature-checked webhook payload to the bots it concerns and return how many
    events were passed on. Read and delivery receipts are dropped. Echoes (the Page's own
    outgoing messages) and `standby` events (chats another app owns) are passed on too, so they
    can be filed with no bot answer."""
    kind = (payload or {}).get('object')
    if kind == IG_OBJECT:
        return _route_instagram(payload)
    if kind is not None and kind != 'page':
        return 0
    handed = 0
    for entry in (payload or {}).get('entry') or []:
        page_id = str(entry.get('id') or '')
        bot = _REGISTRY.get(page_id)
        direct = entry.get('messaging') or []
        held = entry.get('standby') or []  # chats owned elsewhere, see STANDBY_FIELD
        if bot is None:
            pending = _WAITING.get(page_id)
            if pending is not None:
                # The bot is on but cannot pass its start check yet. File its customers'
                # messages unanswered rather than lose them until it recovers.
                handed += _file_unanswered(pending, direct + held)
            elif direct or held:
                _log(f'[messenger] event for Page {page_id} but no bot runs for it')
            continue
        for change in entry.get('changes') or []:
            if (change or {}).get('field') != FEED_FIELD:
                continue
            comment = comment_event(change.get('value') or {}, page_id)
            if comment:
                _spawn(bot._safe_comment(comment))
                handed += 1
        tagged = [(event, False) for event in direct] + [(event, True) for event in held]
        for event, is_standby in tagged:
            message = event.get('message') or {}
            if message.get('is_echo'):
                # Sent by the Page: staff typing in the Page inbox, or the bot's own message.
                _spawn(bot._safe_staff(event))
                handed += 1
            elif message or event.get('postback'):
                _spawn(
                    bot._safe_event(event, standby=True) if is_standby else bot._safe_event(event)
                )
                handed += 1
            elif event.get('referral') and not is_standby:
                # Chat opened from an ad or an m.me link, nothing typed so far.
                bot._hold_referral(event)
    return handed


def _file_unanswered(bot, events) -> int:
    """Give a bot that is not running yet (`_WAITING`) its Page's messages to file without an
    answer, plus the Page's own sends (staff in the Page inbox). Returns the count handed over."""
    handed = 0
    for event in events:
        message = event.get('message') or {}
        if message.get('is_echo'):
            _spawn(bot._safe_staff(event))
        elif message or event.get('postback'):
            _spawn(bot._safe_event(event, filed_only=True))
        else:
            continue
        handed += 1
    return handed


def _route_instagram(payload: dict) -> int:
    """`object: "instagram"` payloads: one entry per Instagram account, served by its Page's bot."""
    handed = 0
    for entry in (payload or {}).get('entry') or []:
        ig_id = str(entry.get('id') or '')
        bot = _IG_REGISTRY.get(ig_id)
        if bot is None:
            if entry.get('messaging') or entry.get('changes'):
                _log(f'[messenger] Instagram event for {ig_id} but no bot runs for it')
            continue
        comment_changes = [
            c for c in entry.get('changes') or [] if (c or {}).get('field') == IG_COMMENT_FIELD
        ]
        for change in comment_changes:
            comment = ig_comment_event(change.get('value') or {}, ig_id)
            if comment:
                _spawn(bot._safe_comment(comment))
                handed += 1
        for event in entry.get('messaging') or []:
            message = event.get('message') or {}
            if message.get('is_echo') or message.get('is_deleted'):
                continue
            if message or event.get('postback'):
                _spawn(bot._safe_event(event, instagram=True))
                handed += 1
            elif event.get('referral'):
                bot._hold_referral(event)
    return handed


def _save_dir(download_dir, chat) -> Path:
    """Folder for downloaded files: the configured one (or what it returns for this chat)."""
    chosen = download_dir(chat) if callable(download_dir) else download_dir
    folder = Path(chosen) if chosen else Path('messenger-inbox')
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# File extension for the content types Meta commonly serves.
_EXT_BY_MIME = {
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/gif': '.gif',
    'image/webp': '.webp',
    'application/pdf': '.pdf',
}


def _missing_page_creds() -> str:
    return localefmt.chu(
        'thiếu Page id hoặc Page access token Messenger',
        'missing the Messenger Page id or Page access token',
    )


def _graph_error(body: dict, fallback: str) -> str:
    """Owner-readable text for the `error` object of a Graph answer."""
    problem = body.get('error') or {}
    return _explain_error(
        problem.get('code'), problem.get('message') or fallback, problem.get('error_subcode')
    )


class MessengerBot(HangLuot):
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
        creds = dict(token) if isinstance(token, dict) else split_credentials(token)
        self.page_id, self.token, self.app_secret = (
            str(creds.get(key) or '') for key in ('page_id', 'access_token', 'app_secret')
        )
        # The Page id doubles as the bot id; the username comes from Graph once started.
        self.bot_id, self.bot_username, self.account_id = self.page_id, '', ''
        self.chat_ids = parse_chat_ids(chat_id)
        self.giau_trang_thai = bool(giau_trang_thai)
        self.commands = list(commands or [])
        # Gateway callbacks. Messenger has no inline buttons, hence never a callback_fn.
        self.answer_fn, self.command_fn, self.callback_fn = answer_fn, command_fn, None
        self.precheck_fn, self.event_fn, self.stt_fn = precheck_fn, event_fn, stt_fn
        self.download_dir = download_dir
        # Run state, partly driven by HangLuot.
        self.status, self.last_error, self.loi_danh_tinh = 'off', '', ''
        self.doc_moi_tin_nhom = False
        self.last_inbound = 0.0
        self._task = self._client = None
        self._current, self._cho = {}, {}
        self._stop = False
        # Public answers under a Facebook comment tag the commenter (@[PSID]). Meta renders the
        # tag only for apps with Page Mentioning; once refused or shown raw, the Page stops tagging.
        self.mention_ok = True
        # Message ids already handled, as a set plus its insertion order for trimming.
        self._seen, self._seen_order = set(), deque()
        # Lookup caches, all keyed by Meta ids.
        self._names: dict = {}  # PSID (or "c" + commenter id) -> display name
        self._name_retry: dict = {}  # PSID -> no new name lookup before this time
        self._avatars: dict = {}  # PSID -> profile picture link (customer_avatar.py)
        self._posts: dict = {}  # post id -> post card
        self._referrals: dict = {}  # sender id -> raw referral waiting for their first message
        self.feed_on = False
        self.ig_id = self.ig_username = ''
        # Health notes shown on the bot card.
        self.delivery = DeliveryWatch()
        self.delivery_warning = self.standby_warning = self._subscribe_note = ''
        self.standby_at = self._delivery_check_at = 0.0

    def _http(self):
        """The bot's shared HTTP client, created on first use."""
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(60.0))
        return self._client

    # ---- Delivery health (see `DeliveryWatch`) ----------------------------------------------
    def _show_notes(self) -> None:
        """Rebuild the card's warning line (`loi_danh_tinh`) from the webhook subscription note
        and the delivery, standby and clock warnings."""
        pieces = (
            self._subscribe_note,
            self.delivery_warning,
            self.standby_warning,
            META_CLOCK.warning(),
        )
        self.loi_danh_tinh = ' '.join(p for p in pieces if p)

    def _count_page_send(self, psid) -> None:
        """The Page wrote to `psid` (echo, staff answer, bot send); run the inbox check when it is
        due. Dedicated bots only (`account_id`): the owner's own channel has no customers."""
        if not self.account_id:
            return
        try:
            now = time.time()
            watch = self.delivery
            watch.sent(psid, now)
            if watch.warned or now < self._delivery_check_at or not watch.suspects(now):
                return
            self._delivery_check_at = now + DELIVERY_CHECK_EVERY_S
            asyncio.get_running_loop().create_task(self._check_delivery())
        except Exception as e:  # noqa: BLE001 - never lose a message over a warning
            _log(f'[messenger delivery] {type(e).__name__}: {e}')

    def _count_customer_message(self, psid) -> None:
        if not self.account_id:
            return
        try:
            lifted = self.delivery.inbound(psid)
            if not (lifted and self.delivery_warning):
                return
            self.delivery_warning = ''
            self._show_notes()
            _log(
                f"[messenger] a customer's message reached Page {self.page_id}: "
                'delivery warning cleared'
            )
        except Exception as e:  # noqa: BLE001
            _log(f'[messenger delivery] {type(e).__name__}: {e}')

    def _absent_from_inbox(self, people: list) -> list:
        """Those of `people` with no customer message stored in the inbox at all. A restart wipes
        the watch, so the inbox separates someone who wrote earlier from someone never heard."""
        import conversations

        def unheard(psid) -> bool:
            return conversations.last_customer_message_at(CHANNEL, self.account_id, psid) is None

        return [psid for psid in people if unheard(psid)]

    async def _check_delivery(self, now=None) -> bool:
        """Raise the delivery warning when the signal holds and the inbox confirms it. Returns
        True when raised. Never raises."""
        try:
            now = time.time() if now is None else now
            watch = self.delivery
            people = watch.suspects(now)
            if watch.warned or not people:
                return False
            confirmed = await asyncio.to_thread(
                self._absent_from_inbox, people[:DELIVERY_MAX_CONFIRM]
            )
            # Someone may have written while the inbox was being asked.
            confirmed = [psid for psid in confirmed if psid not in watch.inbound_at]
            if watch.warned or len(confirmed) < DELIVERY_MIN_SILENT:
                return False
            watch.warn()
            count = len(confirmed)
            self.delivery_warning = localefmt.chu(
                f'Trong 24 giờ qua Page đã nhắn cho {count} người mà NAOSO chưa nhận được tin nào'
                ' của họ. Có thể Meta chỉ chuyển tin của người có vai trò trong app hoặc Page: xin'
                ' quyền nâng cao (Advanced Access) cho pages_messaging, xem hướng dẫn Messenger'
                ' phần 5.3.',
                f'In the last 24 hours the Page wrote to {count} people whose messages never'
                ' reached NAOSO Meta may be delivering only messages from people with a role on'
                ' the app or Page: request Advanced Access for pages_messaging, see part 5.3 of'
                ' the Messenger guide.',
            )
            self._show_notes()
            _log(
                f'[messenger] Page {self.page_id} wrote to {count} people never heard from: '
                'delivery warning set'
            )
            return True
        except Exception as e:  # noqa: BLE001
            _log(f'[messenger delivery] {type(e).__name__}: {e}')
            return False

    def _hold_referral(self, ev):
        """Hold on to a raw referral; the ad post is read once the person's message comes in,
        not inside the webhook."""
        sender = str((ev.get('sender') or {}).get('id') or '')
        referral = ev.get('referral') or {}
        if not (sender and isinstance(referral, dict) and referral_note(referral)):
            return
        if len(self._referrals) > MAX_REFERRALS:
            self._referrals.clear()
        self._referrals[sender] = referral

    # ---- Talking to Graph ---------------------------------------------------------------------
    def _token_query(self):
        return {'access_token': self.token}

    async def _post_json(self, client, path, payload):
        """POST to Graph. Rate limits and Meta's temporary send failures are retried after a
        pause: Meta refused the message, so a retry cannot deliver it twice. Every other failure
        is returned straight away."""
        url = f'{GRAPH}/{path}'
        attempt = 0
        while True:
            try:
                response = await client.post(url, json=payload, params=self._token_query())
            except Exception as e:
                return {'ok': False, 'error': f'{type(e).__name__}: {e}', 'net_error': True}
            META_CLOCK.note(response)
            try:
                body = response.json() or {}
            except Exception:
                body = {}
            if response.status_code < 300 and not body.get('error'):
                body['ok'] = True
                return body
            problem = body.get('error') or {}
            try:
                code = int(problem.get('code'))
            except (TypeError, ValueError):
                code = None
            transient = response.status_code == 429 or code in RETRY_CODES
            if not transient or attempt >= RETRIES:
                return {
                    'ok': False,
                    'code': problem.get('code') or response.status_code,
                    'error': _graph_error(body, f'HTTP {response.status_code}'),
                }
            attempt += 1
            await asyncio.sleep(2 * attempt)

    async def _undo_raw_mention(self, client, comment_id, text) -> None:
        """Meta posted a tagged reply but left `@[id]` as raw text (no Page Mentioning): put the
        plain text back and stop tagging on this Page. A failed read changes nothing, the reply
        is out already."""
        posted, _why = await self._graph_read(
            client, str(comment_id), {'fields': 'message,message_tags'}
        )
        raw_tag_left = '@[' in str((posted or {}).get('message') or '')
        if posted and not posted.get('message_tags') and raw_tag_left:
            self.mention_ok = False
            await self._post_json(client, str(comment_id), {'message': text})

    @staticmethod
    def _permission_hint(answer: dict, vietnamese: str, english: str) -> dict:
        """Replace the error of a refused comment reply (code 10 or 200) by what to grant."""
        code = str(answer.get('code'))
        if not answer.get('ok') and code in ('10', '200'):
            answer['error'] = localefmt.chu(f'{vietnamese} ({code})', f'{english} ({code})')
        return answer

    async def _send_one(self, client, to, text, mention=''):
        target = str(to)
        if target.startswith(IG_COMMENT_PREFIX):
            # Instagram only takes replies under a top-level comment, which the thread id is.
            answer = await self._post_json(client, f'{raw_chat_id(to)}/replies', {'message': text})
            return self._permission_hint(
                answer,
                'app chưa có quyền trả lời bình luận Instagram. Đăng nhập Facebook lại ở thẻ Kết'
                ' nối Meta, tick Instagram và cấp quyền instagram_manage_comments',
                'the app may not reply to Instagram comments yet. Log in with Facebook again on'
                ' the Meta card, tick Instagram and grant instagram_manage_comments',
            )
        if is_comment_chat(to):
            return await self._reply_to_comment(client, target, text, mention)
        recipient = raw_chat_id(to)
        on_instagram = target.startswith(IG_PREFIX)
        chat_files.remember_sent(CHANNEL, recipient, text)
        message = {'text': text}
        if not on_instagram:
            message['metadata'] = ECHO_TAG  # only Page chats; Instagram echoes are never read
        body = {'recipient': {'id': recipient}, 'messaging_type': 'RESPONSE', 'message': message}
        answer = await self._post_json(client, f'{self.page_id}/messages', body)
        delivered = bool(answer.get('ok'))
        chat_files.remember_id(CHANNEL, str(answer.get('message_id') or '') if delivered else '')
        if delivered and not on_instagram:
            self._count_page_send(recipient)
        return answer

    async def _reply_to_comment(self, client, chat, text, mention):
        """Post `text` as a reply in a Facebook comment thread, tagging `mention` when allowed."""
        path = f'{chat[len(COMMENT_PREFIX) :]}/comments'
        tag_allowed = (
            bool(mention)
            and str(mention).isdigit()
            and self.mention_ok
            and not str(text).lstrip().startswith('@[')
        )
        tag = f'@[{mention}] ' if tag_allowed else ''
        answer = await self._post_json(client, path, {'message': tag + text})
        if tag and answer.get('ok') and answer.get('id'):
            await self._undo_raw_mention(client, answer['id'], text)
        elif tag and not answer.get('ok') and not answer.get('net_error'):
            # The tagged version was refused: send it untagged and stop tagging on this Page.
            self.mention_ok = False
            answer = await self._post_json(client, path, {'message': text})
        return self._permission_hint(
            answer,
            'app chưa có quyền trả lời bình luận. Đăng nhập Facebook lại ở thẻ Messenger và cấp'
            ' quyền pages_manage_engagement',
            'the app may not reply to comments yet. Log in with Facebook again on the Messenger'
            ' card and grant pages_manage_engagement',
        )

    async def _send(self, client, chat, text, reply_markup=None, mention=''):
        if self.giau_trang_thai and not str(text or '').strip():
            return
        text = text or localefmt.chu('(không có nội dung)', '(no content)')
        # A dedicated bot's answer may come split into short messages by the Agent (bot_split):
        # each part is its own Messenger message, with a short pause in between. `_send_one`
        # remembers every part as the bot's own echo. Comment threads stay one reply (the turn
        # joined them already; this is the second safeguard).
        if self.giau_trang_thai:
            parts = bot_split.outgoing(text, bot_split.splits(CHANNEL, chat))
        else:
            parts = [text]
        limit = MAX_COMMENT if is_comment_chat(chat) else MAX_MSG
        tag_next = mention  # only the first piece of a comment answer names the commenter
        for index, part in enumerate(parts):
            if index:
                await asyncio.sleep(bot_split.PART_PAUSE_S)
            for piece in _chunks(md_to_plain(part), limit):
                answer = await self._send_one(client, chat, piece, mention=tag_next)
                tag_next = ''
                if not answer.get('ok'):
                    self.last_error = answer.get('error', '')
                    _log(f"[messenger send] {answer.get('error')}")
                    return

    async def send_text(self, chat, text, reply_comment=None):
        """`reply_comment` ({"id", "name"}) is set when the owner pressed Reply on one comment of
        a thread. On Facebook the answer goes under that comment (a reply to a reply still stays
        in the thread), falling back to the thread's top comment if Graph refuses. Instagram only
        replies under the top comment, so the answer opens with the person's @username, which
        Instagram turns into a mention."""
        text = md_to_plain(str(text or '').strip())
        if not text:
            return False, 'empty message'
        if not (self.token and self.page_id):
            return False, _missing_page_creds()
        reply_comment = reply_comment or {}
        under = str(reply_comment.get('id') or '') if is_comment_chat(chat) else ''
        if under and str(chat).startswith(IG_COMMENT_PREFIX):
            handle = str(reply_comment.get('name') or '').strip().lstrip('@')
            if handle and ' ' not in handle and not text.startswith('@'):
                text = f'@{handle} {text}'
            under = ''
        if under == raw_chat_id(chat):
            under = ''
        limit = MAX_COMMENT if is_comment_chat(chat) else MAX_MSG
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            for piece in _chunks(text, limit):
                answer = {}
                if under:
                    answer = await self._post_json(client, f'{under}/comments', {'message': piece})
                    if not answer.get('ok'):
                        _log(
                            f"[messenger] reply under comment {under} refused ({answer.get('code')}),"
                            ' answering under the thread'
                        )
                if not answer.get('ok'):
                    answer = await self._send_one(client, chat, piece)
                if not answer.get('ok'):
                    return False, answer.get('error', '')
        return True, ''

    async def send_file(self, path, caption='', chat=None):
        """Upload a file together with the message (multipart `filedata`). Returns (ok, error)."""
        chat = chat or (self.chat_ids[0] if self.chat_ids else '')
        if not chat:
            return False, 'no recipient'
        source = Path(str(path))
        try:
            if not source.is_file():
                return False, f'file not found: {path}'
            data = source.read_bytes()
        except Exception as e:
            return False, f'{type(e).__name__}: {e}'
        if len(data) > 25 * 1024 * 1024:
            return False, localefmt.chu(
                'file lớn hơn 25MB, Messenger không nhận',
                'file larger than 25MB, Messenger refuses it',
            )
        import mimetypes

        mime = mimetypes.guess_type(source.name)[0] or 'application/octet-stream'
        family = mime.split('/', 1)[0]
        kind = family if family in ('image', 'video', 'audio') else 'file'
        target = str(chat)
        if target.startswith(IG_COMMENT_PREFIX):
            return False, localefmt.chu(
                'bình luận Instagram chỉ nhận chữ', 'an Instagram comment takes text only'
            )
        if is_comment_chat(chat):
            root = target[len(COMMENT_PREFIX) :]
            return await self._comment_photo(root, source.name, data, mime, kind, caption)
        recipient = raw_chat_id(chat)
        chat_files.remember_sent(CHANNEL, recipient, kind='image' if kind == 'image' else 'file')
        attachment = {'attachment': {'type': kind, 'payload': {'is_reusable': False}}}
        if not target.startswith(IG_PREFIX):
            attachment['metadata'] = ECHO_TAG
        form = {
            'recipient': json.dumps({'id': recipient}),
            'messaging_type': 'RESPONSE',
            'message': json.dumps(attachment),
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            try:
                response = await client.post(
                    f'{GRAPH}/{self.page_id}/messages',
                    params=self._token_query(),
                    data=form,
                    files={'filedata': (source.name, data, mime)},
                )
                body = response.json() or {}
            except Exception as e:
                return False, f'{type(e).__name__}: {e}'
        if body.get('error') or not body.get('message_id'):
            return False, _graph_error(body, 'upload failed')
        if str(caption or '').strip():
            ok, err = await self.send_text(chat, caption)
            if not ok:
                return False, err
        return True, ''

    async def _comment_photo(self, root, name, data, mime, kind, caption=''):
        """Reply under a comment with one picture attached (`source`). Comments accept images
        and nothing else."""
        if kind != 'image':
            return False, localefmt.chu(
                'bình luận chỉ đính kèm được ảnh', 'a comment can only carry an image'
            )
        words = str(caption or '').strip()
        form = {'message': md_to_plain(words)[:MAX_COMMENT]} if words else {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            try:
                response = await client.post(
                    f'{GRAPH}/{root}/comments',
                    params=self._token_query(),
                    data=form,
                    files={'source': (name, data, mime)},
                )
                body = response.json() or {}
            except Exception as e:
                return False, f'{type(e).__name__}: {e}'
        if body.get('error') or not body.get('id'):
            return False, _graph_error(body, 'upload failed')
        return True, ''

    async def private_reply(self, comment_id, text) -> dict:
        """Send the author of comment `comment_id` one private Messenger message.

        This is Meta's Private Replies: the message shows up in the commenter's Messenger inbox
        from the Page although they never wrote to it. Only one per comment, only within 7 days
        of it; once the person answers it is a normal Messenger chat. Returns
        {"ok", "recipient_id", "message_id"} or {"ok": False, "error"}."""
        text = md_to_plain(str(text or '').strip())
        comment = str(comment_id or '').strip()
        if not (text and comment):
            return {
                'ok': False,
                'error': localefmt.chu('thiếu nội dung hoặc bình luận', 'missing text or comment'),
            }
        if not (self.token and self.page_id):
            return {'ok': False, 'error': _missing_page_creds()}
        body = text[:MAX_MSG]
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            answer = await self._post_json(
                client,
                f'{self.page_id}/messages',
                {'recipient': {'comment_id': comment}, 'message': {'text': body}},
            )
        if not answer.get('ok'):
            return {'ok': False, 'error': answer.get('error', ''), 'code': answer.get('code')}
        recipient = str(answer.get('recipient_id') or '')
        message_id = str(answer.get('message_id') or '')
        # The recipient id is only known now; remember the send so its echo is not taken for staff.
        chat_files.remember_sent(CHANNEL, recipient, body, message_id=message_id)
        # A commenter who never wrote to the Page is not a missing message (`DeliveryWatch`).
        try:
            self.delivery.exempt(recipient)
        except Exception:  # noqa: BLE001
            pass
        return {'ok': True, 'recipient_id': recipient, 'message_id': message_id}

    async def _sender_action(self, client, chat, action):
        """Send a sender action (mark_seen, typing_on, typing_off); failures are ignored. Comment
        threads have no typing indicator."""
        if is_comment_chat(chat):
            return
        body = {'recipient': {'id': raw_chat_id(chat)}, 'sender_action': action}
        await self._post_json(client, f'{self.page_id}/messages', body)

    def _signed_query(self, extra: dict) -> dict:
        """Query string for a Graph read with the Page token, signed with `appsecret_proof` when
        the app secret is known (like `whoami`)."""
        query = {**extra, 'access_token': self.token}
        if self.app_secret:
            query['appsecret_proof'] = appsecret_proof(self.token, self.app_secret)
        return query

    async def _graph_read(self, client, path: str, params: dict) -> tuple:
        """GET one Graph path with the Page token. Returns (data, "") or ({}, "<code>: <message>")
        for logging. The reason never holds the token: an exception is cut down to its type name,
        since its text can quote the URL."""
        try:
            response = await client.get(f'{GRAPH}/{path}', params=self._signed_query(params))
        except Exception as e:
            return {}, type(e).__name__
        META_CLOCK.note(response)
        try:
            body = response.json() or {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        status = response.status_code
        if not body.get('error') and status < 300:
            return body, ''
        problem = body.get('error') if isinstance(body.get('error'), dict) else {}
        code = str(problem.get('code') or status)
        if problem.get('error_subcode'):
            code += f"/{problem['error_subcode']}"
        message = str(problem.get('message') or f'HTTP {status}')[:200]
        return {}, f'{code}: {message}'

    def _trim_name_caches(self) -> None:
        for cache in (self._names, self._name_retry, self._avatars):
            if len(cache) > MAX_NAMES:
                cache.clear()

    async def _name_of(self, client, psid, instagram: bool = False) -> str:
        """Display name for a person; on Instagram the name, or else the @username.

        Tries the User Profile API first. On Messenger, when that fails or has no name (Meta
        denies it to many apps), falls back to the participants of the Page's conversation with
        the person, which only needs the Page's own permissions. Found names are cached; a miss
        is retried after NAME_RETRY_S, so a single refusal no longer leaves the person as a bare
        id until restart, and Graph is not queried for every message."""
        psid = str(psid or '')
        if not psid:
            return ''
        if psid in self._names:
            return self._names[psid]
        now = time.time()
        if self._name_retry.get(psid, 0) > now:
            return ''
        # `profile_pic` lets a bot look once at the person to address them right (customer_avatar.py).
        if instagram:
            fields = 'name,username,profile_pic'
        else:
            fields = 'first_name,last_name,name,profile_pic'
        profile, profile_err = await self._graph_read(client, psid, {'fields': fields})
        name = profile_name(profile)
        picture = str((profile or {}).get('profile_pic') or '')
        if picture.startswith('https://'):
            self._avatars[psid] = picture
        thread_err = ''
        if not (name or instagram) and self.page_id:
            threads, thread_err = await self._graph_read(
                client,
                f'{self.page_id}/conversations',
                {'user_id': psid, 'fields': 'participants'},
            )
            name = participant_name(threads, psid)
        self._trim_name_caches()
        if name:
            self._names[psid] = name
            self._name_retry.pop(psid, None)
            return name
        self._name_retry[psid] = now + NAME_RETRY_S
        detail = f"profile {profile_err or 'no name'}"
        if not instagram:
            detail += f"; conversations {thread_err or 'no participant'}"
        _log(
            f'[messenger] no display name for {psid} on Page {self.page_id}: {detail}'
            f'; next try in {NAME_RETRY_S // 60} min'
        )
        return ''

    # ---- Incoming messages ----------------------------------------------------------------------
    def _already_seen(self, mid) -> bool:
        key = str(mid or '')
        if not key:
            return False
        if key in self._seen:
            return True
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > MAX_DEDUPE:
            self._seen.discard(self._seen_order.popleft())
        return False

    async def _download(self, client, url) -> tuple:
        response = await client.get(url, timeout=httpx.Timeout(180.0), follow_redirects=True)
        response.raise_for_status()
        if len(response.content) > MAX_DOWNLOAD_MB * 1024 * 1024:
            raise RuntimeError(f'larger than {MAX_DOWNLOAD_MB}MB')
        mime = str(response.headers.get('content-type') or '').split(';')[0].strip()
        return response.content, mime

    async def _hear_voice(self, data) -> str:
        """A voice message as text for the bot, via the speech-to-text function."""
        if not self.stt_fn:
            return stt.loi_thanh_dong('thieu_key')
        try:
            heard = await self.stt_fn(data, f'messenger_{int(time.time())}.mp4')
        except Exception as e:
            heard = {
                'ok': False,
                'noi_voi_naota': stt.loi_thanh_dong('loi', f'{type(e).__name__}: {e}'),
            }
        if (heard or {}).get('ok'):
            return stt.khoi_thoai(heard.get('text'), 'Messenger')
        return (heard or {}).get('noi_voi_naota') or stt.loi_thanh_dong('loi')

    async def _attachment_text(self, client, att, chat, found=None) -> str:
        """Describe one attachment in words for the bot. `found`, if given, receives what the
        runtime deals with itself (`video_url`)."""
        kind = str(att.get('type') or '')
        payload = att.get('payload') or {}
        url = str(payload.get('url') or '')
        sticker = str(payload.get('sticker_id') or '')
        if sticker:
            # Stickers (the "like" button is one) carry a feeling, not a photo worth describing.
            if sticker in LIKE_STICKERS:
                return localefmt.chu('[Khách bấm thích (👍)]', '[The customer sent a like (👍)]')
            return localefmt.chu('[Khách gửi một sticker]', '[The customer sent a sticker]')
        if kind == 'story_mention':
            return localefmt.chu(
                f'[Khách nhắc tới tài khoản trong story của họ: {url}]',
                f'[The customer mentioned the account in their story: {url}]',
            )
        if kind == 'location':
            spot = payload.get('coordinates') or {}
            return f"[location: {spot.get('lat')}, {spot.get('long')}]"
        if kind == 'fallback' or not url:
            return str(att.get('title') or (url and f'[link: {url}]') or '').strip()
        if kind in ('video', 'reel', 'ig_reel'):
            # Watched by the runtime from `meta["video_url"]` (frames, speech with a key), as on Zalo.
            if found is not None and url.startswith('https://') and not found.get('video_url'):
                found['video_url'] = url
            return localefmt.chu(
                f'[Người dùng gửi một video qua Messenger: {url}]',
                f'[The user sent a video on Messenger: {url}]',
            )
        try:
            data, mime = await self._download(client, url)
        except Exception as e:
            inbound_media.log_failure('messenger', kind, e)
            return inbound_media.failed_note(kind, 'Messenger')
        if kind == 'audio':
            return await self._hear_voice(data)
        ext = _EXT_BY_MIME.get(mime, '')
        if not ext:
            guess = re.search(r'\.([A-Za-z0-9]{2,5})(?:\?|$)', url)
            ext = '.' + guess.group(1).lower() if guess else ''
        saved = _save_dir(self.download_dir, chat) / f'messenger_{int(time.time() * 1000)}{ext}'
        saved.write_bytes(data)
        if kind == 'image':
            return localefmt.chu(
                f'[Người dùng gửi ảnh qua Messenger, đã tải về: {saved}]',
                f'[The user sent an image on Messenger, downloaded to: {saved}]',
            )
        return localefmt.chu(
            f'[Người dùng gửi file qua Messenger, đã tải về: {saved}]',
            f'[The user sent a file on Messenger, downloaded to: {saved}]',
        )

    async def _where_from(self, client, ref, found=None) -> str:
        """The where-from line. A click-to-Messenger ad also yields a card (`ad_card_of`) in
        `found["ad"]`, and a dedicated bot then drops the line from the message: the inbox draws
        the card on top of the chat and the bot rereads the ad each turn
        (`chatbot_runtime.ad_context`). The owner's own Messenger channel has neither, so it keeps
        the line with the ad's words inside."""
        if not (isinstance(ref, dict) and ref):
            return ''
        card = await self._build_ad_card(client, ref) if is_ad_referral(ref) else {}
        if card and found is not None:
            found['ad'] = card
            if self.account_id:
                return ''
        return referral_note(ref, card)

    async def _event_text(self, client, ev, chat, found=None) -> str:
        postback = ev.get('postback')
        if postback:
            note = await self._where_from(client, postback.get('referral') or {}, found)
            label = str(postback.get('title') or postback.get('payload') or '').strip()
            return '\n'.join(x for x in (note, label) if x).strip()
        message = ev.get('message') or {}
        lines = []
        note = await self._where_from(client, message.get('referral') or {}, found)
        if note:
            lines.append(note)
        story = (message.get('reply_to') or {}).get('story') or {}
        if story:
            where = story.get('url') or story.get('id') or ''
            lines.append(
                localefmt.chu(
                    f'[Khách trả lời story của tài khoản: {where}]',
                    f"[The customer replied to the account's story: {where}]",
                )
            )
        for att in message.get('attachments') or []:
            described = await self._attachment_text(client, att, chat, found)
            if described:
                lines.append(described)
        typed = str(message.get('text') or '').strip()
        quick_reply = (message.get('quick_reply') or {}).get('payload')
        if typed:
            lines.append(typed)
        elif quick_reply and not lines:
            lines.append(str(quick_reply))
        return '\n'.join(lines).strip()

    async def _safe_event(
        self, ev, instagram: bool = False, standby: bool = False, filed_only: bool = False
    ):
        try:
            await self._on_event(ev, instagram=instagram, standby=standby, filed_only=filed_only)
        except Exception as e:
            _log(f'[messenger event] {type(e).__name__}: {e}')

    def _already_filed(self, chat, mid) -> bool:
        """Is this message in the inbox already? Meta re-delivered it after a restart emptied
        `_seen`, or `messenger_setup.inbound_check` caught it up. Never raises."""
        if not self.account_id or not mid:
            return False
        try:
            import conversations

            return bool(conversations.tin_theo_id(CHANNEL, self.account_id, chat, str(mid)))
        except Exception:  # noqa: BLE001
            return False

    def _flag_standby(self, now=None) -> None:
        """A customer message arrived as `standby`: tell the bot card another app owns some chats."""
        self.standby_at = time.time() if now is None else now
        self.standby_warning = localefmt.chu(
            'Có khách nhắn mà một app khác hoặc Hộp thư Trang đang giữ quyền trả lời. NAOSO vẫn'
            ' ghi tin vào Hộp thư nhưng bot không trả lời những chat đó. Muốn bot trả lời: trong'
            ' Meta Business Suite, Cài đặt, Tin nhắn nâng cao, chọn app của NAOSO là app nhận tin.',
            'A customer wrote in a chat another app or the Page inbox controls. NAOSO files the'
            ' messages in the inbox but the bot does not answer those chats. For the bot to'
            ' answer: in Meta Business Suite, Settings, Advanced messaging, make the NAOSO app'
            ' the one that receives messages.',
        )
        self._show_notes()

    async def _on_event(
        self, ev, instagram: bool = False, standby: bool = False, filed_only: bool = False
    ):
        message = ev.get('message') or {}
        mid = message.get('mid') or (ev.get('postback') or {}).get('mid') or ''
        if self._stop or self._already_seen(mid):
            return
        sender = str((ev.get('sender') or {}).get('id') or '')
        if not sender or sender in (self.page_id, self.ig_id):
            return
        if instagram:
            if not instagram_of(self.account_id).get('on'):
                return
            chat = IG_PREFIX + sender
        else:
            self._count_customer_message(sender)
            chat = sender
        if await asyncio.to_thread(self._already_filed, chat, mid):
            return
        # While this message is being prepared (photo downloading, voice being transcribed), a
        # turn collecting this chat waits for it, so a burst of messages gets a single answer.
        with self.arriving(chat):
            await self._receive(ev, message, mid, sender, chat, instagram, standby, filed_only)

    async def _arrived_late(self, client, ev, received_at: float) -> bool:
        """Did the webhook arrive LATE_REPLY_S after the customer wrote (Meta retrying while we
        were down)? Dedicated bots only: the owner's own channel still answers its owner late.
        The `timestamp` is Meta's clock, so arrival is shifted onto it with `META_CLOCK` (a server
        an hour fast made every message late). A "late" verdict without a recent clock reading
        takes one first, in case the clock was corrected meanwhile."""
        if not self.account_id:
            return False
        try:
            written_at = float(ev.get('timestamp') or 0) / 1000
        except (TypeError, ValueError):
            written_at = 0.0

        def looks_late() -> bool:
            delay = received_at - META_CLOCK.offset() - written_at
            return LATE_REPLY_S < delay < LATE_MAX_S

        if looks_late() and not META_CLOCK.fresh():
            await self._graph_read(client, self.page_id, {'fields': 'id'})
        return looks_late()

    def _base_meta(self, chat, name, sender, mid, msg, received_at) -> dict:
        return {
            'platform': 'messenger',
            'chat_id': chat,
            'chat_type': 'private',
            'chat_title': '',
            'user_name': name,
            'username': name,
            'user_id': chat,
            # Profile picture link that came with the name (customer_avatar.py), "" if none.
            'user_avatar': self._avatars.get(sender, ''),
            'message_id': mid,
            'bot_username': self.bot_username,
            'mentioned': False,
            'reply_to_bot': bool(msg.get('reply_to')),
            # Arrival time before any download: `chatbot_runtime.staff_yielding` uses it to tell
            # the Page's automatic reply to this message from a staff member's answer.
            'received_at': received_at,
        }

    async def _receive(
        self, ev, msg, mid, sender, chat, instagram, standby=False, filed_only=False
    ):
        """Handle one accepted customer message: sender's name, the text (attachments fetched or
        transcribed), then the turn. With `filed_only` the bot is not running yet (`_WAITING`),
        so the message is filed in the inbox and no turn runs."""
        received_at = self.last_inbound = time.time()
        client = self._http()
        late = await self._arrived_late(client, ev, received_at)
        if (filed_only or standby) and not self.account_id:
            return  # the owner's own channel has no inbox to file it in
        if standby:
            self._flag_standby(received_at)
        elif self.standby_warning and received_at - self.standby_at > DELIVERY_WINDOW_S:
            self.standby_warning = ''  # a whole day without a held chat: routing was switched back
        self._show_notes()  # also picks up the clock warning as readings arrive
        name = (
            await self._name_of(client, sender, True)
            if instagram
            else await self._name_of(client, sender)
        )
        meta = self._base_meta(chat, name, sender, mid, msg, received_at)
        if instagram:
            meta['instagram'] = True
        no_answer = standby or late or filed_only
        if self.chat_ids and chat not in self.chat_ids and not no_answer:
            refusal = localefmt.chu(
                'Bạn không có quyền dùng bot NAOSO này.',
                'You are not allowed to use this NAOSO bot.',
            )
            await self._send(client, chat, refusal)
            return
        found = {}
        text = await self._event_text(client, ev, chat, found)
        if not text:
            return
        if found.get('video_url'):
            meta['video_url'] = found['video_url']
        held_referral = self._referrals.pop(sender, None)
        if held_referral and not found.get('ad'):
            note = await self._where_from(client, held_referral, found)
            if note and note not in text:
                text = f'{note}\n{text}'
        if found.get('ad'):
            # Stored on the conversation: drawn on top of the chat, reread by the bot every turn.
            meta['ad'] = found['ad']
            meta['conversation_metadata'] = {'ad': found['ad']}
        if no_answer:
            # Filed without a turn: another app owns the chat, the message is hours old, or the
            # bot has not started yet.
            reason = 'standby' if standby else ('late' if late else 'not started')
            _log(
                f'[messenger] Page {self.page_id}: {reason} message from {sender} '
                'filed without a bot answer'
            )
            meta['log_only'] = True
            await self.answer_fn(text, meta, None)
            return
        await self._sender_action(client, chat, 'mark_seen')
        await self._dispatch(client, chat, text, meta)

    # ---- Messages the Page itself sent (staff in the Page inbox), 2026-11-18 -------------------
    async def _safe_staff(self, ev):
        try:
            await self._on_staff(ev)
        except Exception as e:
            _log(f'[messenger staff message] {type(e).__name__}: {e}')

    def _is_bot_echo(self, chat, msg, mid, text, kinds) -> bool:
        """Was this echo sent by the bot? Current sends carry `ECHO_TAG`; the remembered id, text
        or file kind covers sends made by an older version."""
        if str(msg.get('metadata') or '') == ECHO_TAG:
            return True
        if chat_files.is_own_echo(CHANNEL, chat, message_id=mid):
            return True
        if self._already_seen(f'out:{mid}' if mid else ''):
            return True
        if kinds:
            return any(chat_files.is_own_echo(CHANNEL, chat, kind=k) for k in kinds)
        return chat_files.is_own_echo(CHANNEL, chat, text=text)

    async def _save_staff_file(self, client, chat, att, kind, files, notes) -> None:
        """Download one file staff sent and add it to `files`, or a note to `notes` on failure."""
        kind_name = str(att.get('type') or '')
        url = str((att.get('payload') or {}).get('url') or '')
        try:
            data, mime = await self._download(client, url)
        except Exception as e:
            inbound_media.log_failure('messenger', kind_name, e)
            notes.append(inbound_media.failed_note(kind_name, 'Messenger'))
            return
        folder = _save_dir(self.download_dir, chat)
        named = re.search(r'/([^/?]+)\.([A-Za-z0-9]{2,5})(?:\?|$)', url)
        ext = _EXT_BY_MIME.get(mime, '')
        if not ext and named:
            ext = '.' + named.group(2).lower()
        saved = folder / f'messenger_staff_{int(time.time() * 1000)}{ext}'
        await asyncio.to_thread(saved.write_bytes, data)
        label = f'{named.group(1)}.{named.group(2)}' if named else ''
        label = label or ('photo' if kind == 'image' else 'file')
        files.append({'path': str(saved), 'kind': kind, 'name': label[:120]})

    async def _on_staff(self, ev):
        """Handle an echo (`message.is_echo`). The bot's own sends carry `ECHO_TAG` and are
        skipped (remembered ids and texts cover sends from older versions). Anything else is a
        person writing from the Page inbox; the words and files go to
        `event_fn("staff_sent", ...)`."""
        msg = ev.get('message') or {}
        mid = str(msg.get('mid') or '')
        chat = str((ev.get('recipient') or {}).get('id') or '')
        if self._stop or not chat or chat == self.page_id:
            return
        # Every Page send, the bot's included, tells the delivery watch who was written to.
        self._count_page_send(chat)
        if not self.event_fn:
            return
        text = str(msg.get('text') or '').strip()
        attachments = [a for a in msg.get('attachments') or [] if isinstance(a, dict)]
        kinds = ['image' if str(a.get('type') or '') == 'image' else 'file' for a in attachments]
        if self._is_bot_echo(chat, msg, mid, text, kinds):
            return
        client = self._http()
        files, notes = [], []
        for att, kind in zip(attachments, kinds):
            kind_name = str(att.get('type') or '')
            url = str((att.get('payload') or {}).get('url') or '')
            if url and kind_name in ('image', 'file'):
                await self._save_staff_file(client, chat, att, kind, files, notes)
            elif url:
                notes.append(f'[{kind_name}: {url}]')
            elif att.get('title'):
                notes.append(str(att.get('title')))
        lines = [n for n in notes if n]
        if text:
            lines.append(text)
        words = '\n'.join(lines).strip()
        if not (words or files):
            return
        # Auto replies, greetings and ad replies from the Page open a chat before the customer
        # writes, and it used to show as a bare PSID: send the customer's name along.
        try:
            customer = await self._name_of(client, chat)
        except Exception:  # noqa: BLE001 - the message matters more than the name
            customer = ''
        await self.event_fn(
            'staff_sent',
            {
                'chat_id': chat,
                'account_id': self.account_id,
                'message_id': mid,
                'text': words,
                'files': files,
                'platform': 'messenger',
                'ts': time.time(),
                'customer_name': customer,
            },
        )

    # ---- Page comments -------------------------------------------------------------------------
    async def _comment_author(self, client, com) -> str:
        """Name of a Facebook comment's author, asked from Graph when the webhook omitted it.
        Cached per person like Messenger names; "" if Graph refuses (the thread keeps its post
        name then)."""
        author = str(com.get('from_id') or '')
        cache_key = 'c' + author
        if author and self._names.get(cache_key):
            return self._names[cache_key]
        found, why = await self._graph_read(
            client, str(com.get('comment_id') or ''), {'fields': 'from{id,name}'}
        )
        sender = found.get('from') if isinstance(found.get('from'), dict) else {}
        name = str(sender.get('name') or '').strip()
        if not com.get('from_id') and sender.get('id'):
            author = com['from_id'] = str(sender['id'])
        is_page = str(author) == str(self.page_id)
        if name and author and not is_page:
            if len(self._names) > MAX_NAMES:
                self._names.clear()
            self._names['c' + author] = name
        elif why:
            _log(f'[messenger] comment author not readable: {why}')
        return '' if is_page else name

    async def _safe_comment(self, com):
        try:
            await self._on_comment(com)
        except Exception as e:
            _log(f'[messenger comment] {type(e).__name__}: {e}')

    def _cached_post(self, post_id) -> dict:
        """A cached post card still within POST_CARD_TTL, as a copy; {} otherwise."""
        hit = self._posts.get(post_id) if post_id else None
        if hit and time.time() - float(hit.get('at') or 0) < POST_CARD_TTL:
            return dict(hit)
        return {}

    def _cache_post(self, post_id, card) -> None:
        if len(self._posts) > MAX_POSTS:
            self._posts.clear()
        self._posts[post_id] = dict(card)

    async def _post_card(self, client, chat, post_id='', permalink='') -> dict:
        """The post under which comment thread `chat` sits: {id, url, text, image, at}, used for
        the card at the top of the thread and by the bot. {} when nothing could be read.

        Facebook: the post (id from the webhook, else derived from the comment id
        `<post>_<comment>`); if the token cannot read it, the comment's own link, which opens the
        post at that comment. Instagram: the comment's media. Cached per post, so a busy post
        costs one read."""
        chat = str(chat or '')
        on_instagram = chat.startswith(IG_COMMENT_PREFIX)
        root = chat[len(IG_COMMENT_PREFIX if on_instagram else COMMENT_PREFIX) :]
        if not root:
            return {}
        if on_instagram:
            found, _ = await self._graph_read(client, root, {'fields': IG_MEDIA_FIELDS})
            card = post_card_of(found.get('media') or {}, True)
        else:
            post = str(post_id or '') or post_id_of_comment(root, self.page_id)
            cached = self._cached_post(post)
            if cached:
                return cached
            card = await self._facebook_post(client, post)
            card['id'] = card.get('id') or post
            card['url'] = card.get('url') or str(permalink or '')
            if not card['url']:
                link, _ = await self._graph_read(client, root, {'fields': 'permalink_url'})
                card['url'] = str(link.get('permalink_url') or '')
            card = {key: value for key, value in card.items() if value}
        if not any(card.get(k) for k in ('url', 'text', 'image')):
            return {}
        card['at'] = time.time()
        if card.get('id') and not on_instagram:
            self._cache_post(card['id'], card)
        return card

    async def _facebook_post(self, client, pid: str) -> dict:
        """A Facebook Page post as a `post_card_of` card; {} without an id or when Graph refuses."""
        if not pid:
            return {}
        found, why = await self._graph_read(client, pid, {'fields': POST_FIELDS})
        if why:
            _log(f'[messenger] post {pid} not readable: {why}')
        return post_card_of(found)

    async def _build_ad_card(self, client, ref) -> dict:
        """`ad_card_of` with the ad's post fetched from Graph (cached with the comment cards, since
        many customers tap the same ad). A post Graph refuses (no pages_read_engagement) still
        gives a card from what the referral carries."""
        try:
            post_id = ad_post_id(ref, self.page_id)
            post = self._cached_post(post_id)
            if not post and post_id:
                post = await self._facebook_post(client, post_id)
                if post:
                    post['id'] = post.get('id') or post_id
                    post['at'] = time.time()
                    self._cache_post(post_id, post)
            return ad_card_of(ref, post, self.page_id)
        except Exception as e:  # noqa: BLE001 - never lose the customer's message over a card
            _log(f'[messenger ad card] {type(e).__name__}: {e}')
            return ad_card_of(ref, {}, self.page_id)

    async def _with_client(self, work):
        """Run `work(client)` on the bot's client, or on a short-lived one outside the webhook."""
        if self._client is not None:
            return await work(self._client)
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            return await work(client)

    async def ad_card(self, card: dict) -> dict:
        """Refresh a stored ad card from its post (picture links expire after a few days); the
        inbox calls this when the chat opens. {} if the post cannot be read, leaving the stored
        card untouched."""
        card = card if isinstance(card, dict) else {}
        post_id = str(card.get('id') or '')
        if not post_id:
            return {}
        post = await self._with_client(lambda client: self._facebook_post(client, post_id))
        if not post:
            return {}
        rebuilt_ref = {
            'source': 'ADS',
            'ad_id': card.get('ad_id') or '',
            'ref': card.get('ref') or '',
            'ads_context_data': {
                'ad_title': card.get('title') or '',
                'photo_url': card.get('image') or '',
            },
        }
        return ad_card_of(rebuilt_ref, {**post, 'id': post.get('id') or post_id}, self.page_id)

    async def post_card(self, chat, post_id='', permalink='') -> dict:
        """`_post_card` for callers outside the webhook (the inbox, for threads older than cards)."""
        return await self._with_client(
            lambda client: self._post_card(client, chat, post_id, permalink)
        )

    async def _on_comment(self, com):
        if self._stop or self._already_seen('c' + com['comment_id']):
            return
        mode = comment_mode(getattr(self, 'account_id', ''))
        if mode == 'off':
            return
        on_instagram = bool(com.get('instagram'))
        if on_instagram and not instagram_of(self.account_id).get('on'):
            return
        chat = (IG_COMMENT_PREFIX if on_instagram else COMMENT_PREFIX) + com['root_id']
        self.last_inbound = time.time()
        client = self._http()
        lines = []
        if com.get('photo'):
            picture = {'type': 'image', 'payload': {'url': com['photo']}}
            lines.append(await self._attachment_text(client, picture, chat))
        if com.get('video'):
            lines.append(
                localefmt.chu(
                    f"[Người dùng gắn một video vào bình luận: {com['video']}]",
                    f"[The user attached a video to the comment: {com['video']}]",
                )
            )
        if com.get('message'):
            lines.append(com['message'])
        text = '\n'.join(x for x in lines if x).strip()
        if not text:
            return
        if not (com.get('from_name') or on_instagram):
            # Threads are named after the customer. Some feed changes lack `from`, but the Page
            # token can still find out who wrote the comment.
            com['from_name'] = await self._comment_author(client, com)
        card = await self._post_card(client, chat, com.get('post_id', ''), com.get('permalink', ''))
        post_words = str(card.get('text') or '')
        private_ok = mode == 'reply' and private_reply_on(self.account_id)
        if on_instagram:
            title = localefmt.chu('Bình luận Instagram', 'Instagram comment')
        else:
            title = localefmt.chu('Bình luận', 'Comment')
        if post_words:
            title += ': ' + (post_words[:60] + '...' if len(post_words) > 60 else post_words)
        author = com.get('from_name', '')
        meta = {
            'platform': 'messenger',
            'chat_id': chat,
            'chat_type': 'private',
            'chat_title': title,
            'user_name': author,
            'username': author,
            'user_id': com.get('from_id') or chat,
            'message_id': com['comment_id'],
            'bot_username': self.bot_username,
            'mentioned': False,
            'reply_to_bot': False,
            'comment': True,
            'comment_id': com['comment_id'],
            'post_id': com.get('post_id', ''),
            # Read by the model, never shown in the inbox (`ghi_chu_dau` in chatbot_runtime).
            'ghi_chu_dau': comment_note(post_words, on_instagram, private_ok),
        }
        if private_ok:
            # Allows the runtime to hand the bot's `[PRIVATE_REPLY: ...]` to `_handle_turn`.
            meta['private_reply_allowed'] = True
        if card:
            # Stored on the conversation, not the message: the inbox draws the thread's card.
            meta['conversation_metadata'] = {'post': card}
        if on_instagram:
            meta['instagram'] = True
        if mode == 'inbox':
            # Inbox only: the answer function files the comment and says nothing.
            meta['log_only'] = True
            await self.answer_fn(text, meta, None)
            return
        await self._dispatch(client, chat, text, meta)

    # ---- A single turn ---------------------------------------------------------------------------
    async def _typing_loop(self, client, chat):
        while True:
            await asyncio.sleep(TYPING_EVERY)
            await self._sender_action(client, chat, 'typing_on')

    async def _ask_model(self, text, meta, progress):
        """The answer function's reply, or the error text when it fails. CancelledError passes."""
        try:
            return await self.answer_fn(text, meta, progress)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log(f'[messenger turn failed] {type(e).__name__}: {e}')
            from telegram_bot import CAU_LOI_NGUOI_THAT

            return CAU_LOI_NGUOI_THAT if self.giau_trang_thai else f'⚠ {type(e).__name__}: {e}'

    async def _handle_turn(self, client, chat, text, meta=None):
        tools_used = []
        started = time.monotonic()
        await self._sender_action(client, chat, 'typing_on')
        typing = asyncio.create_task(self._typing_loop(client, chat))

        async def progress(line):
            tool = ten_tool(line)
            if tool and tool not in tools_used:
                tools_used.append(tool)

        try:
            try:
                reply = await self._ask_model(text, meta, progress)
            except asyncio.CancelledError:
                return
            files, quiet, private_text = [], False, ''
            if isinstance(reply, dict):
                files = reply.get('files') or []
                quiet = bool(reply.get('im_lang'))
                private_text = str(reply.get('private_reply') or '').strip()
                reply = reply.get('text') or ''
            if private_text and (meta or {}).get('private_reply_allowed'):
                # Goes out BEFORE the public answer, which may ask the person to check their
                # messages; a failure also reaches the owner straight away.
                await self._send_private_reply(chat, meta, private_text)
            has_words = bool(str(reply or '').strip())
            if quiet and not has_words and not files:
                return
            if not self.giau_trang_thai:
                reply = with_trace(reply, tools_used, time.monotonic() - started)
            if str(reply or '').strip() or not files:
                await self._send(client, chat, reply, mention=self._commenter(chat, meta))
            for item in files:
                if isinstance(item, dict):
                    file_path, file_caption = item.get('path'), item.get('caption', '')
                else:
                    file_path, file_caption = item, ''
                ok, err = await self.send_file(file_path, file_caption, chat=chat)
                if not ok and not self.giau_trang_thai:
                    await self._send(client, chat, f'⚠ {Path(str(file_path)).name}: {err}')
        finally:
            typing.cancel()
            try:
                await self._sender_action(client, chat, 'typing_off')
            except Exception:
                pass

    @staticmethod
    def _commenter(chat, meta) -> str:
        """PSID to tag in a public answer under a Facebook comment; "" elsewhere. Instagram has its
        own @username rule (send_text) and private chats need no tag."""
        on_facebook_comment = is_comment_chat(chat) and not str(chat).startswith(IG_COMMENT_PREFIX)
        if not on_facebook_comment:
            return ''
        who = str((meta or {}).get('user_id') or '')
        return who if who.isdigit() else ''

    async def _send_private_reply(self, chat, meta, text) -> dict:
        """Send the bot's single private message to a commenter (`bot_private_reply`) ahead of the
        public answer.

        Filed like the owner's "Message privately" (routes/conversations.py): in the private chat
        it opens, which the person's answer will join, and as a mark on the comment so its
        "Message privately" button opens that chat. Unlike the owner's, the chat stays with the
        bot. When Meta says the comment had its private message already
        (`private_reply_already_sent`) nothing is said; any other failure is reported to the
        owner, who can still write from the inbox. Never raises."""
        meta = meta or {}
        comment = str(meta.get('comment_id') or '')
        if not (comment and is_comment_chat(chat)):
            return {'ok': False, 'error': 'not_comment'}
        try:
            result = await self.private_reply(comment, text)
        except Exception as e:  # noqa: BLE001
            result = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
        if result.get('ok'):
            return await self._file_private_reply(chat, meta, comment, text, result)
        if not private_reply_already_sent(result):
            _log(
                f"[messenger private reply] {comment}: {result.get('error') or result.get('code')}"
            )
            self._warn_owner_private_failed(chat, meta, result)
        return result

    def _page_label(self) -> str:
        try:
            import channel_accounts

            account = channel_accounts.get_account(str(self.account_id or '')) or {}
            return str(account.get('label') or '')
        except Exception:  # noqa: BLE001
            return ''

    def _warn_owner_private_failed(self, chat, meta, r) -> None:
        """Ring the owner's bell about a private message to a commenter that failed. When nothing
        is wired up (tests), it is only logged."""
        if NOTIFY_OWNER is None:
            return
        try:
            on_instagram = bool(meta.get('instagram')) or str(chat).startswith(IG_COMMENT_PREFIX)
            notice = private_reply_failed_notice(
                str(meta.get('user_name') or ''),
                on_instagram,
                self._page_label(),
                str(r.get('error') or r.get('code') or ''),
            )
            job = asyncio.get_running_loop().create_task(
                NOTIFY_OWNER(
                    '', notice, kind='system', label='Messenger', source='messenger-private-reply'
                )
            )
            _PENDING_NOTICES.add(job)
            job.add_done_callback(_PENDING_NOTICES.discard)
        except Exception as e:  # noqa: BLE001 - a notice must never break the turn
            _log(f'[messenger private reply notice] {type(e).__name__}: {e}')

    async def _file_private_reply(self, chat, meta, cid, text, r) -> dict:
        """File a sent private reply in the inbox (`record_private_reply`). Never raises."""
        if not self.account_id:
            return r
        on_instagram = bool(meta.get('instagram')) or chat.startswith(IG_COMMENT_PREFIX)
        try:
            await asyncio.to_thread(
                record_private_reply,
                self.account_id,
                chat,
                cid,
                text,
                r,
                on_instagram,
                str(meta.get('user_name') or ''),
            )
        except Exception as e:  # noqa: BLE001
            _log(f'[messenger private reply record] {type(e).__name__}: {e}')
        return r

    # ---- Lifecycle -----------------------------------------------------------------------------
    def _subscription_note(self, sub: dict) -> str:
        """Card warning when the Page could not be subscribed to the webhook automatically."""
        if sub.get('ok'):
            return ''
        why = sub.get('error', '')
        return localefmt.chu(
            f'NAOSO chưa tự gắn được Page vào webhook ({why}). Nếu Page đã được gắn tay trong app'
            ' Meta (Messenger, Webhooks, Add Subscriptions) thì bot vẫn nghe; chưa thì gắn tay ở đó.',
            f'NAOSO could not subscribe the Page to the webhook ({why}). If the Page was subscribed'
            ' by hand in the Meta app (Messenger, Webhooks, Add Subscriptions) the bot still hears;'
            ' otherwise subscribe it there.',
        )

    async def _check_and_subscribe(self) -> tuple:
        """One start attempt: who the Page is, then the webhook subscription. (info, sub)."""
        sub = {'ok': True}
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            info = await whoami(client, self.page_id, self.token, self.app_secret)
            if info.get('ok'):
                sub = await subscribe_page(client, self.page_id, self.token)
        return info, sub

    def _register(self) -> None:
        previous = _REGISTRY.get(self.page_id)
        if previous is not None and previous is not self:
            _log(
                f'[messenger] Page {self.page_id} was served by another bot; '
                'the newest one takes over'
            )
        _REGISTRY[self.page_id] = self
        # Events of the linked Instagram account arrive under that account's own id.
        linked = instagram_of(self.account_id)
        self.ig_id = linked.get('id', '')
        self.ig_username = linked.get('username', '')
        if self.ig_id:
            _IG_REGISTRY[self.ig_id] = self

    def _unregister(self) -> None:
        if _REGISTRY.get(self.page_id) is self:
            _REGISTRY.pop(self.page_id, None)
        if self.ig_id and _IG_REGISTRY.get(self.ig_id) is self:
            _IG_REGISTRY.pop(self.ig_id, None)

    async def _watch(self):
        """Nothing to keep open, since Meta pushes. Validate the credentials, make sure the Page
        delivers to this app, then stay registered until stopped."""
        if not (self.token and self.page_id and self.app_secret):
            # With no app secret every webhook POST fails the signature check (401) while the
            # bot looks healthy and hears nothing, so refuse to start at all.
            self.status = 'error'
            self.last_error = localefmt.chu(
                'Thiếu Page id, Page access token hoặc App secret.',
                'Missing the Page id, Page access token or App secret.',
            )
            return
        failures = 0
        while True:
            info, sub = await self._check_and_subscribe()
            if info.get('ok'):
                break
            self.status = 'error'
            self.last_error = self.loi_danh_tinh = info.get('error', '')
            if info.get('config'):
                return  # an App secret of a different app: only the owner can fix it, saving restarts
            # Meta briefly out of reach at start (a reboot before the network came up) used to
            # leave the Page without a bot until the next restart, every customer message lost
            # while the bot showed as on. Same after a Meta error (rate limit, passing
            # restriction). So keep retrying, staying at the longest step at the end, and file
            # the Page's messages meanwhile (`_WAITING`).
            pause = START_RETRY_S[min(failures, len(START_RETRY_S) - 1)]
            failures += 1
            _WAITING[self.page_id] = self
            _log(
                f'[messenger] Page {self.page_id}: start check failed ({self.last_error}), '
                f'trying again in {pause}s'
            )
            await asyncio.sleep(pause)
            if self._stop:
                return
        if _WAITING.get(self.page_id) is self:
            del _WAITING[self.page_id]
        # Subscribing needs pages_manage_metadata, which plenty of Page tokens lack. A Page
        # subscribed by hand in the Meta app still delivers, so this is only a warning.
        self._subscribe_note = self._subscription_note(sub)
        self._show_notes()
        self.bot_username = info.get('username', '')
        # Store the Page's real name on the account so the card shows it rather than the numeric
        # id (Pages added by pasting a token only had the id). Follows renames on Facebook too.
        try:
            import channel_accounts

            channel_accounts.ghi_ten_that(str(self.account_id or ''), info.get('bot_name', ''))
        except Exception as e:
            _log(f'[messenger] could not store the Page name: {e}')
        self.feed_on = bool(sub.get('feed'))
        self._register()
        self.status = 'polling'
        self.last_error = ''
        asyncio.create_task(self._safe_backfill())
        try:
            while not self._stop:
                await asyncio.sleep(3600)
        finally:
            self._unregister()

    async def backfill_names(self, client=None, limit: int = 150) -> int:
        """Put names on the chats this Page's inbox shows as a bare PSID: chats the Page opened
        with an auto reply or greeting before the customer wrote, and customers whose lookup
        failed. Runs once at start with a short pause between lookups so Graph is not flooded;
        misses are retried later through `_name_of`'s cool-down. Returns how many got named."""
        if not self.account_id:
            return 0
        try:
            import conversations

            nameless = await asyncio.to_thread(
                conversations.nameless_customers, CHANNEL, self.account_id, limit
            )
        except Exception as e:  # noqa: BLE001
            _log(f'[messenger backfill] {type(e).__name__}: {e}')
            return 0
        named = 0
        borrowed = client is not None
        http = client if borrowed else httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        try:
            for psid in nameless:
                if self._stop:
                    break
                name = await self._name_of(http, psid)
                if name:
                    saved = await asyncio.to_thread(
                        conversations.set_customer_name, CHANNEL, self.account_id, psid, name
                    )
                    named += 1 if saved else 0
                await asyncio.sleep(BACKFILL_PAUSE_S)
        finally:
            if not borrowed:
                await http.aclose()
        if nameless:
            _log(
                f'[messenger] named {named} of {len(nameless)} chats shown as a bare id '
                f'on Page {self.page_id}'
            )
        return named

    async def _safe_backfill(self):
        try:
            await self.backfill_names()
        except Exception as e:  # noqa: BLE001 - naming old chats must never stop the bot
            _log(f'[messenger backfill] {type(e).__name__}: {e}')

    def start(self):
        self._stop = False
        self.status = 'starting'
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._watch())

    def stop(self):
        self._stop = True
        self.status = 'stopped'
        self._unregister()
        if _WAITING.get(self.page_id) is self:
            del _WAITING[self.page_id]
        for running in list(self._current.values()):
            if running and not running.done():
                running.cancel()
        self._current.clear()
        self._cho.clear()
        if self._task:
            self._task.cancel()
            self._task = None
        client, self._client = self._client, None
        if client:
            try:
                asyncio.get_event_loop().create_task(client.aclose())
            except Exception:
                pass


def appsecret_proof(token: str, app_secret: str) -> str:
    """The `appsecret_proof` Graph expects: HMAC-SHA256 of the token, keyed with the app secret."""
    digest = hmac.new(str(app_secret).encode(), str(token).encode(), hashlib.sha256)
    return digest.hexdigest()


async def whoami(client, page_id, token, app_secret: str = '') -> dict:
    """Ask Graph which Page the token belongs to: {"ok", "username", "bot_name"} or
    {"ok": False, "error"}.

    Given `app_secret`, the request carries `appsecret_proof`, and Graph checks it whenever it
    is present. A secret from a different app than the token's therefore fails here, when
    connecting, rather than quietly failing every webhook signature afterwards."""
    query = {'fields': 'id,name', 'access_token': token}
    if app_secret:
        query['appsecret_proof'] = appsecret_proof(token, app_secret)
    try:
        response = await client.get(f'{GRAPH}/{page_id}', params=query)
        META_CLOCK.note(response)
        body = response.json() or {}
    except Exception as e:
        return {
            'ok': False,
            'net': True,
            'error': localefmt.chu(f'Không nối được Meta: {e}', f'Could not reach Meta: {e}'),
        }
    if not body.get('error') and str(body.get('id') or '') == str(page_id):
        return {
            'ok': True,
            'username': str(body.get('id') or ''),
            'bot_name': str(body.get('name') or ''),
        }
    problem = body.get('error') or {}
    if 'appsecret_proof' in str(problem.get('message') or ''):
        return {
            'ok': False,
            'config': True,
            'error': localefmt.chu(
                'App secret không khớp với app đã tạo Page access token này. Lấy lại App secret'
                ' ở App settings, Basic của ĐÚNG app đó.',
                'The App secret does not belong to the app this Page access token was made in.'
                ' Copy the App secret again from App settings, Basic of THAT app.',
            ),
        }
    return {'ok': False, 'error': _graph_error(body, 'invalid credentials')}


async def _subscription_call(send, fallback: str) -> dict:
    """Run one `subscribed_apps` request; {"ok": True} or {"ok": False, "error"}."""
    try:
        response = await send()
        body = response.json() or {}
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    if body.get('error') or not body.get('success'):
        return {'ok': False, 'error': _graph_error(body, fallback)}
    return {'ok': True}


async def _subscribe(client, page_id, token, fields) -> dict:
    return await _subscription_call(
        lambda: client.post(
            f'{GRAPH}/{page_id}/subscribed_apps',
            params={'subscribed_fields': fields, 'access_token': token},
        ),
        'subscribe failed',
    )


async def subscribe_page(client, page_id, token) -> dict:
    """Have the Page deliver `messages` and `messaging_postbacks` to this app's webhook, plus
    `feed` for comments and `standby` for chats another app owns. Returns {"ok", "feed", "error"}.

    Without it the webhook exists but the Page never calls it, and the bot looks fine while
    hearing nothing. Repeating it does no harm. `feed` needs permissions older tokens may lack,
    and Meta then rejects the whole request, so the field sets are tried richest first and
    trimmed on failure: comments are never worth losing messages over."""
    messaging = f'{SUBSCRIBED_FIELDS},{ECHO_FIELD}'
    with_referrals = f'{messaging},{REFERRAL_FIELD}'
    full = f'{with_referrals},{STANDBY_FIELD},{FEED_FIELD}'
    answer = await _subscribe(client, page_id, token, full)
    if answer.get('ok'):
        return {'ok': True, 'feed': True}
    feed_error = answer.get('error', '')
    fallbacks = (
        f'{with_referrals},{STANDBY_FIELD}',
        with_referrals,
        messaging,
        SUBSCRIBED_FIELDS,
    )
    for fields in fallbacks:
        answer = await _subscribe(client, page_id, token, fields)
        if answer.get('ok'):
            return {'ok': True, 'feed': False, 'feed_error': feed_error}
    return {'ok': False, 'feed': False, 'error': answer.get('error', '')}


async def unsubscribe_page(client, page_id, token) -> dict:
    """Stop the Page from calling this app's webhook (Disconnect). Best effort: a dead token
    cannot unsubscribe, and NAOSO drops the Page regardless."""
    return await _subscription_call(
        lambda: client.delete(f'{GRAPH}/{page_id}/subscribed_apps', params={'access_token': token}),
        'unsubscribe failed',
    )


# Meta error codes the owner can do something about, as (Vietnamese, English).
# Reference: https://developers.facebook.com/docs/messenger-platform/error-codes
_OUTSIDE_24H = (
    'đã quá 24 giờ kể từ tin cuối người này nhắn cho Page, Messenger không cho trả lời tự do'
    ' nữa. Người đó nhắn lại là mở lại cửa sổ 24 giờ',
    'more than 24 hours since this person last wrote to the Page, so Messenger no longer'
    ' allows a free reply. The window reopens when they write again',
)
# Code 200 also comes back when Meta blocked the app outright, or cut it off from the account
# that connected the Page. Neither means development mode, so they are recognised by subcode or
# by Meta's wording before the bare code is looked at.
_APP_BLOCKED = (
    'Meta đã hạn chế hoặc chặn app này, nên mọi Page dùng app đều không nhận, không gửi được'
    ' tin. Vào Meta for Developers (developers.facebook.com), mở app, xem các cảnh báo của app'
    ' và làm theo để gỡ chặn',
    'Meta has restricted or blocked this app, so no Page on it can receive or send messages.'
    ' Open the app in Meta for Developers (developers.facebook.com), check its alerts and'
    ' follow them to lift the block',
)
_APP_CUT_OFF = (
    'Facebook không cho app này làm thay tài khoản đã kết nối Page nữa (tài khoản đó đã gỡ'
    ' app, hoặc không còn quyền trong app). Kết nối lại Page là dùng tiếp được',
    'Facebook no longer lets this app act for the account that connected the Page (that'
    ' account removed the app or lost its role on it). Connect the Page again to keep using it',
)
_ERRORS_BY_WORDING = (
    ('api access blocked', _APP_BLOCKED),
    ('cannot call api for app', _APP_CUT_OFF),
)
_KNOWN_CODES = {
    5258005: _APP_BLOCKED,
    1545041: _OUTSIDE_24H,
    2018278: _OUTSIDE_24H,
    551: (
        'người này hiện không nhận được tin (đã chặn Page hoặc tài khoản không còn)',
        'this person cannot receive messages right now (blocked the Page or the account is gone)',
    ),
    190: (
        'Page access token hết hạn hoặc sai. Tạo lại token cho Page trong app Meta rồi dán lại',
        'the Page access token expired or is wrong. Generate a new one for the Page in the Meta'
        ' app and paste it again',
    ),
    200: (
        'app chưa có quyền nhắn tin cho người ngoài. Khi app còn ở chế độ phát triển, chỉ người'
        ' có vai trò trong app (admin, developer, tester) nhận được trả lời: chuyển app sang'
        ' Live, vẫn bị thì nộp xét duyệt pages_messaging',
        'the app may not message people outside it yet. While the app is in development mode'
        ' only people with a role on it (admin, developer, tester) get replies: switch the app'
        ' to Live, and if it persists submit pages_messaging for App Review',
    ),
    10: (
        'app chưa đủ quyền cho việc này (thường là chưa qua xét duyệt pages_messaging, hoặc'
        ' ngoài cửa sổ 24 giờ)',
        'the app lacks permission for this (usually pages_messaging not approved yet, or outside'
        ' the 24-hour window)',
    ),
    100: (
        'tham số sai, thường là Page id không đúng với token',
        'invalid parameter, usually a Page id that does not match the token',
    ),
    10900: (
        'bình luận này đã được nhắn riêng một lần rồi, Messenger chỉ cho nhắn riêng một lần mỗi'
        ' bình luận. Khách trả lời tin đó thì tiếp tục trò chuyện trong hội thoại Messenger',
        'this comment already got its one private message, Messenger allows one per comment.'
        ' When the person answers it, carry on in the Messenger chat',
    ),
    10903: (
        'bình luận này không nhắn riêng được nữa (quá 7 ngày, hoặc đã bị xoá hay ẩn)',
        'this comment can no longer get a private message (older than 7 days, or deleted or'
        ' hidden)',
    ),
    613: (
        'vượt hạn mức gửi của Messenger, thử lại sau',
        'Messenger rate limit reached, try again later',
    ),
    1200: (
        'Messenger tạm thời không gửi được, thử lại sau',
        'Messenger could not send for now, try again later',
    ),
}


def _explain_error(code, fallback='', subcode=None) -> str:
    """Owner-readable explanation of a Meta error, falling back to Meta's own message."""
    lowered = str(fallback or '').lower()
    suffix = f' ({code})' if code else ''
    for phrase, (vietnamese, english) in _ERRORS_BY_WORDING:
        if phrase in lowered:
            return localefmt.chu(vietnamese + suffix, english + suffix)
    for candidate in (subcode, code):
        try:
            number = int(candidate)
        except Exception:
            continue
        known = _KNOWN_CODES.get(number)
        if known:
            return localefmt.chu(f'{known[0]} ({number})', f'{known[1]} ({number})')
    return f"{fallback or 'error'}{suffix}"
