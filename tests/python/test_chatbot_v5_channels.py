"""Chatbot v5 phase 3 (chatbot-v5-spec, sections 7 and 9): what the server does for the Channels and
Stats tabs.

  1. POST /channels/accounts/{id}/bot puts exactly one bot on duty for an account. The account
     leaves whichever bot had it (that bot is switched off if this was its last account), "" takes
     the account off every bot, and unknown ids answer 404.
  2. POST /channels/no-bot marks an account "No bot needed": GET /channels/accounts reports it,
     its chats read "logged only / no_bot_wanted" rather than "no bot", and putting a bot on the
     account clears the mark.
  3. conversations.insights counts A.I., owner and customer messages per channel and per bot plus
     the average wait for a first answer; GET /conversations/insights sets the period against the
     one before.

    python tests/python/test_chatbot_v5_channels.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-cbv5c-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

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
import routes.channels  # noqa: E402

restarted = []
stopped = []
routes.channels._DEPS.restart_bot = restarted.append
routes.channels._DEPS.stop_bot = stopped.append
client = TestClient(main.app)

page_one, problem_one = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '111:aaa', 'label': 'Page Một', 'bot_username': 'mot_bot'}
)
page_two, problem_two = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '222:bbb', 'label': 'Page Hai', 'bot_username': 'hai_bot'}
)
check('(setup) two accounts', page_one and page_two, (problem_one, problem_two))
lan, _ = chatbot_store.create_bot(
    {'name': 'Lan', 'agent_slug': 'lan', 'brain': 'b', 'account_ids': [page_one]}
)
hoa, _ = chatbot_store.create_bot({'name': 'Hoa', 'agent_slug': 'hoa', 'brain': 'b'})
chatbot_store.set_enabled(lan, True)


def accounts_of(bot):
    return chatbot_store.account_ids_of(chatbot_store.get_bot(bot))


def put_on_duty(account, bot):
    return client.post(f'/channels/accounts/{account}/bot', data={'bot_id': bot})


check('(setup) Lan serves Page Một', accounts_of(lan) == [page_one])

# --- 1. one bot per account
answer = put_on_duty(page_one, hoa).json()
check('moving Page Một to Hoa: ok', answer.get('ok'), answer)
check(
    "Page Một is now Hoa's, and no longer Lan's",
    accounts_of(hoa) == [page_one] and accounts_of(lan) == [],
    (chatbot_store.get_bot(lan), chatbot_store.get_bot(hoa)),
)
check(
    'Lan lost its last account: switched off and its poller stopped, and the answer names it',
    answer.get('bot_tat') == 'Lan'
    and not chatbot_store.get_bot(lan).get('enabled')
    and lan in stopped,
    (answer, stopped),
)
answer = put_on_duty(page_one, hoa).json()
check(
    'the same bot again changes nothing', answer.get('ok') and answer.get('bot_tat') == '', answer
)
chatbot_store.set_enabled(hoa, True)
chatbot_store.update_bot(hoa, {'account_ids': [page_one, page_two]})
answer = put_on_duty(page_two, lan).json()
check(
    'a bot keeping other accounts reloads its poller instead of stopping',
    answer.get('ok')
    and hoa in restarted
    and chatbot_store.get_bot(hoa).get('enabled')
    and accounts_of(hoa) == [page_one],
    (answer, restarted),
)
answer = put_on_duty(page_two, '').json()
check(
    'an empty bot takes the account off every bot',
    answer.get('ok') and not chatbot_store.bots_using_account(page_two),
    answer,
)
check('unknown account: 404', put_on_duty('acc_nope', lan).status_code == 404)
check(
    'unknown bot: 404, nothing moved',
    put_on_duty(page_one, 'bot_nope').status_code == 404
    and chatbot_store.bots_using_account(page_one)[0]['id'] == hoa,
)

# --- 2. "No bot needed"
page_two_key = f'telegram:{page_two}'
answer = client.post('/channels/no-bot', data={'account_key': page_two_key, 'on': '1'}).json()
check("mark Page Hai 'No bot needed'", answer.get('ok') and answer.get('no_bot') is True, answer)


def accounts_by_key():
    return {row['account_key']: row for row in client.get('/channels/accounts').json()['accounts']}


listed = accounts_by_key()
check(
    'GET /channels/accounts says so, and only for that account',
    listed[page_two_key]['no_bot'] is True and listed[f'telegram:{page_one}']['no_bot'] is False,
    {key: row.get('no_bot') for key, row in listed.items()},
)
conversations.ghi_su_kien(
    {
        'channel': 'telegram',
        'account_id': page_two,
        'external_chat_id': '-77',
        'chat_type': 'group',
        'chat_title': 'Nhóm bạn bè',
        'sender_type': 'customer',
        'sender_id': 'u1',
        'sender_name': 'Tú',
        'text': 'Chiều đi cà phê không',
    }
)


def inbox_row(chat_id, limit=50):
    rows = client.get(f'/conversations?limit={limit}').json()['items']
    return next(row for row in rows if row['external_chat_id'] == chat_id)


friends = inbox_row('-77')
check(
    "its chats read 'logged only' with no_bot_wanted (not 'no bot yet')",
    friends['who'] == 'log' and friends['who_code'] == 'no_bot_wanted',
    friends,
)
check(
    'unknown account key: 404',
    client.post('/channels/no-bot', data={'account_key': 'telegram:nope'}).status_code == 404,
)
put_on_duty(page_two, lan)
listed = accounts_by_key()
check(
    'putting a bot on it clears the mark',
    listed[page_two_key]['no_bot'] is False,
    listed[page_two_key],
)
friends = inbox_row('-77')
check(
    'its chats follow the bot now on duty (the per-chat A.I. switch works right away)',
    friends['bot_id'] == lan,
    friends,
)
check(
    'switching the A.I. on in that chat works',
    client.post(f"/conversations/{friends['id']}/ai", data={'on': '1'}).json().get('ok'),
)
put_on_duty(page_two, '')
friends = inbox_row('-77')
check(
    'taking the bot off the account takes it off its chats',
    friends['bot_id'] == '' and friends['who_code'] in ('no_bot', 'waiting'),
    friends,
)
put_on_duty(page_two, lan)

# --- 3. stats
window_start = time.time()


def record(chat, sender, text, bot=''):
    conversations.ghi_su_kien(
        {
            'channel': 'telegram',
            'account_id': page_one,
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': sender,
            'sender_id': 'k' + chat,
            'sender_name': 'Khách',
            'text': text,
            'bot_id': bot,
        }
    )


record('501', 'customer', 'Còn hàng không?')
record('501', 'customer', 'Shop ơi?')
record('501', 'ai', 'Dạ còn ạ', bot=hoa)
record('502', 'customer', 'Giá sao?')
record('502', 'human', '120k ạ')
stats = conversations.insights(window_start, time.time() + 1)
check(
    'insights: A.I., owner and customer messages',
    (stats['ai'], stats['human'], stats['customer']) == (1, 1, 3),
    stats,
)
check(
    'insights: two waits answered (a run of customer messages is one wait)',
    stats['waits'] == 2 and stats['wait_avg'] is not None,
    stats,
)
check(
    'insights: per channel and per bot',
    stats['by_channel']['telegram']['ai'] == 1 and stats['by_bot'].get(hoa) == 1,
    stats,
)
nothing = conversations.insights(0, 1)
check(
    'insights: an empty period is all zeros, no average',
    nothing['ai'] == 0 and nothing['wait_avg'] is None,
)


def insights_page(query):
    return client.get('/conversations/insights?' + query).json()


page = insights_page('days=7')
check(
    'GET /conversations/insights: this period, the one before, needs-you now, bot names',
    page.get('ok')
    and page['days'] == 7
    and page['now']['ai'] >= 1
    and 'before' in page
    and isinstance(page['needs_you'], int)
    and page['bot_names'].get(hoa) == 'Hoa',
    page,
)
check(
    'GET /conversations/insights: an odd day count falls back to 7',
    insights_page('days=5')['days'] == 7,
)
check('GET /conversations/insights: today only', insights_page('days=1')['days'] == 1)
today = time.strftime('%Y-%m-%d')
page = insights_page(f'from={today}&to={today}')
check(
    "GET /conversations/insights: a picked range (today) counts today's messages",
    page['days'] == 1 and page['now']['ai'] >= 1,
    page,
)
page = insights_page('from=2001-01-01&to=2001-01-31')
check(
    "GET /conversations/insights: an old range is empty, its 'before' is the 31 days before it",
    page['days'] == 31 and page['now']['ai'] == 0,
    page,
)


# --- 4. more inbox filters: time range, who wrote last, pinned
def chats_matching(query):
    rows = client.get('/conversations?limit=100' + query).json()['items']
    return {row['external_chat_id'] for row in rows}


BOTH = {'501', '502'}
check("from/to today keeps today's chats", BOTH <= chats_matching(f'&from={today}&to={today}'))
check('an old range keeps nothing', chats_matching('&from=2001-01-01&to=2001-01-02') == set())
check(
    'ends given backwards are swapped, an unreadable end stays open',
    BOTH <= chats_matching(f'&from={today}&to=2001-01-01') and BOTH <= chats_matching('&from=xx'),
)
check(
    'last message by the A.I. / by you / by the customer',
    '501' in chats_matching('&last_by=ai')
    and '502' not in chats_matching('&last_by=ai')
    and '502' in chats_matching('&last_by=human')
    and '501' not in chats_matching('&last_by=customer'),
)
check('an odd last_by is ignored', BOTH <= chats_matching('&last_by=boss'))
client.post(f"/conversations/{inbox_row('501', 100)['id']}/pin", data={'pinned': '1'})
pinned = chats_matching('&pinned=1')
check('pinned only', pinned == {'501'}, pinned)
counts = client.get('/conversations?limit=5&pinned=1&who=').json()['who_counts']
check(
    'filters keep the picker and tab counts whole-inbox',
    counts['you_total'] >= counts['you'],
    counts,
)

# --- 5. paging through an account's chats (Channels tab, owner)
all_rows = client.get('/conversations?limit=200').json()['items']
first_page = client.get('/conversations?limit=1').json()
second_page = client.get('/conversations?limit=1&offset=1').json()
check(
    'page 0 says how many match in all, later pages repeat nothing',
    first_page['total'] == len(all_rows) >= 2
    and second_page.get('total') is None
    and first_page['items'][0]['id'] != second_page['items'][0]['id'],
    (first_page['total'], len(all_rows)),
)
check(
    'the total follows the filters',
    client.get('/conversations?limit=1&pinned=1').json()['total'] == 1,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
