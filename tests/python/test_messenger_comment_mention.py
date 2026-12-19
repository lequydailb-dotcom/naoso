"""When a bot answers a Facebook comment in public, the answer tags the person who commented.

    python tests/run.py messenger_comment_mention      (offline: Graph calls are faked)

The old code posted a bare {"message": text} to {comment_id}/comments, so nobody was tagged.
Meta turns @[PSID] at the start of a Page message into a tag, but only for apps that have the
Page Mentioning feature. The rules checked here:
  - Facebook comment answers open with @[PSID]; Instagram and private chats are unchanged;
  - if Meta rejects the tagged reply, the plain answer is still sent and the Page stops tagging;
  - if Meta accepts it but leaves "@[PSID]" as literal text, the reply is edited back to plain
    text and the Page stops tagging;
  - a long answer gets the tag on its first piece only, and an answer that already opens with
    a tag is not tagged again.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-msg-mention-'))

import messenger_bot  # noqa: E402

failed = []

COMMENT_CHAT = 'cmt:555_100'
REPLY_PATH = '555_100/comments'
commenter_of = messenger_bot.MessengerBot._commenter


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:400]}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


def comment_bot(on_post=None, read_back=None):
    """A bot whose Graph writes and reads are recorded instead of sent.

    `on_post(path, payload)` decides the write result; `read_back` is what reading the posted
    reply returns (by default a message in which Meta rendered the tag)."""

    async def no_answer(text, meta, progress):
        return ''

    settings = {'page_id': '555', 'access_token': 'EAAtest', 'app_secret': 's'}
    bot = messenger_bot.MessengerBot(settings, '', no_answer, giau_trang_thai=True)
    log = []

    async def record_post(client, path, payload):
        log.append((path, dict(payload)))
        if on_post is None:
            return {'ok': True, 'id': '555_900'}
        return on_post(path, payload)

    async def record_read(client, path, params):
        log.append(('GET ' + path, params.get('fields')))
        rendered = {'message': 'Chị Lan Dạ ạ', 'message_tags': [{'id': '777'}]}
        return read_back or (rendered, '')

    bot._post_json = record_post
    bot._graph_read = record_read
    return bot, log


def send(bot, chat, text):
    asyncio.run(bot._send(None, chat, text, mention='777'))


def comment_posts(log):
    return [entry for entry in log if entry[0] == REPLY_PATH]


def reject_tagged(path, payload):
    if str(payload.get('message', '')).startswith('@['):
        return {'ok': False, 'code': 100, 'error': 'Invalid parameter'}
    return {'ok': True, 'id': 'x'}


# Who is tagged
check(
    "Facebook comment answers tag the commenter's PSID",
    commenter_of(COMMENT_CHAT, {'user_id': '777'}) == '777',
)
check('Instagram has its own rule, no @[id]', commenter_of('igc:178', {'user_id': '777'}) == '')
check('private chats need no tag', commenter_of('777', {'user_id': '777'}) == '')
check(
    'a missing or odd id tags nobody',
    commenter_of(COMMENT_CHAT, {'user_id': COMMENT_CHAT}) == ''
    and commenter_of(COMMENT_CHAT, {}) == '',
)

# Meta renders the tag: one reply, read back once, nothing else changes
bot, log = comment_bot()
send(bot, COMMENT_CHAT, 'Dạ 150k ạ')
check('the reply opens with @[PSID]', log[0] == (REPLY_PATH, {'message': '@[777] Dạ 150k ạ'}), log)
check(
    'tag rendered: no edit, the Page keeps tagging',
    len(log) == 2 and log[1][0] == 'GET 555_900' and bot.mention_ok,
    log,
)

# Meta rejects the tag: the plain answer follows, and later answers skip the tag
bot, log = comment_bot(on_post=reject_tagged)
send(bot, COMMENT_CHAT, 'Dạ còn hàng ạ')
expected_posts = [
    (REPLY_PATH, {'message': '@[777] Dạ còn hàng ạ'}),
    (REPLY_PATH, {'message': 'Dạ còn hàng ạ'}),
]
check('tag rejected: the plain answer is still sent', comment_posts(log) == expected_posts, log)
check('tag rejected: the Page stops tagging', bot.mention_ok is False)
log.clear()
send(bot, COMMENT_CHAT, 'Dạ ship 2 ngày ạ')
check(
    'the following answer is plain from the first try',
    log == [(REPLY_PATH, {'message': 'Dạ ship 2 ngày ạ'})],
    log,
)

# Meta posts the tag as literal text (no Page Mentioning): edit back, stop tagging
bot, log = comment_bot(read_back=({'message': '@[777] Dạ 150k ạ'}, ''))
send(bot, COMMENT_CHAT, 'Dạ 150k ạ')
check(
    'literal tag: the reply is edited to the plain text',
    log[-1] == ('555_900', {'message': 'Dạ 150k ạ'}),
    log,
)
check('literal tag: the Page stops tagging', bot.mention_ok is False)

# A dropped connection is not a rejection
bot, log = comment_bot(
    on_post=lambda path, payload: {'ok': False, 'error': 'ConnectError', 'net_error': True}
)
send(bot, COMMENT_CHAT, 'Dạ ạ')
check(
    'network failure: nothing sent twice, the Page keeps tagging',
    len(log) == 1 and bot.mention_ok,
    log,
)

# Long answers, answers that already tag, Instagram replies
bot, log = comment_bot()
long_answer = 'Dạ ' + 'x' * (messenger_bot.MAX_COMMENT - 10) + ' ' + 'y' * 50
send(bot, COMMENT_CHAT, long_answer)
pieces = [payload['message'] for _, payload in comment_posts(log)]
check(
    'a long answer tags only its first piece',
    len(pieces) >= 2
    and pieces[0].startswith('@[777] ')
    and not any(piece.startswith('@[') for piece in pieces[1:]),
    [piece[:20] for piece in pieces],
)
bot, log = comment_bot()
send(bot, COMMENT_CHAT, '@[777] Dạ ạ')
check('an answer that already tags is not tagged again', log[0][1]['message'] == '@[777] Dạ ạ', log)
bot, log = comment_bot()
send(bot, 'igc:178', 'Dạ ạ')
check('Instagram replies never get @[id]', log[0] == ('178/replies', {'message': 'Dạ ạ'}), log)

if failed:
    print(f'\nFAIL - test_messenger_comment_mention: {len(failed)}')
    raise SystemExit(1)
print('\nOK - test_messenger_comment_mention: all pass')
