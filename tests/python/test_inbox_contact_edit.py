"""A customer chat keeps its phone and its email separately, and the owner can edit each one.

    python tests/run.py inbox_contact_edit      (no network)

In the Info panel the phone and the email sit on their own lines, each with a pencil. This file
pins down:
  1. What customers write fills both. The phone lives in `contact` (the list and the "has phone"
     filter read that), the email in `email`, and a later email never evicts a phone the
     customer already gave.
  2. Owner edits (`set_contact`, POST /conversations/{id}/contact): any common phone spelling
     works, a foreign number is kept as digits, an email is lowercased, an empty value clears
     the field, and anything else is refused without touching the row. With the phone cleared,
     the email becomes the chat's contact.
  3. An older store gains the `email` column, filled from `contact` and from customer messages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-inbox-contact-')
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


def post_message(chat, text, sender='customer', ts=1000.0):
    saved = conversations.ghi_su_kien(
        {
            'channel': 'messenger',
            'account_id': 'p1',
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': sender,
            'sender_id': chat,
            'sender_name': 'Khách',
            'text': text,
            'external_message_id': f'{chat}-{ts}',
            'created_at': ts,
        }
    )
    assert saved['ok'], saved
    return saved['conversation_id']


def contact_pair(conversation_id):
    """(contact, email) as the chat row holds them now."""
    chat = conversations.chi_tiet(conversation_id)
    return chat['contact'], chat['email']


# 1. Filled from what the customer writes.
lan = post_message('a', 'mail em là Lan@Shop.vn', ts=1)
check(
    'with only an email, it is both the contact and the email',
    contact_pair(lan) == ('lan@shop.vn', 'lan@shop.vn'),
    contact_pair(lan),
)
post_message('a', 'số em 0912 345 678', ts=2)
check(
    'a phone arriving next becomes the contact, email kept',
    contact_pair(lan) == ('0912345678', 'lan@shop.vn'),
    contact_pair(lan),
)
post_message('a', 'đổi mail sang moi@shop.vn nhé', ts=3)
check(
    'a newer email leaves the phone in place',
    contact_pair(lan) == ('0912345678', 'moi@shop.vn'),
    contact_pair(lan),
)
post_message('a', 'Bot: email shop là bot@shop.vn', sender='ai', ts=4)
check(
    'an email written by the bot is ignored',
    contact_pair(lan) == ('0912345678', 'moi@shop.vn'),
    contact_pair(lan),
)
lan_row = conversations.chi_tiet(lan)
check(
    'phone_of and email_of read from the row',
    conversations.phone_of(lan_row) == '0912345678'
    and conversations.email_of(lan_row) == 'moi@shop.vn',
)
check(
    'a row saved before the email column existed still yields its email',
    conversations.email_of({'contact': 'x@y.vn', 'email': ''}) == 'x@y.vn'
    and conversations.phone_of({'contact': 'x@y.vn'}) == '',
)

# 2. Edited by the owner.
edited = post_message('b', 'hỏi giá', ts=5)


def edit(field, value):
    return conversations.set_contact(edited, field, value)


reply = edit('phone', '+84 987 654 321')
check(
    'a phone written any usual way is accepted',
    reply.get('ok') and contact_pair(edited) == ('0987654321', ''),
    (reply, contact_pair(edited)),
)
reply = edit('email', ' Khach@Gmail.COM ')
check(
    'an email is stored lowercased while the phone stays the contact',
    reply.get('ok') and contact_pair(edited) == ('0987654321', 'khach@gmail.com'),
    contact_pair(edited),
)
reply = edit('phone', 'abc 123')
check(
    'a value that is no phone is refused and the row stays as it was',
    not reply.get('ok')
    and reply.get('code') == 'invalid'
    and contact_pair(edited) == ('0987654321', 'khach@gmail.com'),
    (reply, contact_pair(edited)),
)
reply = edit('email', 'khach@')
check(
    'a value that is no email is refused',
    not reply.get('ok') and reply.get('code') == 'invalid',
    reply,
)
reply = edit('phone', '+44 20 7946 0958')
check(
    'a number from abroad is kept as plain digits',
    reply.get('ok') and contact_pair(edited)[0] == '+442079460958',
    contact_pair(edited),
)
reply = edit('phone', '')
check(
    'once the phone is cleared the email takes over as contact',
    reply.get('ok') and contact_pair(edited) == ('khach@gmail.com', 'khach@gmail.com'),
    contact_pair(edited),
)
check(
    "the 'has phone' filter agrees",
    not conversations.is_phone_contact(contact_pair(edited)[0]),
)
reply = edit('email', '')
check(
    'clearing the email too leaves no contact at all',
    reply.get('ok') and contact_pair(edited) == ('', ''),
    contact_pair(edited),
)
check('a field name it does not know is refused', edit('address', 'x').get('code') == 'bad_field')
check(
    'a chat that does not exist reports not_found',
    conversations.set_contact(99999, 'phone', '0912345678').get('code') == 'not_found',
)

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def post_contact(conversation_id, field, value):
    return client.post(
        f'/conversations/{conversation_id}/contact', data={'field': field, 'value': value}
    )


response = post_contact(edited, 'phone', '0912.000.111')
body = response.json()
check(
    'the route stores the value and sends the chat back',
    response.status_code == 200
    and body.get('phone') == '0912000111'
    and (body.get('conversation') or {}).get('contact') == '0912000111',
    body,
)
response = post_contact(edited, 'email', 'khong-phai-email')
check(
    'the route turns down a bad value and says why',
    response.status_code == 400 and response.json().get('error'),
    response.text,
)
check(
    'the route answers 404 for a chat that does not exist',
    post_contact(99999, 'phone', '0912000111').status_code == 404,
)

# 3. Upgrading an older store.
old_store = Path(STATE_DIR) / 'old-store.db'
legacy = sqlite3.connect(str(old_store))
legacy.executescript(conversations._SCHEMA.split('CREATE TABLE IF NOT EXISTS inbox_tags')[0])
legacy_columns = {info[1] for info in legacy.execute('PRAGMA table_info(conversations)')}
if 'email' in legacy_columns:
    print('FAIL base schema already carries `email`, so the upgrade is never exercised')
    failures.append('schema')
legacy.execute(
    'INSERT INTO channel_accounts(id, channel, external_account_id, created_at, updated_at)'
    " VALUES('zalo_personal:z','zalo_personal','z',1,1)"
)
legacy.executemany(
    'INSERT INTO conversations(channel_account_id, external_chat_id, title, created_at, updated_at)'
    " VALUES('zalo_personal:z',?,?,1,1)",
    [('c1', 'Mail only'), ('c2', 'Phone and mail')],
)
legacy.executemany(
    "INSERT INTO messages(conversation_id, sender_type, text, created_at) VALUES(?,'customer',?,?)",
    [(1, 'a@b.vn', 1), (2, 'mail C@D.vn', 1), (2, 'sdt 0912000333', 2)],
)
legacy.commit()
legacy.close()

live_store = conversations.DB_PATH
conversations.close()
conversations.DB_PATH = old_store
try:
    upgraded = conversations._conn()
    by_title = {
        row['title']: (row['contact'], row['email'])
        for row in upgraded.execute('SELECT title, contact, email FROM conversations')
    }
    check(
        'the older store gains an email column seeded from the contact',
        by_title.get('Mail only') == ('a@b.vn', 'a@b.vn'),
        by_title,
    )
    check(
        'and seeded from messages when the contact is a phone',
        by_title.get('Phone and mail') == ('0912000333', 'c@d.vn'),
        by_title,
    )
finally:
    conversations.close()
    conversations.DB_PATH = live_store

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_inbox_contact_edit: all pass')
