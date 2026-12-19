"""Kênh WhatsApp qua Cloud API chính thức của Meta.

Tin khách tới route `/whatsapp/webhook`, bot riêng (`whatsapp_bot.WhatsAppBot`) trả lời.
Kho tài khoản kênh chỉ giữ một chuỗi bí mật mã hoá cho mỗi tài khoản, nên ba thông tin của một số
điện thoại được ghép chung một chuỗi "<phone number id> <access token> <app secret>";
`whatsapp_bot.split_credentials` nhận ra từng phần theo hình dạng của nó.
"""

from __future__ import annotations

from channels import KenhSpec
import localefmt

_ENGLISH_TEXT = {
    'lay_token': (
        'Naota needs an HTTPS domain. On developers.facebook.com create a WhatsApp app, set the '
        'webhook shown on the Channels page, then paste three things separated by spaces: the '
        'Phone number ID, a permanent Access token, the App secret. Details: docs/en/29-slack-whatsapp.md.'
    ),
    'tom_tat': (
        'The most used messaging app worldwide. Private chats only; you cannot message a customer '
        'first once 24 hours have passed since their last message.'
    ),
}

SPEC = KenhSpec(
    id='whatsapp',
    nhan='WhatsApp',
    kind='bot',
    logo='whatsapp',
    mau='#25D366',
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': True},
    lay_token=(
        'Cần Naota có tên miền HTTPS. Ở developers.facebook.com tạo app WhatsApp, đặt webhook theo '
        'trang Kênh, rồi dán ba thứ cách nhau dấu cách: Phone number ID, Access token vĩnh viễn, '
        'App secret. Chi tiết: docs/en/29-slack-whatsapp.md.'
    ),
    tom_tat='Kênh nhắn tin phổ biến nhất thế giới. Chỉ chat riêng; ngoài 24 giờ kể từ tin cuối của khách thì không nhắn trước được.',
    en=_ENGLISH_TEXT,
)

# Tên hiện ra cho từng phần của chuỗi bí mật, theo đúng thứ tự người dùng dán.
_CREDENTIAL_PARTS = (
    ('phone_number_id', 'Phone number ID'),
    ('access_token', 'Access token'),
    ('app_secret', 'App secret'),
)


def _bot_class():
    """Nạp lớp bot lúc cần, để mở trang Kênh không phải nạp cả thư viện WhatsApp."""
    import whatsapp_bot

    return whatsapp_bot.WhatsAppBot


class _DeferredBot:
    """Gọi như gọi lớp `WhatsAppBot`, nhưng chỉ import module bot ở lần gọi đầu."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredBot()


async def _with_bot(account: dict, action):
    """Dựng bot cho một tài khoản rồi chạy `action(bot)`; thiếu bí mật thì trả `(False, lỗi)`."""
    secret = str(account.get('token') or '').strip()
    if not secret:
        return False, localefmt.chu(
            'tài khoản WhatsApp này chưa có thông tin đăng nhập',
            'this WhatsApp account has no credentials yet',
        )
    return await action(_bot_class()(secret, '', None, giau_trang_thai=True))


async def verify_token(token: str) -> dict:
    import httpx
    import whatsapp_bot

    parts = whatsapp_bot.split_credentials(token)
    absent = [label for key, label in _CREDENTIAL_PARTS if not parts.get(key)]
    if absent:
        listed = ', '.join(absent)
        return {'ok': False, 'error': localefmt.chu('Còn thiếu: ' + listed, 'Missing: ' + listed)}
    async with httpx.AsyncClient(timeout=15) as client:
        profile = await whatsapp_bot.whoami(client, parts['phone_number_id'], parts['access_token'])
    if not profile.get('ok'):
        return {'ok': False, 'error': profile.get('error', '')}
    return dict(
        ok=True,
        username=profile.get('username', ''),
        bot_name=profile.get('bot_name', ''),
        vao_duoc_nhom=False,
        account_type='',
    )


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    return await _with_bot(tk, lambda bot: bot.send_text(chat_id, text))


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Gửi một ảnh hoặc tệp chủ shop chọn trong hộp thư; trả `(ok, lỗi)` giống `gui`."""
    return await _with_bot(tk, lambda bot: bot.send_file(path, caption, chat=chat_id))
