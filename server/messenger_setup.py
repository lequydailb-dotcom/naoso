"""Connecting a Facebook Page to Naota, and checking that the connection still works.

The channel code is in `messenger_bot` and `channels/messenger`. Owners rarely
broke that; they broke the manual setup around it on developers.facebook.com:

  - a USER token pasted where a PAGE token belongs (Graph error 100 during the
    check, error 210 once the bot subscribes the Page or replies);
  - a short-lived token that is dead an hour later;
  - an app webhook saved without the `messages` field, so Meta never calls
    Naota and the bot looks fine while hearing nothing;
  - a token lacking `pages_read_engagement` / `pages_manage_metadata`.

Here those manual steps are Graph API calls. `connect()` needs only what an
owner can copy from Meta (Page id, App id, App secret and any user or Page
token from Graph API Explorer). It derives a Page token that never expires,
registers the app webhook with the right fields, subscribes the Page and ends
with the same checklist `check()` builds. `check()` runs that checklist again
for a saved account, so the dashboard card and the `messenger_check` tool read
the same answer.

No token is ever printed or returned: results hold ids, names, scopes and dates.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime
from typing import Optional

import httpx

import localefmt
from messenger_bot import (
    CHANNEL,
    ECHO_FIELD,
    FEED_FIELD,
    META_CLOCK,
    REFERRAL_FIELD,
    GRAPH,
    IG_OBJECT,
    IG_WEBHOOK_FIELDS,
    STANDBY_FIELD,
    SUBSCRIBED_FIELDS,
    _explain_error,
    appsecret_proof,
    registered,
    subscribe_page,
    whoami,
)

WEBHOOK_PATH = '/messenger/webhook'
# Scopes the bot uses while running. `pages_show_list` matters only while the
# Page token is being derived, so the run-time check leaves it out.
REQUIRED_SCOPES = ('pages_messaging', 'pages_manage_metadata', 'pages_read_engagement')
WEBHOOK_FIELDS = tuple(SUBSCRIBED_FIELDS.split(','))
# Optional extras; each one missing is a warning row, never a red one.
COMMENT_SCOPES = ('pages_read_user_content', 'pages_manage_engagement')  # read and answer comments
POST_SCOPES = ('pages_manage_posts',)  # post with the Facebook Pages tools on this connection
IG_SCOPES = ('instagram_basic', 'instagram_manage_messages', 'instagram_manage_comments')
INSIGHTS_SCOPES = ('read_insights',)  # reach, saves, clicks; ticked on the login when wanted
# The delivery check: read the Page's own inbox back and compare it with what Naota holds.
INBOUND_WINDOW_S = 24 * 3600
INBOUND_GRACE_S = 600  # a newer message may still be in a bot's quiet wait or turn queue
INBOUND_SKEW_S = 60  # tolerated clock gap between Meta and this server
INBOUND_CONVERSATIONS = 25
INBOUND_MESSAGES = 10
INBOUND_FIELDS = f'updated_time,messages.limit({INBOUND_MESSAGES}){{id,created_time,from,message}}'

_GRAPH_TIME_FORMAT = '%Y-%m-%dT%H:%M:%S%z'


def _app_token(app_id: str, app_secret: str) -> str:
    return f'{app_id}|{app_secret}'


def _err(d: dict, fallback: str = '') -> str:
    """Owner-readable text for the Graph error inside response `d`."""
    error = (d or {}).get('error') or {}
    message = error.get('message') or fallback
    return _explain_error(error.get('code'), message, error.get('error_subcode'))


def _failure(exc: Exception) -> dict:
    """A transport failure dressed as a Graph error, so every caller handles one shape."""
    return {'error': {'message': f'{type(exc).__name__}: {exc}'}}


async def _get(client, path: str, params: dict) -> dict:
    try:
        response = await client.get(f'{GRAPH}/{path}', params=params)
        META_CLOCK.note(response)  # every GET answer carries Meta's Date, used for the clock check
        return response.json() or {}
    except Exception as exc:
        return _failure(exc)


async def _post(client, path: str, params: dict) -> dict:
    try:
        response = await client.post(f'{GRAPH}/{path}', params=params)
        return response.json() or {}
    except Exception as exc:
        return _failure(exc)


def _succeeded(d: dict) -> bool:
    return not d.get('error') and bool(d.get('success'))


def _refusal(vi: str, en: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(vi, en)}


async def debug_token(client, token: str, app_id: str = '', app_secret: str = '') -> dict:
    """What Graph itself says about a token: type, app, Page, scopes, expiry.
    With app credentials the app token does the inspecting; without them the
    token inspects itself."""
    inspector = _app_token(app_id, app_secret) if app_id and app_secret else token
    answer = await _get(client, 'debug_token', {'input_token': token, 'access_token': inspector})
    data = answer.get('data') or {}
    if answer.get('error') or not data:
        return {'ok': False, 'error': _err(answer, 'debug_token failed')}

    def text(key):
        return str(data.get(key) or '')

    def stamp(key):
        return int(data.get(key) or 0)

    return {
        'ok': True,
        'valid': bool(data.get('is_valid')),
        'type': text('type').upper(),
        'app_id': text('app_id'),
        'profile_id': text('profile_id'),
        'user_id': text('user_id'),
        'scopes': [str(scope) for scope in (data.get('scopes') or [])],
        'expires_at': stamp('expires_at'),
        'data_access_expires_at': stamp('data_access_expires_at'),
    }


def _token_problem(info: dict, page_id: str, app_id: str) -> Optional[dict]:
    """Why a pasted token cannot be used for this Page and app, or None if it can."""
    if not info.get('valid'):
        return _refusal(
            'Token đã hết hạn hoặc bị thu hồi. Bấm Generate Access Token trong Graph API Explorer để lấy token mới.',
            'The token expired or was revoked. Click Generate Access Token in Graph API Explorer for a new one.',
        )
    made_in = info.get('app_id')
    if made_in and info['app_id'] != str(app_id):
        return _refusal(
            f'Token này được tạo trong app {made_in}, không phải app {app_id}. Chọn đúng app trong Graph API Explorer rồi tạo lại token.',
            f'This token was made in app {made_in}, not app {app_id}. Pick the right app in Graph API Explorer and generate it again.',
        )
    kind = info.get('type')
    if kind == 'PAGE':
        owner = info.get('profile_id')
        if owner and info['profile_id'] != str(page_id):
            return _refusal(
                f'Đây là token của Trang {owner}, không phải Trang {page_id}.',
                f'This is a token for Page {owner}, not Page {page_id}.',
            )
        return None
    if kind != 'USER':
        shown = info.get('type') or '?'
        return _refusal(
            f'Cần token người dùng hoặc token Trang, đây là token loại {shown}.',
            f'A user or Page token is needed, this one is of type {shown}.',
        )
    return None


async def page_token_from(client, token: str, page_id: str, app_id: str, app_secret: str) -> dict:
    """Turn whatever token the owner pasted into a Page token for `page_id`.

    A Page token for this very Page is kept as it is. A user token is first
    swapped for a long-lived one (`fb_exchange_token`), because the Page token
    read through a long-lived user token never expires, and a bot runs for months."""
    info = await debug_token(client, token, app_id, app_secret)
    if not info.get('ok'):
        return {'ok': False, 'error': info.get('error')}
    problem = _token_problem(info, page_id, app_id)
    if problem:
        return problem
    if info.get('type') == 'PAGE':
        return {'ok': True, 'page_token': token, 'source': 'page'}
    exchange = {
        'grant_type': 'fb_exchange_token',
        'client_id': app_id,
        'client_secret': app_secret,
        'fb_exchange_token': token,
    }
    swapped = await _get(client, 'oauth/access_token', exchange)
    long_lived = str(swapped.get('access_token') or '')
    if not long_lived:
        intro = localefmt.chu(
            'Không đổi được sang token dài hạn: ', 'Could not get a long-lived token: '
        )
        return {'ok': False, 'error': intro + _err(swapped, 'exchange failed')}
    page = await _get(
        client,
        str(page_id),
        {
            'fields': 'name,access_token',
            'access_token': long_lived,
            'appsecret_proof': appsecret_proof(long_lived, app_secret),
        },
    )
    page_token = str(page.get('access_token') or '')
    if page_token:
        return {
            'ok': True,
            'page_token': page_token,
            'source': 'user',
            'page_name': str(page.get('name') or ''),
        }
    if page.get('error'):
        return {'ok': False, 'error': _err(page, 'page lookup failed')}
    return _refusal(
        'Tài khoản này không lấy được token của Trang. Khi bấm Generate Access Token, hãy tick đúng Trang và '
        'cấp quyền pages_show_list, pages_messaging, pages_manage_metadata, pages_read_engagement.',
        "This account could not get the Page's token. When you click Generate Access Token, tick the right Page "
        'and grant pages_show_list, pages_messaging, pages_manage_metadata, pages_read_engagement.',
    )


async def _subscription(client, app_id: str, app_secret: str, target: str) -> dict:
    """The app's webhook subscription for object `target` (`page` or Instagram)."""
    listing = await _get(
        client, f'{app_id}/subscriptions', {'access_token': _app_token(app_id, app_secret)}
    )
    if listing.get('error'):
        return {'ok': False, 'error': _err(listing, 'subscriptions read failed')}
    for entry in listing.get('data') or []:
        if entry.get('object') != target:
            continue
        names = [
            str(field.get('name') if isinstance(field, dict) else field)
            for field in (entry.get('fields') or [])
        ]
        return {
            'ok': True,
            'found': True,
            'callback_url': str(entry.get('callback_url') or ''),
            'active': bool(entry.get('active')),
            'fields': names,
        }
    return {'ok': True, 'found': False, 'callback_url': '', 'active': False, 'fields': []}


async def app_webhook(client, app_id: str, app_secret: str) -> dict:
    """The app's `page` subscription (callback URL, active flag, fields); found=False when absent."""
    return await _subscription(client, app_id, app_secret, 'page')


async def set_app_webhook(
    client, app_id: str, app_secret: str, callback_url: str, verify_token: str
) -> dict:
    """Register, or overwrite, the app's `page` webhook with the fields the bot needs.
    Meta calls `callback_url` with the verify token while this request is still
    open, so Naota has to be reachable there for it to work."""
    messaging = SUBSCRIBED_FIELDS + ',' + ECHO_FIELD
    with_referrals = messaging + ',' + REFERRAL_FIELD
    with_standby = with_referrals + ',' + STANDBY_FIELD
    # Most complete first. `feed` (comments), `standby` (chats another app holds)
    # and `messaging_referrals` (ad clicks) are optional, so a refusal of those
    # must never cost the message webhook itself.
    attempts = (
        with_standby + ',' + FEED_FIELD,
        with_standby,
        with_referrals,
        messaging,
        SUBSCRIBED_FIELDS,
    )
    request = {
        'object': 'page',
        'callback_url': callback_url,
        'fields': attempts[0],
        'include_values': 'true',
        'verify_token': verify_token,
        'access_token': _app_token(app_id, app_secret),
    }
    for position, fields in enumerate(attempts):
        answer = await _post(client, f'{app_id}/subscriptions', {**request, 'fields': fields})
        if _succeeded(answer):
            return {'ok': True, 'feed': position == 0}
    return {'ok': False, 'error': _err(answer, 'webhook setup failed')}


async def page_subscription(client, page_id: str, page_token: str, app_id: str) -> dict:
    listing = await _get(client, f'{page_id}/subscribed_apps', {'access_token': page_token})
    if listing.get('error'):
        return {'ok': False, 'error': _err(listing, 'subscribed_apps read failed')}
    apps = listing.get('data') or []
    ours = next((app for app in apps if str(app.get('id') or '') == str(app_id)), None)
    if ours is None:
        return {'ok': True, 'found': False, 'fields': []}
    subscribed = ours.get('subscribed_fields') or []
    return {'ok': True, 'found': True, 'fields': [str(field) for field in subscribed]}


async def instagram_account(client, page_id: str, page_token: str) -> dict:
    """The Instagram professional account linked to the Page: {"ok", "id", "username"}.
    "id" stays empty when nothing is linked."""
    answer = await _get(
        client,
        str(page_id),
        {'fields': 'instagram_business_account{id,username}', 'access_token': page_token},
    )
    if answer.get('error'):
        failure = _err(answer, 'instagram lookup failed')
        return {'ok': False, 'id': '', 'username': '', 'error': failure}
    linked = answer.get('instagram_business_account') or {}
    return {
        'ok': True,
        'id': str(linked.get('id') or ''),
        'username': str(linked.get('username') or ''),
    }


async def instagram_webhook(client, app_id: str, app_secret: str) -> dict:
    """The app's Instagram subscription: {"ok", "found", "callback_url", "active", "fields"}."""
    return await _subscription(client, app_id, app_secret, IG_OBJECT)


async def set_instagram_webhook(
    client, app_id: str, app_secret: str, callback_url: str, verify_token: str
) -> dict:
    """Register the app's Instagram webhook (messages and comments) on the Page webhook's address."""
    request = {
        'object': IG_OBJECT,
        'callback_url': callback_url,
        'fields': IG_WEBHOOK_FIELDS,
        'include_values': 'true',
        'verify_token': verify_token,
        'access_token': _app_token(app_id, app_secret),
    }
    answer = await _post(client, f'{app_id}/subscriptions', request)
    if _succeeded(answer):
        return {'ok': True}
    return {'ok': False, 'error': _err(answer, 'instagram webhook setup failed')}


def _missing(wanted, granted) -> list:
    have = granted or []
    return [scope for scope in wanted if scope not in have]


def instagram_item(ig: dict, scopes, wh: dict) -> dict:
    """Warning row for Instagram (linked account, permissions, webhook). Never red:
    the Page keeps working without it."""
    lacking = _missing(IG_SCOPES, scopes)
    if not ig.get('id'):
        return _item(
            'instagram',
            None,
            ('Instagram của Trang', "The Page's Instagram"),
            ig.get('error', '') or localefmt.chu('chưa gắn', 'none linked'),
            (
                'Gắn tài khoản Instagram chuyên nghiệp vào Trang (Cài đặt Trang, Tài khoản liên kết), rồi đăng '
                'nhập Facebook lại ở thẻ Kết nối Meta và tick Instagram.',
                'Link an Instagram professional account to the Page (Page settings, Linked accounts), then log in '
                'with Facebook again on the Meta card and tick Instagram.',
            ),
        )
    subscription = wh or {}
    if not subscription.get('found') or not subscription.get('active'):
        lacking.append('webhook instagram')
    handle = '@' + ig['username'] if ig.get('username') else ig['id']
    detail = handle + (' · ' + ', '.join(lacking) if lacking else '')
    return _item(
        'instagram',
        None if lacking else True,
        ('Nhận tin và bình luận Instagram', 'Receives Instagram messages and comments'),
        detail,
        (
            'Đăng nhập Facebook lại ở thẻ Kết nối Meta, tick Instagram, cấp đủ quyền rồi bấm Sửa tự động.',
            'Log in with Facebook again on the Meta card, tick Instagram, grant every permission, then click Repair.',
        ),
        auto=True,
    )


def _item(
    cid: str, ok, label: tuple, detail: str = '', fix: tuple = ('', ''), auto: bool = False
) -> dict:
    """One checklist row. `ok` is True, False, or None for a warning that does not
    stop the bot; `auto` marks a problem the Repair button fixes on its own."""
    row = dict(id=cid, ok=ok, label=localefmt.chu(*label), detail=detail)
    row['fix'] = localefmt.chu(*fix) if fix[0] else ''
    row['auto'] = auto
    return row


def _date(ts: int) -> str:
    try:
        return time.strftime('%Y-%m-%d', time.localtime(int(ts)))
    except Exception:
        return ''


def _optional_row(cid: str, lacking: list, label: tuple, fix: tuple) -> dict:
    """Warning row for an optional capability: green when nothing is lacking."""
    return _item(cid, None if lacking else True, label, ', '.join(lacking), fix)


def echoes_item(app_fields) -> dict:
    """Only a warning: without `message_echoes` the bot still replies, but never sees
    what staff send from the Page inbox (a quote, a PDF), so it cannot answer
    questions about those (2026-11-18)."""
    subscribed = ECHO_FIELD in (app_fields or [])
    return _item(
        'webhook_echoes',
        True if subscribed else None,
        ('Bot thấy tin nhân viên gửi từ Trang', 'The bot sees what staff send from the Page'),
        ECHO_FIELD,
        (
            'Bấm Sửa tự động để Naota bật message_echoes, bot mới đọc được file nhân viên gửi cho khách.',
            'Click Repair so Naota turns on message_echoes and the bot can read the files staff send customers.',
        ),
        auto=True,
    )


def comments_item(scopes, page_fields) -> dict:
    """Warning row for Page comments: the permissions plus the `feed` subscription.
    Never red; the inbox and the bot work without comments."""
    lacking = _missing(COMMENT_SCOPES, scopes)
    if FEED_FIELD not in (page_fields or []):
        lacking.append(FEED_FIELD)
    return _optional_row(
        'comments',
        lacking,
        ('Nhận bình luận Trang', 'Receives Page comments'),
        (
            'Đăng nhập Facebook lại ở thẻ Messenger, cấp đủ quyền, rồi bấm Sửa tự động.',
            'Log in with Facebook again on the Messenger card, grant every permission, then click Repair.',
        ),
    )


def posts_item(scopes) -> dict:
    """Warning row for posting to the Page through the Facebook Pages tools. Never red."""
    return _optional_row(
        'posts',
        _missing(POST_SCOPES, scopes),
        ('Đăng bài lên Trang', 'Can post to the Page'),
        (
            'Đăng nhập Facebook lại ở thẻ Messenger và đồng ý quyền đăng bài.',
            'Log in with Facebook again on the Messenger card and accept the posting permission.',
        ),
    )


def insights_item(scopes) -> dict:
    """Warning row for post and Page insights. Never red: it is optional, ticked on the login."""
    return _optional_row(
        'insights',
        _missing(INSIGHTS_SCOPES, scopes),
        ('Đọc số liệu bài viết', 'Reads post insights'),
        (
            'Đăng nhập Facebook lại ở thẻ Kết nối Meta và tick Đọc số liệu bài viết.',
            'Log in with Facebook again on the Meta card and tick Read post insights.',
        ),
    )


def _graph_time(v) -> float:
    """Epoch seconds for a Graph time such as "2026-12-09T03:21:11+0000"; 0.0 if unreadable."""
    try:
        return datetime.strptime(str(v or ''), _GRAPH_TIME_FORMAT).timestamp()
    except ValueError:
        return 0.0


def _clock(ts) -> str:
    try:
        return time.strftime('%H:%M %d/%m', time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


def _customer_message(message, page_id: str, since: float) -> Optional[dict]:
    """One message of a Page conversation in our shape, or None when it is the
    Page's own, has no id, or is older than `since`."""
    sender = (message or {}).get('from') or {}
    psid = str(sender.get('id') or '')
    at = _graph_time(message.get('created_time'))
    if not psid or psid == str(page_id) or not message.get('id') or at < since:
        return None
    return {
        'id': str(message['id']),
        'psid': psid,
        'name': str(sender.get('name') or ''),
        'text': str(message.get('message') or ''),
        'at': at,
    }


async def page_customer_messages(
    client, page_id: str, page_token: str, app_secret: str = '', since: float = 0.0
) -> dict:
    """Customer messages since `since` in the Page's own Messenger inbox, read from
    its latest conversations (Conversations API). Returns
    {"ok", "messages": [{"id", "psid", "name", "text", "at"}]} or {"ok": False, "error"}."""
    query = {
        'platform': 'messenger',
        'fields': INBOUND_FIELDS,
        'limit': INBOUND_CONVERSATIONS,
        'access_token': page_token,
    }
    if app_secret:
        query['appsecret_proof'] = appsecret_proof(page_token, app_secret)
    answer = await _get(client, f'{page_id}/conversations', query)
    if answer.get('error'):
        return {'ok': False, 'error': _err(answer, 'conversations read failed')}
    collected = []
    for conversation in answer.get('data') or []:
        if not isinstance(conversation, dict):
            continue
        # A known last-update time before `since` means nothing new inside.
        if 0 < _graph_time(conversation.get('updated_time')) < since:
            continue
        for message in (conversation.get('messages') or {}).get('data') or []:
            shaped = _customer_message(message, page_id, since)
            if shaped:
                collected.append(shaped)
    return {'ok': True, 'messages': collected}


def missed_messages(account_id: str, page_msgs, received=(), now: Optional[float] = None) -> list:
    """The Page's customer messages that never reached Naota, oldest first.

    A message counts as missed when the running bot did not see it, the inbox
    has no message with its id, and it is newer than everything the inbox holds
    from that person (a bot's quiet wait files several messages as one, under
    the last one's id). Anything younger than INBOUND_GRACE_S may still be on
    its way and is left alone."""
    import conversations

    now = time.time() if now is None else float(now)
    cutoff = now - INBOUND_GRACE_S
    per_person: dict = {}
    for message in page_msgs or []:
        if message['at'] <= cutoff and message['id'] not in received:
            per_person.setdefault(message['psid'], []).append(message)
    missed = []
    for psid, pending in per_person.items():
        ids = [message['id'] for message in pending]
        stored = conversations.known_message_ids(CHANNEL, account_id, psid, ids) or set()
        newest_stored = conversations.inbound_mark_at(CHANNEL, account_id, psid)
        for message in pending:
            if message['id'] in stored:
                continue
            if newest_stored is None or newest_stored < message['at'] - INBOUND_SKEW_S:
                missed.append(message)
    return sorted(missed, key=lambda message: message['at'])


def _caught_up_event(account_id: str, message: dict, conversations) -> dict:
    text = message.get('text') or localefmt.chu(
        '[Tin có ảnh hoặc tệp, xem trên Trang Facebook]',
        '[A message with a photo or file, see it on the Facebook Page]',
    )
    psid = message['psid']
    return {
        'channel': CHANNEL,
        'account_id': account_id,
        'external_chat_id': psid,
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': psid,
        'sender_name': message.get('name', ''),
        'message_type': conversations.loai_tin_tu_chu(text),
        'text': text,
        'external_message_id': message['id'],
        'created_at': message['at'],
        'metadata': {'caught_up': True},
    }


def catch_up(account_id: str, missed) -> int:
    """File the missed customer messages in the inbox, dated when they were written,
    unread and with no bot turn: a reply hours late, to a chat staff may already
    have handled, is worse than none. The owner answers them from the inbox.
    Returns how many were newly written."""
    import conversations

    written = 0
    for message in missed or []:
        event = _caught_up_event(account_id, message, conversations)
        result = conversations.ghi_su_kien(event, late=True)
        if result.get('ok') and not result.get('trung'):
            written += 1
    return written


CAUSES_FIX = (
    'Kiểm tra: app Meta đã có quyền nâng cao (Advanced Access) cho pages_messaging chưa; có app khác hoặc Hộp thư Trang '
    'đang giữ quyền trả lời không (Meta Business Suite, Cài đặt, Tin nhắn nâng cao); Naota có bị tắt hay mất mạng lúc '
    'khách nhắn không.',
    'Check: does the Meta app have Advanced Access for pages_messaging; does another app or the Page inbox control the '
    'chats (Meta Business Suite, Settings, Advanced messaging); was Naota off or offline when the customers wrote.',
)
CLOCK_FIX = (
    'Bật tự đồng bộ giờ (NTP) trên máy chủ chạy Naota, ví dụ trên Linux: sudo timedatectl set-ntp true.',
    'Turn on automatic time sync (NTP) on the server running Naota, for example on Linux: '
    'sudo timedatectl set-ntp true.',
)
_REPAIR_MISSED = (
    'Bấm Sửa tự động để đưa các tin này vào Hộp thư (bot không tự trả lời tin cũ). ',
    'Click Repair to bring these messages into the inbox (the bot does not answer old messages). ',
)
MISSED_FIX = tuple(lead + cause for lead, cause in zip(_REPAIR_MISSED, CAUSES_FIX))

_INBOUND_LABEL = ('Tin khách vào tới Naota', 'Customer messages reach Naota')
_INBOX_UNREADABLE_FIX = (
    'Naota chưa đọc được hộp thư của Trang để đối chiếu. Đăng nhập Facebook lại ở thẻ Kết nối Meta và cấp '
    'đủ quyền.',
    "Naota could not read the Page's inbox to compare. Log in with Facebook again on the "
    'Meta card and grant every permission.',
)


def _inbound_result(row: dict, missed=None, caught: int = 0) -> dict:
    return {'item': row, 'missed': [] if missed is None else missed, 'caught_up': caught}


def _missed_headline(missed: list) -> str:
    count, latest = len(missed), missed[-1]
    when = _clock(latest['at'])
    sender = latest.get('name')
    return localefmt.chu(
        f'{count} tin khách trong 24 giờ qua có trên Trang mà Naota chưa nhận (gần nhất {when}'
        + (f', của {sender}' if sender else '')
        + ')',
        f'{count} customer messages of the last 24 hours are on the Page but never reached Naota (latest '
        f'{when}' + (f', from {sender}' if sender else '') + ')',
    )


async def inbound_check(
    client,
    account_id: str,
    page_id: str,
    page_token: str,
    app_secret: str = '',
    repair: bool = False,
    now: Optional[float] = None,
) -> dict:
    """The checklist row that tests real delivery rather than settings: customer
    messages of the last 24 hours in the Page's own inbox, compared with what
    Naota received. With `repair` the missed ones are filed in the inbox
    (`catch_up`). Returns {"item", "missed", "caught_up"} and never raises."""
    import channel_accounts
    import conversations

    try:
        now = time.time() if now is None else float(now)
        account = channel_accounts.get_account(account_id) or {}
        # Never look further back than the account itself exists.
        since = max(now - INBOUND_WINDOW_S, float(account.get('created_at') or 0))
        bot = registered().get(str(page_id))
        page = await page_customer_messages(client, page_id, page_token, app_secret, since)
        if not page.get('ok'):
            row = _item(
                'inbound', None, _INBOUND_LABEL, page.get('error', ''), _INBOX_UNREADABLE_FIX
            )
            return _inbound_result(row)
        seen_by_bot = set(getattr(bot, '_seen', None) or ())
        missed = await asyncio.to_thread(
            missed_messages, account_id, page['messages'], seen_by_bot, now
        )
        latest = await asyncio.to_thread(
            conversations.last_customer_message_on_account, CHANNEL, account_id
        )
        caught = 0
        if repair and missed:
            caught = await asyncio.to_thread(catch_up, account_id, missed)
        if latest:
            facts = [
                localefmt.chu(
                    f'Tin khách gần nhất Naota nhận: {_clock(latest)}',
                    f'Latest customer message Naota got: {_clock(latest)}',
                )
            ]
        else:
            facts = [
                localefmt.chu('Naota chưa nhận tin khách nào', 'Naota has no customer message yet')
            ]
        if bot is None:
            facts.append(
                localefmt.chu(
                    'Chưa có bot nào đang nghe Trang này', 'No bot is listening to this Page'
                )
            )
        # Meta's clock as read a moment ago from the `Date` of the inbox answer.
        clock_warning = META_CLOCK.warning()
        if clock_warning:
            facts.append(clock_warning.rstrip('.'))
        if caught:
            headline = localefmt.chu(
                f'Đã đưa {caught} tin khách bị lỡ vào Hộp thư, bot không tự trả lời các tin này',
                f'Brought {caught} missed customer messages into the inbox, the bot does not answer them',
            )
            detail = '. '.join([headline] + facts)
            return _inbound_result(
                _item('inbound', None, _INBOUND_LABEL, detail, CAUSES_FIX), missed, caught
            )
        if missed:
            detail = '. '.join([_missed_headline(missed)] + facts)
            row = _item('inbound', False, _INBOUND_LABEL, detail, MISSED_FIX, auto=True)
            return _inbound_result(row, missed)
        if clock_warning:
            return _inbound_result(
                _item('inbound', None, _INBOUND_LABEL, '. '.join(facts), CLOCK_FIX)
            )
        return _inbound_result(_item('inbound', True, _INBOUND_LABEL, '. '.join(facts)))
    except Exception as exc:  # noqa: BLE001 - one bad row must not sink the whole checklist
        print(f'[messenger inbound check] {type(exc).__name__}: {exc}', file=sys.stderr)
        return _inbound_result(_item('inbound', None, _INBOUND_LABEL, type(exc).__name__))


_TOKEN_LABEL = ('Token hợp lệ', 'Token is valid')
_REPAIR_ONLY = ('Bấm Sửa tự động.', 'Click Repair.')


def _token_rows(info: dict, page_id: str) -> list:
    """Rows about the token itself: valid, a Page token, the right Page, scopes, expiry."""
    rows = [
        _item(
            'token',
            info['valid'],
            _TOKEN_LABEL,
            '',
            (
                'Token hết hạn hoặc bị thu hồi. Kết nối lại bằng token mới.',
                'The token expired or was revoked. Connect again with a new token.',
            ),
        )
    ]
    is_page = info['type'] == 'PAGE'
    rows.append(
        _item(
            'token_type',
            is_page,
            ('Là token của Trang', 'Is a Page token'),
            info['type'],
            (
                'Đang là token người dùng, Meta sẽ báo lỗi 210 khi gửi tin. Kết nối lại để Naota tự đổi sang token Trang.',
                'This is a user token, Meta answers error 210 when sending. Connect again and Naota derives the Page token.',
            ),
        )
    )
    if is_page:
        owner = info['profile_id']
        rows.append(
            _item(
                'token_page',
                not owner or owner == str(page_id),
                ('Token đúng Trang', 'Token matches the Page'),
                owner,
                (
                    'Token thuộc Trang khác. Kết nối lại với đúng Trang.',
                    'The token belongs to another Page. Connect again with the right Page.',
                ),
            )
        )
    lacking = ', '.join(_missing(REQUIRED_SCOPES, info['scopes']))
    rows.append(
        _item(
            'scopes',
            not lacking,
            ('Đủ quyền', 'Has the permissions'),
            lacking or ', '.join(REQUIRED_SCOPES),
            (
                f'Thiếu quyền {lacking}. Thêm quyền đó trong Graph API Explorer rồi kết nối lại.',
                f'Missing {lacking}. Add it in Graph API Explorer and connect again.',
            ),
        )
    )
    expires = info['expires_at']
    if expires:
        rows.append(
            _item(
                'expiry',
                None,
                ('Không hết hạn', 'Does not expire'),
                _date(expires),
                (
                    'Token sẽ hết hạn. Kết nối lại để có token Trang không hết hạn.',
                    'The token will expire. Connect again for a non-expiring Page token.',
                ),
            )
        )
    else:
        rows.append(_item('expiry', True, ('Không hết hạn', 'Does not expire')))
    return rows


def _webhook_rows(wh: dict, webhook_url: str) -> list:
    """Rows about the app's `page` webhook: where it points, and which fields it carries."""
    if not wh.get('ok'):
        return [
            _item(
                'webhook',
                False,
                ('Webhook của app', 'App webhook'),
                wh.get('error', ''),
                _REPAIR_ONLY,
                auto=True,
            )
        ]
    callback = wh.get('callback_url', '')
    trimmed = callback.rstrip('/')
    points_here = (
        wh.get('found')
        and trimmed.endswith(WEBHOOK_PATH)
        and (not webhook_url or trimmed == webhook_url.rstrip('/'))
    )
    subscribed = wh.get('fields', [])
    lacking = [field for field in WEBHOOK_FIELDS if field not in subscribed]
    complete = wh.get('found') and not lacking
    rows = [
        _item(
            'webhook',
            bool(points_here and wh.get('active')),
            ('Webhook của app trỏ về Naota', 'App webhook points at Naota'),
            callback,
            (
                'Bấm Sửa tự động để Naota khai lại webhook.',
                'Click Repair and Naota registers the webhook again.',
            ),
            auto=True,
        ),
        _item(
            'webhook_fields',
            complete,
            ('Webhook nhận tin nhắn', 'Webhook receives messages'),
            ', '.join(lacking or WEBHOOK_FIELDS),
            (
                'Meta chưa gửi tin sang Naota. Bấm Sửa tự động.',
                'Meta does not forward messages yet. Click Repair.',
            ),
            auto=True,
        ),
    ]
    if complete:
        rows.append(echoes_item(subscribed))
    return rows


def _page_rows(ps: dict, scopes) -> list:
    """Rows about the Page's own subscription to the app, plus comments."""
    fields = ps.get('fields', [])
    lacking = [field for field in WEBHOOK_FIELDS if field not in fields]
    readable = ps.get('ok')
    return [
        _item(
            'page_sub',
            bool(readable and ps.get('found') and not lacking),
            ('Trang gắn với app', 'Page is subscribed to the app'),
            ', '.join(fields) if readable else ps.get('error', ''),
            _REPAIR_ONLY,
            auto=True,
        ),
        comments_item(scopes, fields if readable else []),
    ]


async def run_checks(
    client,
    page_id: str,
    page_token: str,
    app_secret: str,
    app_id: str = '',
    webhook_url: str = '',
    bot_running: Optional[bool] = None,
) -> dict:
    """Every checklist row for one Page: {"ok", "app_id", "page_name", "items"}.
    "ok" holds only when no row is red."""
    info = await debug_token(client, page_token, app_id, app_secret)
    if not info.get('ok'):
        row = _item(
            'token',
            False,
            _TOKEN_LABEL,
            info.get('error', ''),
            ('Kết nối lại bằng một token mới.', 'Connect again with a fresh token.'),
        )
        return {'ok': False, 'app_id': app_id, 'page_name': '', 'items': [row]}
    app_id = app_id or info.get('app_id', '')
    items = _token_rows(info, page_id)
    who = await whoami(client, page_id, page_token, app_secret)
    secret_ok = bool(who.get('ok'))
    items.append(
        _item(
            'secret',
            secret_ok,
            ('App secret khớp', 'App secret matches'),
            '' if secret_ok else who.get('error', ''),
            (
                'Lấy lại App secret ở Cài đặt ứng dụng, Thông tin cơ bản của đúng app.',
                'Copy the App secret again from App settings, Basic of the right app.',
            ),
        )
    )
    if app_id:
        items += _webhook_rows(await app_webhook(client, app_id, app_secret), webhook_url)
        if info['type'] == 'PAGE':
            subscription = await page_subscription(client, page_id, page_token, app_id)
            items += _page_rows(subscription, info['scopes'])
    items += [posts_item(info['scopes']), insights_item(info['scopes'])]
    if bot_running is not None:
        items.append(
            _item(
                'bot',
                True if bot_running else None,
                ('Có bot đang trực', 'A bot is answering'),
                '',
                (
                    'Vào Chatbot, Bot, tạo hoặc bật bot cho kênh này.',
                    'Open Chatbot, Bots and create or turn on a bot for this channel.',
                ),
            )
        )
    return {
        'ok': not any(row['ok'] is False for row in items),
        'app_id': app_id,
        'page_name': who.get('bot_name', '') if secret_ok else '',
        'items': items,
    }


async def repair(
    client,
    page_id: str,
    page_token: str,
    app_id: str,
    app_secret: str,
    webhook_url: str,
    verify_token: str,
) -> dict:
    """Fix what needs no owner: the app webhook and the Page's subscription."""
    problems = []
    if not webhook_url.startswith('https://'):
        problems.append(
            localefmt.chu(
                'Mở Naota bằng địa chỉ HTTPS rồi bấm lại, Meta chỉ gửi tin tới HTTPS.',
                'Open Naota over its HTTPS address and try again, Meta only calls HTTPS.',
            )
        )
    else:
        hooked = await set_app_webhook(client, app_id, app_secret, webhook_url, verify_token)
        if not hooked.get('ok'):
            problems.append(hooked.get('error', ''))
    subscribed = await subscribe_page(client, page_id, page_token)
    if not subscribed.get('ok'):
        problems.append(subscribed.get('error', ''))
    return {'ok': not problems, 'errors': [problem for problem in problems if problem]}


def _input_problem(
    page_id: str, app_id: str, app_secret: str, token: str, webhook_url
) -> Optional[dict]:
    """The first thing wrong with the wizard's input, as its error answer; None when fine."""

    def refuse(step, vi, en):
        return {'ok': False, 'step': step, 'error': localefmt.chu(vi, en)}

    if not page_id.isdigit() or not app_id.isdigit():
        return refuse(
            'input', 'Page ID và App ID phải là dãy số.', 'The Page ID and App ID must be digits.'
        )
    if len(app_secret) != 32:
        return refuse(
            'input', 'App secret phải đủ 32 ký tự.', 'The App secret must be 32 characters.'
        )
    if len(token) < 40:
        return refuse(
            'input',
            'Token quá ngắn, hãy chép lại cả chuỗi EAA...',
            'The token is too short, copy the whole EAA... string.',
        )
    if not str(webhook_url or '').startswith('https://'):
        return refuse(
            'https',
            'Naota cần địa chỉ HTTPS (Cài đặt, Truy cập từ xa) và bạn phải mở Naota bằng địa chỉ đó.',
            'Naota needs an HTTPS address (Settings, Remote access) and you must open Naota through it.',
        )
    return None


async def connect(
    page_id: str,
    app_id: str,
    app_secret: str,
    token: str,
    webhook_url: str,
    verify_token: str,
    client=None,
) -> dict:
    """The whole wizard as one call: {"ok", "page_token", "page_name", "check"}, or
    {"ok": False, "error", "step"}. The caller keeps the Page token; it is never shown."""

    def clean(value):
        return str(value or '').strip()

    page_id, app_id, app_secret, token = map(clean, (page_id, app_id, app_secret, token))
    problem = _input_problem(page_id, app_id, app_secret, token, webhook_url)
    if problem:
        return problem
    borrowed = client is not None
    client = client or httpx.AsyncClient(timeout=25)
    try:
        derived = await page_token_from(client, token, page_id, app_id, app_secret)
        if not derived.get('ok'):
            return {'ok': False, 'step': 'token', 'error': derived.get('error', '')}
        page_token = derived['page_token']
        who = await whoami(client, page_id, page_token, app_secret)
        if not who.get('ok'):
            return {'ok': False, 'step': 'token', 'error': who.get('error', '')}
        fixed = await repair(
            client, page_id, page_token, app_id, app_secret, webhook_url, verify_token
        )
        checklist = await run_checks(client, page_id, page_token, app_secret, app_id, webhook_url)
        return {
            'ok': True,
            'page_token': page_token,
            'page_name': who.get('bot_name', ''),
            'repair_errors': fixed.get('errors', []),
            'check': checklist,
        }
    finally:
        if not borrowed:
            await client.aclose()
