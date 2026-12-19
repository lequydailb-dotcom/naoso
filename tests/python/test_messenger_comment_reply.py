"""Comment threads: replying under one specific comment, and naming a commenter the webhook omitted.

    python tests/run.py messenger_comment_reply      (offline: Graph is faked)

Owner's request: every comment gets a Reply button, and a comment thread is titled with its
customer's name, the way Pancake does it.

  1. Facebook: Reply on a comment posts under THAT comment. If Graph refuses (an old comment,
     or nesting Meta will not allow), the answer still goes out under the thread's top
     comment rather than failing.
  2. Instagram only accepts answers under the top comment, so the answer opens with the
     person's @username (a mention there), never twice, and never with a Facebook display
     name (it contains spaces and would not be a mention).
  3. A comment whose `from` was left out of the webhook gets its author's name from Graph,
     once per person; the Page itself is never taken for a customer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cmt-reply-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import messenger_bot as mb  # noqa: E402

_failures = []


def check(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        _failures.append(label)


PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60

posted = []  # (graph path, payload) of every write the bot makes
graph_reads = []
graph_behaviour = {'refuse_target': False}

# Graph objects the fake read endpoint knows: comment id -> its author.
COMMENT_AUTHORS = {
    '555_900': {'id': 'u-77', 'name': 'Thái Bá Xuân'},
    '555_901': {'id': PAGE_ID, 'name': 'Shop'},
}


async def fake_post_json(self, client, path, payload):
    posted.append((path, payload))
    if graph_behaviour['refuse_target'] and path == '555_102/comments':
        return {'ok': False, 'code': 100, 'error': 'cannot reply'}
    return {'ok': True, 'id': 'c_new'}


async def fake_graph_read(self, client, path, params):
    graph_reads.append((path, params))
    if path in COMMENT_AUTHORS:
        return {'from': COMMENT_AUTHORS[path]}, ''
    return {}, '403: no permission'


mb.MessengerBot._post_json = fake_post_json
mb.MessengerBot._graph_read = fake_graph_read
bot = mb.MessengerBot(f'{PAGE_ID} {PAGE_TOKEN} ' + 'c' * 32, '', None, giau_trang_thai=True)
bot.page_id = PAGE_ID
bot.token = PAGE_TOKEN


def send(chat, text, reply_to=None):
    """Send `text` to a comment thread; `reply_to` is (comment id, author name) or None."""
    posted.clear()
    kwargs = {}
    if reply_to:
        kwargs['reply_comment'] = {'id': reply_to[0], 'name': reply_to[1]}
    return asyncio.run(bot.send_text(chat, text, **kwargs))


def posted_paths():
    return [path for path, _ in posted]


def author_of(comment):
    return asyncio.run(bot._comment_author(None, comment))


# ---- 1. Facebook ----
ok, _ = send('cmt:555_100', 'Dạ giá 210k ạ', ('555_102', 'Anh Tú'))
check(
    'Facebook: the answer goes under the comment Reply was pressed on',
    ok and posted == [('555_102/comments', {'message': 'Dạ giá 210k ạ'})],
    posted,
)

graph_behaviour['refuse_target'] = True
ok, _ = send('cmt:555_100', 'Dạ giá 210k ạ', ('555_102', 'Anh Tú'))
check(
    "refused there: it still goes out, under the thread's top comment",
    ok and posted_paths() == ['555_102/comments', '555_100/comments'],
    posted,
)
graph_behaviour['refuse_target'] = False

send('cmt:555_100', 'Chào cả nhà', ('555_100', 'Chị Lan'))
check(
    'Reply on the top comment itself is the plain thread answer',
    posted_paths() == ['555_100/comments'],
    posted,
)
send('cmt:555_100', 'Không chọn ai')
check('no Reply: under the top comment, as before', posted_paths() == ['555_100/comments'], posted)

# ---- 2. Instagram ----
send('igc:777', 'Dạ còn hàng ạ', ('778', 'lan.shop'))
check(
    "Instagram: under the top comment, starting with the person's @username",
    posted == [('777/replies', {'message': '@lan.shop Dạ còn hàng ạ'})],
    posted,
)
send('igc:777', '@lan.shop dạ có ạ', ('778', 'lan.shop'))
check('never twice', posted[0][1]['message'] == '@lan.shop dạ có ạ', posted)
send('igc:777', 'Dạ có', ('778', 'Thái Bá Xuân'))
check(
    'a display name with spaces is not turned into a mention',
    posted[0][1]['message'] == 'Dạ có',
    posted,
)

# ---- 3. The author's name ----
anonymous_comment = {'comment_id': '555_900', 'from_id': '', 'from_name': ''}
name = author_of(anonymous_comment)
check(
    "a comment without `from` gets its writer's name from Graph",
    name == 'Thái Bá Xuân' and anonymous_comment['from_id'] == 'u-77',
    (name, anonymous_comment),
)
graph_reads.clear()
name = author_of({'comment_id': '555_999', 'from_id': 'u-77', 'from_name': ''})
check(
    'once per person: the name is remembered',
    name == 'Thái Bá Xuân' and not graph_reads,
    graph_reads,
)
check(
    "the Page's own comment is never a customer's name", author_of({'comment_id': '555_901'}) == ''
)
check(
    'Graph refusing leaves the name empty (the thread keeps its post name)',
    author_of({'comment_id': '555_404', 'from_id': 'u-9'}) == '',
)

print()
if _failures:
    print(f'FAIL - test_messenger_comment_reply: {len(_failures)} check(s) failed')
    sys.exit(1)
print('OK - test_messenger_comment_reply: all pass')
