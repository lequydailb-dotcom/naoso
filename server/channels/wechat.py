"""Kênh WeChat qua API Official Account chính thức.

Bot riêng (`wechat_bot.WeChatBot`) trả lời người theo dõi một WeChat Official Account; tin tới
route `/wechat/webhook`. Kho tài khoản kênh giữ một chuỗi bí mật mã hoá cho mỗi tài khoản, nên
thông tin của một Official Account được ghép thành "<AppID> <AppSecret> [EncodingAESKey] [gh_...]";
`wechat_bot.split_credentials` nhận từng phần theo hình dạng. `Token` trong phần cấu hình máy chủ
của WeChat do Naota tự sinh và hiện trên form, cạnh địa chỉ webhook.

Lý do dùng Official Account chứ không dùng WeChat cá nhân: xem đầu file `wechat_bot.py`."""

from channels import KenhSpec
import localefmt

_ENGLISH_TEXT = {
    'lay_token': (
        'Naota needs a public domain and a verified WeChat Official Account (or the sandbox test '
        'account). On mp.weixin.qq.com, Basic Configuration: add the IP of the Naota machine to the IP '
        'whitelist and set the server URL and Token to the two lines below. Then paste the AppID and '
        'AppSecret separated by a space, plus the EncodingAESKey when you choose Safe mode. '
        'Details: docs/en/36-wechat.md.'
    ),
    'tom_tat': (
        'Your business WeChat Official Account, for customers in China. Private chats only, sends '
        'images but not documents; no reply once a follower has been quiet for 48 hours.'
    ),
}

SPEC = KenhSpec(
    id='wechat',
    nhan='WeChat',
    kind='bot',
    logo='wechat',
    mau='#07C160',
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': True},
    lay_token=(
        'Cần Naota có tên miền công khai và một WeChat Official Account đã xác minh (hoặc tài khoản thử '
        'nghiệm). Ở mp.weixin.qq.com, mục Cấu hình cơ bản: thêm IP máy Naota vào IP whitelist, đặt URL '
        'và Token máy chủ theo hai dòng bên dưới. Rồi dán AppID và AppSecret cách nhau dấu cách, thêm '
        'EncodingAESKey nếu chọn Chế độ an toàn. Chi tiết: docs/36-wechat.md.'
    ),
    tom_tat=(
        'Tài khoản WeChat Official Account của doanh nghiệp, hợp khi có khách Trung Quốc. Chỉ chat riêng, '
        'gửi được ảnh, không gửi được tài liệu; khách quá 48 giờ không nhắn thì không trả lời được.'
    ),
    en=_ENGLISH_TEXT,
)

# Route WeChat gọi tới; form Kênh lấy để hiện qua GET /channels/webhook-info.
WEBHOOK_PATH = '/wechat/webhook'

GUIDE = {'vi': '36-wechat.md', 'en': '36-wechat.md'}


def _bot_class():
    """Nạp lớp bot lúc cần, để trang Kênh mở ra không kéo theo module WeChat."""
    import wechat_bot

    return wechat_bot.WeChatBot


class _DeferredBot:
    """Gọi như gọi lớp `WeChatBot`, nhưng chỉ import module bot ở lần gọi đầu."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredBot()


async def _with_bot(account: dict, action):
    """Dựng bot cho một tài khoản rồi chạy `action(bot)`; thiếu bí mật thì trả `(False, lỗi)`."""
    secret = str(account.get('token') or '').strip()
    if not secret:
        return False, localefmt.chu(
            'tài khoản WeChat này chưa có thông tin đăng nhập',
            'this WeChat account has no credentials yet',
        )
    bot = _bot_class()(
        secret, '', None, giau_trang_thai=True, account_id=str(account.get('id') or '')
    )
    return await action(bot)


async def verify_token(token: str) -> dict:
    import wechat_bot

    checked = await wechat_bot.check_credentials(token)
    if not checked.get('ok'):
        return {'ok': False, 'error': checked.get('error', '')}
    return dict(
        ok=True,
        username=checked.get('username', ''),
        bot_name=checked.get('bot_name', ''),
        vao_duoc_nhom=False,
        account_type=checked.get('account_type', ''),
    )


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    return await _with_bot(tk, lambda bot: bot.send_text(chat_id, text))


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Gửi một ảnh hoặc tệp chủ shop chọn trong hộp thư; trả `(ok, lỗi)` giống `gui`."""
    return await _with_bot(tk, lambda bot: bot.send_file(path, caption, chat=chat_id))
