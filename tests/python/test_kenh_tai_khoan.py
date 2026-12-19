"""Channel registry, channel accounts, and replying to customers from Naota (Chatbot V2).

    python tests/run.py kenh_tai_khoan      (no network needed)

All four areas below tend to break without anyone noticing:

1. The channel registry (`server/channels`). The bot store, the conversation store and the
   supervisor all read the same registry, and a channel's abilities come from its own module
   (only a module with `gui` can "reply from Naota").
2. Migration. An old bot kept its token inside its own record; it becomes a channel account whose
   id is the bot id, the token survives, old conversations still match the `kenh:bot_id` key, and
   chatbots.json no longer holds the token.
3. One bot, several accounts. Each account gets its own poller and a turn is filed under the
   account it came in on; an account already served by another bot cannot be attached (two
   pollers on one token both die with 409).
4. One API for every channel: /channels and /channels/accounts share one shape, watch exists only
   for account-type channels, delete refuses while a bot still serves the account, and
   /conversations/{id}/reply sends through the registry, stores a `human` message and TAKES OVER
   a chat that has a bot.
"""

from _paths import SERVER  # noqa: E402
import asyncio
import json
import os
import sys
import tempfile

STATE_ROOT = tempfile.mkdtemp(prefix='naota-kenh-')
os.environ['NAOTA_STATE_DIR'] = STATE_ROOT
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

from config import STATE_DIR  # noqa: E402
import secrets_store  # noqa: E402

# The OLD-style bot record is written before any store loads, so the real migration path runs.
LEGACY_BOT = {
    'id': 'bot_cu1',
    'name': 'Bot cũ',
    'agent': {'brain': 'b', 'slug': 'cskh'},
    'brain': 'b',
    'channel': 'zalo',
    'bot_username': 'BotCu',
    'token_enc': secrets_store.encrypt('9:cu'),
    'enabled': False,
    'groups': [],
    'created_at': 1,
    'updated_at': 1,
}
CHATBOTS_FILE = STATE_DIR / 'chatbots.json'
STATE_DIR.mkdir(parents=True, exist_ok=True)
CHATBOTS_FILE.write_text(json.dumps({'version': 1, 'bots': [LEGACY_BOT]}), encoding='utf-8')

import channels  # noqa: E402
import channel_accounts  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# --- Part 1: the channel registry ---
EVERY_CHANNEL = {
    'zalo',
    'zalo_personal',
    'zalo_oa',
    'messenger',
    'threads',
    'telegram',
    'slack',
    'whatsapp',
    'wechat',
    'lark',
    'api',
}
# Personal Zalo has a Transport (the bot can answer) but no token, so it is a bot channel yet not
# one whose accounts are created from a token.
TOKEN_CHANNELS = EVERY_CHANNEL - {'zalo_personal'}

check(
    'sổ có mười kênh: Zalo Bot, Zalo cá nhân, Zalo OA, Messenger, Threads, Telegram, Slack, WhatsApp, Lark, '
    'API nội bộ',
    set(channels.ids()) == EVERY_CHANNEL,
)
check('kênh gắn được bot = kênh có Transport', set(channels.bot_ids()) == EVERY_CHANNEL)
check(
    'kênh tạo tài khoản bằng token: mọi kênh trừ Zalo cá nhân',
    set(channels.bot_token_ids()) == TOKEN_CHANNELS,
)
check(
    'kho bot, kho hội thoại đọc CÙNG sổ',
    set(chatbot_store.KENH) == set(channels.bot_ids())
    and set(conversations.KENH) == set(channels.ids()),
)
check(
    'mặc định kênh bot vẫn là Telegram (bản ghi cũ không có channel là bot Telegram)',
    chatbot_store.KENH_DEFAULT == 'telegram',
)
personal_zalo = channels.spec('zalo_personal')
check(
    'Zalo cá nhân là kênh kind=account, có công tắc ghi, có trả lời từ Naota',
    personal_zalo
    and personal_zalo.kind == 'account'
    and personal_zalo.nl('ghi_theo_cong_tac')
    and personal_zalo.nl('tra_loi_tu_naota'),
)
telegram = channels.spec('telegram')
check(
    'Telegram: kind=bot, có nhóm, gửi file, trả lời từ Naota',
    telegram
    and telegram.kind == 'bot'
    and telegram.nl('nhom')
    and telegram.nl('gui_file')
    and telegram.nl('tra_loi_tu_naota'),
)
UI_FIELDS = ('id', 'nhan', 'logo', 'kind', 'nang_luc', 'lay_token', 'tom_tat')
first_ui_entry = channels.cho_giao_dien()[0]
check(
    'bản cho giao diện có logo, nhãn, năng lực, cách lấy token (giao diện không đoán theo id)',
    all(field in first_ui_entry for field in UI_FIELDS),
)
check(
    'kênh lạ: gui() trả lỗi chứ không ném',
    asyncio.run(channels.gui('viber', {}, '1', 'x'))[0] is False,
)

# --- Part 2: the old bot after migration ---
legacy = chatbot_store.get_bot('bot_cu1')
check(
    'CANARY: bot cũ có đúng một tài khoản, id = id bot',
    [account['id'] for account in legacy['accounts']] == ['bot_cu1']
    and legacy['token_set'] is True,
)
check('token còn nguyên sau di trú', chatbot_store.get_token('bot_cu1') == '9:cu')
stored_bot = json.loads(CHATBOTS_FILE.read_text(encoding='utf-8'))['bots'][0]
check(
    'token KHÔNG còn trong chatbots.json, bot chỉ trỏ qua accounts',
    'token_enc' not in stored_bot and stored_bot['accounts'] == ['bot_cu1'],
)
accounts_file_text = (STATE_DIR / 'channel_accounts.json').read_text(encoding='utf-8')
check('token ở kho tài khoản vẫn mã hoá, không dạng thô', '9:cu' not in accounts_file_text)
check(
    'channel/bot_username của bot là ảnh của tài khoản',
    legacy['channel'] == 'zalo' and legacy['bot_username'] == 'BotCu',
)
conversations.ghi_su_kien(
    {
        'channel': 'zalo',
        'account_id': 'bot_cu1',
        'bot_id': 'bot_cu1',
        'external_chat_id': 'c9',
        'sender_type': 'customer',
        'sender_id': 'c9',
        'sender_name': 'K',
        'text': 'hi',
    }
)
check(
    'hội thoại cũ khớp khoá kênh:bot_id nên tiếp quản vẫn đọc đúng',
    conversations.che_do('zalo', 'bot_cu1', 'c9') == 'ai',
)

# --- Part 3: channel accounts: create, duplicates, attach, one bot per account ---
telegram_account, error = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '3:t', 'label': 'TG', 'external_id': 'tgb'}
)
check(
    'tạo tài khoản token Telegram',
    bool(telegram_account) and telegram_account.startswith('acc_') and not error,
)
_, error = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '3:t2', 'external_id': '@TGB'}
)
check('cùng tên bot trên cùng kênh thì từ chối (409 là cả hai poller chết)', 'đã có' in error)
_, error = channel_accounts.create_account({'channel': 'zalo_personal', 'token': 'x'})
check('kênh không nhận token thì từ chối kèm danh sách kênh có', 'không gắn được' in error)
check(
    'tài khoản công khai KHÔNG kèm token',
    'token_enc' not in channel_accounts.get_account(telegram_account),
)


def legacy_account_ids():
    return chatbot_store.account_ids_of(chatbot_store.get_bot('bot_cu1'))


updated, error = chatbot_store.update_bot('bot_cu1', {'account_ids': ['bot_cu1', telegram_account]})
check(
    'bot trực HAI tài khoản (Zalo Bot + Telegram)',
    updated
    and [account['channel'] for account in chatbot_store.get_bot('bot_cu1')['accounts']]
    == ['zalo', 'telegram'],
)
second_bot, error = chatbot_store.create_bot(
    {'name': 'Bot 2', 'agent_slug': 'cskh', 'brain': 'b', 'account_ids': telegram_account}
)
check(
    'tài khoản đang bot khác trực thì bot mới KHÔNG gắn được',
    second_bot is None and 'đang do bot' in error,
)
second_bot, error = chatbot_store.create_bot(
    {
        'name': 'Bot 2',
        'agent_slug': 'cskh',
        'brain': 'b',
        'token': '4:z',
        'channel': 'zalo',
        'bot_username': 'BotHai',
    }
)
check(
    'dán token mới lúc tạo bot -> tài khoản mới sinh ra và gắn vào bot',
    bool(second_bot)
    and chatbot_store.get_bot(second_bot)['accounts'][0]['external_id'] == 'BotHai',
)
check(
    'token_owner tìm ra bot đang giữ tên bot đó theo kênh',
    (chatbot_store.token_owner('bothai', channel='zalo') or {}).get('id') == second_bot,
)
check(
    'bots_using_account',
    [bot['id'] for bot in chatbot_store.bots_using_account(telegram_account)] == ['bot_cu1'],
)


# --- Part 4: the supervisor: one poller per account, each turn filed under its account ---
class FakeTransport:
    """Stands in for a channel poller: remembers its callbacks and pretends to be polling."""

    def __init__(self, token, chat_id, answer_fn, command_fn=None, **kw):
        self.token = token
        self.answer_fn = answer_fn
        self.command_fn = command_fn
        self.kw = kw
        self._task = None
        self.status = 'off'
        self.last_error = ''

    def start(self):
        self.status = 'polling'
        self._task = type('NeverDone', (), {'done': lambda _self: False})()

    def stop(self):
        self.status = 'stopped'


for channel_id in ('zalo', 'telegram'):
    channels.module(channel_id).Transport = FakeTransport


async def echo_channel(text, meta=None, progress=None, channel='', bot=None):
    return {'text': f'[{channel}] ok', 'files': []}


chatbot_runtime.wire(
    answer=echo_channel,
    brain_root=lambda _brain: STATE_ROOT,
    read_agent=lambda _brain, _slug: ({}, ''),
)
started, error = chatbot_runtime.start_bot('bot_cu1')
running = chatbot_runtime._RUNNING.get('bot_cu1') or {}
check(
    'bật bot -> hai poller, mỗi tài khoản một',
    started and set(running.get('pollers', {})) == {'bot_cu1', telegram_account},
)
status = chatbot_runtime.status('bot_cu1')
check(
    'trạng thái gộp: running, kèm từng tài khoản',
    status['state'] == 'running'
    and sorted(entry['account_id'] for entry in status['accounts'])
    == sorted(['bot_cu1', telegram_account]),
)
telegram_poller = running['pollers'][telegram_account]
private_chat = {'chat_id': '77', 'chat_type': 'private', 'user_name': 'Lan', 'message_id': 1}
answer = asyncio.run(telegram_poller.answer_fn('hỏi', private_chat))
check(
    'lượt qua poller Telegram gọi engine với kênh telegram',
    answer.get('text') == '[telegram] ok',
)
legacy_conversations = conversations.danh_sach(bot_id='bot_cu1')
check(
    'CANARY: hội thoại ghi theo ĐÚNG tài khoản nhận tin (telegram:acc_...), không theo id bot',
    any(
        row['channel'] == 'telegram' and row['channel_account_id'] == f'telegram:{telegram_account}'
        for row in legacy_conversations
    ),
)
command_reply = asyncio.run(
    telegram_poller.command_fn('help', '', '77', {'chat_id': '77', 'message_id': 2})
)
telegram_chat = [row for row in legacy_conversations if row['channel'] == 'telegram'][0]
telegram_messages = conversations.tin_nhan(telegram_chat['id'])
check(
    'lệnh qua poller cũng vào đúng tài khoản',
    command_reply.get('reply') and telegram_messages[-2]['text'] == '/help',
)
check(
    'precheck của poller nhận meta có tài khoản và cho qua chat riêng',
    telegram_poller.kw['precheck_fn']('x', {'chat_id': '77', 'chat_type': 'private'}) is None,
)
# A failing Telegram poller turns the bot card red even while the Zalo poller keeps running.
telegram_poller.status = 'error'
telegram_poller.last_error = '401 Unauthorized'
status = chatbot_runtime.status('bot_cu1')
check(
    'một tài khoản lỗi thì trạng thái chung là lỗi, kèm lý do',
    status['state'] == 'error' and '401' in status['last_error'],
)
check(
    'tắt bot dừng mọi poller',
    chatbot_runtime.stop_bot('bot_cu1') and chatbot_runtime.status('bot_cu1')['state'] == 'off',
)

# --- Part 5: the HTTP API: /channels, /channels/accounts, watch, delete, reply ---
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
ACCOUNT_FIELDS = {
    'id',
    'account_key',
    'kind',
    'channel',
    'logo',
    'label',
    'state',
    'watch',
    'bot_id',
    'so_hoi_thoai',
    'chua_doc',
    'nang_luc',
    'xoa_duoc',
}


def delete_account(account_id, **form):
    return client.post(f'/channels/accounts/{account_id}/delete', data=form or None)


resp = client.get('/channels')
check(
    'GET /channels trả sổ đăng ký',
    resp.status_code == 200
    and {entry['id'] for entry in resp.json()['channels']} == set(channels.ids()),
)
resp = client.get('/channels/accounts')
listed = resp.json()['accounts']
check(
    'GET /channels/accounts: MỘT khuôn cho mọi kênh (cùng bộ khoá)',
    resp.status_code == 200
    and len(listed) >= 3
    and all(ACCOUNT_FIELDS <= set(account) for account in listed),
)
telegram_row = [account for account in listed if account['id'] == telegram_account][0]
check(
    'tài khoản bot: kind=bot, bot trực đúng tên, có số hội thoại',
    telegram_row['kind'] == 'bot'
    and telegram_row['bot_id'] == 'bot_cu1'
    and telegram_row['so_hoi_thoai'] >= 1
    and telegram_row['watch'] is None,
)
resp = client.post(f'/channels/accounts/{telegram_account}/watch', data={'on': '1'})
check(
    'tài khoản bot KHÔNG có công tắc ghi (400 nói rõ)',
    resp.status_code == 400 and 'đang bật' in resp.json()['error'],
)
resp = delete_account(telegram_account)
check(
    'xoá tài khoản còn bot trực -> từ chối',
    resp.status_code == 400 and 'đang do bot' in resp.json()['error'],
)
# The refusal has to carry everything the page needs to ask a proper question: the bot's name,
# the bot's BRAIN, and whether this is its last account. Without the brain we are back at the old
# dead end: channel accounts are global but a bot belongs to one brain, so the bot holding the
# account is often in another brain and the user had no way to find out where to switch to.
refusal = resp.json()
check(
    'từ chối kèm tên bot, brain của bot, và cờ tài khoản cuối cùng',
    refusal.get('bot_id') == 'bot_cu1'
    and refusal.get('bot_brain') == 'b'
    and refusal.get('bot_mot_tk') is False,
)

# go_khoi_bot=1 detaches the account from its bot and deletes it in the same call. A THIRD account
# is added for this, because `telegram_account` is still needed by the reply checks further down.
spare_account, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '8:phu', 'external_id': 'phubot'}
)
chatbot_store.update_bot('bot_cu1', {'account_ids': ['bot_cu1', telegram_account, spare_account]})
check('gắn thêm tài khoản thứ ba vào bot', spare_account in legacy_account_ids())
resp = delete_account(spare_account, go_khoi_bot='1')
check('gỡ khỏi bot rồi xoá -> ok', resp.status_code == 200 and resp.json().get('ok'))
check('tài khoản biến mất thật', channel_accounts.get_account(spare_account) is None)
check('và nó được gỡ khỏi bot, không để lại id mồ côi', spare_account not in legacy_account_ids())
check(
    'các tài khoản còn lại của bot KHÔNG bị đụng tới',
    legacy_account_ids() == ['bot_cu1', telegram_account],
)
check('và không báo là đã tắt bot nào', not resp.json().get('bot_tat'))

# Removing a bot's LAST account leaves it without a token, so it can no longer start. The bot must
# be switched OFF so its settings tell the truth, and the reply must say so: that bot lives on
# another page, maybe in another brain, and the user would not otherwise see the effect.
solo_account, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '9:solo', 'external_id': 'solobot'}
)
solo_bot, _error = chatbot_store.create_bot(
    {'name': 'Bot Solo', 'agent_slug': 'cskh', 'brain': 'b', 'account_ids': solo_account}
)
chatbot_store.set_enabled(solo_bot, True)
check(
    'dựng được bot chỉ có MỘT tài khoản, đang bật',
    bool(solo_bot) and chatbot_store.get_bot(solo_bot).get('enabled') is True,
)
first_try = delete_account(solo_account)
check('cờ tài khoản cuối cùng được báo đúng', first_try.json().get('bot_mot_tk') is True)
resp = delete_account(solo_account, go_khoi_bot='1')
check('gỡ tài khoản cuối cùng -> vẫn xoá được', resp.status_code == 200 and resp.json().get('ok'))
check(
    'và bot bị TẮT chứ không để nó khoe đang bật mà không trực gì',
    chatbot_store.get_bot(solo_bot).get('enabled') is False,
)
check(
    'bản ghi bot vẫn còn (gắn tài khoản khác vào là bật lại được)',
    chatbot_store.get_bot(solo_bot) is not None,
)
check('và server nói rõ đã tắt bot nào', resp.json().get('bot_tat') == 'Bot Solo')


async def token_always_valid(token):
    return {'ok': True, 'username': 'moibot', 'bot_name': 'Mới'}


telegram_module = channels.module('telegram')
telegram_module.verify_token = token_always_valid
new_token_form = {'channel': 'telegram', 'token': '5:m'}
resp = client.post('/channels/verify-token', data=new_token_form)
check('verify-token qua module kênh', resp.json().get('ok') and resp.json()['username'] == 'moibot')
resp = client.post('/channels/accounts', data=dict(new_token_form, label='Mới'))
free_account = resp.json().get('id')
check(
    'POST /channels/accounts chưa có tên thì tự kiểm rồi tạo',
    bool(free_account) and resp.json()['account']['external_id'] == 'moibot',
)
resp = client.post('/channels/verify-token', data=new_token_form)
check(
    'token đã là tài khoản rảnh -> chỉ về tài khoản đó thay vì báo trùng bot',
    resp.json().get('ok') is False and resp.json().get('account_id') == free_account,
)
resp = delete_account(free_account)
check(
    'xoá tài khoản rảnh -> ok',
    resp.status_code == 200 and channel_accounts.get_account(free_account) is None,
)
resp = client.post('/chatbots/verify-token', data=new_token_form)
check('đường cũ /chatbots/verify-token vẫn chạy (bí danh)', resp.json().get('ok') is True)

# Replying to a customer from Naota.
DELIVERED = []


async def deliver_ok(account, chat_id, text, chat_type='private'):
    DELIVERED.append((account.get('token'), chat_id, text, chat_type))
    return True, ''


async def deliver_fails(account, chat_id, text, chat_type='private'):
    return False, 'chat not found'


telegram_module.gui = deliver_ok
telegram_conv = [
    row for row in conversations.danh_sach(bot_id='bot_cu1') if row['channel'] == 'telegram'
][0]
reply_url = f"/conversations/{telegram_conv['id']}/reply"
resp = client.post(reply_url, data={'text': 'Dạ có ạ'})
check(
    'reply: gửi bằng token của tài khoản, đúng chat, ok',
    resp.json().get('ok') and DELIVERED == [('3:t', '77', 'Dạ có ạ', 'private')],
)
check(
    'reply: tin vào kho là tin human, và TIẾP QUẢN cuộc có bot',
    resp.json().get('tiep_quan') is True
    and conversations.chi_tiet(telegram_conv['id'])['mode'] == 'human'
    and conversations.tin_nhan(telegram_conv['id'])[-1]['sender_type'] == 'human',
)
resp = client.post(reply_url, data={'text': '   '})
check('reply tin rỗng -> 400', resp.status_code == 400)

telegram_module.gui = deliver_fails
stored_before = len(conversations.tin_nhan(telegram_conv['id']))
resp = client.post(reply_url, data={'text': 'x'})
check(
    'gửi hỏng -> 400 kèm lý do, KHÔNG ghi tin vào kho',
    resp.status_code == 400
    and 'chat not found' in resp.json()['error']
    and len(conversations.tin_nhan(telegram_conv['id'])) == stored_before,
)
resp = client.get('/conversations/channels')
check(
    'bí danh cũ /conversations/channels trả cùng khuôn tài khoản',
    resp.status_code == 200 and 'accounts' in resp.json(),
)

# The channel sources themselves must not contain an em dash.
CHANNEL_SOURCES = (
    'channels/__init__.py',
    'channels/telegram.py',
    'channels/zalo_bot.py',
    'channels/zalo_personal.py',
    'channel_accounts.py',
    'routes/channels.py',
)
for relative in CHANNEL_SOURCES:
    source_text = (SERVER / relative).read_text(encoding='utf-8')
    check(f'{relative} không dùng em dash', '\u2014' not in source_text)

if failures:
    print(f'\nĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_kenh_tai_khoan: tất cả pass')
