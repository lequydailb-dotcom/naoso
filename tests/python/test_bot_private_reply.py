"""A Page bot may send ONE private message to someone who commented (bot_private_reply).

    python tests/run.py bot_private_reply      (offline: the Graph API is faked)

What is checked, worst breakage first:

  1. A `[PRIVATE_REPLY: ...]` marker never shows in the public comment reply, whether it was used or
     not and whether it was written correctly or not.
  2. The private message goes out only when the Page has switched the feature on: if the turn lacks
     `private_reply_allowed`, the marker is dropped and nothing is sent to Meta.
  3. It is sent to Meta as a Private Reply (`recipient.comment_id`), BEFORE the public reply (which may
     say "check your messages"), and the inbox records it twice: in the private chat it starts (which
     the bot keeps answering) and as a mark on the comment.
  4. Meta's 10900, or -1 with "already replied" (the comment already got its private message), is
     skipped silently with nothing recorded. Any other failure rings the owner once, and the public
     reply still goes out.
  5. The model hears about the marker only when it may use it; otherwise it is told it cannot write
     privately.
  6. The switch on the Page card saves the setting, which starts off.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bot-priv-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_private_reply as bpr  # noqa: E402
import channel_accounts  # noqa: E402
import conversations  # noqa: E402
import messenger_bot as mb  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


PAGE = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
APP_SECRET = 'c' * 32
CREDENTIALS = f'{PAGE} {PAGE_TOKEN} {APP_SECRET}'
MESSAGES_PATH = f'{PAGE}/messages'
COMMENT_ID = '555_200'
COMMENT_CHAT = 'cmt:555_200'


# ----- 1. pick takes the marker out of the public reply ------------------------------------------


def check_pick():
    public, private = bpr.pick(
        'Dạ em gửi anh rồi, anh kiểm tra tin nhắn nha.\n[PRIVATE_REPLY: Link đăng ký: https://x.y/z]'
    )
    check(
        'the marker is taken out of the answer',
        public == 'Dạ em gửi anh rồi, anh kiểm tra tin nhắn nha.',
        public,
    )
    check('and its message is kept', private == 'Link đăng ký: https://x.y/z', private)

    public, private = bpr.pick('Hi\n[private reply: first]\n[PRIVATE_REPLY: second]')
    check('only the first private message is kept', private == 'first', private)
    check('every marker leaves the answer', public == 'Hi', public)

    public, private = bpr.pick('Ok\n[PRIVATE_REPLY: see [the guide] at https://a.b]')
    check('a message may hold brackets', private == 'see [the guide] at https://a.b', private)
    check('none of it stays public', public == 'Ok', public)

    public, _private = bpr.pick('Ok [PRIVATE_REPLY: never closed')
    check('a malformed marker never reaches the public', 'PRIVATE' not in public.upper(), public)

    public, private = bpr.pick('Ok\n[PRIVATE_REPLY:   ]')
    check('an empty marker sends nothing', private is None and public == 'Ok', (public, private))

    plain = 'Nothing private here [not a marker]'
    public, private = bpr.pick(plain)
    check(
        'text without a marker is untouched',
        public == plain and private is None,
        (public, private),
    )
    too_long = bpr.pick('[PRIVATE_REPLY: ' + 'a' * 5000 + ']')[1]
    check("an overlong message is cut to Messenger's limit", len(too_long) == bpr.MAX_LEN)


# ----- 5. what the model is told -----------------------------------------------------------------


def check_model_note():
    without = mb.comment_note('Post', False, private_reply=False)
    allowed = mb.comment_note('Post', False, private_reply=True)
    check(
        'without the feature the model is told it cannot message privately',
        'PRIVATE_REPLY' not in without and 'cannot send them a private message' in without,
        without,
    )
    check(
        'with it the model learns the marker',
        '[PRIVATE_REPLY:' in allowed and 'Messenger' in allowed,
        allowed,
    )
    instagram = mb.comment_note('', True, private_reply=True)
    check(
        'on Instagram it names Instagram direct messages', 'Instagram direct messages' in instagram
    )


# ----- 6. the Page setting, off until switched on ------------------------------------------------


def create_page_account():
    account_id, error = channel_accounts.create_account(
        {
            'channel': 'messenger',
            'token': CREDENTIALS,
            'external_id': PAGE,
            'label': 'Shop',
            'meta': {'bot_name': 'Shop'},
        }
    )
    check('a Messenger account to work with', bool(account_id), error)
    check('off by default', mb.private_reply_on(account_id) is False)
    return account_id


def check_toggle(account_id):
    from fastapi.testclient import TestClient
    import main

    client = TestClient(main.app)

    def toggle(target, switch_on):
        return client.post('/messenger/private-reply', json={'account_id': target, 'on': switch_on})

    response = toggle(account_id, True)
    check(
        'the toggle turns it on',
        response.status_code == 200
        and response.json().get('account', {}).get('private_reply') is True
        and mb.private_reply_on(account_id),
        response.text[:300],
    )
    response = toggle(account_id, False)
    check(
        'and off again',
        response.status_code == 200 and not mb.private_reply_on(account_id),
        response.text[:300],
    )
    response = toggle('acc_missing', True)
    check('an unknown account is refused', response.status_code == 404, response.status_code)
    channel_accounts.update_account(account_id, {'meta': {'private_reply': 'on'}})


# ----- 2 to 4. one turn on a comment thread ------------------------------------------------------

graph_posts = []
graph = {'private': 'ok'}
next_answer = {'value': {}}

# How the fake Graph answers a Private Reply in each mode; 'ok' is the default success.
PRIVATE_REPLY_RESULTS = {
    'used': {'ok': False, 'code': 10900, 'error': 'already sent'},
    'used_ig': {'ok': False, 'code': -1, 'error': 'Tin nhắn này đã phản hồi rồi.'},
    'down': {'ok': False, 'code': 100, 'error': ' Temporary failure'},
}


def is_private_reply(path, payload):
    return path == MESSAGES_PATH and 'comment_id' in (payload.get('recipient') or {})


async def fake_post_json(self, client, path, payload):
    graph_posts.append((path, payload))
    if path.endswith('/messages') and 'comment_id' in (payload.get('recipient') or {}):
        failure = PRIVATE_REPLY_RESULTS.get(graph['private'])
        if failure:
            return failure
        return {'ok': True, 'recipient_id': 'PSID-9', 'message_id': 'm_bot_priv'}
    return {'ok': True, 'id': 'c_pub'}


async def scripted_answer(text, meta, progress):
    return dict(next_answer['value'])


def private_posts(posts):
    return [post for post in posts if is_private_reply(*post)]


def comment_meta(extra=None):
    meta = {'comment': True, 'comment_id': COMMENT_ID, 'user_name': 'Anh Nam'}
    meta.update(extra or {})
    return meta


ALLOWED = {'private_reply_allowed': True}


def make_bot(account_id):
    mb.MessengerBot._post_json = fake_post_json
    conversations.ghi_su_kien(
        {
            'channel': 'messenger',
            'account_id': account_id,
            'account_name': 'Shop',
            'external_chat_id': COMMENT_CHAT,
            'chat_type': 'private',
            'chat_title': 'Bình luận: Naota',
            'sender_type': 'customer',
            'sender_id': '888',
            'sender_name': 'Anh Nam',
            'text': 'Naota',
            'external_message_id': COMMENT_ID,
        }
    )
    page_bot = mb.MessengerBot(CREDENTIALS, '', scripted_answer, giau_trang_thai=True)
    page_bot.account_id = account_id
    return page_bot


async def comment_turn(page_bot, extra=None):
    graph_posts.clear()
    await page_bot._handle_turn(None, COMMENT_CHAT, 'Naota', comment_meta(extra))
    return list(graph_posts)


def run_turn(page_bot, answer, extra=None):
    next_answer['value'] = answer
    return asyncio.run(comment_turn(page_bot, extra))


def check_comment_turns(page_bot, account_id):
    answer = {'text': 'Dạ anh kiểm tra tin nhắn nha', 'private_reply': 'Link đăng ký ở đây ạ'}
    posts = run_turn(page_bot, answer)
    check('not allowed on this turn: no private message', not private_posts(posts), posts)
    check(
        'the public answer still goes out',
        any(path != MESSAGES_PATH for path, _payload in posts),
        posts,
    )

    posts = run_turn(page_bot, answer, ALLOWED)
    privates = private_posts(posts)
    check(
        'allowed: one Private Reply to that comment',
        len(privates) == 1
        and privates[0][1]['recipient'] == {'comment_id': COMMENT_ID}
        and privates[0][1]['message'] == {'text': 'Link đăng ký ở đây ạ'},
        posts,
    )
    check(
        "sent BEFORE the public answer, so a 'check your messages' is already true",
        len(posts) >= 2 and posts[0] in privates,
        posts,
    )

    dm = conversations.conversation_id_of('messenger', account_id, 'PSID-9')
    check('the private chat it opens is in the inbox', bool(dm), dm)
    dm_messages = conversations.tin_nhan(dm) if dm else []
    check(
        "with the bot's message in it",
        any(
            item.get('sender_type') == 'ai' and item.get('text') == 'Link đăng ký ở đây ạ'
            for item in dm_messages
        ),
        dm_messages,
    )
    comment = conversations.tin_theo_id('messenger', account_id, COMMENT_CHAT, COMMENT_ID)
    marks = comment.get('metadata') or {}
    check(
        'the comment is marked with that chat',
        marks.get('private_sent') is True and marks.get('private_dm') == dm,
        comment.get('metadata'),
    )
    dm_mode = ((conversations.chi_tiet(dm) if dm else {}) or {}).get('mode')
    check('the private chat stays with the bot', dm_mode != 'human', dm_mode)

    silent = {'text': '', 'im_lang': True, 'private_reply': 'Chỉ nhắn riêng'}
    posts = run_turn(page_bot, silent, ALLOWED)
    check(
        'a silent public turn can still message privately',
        len(private_posts(posts)) == 1 and len(posts) == 1,
        posts,
    )

    graph['private'] = 'used'
    stored_before = len(conversations.tin_nhan(dm))
    posts = run_turn(page_bot, {'text': 'Dạ', 'private_reply': 'Lần hai'}, ALLOWED)
    check(
        '10900: tried once, nothing recorded',
        len(private_posts(posts)) == 1 and len(conversations.tin_nhan(dm)) == stored_before,
        posts,
    )

    result = asyncio.run(page_bot._send_private_reply('PSID-9', {'comment_id': COMMENT_ID}, 'x'))
    check(
        'an ordinary Messenger chat never sends one',
        result.get('ok') is False and result.get('error') == 'not_comment',
        result,
    )


# ----- 5b. a failed private message reaches the owner --------------------------------------------

owner_alerts = []


async def record_owner_alert(owner_chat, text, **kwargs):
    owner_alerts.append((text, kwargs))
    return True, ''


async def turn_then_yield(page_bot, extra):
    posts = await comment_turn(page_bot, extra)
    await asyncio.sleep(0)
    return posts


def check_owner_alerts(page_bot):
    mb.NOTIFY_OWNER = record_owner_alert
    graph['private'] = 'down'
    owner_alerts.clear()
    next_answer['value'] = {'text': 'Dạ anh kiểm tra tin nhắn nha', 'private_reply': 'Link'}
    posts = asyncio.run(turn_then_yield(page_bot, ALLOWED))
    check(
        'a failure: the public answer still goes out',
        any(post not in private_posts(posts) for post in posts),
        posts,
    )
    check(
        "and the owner is told once, with the person and Meta's words",
        len(owner_alerts) == 1
        and 'Anh Nam' in owner_alerts[0][0]
        and 'Temporary failure' in owner_alerts[0][0]
        and owner_alerts[0][1].get('kind') == 'system',
        owner_alerts,
    )

    for mode, reason in (('used', '10900'), ('used_ig', "-1 'already replied' (Instagram)")):
        graph['private'] = mode
        owner_alerts.clear()
        asyncio.run(turn_then_yield(page_bot, ALLOWED))
        check(
            f'{reason}: the comment already has its private message, owner not rung',
            not owner_alerts,
            owner_alerts,
        )
    already = mb.private_reply_already_sent
    check(
        "already-sent is read from the code or Meta's words",
        already({'code': 10900})
        and already({'code': -1, 'error': 'already replied'})
        and not already({'code': 100, 'error': 'x'}),
    )
    mb.NOTIFY_OWNER = None
    graph['private'] = 'ok'


def run():
    check_pick()
    check_model_note()
    account_id = create_page_account()
    check_toggle(account_id)
    page_bot = make_bot(account_id)
    check_comment_turns(page_bot, account_id)
    check_owner_alerts(page_bot)
    if failures:
        print(f'\n{len(failures)} FAIL')
        sys.exit(1)
    print('\nall ok')


if __name__ == '__main__':
    run()
