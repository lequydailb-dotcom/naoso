"""Customer inbox API (the Chatbot page): reads the `conversations` store for the conversation list.

What lives here: the list of chats and their messages, read/unread marks, the `mode` switch that lets a
person take a chat over from its bot and hand it back (the bot side of that is in `chatbot_runtime`),
and the owner's own replies, sent from Naota through whatever the chat's channel can do (the
`channels` registry).

Channels and channel accounts have their own API in `routes/channels.py`. The two older paths
`/conversations/channels` and `/conversations/zalo/{id}/watch` remain as aliases so old bookmarks work.

Auth is main.py's `_auth_guard`, like every other route (session cookie or API token). Nothing here
imports main: whatever is needed from it arrives through `deps`.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

import channel_accounts
import channels
import chatbot_store
import conversations
import inbox_state
import localefmt
import morning_report
import routes.channels as channels_routes

router = APIRouter()
# Streamed A.I. reply tasks still at work. A reference is held here so that a page navigating away
# cannot let the garbage collector drop a task halfway.
_AI_REPLY_JOBS: set = set()


@dataclass
class ConversationsDeps:
    # Live status of one bot (chatbot_runtime.status), so the Channels part can say whether it runs.
    bot_status: Callable[[str], dict]
    # The owner asks the bot to answer from the inbox: `manual_answer(conv, msgs, draft)` runs the
    # Agent and `manual_done(conv, msgs, text, meta)` records and teaches once it went out. They come
    # in as deps because a route never imports chatbot_runtime directly.
    manual_answer: Callable = None
    manual_done: Callable = None
    # `brain_root(brain) -> str`: a brain's root folder. `/conversations/{id}/media` needs it to serve
    # the pictures and files a channel downloaded into the bot's brain; without it that path is a 404.
    brain_root: Callable = None
    # Chatbot v5 approval queue of a bot (`pending(bot_id) -> [{chat_id, ...}]`) and removing one chat
    # from it (`drop_pending(bot_id, chat_id)`), for the inbox's "someone called the A.I. here".
    pending: Callable = None
    drop_pending: Callable = None
    # `manual_meta(conv, last) -> meta`: turn meta of a stored chat, to log a sent draft as the bot's words.
    manual_meta: Callable = None
    # `learn_owner(conv, msgs, sent, instruction, draft) -> {"learned", "path", "reason"}`
    # (2026-11-19): a draft the owner ordered or rewrote joins the Agent's knowledge once it is sent
    # (`chatbot_runtime.learn_from_owner`). It blocks.
    learn_owner: Callable = None
    # `order_draft_ask(prompt) -> text` (12/12/2026): one text-only, tool-free turn of the background
    # model that fills a draft order from a chat (order_draft.py). Absent: "draft order" answers 503.
    order_draft_ask: Callable = None
    # `pos_specs(brain) -> [spec]` and `pos_call(brain, tool, args) -> text` (13/12/2026): a brain's hub
    # tools at the owner's level and one direct call of one, so an approved draft order reaches the POS
    # (order_push.py). Absent: "Đẩy sang POS" reports that no POS is connected.
    pos_specs: Callable = None
    pos_call: Callable = None


# Customer pictures and files are served only from the two folders the channels download into:
# `inbox/` (Telegram, Zalo Bot, Slack, WhatsApp, Messenger, Discord and Lark write `inbox/khach`)
# and `attachments/` (pictures a personal Zalo bot fetched to look at). No other note of the brain.
_MEDIA_FOLDERS = ('inbox', 'attachments')
# Kinds a browser can show in place; everything else is offered as a download.
_INLINE_SUFFIXES = (
    '.png',
    '.jpg',
    '.jpeg',
    '.gif',
    '.webp',
    '.bmp',
    '.heic',
    '.mp4',
    '.webm',
    '.mp3',
    '.ogg',
    '.m4a',
    '.wav',
    '.opus',
    '.pdf',
)

_DEPS: 'ConversationsDeps' = None  # type: ignore

# Once the owner leaves a group, the platform posts "X left the group" there shortly after. That
# notice, and anything else in those minutes, must not bring back the chat the leave just removed.
LEAVE_QUIET_S = 120

# What the owner sends from the inbox (+ button) is kept on disk, one folder per chat, so the chat can
# show it the way it shows a customer's photo; /conversations/<id>/media serves it.
SENT_DIR_NAME = 'inbox_sent'
MAX_SENT_FILE = 25 * 1024 * 1024  # Messenger's cap, the smallest among channels that carry files
_IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')
MAX_CAPTION = 1000  # words travelling with a sent file

# Chats whose post or ad card is being fetched right now, and when a fetch last came back empty.
_POST_FILLING: set = set()
_POST_MISSED: dict = {}
POST_RETRY_S = 3600

_COMMENT_PREFIXES = ('cmt:', 'igc:')
_TRUTHY_WORDS = ('1', 'true', 'on')


def _no_such_chat_text() -> str:
    return localefmt.chu('không có hội thoại nào id đó', 'no conversation with that id')


def _not_found(message: str = ''):
    return JSONResponse({'ok': False, 'error': message or _no_such_chat_text()}, status_code=404)


def _failure(code: str, vi: str, en: str) -> dict:
    return {'ok': False, 'code': code, 'error': localefmt.chu(vi, en)}


def _not_sent_text() -> str:
    return localefmt.chu('không gửi được', 'could not send')


def _switched_on(value) -> bool:
    """A form flag that is on unless it says 0, false or nothing at all."""
    return str(value).strip().lower() not in ('0', 'false', '')


def _raw_account_id(chat: dict) -> str:
    """The channel account id with its `<channel>:` prefix taken off."""
    key = str(chat.get('channel_account_id') or '')
    if ':' not in key:
        return key
    return key.split(':', 1)[1]


def _is_comment_thread(chat: dict) -> bool:
    """A Facebook or Instagram comment thread (the only chats with comments and private replies)."""
    return chat.get('channel') == 'messenger' and str(
        chat.get('external_chat_id') or ''
    ).startswith(_COMMENT_PREFIXES)


def _sent_dir(conv_id: int) -> Path:
    from config import STATE_DIR

    return Path(STATE_DIR) / SENT_DIR_NAME / str(int(conv_id))


def _store_sent_file(dest: Path, data: bytes) -> None:
    """Put one sent file in its chat's folder. It touches the disk, so the route calls it off the loop."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def _safe_name(name: str) -> str:
    """The file name the customer will see, without folders or characters a file system rejects."""
    bare = Path(str(name or '').replace('\\', '/')).name.strip()
    kept = ''.join(ch for ch in bare if ord(ch) >= 32 and ch not in '<>:"|?*')
    return kept.strip(' .')[:120] or 'file'


def is_image_name(name: str) -> bool:
    return Path(str(name or '')).suffix.lower() in _IMAGE_SUFFIXES


def file_refusal(c: dict, name: str) -> Optional[dict]:
    """The reason chat `c` cannot take the file `name`, checked before anything is stored or sent;
    None when it can.

    Facebook comments take a picture only, Instagram comments no file at all, and the channel itself has
    to carry files (`channels.can_send_file`). The inbox route and the `inbox_reply` tool both use it;
    the tool runs it on every file before sending any."""
    channel = str(c.get('channel') or '')
    chat_id = str(c.get('external_chat_id') or '')
    text_only = chat_id.startswith('igc:') or (
        chat_id.startswith('cmt:') and not is_image_name(name)
    )
    if text_only:
        return _failure(
            'comment_text_only',
            'Bình luận Instagram chỉ nhận chữ, bình luận Facebook chỉ nhận ảnh',
            'An Instagram comment takes text only, a Facebook comment an image only',
        )
    if channels.can_send_file(channel):
        return None
    label = channels.nhan_giao_dien(channel)
    return _failure(
        'unsupported',
        f'{label} chưa gửi được ảnh hay file từ Naota',
        f'{label} cannot send images or files from Naota yet',
    )


def _card_fetch_allowed(conv_id: int, now: float) -> bool:
    """No fetch already running for this chat, and none came back empty in the last retry window."""
    if not conv_id or conv_id in _POST_FILLING:
        return False
    return now - _POST_MISSED.get(conv_id, 0) >= POST_RETRY_S


def _post_card_due(c: dict, now: Optional[float] = None) -> bool:
    """True for a Facebook or Instagram comment thread whose post card is missing or old enough for its
    picture link to have expired, unless a fetch is running or came back empty within the hour."""
    import messenger_bot

    chat_id = str(c.get('external_chat_id') or '')
    prefixes = (messenger_bot.COMMENT_PREFIX, messenger_bot.IG_COMMENT_PREFIX)
    if c.get('channel') != 'messenger' or not chat_id.startswith(prefixes):
        return False
    moment = time.time() if now is None else now
    if not _card_fetch_allowed(int(c.get('id') or 0), moment):
        return False
    card = (c.get('metadata') or {}).get('post')
    if not isinstance(card, dict):
        return True
    return moment - float(card.get('at') or 0) >= messenger_bot.POST_CARD_TTL


def _ad_card_due(c: dict, now: Optional[float] = None) -> bool:
    """True for a Messenger chat that began from an ad whose card is old enough for its picture link to
    have expired and that names a post to read again, unless a fetch is running or came back empty
    within the hour."""
    import messenger_bot

    card = (c.get('metadata') or {}).get('ad')
    if c.get('channel') != 'messenger' or not isinstance(card, dict) or not card.get('id'):
        return False
    moment = time.time() if now is None else now
    if not _card_fetch_allowed(int(c.get('id') or 0), moment):
        return False
    return moment - float(card.get('at') or 0) >= messenger_bot.POST_CARD_TTL


async def _refresh_card(chat: dict, label: str, fetch, keep) -> None:
    """Shared body of the two card refreshes: fetch through the Page's bot, keep what came back, and
    remember an empty answer so the next opens do not ask again straight away. Never raises."""
    conv_id = int(chat.get('id') or 0)
    _POST_FILLING.add(conv_id)
    try:
        import messenger_bot

        token = channel_accounts.get_token(_raw_account_id(chat))
        page_bot = messenger_bot.MessengerBot(token, '', None, giau_trang_thai=True)
        card = await fetch(page_bot)
        if not card:
            _POST_MISSED[conv_id] = time.time()
        else:
            keep(conv_id, card)
            _POST_MISSED.pop(conv_id, None)
    except Exception as exc:  # noqa: BLE001 - an outdated card must never break the inbox
        _POST_MISSED[conv_id] = time.time()
        print(f'[inbox {label}] {type(exc).__name__}: {exc}', file=sys.stderr)
    finally:
        _POST_FILLING.discard(conv_id)


async def _fill_ad_card(c: dict) -> None:
    """Read the ad's post once more and keep the fresh card. Opening the chat does not wait for this."""

    async def fetch(page_bot):
        return await page_bot.ad_card((c.get('metadata') or {}).get('ad') or {})

    await _refresh_card(c, 'ad card', fetch, lambda i, card: conversations.set_ad_card(i, card))


async def _fill_post_card(c: dict) -> None:
    """Read the post a comment thread hangs under and store it on the chat. Threads saved before cards
    existed get one the first time someone opens them; opening never waits for it."""

    async def fetch(page_bot):
        previous = (c.get('metadata') or {}).get('post')
        previous_id = str(previous.get('id') or '') if isinstance(previous, dict) else ''
        return await page_bot.post_card(str(c.get('external_chat_id') or ''), previous_id)

    await _refresh_card(c, 'post card', fetch, lambda i, card: conversations.set_post_card(i, card))


async def _send_text(
    c: dict,
    txt: str,
    echo_guard: bool = False,
    reply_to: Optional[dict] = None,
    reply_comment: Optional[dict] = None,
):
    """Send one text message into the chat through the channel's `gui` ability; returns (ok, error).
    Both the owner's typed replies and "let the bot answer" go through here, so the two never differ in
    how the sending account is put together.

    `echo_guard=True`: on personal Zalo the text is remembered BEFORE it goes out, as
    `Transport._gui` does. Otherwise the read loop sees it come back either as the owner's own words
    (the bot then thinks the owner typed by hand and keeps quiet a while) or as a customer's (the bot
    answers itself in a group). The owner's inbox replies set it too: Naota already records them, and
    since naota-zalo 1.3.0 the account's own messages return to the read loop marked `isSelf`, so
    without it the inbox would show the owner's text twice.

    `reply_to` (the customer message being answered): in a personal Zalo group the reply tags that
    sender, the same as when the bot answers on its own.

    `reply_comment` ({"id", "name"}): in a Facebook or Instagram comment thread the owner pressed Reply
    on one comment, so the answer lands under it (Instagram: under the thread, naming the person)."""
    channel = str(c.get('channel') or '')
    raw = _raw_account_id(c)
    chat_id = str(c.get('external_chat_id') or '')
    zalo_echo = echo_guard and channel == 'zalo_personal'
    if zalo_echo:
        try:
            import zalo_personal_channel as zc

            zc.ghi_da_gui(raw, chat_id, txt)
        except Exception:  # noqa: BLE001 - worst case is one doubled line in the inbox; still send
            pass
    if not channels.spec(channel):
        return False, localefmt.chu(
            f"kênh '{channel}' không có trong sổ đăng ký",
            f"channel '{channel}' is not in the registry",
        )
    account = _send_account(c)
    options = {}
    if zalo_echo and reply_to and str(c.get('chat_type') or '') == 'group':
        options['mention'] = {'uid': reply_to.get('sender_id'), 'name': reply_to.get('sender_name')}
    under_comment = (
        channel == 'messenger'
        and reply_comment
        and str(reply_comment.get('id') or '')
        and chat_id.startswith(_COMMENT_PREFIXES)
    )
    if under_comment:
        options['reply_comment'] = {
            'id': str(reply_comment.get('id')),
            'name': str(reply_comment.get('name') or ''),
        }
    chat_type = str(c.get('chat_type') or 'private')
    outcome = await channels.gui(channel, account, chat_id, txt, chat_type, **options)
    if echo_guard and outcome and outcome[0]:
        _mark_owner_answered(c)
    return outcome


def _send_account(c: dict) -> dict:
    """The account a message into chat `c` leaves from, in the shape a channel's `gui` and `send_file`
    expect: the raw id, plus label, external id and token when it is a bot account."""
    channel = str(c.get('channel') or '')
    raw = _raw_account_id(c)
    account = {'id': raw, 'channel': channel}
    spec = channels.spec(channel)
    if spec and spec.kind == 'bot':
        stored = channel_accounts.get_account(raw) or {}
        for field in ('label', 'external_id'):
            account[field] = stored.get(field)
        account['token'] = channel_accounts.get_token(raw)
    return account


def _mark_owner_answered(c: dict) -> None:
    """Personal Zalo only: the inbox (or an engine using it) has just answered chat `c`. The read loop
    filters out the echo of that send, so it does not register as the owner typing by hand; say it
    here, or ten minutes later the bot answers a message someone already dealt with. No other channel
    has that wait."""
    if str(c.get('channel') or '') != 'zalo_personal':
        return
    account_id = _raw_account_id(c)
    try:
        import zalo_personal_channel as zc

        zc.bo_cho_chu(account_id, str(c.get('external_chat_id') or ''))
    except Exception:  # noqa: BLE001
        pass


def _record_fields(c: dict) -> dict:
    """The fields every message the inbox writes into chat `c` starts from."""
    return {
        'channel': str(c.get('channel') or ''),
        'account_id': _raw_account_id(c),
        'account_name': c.get('account_name') or '',
        'bot_id': c.get('bot_id') or '',
        'external_chat_id': c.get('external_chat_id'),
        'chat_type': c.get('chat_type'),
        'chat_title': c.get('title') if c.get('chat_type') == 'group' else '',
    }


def _after_owner_message(c: dict, take_over: bool) -> bool:
    """After the owner wrote in chat `c`: take it from its bot when asked to and the bot is answering,
    and drop the A.I. draft that is now pointless (Chatbot v5). Returns whether it was taken over."""
    taken = bool(take_over and c.get('bot_id') and str(c.get('mode') or 'ai') == 'ai')
    if taken:
        conversations.dat_che_do(c['id'], 'human')
    conversations.clear_draft(c['id'])
    return taken


async def owner_reply(
    conv_id: int,
    text: str,
    sender_name: str = 'Bạn',
    via: str = '',
    take_over: bool = True,
    reply_to: int = 0,
) -> dict:
    """Send `text` into chat `conv_id` as the owner, over whichever channel the chat lives on
    (Messenger, Instagram, Telegram, Zalo...), the same way typing in the inbox does. It is stored as a
    `human` message and the chat is taken from its bot. `via` says who sent it (`"tool"` for an engine
    calling `inbox_reply`). `take_over=False`, used by that tool, leaves the bot on: the owner had one
    message passed along, not the bot silenced for this customer. `reply_to` is a message id of this
    chat: in a comment thread the answer goes under that comment. Returns a dict with `ok`."""
    c = conversations.chi_tiet(int(conv_id or 0))
    if not c:
        return {'ok': False, 'code': 'not_found', 'error': _no_such_chat_text()}
    txt = str(text or '').strip()
    if not txt:
        return _failure('empty', 'tin rỗng', 'empty message')
    limit = conversations.MAX_CHU
    if len(txt) > limit:
        return _failure(
            'too_long', f'tin dài quá {limit} ký tự', f'message longer than {limit} characters'
        )
    target = _comment_of(c, reply_to)
    ok, error = await _send_text(c, txt, echo_guard=True, reply_comment=target)
    if not ok:
        return {'ok': False, 'code': 'send_failed', 'error': error or _not_sent_text()}
    meta = {'tu_naota': True}
    if via:
        meta['via'] = via
    if target:
        meta['reply_to_comment'] = target['id']
        meta['reply_to_name'] = target['name']
        meta['reply_to_text'] = target['text']
    stored = conversations.ghi_su_kien(
        {
            **_record_fields(c),
            'sender_type': 'human',
            'sender_name': sender_name,
            'message_type': 'text',
            'text': txt,
            'metadata': meta,
        }
    )
    taken = _after_owner_message(c, take_over)
    return {
        'ok': True,
        'message_id': stored.get('message_id'),
        'tiep_quan': taken,
        'conversation': conversations.chi_tiet(c['id']),
    }


def _comment_of(c: dict, message_id: int) -> Optional[dict]:
    """Customer comment `message_id` of comment thread `c` as {"id", "name", "text"}, for a Reply under
    it; None when this is no comment thread, the id is missing, or it is not a customer comment."""
    if not message_id or not conversations.is_comment_chat(c):
        return None
    try:
        rows = conversations.tin_nhan(int(c['id']), limit=500)
    except Exception:  # noqa: BLE001 - without a target the reply simply goes under the thread
        return None
    found = None
    for row in rows:
        if int(row.get('id') or 0) == int(message_id):
            found = row
            break
    if not found or found.get('sender_type') != 'customer':
        return None
    external_id = str(found.get('external_message_id') or '')
    if not external_id:
        return None
    words = ' '.join(str(found.get('text') or '').split())
    return {'id': external_id, 'name': str(found.get('sender_name') or ''), 'text': words[:160]}


async def rename_conversation(conv_id: int, name: str) -> dict:
    """Give chat `conv_id` a new name in Naota and, where the platform lets us, on the platform as well
    (renaming in Naota reaches Zalo, and the reverse also holds).

    The platform goes first (`channels.rename`: a Zalo or Telegram group title, a Zalo friend's
    alias). Whatever it says, Naota keeps the new name: a chat the platform cannot rename (a Messenger
    customer, a Telegram user) or refuses to (not a Zalo friend, the bot is not a group admin) is still
    renamed here, and `warning` explains why the platform did not follow. `remote` is True when the
    platform accepted the name."""
    c = conversations.chi_tiet(int(conv_id or 0))
    if not c:
        return {'ok': False, 'code': 'not_found', 'error': _no_such_chat_text()}
    wanted = ' '.join(str(name or '').split())
    if not wanted:
        return _failure('empty', 'tên trống', 'empty name')
    limit = conversations.MAX_TEN
    if len(wanted) > limit:
        return _failure(
            'too_long', f'tên dài quá {limit} ký tự', f'name longer than {limit} characters'
        )
    channel = str(c.get('channel') or '')
    chat_type = str(c.get('chat_type') or 'private')
    kind = channels.rename_kind(channel, chat_type)
    if wanted == str(c.get('title') or ''):
        return {
            'ok': True,
            'remote': False,
            'kind': kind,
            'warning': '',
            'unchanged': True,
            'conversation': c,
        }
    remote = False
    warning = ''
    if kind:
        chat_id = str(c.get('external_chat_id') or '')
        remote, why = await channels.rename(channel, _send_account(c), chat_id, wanted, chat_type)
        if not remote:
            label = channels.nhan_giao_dien(channel)
            warning = localefmt.chu(
                f'Đã đổi tên trong Naota, nhưng {label} không nhận: {why}',
                f'Renamed in Naota, but {label} refused: {why}',
            )
    took_title = remote and kind == 'title'
    took_alias = remote and kind == 'alias'
    saved = conversations.rename_conversation(
        int(c['id']),
        wanted,
        channel_title=wanted if took_title else None,
        alias=wanted if took_alias else None,
    )
    if not saved:
        return {'ok': False, 'code': 'not_found', 'error': _no_such_chat_text()}
    return {
        'ok': True,
        'remote': remote,
        'kind': kind,
        'warning': warning,
        'conversation': conversations.chi_tiet(int(c['id'])),
    }


async def owner_send_file(
    conv_id: int,
    name: str,
    data: bytes,
    caption: str = '',
    sender_name: str = 'Bạn',
    via: str = '',
    take_over: bool = True,
) -> dict:
    """Send one picture or file (`data`, which the customer sees as `name`) into chat `conv_id` as the
    owner, with an optional `caption`, over the chat's own channel. The inbox + button and the
    `files` of the `inbox_reply` tool both end up here.

    The file is saved under the state folder so the chat shows it like a customer's photo, handed to
    the channel's `send_file`, then stored as the owner's image or file message (`metadata.sent_file`).
    The platform's rules apply just as for text (Messenger's 24-hour window: Meta refuses and the error
    says so). A failed send stores nothing and keeps no file. `via` and `take_over` mean what they mean
    in `owner_reply`. Returns a dict with `ok`, or `code` and `error` (not_found, comment_text_only,
    unsupported, empty, too_big, send_failed)."""
    c = conversations.chi_tiet(int(conv_id or 0))
    if not c:
        return {'ok': False, 'code': 'not_found', 'error': _no_such_chat_text()}
    channel = str(c.get('channel') or '')
    chat_id = str(c.get('external_chat_id') or '')
    name = _safe_name(name)
    refusal = file_refusal(c, name)
    if refusal:
        return refusal
    if not data:
        return _failure('empty', 'file rỗng', 'empty file')
    if len(data) > MAX_SENT_FILE:
        megabytes = MAX_SENT_FILE // 1048576
        return _failure(
            'too_big', f'file lớn quá {megabytes} MB', f'file larger than {megabytes} MB'
        )
    import uuid

    dest = _sent_dir(c['id']) / f'{uuid.uuid4().hex[:8]}_{name}'
    await run_in_threadpool(_store_sent_file, dest, data)
    caption = str(caption or '').strip()[:MAX_CAPTION]
    chat_type = str(c.get('chat_type') or 'private')
    ok, error = await channels.send_file(
        channel, _send_account(c), chat_id, str(dest), caption, chat_type
    )
    if not ok:
        await run_in_threadpool(dest.unlink, True)
        return {'ok': False, 'code': 'send_failed', 'error': error or _not_sent_text()}
    _mark_owner_answered(c)
    meta = {'tu_naota': True, 'sent_file': {'p': str(dest), 'name': name, 'size': len(data)}}
    if via:
        meta['via'] = via
    stored = conversations.ghi_su_kien(
        {
            **_record_fields(c),
            'channel': channel,
            'external_chat_id': chat_id,
            'sender_type': 'human',
            'sender_name': sender_name,
            'message_type': 'image' if is_image_name(name) else 'file',
            'text': caption or f'[{name}]',
            'metadata': meta,
        }
    )
    taken = _after_owner_message(c, take_over)
    return {
        'ok': True,
        'message_id': stored.get('message_id'),
        'tiep_quan': taken,
        'conversation': conversations.chi_tiet(c['id']),
    }


# ---- helpers behind the routes below ----


def _hesitant() -> list:
    """Groups where the bot considered speaking during the last 24 hours and then kept quiet (from the
    reply-policy store). A broken or missing store gives []: the filter loses that part, the inbox
    keeps working."""
    try:
        import chatbot_reply_policy_store as policy_store

        return policy_store.hesitant_chats(time.time() - 86400)
    except Exception:  # noqa: BLE001
        return []


def _bot_silence(conv: dict, msgs: list):
    """Why the bot stayed quiet on the LAST customer message of this chat, when the policy store says
    so. Only for a chat in A.I. mode whose last message is the customer's and whose latest decision is
    `silent` for that very message (timestamps at most 60 seconds apart, since the decision is stamped
    with the message time). While a person has taken over, the bot is quiet anyway; nothing to say."""
    try:
        bot_id = str(conv.get('bot_id') or '')
        if not bot_id or str(conv.get('mode') or 'ai') != 'ai':
            return None
        if not msgs or msgs[-1].get('sender_type') != 'customer':
            return None
        import chatbot_reply_policy_store as policy_store

        decision = policy_store.last_decision(bot_id, str(conv.get('external_chat_id') or ''))
        if not decision or decision.get('verdict') != 'silent':
            return None
        if float(decision.get('ts') or 0) < float(msgs[-1].get('created_at') or 0) - 60:
            return None
        return {
            'decision_id': decision.get('id'),
            'code': decision.get('silence_code') or '',
            'reason': decision.get('reason') or '',
            'score': decision.get('score'),
            'threshold': decision.get('threshold'),
        }
    except Exception:  # noqa: BLE001 - this side note must never spoil reading the chat
        return None


def _bot_label(bot_id: str) -> str:
    """Bot name for the chat rows and the filter dropdown. A deleted bot says so instead of a raw id."""
    if not bot_id:
        return ''
    bot = chatbot_store.get_bot(bot_id)
    return str((bot or {}).get('name') or '') or localefmt.chu('Bot đã xoá', 'Deleted bot')


class _WhoResolver:
    """Per-request cache behind the "who handles it" state (Chatbot v5): a bot's record, running flag
    and approval queue are read once per bot instead of once per row."""

    def __init__(self, hesitant):
        self.hesitant = hesitant
        self.bots = {}
        self.running = {}
        self.pending = {}
        self.no_bot = conversations.no_bot_accounts()

    def _load_bot(self, bot_id: str) -> None:
        self.bots[bot_id] = chatbot_store.get_bot(bot_id)
        try:
            self.running[bot_id] = bool((_DEPS.bot_status(bot_id) or {}).get('running'))
        except Exception:  # noqa: BLE001
            self.running[bot_id] = False
        try:
            queue = _DEPS.pending(bot_id) if _DEPS.pending else []
            waiting = {}
            for entry in queue:
                if int(entry.get('lan') or 0) > 0:
                    waiting[str(entry.get('chat_id'))] = int(entry.get('lan') or 0)
            self.pending[bot_id] = waiting
        except Exception:  # noqa: BLE001
            self.pending[bot_id] = {}

    def state_of(self, row: dict) -> dict:
        bot_id = str(row.get('bot_id') or '')
        if bot_id and bot_id not in self.bots:
            self._load_bot(bot_id)
        return inbox_state.state(
            row,
            self.bots.get(bot_id) if bot_id else None,
            self.running.get(bot_id, False),
            self.pending.get(bot_id, {}),
            conversations.khach_dang_cho(row, self.hesitant),
            no_bot_wanted=str(row.get('channel_account_id') or '') in self.no_bot,
        )


def _attach_state(items: list, resolver: _WhoResolver) -> None:
    for item in items:
        state = resolver.state_of(item)
        bot = resolver.bots.get(str(item.get('bot_id') or '')) or {}
        yield_minutes = bot.get('nhuong_tay_phut')
        # A group may have its own "speak when": `reply_when` is the one in force here,
        # `reply_when_bot` the bot's setting, `reply_when_own` this group's choice ("" follows the bot).
        own_choice = ''
        if bot and item.get('chat_type') == 'group':
            pick = conversations.chat_reply_when(item)
            if pick and str(pick.get('bot_id') or '') == str(bot.get('id') or ''):
                own_choice = str(pick.get('value') or '')
        bot_choice = str(bot.get('reply_when') or '')
        item.update(
            who=state['who'],
            who_code=state['who_code'],
            ai_allowed=state['ai_allowed'],
            ai_pending=state['pending'],
            draft=state['draft'],
            reply_when=own_choice or bot_choice,
            reply_when_bot=bot_choice,
            reply_when_own=own_choice,
            yield_min=yield_minutes if isinstance(yield_minutes, int) else None,
        )


def _local_midnight(day: str) -> float:
    """Timestamp of 00:00 server time on "YYYY-MM-DD"; 0.0 when the text is not a date."""
    try:
        return time.mktime(time.strptime(str(day or '').strip()[:10], '%Y-%m-%d'))
    except (ValueError, OverflowError):
        return 0.0


def _day_range(date_from: str, date_to: str) -> tuple:
    """Two days "YYYY-MM-DD", both included, in server time -> (since, until) timestamps. A missing or
    unreadable end stays open (0); ends given in the wrong order are swapped."""
    start = _local_midnight(date_from)
    end = _local_midnight(date_to)
    if start and end and end < start:
        start, end = end, start
    if not end:
        return start, 0.0
    # 36 hours past the last day's midnight always lands on the next day, whatever the DST shift.
    next_day = time.strftime('%Y-%m-%d', time.localtime(end + 36 * 3600))
    return start, _local_midnight(next_day)


def _ids_param(raw: str) -> list:
    return [part.strip() for part in str(raw or '').split(',') if part.strip()]


def _list_rows(
    channel,
    bot_id,
    account_id,
    q,
    mode,
    limit,
    offset,
    status,
    chat_type,
    tag,
    has_contact,
    sort,
    account_ids,
    who,
    tags_any,
    tags_none,
    date_from,
    date_to,
    last_by,
    pinned,
    others=(),
) -> tuple:
    """Blocking half of GET /conversations, returning `(items, who_counts, total, hesitant, extra,
    resolver)`. From page two on, the rows already come with `bot_name` and `need_reply`."""
    hesitant = _hesitant()
    if status == 'hidden':
        hidden = 'only'
    elif q.strip():
        hidden = ''
    else:
        hidden = 'exclude'
    since, until = _day_range(date_from, date_to)
    extra = dict(
        tag=tag,
        has_contact=bool(has_contact),
        sort=sort,
        hidden=hidden,
        account_ids=_ids_param(account_ids),
        tags_any=_ids_param(tags_any),
        tags_none=_ids_param(tags_none),
        since=since,
        until=until,
        last_by=last_by,
        pinned=bool(pinned),
        exclude_account_ids=list(others or []),
    )
    resolver = _WhoResolver(hesitant)
    if who not in inbox_state.WHO:
        who = ''
    who_counts = None
    total = None
    if who or offset == 0:
        # The state needs the bot record, so it is computed here rather than in SQL: each matching
        # row once, then one page out of the ids that have the wanted `who`.
        scope = dict(extra)
        if account_id:
            scope['account_ids'] = (scope['account_ids'] or []) + [account_id]
        matching = conversations.state_rows(
            channel=channel,
            bot_id=bot_id,
            q=q,
            status=status,
            chat_type=chat_type,
            hesitant=hesitant,
            **scope,
        )
        states = [(row['id'], resolver.state_of(row)['who']) for row in matching]
        who_counts = inbox_state.count({'who': w} for _, w in states)
        # Every row the filters match (the Channels tab pages through one account's chats with it).
        total = len(states)
        # "Needs you" per channel account (badges of the channel picker) and overall (the tab badge)
        # cover the whole inbox: ticking one Page or searching must not wipe the other Pages' numbers.
        narrowed = bool(
            channel
            or bot_id
            or account_id
            or q
            or status
            or chat_type
            or tag
            or has_contact
            or scope['account_ids']
            or scope['tags_any']
            or scope['tags_none']
            or since
            or until
            or scope['last_by']
            or pinned
        )
        if narrowed:
            whole_inbox = conversations.state_rows(
                hesitant=hesitant,
                hidden='exclude',
                exclude_account_ids=scope['exclude_account_ids'],
            )
        else:
            whole_inbox = matching
        per_account = {}
        needs_you = 0
        for row in whole_inbox:
            if resolver.state_of(row)['who'] != 'you':
                continue
            key = str(row.get('channel_account_id') or '')
            per_account[key] = per_account.get(key, 0) + 1
            needs_you += 1
        who_counts['you_by_account'] = per_account
        who_counts['you_total'] = needs_you
    if who:
        wanted_ids = [conv_id for conv_id, w in states if w == who]
        start = max(0, offset)
        size = max(1, min(int(limit or 50), conversations.MAX_DANH_SACH))
        page = wanted_ids[start : start + size]
        items = conversations.danh_sach(
            channel=channel,
            bot_id=bot_id,
            account_id=account_id,
            q=q,
            mode=mode,
            limit=len(page) or 1,
            offset=0,
            status=status,
            chat_type=chat_type,
            hesitant=hesitant,
            ids=page,
            **extra,
        )
    else:
        items = conversations.danh_sach(
            channel=channel,
            bot_id=bot_id,
            account_id=account_id,
            q=q,
            mode=mode,
            limit=limit,
            offset=offset,
            status=status,
            chat_type=chat_type,
            hesitant=hesitant,
            **extra,
        )
    _attach_state(items, resolver)
    if offset > 0:
        # Later pages (loaded while scrolling) need only the rows: counts, filters and the bot list
        # came with page one, so working them out again for every page would be wasted effort.
        for item in items:
            item['bot_name'] = _bot_label(str(item.get('bot_id') or ''))
            item['need_reply'] = conversations.can_tra_loi(item, hesitant)
    return items, who_counts, total, hesitant, extra, resolver


def _first_page_extras(
    items: list, hesitant, bot_id: str, channel: str, account_id: str, others=()
) -> dict:
    """What only page one carries (counts, filter choices, tags, channels); also names each row's bot."""
    facets = conversations.dem_bo_loc(hesitant, exclude_account_ids=list(others or []))
    names = {bid: _bot_label(bid) for bid in facets['bots'] if bid}
    for item in items:
        row_bot = str(item.get('bot_id') or '')
        item['bot_name'] = names.get(row_bot) or _bot_label(row_bot)
        item['need_reply'] = conversations.can_tra_loi(item, hesitant)
    stats = conversations.thong_ke(
        bot_id=bot_id,
        channel=channel,
        account_id=account_id,
        exclude_account_ids=list(others or []),
    )
    return {
        'stats': stats,
        'facets': facets,
        'bots': [{'id': bid, 'name': names[bid], **facets['bots'][bid]} for bid in names],
        'tags': conversations.list_tags(),
        'channels': channels.cho_giao_dien(),
    }


async def _lookup_phone_on_zalo(items: list, q: str, filters: dict) -> tuple:
    """The search box holds a full phone number no customer in the inbox carries yet: ask Zalo, through
    the personal Zalo accounts, who owns it, tie the number to that customer and search again. Returns
    `(items, phone_lookup)`; `phone_lookup` is None when no question was needed (a customer already has
    the number), else it tells the page about owners of the number who have no chat yet."""
    import zalo_phone_lookup

    phone = conversations.chuan_hoa_sdt(q)
    if any(item.get('customer_phone') == phone for item in items):
        return items, None
    answer = await zalo_phone_lookup.lookup(phone, account_id=filters.get('account_id') or '')
    if not answer['results']:
        return items, None
    if any(hit['uid'] for hit in answer['results']):
        items = conversations.danh_sach(**filters)
    for hit in answer['results']:
        channel, _, account = hit['account_id'].partition(':')
        # `has_chat`: a private chat with them is stored; `shown`: it is in the list on screen (a
        # filter may hide it).
        hit['has_chat'] = bool(hit['uid']) and conversations.co_tin(channel, account, hit['uid'])
        hit['shown'] = bool(hit['uid']) and any(
            item.get('channel_account_id') == hit['account_id']
            and hit['uid'] in (item.get('customer_external_id'), item.get('external_chat_id'))
            for item in items
        )
    return items, answer


def _count_needs_you() -> int:
    """Chats where a customer waits on the owner right now, counted like the Stats "Needs you" tile."""
    resolver = _WhoResolver(_hesitant())
    rows = conversations.state_rows(hesitant=resolver.hesitant, hidden='exclude')
    return sum(1 for row in rows if resolver.state_of(row)['who'] == 'you')


def _insights(since: float, until: float, n: int, account: str) -> dict:
    accounts = conversations.stats_accounts()
    if not any(entry['id'] == account for entry in accounts):
        account = ''
    current = conversations.insights_cached(since, until, account)
    previous = conversations.insights_cached(since - n * 86400, since, account)
    resolver = _WhoResolver(_hesitant())
    waiting = conversations.state_rows(
        hesitant=resolver.hesitant, hidden='exclude', account_ids=[account] if account else None
    )
    needs_you = sum(1 for row in waiting if resolver.state_of(row)['who'] == 'you')
    bot_ids = set(current['by_bot']) | set(previous['by_bot'])
    return {
        'ok': True,
        'days': n,
        'since': since,
        'until': until,
        'now': current,
        'before': previous,
        'needs_you': needs_you,
        'bot_names': {bid: _bot_label(bid) for bid in bot_ids},
        'channels': channels.cho_giao_dien(),
        'accounts': accounts,
        'account': account,
    }


def _morning_state(st: dict) -> dict:
    zalo_problem = morning_report.zalo_status()
    return {
        'ok': True,
        'on': st['on'],
        'at': st['at'],
        'pos': st['pos'],
        'zalo': st['zalo'],
        'zalo_ready': not zalo_problem,
        'zalo_why': morning_report.zalo_why(zalo_problem),
        'allowed': morning_report.allowed(),
    }


def _optional_switch(value: str):
    """A morning-report box: "" leaves it as it is (None), otherwise on for 1, true or on."""
    if value == '':
        return None
    return value in _TRUTHY_WORDS


def _tag_error(code: str):
    limit = conversations.MAX_INBOX_TAGS
    table = {
        'empty': (400, 'Tên tag đang trống', 'The tag name is empty'),
        'duplicate': (409, 'Đã có tag tên này', 'A tag with this name already exists'),
        'limit': (400, f'Tối đa {limit} tag', f'At most {limit} tags'),
        'missing': (404, 'Không có tag này', 'No such tag'),
    }
    status, vi, en = table.get(code, table['missing'])
    return JSONResponse(
        {'ok': False, 'code': code, 'error': localefmt.chu(vi, en)}, status_code=status
    )


def _private_target(msgs: list, wanted: str = '') -> tuple:
    """Which comment a private message answers: `wanted` if it is one of the customer's comments here,
    otherwise the newest customer comment that has not had one. Returns (comment, all_used)."""
    used = set()
    for msg in msgs:
        meta = msg.get('metadata') or {}
        if msg.get('sender_type') == 'human':
            used.add(str(meta.get('private_reply_to') or ''))
        # A private reply marks the comment (`private_sent`) rather than adding a bubble to the thread.
        elif msg.get('sender_type') == 'customer' and meta.get('private_sent'):
            used.add(str(msg.get('external_message_id') or ''))
    comments = [
        msg
        for msg in msgs
        if msg.get('sender_type') == 'customer' and str(msg.get('external_message_id') or '')
    ]
    if wanted:
        hits = [msg for msg in comments if str(msg.get('external_message_id')) == wanted]
        return (hits[-1] if hits else None), False
    open_ones = [msg for msg in comments if str(msg.get('external_message_id')) not in used]
    return (open_ones[-1] if open_ones else None), bool(comments)


def _private_draft_context(c: dict, comment_id: str) -> list:
    """What the A.I. reads to propose a private message for one comment: the thread up to and including
    that comment, so the comment is the message being answered (`manual_answer(private=True)` knows it
    is a private message). [] when this is no comment thread or the comment is not in it."""
    if not _is_comment_thread(c):
        return []
    msgs = conversations.tin_nhan(int(c['id']), limit=200)
    target, _all_used = _private_target(msgs, comment_id)
    if not target:
        return []
    upto = msgs.index(target) + 1
    return msgs[:upto][-30:]


def _detail_with_state(conv_id: int) -> Optional[dict]:
    """`chi_tiet` plus the "who handles it" fields (Chatbot v5)."""
    detail = conversations.chi_tiet(conv_id)
    if detail:
        _attach_state([detail], _WhoResolver(_hesitant()))
    return detail


def _brains_of(c: dict):
    """Brains tied to chat `c`, most specific first: its bot's, then those of its channel account."""
    bot = chatbot_store.get_bot(str(c.get('bot_id') or '')) if c.get('bot_id') else None
    if bot and bot.get('brain'):
        yield str(bot['brain'])
    for key in (str(c.get('channel_account_id') or ''), _raw_account_id(c)):
        try:
            account = channel_accounts.get_account(key) if key else None
        except Exception:  # noqa: BLE001 - one broken account record must not break the inbox
            account = None
        if account and account.get('brain'):
            yield str(account['brain'])


def _chat_brain(c: dict) -> str:
    """The brain whose connections serve this chat: the bot's, else the channel account's, else ''."""
    return next(_brains_of(c), '')


def _media_roots(c: dict) -> list:
    """Folders this chat's media may be served from: inbox/ and attachments/ of the brains tied to it,
    plus the folder of what the owner sent into it."""
    if not _DEPS or not _DEPS.brain_root:
        return []
    roots = []
    for brain in dict.fromkeys(list(_brains_of(c))):
        try:
            base = Path(_DEPS.brain_root(brain)).resolve()
        except Exception:  # noqa: BLE001
            continue
        roots.extend(base / folder for folder in _MEDIA_FOLDERS)
    try:
        roots.append(_sent_dir(int(c.get('id') or 0)).resolve())
    except Exception:  # noqa: BLE001
        pass
    return roots


_POS_ERRORS = {
    'no_draft': ('Không còn đơn nháp', 'There is no draft order'),
    'not_approved': (
        'Duyệt đơn trước rồi mới đẩy sang POS',
        'Approve the order before sending it to the POS',
    ),
    'already': ('Đơn này đã có trên POS', 'This order is already in the POS'),
    'no_pos': ('Chưa có kết nối POS nào cho tạo đơn', 'No connected POS lets Naota create orders'),
    'no_tool': ('Không thấy công cụ tạo đơn đã chọn', 'The chosen order tool was not found'),
    'missing': (
        'POS cần thêm thông tin mà đơn nháp không có',
        'The POS needs details the draft does not have',
    ),
    'busy': ('Đơn này đang được gửi', 'This order is being sent'),
    'refused': ('POS từ chối đơn', 'The POS refused the order'),
    'unsure': (
        'POS không xác nhận rõ. Kiểm trong POS trước khi gửi lại',
        'The POS did not clearly confirm. Check the POS before sending again',
    ),
}

_DRAFT_MAKE_ERRORS = {
    'not_private': (
        'Chỉ tạo đơn nháp ở cuộc chat riêng với một khách',
        'A draft order is only made in a private chat with one customer',
    ),
    'busy': ('Đơn nháp của cuộc chat này đang được tạo', "This chat's draft order is being made"),
    'empty': (
        'Khách chưa nhắn gì để lên đơn',
        'The customer has not written anything to make an order from',
    ),
    'no_order': (
        'Chưa thấy khách chốt món nào trong các tin gần đây',
        'No item the customer wants to buy was found in the recent messages',
    ),
}
_DRAFT_MAKE_FALLBACK = (
    'Model nền chưa trả lời được, thử lại sau',
    'The background model could not answer, try again later',
)


async def _order_pos(conv_id: int, c: dict, action: str, tool: str):
    import order_push

    if not (_DEPS.pos_specs and _DEPS.pos_call):
        return JSONResponse(
            {'ok': False, 'code': 'no_pos', 'error': localefmt.chu(*_POS_ERRORS['no_pos'])},
            status_code=400,
        )
    brain = _chat_brain(c)
    try:
        specs = await _DEPS.pos_specs(brain)
    except Exception as exc:  # noqa: BLE001
        print(
            f'[order push] tools of brain {brain!r}: {type(exc).__name__}: {exc}', file=sys.stderr
        )
        specs = []
    if action == 'pos_preview':
        result = order_push.preview(conv_id, specs, tool)
    else:

        def call_tool(name, args):
            return _DEPS.pos_call(brain, name, args)

        result = await order_push.push(conv_id, specs, call_tool, tool)
    if result.get('ok'):
        result['conversation'] = _detail_with_state(conv_id)
        return result
    code = str(result.get('code') or '')
    wording = _POS_ERRORS.get(code, _POS_ERRORS['refused'])
    body = {'ok': False, 'code': code, 'error': localefmt.chu(*wording)}
    for key in ('missing', 'detail'):
        if result.get(key):
            body[key] = result[key]
    body['conversation'] = _detail_with_state(conv_id)
    return JSONResponse(body, status_code=404 if code == 'not_found' else 400)


async def _platform_action(conv_id: int, action: str):
    """Look up the chat and run one `conversation_actions` call on it (what each platform allows lives
    there). Returns (chat, result, refusal); refusal is the response to send back straight away."""
    import conversation_actions

    c = conversations.chi_tiet(conv_id)
    if not c:
        return None, None, _not_found()
    result = await getattr(conversation_actions, action)(c)
    if not result.get('ok'):
        return c, result, JSONResponse(result, status_code=400)
    return c, result, None


def _reply_status(result: dict) -> int:
    return 404 if result.get('code') == 'not_found' else 400


async def _ai_reply(
    conv_id: int, mode: str, instruction: str, progress, private_to: str = ''
) -> tuple:
    """The owner has the BOT answer from the inbox. `mode=send`: the bot answers the last customer
    message and it is sent at once; the chat stays in automatic mode. `mode=draft`: the bot only
    writes, and the text comes back for the input box; nothing is sent and nothing is left behind.

    It runs only in the right state, and `code` lets the page explain why not: `human` (taken over),
    `bot_off`, `no_bot`, `already_answered` (the last message is not the customer's), `busy`,
    `no_message`, `send_failed`, `engine`.

    `instruction` (Chatbot v5, "A.I. reply"): what the owner typed as an order for the reply. It
    always means a draft, so the owner sees the result before anything is sent.

    `private_to` (the "Message privately" composer of a comment thread used to lack its A.I. button):
    external id of the comment a private message answers. The A.I. writes that private message (to the
    commenter's Messenger or Instagram inbox, not a public answer below the comment) as a suggestion:
    the text comes back for the composer and is NOT kept as the thread's draft, whose Send would post
    it publicly."""
    private_comment = str(private_to or '').strip()
    order = str(instruction or '').strip()
    if order or private_comment:
        mode = 'draft'
    if mode not in ('send', 'draft'):
        return 400, _failure(
            'bad_mode', 'mode phải là send hoặc draft', 'mode must be send or draft'
        )
    if _DEPS.manual_answer is None:
        return 503, _failure(
            'unavailable', 'Chưa nối bot vào Hộp thư', 'Bots are not wired to the Inbox yet'
        )
    c = conversations.chi_tiet(conv_id)
    if not c:
        return 404, {'ok': False, 'error': _no_such_chat_text()}
    bot_id = str(c.get('bot_id') or '')
    if not bot_id:
        return 400, _failure(
            'no_bot', 'Cuộc chat này không có bot trực', 'No bot is on duty in this chat'
        )
    if private_comment:
        msgs = _private_draft_context(c, private_comment)
        if not msgs:
            return 400, _failure(
                'no_comment',
                'Không tìm thấy bình luận để nhắn riêng',
                'The comment to message privately was not found',
            )
    else:
        msgs = conversations.tin_nhan(conv_id, limit=30)
    sending = mode == 'send'
    if sending:
        # The last message has to be the customer's: if the bot (or the owner) already answered,
        # "answer for me" would say it a second time.
        if not msgs or msgs[-1].get('sender_type') != 'customer':
            return 409, _failure(
                'already_answered',
                'Tin cuối không phải của khách',
                'The last message is not from the customer',
            )
        if str(c.get('mode') or 'ai') != 'ai':
            return 409, _failure(
                'human', 'Bạn đang tiếp quản cuộc chat này', 'You have taken over this chat'
            )
        if not (_DEPS.bot_status(bot_id) or {}).get('running'):
            return 409, _failure('bot_off', 'Bot đang tắt', 'The bot is off')
    # `progress` is passed only when the page streams, so a caller (or a stand-in) without it keeps
    # getting the call it always got.
    options = {'progress': progress} if progress else {}
    if private_comment:
        options['private'] = True
    call_args = (c, msgs, not sending) + ((order,) if order else ())
    answer = await _DEPS.manual_answer(*call_args, **options)
    if not answer.get('ok'):
        code = answer.get('code')
        if code == 'busy':
            status = 409
        elif code in ('no_bot', 'no_message'):
            status = 400
        else:
            status = 502
        return status, {
            'ok': False,
            'code': code or 'engine',
            'error': answer.get('error')
            or localefmt.chu('Bot không soạn được', 'The bot could not draft a reply'),
        }
    if answer.get('silent'):
        return 200, {'ok': True, 'silent': True, 'text': ''}
    text = answer['text']
    if private_comment:
        return 200, {'ok': True, 'silent': False, 'text': text, 'private': True}
    if not sending:
        # Stored as the chat's waiting draft (Chatbot v5): it survives a reload and is sent or dropped
        # through /draft like any draft the bot wrote in "drafts" mode.
        last_customer = conversations.last_customer_message_id(conv_id)
        conversations.save_draft(conv_id, text, last_customer, order)
        return 200, {
            'ok': True,
            'silent': False,
            'text': text,
            'draft': True,
            'conversation': _detail_with_state(conv_id),
        }
    if progress:
        await progress('send')
    ok, error = await _send_text(c, text, echo_guard=True, reply_to=msgs[-1])
    if not ok:
        # Hand the written text back so the owner can paste and send it by hand instead of rewriting.
        failed = {'ok': False, 'code': 'send_failed', 'error': error or _not_sent_text()}
        failed['text'] = text
        return 400, failed
    done = _DEPS.manual_done(c, msgs, text, answer['meta']) if _DEPS.manual_done else {}
    return 200, {
        'ok': True,
        'silent': False,
        'text': text,
        'taught': bool((done or {}).get('taught')),
        'conversation': conversations.chi_tiet(conv_id),
    }


def register(app, deps: ConversationsDeps):
    global _DEPS
    _DEPS = deps

    # Older chats logged by a channel that records without a bot (Zalo "record chats") get the bot on
    # duty for their account once, here at start.
    try:
        conversations.fill_missing_bots()
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] fill_missing_bots: {exc}', file=sys.stderr)

    @router.get('/conversations')
    async def conversations_list(
        channel: str = '',
        bot_id: str = '',
        account_id: str = '',
        q: str = '',
        mode: str = '',
        limit: int = 50,
        offset: int = 0,
        status: str = '',
        chat_type: str = '',
        tag: int = 0,
        has_contact: int = 0,
        sort: str = '',
        account_ids: str = '',
        who: str = '',
        tags_any: str = '',
        tags_none: str = '',
        date_from: str = Query('', alias='from'),
        date_to: str = Query('', alias='to'),
        last_by: str = '',
        pinned: int = 0,
        brain: str = '',
        channels: int = 1,
    ):
        """Chats, newest first, plus a few headline numbers under the same filters.

        `status` (unread | need_reply | human) and `chat_type` (group | private) narrow it; each row has
        `bot_name`; `facets` counts the chats behind every dropdown choice (whole inbox, filters
        ignored) and `bots` lists the bots that have chats, with names, for the Bot dropdown.

        `tag` (an inbox tag id), `has_contact=1` (the customer left a phone or email) and
        `sort=waiting` (oldest unanswered customer message first). Each row has `tags`; page one also
        returns `tags`, the owner's tags with counts, and `facets.has_contact`.

        Chatbot v5: `account_ids` (comma-separated account keys, the channel picker), `tags_any` /
        `tags_none` (comma-separated tag ids) and `who` (you | ai | owner | log, see `inbox_state`).
        Every row has `who`, `who_code`, `ai_allowed`, `ai_pending` and `draft`; page one also returns
        `who_counts` under the same filters minus `who`, plus `you_by_account` ("Needs you" per
        account key) and `you_total`, both over the whole inbox regardless of filters.

        Row menu: hidden chats stay out of the list unless `status=hidden` asks for exactly those; a
        search (`q`) finds them as well, so a hidden customer can always be looked up.
        `facets.status.hidden` counts them.

        `brain` drops the chats of channel accounts assigned to another brain from the list, the
        counts and the facets, by the Channels tab's rule (`channel_accounts.keys_of_other_brains`).
        Without it every brain's chats come back, as before (internal callers and "all brains").
        `channels=0` leaves the channel list off page one: the inbox's 5-second tick already has it."""
        # The store work runs on a worker thread (the Chatbot page used to load slowly): this list is
        # requested every 5 seconds, and on the event loop it stalled every other request while it counted.
        if str(brain or '').strip():
            others = channel_accounts.keys_of_other_brains(brain)
        else:
            others = []
        rows = await run_in_threadpool(
            _list_rows,
            channel,
            bot_id,
            account_id,
            q,
            mode,
            limit,
            offset,
            status,
            chat_type,
            tag,
            has_contact,
            sort,
            account_ids,
            who,
            tags_any,
            tags_none,
            date_from,
            date_to,
            last_by,
            pinned,
            others,
        )
        items, who_counts, total, hesitant, extra, resolver = rows
        if offset > 0:
            return {'ok': True, 'items': items}
        phone_lookup = None
        zalo_scope = channel in ('', 'zalo_personal') and (
            not account_id or account_id.startswith('zalo_personal:')
        )
        if q and conversations.chuan_hoa_sdt(q) and zalo_scope:
            filters = dict(
                channel=channel,
                bot_id=bot_id,
                account_id=account_id,
                q=q,
                mode=mode,
                limit=limit,
                status=status,
                chat_type=chat_type,
                hesitant=hesitant,
                **extra,
            )
            items, phone_lookup = await _lookup_phone_on_zalo(items, q, filters)
            await run_in_threadpool(_attach_state, items, resolver)
        head = await run_in_threadpool(
            _first_page_extras, items, hesitant, bot_id, channel, account_id, others
        )
        if not channels:
            # The 5-second refresh already holds the channel list (it changes only when a pack is
            # installed), and with pack logos it is the heaviest part of page one, so a tick skips it.
            head.pop('channels', None)
        return {
            'ok': True,
            'items': items,
            'who_counts': who_counts,
            'total': total,
            **head,
            'phone_lookup': phone_lookup,
        }

    @router.get('/conversations/insights')
    async def conversations_insights(
        days: int = 7,
        date_from: str = Query('', alias='from'),
        date_to: str = Query('', alias='to'),
        account: str = '',
    ):
        """Stats tab (Chatbot v5): this period against the equally long one just before it, plus
        "needs you" right now and the bot names. The period is `from`..`to` (both days counted, the
        date range picker), otherwise the last `days` (1, 7 or 30) counted from midnight of the server's
        day. `account` keeps a single inbox account."""
        now = time.time()
        since, until = _day_range(date_from, date_to)
        if since and until:
            span = max(1, round((until - since) / 86400))
            until = min(until, now)
        else:
            span = days if days in (1, 7, 30) else 7
            today = time.localtime()
            midnight = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
            since = midnight - (span - 1) * 86400
            until = now
        # Counted on a worker thread: a busy inbox's month takes a while and the server must not wait.
        return await run_in_threadpool(_insights, since, until, span, account)

    @router.get('/conversations/stats')
    async def conversations_stats(bot_id: str = '', channel: str = '', account_id: str = ''):
        stats = conversations.thong_ke(bot_id=bot_id, channel=channel, account_id=account_id)
        return {'ok': True, 'stats': stats}

    # One-tap morning report (morning_report.py, radar weapon 3). These routes must be declared ahead
    # of /conversations/{conv_id}, which would otherwise swallow the path.
    morning_report.wire(needs_you=_count_needs_you)

    @router.get('/conversations/morning-report')
    async def conversations_morning_report():
        """Morning report switch and time (Stats tab). It stays off until the owner turns it on."""
        return _morning_state(morning_report.settings())

    @router.post('/conversations/morning-report')
    async def conversations_morning_report_set(
        action: str = Form('save'),
        on: str = Form(''),
        at: str = Form(''),
        pos: str = Form(''),
        zalo: str = Form(''),
    ):
        """`action=save` stores the switch (`on`: "1"/"0"), the time (`at`, "HH:MM"), the POS sales
        box (`pos`: "1"/"0") and the Zalo copy box (`zalo`, likewise); an empty value leaves that one
        unchanged. `action=send` writes and sends today's report now, switch or not, so the owner
        can see one."""
        if action == 'send':
            sent = await morning_report.send_now()
            if not sent['ok'] and sent['error'] == 'no_channel':
                sent['error'] = localefmt.chu(
                    'Chưa gửi được: Naota chưa sẵn sàng gửi thông báo',
                    'Not sent: Naota cannot send notices yet',
                )
            return sent
        saved = morning_report.save(
            on=_optional_switch(on),
            at=at or None,
            pos=_optional_switch(pos),
            zalo=_optional_switch(zalo),
        )
        return _morning_state(saved)

    # Inbox tags, also declared ahead of /conversations/{conv_id}, which would catch "tags".
    @router.get('/conversations/tags')
    async def conversations_tags():
        """The owner's inbox tags, each with the number of chats carrying it, and the colour palette."""
        return {
            'ok': True,
            'tags': conversations.list_tags(),
            'colors': list(conversations.TAG_COLORS),
        }

    @router.post('/conversations/tags')
    async def conversations_tag_create(name: str = Form(...), color: str = Form('')):
        tag, err = conversations.create_tag(name, color)
        if not tag:
            return _tag_error(err)
        return {'ok': True, 'tag': tag, 'tags': conversations.list_tags()}

    @router.post('/conversations/tags/{tag_id}')
    async def conversations_tag_update(
        tag_id: int, name: Optional[str] = Form(None), color: Optional[str] = Form(None)
    ):
        """Rename a tag, recolour it, or both (whatever is left out stays)."""
        ok, err = conversations.update_tag(tag_id, name=name, color=color)
        if not ok:
            return _tag_error(err)
        return {'ok': True, 'tags': conversations.list_tags()}

    @router.delete('/conversations/tags/{tag_id}')
    async def conversations_tag_delete(tag_id: int):
        """Delete a tag, which also takes it off every chat."""
        if not conversations.delete_tag(tag_id):
            return _tag_error('missing')
        return {'ok': True, 'tags': conversations.list_tags()}

    @router.get('/conversations/channels')
    async def conversations_channels():
        """Alias of GET /channels/accounts: every channel account in one shape."""
        return {
            'ok': True,
            'accounts': channels_routes._tai_khoan_thong_nhat(),
            'channels': channels.cho_giao_dien(),
        }

    @router.post('/conversations/zalo/{conn_id}/watch')
    async def conversations_zalo_watch(conn_id: str, on: str = Form('1')):
        """Older alias of POST /channels/accounts/{id}/watch for personal Zalo."""
        personal_zalo = channels.module('zalo_personal')
        if not personal_zalo:
            message = localefmt.chu(
                'kênh Zalo cá nhân chưa có trong sổ',
                'the personal Zalo channel is not in the registry',
            )
            return JSONResponse({'ok': False, 'error': message}, status_code=400)
        result = personal_zalo.bat(conn_id, str(on).strip().lower() in ('1', 'true', 'on', 'yes'))
        if result.get('ok'):
            return result
        return JSONResponse(result, status_code=400)

    @router.get('/conversations/{conv_id}')
    async def conversations_detail(conv_id: int):
        detail = conversations.chi_tiet(conv_id)
        if not detail:
            return _not_found()
        return {'ok': True, 'conversation': detail}

    @router.get('/conversations/{conv_id}/messages')
    async def conversations_messages(
        conv_id: int, limit: int = 100, before: int = 0, after: int = 0, read: int = 0
    ):
        """A chat's messages, oldest first.

        By default the `limit` NEWEST; `before=<id>` gives the ones older than that id (scrolling up);
        `after=<id>` only the ones newer than that id, for the 5-second refresh. `has_more` says
        whether anything older than the first returned message exists.

        `read=1` marks the chat read first, as POST /read does, so opening a chat takes one round trip
        and the returned state (who handles it, unread count) already reflects the open."""
        if read and not conversations.danh_dau_da_doc(conv_id):
            return _not_found()
        detail = conversations.chi_tiet(conv_id)
        if not detail:
            return _not_found()
        _attach_state([detail], _WhoResolver(_hesitant()))
        polling = after > 0
        opening = not polling and not before
        # Cards are refreshed only when the chat is opened (page one), never on the poll or scroll-up.
        if opening:
            if _post_card_due(detail):
                asyncio.create_task(_fill_post_card(dict(detail)))
            elif _ad_card_due(detail):
                asyncio.create_task(_fill_ad_card(dict(detail)))
        msgs = conversations.tin_nhan(conv_id, limit=limit, before_id=before, after_id=after)
        bot_id = str(detail.get('bot_id') or '')
        detail['bot_name'] = _bot_label(bot_id)
        # The agent's own icon for its bubbles. Each message keeps the icon it went out with
        # (`metadata.bot_icon`); this covers messages written before that field existed.
        if bot_id:
            detail['bot_icon'] = str((chatbot_store.get_bot(bot_id) or {}).get('icon') or '')
        else:
            detail['bot_icon'] = ''
        # Why the bot stayed quiet is about the chat's REAL last customer message, not the last one
        # returned: a poll may return nothing, and a scroll-up batch never contains the last message.
        tail = msgs if opening else conversations.tin_nhan(conv_id, limit=1)
        # Pinned messages ride along so a pin made in another tab shows on the next beat; a chat
        # without pins costs nothing extra.
        pins = conversations.pins_of(conv_id) if detail.get('pin_ids') else []
        silence = _bot_silence(detail, tail)
        if polling:
            has_more = False
        else:
            has_more = bool(msgs) and conversations.co_tin_cu(conv_id, msgs[0]['id'])
        # `bot_running` lets the page enable "Trả lời giúp tin này", or explain why it is off.
        running = bool(bot_id and (_DEPS.bot_status(bot_id) or {}).get('running'))
        return {
            'ok': True,
            'conversation': detail,
            'messages': msgs,
            'pins': pins,
            'bot_silence': silence,
            'has_more': has_more,
            'bot_running': running,
        }

    @router.post('/conversations/{conv_id}/read')
    async def conversations_read(conv_id: int):
        if not conversations.danh_dau_da_doc(conv_id):
            return _not_found()
        return {'ok': True}

    @router.post('/conversations/{conv_id}/unread')
    async def conversations_unread(conv_id: int):
        """Mark a chat unread again (row menu). Opening it marks it read, as `/read` always has."""
        if not conversations.mark_unread(conv_id):
            return _not_found()
        return {'ok': True, 'conversation': conversations.chi_tiet(conv_id)}

    @router.post('/conversations/{conv_id}/hide')
    async def conversations_hide(conv_id: int, hidden: str = Form('1')):
        """Hide a chat from the inbox list (hidden=1) or bring it back (hidden=0). A new customer
        message brings it back by itself."""
        if not conversations.set_hidden(conv_id, _switched_on(hidden)):
            return _not_found()
        return {'ok': True, 'conversation': conversations.chi_tiet(conv_id)}

    @router.post('/conversations/{conv_id}/pin')
    async def conversations_pin(conv_id: int, pinned: str = Form('1')):
        """Pin a chat to the top of the inbox (pinned=1) or unpin it (pinned=0)."""
        if not conversations.dat_ghim(conv_id, _switched_on(pinned)):
            return _not_found()
        return {'ok': True, 'conversation': conversations.chi_tiet(conv_id)}

    @router.get('/conversations/{conv_id}/pins')
    async def conversations_pins(conv_id: int):
        """Messages pinned in this chat; the first is the one shown in the bar above the messages."""
        if not conversations.chi_tiet(conv_id):
            return _not_found()
        return {'ok': True, 'pins': conversations.pins_of(conv_id), 'max': conversations.MAX_PINS}

    @router.post('/conversations/{conv_id}/pins')
    async def conversations_pin_message(
        conv_id: int, message_id: int = Form(...), action: str = Form('pin')
    ):
        """Pin one message of this chat (`action=pin`, it goes on top), unpin it (`unpin`) or move it
        to the top (`top`). Only in Naota: nothing is pinned on the channel itself."""
        action = str(action or '').strip().lower()
        if action not in ('pin', 'unpin', 'top'):
            return JSONResponse({'ok': False, 'error': 'bad action'}, status_code=400)
        pins, err = conversations.set_message_pin(conv_id, message_id, action)
        if err == 'too_many':
            return JSONResponse(
                {'ok': False, 'error': 'too_many', 'max': conversations.MAX_PINS}, status_code=409
            )
        if err:
            return _not_found()
        return {'ok': True, 'pins': pins}

    @router.post('/conversations/{conv_id}/tags')
    async def conversations_set_tag(conv_id: int, tag_id: int = Form(...), on: str = Form('1')):
        """Put a tag on this chat (on=1) or remove it (on=0). Answers with the chat's tags."""
        tags = conversations.set_conversation_tag(conv_id, tag_id, _switched_on(on))
        if tags is None:
            return _not_found()
        return {'ok': True, 'tags': tags}

    @router.post('/conversations/{conv_id}/reply')
    async def conversations_reply(conv_id: int, text: str = Form(...), reply_to: int = Form(0)):
        """The owner answers a customer straight from the inbox (Chatbot V2, V1.2).

        It goes out through the channel's `gui` ability in the registry: Telegram/Zalo bots send with
        the account token, personal Zalo through MCP as the owner. Once sent it is stored as a `human`
        message and, when a bot is answering this chat in A.I. mode, the chat is TAKEN OVER at once
        (switched to `human`): a person just typed by hand, and a bot jumping in on the next line would
        give the customer two voices at once. `tiep_quan: true` lets the page say so."""
        result = await owner_reply(conv_id, text, reply_to=reply_to)
        if result.get('ok'):
            return result
        return JSONResponse(result, status_code=_reply_status(result))

    @router.post('/conversations/{conv_id}/private-reply')
    async def conversations_private_reply(
        conv_id: int, text: str = Form(...), comment_id: str = Form('')
    ):
        """Message a Facebook or Instagram commenter privately from their comment thread (Meta's
        Private Replies).

        The message reaches the person's Messenger (or Instagram) inbox from the Page. Meta allows ONE
        per comment, within 7 days of it; once the person answers it is an ordinary Messenger chat with
        the Page. It is recorded twice: in the comment thread (marked private, so the owner sees what
        went out and to which comment) and in the Messenger chat it opens, where the person's answer
        will land. That chat is taken over like any chat the owner types in, so the bot does not cut
        into the owner's own conversation."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        if not _is_comment_thread(c):
            refusal = _failure(
                'not_comment',
                'Chỉ nhắn riêng được từ một hội thoại bình luận Facebook hoặc Instagram',
                'Only a Facebook or Instagram comment thread can send a private message',
            )
            return JSONResponse(refusal, status_code=400)
        on_instagram = str(c.get('external_chat_id') or '').startswith('igc:')
        txt = str(text or '').strip()
        if not txt:
            return JSONResponse(
                {'ok': False, 'error': localefmt.chu('tin rỗng', 'empty message')}, status_code=400
            )
        msgs = conversations.tin_nhan(conv_id, limit=200)
        target, all_used = _private_target(msgs, str(comment_id or '').strip())
        if not target:
            if all_used:
                refusal = _failure(
                    'already_sent',
                    'Mọi bình luận trong hội thoại này đã được nhắn riêng. Messenger chỉ cho nhắn '
                    'riêng một lần mỗi bình luận; khách trả lời là tiếp tục được trong hội thoại '
                    'Messenger.',
                    'Every comment in this thread already got its private message. Messenger allows '
                    'one per comment; once the person answers, carry on in the Messenger chat.',
                )
                return JSONResponse(refusal, status_code=409)
            refusal = _failure(
                'no_comment',
                'Không tìm thấy bình luận nào của khách',
                'No comment from the customer found',
            )
            return JSONResponse(refusal, status_code=400)
        raw = _raw_account_id(c)
        import messenger_bot

        page_bot = messenger_bot.MessengerBot(
            channel_accounts.get_token(raw), '', None, giau_trang_thai=True
        )
        comment_ref = str(target.get('external_message_id'))
        sent = await page_bot.private_reply(comment_ref, txt)
        if not sent.get('ok'):
            failed = {
                'ok': False,
                'code': 'send_failed',
                'error': sent.get('error') or _not_sent_text(),
            }
            return JSONResponse(failed, status_code=400)
        # The message itself lives only in the private chat. The comment gets a mark (`private_sent`,
        # and `private_dm` once that chat exists) so its "Message privately" button opens the chat later.
        dm_id = 0
        recipient = sent.get('recipient_id') or ''
        if recipient and on_instagram:
            # The Instagram chat it opens uses the same `ig:` id the webhook gives the person's answer.
            recipient = 'ig:' + recipient
        if recipient:
            record = {
                'channel': 'messenger',
                'account_id': raw,
                'account_name': c.get('account_name') or '',
                'bot_id': c.get('bot_id') or '',
                'sender_type': 'human',
                'sender_name': 'Bạn',
                'message_type': 'text',
                'text': txt,
                'external_chat_id': recipient,
                'chat_type': 'private',
                'chat_title': str(target.get('sender_name') or c.get('customer_name') or ''),
                'external_message_id': sent.get('message_id') or '',
                'metadata': {
                    'tu_naota': True,
                    'from_comment': comment_ref,
                    'from_comment_text': str(target.get('text') or '')[:300],
                    'from_comment_chat': int(conv_id),
                },
            }
            written = conversations.ghi_su_kien(record, dem_chua_doc=False)
            dm_id = int(written.get('conversation_id') or 0)
            if dm_id and c.get('bot_id'):
                dm_chat = conversations.chi_tiet(dm_id) or {}
                if str(dm_chat.get('mode') or 'ai') == 'ai':
                    conversations.dat_che_do(dm_id, 'human')
        if target.get('id'):
            conversations.set_message_meta(
                int(target['id']), {'private_sent': True, 'private_dm': dm_id or None}
            )
        return {
            'ok': True,
            'comment_id': comment_ref,
            'dm_conversation_id': dm_id,
            'conversation': conversations.chi_tiet(conv_id),
        }

    @router.get('/conversations/{conv_id}/private-chat')
    async def conversations_private_chat(conv_id: int, comment_id: str = ''):
        """The private chat a comment's "Message privately" button opens: `dm_conversation_id` when the
        commenter already has one from a private reply to this comment, else 0 together with
        `can_send` (Meta allows one private message per comment). Only Facebook and Instagram comment
        threads have it."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        if not _is_comment_thread(c):
            return {'ok': True, 'dm_conversation_id': 0, 'can_send': False}
        msgs = conversations.tin_nhan(conv_id, limit=200)
        wanted = str(comment_id or '').strip()
        target, _all_used = _private_target(msgs, wanted)
        dm_id = 0
        if wanted:
            account_key = str(c.get('channel_account_id') or '')
            dm_id = conversations.private_chat_of_comment(account_key, wanted)
        already = bool(dm_id)
        if not already:
            already = any(
                str((m.get('metadata') or {}).get('private_reply_to') or '') == wanted for m in msgs
            )
        if not already:
            already = bool(target and (target.get('metadata') or {}).get('private_sent'))
        return {
            'ok': True,
            'dm_conversation_id': dm_id,
            'can_send': bool(target) and not already,
            'name': str((target or {}).get('sender_name') or c.get('customer_name') or ''),
        }

    # Profile, block and delete; `conversation_actions` knows what each platform allows.
    @router.get('/conversations/{conv_id}/profile')
    async def conversations_profile(conv_id: int):
        _chat, result, refusal = await _platform_action(conv_id, 'profile')
        if refusal is not None:
            return refusal
        return result

    @router.post('/conversations/{conv_id}/send-file')
    async def conversations_send_file(
        conv_id: int, file: UploadFile = File(...), text: str = Form('')
    ):
        """The owner sends one picture or file from the inbox (+ button), optionally with a caption.
        See `owner_send_file`: as with typing, the chat is taken from its bot."""
        data = await file.read(MAX_SENT_FILE + 1)
        result = await owner_send_file(conv_id, file.filename or '', data, text)
        if result.get('ok'):
            return result
        code = result.get('code')
        if code == 'not_found':
            status = 404
        elif code == 'too_big':
            status = 413
        else:
            status = 400
        return JSONResponse(result, status_code=status)

    @router.post('/conversations/{conv_id}/rename')
    async def conversations_rename(conv_id: int, name: str = Form(...)):
        """Rename a chat; see `rename_conversation`."""
        result = await rename_conversation(conv_id, name)
        if result.get('ok'):
            return result
        return JSONResponse(result, status_code=_reply_status(result))

    @router.post('/conversations/{conv_id}/block')
    async def conversations_block(conv_id: int):
        """Block on the platform where it is allowed (Messenger, a personal Zalo chat), otherwise in
        Naota alone. Either way the bot keeps quiet here, the chat leaves the inbox and new messages
        from it stay out of view."""
        c, result, refusal = await _platform_action(conv_id, 'block')
        if refusal is not None:
            return refusal
        # Note who was answering, so Unblock returns the chat to how it was.
        conversations._set_meta_key(conv_id, 'blocked_prev_mode', str(c.get('mode') or 'ai'))
        conversations.dat_che_do(conv_id, 'human')
        conversations._set_meta_key(conv_id, 'blocked', True)
        conversations.set_hidden(conv_id, True)
        return {
            'ok': True,
            'remote': bool(result.get('remote')),
            'conversation': conversations.chi_tiet(conv_id),
        }

    @router.post('/conversations/{conv_id}/unblock')
    async def conversations_unblock(conv_id: int):
        c, result, refusal = await _platform_action(conv_id, 'unblock')
        if refusal is not None:
            return refusal
        earlier_mode = str((c.get('metadata') or {}).get('blocked_prev_mode') or '')
        if earlier_mode and earlier_mode != 'human':
            conversations.dat_che_do(conv_id, earlier_mode)
        conversations._set_meta_key(conv_id, 'blocked', None)
        conversations._set_meta_key(conv_id, 'blocked_prev_mode', None)
        conversations.set_hidden(conv_id, False)
        return {
            'ok': True,
            'remote': bool(result.get('remote')),
            'conversation': conversations.chi_tiet(conv_id),
        }

    @router.post('/conversations/{conv_id}/leave')
    async def conversations_leave(conv_id: int):
        """Leave the group on its platform (a Zalo group), then delete the chat from Naota for good
        (it used to stay, marked and hidden). If the platform refuses, nothing is deleted here."""
        _chat, _result, refusal = await _platform_action(conv_id, 'leave')
        if refusal is not None:
            return refusal
        conversations.delete_conversation(conv_id, quiet_s=LEAVE_QUIET_S)
        return {'ok': True, 'deleted': True}

    @router.post('/conversations/{conv_id}/delete')
    async def conversations_delete(conv_id: int):
        """Delete on the platform where it is allowed (a comment, a Zalo conversation), then from the
        inbox. If the platform refuses, nothing is deleted here."""
        _chat, result, refusal = await _platform_action(conv_id, 'delete_remote')
        if refusal is not None:
            return refusal
        conversations.delete_conversation(conv_id)
        return {'ok': True, 'remote': bool(result.get('remote'))}

    @router.post('/conversations/{conv_id}/ai-reply')
    async def conversations_ai_reply(
        conv_id: int,
        mode: str = Form('send'),
        instruction: str = Form(''),
        stream: str = Form(''),
        private_to: str = Form(''),
    ):
        """See `_ai_reply`. With `stream=1` (the inbox, 2026-11-18) the answer is a
        `text/event-stream`: `{"type": "stage", "stage": code}` lines while the A.I. works, then one
        `{"type": "done", "status": <http status>, "body": <the JSON answer>}`. A draft takes many
        seconds, and without stages the owner watched a frozen button and wondered whether it broke.
        Leaving the page never cancels the work: the draft is still saved."""
        if str(stream).strip() not in ('1', 'true'):
            status, body = await _ai_reply(conv_id, mode, instruction, None, private_to)
            if status == 200:
                return body
            return JSONResponse(body, status_code=status)
        events: asyncio.Queue = asyncio.Queue()

        async def report_stage(code):
            await events.put({'type': 'stage', 'stage': str(code or '')})

        async def work():
            try:
                status, body = await _ai_reply(conv_id, mode, instruction, report_stage, private_to)
            except Exception as exc:  # noqa: BLE001 - the page must get the error instead of hanging
                status = 500
                body = {
                    'ok': False,
                    'code': 'engine',
                    'error': f'{type(exc).__name__}: {str(exc)[:200]}',
                }
            await events.put({'type': 'done', 'status': status, 'body': body})
            await events.put(None)

        task = asyncio.create_task(work())
        _AI_REPLY_JOBS.add(task)
        task.add_done_callback(_AI_REPLY_JOBS.discard)

        async def stream_lines():
            item = await events.get()
            while item is not None:
                yield 'data: ' + json.dumps(item, ensure_ascii=False) + '\n\n'
                item = await events.get()

        return StreamingResponse(
            stream_lines(),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    @router.post('/conversations/{conv_id}/mode')
    async def conversations_mode(conv_id: int, mode: str = Form(...)):
        """ai | human | waiting | closed | draft. `human`: a person takes over and the bot keeps
        quiet in this chat. `draft` (Chatbot v5): the bot writes its reply and waits for the owner. A
        waiting draft survives a mode change (the owner may still send it, and Undo restores the old
        mode with its draft); /reply and /draft clear it."""
        ok, err = conversations.dat_che_do(conv_id, mode)
        if ok:
            return {'ok': True, 'conversation': _detail_with_state(conv_id)}
        # A valid mode that still failed can only mean the chat does not exist. The error text is not
        # inspected, since it follows the interface language.
        known_mode = str(mode or '').strip().lower() in conversations.CHE_DO
        return JSONResponse({'ok': False, 'error': err}, status_code=404 if known_mode else 400)

    @router.post('/conversations/{conv_id}/ai')
    async def conversations_ai(conv_id: int, on: str = Form('1')):
        """Let the bot on duty answer in this chat (on=1) or turn it off here (on=0), Chatbot v5. The
        bot's audience is otherwise untouched: see `chatbot_store.allow_patch`. Allowing also clears
        the chat from the approval queue."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        bot_id = str(c.get('bot_id') or '')
        bot = chatbot_store.get_bot(bot_id) if bot_id else None
        if not bot:
            refusal = _failure(
                'no_bot', 'Cuộc chat này chưa có bot nào trực', 'No bot is on duty in this chat'
            )
            return JSONResponse(refusal, status_code=400)
        allow = _switched_on(on)
        chat_id = str(c.get('external_chat_id') or '')
        chat_type = str(c.get('chat_type') or 'private')
        patch = chatbot_store.allow_patch(bot, chat_type, chat_id, allow)
        ok, err = chatbot_store.update_bot(bot_id, patch)
        if not ok:
            return JSONResponse({'ok': False, 'error': err}, status_code=400)
        # The bot's lists keep only ids that look like a real platform chat id. If this one was
        # dropped, the switch did not move although the screen would say "done"; report it instead.
        now_allowed = chatbot_store.chat_allowed(
            chatbot_store.get_bot(bot_id), chat_type, chat_id, inbox_state.raw_account(c)
        )
        if now_allowed != allow:
            refusal = _failure(
                'chat_id',
                'Không đổi được A.I. riêng cho cuộc chat này (mã cuộc chat không hợp lệ). '
                'Đổi ở cài đặt bot.',
                'Could not change the A.I. for this chat alone (its chat id is not valid). '
                'Change it in the bot settings.',
            )
            return JSONResponse(refusal, status_code=400)
        if _DEPS.drop_pending:
            try:
                _DEPS.drop_pending(bot_id, chat_id)
            except Exception:  # noqa: BLE001
                pass
        return {'ok': True, 'conversation': _detail_with_state(conv_id)}

    @router.post('/conversations/{conv_id}/reply-when')
    async def conversations_reply_when(conv_id: int, value: str = Form('')):
        """When the A.I. speaks in THIS group (inbox Info panel): `mention`, `auto` or `always` for this
        group alone; empty returns it to the bot's own setting, which every other group keeps
        following. Only for a group with a bot on duty."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        bot_id = str(c.get('bot_id') or '')
        if not bot_id or not chatbot_store.get_bot(bot_id):
            refusal = _failure(
                'no_bot', 'Cuộc chat này chưa có bot nào trực', 'No bot is on duty in this chat'
            )
            return JSONResponse(refusal, status_code=400)
        if str(c.get('chat_type') or '') != 'group':
            refusal = _failure(
                'not_group', 'Chỉ nhóm mới có cài đặt này', 'Only a group has this setting'
            )
            return JSONResponse(refusal, status_code=400)
        choice = str(value or '').strip().lower()
        if choice and choice not in conversations.CHAT_REPLY_WHEN_VALUES:
            message = localefmt.chu('Lựa chọn không hợp lệ', 'Not a valid choice')
            return JSONResponse({'ok': False, 'error': message}, status_code=400)
        conversations.set_chat_reply_when(conv_id, choice, bot_id)
        return {'ok': True, 'conversation': _detail_with_state(conv_id)}

    @router.post('/conversations/{conv_id}/note')
    async def conversations_note(conv_id: int, note: str = Form('')):
        """The owner's note about this chat's customer (Chatbot v5 Info panel; only the owner sees it)."""
        if not conversations.set_note(conv_id, note):
            return _not_found()
        return {'ok': True, 'conversation': _detail_with_state(conv_id)}

    @router.post('/conversations/{conv_id}/order-draft')
    async def conversations_order_draft(
        conv_id: int, action: str = Form(...), fields: str = Form(''), tool: str = Form('')
    ):
        """Draft order from this private chat (Info panel). `action=make` has the background model fill
        one from the recent messages (each value tied to the words it came from); `action=approve`
        keeps the owner's corrections (`fields`, JSON) and marks it approved; `action=discard` deletes
        it. `action=pos_preview` shows what the POS would receive (`tool`: which order tool, the first
        when empty) and the fields still missing; `action=pos_push` sends the approved draft to that
        tool (order_push.py). Nothing ever goes to the customer."""
        import order_draft

        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        if action in ('pos_preview', 'pos_push'):
            return await _order_pos(conv_id, c, action, str(tool or '').strip()[:128])
        if action == 'discard':
            order_draft.discard(conv_id)
            return {'ok': True, 'conversation': _detail_with_state(conv_id)}
        if action == 'approve':
            try:
                edited = json.loads(fields) if fields else {}
            except ValueError:
                edited = None
            if not isinstance(edited, dict):
                message = localefmt.chu('Dữ liệu đơn không hợp lệ', 'The order data is not valid')
                return JSONResponse({'ok': False, 'error': message}, status_code=400)
            approved = order_draft.approve(conv_id, edited)
            if not approved.get('ok'):
                if approved.get('code') == 'no_items':
                    message = localefmt.chu(
                        'Đơn cần ít nhất một món', 'The order needs at least one item'
                    )
                else:
                    message = localefmt.chu(
                        'Không còn đơn nháp để duyệt', 'There is no draft order to approve'
                    )
                return JSONResponse(
                    {'ok': False, 'code': approved.get('code'), 'error': message}, status_code=400
                )
            return {'ok': True, 'conversation': _detail_with_state(conv_id)}
        if action != 'make':
            message = localefmt.chu(
                'action phải là make, approve, discard, pos_preview hoặc pos_push',
                'action must be make, approve, discard, pos_preview or pos_push',
            )
            return JSONResponse({'ok': False, 'error': message}, status_code=400)
        if not _DEPS.order_draft_ask:
            refusal = _failure(
                'no_engine', 'Model nền chưa sẵn sàng', 'The background model is not ready'
            )
            return JSONResponse(refusal, status_code=503)
        made = await order_draft.make(conv_id, _DEPS.order_draft_ask)
        if not made.get('ok'):
            code = made.get('code')
            wording = _DRAFT_MAKE_ERRORS.get(code, _DRAFT_MAKE_FALLBACK)
            return JSONResponse(
                {'ok': False, 'code': code, 'error': localefmt.chu(*wording)},
                status_code=503 if code == 'failed' else 400,
            )
        return {
            'ok': True,
            'dropped': int(made['draft'].get('dropped') or 0),
            'conversation': _detail_with_state(conv_id),
        }

    @router.post('/conversations/{conv_id}/contact')
    async def conversations_contact(conv_id: int, field: str = Form(...), value: str = Form('')):
        """The owner edits the customer's phone (`field=phone`) or email (`field=email`) from the Info
        panel; an empty value clears it. Anything that is not a phone or email is refused (400) and
        nothing changes."""
        result = conversations.set_contact(conv_id, field, value)
        if not result.get('ok'):
            if result.get('code') == 'not_found':
                return _not_found()
            return JSONResponse(result, status_code=400)
        return {
            'ok': True,
            'phone': result['phone'],
            'email': result['email'],
            'conversation': _detail_with_state(conv_id),
        }

    @router.post('/conversations/{conv_id}/draft')
    async def conversations_draft(
        conv_id: int, action: str = Form(...), text: str = Form(''), learn: str = Form('')
    ):
        """The A.I.'s waiting draft (Chatbot v5): `action=send` sends `text` (possibly edited by the
        owner) as the bot's reply and stores it in the inbox as the bot's words; `action=discard`
        throws it away. Both clear the stored draft.

        `learn=1` (the ticked "Bot học câu này", 2026-11-19): when the draft carried an order from the
        owner or the owner rewrote it, the sent reply joins the Agent's knowledge; `learned` reports it."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        if action == 'discard':
            conversations.clear_draft(conv_id)
            return {'ok': True, 'conversation': _detail_with_state(conv_id)}
        if action != 'send':
            message = localefmt.chu(
                'action phải là send hoặc discard', 'action must be send or discard'
            )
            return JSONResponse({'ok': False, 'error': message}, status_code=400)
        txt = str(text or '').strip()
        if not txt:
            return JSONResponse(
                {'ok': False, 'error': localefmt.chu('tin rỗng', 'empty message')}, status_code=400
            )
        limit = conversations.MAX_CHU
        if len(txt) > limit:
            message = localefmt.chu(
                f'tin dài quá {limit} ký tự', f'message longer than {limit} characters'
            )
            return JSONResponse({'ok': False, 'error': message}, status_code=400)
        msgs = conversations.tin_nhan(conv_id, limit=30)
        last = None
        for msg in reversed(msgs):
            if msg.get('sender_type') == 'customer':
                last = msg
                break
        ok, error = await _send_text(c, txt, echo_guard=True, reply_to=last)
        if not ok:
            failed = {'ok': False, 'code': 'send_failed', 'error': error or _not_sent_text()}
            return JSONResponse(failed, status_code=400)
        recorded = False
        if c.get('bot_id') and _DEPS.manual_done and _DEPS.manual_meta:
            try:
                _DEPS.manual_done(c, msgs, txt, _DEPS.manual_meta(c, last or {}))
                recorded = True
            except Exception:  # noqa: BLE001 - it went out; a failed record must not look like a failed send
                recorded = False
        if not recorded:
            conversations.ghi_su_kien(
                {
                    **_record_fields(c),
                    'sender_type': 'ai',
                    'sender_name': 'Bot',
                    'message_type': 'text',
                    'text': txt,
                    'metadata': {'tu_naota': True, 'draft': True},
                }
            )
        learned = False
        wants_learning = str(learn).strip().lower() in _TRUTHY_WORDS
        if wants_learning and c.get('bot_id') and _DEPS.learn_owner:
            stored_draft = conversations.draft_of(c) or {}
            try:
                outcome = await asyncio.to_thread(
                    _DEPS.learn_owner,
                    c,
                    msgs,
                    txt,
                    str(stored_draft.get('instruction') or ''),
                    str(stored_draft.get('text') or ''),
                )
                learned = bool((outcome or {}).get('learned'))
            except Exception:  # noqa: BLE001 - it went out; learning is a bonus
                learned = False
        conversations.clear_draft(conv_id)
        return {'ok': True, 'learned': learned, 'conversation': _detail_with_state(conv_id)}

    @router.get('/conversations/{conv_id}/media')
    async def conversations_media(conv_id: int, p: str = Query(...), dl: int = Query(0)):
        """A picture or file a CUSTOMER sent that the channel downloaded: the inbox shows pictures in
        the chat and offers files for download.

        The path is already in the message ("[... đã tải về: <path>]"). Only a file truly inside
        inbox/ or attachments/ of this chat's own brain is served (resolved before comparing, so `..`
        or a symlink cannot climb out). Login is required, as on every route."""
        c = conversations.chi_tiet(conv_id)
        if not c:
            return _not_found()
        missing = localefmt.chu('không có file đó', 'no such file')
        try:
            target = Path(str(p or '')).expanduser().resolve()
        except (OSError, ValueError):
            return _not_found(missing)
        if not target.is_file():
            return _not_found(missing)
        allowed = any(root == target.parent or root in target.parents for root in _media_roots(c))
        if not allowed:
            return _not_found(missing)
        if dl or target.suffix.lower() not in _INLINE_SUFFIXES:
            return FileResponse(str(target), filename=target.name)
        kind = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
        response = FileResponse(str(target), media_type=kind)
        response.headers['Content-Disposition'] = 'inline'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    app.include_router(router)
