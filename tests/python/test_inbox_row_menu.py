"""Server side of the "..." menu on each bot inbox row (the Zalo-style row menu).

    python tests/run.py inbox_row_menu      (no network)

The menu depends on the store and routes doing this:
  1. Mark unread restores an unread count (at least 1, a real count is left as is), and opening
     the chat (read) clears it.
  2. Hide removes a chat from the inbox list, the "hidden" filter shows exactly the hidden
     chats, search still finds them, and unhide puts them back.
  3. Counts: every facet (so also "All bots (N)") and the unread tab badge skip hidden chats,
     while `status.hidden` counts them once.
  4. A NEW customer message unhides the chat so a customer is never missed; bot or owner
     messages, or history imported later, do not.
  5. A store that predates the column is upgraded where it lies.
  6. The /unread and /hide routes, and how the list route treats hidden chats.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-inbox-menu-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL inbox store sits outside the temp folder: {conversations.DB_PATH}. STOP.')
    sys.exit(1)


def add_message(chat, text, sender='customer', ts=None, count_unread=True):
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'account_name': 'Nick',
        'external_chat_id': chat,
        'chat_type': 'private',
        'sender_type': sender,
        'sender_id': 'u' + chat if sender == 'customer' else '',
        'sender_name': 'Khách ' + chat,
        'text': text,
    }
    if ts:
        event['created_at'] = ts
    saved = conversations.ghi_su_kien(event, dem_chua_doc=count_unread)
    assert saved['ok'], saved
    return saved['conversation_id']


def detail(conversation_id):
    return conversations.chi_tiet(conversation_id)


def listed(**filters):
    return {row['id'] for row in conversations.danh_sach(limit=100, **filters)}


def item_ids(payload):
    return [item['id'] for item in payload['items']]


read_chat = add_message('a', 'chào shop', ts=1000)
busy_chat = add_message('b', 'hỏi giá', ts=1001)
add_message('b', 'thêm câu nữa', ts=1002)
quiet_chat = add_message('c', 'ok', ts=1003)
conversations.danh_dau_da_doc(read_chat)
conversations.danh_dau_da_doc(quiet_chat)

# 1. Marking unread, then read.
check(
    'a new store has the hidden column and shows every chat',
    detail(read_chat)['hidden'] == 0 and detail(busy_chat)['hidden'] == 0,
)
check(
    'marking a read chat unread gives it a count of 1',
    conversations.mark_unread(read_chat) and detail(read_chat)['unread_count'] == 1,
)
check(
    'marking unread leaves an existing real count alone',
    conversations.mark_unread(busy_chat) and detail(busy_chat)['unread_count'] == 2,
)
check('both show under the unread filter', listed(status='unread') == {read_chat, busy_chat})
updated_before = detail(read_chat)['updated_at']
conversations.mark_unread(read_chat)
check(
    'mark unread does not count as new activity (updated_at unchanged)',
    detail(read_chat)['updated_at'] == updated_before,
)
check(
    'opening the chat (read) clears the count',
    conversations.danh_dau_da_doc(read_chat) and detail(read_chat)['unread_count'] == 0,
)
check('marking an unknown chat unread returns False', not conversations.mark_unread(99999))

# 2. Hiding and unhiding.
check(
    'hide sets the flag',
    conversations.set_hidden(busy_chat, True) and detail(busy_chat)['hidden'] == 1,
)
check('the inbox list skips it', listed(hidden='exclude') == {read_chat, quiet_chat})
check('the hidden filter shows it alone', listed(hidden='only') == {busy_chat})
check(
    'callers that pass no flag still see every chat',
    listed() == {read_chat, busy_chat, quiet_chat},
)
account_chats = conversations.cuoc_chat_cua_tai_khoan('zalo_personal', 'zp1')
check(
    'the chat picker on the bot form still lists it',
    busy_chat in {row['id'] for row in account_chats},
)
check(
    'hidden and status filters combine: a hidden unread chat in the hidden view',
    listed(hidden='only', status='unread') == {busy_chat},
)
check('hiding an unknown chat returns False', not conversations.set_hidden(99999, True))

# 3. Counts.
facets = conversations.dem_bo_loc()
check(
    "the facets skip hidden chats so 'All bots' matches the list",
    facets['tong'] == 2,
    facets,
)
check(
    'the unread facet skips the hidden unread chat',
    facets['status']['unread'] == 0,
    facets['status'],
)
check(
    'hidden chats are counted once for their own filter option',
    facets['status']['hidden'] == 1,
    facets['status'],
)
check(
    'the per-bot and per-type counts skip it as well',
    sum(bot['tong'] for bot in facets['bots'].values()) == 2 and facets['type']['private'] == 2,
    facets,
)
stats = conversations.thong_ke()
check('the unread tab badge skips the hidden chat', stats['chua_doc'] == 0, stats)
check(
    'the channel filter counts skip it',
    stats['theo_kenh'].get('zalo_personal') == 2,
    stats['theo_kenh'],
)
check("a bot card's total still counts every conversation", stats['tong'] == 3, stats)

# 4. Only a new customer message brings it back.
add_message('b', 'bot đây', sender='ai', ts=1004)
check('a bot message keeps it hidden', detail(busy_chat)['hidden'] == 1)
add_message('b', 'dạ shop gửi', sender='human', ts=1005)
check('an owner message keeps it hidden', detail(busy_chat)['hidden'] == 1)
add_message('b', 'tin cũ nhập lại', ts=900, count_unread=False)
check('history imported later keeps it hidden', detail(busy_chat)['hidden'] == 1)
add_message('b', 'shop ơi còn hàng không', ts=1006)
check(
    'a NEW customer message unhides it',
    detail(busy_chat)['hidden'] == 0 and busy_chat in listed(hidden='exclude'),
)
check('and makes it unread again', detail(busy_chat)['unread_count'] >= 1)
conversations.set_hidden(quiet_chat, True)
conversations.set_hidden(quiet_chat, False)
check(
    'unhide puts the chat back',
    detail(quiet_chat)['hidden'] == 0 and listed(hidden='only') == set(),
)

# 5. Upgrading an older store where it lies.
old_store = Path(STATE_DIR) / 'old-store.db'
legacy = sqlite3.connect(str(old_store))
legacy.executescript(conversations._SCHEMA.split('CREATE TABLE IF NOT EXISTS inbox_tags')[0])
legacy.execute(
    'INSERT INTO channel_accounts(id, channel, external_account_id, created_at, updated_at)'
    " VALUES('zalo_personal:z','zalo_personal','z',1,1)"
)
legacy.execute(
    'INSERT INTO conversations(channel_account_id, external_chat_id, title, created_at, updated_at)'
    " VALUES('zalo_personal:z','c1','Old',1,1)"
)
legacy.commit()
legacy.close()
live_store = conversations.DB_PATH
conversations.DB_PATH = old_store
try:
    upgraded = conversations._conn()
    columns = {info[1] for info in upgraded.execute('PRAGMA table_info(conversations)')}
    first_hidden = upgraded.execute('SELECT hidden FROM conversations').fetchone()[0]
    check(
        'the older store gains the hidden column and its chats stay visible',
        'hidden' in columns and first_hidden == 0,
        columns,
    )
    conversations.close()
    reopened = conversations._conn()
    check(
        'opening the upgraded store again changes nothing',
        reopened.execute('SELECT COUNT(*) FROM conversations').fetchone()[0] == 1,
    )
finally:
    conversations.close()
    conversations.DB_PATH = live_store

# 6. Routes.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def set_hidden_via_route(conversation_id, hidden):
    return client.post(f'/conversations/{conversation_id}/hide', data={'hidden': hidden})


response = client.post(f'/conversations/{read_chat}/unread')
check(
    'POST /unread marks it unread',
    response.status_code == 200 and response.json()['conversation']['unread_count'] == 1,
    response.text,
)
check(
    'POST /unread on an unknown chat is a 404',
    client.post('/conversations/99999/unread').status_code == 404,
)
check(
    'POST /read clears the count',
    client.post(f'/conversations/{read_chat}/read').status_code == 200
    and detail(read_chat)['unread_count'] == 0,
)
response = set_hidden_via_route(read_chat, '1')
check(
    'POST /hide hides the chat',
    response.status_code == 200 and response.json()['conversation']['hidden'] == 1,
    response.text,
)
inbox = client.get('/conversations').json()
check(
    'by default the list route skips hidden chats',
    read_chat not in item_ids(inbox)
    and inbox['facets']['status']['hidden'] == 1
    and inbox['facets']['tong'] == 2,
    inbox['facets'],
)
hidden_view = client.get('/conversations?status=hidden').json()
check(
    'status=hidden lists exactly the hidden chats, each flagged',
    item_ids(hidden_view) == [read_chat] and hidden_view['items'][0]['hidden'] == 1,
    hidden_view['items'],
)
search = client.get('/conversations?q=' + 'Khách a').json()
check('search still finds a hidden chat', read_chat in item_ids(search), item_ids(search))
check(
    'other filters still skip it',
    read_chat not in item_ids(client.get('/conversations?status=need_reply').json()),
)
response = set_hidden_via_route(read_chat, '0')
check(
    'POST /hide with hidden=0 unhides the chat',
    response.status_code == 200
    and response.json()['conversation']['hidden'] == 0
    and read_chat in item_ids(client.get('/conversations').json()),
    response.text,
)
check(
    'POST /hide on an unknown chat is a 404',
    set_hidden_via_route(99999, '1').status_code == 404,
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_inbox_row_menu: all pass')
