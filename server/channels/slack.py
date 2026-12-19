"""Slack as a channel: a dedicated bot over Socket Mode, the work itself is in `slack_bot.SlackBot`.

One account stores a single encrypted secret, so a Slack account keeps both tokens of its app in
that one string, separated by a space: "xoxb-... xapp-..."."""

from channels import KenhSpec
import localefmt

_API_BASE = 'https://slack.com/api/'
_DOCS = 'docs/en/29-slack-whatsapp.md'

SPEC = KenhSpec(
    id='slack',
    nhan='Slack',
    kind='bot',
    logo='slack',
    mau='#4A154B',
    nang_luc=dict(nhom=True, gui_chu=True, gui_file=True),
    tom_tat='Hợp cho đội nhóm và khách doanh nghiệp. Vào được kênh, gửi được ảnh và tài liệu.',
    lay_token=(
        f'Tạo một app Slack từ manifest trong {_DOCS}, cài vào workspace, rồi dán CẢ HAI token'
        ' cách nhau một dấu cách: Bot token (xoxb-...) và App token (xapp-...).'
    ),
    en=dict(
        tom_tat=(
            'Good for teams and business customers. Joins channels, sends images and documents.'
        ),
        lay_token=(
            f'Create a Slack app from the manifest in {_DOCS}, install it to the workspace,'
            ' then paste BOTH tokens separated by a space: the Bot token (xoxb-...)'
            ' and the App token (xapp-...).'
        ),
    ),
)


def Transport(*args, **kwargs):
    """Build a `SlackBot`. The Slack client is imported here, on the first real bot, so merely
    listing the channels never loads it."""
    import slack_bot

    return slack_bot.SlackBot(*args, **kwargs)


def _failure(text_vi: str, text_en: str) -> dict:
    return {'ok': False, 'error': localefmt.chu(text_vi, text_en)}


async def _call(client, method: str, bearer: str) -> dict:
    reply = await client.post(_API_BASE + method, headers={'Authorization': f'Bearer {bearer}'})
    return reply.json()


async def verify_token(token: str) -> dict:
    """Confirm the bot token through auth.test and the app token through apps.connections.open."""
    import httpx
    from slack_bot import split_tokens, _explain_error

    bot_token, app_token = split_tokens(token)
    if not (bot_token and app_token):
        return _failure(
            'Cần cả hai token: Bot token (xoxb-...) và App token (xapp-...), cách nhau một dấu cách.',
            'Both tokens are needed: the Bot token (xoxb-...) and the App token (xapp-...),'
            ' separated by a space.',
        )
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            identity = await _call(client, 'auth.test', bot_token)
            socket = await _call(client, 'apps.connections.open', app_token)
    except Exception as exc:
        return _failure(f'Không nối được Slack: {exc}', f'Could not reach Slack: {exc}')
    if not identity.get('ok'):
        why = _explain_error(identity.get('error'))
        return _failure(f'Bot token bị từ chối: {why}', f'Bot token refused: {why}')
    if not socket.get('ok'):
        why = _explain_error(socket.get('error'))
        return _failure(
            f'App token bị từ chối: {why}. Bật Socket Mode và cấp scope connections:write.',
            f'App token refused: {why}. Turn on Socket Mode and grant connections:write.',
        )
    bot_user = str(identity.get('user') or '')
    return {
        'ok': True,
        'username': bot_user,
        'bot_name': bot_user,
        'vao_duoc_nhom': True,
        'account_type': str(identity.get('team') or ''),
    }


def _sending_bot(account: dict):
    """A status-silent bot for one outgoing message, or None when the account has no token."""
    secret = str(account.get('token') or '').strip()
    return Transport(secret, '', None, giau_trang_thai=True) if secret else None


def _no_token():
    return False, localefmt.chu(
        'tài khoản Slack này chưa có token', 'this Slack account has no token yet'
    )


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private'):
    bot = _sending_bot(tk)
    if bot is None:
        return _no_token()
    return await bot.send_text(chat=chat_id, text=text)


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Deliver one image or file chosen in the inbox; returns `(ok, error)` like `gui`."""
    bot = _sending_bot(tk)
    if bot is None:
        return _no_token()
    return await bot.send_file(path, caption=caption, chat=chat_id)
