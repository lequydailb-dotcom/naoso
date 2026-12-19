"""Kênh Threads của Meta: bot trả lời bình luận dưới bài Threads của chủ shop.

Tin tới route `/threads/webhook`, bot `threads_bot.ThreadsBot` trả lời. API Threads không có tin
nhắn riêng, nên mỗi cuộc trò chuyện ở đây luôn là một chuỗi trả lời công khai dưới một bài đăng.
Chuỗi bí mật có dạng "<threads user id> <access token> <app secret>" như các kênh Meta khác;
bình thường nút Đăng nhập Threads trên thẻ Kết nối Meta (`threads_oauth`) ghi và gia hạn nó."""

from channels import KenhSpec
import localefmt

_ENGLISH_TEXT = {
    'lay_token': (
        'Connect it on the Meta connection card, Connections page: paste the Threads App ID and Threads '
        'App secret and click Log in to Threads. Naota gets and renews the token by itself.'
    ),
    'tom_tat': (
        'Replies under your Threads posts. Threads has no private messages: the bot only answers publicly, '
        'up to 500 characters each.'
    ),
}

SPEC = KenhSpec(
    id='threads',
    nhan='Threads',
    kind='bot',
    logo='threads',
    mau='#000000',
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': False},
    lay_token=(
        'Nối ở thẻ Kết nối Meta, trang Kết nối: dán Threads App ID và Threads App secret rồi bấm Đăng nhập '
        'Threads. Naota tự lấy và tự gia hạn token.'
    ),
    tom_tat=(
        'Bình luận dưới bài Threads của bạn. Threads không có tin nhắn riêng: bot chỉ trả lời công khai, tối đa '
        '500 ký tự mỗi câu.'
    ),
    en=_ENGLISH_TEXT,
)

WEBHOOK_PATH = '/threads/webhook'
# Nối bằng nút Đăng nhập Threads trên thẻ Kết nối Meta, không dán token tay.
CONNECT_CARD = True


def _bot_class():
    """Nạp lớp bot lúc cần, để trang Kênh mở ra không kéo theo module Threads."""
    import threads_bot

    return threads_bot.ThreadsBot


class _DeferredBot:
    """Gọi như gọi lớp `ThreadsBot`, nhưng chỉ import module bot ở lần gọi đầu."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredBot()


async def verify_token(token: str) -> dict:
    import httpx
    import threads_bot

    parts = threads_bot.split_credentials(token)
    access = parts.get('access_token')
    if not (parts.get('user_id') and access):
        needed = localefmt.chu(
            'Cần Threads user ID và token, cách nhau dấu cách',
            'The Threads user ID and token are needed, separated by a space',
        )
        return {'ok': False, 'error': needed}
    async with httpx.AsyncClient(timeout=15) as client:
        profile = await threads_bot.whoami(client, access)
    if not profile.get('ok'):
        return {'ok': False, 'error': profile.get('error', '')}
    handle = profile.get('username', '')
    return dict(
        ok=True,
        username=handle,
        bot_name=profile.get('name') or handle,
        vao_duoc_nhom=False,
        account_type='',
    )


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    secret = str(tk.get('token') or '').strip()
    if not secret:
        return False, localefmt.chu(
            'tài khoản Threads này chưa có thông tin đăng nhập',
            'this Threads account has no credentials yet',
        )
    replier = _bot_class()(secret, '', None, giau_trang_thai=True)
    return await replier.send_text(chat_id, text)
