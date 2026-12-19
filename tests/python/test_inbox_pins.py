"""Messages pinned inside one customer conversation.

    python tests/run.py inbox_pins      (no network)

The pin bar above the messages relies on the store and the routes for the following:
  1. Pinning sends a message to the top, a second pin goes above it, "top" lifts a pin to the
     front, and unpin removes it.
  2. A pin shows the live message (sender, type, text, media keys) and also keeps a snapshot,
     so after the message leaves the store the pin still reads correctly and reports `gone`.
  3. Refusals: a message from a different chat, an unknown message or chat, going past
     MAX_PINS.
  4. A pin is not activity: `updated_at`, `last_message_at` and the list order do not move.
  5. List rows and the poll only carry `pin_ids`, never the snapshots.
  6. Trimming a group chat spares pinned messages.
  7. Routes: GET/POST /conversations/<id>/pins, plus `pins` included with /messages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-inbox-pins-')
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

MAX_PINS = conversations.MAX_PINS


def add_message(chat, text, sender='customer', ts=None, chat_type='private', **extra):
    from_customer = sender == 'customer'
    event = {
        'channel': 'zalo_personal',
        'account_id': 'zp1',
        'account_name': 'Nick',
        'external_chat_id': chat,
        'chat_type': chat_type,
        'sender_type': sender,
        'sender_id': 'u' + chat if from_customer else '',
        'sender_name': 'Khách ' + chat if from_customer else 'Shop Owner',
        'text': text,
    }
    if ts:
        event['created_at'] = ts
    event.update(extra)
    saved = conversations.ghi_su_kien(event)
    assert saved['ok'], saved
    return saved['conversation_id'], saved['message_id']


def pin(conversation_id, message_id, action='pin'):
    return conversations.set_message_pin(conversation_id, message_id, action)


def message_ids(pins):
    return [entry['message_id'] for entry in pins]


def pins_by_message(conversation_id):
    return {entry['message_id']: entry for entry in conversations.pins_of(conversation_id)}


def delete_message_row(message_id):
    with conversations._lock:
        db = conversations._conn()
        db.execute('DELETE FROM messages WHERE id=?', (message_id,))
        db.commit()


chat_a, text_msg = add_message('a', 'Mang cho bà 1 bộ quần áo màu đỏ ở giường', ts=1000)
_, owner_msg = add_message('a', 'teqja4-gohqow-Hogrug', sender='human', ts=1001)
_, photo_msg = add_message(
    'a', '', ts=1002, message_type='image', metadata={'image_url': 'https://f1.zdn.vn/x.jpg'}
)
chat_b, chat_b_msg = add_message('b', 'chat khác', ts=1003)
chat_a_before = conversations.chi_tiet(chat_a)

# 1. Order of the pins.
pins, error = pin(chat_a, text_msg)
check('one message can be pinned', error == '' and message_ids(pins) == [text_msg], (error, pins))
pin(chat_a, owner_msg)
pins, _ = pin(chat_a, photo_msg)
check(
    'the latest pin sits on top',
    message_ids(pins) == [photo_msg, owner_msg, text_msg],
    message_ids(pins),
)
pins, error = pin(chat_a, text_msg, 'top')
check(
    "'top' lifts one pin and leaves the others in order",
    error == '' and message_ids(pins) == [text_msg, photo_msg, owner_msg],
    message_ids(pins),
)
pins, _ = pin(chat_a, owner_msg)
check(
    'pinning an already pinned message lifts it without a copy',
    message_ids(pins) == [owner_msg, text_msg, photo_msg],
    message_ids(pins),
)
pins, error = pin(chat_a, photo_msg, 'unpin')
check(
    'unpin removes the pin',
    error == '' and message_ids(pins) == [owner_msg, text_msg],
    message_ids(pins),
)
pins, error = pin(chat_a, photo_msg, 'unpin')
check(
    'unpinning something not pinned does no harm',
    error == '' and message_ids(pins) == [owner_msg, text_msg],
)
pins, error = pin(chat_a, photo_msg, 'top')
check("'top' on something not pinned gives not_found", error == 'not_found')
check(
    'pins_of returns the same list',
    message_ids(conversations.pins_of(chat_a)) == [owner_msg, text_msg],
)

# 2. What each pin shows.
pin(chat_a, photo_msg)
shown = pins_by_message(chat_a)
text_pin = shown[text_msg]
check(
    'a text pin shows sender, type and text',
    text_pin['sender_type'] == 'customer'
    and text_pin['sender_name'] == 'Khách a'
    and text_pin['text'].startswith('Mang cho bà')
    and text_pin['message_type'] == 'text'
    and not text_pin['gone'],
    text_pin,
)
check(
    "a pin of the owner's message shows the owner's name",
    shown[owner_msg]['sender_type'] == 'human' and shown[owner_msg]['sender_name'] == 'Shop Owner',
    shown[owner_msg],
)
check(
    "a photo pin keeps the image link (the bar labels it 'Photo')",
    shown[photo_msg]['message_type'] == 'image'
    and shown[photo_msg]['metadata'].get('image_url') == 'https://f1.zdn.vn/x.jpg',
    shown[photo_msg],
)
check(
    'every pin records when it was pinned', all(entry['pinned_at'] > 0 for entry in shown.values())
)
delete_message_row(text_msg)
shown = pins_by_message(chat_a)
check(
    'once the message is deleted the pin falls back on its snapshot and is marked gone',
    shown[text_msg]['gone']
    and shown[text_msg]['text'].startswith('Mang cho bà')
    and shown[text_msg]['sender_name'] == 'Khách a',
    shown.get(text_msg),
)
check(
    'a pin of a deleted message can still be removed',
    message_ids(pin(chat_a, text_msg, 'unpin')[0]) == [photo_msg, owner_msg],
)

# 3. Refusals.
check(
    "another chat's message cannot be pinned in this one",
    pin(chat_a, chat_b_msg)[1] == 'not_found',
)
check('an unknown message gives not_found', pin(chat_a, 999999)[1] == 'not_found')
check('an unknown chat gives not_found', pin(999999, text_msg)[1] == 'not_found')
chat_c, _ = add_message('c', 'đầu', ts=2000)
chat_c_msgs = [add_message('c', f'tin {i}', ts=2001 + i)[1] for i in range(MAX_PINS + 1)]
for message_id in chat_c_msgs[:MAX_PINS]:
    pin(chat_c, message_id)
pins, error = pin(chat_c, chat_c_msgs[-1])
check(
    f'a pin past {MAX_PINS} is refused as too_many and changes nothing',
    error == 'too_many' and len(conversations.pins_of(chat_c)) == MAX_PINS,
    error,
)
pins, error = pin(chat_c, chat_c_msgs[0])
check(
    'at the cap, pinning an existing pin again still lifts it',
    error == '' and message_ids(pins)[0] == chat_c_msgs[0],
    error,
)

# 4. Not counted as activity.
chat_a_after = conversations.chi_tiet(chat_a)
check(
    'pins leave updated_at and the last message time untouched',
    chat_a_after['updated_at'] == chat_a_before['updated_at']
    and chat_a_after['last_message_at'] == chat_a_before['last_message_at'],
    (chat_a_before['updated_at'], chat_a_after['updated_at']),
)

# 5. Only ids travel with the chat.
detail = conversations.chi_tiet(chat_a)
check(
    'the conversation holds pin_ids, never the snapshots',
    detail.get('pin_ids') == [photo_msg, owner_msg] and 'pins' not in detail['metadata'],
    (detail.get('pin_ids'), detail['metadata']),
)
list_row = next(row for row in conversations.danh_sach(limit=50) if row['id'] == chat_a)
check('the list row holds no snapshots either', 'pins' not in (list_row.get('metadata') or {}))
pin(chat_a, photo_msg, 'unpin')
pin(chat_a, owner_msg, 'unpin')
check('with every pin removed the key disappears', 'pin_ids' not in conversations.chi_tiet(chat_a))

# 6. Group trimming spares pinned messages.
group, group_pinned = add_message('g', 'tin nhóm cần ghim', chat_type='group', ts=3000)
group_msgs = [group_pinned]
for i in range(6):
    group_msgs.append(add_message('g', f'nhóm {i}', chat_type='group', ts=3001 + i)[1])
pin(group, group_pinned)
with conversations._lock:
    db = conversations._conn()
    db.execute('BEGIN IMMEDIATE')
    trimmed = conversations._cat_nhom_mot_cuoc(db, group, giu=3)
    db.execute('COMMIT')
remaining = {row['id'] for row in conversations.tin_nhan(group, limit=50)}
check(
    'the trim keeps the newest messages plus the pinned one',
    group_pinned in remaining and set(group_msgs[-3:]) <= remaining and len(remaining) == 4,
    (trimmed, remaining),
)
check('that pin is not marked gone', not conversations.pins_of(group)[0]['gone'])

# 7. Routes.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def post_pin(conversation_id, message_id, action):
    return client.post(
        f'/conversations/{conversation_id}/pins',
        data={'message_id': str(message_id), 'action': action},
    )


response = post_pin(chat_a, owner_msg, 'pin')
check(
    'POST /pins can pin',
    response.status_code == 200 and message_ids(response.json()['pins']) == [owner_msg],
    response.text,
)
response = client.get(f'/conversations/{chat_a}/pins')
check(
    'GET /pins lists them with the cap',
    response.status_code == 200
    and message_ids(response.json()['pins']) == [owner_msg]
    and response.json()['max'] == MAX_PINS,
    response.text,
)
page = client.get(f'/conversations/{chat_a}/messages?limit=40').json()
check(
    'the first message page includes the pins',
    message_ids(page['pins']) == [owner_msg],
    page.get('pins'),
)
page = client.get(f'/conversations/{chat_a}/messages?after={photo_msg}&limit=40').json()
check(
    'the 5-second poll includes them too, so a pin from another tab appears',
    message_ids(page['pins']) == [owner_msg],
    page.get('pins'),
)
check(
    'a chat without pins returns an empty list',
    client.get(f'/conversations/{chat_b}/messages').json()['pins'] == [],
)
response = post_pin(chat_a, owner_msg, 'drop')
check('an unknown action is a 400', response.status_code == 400, response.status_code)
response = post_pin(chat_a, '999999', 'pin')
check('an unknown message is a 404', response.status_code == 404, response.status_code)
check(
    'GET /pins on an unknown chat is a 404',
    client.get('/conversations/999999/pins').status_code == 404,
)
response = post_pin(chat_c, chat_c_msgs[-1], 'pin')
check(
    'past the cap the route answers 409 too_many',
    response.status_code == 409 and response.json()['error'] == 'too_many',
    response.text,
)
response = post_pin(chat_a, owner_msg, 'unpin')
check(
    'POST /pins can unpin',
    response.status_code == 200 and response.json()['pins'] == [],
    response.text,
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_inbox_pins: all pass')
