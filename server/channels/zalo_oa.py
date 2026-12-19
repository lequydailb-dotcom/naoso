"""Kênh Zalo OA qua Official Account Open API v3 chính thức.

Bot riêng (`zalo_oa_bot.ZaloOABot`) trả lời hộp thư của một Zalo Official Account; tin tới route
`/zalo-oa/webhook`. Kho tài khoản kênh giữ một chuỗi bí mật mã hoá cho mỗi tài khoản, nên bốn
thông tin được ghép thành "<App ID> <App secret key> <OA secret key> <Refresh token>". Refresh
token lấy từ nút Cấp quyền bằng Zalo (OAuth v4, `zalo_oa_oauth`) hoặc dán tay; sau lần làm mới
đầu tiên Naota ghi lại chuỗi thành JSON chứa các token đã xoay (`zalo_oa_bot.TokenKeeper`).

Khác kênh `zalo`: kênh đó là Zalo Bot API riêng (tài khoản bot tạo trong "Zalo Bot Manager"),
còn OA là trang doanh nghiệp mà khách bấm theo dõi."""

from channels import KenhSpec
import localefmt

_ENGLISH_TEXT = {
    'lay_token': (
        'Naota needs an HTTPS domain. On developers.zalo.me create an app, link your OA, verify '
        'the domain (paste the code in the box below), set the webhook to the address below and '
        'enable the user_send_* and oa_send_* events (so the bot reads files staff send). Then paste the App ID, App secret key and OA secret key '
        'separated by spaces and click Grant access with Zalo (OAuth v4). The old way still works: add '
        'a Refresh token at the end and click Check. Details: docs/en/35-zalo-oa.md.'
    ),
    'tom_tat': (
        'Your business Zalo Official Account inbox. Private chats only; once a customer has been '
        'quiet for a while, Zalo no longer lets the OA reply freely.'
    ),
}

SPEC = KenhSpec(
    id='zalo_oa',
    nhan='Zalo OA',
    kind='bot',
    logo='zalo',
    mau='#0068FF',
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': True},
    lay_token=(
        'Cần Naota có tên miền HTTPS. Ở developers.zalo.me tạo app, liên kết OA, xác thực tên miền '
        '(dán mã vào ô bên dưới), đặt webhook bằng địa chỉ bên dưới và bật các sự kiện user_send_* và oa_send_* (để bot đọc file nhân viên gửi). '
        'Rồi dán App ID, App secret key, OA secret key cách nhau dấu cách và bấm Cấp quyền bằng Zalo '
        '(OAuth v4). Vẫn dán được kiểu cũ, thêm Refresh token ở cuối rồi Kiểm tra. '
        'Chi tiết: docs/35-zalo-oa.md.'
    ),
    tom_tat=(
        'Hộp thư Zalo Official Account của doanh nghiệp. Chỉ chat riêng; khách lâu không nhắn thì '
        'Zalo không cho OA trả lời tự do nữa.'
    ),
    en=_ENGLISH_TEXT,
)

# Route Zalo gọi tới; form Kênh lấy để hiện qua GET /channels/webhook-info.
WEBHOOK_PATH = '/zalo-oa/webhook'


def _bot_class():
    """Nạp lớp bot lúc cần, để trang Kênh mở ra không kéo theo module Zalo OA."""
    import zalo_oa_bot

    return zalo_oa_bot.ZaloOABot


class _DeferredBot:
    """Gọi như gọi lớp `ZaloOABot`, nhưng chỉ import module bot ở lần gọi đầu."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredBot()


async def _with_bot(account: dict, action):
    """Dựng bot rồi chạy `action(bot)`. Tài khoản đã lưu token theo id thì không cần chuỗi bí mật."""
    secret = str(account.get('token') or '').strip()
    account_id = str(account.get('id') or '')
    if not (secret or account_id):
        return False, localefmt.chu(
            'tài khoản Zalo OA này chưa có thông tin đăng nhập',
            'this Zalo OA account has no credentials yet',
        )
    return await action(_bot_class()(secret, '', None, giau_trang_thai=True, account_id=account_id))


async def verify_token(token: str) -> dict:
    import zalo_oa_bot

    checked = await zalo_oa_bot.check_credentials(token)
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
