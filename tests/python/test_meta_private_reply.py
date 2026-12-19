"""Messaging a commenter privately through Meta, and disconnecting a Page.

    python tests/run.py meta_private_reply      (offline: every Graph call is faked)

Ordered by how much a break would hurt:

  1. The private message reaches Meta as a Private Reply (`recipient.comment_id`): never as a
     public comment, never to an invented Messenger id.
  2. It answers the newest customer comment that has not had one. Meta allows one per comment, so
     once every comment of the thread has one, the route answers `already_sent` without calling Meta.
  3. It is stored in the Messenger chat it opens, under the id Meta returns, so the customer's answer
     lands there. It is NOT added to the comment thread (the owner's rule: a private message opens
     the private chat and stays out of the comment conversation). The comment is marked instead, and
     its "Message privately" button finds that chat through GET /private-chat.
  3b. A comment thread carries the customer's name (as in Pancake), and Reply on one comment answers
     under that comment.
  4. Only a Facebook comment thread may send one; an ordinary chat is refused.
  5. Removing a Messenger account asks Meta to stop sending the Page's events, and the Page goes away
     even when Meta does not answer. Other channels never call Meta.
"""

import _paths  # noqa: E402,F401  (puts server/ on sys.path)

import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-meta-priv-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import conversations  # noqa: E402
import messenger_bot  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


PAGE_ID = '1234567890123'
APP_SECRET = 'c' * 32
PAGE_TOKEN = 'EAA' + 't' * 60
DELETE_FORM = {'go_khoi_bot': '1'}

graph_posts = []  # (path, payload) for every call that reached Graph
graph_state = {'mode': 'ok'}  # 'ok', 'used' (Meta refuses with 10900) or 'down'


async def graph_post_json(self, client, path, payload):
    graph_posts.append((path, payload))
    if graph_state['mode'] != 'used':
        return {'ok': True, 'recipient_id': 'PSID-77', 'message_id': 'm_priv_1'}
    return {'ok': False, 'code': 10900, 'error': messenger_bot._explain_error(10900)}


messenger_bot.MessengerBot._post_json = graph_post_json

account_id, create_error = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{PAGE_ID} {PAGE_TOKEN} {APP_SECRET}',
        'external_id': PAGE_ID,
        'label': 'Shop',
        'meta': {'bot_name': 'Shop'},
    }
)
check('a Messenger account to work with', bool(account_id), create_error)


def record_comment(comment_id, text, thread='cmt:555_100', sender=('777', 'Chị Lan')):
    """Store an incoming Facebook comment; returns what ghi_su_kien returned."""
    sender_id, sender_name = sender
    event = {
        'channel': 'messenger',
        'account_id': account_id,
        'account_name': 'Shop',
        'external_chat_id': thread,
        'chat_type': 'private',
        'chat_title': 'Bình luận: Áo',
        'sender_type': 'customer',
        'sender_id': sender_id,
        'sender_name': sender_name,
        'text': text,
        'external_message_id': comment_id,
    }
    return conversations.ghi_su_kien(event)


def comment_thread(comment_id, text, thread='cmt:555_100'):
    return record_comment(comment_id, text, thread)['conversation_id']


def owner_messages(conversation_id):
    return [m for m in conversations.tin_nhan(conversation_id) if m.get('sender_type') == 'human']


client = TestClient(main.app)


def private_reply(conversation_id, text):
    return client.post(f'/conversations/{conversation_id}/private-reply', data={'text': text})


def private_chat(conversation_id, comment_id):
    return client.get(
        f'/conversations/{conversation_id}/private-chat', params={'comment_id': comment_id}
    )


# 1 to 3: the private reply itself.
thread = comment_thread('555_100', 'Giá bao nhiêu shop?')
comment_thread('555_101', 'Còn size M không?')
reply = private_reply(thread, 'Chào chị, em gửi giá ạ')
body = reply.json()
check('sent', reply.status_code == 200 and body.get('ok'), body)
first_path, first_payload = graph_posts[0] if graph_posts else ('', {})
check(
    'one Graph call, a Private Reply to the newest comment',
    len(graph_posts) == 1
    and first_path == f'{PAGE_ID}/messages'
    and first_payload.get('recipient') == {'comment_id': '555_101'},
    graph_posts,
)
check(
    'the text goes as a Messenger message, not a comment',
    first_payload.get('message') == {'text': 'Chào chị, em gửi giá ạ'}
    and '/comments' not in first_path,
    graph_posts,
)
stray = owner_messages(thread)
check('not written into the comment thread', not stray, stray)
answered = next(
    m for m in conversations.tin_nhan(thread) if m.get('external_message_id') == '555_101'
)['metadata']
private_id = conversations.conversation_id_of('messenger', account_id, 'PSID-77')
check(
    'the comment it answered is marked, with the private chat it opened',
    answered.get('private_sent') is True and answered.get('private_dm') == private_id,
    answered,
)
check(
    'the Messenger chat it opens is in the inbox, keyed by the id Meta returned',
    private_id and body.get('dm_conversation_id') == private_id,
    (private_id, body.get('dm_conversation_id')),
)
private_title = (conversations.chi_tiet(private_id) or {}).get('title')
check('that chat is named after the commenter', private_title == 'Chị Lan', private_title)
check(
    'and holds the message',
    [m['text'] for m in conversations.tin_nhan(private_id)] == ['Chào chị, em gửi giá ạ'],
)

opened = private_chat(thread, '555_101')
found = opened.json()
check(
    'Message privately on that comment opens the private chat',
    opened.status_code == 200
    and found.get('dm_conversation_id') == private_id
    and not found.get('can_send'),
    found,
)
fresh = private_chat(thread, '555_100').json()
check(
    'a comment without one yet can still send its first private message',
    fresh.get('can_send') is True
    and (fresh.get('dm_conversation_id'), fresh.get('name')) == (0, 'Chị Lan'),
    fresh,
)

graph_posts.clear()
second = private_reply(thread, 'Thêm một tin')
check(
    'the next one answers the older comment that had none yet',
    second.status_code == 200
    and bool(graph_posts)
    and graph_posts[0][1]['recipient'] == {'comment_id': '555_100'},
    (second.json(), graph_posts),
)

graph_posts.clear()
third = private_reply(thread, 'Lần ba')
check(
    'every comment had one: refused as already_sent, Meta not called',
    third.status_code == 409 and third.json().get('code') == 'already_sent' and not graph_posts,
    (third.status_code, third.json(), graph_posts),
)

other_thread = comment_thread('555_200', 'Ship Hà Nội không?', thread='cmt:555_200')
graph_state['mode'] = 'used'
refused = private_reply(other_thread, 'Có ạ')
check(
    "Meta's refusal is explained in words",
    refused.status_code == 400 and '10900' in (refused.json().get('error') or ''),
    refused.json(),
)
check('nothing recorded when Meta refused', not owner_messages(other_thread))
graph_state['mode'] = 'ok'

# 4: only a comment thread may send one.
plain_chat = comment_thread('mid.1', 'Chào shop', thread='PSID-88')
graph_posts.clear()
not_comment = private_reply(plain_chat, 'x')
check(
    'an ordinary chat is refused',
    not_comment.status_code == 400
    and not_comment.json().get('code') == 'not_comment'
    and not graph_posts,
    not_comment.json(),
)

# 3b: thread names, and Reply under one comment.
details = conversations.chi_tiet(thread) or {}
check(
    'a comment thread is named after its customer, the post name kept aside',
    (details.get('title'), details.get('thread_title')) == ('Chị Lan', 'Bình luận: Áo'),
    (details.get('title'), details.get('thread_title')),
)
listed = [row for row in conversations.danh_sach(limit=50) if row.get('id') == thread]
check(
    "the inbox list shows the customer's name too",
    bool(listed) and listed[0].get('title') == 'Chị Lan',
    listed,
)
client.post(f'/conversations/{thread}/rename', data={'name': 'Khách áo size M'})
check(
    'a name the owner gave the thread stays',
    (conversations.chi_tiet(thread) or {}).get('title') == 'Khách áo size M',
)
later_comment = record_comment('555_102', 'Mình cũng hỏi giá', sender=('888', 'Anh Tú'))
graph_posts.clear()
answer = client.post(
    f'/conversations/{thread}/reply',
    data={'text': 'Dạ anh Nam, giá 210k ạ', 'reply_to': str(later_comment['message_id'])},
)
check(
    'Reply on one comment answers under that comment',
    answer.status_code == 200 and bool(graph_posts) and graph_posts[0][0] == '555_102/comments',
    (answer.json(), graph_posts),
)
stored = conversations.tin_nhan(thread)[-1]['metadata']
check(
    'and the answer remembers whom it replied to',
    (stored.get('reply_to_comment'), stored.get('reply_to_name')) == ('555_102', 'Anh Tú'),
    stored,
)
graph_posts.clear()
top_level = client.post(f'/conversations/{thread}/reply', data={'text': 'Cả nhà inbox shop nhé'})
check(
    "without Reply the answer goes under the thread's top comment",
    top_level.status_code == 200 and bool(graph_posts) and graph_posts[0][0] == '555_100/comments',
    graph_posts,
)

# 5: disconnecting.
unsubscribed = []


async def graph_unsubscribe(http, page_id, token):
    unsubscribed.append((page_id, token))
    return {'ok': graph_state['mode'] == 'ok'}


messenger_bot.unsubscribe_page = graph_unsubscribe


def remove_account(which):
    return client.post(f'/channels/accounts/{which}/delete', data=DELETE_FORM).json()


removed = remove_account(account_id)
check(
    'removing the Page tells Meta to stop sending its events',
    removed.get('ok')
    and unsubscribed == [(PAGE_ID, PAGE_TOKEN)]
    and removed.get('meta_unsubscribed') is True,
    (removed, unsubscribed),
)
check('the account is gone', channel_accounts.get_account(account_id) is None)
check('past conversations stay', conversations.chi_tiet(thread) is not None)

second_page, _ = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'999 {PAGE_TOKEN} {APP_SECRET}',
        'external_id': '999',
        'label': 'Shop 2',
    }
)
graph_state['mode'] = 'down'
unsubscribed.clear()
removed = remove_account(second_page)
check(
    'Meta not answering does not keep the Page',
    removed.get('ok')
    and removed.get('meta_unsubscribed') is False
    and channel_accounts.get_account(second_page) is None,
    removed,
)

telegram, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '123:abc', 'label': 'TG'}
)
unsubscribed.clear()
removed = remove_account(telegram)
check(
    'another channel never calls Meta',
    removed.get('ok') and not unsubscribed and 'meta_unsubscribed' not in removed,
    removed,
)

print()
if failed:
    print(f'ĐỎ: {len(failed)}: ' + '; '.join(failed))
    sys.exit(1)
print('OK - test_meta_private_reply: all pass')
