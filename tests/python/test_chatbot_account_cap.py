"""Per-channel limit on how many accounts a single bot serves (a shop with 26 Fanpages wants one bot).

    python tests/python/test_chatbot_account_cap.py

1. Each channel has its own limit. Messenger (Facebook Pages; Instagram goes through the Page)
   allows 100. Channels that poll or keep a session per account, Telegram here, stay at 20.
2. Going over the limit is refused, and the message names the channel. Previously the list was
   silently trimmed to its first 20: ticking 26 Pages stored 20, six Pages had no bot, and the
   form still said "saved".
3. The Channels tab route (POST /channels/accounts/{id}/bot) applies the same per-channel limit.
4. Creating a bot from a pasted token that would go over the limit is refused before the account
   exists, so no orphan account is left behind.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = Path(tempfile.mkdtemp(prefix='naota-cbcap-'))
os.environ.update(
    {
        'NAOTA_STATE_DIR': str(STATE_DIR),
        'NAOTA_SESSIONS_DB': str(STATE_DIR / 'sessions.db'),
        'BRAINS_DIR': str(STATE_DIR / 'brains'),
        'NAOTA_ALLOWED_HOSTS': 'testserver',
    }
)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import chatbot_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    shown = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def new_account(fields):
    account_id, error = channel_accounts.create_account(fields)
    assert account_id, error
    return account_id


def fanpage(n):
    return new_account(
        {
            'channel': 'messenger',
            'label': f'Fanpage {n}',
            'token': f'10000{n:03d} EAAtoken{n} secret{n}',
        }
    )


def telegram_bot(n):
    return new_account(
        {
            'channel': 'telegram',
            'label': f'Bot {n}',
            'token': f'{900 + n}:tok{n}',
            'bot_username': f'b{n}_bot',
        }
    )


def accounts_on(bot_id):
    return chatbot_store.account_ids_of(chatbot_store.get_bot(bot_id))


def bot_form(name, account_ids, **extra):
    return {'name': name, 'agent_slug': 'lan', 'brain': 'b', 'account_ids': account_ids, **extra}


# --- 1. the limit each channel declares
for label, channel, limit in (
    ('Messenger declares 100', 'messenger', 100),
    ('Telegram keeps the default 20', 'telegram', 20),
    ('personal Zalo keeps the default 20', 'zalo_personal', 20),
    ('an unknown channel gets the default', 'nope', 20),
):
    check(label, channels.max_accounts_per_bot(channel) == limit)

pages = [fanpage(n) for n in range(101)]
telegrams = [telegram_bot(n) for n in range(21)]

shop_bot, message = chatbot_store.create_bot(bot_form('Trợ lý trực 24/24', pages[:26]))
check('one bot takes all 26 Fanpages', shop_bot and len(accounts_on(shop_bot)) == 26, message)
saved, message = chatbot_store.update_bot(shop_bot, {'account_ids': pages[:100]})
check('and up to 100', saved and len(accounts_on(shop_bot)) == 100, message)

# --- 2. too many is refused outright, never trimmed
saved, message = chatbot_store.update_bot(shop_bot, {'account_ids': pages[:101]})
check(
    '101 Fanpages: refused, with the channel and the count in the message',
    not saved and '100' in message and '101' in message and 'Messenger' in message,
    message,
)
check(
    'the bot keeps its 100 Pages (nothing cut, nothing lost)',
    len(accounts_on(shop_bot)) == 100,
)
crowded_bot, message = chatbot_store.create_bot(bot_form('Quá tải', telegrams[:21]))
check(
    'creating a bot with 21 Telegram bots: refused, not cut to 20',
    crowded_bot is None and '21' in message,
    message,
)
saved, message = chatbot_store.update_bot(shop_bot, {'account_ids': pages[:30] + telegrams[:20]})
check('30 Pages + 20 Telegram bots on one bot: each channel counted on its own', saved, message)
saved, message = chatbot_store.update_bot(shop_bot, {'account_ids': pages[:5] + telegrams[:21]})
check(
    '21 Telegram bots: refused even though the bot has room for Pages',
    not saved and '20' in message and '21' in message,
    message,
)
check('and the bot is left as it was', len(accounts_on(shop_bot)) == 50)

# --- 3. moving one account onto the bot from the Channels tab
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import routes.channels as channel_routes  # noqa: E402

channel_routes._DEPS.restart_bot = lambda _bot_id: None
channel_routes._DEPS.stop_bot = lambda _bot_id: None
client = TestClient(main.app)


def attach(account_id):
    return client.post(f'/channels/accounts/{account_id}/bot', data={'bot_id': shop_bot})


chatbot_store.update_bot(shop_bot, {'account_ids': pages[:20] + telegrams[:20]})
resp = attach(pages[20])
check(
    'the 21st Fanpage moves onto the bot from the Channels tab (the old 20 cap is gone)',
    resp.status_code == 200 and resp.json().get('ok') and pages[20] in accounts_on(shop_bot),
    resp.text,
)
resp = attach(telegrams[20])
check(
    "the 21st Telegram bot is refused with the channel's cap",
    resp.status_code == 400 and '20' in resp.text,
    resp.text,
)
check('and stays off the bot', telegrams[20] not in accounts_on(shop_bot))
chatbot_store.update_bot(shop_bot, {'account_ids': pages[:100]})
resp = attach(pages[100])
check('the 101st Fanpage is refused', resp.status_code == 400 and '100' in resp.text, resp.text)

# --- 4. a refused bot made from a pasted token must not leave its account behind
accounts_before = len(channel_accounts.list_accounts())
token_bot, message = chatbot_store.create_bot(
    bot_form(
        'Token thừa',
        telegrams[:20],
        channel='telegram',
        token='999:moi',
        bot_username='moi_bot',
    )
)
check(
    '20 Telegram bots ticked + a new token: refused', token_bot is None and '20' in message, message
)
check(
    'and no account was created for that token',
    len(channel_accounts.list_accounts()) == accounts_before,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
