"""The inbox + button, where the owner sends a customer an image or a file.

    python tests/run.py inbox_send_file      (no network: the channel sends are faked)

Ordered by how badly a regression would hurt:

  1. The file leaves through the conversation's own channel and chat, the typed words become
     its caption, and it is stored as an owner message the chat can display (served back by
     /conversations/<id>/media).
  2. A send that fails stores nothing, leaves no file behind, and shows the owner the error.
  3. Anything a channel cannot carry is refused before sending: a file on an Instagram
     comment, a document on a Facebook comment, a channel lacking the file capability, and an
     empty or oversized file.
  4. Sending takes the chat over from its bot, the same as typing a reply.
  5. Every channel that claims to send files really has a `send_file`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-inbox-file-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import conversations  # noqa: E402
import routes.conversations as conversation_routes  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
sends = []
channel_accepts = {'value': True}


async def fake_send_file(kenh, tk, chat_id, path, caption='', chat_type='private'):
    path = Path(path)
    sends.append(
        {
            'kenh': kenh,
            'id': tk.get('id'),
            'token': bool(tk.get('token')),
            'chat': chat_id,
            'name': path.name,
            'exists': path.is_file(),
            'caption': caption,
        }
    )
    if channel_accepts['value']:
        return True, ''
    return False, 'Meta refused'


real_send_file = channels.send_file
channels.send_file = fake_send_file

page_account, account_error = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{PAGE_ID} {PAGE_TOKEN} ' + 'c' * 32,
        'external_id': PAGE_ID,
        'label': 'Shop',
        'meta': {'bot_name': 'Shop'},
    }
)
check('there is a Messenger account to use', bool(page_account), account_error)


def open_chat(external_id, text='Cho em xem mẫu'):
    event = {
        'channel': 'messenger',
        'account_id': page_account,
        'account_name': 'Shop',
        'external_chat_id': external_id,
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': '777',
        'sender_name': 'Chị Lan',
        'text': text,
        'external_message_id': external_id + '-1',
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def owner_messages(conversation_id):
    messages = conversations.tin_nhan(conversation_id, limit=10)
    return [message for message in messages if message['sender_type'] == 'human']


client = TestClient(main.app)


def send(conversation_id, name, content, mime, text=None):
    form = {'text': text} if text is not None else None
    return client.post(
        f'/conversations/{conversation_id}/send-file',
        data=form,
        files={'file': (name, content, mime)},
    )


def send_png(conversation_id, content=PNG, name='a.png'):
    return send(conversation_id, name, content, 'image/png')


# 1. An image with a caption.
customer_chat = open_chat('777')
CAPTION = 'Mẫu này chị nhé'
response = send(customer_chat, 'ao thun/../mau 1.png', PNG, 'image/png', text=CAPTION)
check(
    'the image goes out', response.status_code == 200 and response.json().get('ok'), response.text
)
last_send = sends[-1] if sends else {}
check(
    "it uses the chat's channel, account and chat id, carries the caption, and the file exists",
    last_send.get('kenh') == 'messenger'
    and last_send.get('id') == page_account
    and last_send.get('token')
    and last_send.get('chat') == '777'
    and last_send.get('exists')
    and last_send.get('caption') == CAPTION,
    last_send,
)
check(
    'only the bare file name survives, never the folder part',
    last_send.get('name', '').endswith('_mau 1.png'),
    last_send,
)
mine = owner_messages(customer_chat)
kept = (mine[-1]['metadata'] if mine else {}).get('sent_file') or {}
check(
    'it is stored as an owner image with the caption as text',
    len(mine) == 1
    and mine[0]['message_type'] == 'image'
    and mine[0]['text'] == CAPTION
    and kept.get('name') == 'mau 1.png'
    and kept.get('size') == len(PNG),
    mine,
)
media = client.get(f'/conversations/{customer_chat}/media', params={'p': kept.get('p', '')})
check(
    'the chat can display it', media.status_code == 200 and media.content == PNG, media.status_code
)
other_chat = open_chat('888')
media = client.get(f'/conversations/{other_chat}/media', params={'p': kept.get('p', '')})
check('a different conversation cannot read it', media.status_code == 404, media.status_code)

response = send(customer_chat, 'bao-gia.pdf', b'%PDF-1.4 x', 'application/pdf')
newest = owner_messages(customer_chat)[-1]
check(
    'a document without caption is a file message titled with its name',
    response.status_code == 200
    and newest['message_type'] == 'file'
    and newest['text'] == '[bao-gia.pdf]'
    and sends[-1]['caption'] == '',
    (response.text, newest),
)

# 2. A send that fails.
channel_accepts['value'] = False
messages_before = len(conversations.tin_nhan(customer_chat, limit=50))
copies_before = set(conversation_routes._sent_dir(customer_chat).iterdir())
response = send_png(customer_chat, name='x.png')
check(
    'a failed send explains why',
    response.status_code == 400 and 'Meta refused' in response.json().get('error', ''),
    response.text,
)
check(
    'and stores nothing and keeps no file',
    len(conversations.tin_nhan(customer_chat, limit=50)) == messages_before
    and set(conversation_routes._sent_dir(customer_chat).iterdir()) == copies_before,
)
channel_accepts['value'] = True

# 3. Refused before anything is sent.
sends_before = len(sends)
on_instagram_comment = send_png(open_chat('igc:c1'))
on_facebook_comment = send(open_chat('cmt:555_1'), 'a.pdf', b'%PDF', 'application/pdf')
empty_file = send_png(customer_chat, content=b'')
size_cap = conversation_routes.MAX_SENT_FILE
conversation_routes.MAX_SENT_FILE = 10
oversized = send_png(customer_chat)
conversation_routes.MAX_SENT_FILE = size_cap
refusals = (on_instagram_comment, on_facebook_comment, empty_file, oversized)
check(
    'Instagram comment, document on a Facebook comment, empty file and oversized file are all refused',
    [refusal.json().get('code') for refusal in refusals]
    == ['comment_text_only', 'comment_text_only', 'empty', 'too_big']
    and len(sends) == sends_before,
    [refusal.text for refusal in refusals],
)
response = send(open_chat('cmt:555_2'), 'a.jpg', PNG, 'image/jpeg')
check(
    'an image on a Facebook comment is sent',
    response.status_code == 200 and sends[-1]['chat'] == 'cmt:555_2',
    response.text,
)
response = send_png(999999)
check('an unknown conversation gives 404', response.status_code == 404)

channels.send_file = real_send_file
sent, reason = asyncio.run(channels.send_file('threads', {'id': 'x'}, '1', '/tmp/a.png'))
check('a channel lacking the file capability says so', not sent and 'Threads' in reason, reason)
channels.send_file = fake_send_file

# 4. The chat is taken over from its bot.
bot_chat = conversations.ghi_su_kien(
    {
        'channel': 'messenger',
        'account_id': page_account,
        'bot_id': 'b1',
        'external_chat_id': '999',
        'sender_type': 'customer',
        'sender_id': '999',
        'text': 'hi',
        'external_message_id': '999-1',
    }
)['conversation_id']
response = send_png(bot_chat)
check(
    'sending a file takes the chat over',
    response.json().get('tiep_quan') is True
    and (conversations.chi_tiet(bot_chat) or {}).get('mode') == 'human',
    response.text,
)

# 5. Every channel that sends files can do so from the inbox.
without_send_file = [
    spec.id
    for spec in channels.danh_sach()
    if spec.nl('gui_file')
    and spec.nl('tra_loi_tu_naota')
    and not hasattr(channels.module(spec.id), 'send_file')
]
check(
    'each channel that sends files and replies from the inbox defines send_file',
    not without_send_file,
    without_send_file,
)

channels.send_file = real_send_file
if failures:
    print(f'\nFAIL - test_inbox_send_file: {len(failures)} failed')
    sys.exit(1)
print('\nOK - test_inbox_send_file: all pass')
