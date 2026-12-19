"""Telegram channel: a dedicated bot that long-polls through `telegram_bot.TelegramBot`."""

from __future__ import annotations

from channels import KenhSpec
import localefmt

# Every Bot API call has this shape; only the token and the method name change.
BOT_METHOD_URL = 'https://api.telegram.org/bot{token}/{method}'

SPEC = KenhSpec(
    id='telegram',
    nhan='Telegram',
    kind='bot',
    logo='telegram',
    mau='#229ED9',
    lay_token='Nhắn @BotFather trên Telegram, gõ /newbot rồi làm theo hướng dẫn.',
    tom_tat='Vào được nhóm, gửi được ảnh và tài liệu. Người Việt ít dùng.',
    tien_to_ten='@',
    nang_luc={'nhom': True, 'gui_chu': True, 'gui_file': True},
)

# A group can be retitled (setChatTitle) when the bot is an admin allowed to change group
# info. A private chat carries the person's own name, so Naota renames it locally only.
RENAMES = {'group': 'title'}


def _bot_class():
    # Imported on demand: loading the channel registry must not pull in httpx.
    from telegram_bot import TelegramBot

    return TelegramBot


class _DeferredTransport:
    """Callable stand-in for the bot class, resolved only when a bot is really built."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _DeferredTransport()


def _account_token(account: dict) -> str:
    return str(account.get('token') or '').strip()


def _missing_token_error() -> str:
    return localefmt.chu(
        'tài khoản Telegram này chưa có token', 'this Telegram account has no token yet'
    )


def _quiet_bot(token: str):
    # A throwaway sender: no polling, no status line in the dashboard.
    return _bot_class()(token, '', None, giau_trang_thai=True)


async def verify_token(token: str) -> dict:
    """Ask Telegram which bot owns this token (getMe)."""
    import httpx

    cleaned = str(token or '').strip()
    try:
        async with httpx.AsyncClient(timeout=15) as http:
            reply = await http.get(BOT_METHOD_URL.format(token=cleaned, method='getMe'))
        payload = reply.json()
    except Exception as exc:
        return {
            'ok': False,
            'error': localefmt.chu(
                f'Không nối được Telegram: {exc}', f'Could not reach Telegram: {exc}'
            ),
        }
    if not payload.get('ok'):
        refusal = localefmt.chu(
            'Token không hợp lệ (Telegram từ chối). Kiểm lại xem token '
            'này có đúng là token Telegram không.',
            'Invalid token (Telegram refused it). Check that this really is a Telegram bot token.',
        )
        return {'ok': False, 'error': refusal}
    me = payload.get('result') or {}
    return {
        'ok': True,
        'username': me.get('username') or '',
        'bot_name': me.get('first_name') or '',
        'vao_duoc_nhom': True,
        'account_type': '',
    }


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    """Send one text message from bot account `tk` to `chat_id`; returns `(ok, error)`."""
    token = _account_token(tk)
    if token:
        return await _quiet_bot(token).send_text(chat_id, text)
    return False, _missing_token_error()


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Send an image or file the owner chose in the inbox; `(ok, error)` like `gui`."""
    token = _account_token(tk)
    if token:
        return await _quiet_bot(token).send_file(path, caption, chat=chat_id)
    return False, _missing_token_error()


async def rename(tk: dict, chat_id: str, name: str, chat_type: str = 'private'):
    """Retitle a group. On refusal the error keeps Telegram's own wording (e.g. not an admin)."""
    import httpx

    token = _account_token(tk)
    if not token:
        return False, _missing_token_error()
    body = {'chat_id': chat_id, 'title': str(name)[:128]}
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            reply = await http.post(
                BOT_METHOD_URL.format(token=token, method='setChatTitle'), json=body
            )
        payload = reply.json() if reply.content else {}
    except Exception as exc:
        return False, f'{type(exc).__name__}: {exc}'
    if payload.get('ok'):
        return True, ''
    reason = str(payload.get('description') or f'HTTP {reply.status_code}')
    lowered = reason.lower()
    if 'not enough rights' not in lowered and 'admin' not in lowered:
        return False, reason
    return False, localefmt.chu(
        'Bot cần là quản trị viên nhóm, có quyền đổi thông tin nhóm. (' + reason + ')',
        'The bot must be a group admin allowed to change group info. (' + reason + ')',
    )
