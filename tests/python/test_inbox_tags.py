"""Tags in the bot inbox, plus the filters that came with them.

    python tests/run.py inbox_tags      (no network)

The inbox wanted coloured customer tags like Pancake's chips, a filter for chats where the
customer left a phone number or an email, and (seen in Pancake screenshots) a "waiting
longest" order for chats that need a reply. This file pins the server half:
  1. `find_contact` recognises Vietnamese mobile numbers in any common spelling, plus emails,
     and nothing else.
  2. Storing a CUSTOMER message saves the contact on its conversation; bot and owner messages
     never do.
  3. An older store (no `contact` column, no tag tables) is upgraded where it lies and scanned
     once, keeping its data.
  4. Tags: create (name plus a palette colour), refuse duplicate names regardless of case,
     rename, recolour, delete (removed from every conversation), add to and remove from a chat.
  5. `danh_sach` filters by tag and by has-contact, sorts by "waiting longest", and gives each
     row its tags; `dem_bo_loc` counts has-contact.
  6. The routes, including GET /conversations/tags not being captured by /conversations/{conv_id}.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-inbox-tags-')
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

# 1. Spotting a phone number or email inside a message.
CONTACT_SAMPLES = {
    '0912345678': '0912345678',
    'số em 0912 345 678 nha': '0912345678',
    '0912.345.678': '0912345678',
    'gọi 0912-345-678.': '0912345678',
    '+84 912345678': '0912345678',
    '84912345678': '0912345678',
    '(+84) 912 345 678': '0912345678',
    'mail em: Lan.Nguyen@Gmail.com nhé': 'lan.nguyen@gmail.com',
    '0987654321 hoặc a@b.vn': '0987654321',
    'đơn 109123456789 giao chưa': '',  # digits run on into more digits: an order number
    'id 1792912875': '',  # a timestamp
    '0912345': '',  # not long enough
    '0212345678': '',  # a landline prefix rather than a mobile
    'giá 350k ship 30k': '',
    '': '',
    None: '',
}
for sample, expected in CONTACT_SAMPLES.items():
    found = conversations.find_contact(sample)
    check(f'find_contact({sample!r}) gives {expected!r}', found == expected, found)


def add_message(chat, text, sender='customer', kind='private', title='', acc='zp1', ts=None):
    event = {
        'channel': 'zalo_personal',
        'account_id': acc,
        'account_name': 'Nick',
        'external_chat_id': chat,
        'chat_type': kind,
        'chat_title': title,
        'sender_type': sender,
        'sender_id': 'u' + chat if sender == 'customer' else '',
        'sender_name': 'Khách ' + chat,
        'text': text,
    }
    if ts:
        event['created_at'] = ts
    saved = conversations.ghi_su_kien(event)
    assert saved['ok'], saved
    return saved['conversation_id']


def contact(conversation_id):
    return conversations.chi_tiet(conversation_id)['contact']


def tag_names(conversation_id):
    return [tag['name'] for tag in conversations.chi_tiet(conversation_id)['tags']]


def listed_ids(**filters):
    return {row['id'] for row in conversations.danh_sach(**filters)}


def ordered_ids(**filters):
    return [row['id'] for row in conversations.danh_sach(**filters)]


# 2. Storing messages saves the contact.
lan = add_message('a', 'chào shop', ts=1000)
check('there is no contact at first', contact(lan) == '')
add_message('a', 'Bot: số shop 0911111111 nhé', sender='ai', ts=1001)
check('a number written by the BOT is ignored', contact(lan) == '')
add_message('a', 'số em 0912 345 678', ts=1002)
check("a number in the customer's own message is saved", contact(lan) == '0912345678')
add_message('a', 'ok cảm ơn', ts=1003)
check('a later message without a number keeps the saved one', contact(lan) == '0912345678')
emailer = add_message('b', 'email em là b@shop.vn', ts=1004)
asker = add_message('c', 'hỏi giá', ts=1005)
group = add_message('g', 'ai gọi 0987654321 với', kind='group', title='Nhóm sỉ', ts=1006)
check('a group counts once a member leaves a number', contact(group) == '0987654321')
answered = add_message('d', 'xong rồi', ts=1007)
add_message('d', 'dạ shop đã gửi', sender='human', ts=1008)  # the shop replied, so not waiting

# 3. Upgrading an older store where it lies.
old_store = Path(STATE_DIR) / 'old-store.db'
legacy = sqlite3.connect(str(old_store))
legacy.executescript(conversations._SCHEMA.split('CREATE TABLE IF NOT EXISTS inbox_tags')[0])
legacy.execute(
    'INSERT INTO channel_accounts(id, channel, external_account_id, created_at, updated_at)'
    " VALUES('zalo_personal:z','zalo_personal','z',1,1)"
)
legacy.executemany(
    'INSERT INTO conversations(channel_account_id, external_chat_id, title, created_at, updated_at)'
    " VALUES('zalo_personal:z',?,?,1,1)",
    [('c1', 'Old'), ('c2', 'Old 2')],
)
legacy.executemany(
    'INSERT INTO messages(conversation_id, sender_type, text, created_at) VALUES(?,?,?,1)',
    [(1, 'customer', 'sdt +84 912 000 111'), (2, 'ai', 'gọi 0912000222')],
)
legacy.commit()
legacy.close()
live_store = conversations.DB_PATH
conversations.DB_PATH = old_store
try:
    upgraded = conversations._conn()
    columns = {info[1] for info in upgraded.execute('PRAGMA table_info(conversations)')}
    tables = {
        row[0] for row in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    contact_by_title = {
        row['title']: row['contact']
        for row in upgraded.execute('SELECT title, contact FROM conversations')
    }
    check(
        'the older store gains the contact column and both tag tables',
        'contact' in columns and {'inbox_tags', 'conversation_tags'} <= tables,
        (columns, tables),
    )
    check(
        'old customer messages are scanned a single time',
        contact_by_title.get('Old') == '0912000111',
        contact_by_title,
    )
    check(
        "an old BOT message never becomes the customer's contact",
        contact_by_title.get('Old 2') == '',
        contact_by_title,
    )
    conversations.close()
    reopened = conversations._conn()  # a second open has nothing left to add
    check(
        'opening the upgraded store again changes nothing',
        reopened.execute('SELECT COUNT(*) FROM conversations').fetchone()[0] == 2,
    )
finally:
    conversations.close()
    conversations.DB_PATH = live_store

# 4. Tags.
shipped, error = conversations.create_tag('  Đã   gửi hàng ', 'orange')
check(
    'a tag is created with its spacing cleaned up',
    shipped and shipped['name'] == 'Đã gửi hàng' and shipped['color'] == 'orange' and not error,
    (shipped, error),
)
caring, _ = conversations.create_tag('Chăm', 'nonsense')
check('an unknown colour turns into grey', caring and caring['color'] == 'gray', caring)
check(
    'a name already taken is refused whatever its case, Vietnamese included',
    conversations.create_tag('ĐÃ GỬI HÀNG')[1] == 'duplicate',
)
check('a blank name is refused', conversations.create_tag('   ')[1] == 'empty')
check(
    'over-long names are cut to the limit',
    len(conversations.create_tag('x' * 99)[0]['name']) == conversations.MAX_TAG_NAME,
)
check(
    'tags are listed in the order they were made, with counts',
    [tag['name'] for tag in conversations.list_tags()][:2] == ['Đã gửi hàng', 'Chăm']
    and all(tag['count'] == 0 for tag in conversations.list_tags()),
)
check(
    "renaming to another tag's name is refused",
    conversations.update_tag(caring['id'], name='đã gửi hàng') == (False, 'duplicate'),
)
check(
    'renaming to its own name in different case is allowed',
    conversations.update_tag(caring['id'], name='CHĂM') == (True, ''),
)
recoloured = conversations.update_tag(caring['id'], color='green')
check(
    'a tag can be recoloured',
    recoloured == (True, '')
    and next(tag for tag in conversations.list_tags() if tag['id'] == caring['id'])['color']
    == 'green',
)
check(
    'updating an unknown tag reports missing',
    conversations.update_tag(9999, name='x') == (False, 'missing'),
)

attached = conversations.set_conversation_tag(lan, shipped['id'], True)
check(
    'a tag can be added to a conversation',
    [tag['id'] for tag in attached] == [shipped['id']],
    attached,
)
conversations.set_conversation_tag(lan, shipped['id'], True)
check('adding it a second time keeps a single copy', len(conversations.chi_tiet(lan)['tags']) == 1)
conversations.set_conversation_tag(lan, caring['id'], True)
conversations.set_conversation_tag(group, shipped['id'], True)
check("tags follow the owner's ordering", tag_names(lan) == ['Đã gửi hàng', 'CHĂM'])
check(
    'an unknown conversation or tag gives None',
    conversations.set_conversation_tag(99999, shipped['id']) is None
    and conversations.set_conversation_tag(lan, 99999) is None,
)
check(
    'the tag counts keep up',
    {tag['name']: tag['count'] for tag in conversations.list_tags()}.get('Đã gửi hàng') == 2,
)

# 5. Listing.
all_rows = conversations.danh_sach(limit=50)
row_by_id = {row['id']: row for row in all_rows}
check(
    'each row comes with its tags',
    row_by_id[lan]['tags']
    and row_by_id[asker]['tags'] == []
    and all('tags' in row for row in all_rows),
)
check('filtering by tag', listed_ids(tag=shipped['id']) == {lan, group})
check('filtering by has-contact', listed_ids(has_contact=True) == {lan, emailer, group})
check(
    'tag and has-contact filters work together',
    listed_ids(tag=shipped['id'], has_contact=True, chat_type='private') == {lan},
)
longest_wait = ordered_ids(sort='waiting')
check(
    'waiting longest puts unanswered chats first, oldest on top, answered ones after',
    longest_wait[:4] == [lan, emailer, asker, group]
    and longest_wait.index(answered) > longest_wait.index(group),
    longest_wait,
)
needs_reply = ordered_ids(status='need_reply', sort='waiting')
check(
    'need reply sorted by waiting longest has only private chats, oldest first',
    needs_reply == [lan, emailer, asker],
    needs_reply,
)
check('the default order is still newest first', ordered_ids()[0] == answered)
check(
    'the facets count has-contact across the whole inbox',
    conversations.dem_bo_loc()['has_contact'] == 3,
)

check(
    'deleting a tag strips it from every conversation',
    conversations.delete_tag(shipped['id'])
    and conversations.chi_tiet(lan)['tags']
    == [{'id': caring['id'], 'name': 'CHĂM', 'color': 'green'}]
    and conversations.danh_sach(tag=shipped['id']) == [],
)
check('deleting an unknown tag returns False', not conversations.delete_tag(shipped['id']))

# 6. Routes.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
response = client.get('/conversations/tags')
check(
    'GET /conversations/tags returns the tag list, not a conversation',
    response.status_code == 200
    and 'tags' in response.json()
    and response.json()['colors'][0] == 'gray',
    response.text,
)
response = client.post(
    '/conversations/tags', data={'name': 'Giao không thành công', 'color': 'red'}
)
new_tag_id = response.json().get('tag', {}).get('id')
check(
    'POST creates a tag',
    response.status_code == 200
    and new_tag_id
    and any(tag['id'] == new_tag_id for tag in response.json()['tags']),
    response.text,
)
response = client.post('/conversations/tags', data={'name': 'giao KHÔNG thành công'})
check(
    'POST with a duplicate name is a 409 with a code',
    response.status_code == 409 and response.json()['code'] == 'duplicate',
    response.text,
)
response = client.post('/conversations/tags', data={'name': ' '})
check(
    'POST with a blank name is a 400',
    response.status_code == 400 and response.json()['code'] == 'empty',
    response.text,
)
response = client.post(f'/conversations/tags/{new_tag_id}', data={'color': 'purple'})
updated = [tag for tag in response.json()['tags'] if tag['id'] == new_tag_id]
check(
    'POST /tags/{id} changes the colour and keeps the name',
    response.status_code == 200
    and updated[0]
    == {'id': new_tag_id, 'name': 'Giao không thành công', 'color': 'purple', 'count': 0},
    response.text,
)
check(
    'POST /tags/{id} on an unknown tag is a 404',
    client.post('/conversations/tags/9999', data={'name': 'x'}).status_code == 404,
)
response = client.post(
    f'/conversations/{emailer}/tags', data={'tag_id': str(new_tag_id), 'on': '1'}
)
check(
    'the API can add a tag to a chat',
    response.status_code == 200 and [tag['id'] for tag in response.json()['tags']] == [new_tag_id],
    response.text,
)
check(
    'adding a tag to an unknown chat is a 404',
    client.post('/conversations/99999/tags', data={'tag_id': str(new_tag_id)}).status_code == 404,
)
inbox = client.get(f'/conversations?tag={new_tag_id}').json()
check(
    'the API lists by tag and returns the tag list and the has-contact count',
    [item['id'] for item in inbox['items']] == [emailer]
    and inbox['items'][0]['tags'][0]['name'] == 'Giao không thành công'
    and any(tag['id'] == new_tag_id and tag['count'] == 1 for tag in inbox['tags'])
    and inbox['facets']['has_contact'] == 3,
    inbox.get('items'),
)
with_contact = client.get('/conversations?has_contact=1').json()['items']
check(
    'has_contact=1 works through the API',
    {item['id'] for item in with_contact} == {lan, emailer, group},
)
waiting = client.get('/conversations?status=need_reply&sort=waiting').json()['items']
check(
    'sort=waiting works through the API',
    [item['id'] for item in waiting] == [lan, emailer, asker],
)
check(
    'the detail route includes tags and contact',
    client.get(f'/conversations/{emailer}').json()['conversation']['contact'] == 'b@shop.vn'
    and client.get(f'/conversations/{emailer}').json()['conversation']['tags'][0]['id']
    == new_tag_id,
)
response = client.post(
    f'/conversations/{emailer}/tags', data={'tag_id': str(new_tag_id), 'on': '0'}
)
check(
    'the API can take a tag off again',
    response.status_code == 200 and response.json()['tags'] == [],
    response.text,
)
response = client.delete(f'/conversations/tags/{new_tag_id}')
check(
    'DELETE removes the tag',
    response.status_code == 200 and all(tag['id'] != new_tag_id for tag in response.json()['tags']),
    response.text,
)
check(
    'DELETE on an unknown tag is a 404',
    client.delete(f'/conversations/tags/{new_tag_id}').status_code == 404,
)

# The CRM pack keeps its own customer tags (customers.tags_json); inbox tags must not touch them.
customer_id = conversations.chi_tiet(lan)['customer_id']
check(
    'CRM customer tags stay independent of inbox tags',
    conversations.dat_tag_khach(customer_id, ['VIP']) == ['VIP']
    and conversations.chi_tiet(lan)['customer_tags'] == ['VIP']
    and conversations.chi_tiet(lan)['tags'][0]['name'] == 'CHĂM',
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_inbox_tags: all pass')
