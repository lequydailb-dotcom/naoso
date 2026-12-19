"""Facebook Login that connects the owner's Pages to the Messenger channel.

The earlier wizard wanted four pasted values: Page ID, App ID, App secret and a token copied out of
Graph API Explorer, and that token was where owners got stuck. This module swaps the step for the usual
Facebook Login redirect, run on the owner's OWN Meta app:

  1. `start()` verifies App ID and App secret with an app-token request and returns the Facebook login
     address. Once, the owner adds this Naota's callback address to the app's Valid OAuth Redirect URIs;
     the card shows the address ready to copy.
  2. Facebook returns the browser to `/messenger/oauth/callback`. `callback()` swaps the code for a user
     token, extends it to a long-lived one and lists the Pages that person manages.
  3. The dashboard polls `result()` for the list and the owner ticks Pages. `/messenger/oauth/finish`
     passes each ticked Page to `messenger_setup.connect`, which derives the Page token that does not
     expire, registers the webhook and subscribes the Page, just like the wizard.

Why the owner's app rather than one shared "NAOTA" app: each Naota lives at its own address, Meta needs
every redirect URI registered beforehand, an app's webhook accepts a single callback URL, and a public
repository cannot hold an app secret. A shared app would need a central relay; this flow needs nothing
beyond the owner's own Naota.

Logins in progress are kept in memory for 15 minutes under an unguessable `state`. The user token stays
inside this module and the server; results only carry Page ids, names and pictures. The login host can be
changed (`NAOTA_FACEBOOK_WEB`) so tests can send the address somewhere else.
"""

from __future__ import annotations

import html
import os
import secrets
import threading
import time
from typing import Any, Dict
from urllib.parse import urlencode

import httpx

import localefmt
from messenger_bot import GRAPH, GRAPH_VERSION, _explain_error, appsecret_proof

CALLBACK_PATH = '/messenger/oauth/callback'
PRIVACY_PATH = '/messenger/privacy'
TTL = 15 * 60
# Messages, the list of Pages, the webhook subscription, Page comments (read and reply) and publishing
# (`pages_manage_posts`, reused by the Facebook Pages tools). `business_management` makes Pages that belong
# to a Business portfolio appear in the list.
SCOPES = (
    'pages_show_list',
    'pages_messaging',
    'pages_manage_metadata',
    'pages_read_engagement',
    'pages_read_user_content',
    'pages_manage_engagement',
    'pages_manage_posts',
    'business_management',
)
# Instagram is asked for only when the owner ticks it: a Meta app lacking the Instagram use case rejects the
# entire login over a scope it does not know, so connecting Pages must never rely on it.
IG_SCOPES = ('instagram_basic', 'instagram_manage_messages', 'instagram_manage_comments')
# Post and Page insights (reach, saves, clicks) follow the same rule and are asked for only when ticked: an
# app that has not added `read_insights` rejects the entire login because of it.
INSIGHTS_SCOPES = ('read_insights',)

_lock = threading.Lock()
_pending: Dict[str, Dict[str, Any]] = {}

_REACH_META_VI = 'Không nối được Meta: {}'
_REACH_META_EN = 'Could not reach Meta: {}'


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _refusal(message: str) -> dict:
    return {'ok': False, 'error': message}


def _web() -> str:
    host = os.environ.get('NAOTA_FACEBOOK_WEB') or 'https://www.facebook.com'
    return host.rstrip('/')


def _purge(now: float = 0.0) -> None:
    moment = now or time.time()
    with _lock:
        stale = [key for key, entry in _pending.items() if moment - entry.get('created', 0) > TTL]
        for key in stale:
            _pending.pop(key, None)


def _graph_error(reply: dict, fallback: str) -> str:
    problem = (reply or {}).get('error') or {}
    return _explain_error(
        problem.get('code'), problem.get('message') or fallback, problem.get('error_subcode')
    )


def check_input(app_id: str, app_secret: str) -> str:
    """'' when App ID and App secret have the right shape, otherwise the message to show."""
    if not str(app_id or '').strip().isdigit():
        return _say('App ID phải là dãy số.', 'The App ID must be digits.')
    secret_length = len(str(app_secret or '').strip())
    if secret_length != 32:
        return _say('App secret phải đủ 32 ký tự.', 'The App secret must be 32 characters.')
    return ''


def _requested_scopes(instagram: bool, insights: bool) -> tuple:
    wanted = SCOPES
    if instagram:
        wanted += IG_SCOPES
    if insights:
        wanted += INSIGHTS_SCOPES
    return wanted


def login_url(
    app_id: str, redirect_uri: str, state: str, instagram: bool = False, insights: bool = False
) -> str:
    query = urlencode(
        {
            'client_id': app_id,
            'redirect_uri': redirect_uri,
            'state': state,
            'response_type': 'code',
            'scope': ','.join(_requested_scopes(instagram, insights)),
            'auth_type': 'rerequest',
        }
    )
    return f'{_web()}/{GRAPH_VERSION}/dialog/oauth?{query}'


async def _get_json(http, url: str, params: dict) -> dict:
    response = await http.get(url, params=params)
    return response.json() or {}


async def _app_info(app_id: str, app_secret: str, client, timeout: int) -> dict:
    """The app's own record, read with its app token. Network errors propagate to the caller."""
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        return await _get_json(
            http,
            f'{GRAPH}/{app_id}',
            {'fields': 'id,name', 'access_token': f'{app_id}|{app_secret}'},
        )
    finally:
        if client is None:
            await http.aclose()


async def start(
    app_id: str,
    app_secret: str,
    redirect_uri: str,
    brain: str = '',
    label: str = '',
    client=None,
    instagram: bool = False,
    insights: bool = False,
) -> dict:
    """Verify the app's credentials and open a pending login: {"ok", "url", "state"} or {"ok": False, "error"}."""
    the_id = str(app_id or '').strip()
    the_secret = str(app_secret or '').strip()
    shape_problem = check_input(the_id, the_secret)
    if shape_problem:
        return _refusal(shape_problem)
    if not str(redirect_uri or '').startswith('https://'):
        return _refusal(
            _say(
                'Naota cần địa chỉ HTTPS (Cài đặt, Truy cập từ xa) và bạn phải mở Naota bằng địa chỉ đó.',
                'Naota needs an HTTPS address (Settings, Remote access) and you must open Naota through it.',
            )
        )
    try:
        app = await _app_info(the_id, the_secret, client, 20)
    except Exception as exc:
        return _refusal(_say(_REACH_META_VI.format(exc), _REACH_META_EN.format(exc)))
    if app.get('error') or str(app.get('id') or '') != the_id:
        return _refusal(
            _say(
                'App ID hoặc App secret không đúng. Chép lại cả hai ở Cài đặt ứng dụng, '
                'Thông tin cơ bản của app Meta.',
                'The App ID or App secret is wrong. Copy both again from App settings, '
                'Basic of the Meta app.',
            )
        )
    _purge()
    token = secrets.token_urlsafe(24)
    entry = {
        'created': time.time(),
        'status': 'pending',
        'app_id': the_id,
        'app_secret': the_secret,
        'app_name': str(app.get('name') or ''),
        'redirect_uri': redirect_uri,
        'brain': str(brain or ''),
        'label': str(label or ''),
        'pages': [],
        'error': '',
        'instagram': bool(instagram),
        'insights': bool(insights),
    }
    with _lock:
        _pending[token] = entry
    address = login_url(the_id, redirect_uri, token, bool(instagram), bool(insights))
    return {'ok': True, 'state': token, 'url': address}


def _set(state: str, **changes) -> None:
    with _lock:
        entry = _pending.get(state)
        if entry is not None:
            entry.update(changes)


def _fail(state: str, message: str) -> dict:
    """Record the error on the pending login (the dashboard reads it there) and return it."""
    _set(state, status='error', error=message)
    return _refusal(message)


def _expired_message() -> str:
    return _say(
        'Phiên đăng nhập đã hết hạn. Quay lại Naota bấm Đăng nhập Facebook lần nữa.',
        'This sign-in expired. Go back to Naota and click Log in with Facebook again.',
    )


def _declined_message(error: str, error_description: str) -> str:
    if error == 'access_denied':
        return _say('Bạn đã bấm Huỷ trên Facebook.', 'You cancelled on Facebook.')
    missing_code = _say('Facebook không trả mã đăng nhập.', 'Facebook returned no sign-in code.')
    return error_description or error or missing_code


def _page_fields(with_instagram: bool) -> str:
    fields = 'id,name,picture{url}'
    if with_instagram:
        fields += ',instagram_business_account{id,username}'
    return fields


async def _sign_in(http, login: dict, code: str):
    """Code -> short token -> long-lived token -> the Pages list.

    Returns (page list reply, long-lived token, '') or ({}, '', the error to show)."""
    token_url = f'{GRAPH}/oauth/access_token'
    exchanged = await _get_json(
        http,
        token_url,
        {
            'client_id': login['app_id'],
            'client_secret': login['app_secret'],
            'redirect_uri': login['redirect_uri'],
            'code': code,
        },
    )
    short_token = str(exchanged.get('access_token') or '')
    if not short_token:
        prefix = _say('Không đổi được mã đăng nhập: ', 'Could not exchange the sign-in code: ')
        return {}, '', prefix + _graph_error(exchanged, 'exchange failed')
    extended = await _get_json(
        http,
        token_url,
        {
            'grant_type': 'fb_exchange_token',
            'client_id': login['app_id'],
            'client_secret': login['app_secret'],
            'fb_exchange_token': short_token,
        },
    )
    long_token = str(extended.get('access_token') or '')
    if not long_token:
        # The short-lived token is never used instead: Page tokens read with it die within hours.
        prefix = _say('Không đổi được sang mã dài hạn: ', 'Could not get a long-lived token: ')
        return {}, '', prefix + _graph_error(extended, 'exchange failed')
    accounts = await _get_json(
        http,
        f'{GRAPH}/me/accounts',
        {
            'fields': _page_fields(bool(login.get('instagram'))),
            'limit': 100,
            'access_token': long_token,
            'appsecret_proof': appsecret_proof(long_token, login['app_secret']),
        },
    )
    return accounts, long_token, ''


def _page_view(account: dict) -> dict:
    picture = ((account.get('picture') or {}).get('data') or {}).get('url')
    instagram = account.get('instagram_business_account') or {}
    return {
        'id': str(account.get('id') or ''),
        'name': str(account.get('name') or ''),
        'picture': str(picture or ''),
        'ig_username': str(instagram.get('username') or ''),
    }


def _pages_of(reply: dict) -> list:
    listed = reply.get('data') or []
    return [_page_view(item) for item in listed if str(item.get('id') or '').isdigit()]


async def callback(
    state: str, code: str, error: str = '', error_description: str = '', client=None
) -> dict:
    """Facebook returned the browser here. {"ok", "pages"} or {"ok": False, "error"}; the dashboard
    gets the same outcome from `result(state)`."""
    _purge()
    with _lock:
        login = dict(_pending.get(str(state or '')) or {})
    if not login:
        return _refusal(_expired_message())
    if error or not code:
        return _fail(state, _declined_message(error, error_description))
    http = client or httpx.AsyncClient(timeout=25)
    try:
        listing, user_token, problem = await _sign_in(http, login, code)
    except Exception as exc:
        return _fail(state, _say(_REACH_META_VI.format(exc), _REACH_META_EN.format(exc)))
    finally:
        if client is None:
            await http.aclose()
    if problem:
        return _fail(state, problem)
    if listing.get('error'):
        return _fail(state, _graph_error(listing, 'page list failed'))
    pages = _pages_of(listing)
    if not pages:
        return _fail(
            state,
            _say(
                'Tài khoản này không quản lý Fanpage nào, hoặc bạn chưa tick Trang nào lúc đăng nhập. '
                'Bấm Đăng nhập Facebook lại và chọn đúng Trang.',
                'This account manages no Page, or no Page was ticked while signing in. '
                'Log in with Facebook again and pick the right Pages.',
            ),
        )
    _set(state, status='ready', pages=pages, user_token=user_token)
    return {'ok': True, 'pages': pages}


def result(state: str) -> dict:
    """The dashboard's poll: status pending / ready / error and the Pages, never the token."""
    _purge()
    with _lock:
        entry = _pending.get(str(state or ''))
        if not entry:
            gone = _say(
                'Phiên đăng nhập đã hết hạn, bấm Đăng nhập Facebook lần nữa.',
                'This sign-in expired, click Log in with Facebook again.',
            )
            return {'ok': False, 'status': 'expired', 'error': gone}
        return {
            'ok': True,
            'status': entry['status'],
            'error': entry.get('error', ''),
            'app_id': entry['app_id'],
            'app_name': entry.get('app_name', ''),
            'pages': list(entry.get('pages') or []),
        }


def take(state: str) -> dict:
    """A ready login's credentials for `/messenger/oauth/finish`, or {} when missing or not ready.
    The login is kept until `forget`, so a Page that failed can be tried again in the same session."""
    _purge()
    with _lock:
        entry = _pending.get(str(state or ''))
        ready = bool(entry) and entry.get('status') == 'ready'
        return dict(entry) if ready else {}


def forget(state: str) -> None:
    with _lock:
        _pending.pop(str(state or ''), None)


# The privacy page, Vietnamese first, then English. Each tuple: page heading, intro paragraph, then the
# (subheading, paragraph) pairs. `{on}` is the "of <Pages>" phrase and `{b}` the brand, both escaped.
_PRIVACY_VI = (
    'Chính sách quyền riêng tư',
    'Trang này áp dụng cho trợ lý trả lời tin nhắn và bình luận Fanpage{on}, '
    'chạy bằng {b} trên máy chủ riêng của chủ Trang.',
    (
        (
            'Dữ liệu được dùng',
            'Khi bạn nhắn tin hoặc bình luận trên Trang, chúng tôi nhận tên hiển thị, nội dung tin, '
            'ảnh hay tệp bạn gửi. Dữ liệu chỉ dùng để trả lời bạn và để nhân viên của Trang đọc lại '
            'cuộc trò chuyện.',
        ),
        (
            'Lưu trữ và chia sẻ',
            'Dữ liệu nằm trên máy chủ của chủ Trang. Chúng tôi không bán và không chia sẻ dữ liệu '
            'cho bên thứ ba. Để soạn câu trả lời, nội dung tin có thể được gửi tới dịch vụ AI mà chủ '
            'Trang chọn.',
        ),
        (
            'Xoá dữ liệu',
            'Muốn xoá dữ liệu của bạn, hãy nhắn cho Trang câu "xoá dữ liệu của tôi". Nhân viên của '
            'Trang sẽ xoá cuộc trò chuyện của bạn khỏi hệ thống trong vòng 30 ngày.',
        ),
    ),
)
_PRIVACY_EN = (
    'Privacy policy',
    'This page covers the assistant that answers messages and comments on the Facebook Page{on}, '
    "run with {b} on the Page owner's own server.",
    (
        (
            'Data used',
            'When you message or comment on the Page we receive your display name, the content of '
            'your message and any image or file you send. It is used only to answer you and to let '
            "the Page's staff read the conversation again.",
        ),
        (
            'Storage and sharing',
            "The data stays on the Page owner's server. We do not sell it or share it with third "
            'parties. To write a reply, message content may be sent to the AI service the Page '
            'owner chose.',
        ),
        (
            'Deleting your data',
            'To have your data deleted, send the Page the message "delete my data". '
            "The Page's staff will remove your conversation within 30 days.",
        ),
    ),
)
_PRIVACY_CSS = (
    'body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-size:18px;line-height:1.65;\n'
    'max-width:720px;margin:0 auto;padding:24px 16px;color:#1c1c1e;background:#fff}'
    'h1{font-size:26px}\n'
    'h2{font-size:21px;margin-top:28px}'
    'hr{margin:36px 0;border:0;border-top:1px solid #ddd}\n'
    '@media (prefers-color-scheme:dark){body{color:#eee;background:#151517}hr{border-top-color:#333}}'
)


def _policy_block(text: tuple, brand: str, on: str) -> list:
    heading, intro, sections = text
    lines = [f'<h1>{heading}</h1>', '<p>' + intro.format(on=on, b=brand) + '</p>']
    for subheading, paragraph in sections:
        lines.append(f'<h2>{subheading}</h2>')
        lines.append(f'<p>{paragraph}</p>')
    return lines


def privacy_html(brand: str = 'NAOTA', pages=()) -> str:
    """A plain privacy policy that Meta accepts both as the app's Privacy Policy URL and as its User
    data deletion instructions URL. This Naota serves it itself so the owner can switch the app to
    Live. One page carries both languages, since Meta's reviewers and the Page's customers may read
    either."""
    shown_brand = html.escape(str(brand or 'NAOTA'))
    page_names = ', '.join(html.escape(str(name)) for name in pages if str(name or '').strip())
    head = [
        '<!doctype html><html lang="vi"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{shown_brand} - Privacy</title>',
        f'<style>{_PRIVACY_CSS}</style>',
        '</head><body>',
    ]
    vietnamese = _policy_block(_PRIVACY_VI, shown_brand, f' của {page_names}' if page_names else '')
    english = _policy_block(_PRIVACY_EN, shown_brand, f' of {page_names}' if page_names else '')
    return '\n'.join(head + vietnamese + ['<hr>'] + english + ['</body></html>'])
