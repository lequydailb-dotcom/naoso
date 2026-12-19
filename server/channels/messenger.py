"""Facebook Messenger channel on Meta's official Messenger Platform. A dedicated bot answers a Facebook Page's
inbox through ``messenger_bot.MessengerBot``, fed by the ``/messenger/webhook`` route.

The account secret packs one Page's three credentials into one string, "<page id> <page access token> <app
secret>", because the channel-account store keeps a single encrypted secret per account.
``messenger_bot.split_credentials`` recognises each part by its shape.
"""

from __future__ import annotations

from channels import KenhSpec
import localefmt

# the connected Pages' inbox, plus Instagram DMs and comments
NETWORKS = ('facebook', 'instagram')

SPEC = KenhSpec(
    id='messenger',
    nhan='Messenger',
    kind='bot',
    logo='messenger',
    mau='#0866FF',
    lay_token=(
        'Cần Naota có tên miền HTTPS. Ở developers.facebook.com tạo app, thêm sản phẩm Messenger, gắn '
        'Fanpage, đặt webhook bằng địa chỉ và mã xác minh hiện bên dưới (tick messages và '
        'messaging_postbacks, message_echoes, feed), rồi dán ba thứ cách nhau dấu cách: Page ID, token '
        'Trang, App secret.'
    ),
    tom_tat=(
        'Hộp thư và bình luận Fanpage Facebook. Chỉ chat riêng; ngoài 24 giờ kể từ tin cuối của khách '
        'thì không nhắn lại được. Trả lời người ngoài cần chuyển app Meta sang chế độ Live.'
    ),
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': True},
    en={
        'lay_token': (
            'Naota needs an HTTPS domain. On developers.facebook.com create an app, add the '
            'Messenger product, connect your Facebook Page, set the webhook with the address and '
            'verify token shown below (tick messages, messaging_postbacks, message_echoes and feed), '
            'then paste three things separated by spaces: the Page ID, the Page token, the App '
            'secret.'
        ),
        'tom_tat': (
            'Your Facebook Page inbox and comments. Private chats only; no message once 24 hours '
            "have passed since the customer's last one. Replying to the public needs the Meta app "
            'switched to Live.'
        ),
    },
)

# Meta calls this route; the Channels form shows it next to the verify token (GET /channels/webhook-info).
WEBHOOK_PATH = '/messenger/webhook'
# the step-by-step guide linked from the add-account form, by file name under docs/ and docs/en/
GUIDE = {'vi': '31-messenger-tung-buoc.md', 'en': '31-messenger-step-by-step.md'}
# A Connections page card links a Page through Facebook Login and sets up the webhook. The add-account form
# points to it, and a Page connected there already counts as a channel here.
CONNECT_CARD = True
# One bot may serve up to 100 Pages (other channels allow 20). Meta delivers every Page to the same webhook route,
# so a Page costs no connection or poller while the bot runs. A Page's linked Instagram account shares the same
# channel account, so this limit covers Instagram as well.
MAX_ACCOUNTS_PER_BOT = 100

# (label shown when missing, key in split_credentials' result)
_REQUIRED_PARTS = (
    ('Page ID', 'page_id'),
    ('Page access token', 'access_token'),
    ('App secret', 'app_secret'),
)


def _bot_class():
    from messenger_bot import MessengerBot

    return MessengerBot


class _DeferredBot:
    """Callable stand-in for the bot class, so messenger_bot is imported only when a bot is built."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredBot()


async def verify_token(token: str) -> dict:
    import httpx
    from messenger_bot import split_credentials, whoami

    parts = split_credentials(token)
    missing = [label for label, key in _REQUIRED_PARTS if not parts.get(key)]
    if missing:
        listed = ', '.join(missing)
        return {'ok': False, 'error': localefmt.chu('Còn thiếu: ' + listed, 'Missing: ' + listed)}
    async with httpx.AsyncClient(timeout=15) as http:
        page = await whoami(http, parts['page_id'], parts['access_token'], parts['app_secret'])
    if not page.get('ok'):
        return {'ok': False, 'error': page.get('error', '')}
    return {
        'ok': True,
        'username': page.get('username', ''),
        'bot_name': page.get('bot_name', ''),
        'vao_duoc_nhom': False,
        'account_type': '',
    }


def _account_bot(tk: dict):
    """(bot, None) for the account, or (None, refusal) when it holds no credentials yet."""
    secret = str(tk.get('token') or '').strip()
    if not secret:
        refusal = localefmt.chu(
            'tài khoản Messenger này chưa có thông tin đăng nhập',
            'this Messenger account has no credentials yet',
        )
        return None, (False, refusal)
    return _bot_class()(secret, '', None, giau_trang_thai=True), None


async def gui(
    tk: dict, chat_id: str, text: str, chat_type: str = 'private', reply_comment: dict = None
):
    """Send a text. With ``reply_comment`` ({"id", "name"}, added 2026-11-30) the answer goes under that one
    comment of a comment thread."""
    bot, refusal = _account_bot(tk)
    if refusal:
        return refusal
    if not reply_comment:
        return await bot.send_text(chat_id, text)
    return await bot.send_text(chat_id, text, reply_comment=reply_comment)


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Send one image or file the owner chose in the inbox; returns ``(ok, error)`` like ``gui``."""
    bot, refusal = _account_bot(tk)
    if refusal:
        return refusal
    return await bot.send_file(path, caption, chat=chat_id)
