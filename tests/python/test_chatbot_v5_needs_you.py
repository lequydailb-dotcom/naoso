"""Chatbot v5: the "Needs you" tab, and which bot a logged chat belongs to.

1. Once the owner opens a chat (it is read) it leaves "Needs you"; a fresh customer message puts it
   back.
2. A friend-request notice ("X đã đồng ý kết bạn", "Bạn vừa kết bạn với X") is not a customer
   waiting for an answer.
3. A chat the channel logged without a bot (Zalo "record chats") belongs to the bot on duty for
   its account, both when it comes in and, for chats logged earlier, through `fill_missing_bots`.
   So on a nick that has a bot the bar offers "Allow here", never "Create an A.I. for this
   channel".

  python tests/python/test_chatbot_v5_needs_you.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-cbv5n-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import channel_accounts  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)

account, problem = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '111:aaa', 'label': 'Page Một', 'bot_username': 'mot_bot'}
)
check('(setup) an account', account, problem)
lan, _ = chatbot_store.create_bot(
    {'name': 'Lan', 'agent_slug': 'lan', 'brain': 'b', 'account_ids': [account]}
)


def customer_says(chat, text):
    return conversations.ghi_su_kien(
        {
            'channel': 'telegram',
            'account_id': account,
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': 'customer',
            'sender_id': 'k' + chat,
            'sender_name': 'Khách',
            'text': text,
            'bot_id': '',
        }
    )


def inbox_row(chat):
    rows = client.get('/conversations?limit=100').json()['items']
    return next(row for row in rows if row['external_chat_id'] == chat)


# --- 3. a logged chat takes the account's bot
customer_says('701', 'Shop ơi còn hàng không?')
check(
    'a chat logged without a bot takes the bot on duty for its account',
    inbox_row('701')['bot_id'] == lan,
    inbox_row('701')['bot_id'],
)
conversations.set_account_bot('telegram:' + account, '')
check('(setup) an older chat left without a bot', inbox_row('701')['bot_id'] == '')
check(
    "fill_missing_bots gives it back the account's bot",
    conversations.fill_missing_bots() >= 1 and inbox_row('701')['bot_id'] == lan,
)
check('fill_missing_bots changes nothing the second time', conversations.fill_missing_bots() == 0)
chat = inbox_row('701')
check(
    'the bar knows the bot, so it never offers Create an A.I. on this account',
    chat['bot_id'] == lan and chat['bot_name'] == 'Lan',
    chat,
)

# --- 1. reading it takes it out of "Needs you"
check(
    'an unread customer message with nobody on it (bot off): Needs you',
    (chat['who'], chat['who_code']) == ('you', 'bot_off_waiting'),
    chat['who_code'],
)
client.post(f"/conversations/{chat['id']}/read")
chat = inbox_row('701')
check('opened (read): out of Needs you, logged only', chat['who'] == 'log', chat['who_code'])
customer_says('701', 'Alo shop?')
check('a new customer message brings it back', inbox_row('701')['who'] == 'you')

# --- 2. friend-request notices
FRIEND_NOTICES = (
    ('702', 'Linh Nguyễn đã đồng ý kết bạn', "'đã đồng ý kết bạn' is not a customer waiting"),
    ('703', 'Bạn vừa kết bạn với Y Tran', "'Bạn vừa kết bạn với' is not a customer waiting"),
)
for chat_id, notice, _ in FRIEND_NOTICES:
    customer_says(chat_id, notice)
for chat_id, _, label in FRIEND_NOTICES:
    check(label, inbox_row(chat_id)['who'] != 'you', inbox_row(chat_id)['who_code'])
check(
    'a real question after it is',
    customer_says('703', 'Cho em hỏi giá') and inbox_row('703')['who'] == 'you',
)
check(
    'the rule itself',
    conversations.la_tin_ket_ban('Uyen Le đã đồng ý kết bạn')
    and not conversations.la_tin_ket_ban('Kết bạn với shop thì có giảm giá không?'),
)
tab_counts = client.get('/conversations?limit=1').json()['who_counts']
check('the Needs you count follows the same rule', tab_counts['you'] == 2, tab_counts)

print()
print(f'{len(failures)} FAIL' if failures else 'all ok')
sys.exit(1 if failures else 0)
