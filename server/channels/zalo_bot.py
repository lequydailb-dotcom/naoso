"""Zalo Bot channel (Zalo's official Bot API), stored under the id `zalo`.

The id stays `zalo` because existing records carry exactly that string. Long polling is done by
`zalo_bot.ZaloBot`.
"""

from __future__ import annotations

import channels
import localefmt

ZALO_API = 'https://bot-api.zaloplatforms.com/bot{token}/{method}'

_HOW_TO_GET_TOKEN = (
    'Mở app Zalo, tìm Official Account "Zalo Bot Manager", chọn Tạo bot. '
    'Tên bot bắt buộc mở đầu bằng chữ "Bot". Token được gửi về bằng tin nhắn Zalo.'
)

SPEC = channels.KenhSpec(
    id='zalo',
    nhan='Zalo Bot',
    kind='bot',
    logo='zalo',
    mau='#0068FF',
    lay_token=_HOW_TO_GET_TOKEN,
    tom_tat='Khách Việt Nam đã có sẵn trên máy. Chỉ chat riêng, chưa gửi được tài liệu.',
    # The basic plan cannot join groups; on a higher plan `verify_token` reports `vao_duoc_nhom`.
    nang_luc={'nhom': False, 'gui_chu': True, 'gui_file': False},
)


def _bot_class():
    # Imported on first use so loading the channel registry does not pull in the transport.
    import zalo_bot

    return zalo_bot.ZaloBot


class _OnDemand:
    """Stands in for the transport class and builds a real ZaloBot when called."""

    def __call__(self, *args, **kwargs):
        return _bot_class()(*args, **kwargs)


Transport = _OnDemand()


def _refused(vi: str, en: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(vi, en)}


async def verify_token(token: str) -> dict:
    import httpx

    url = ZALO_API.format(token=str(token or '').strip(), method='getMe')
    try:
        async with httpx.AsyncClient(timeout=15) as session:
            response = await session.post(url, json={})
        answer = response.json()
    except Exception as error:
        return _refused(f'Không nối được Zalo Bot: {error}', f'Could not reach Zalo Bot: {error}')
    if not answer.get('ok'):
        return _refused(
            'Token không hợp lệ (Zalo Bot từ chối). Kiểm lại xem token '
            'này có đúng là token Zalo Bot không.',
            'Invalid token (Zalo Bot refused it). Check that this really is a Zalo Bot token.',
        )
    account = answer.get('result') or {}
    name = account.get('account_name') or ''
    return {
        'ok': True,
        'username': name,
        'bot_name': name,
        # Zalo's BASIC plan keeps bots out of groups; say so right when the token is checked.
        'vao_duoc_nhom': bool(account.get('can_join_groups')),
        'account_type': account.get('account_type') or '',
    }


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    secret = str(tk.get('token') or '').strip()
    if not secret:
        return False, localefmt.chu(
            'tài khoản Zalo Bot này chưa có token', 'this Zalo Bot account has no token yet'
        )
    sender = _bot_class()(secret, '', None, giau_trang_thai=True)
    return await sender.send_text(chat_id, text)
