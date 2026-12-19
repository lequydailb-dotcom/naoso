"""The post card: the post a comment thread belongs to, shown at the top of that thread.

    python tests/run.py messenger_post_card

Reported by a user: Naota answered a Facebook comment without showing which post it sat under,
while Pancake shows the post picture, its opening words and a link. Graph is faked here.

  1. Building the card. A Facebook post gives text, link and picture; a post without its own text
     uses the attachment title; Instagram gives caption, link and, for a video, the thumbnail.
     The post id comes from the webhook, or else from the comment id `<post>_<comment>`. When
     the token cannot read the post, the comment's own link is still used.
  2. A new comment stores its card on the conversation (both comment modes), and the model is
     still told about the post.
  3. The inbox store merges `conversation_metadata` into the conversation and keeps the rest.
  4. Opening an older thread fills its card once, in the background; a card older than Meta's
     image links is read again; an empty read is not retried every time the thread is opened.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-post-card-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import conversations  # noqa: E402
import messenger_bot  # noqa: E402
import routes.conversations as inbox_routes  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(f'{"ok   " if passed else "FAIL "}{label}{"" if passed else f"  [{detail}]"}')
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
PAGE_TOKEN = 'EAA' + 't' * 60
POST_ID = f'{PAGE_ID}_555'
TOP_COMMENT = '555_100'
THREAD = 'cmt:' + TOP_COMMENT
POST_URL = 'https://www.facebook.com/x/posts/555'
TOUR = 'Tour Đà Lạt'
TOUR_LONG = 'Tour Đà Lạt 3 ngày 2 đêm'


def page_bot(answer=None):
    settings = {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': ''}
    return messenger_bot.MessengerBot(settings, '', answer, giau_trang_thai=True)


# 1. Building the card

from_comment = messenger_bot.post_id_of_comment
check('a Page comment id gives the post id', from_comment(TOP_COMMENT, PAGE_ID) == POST_ID)
check(
    'ids of any other shape give no post id',
    from_comment('abc', PAGE_ID) == ''
    and from_comment('1_2_3', PAGE_ID) == ''
    and from_comment(TOP_COMMENT, '') == '',
)

card_of = messenger_bot.post_card_of
facebook_post = {
    'id': POST_ID,
    'message': 'Tour Đà Lạt\n\n3 ngày 2 đêm',
    'permalink_url': POST_URL,
    'full_picture': 'https://scontent/x.jpg',
}
built = card_of(facebook_post)
check(
    'a Facebook post gives its text on one line, its link and its picture',
    built == {'id': POST_ID, 'url': POST_URL, 'text': TOUR_LONG, 'image': 'https://scontent/x.jpg'},
    built,
)
built = card_of({'id': POST_ID, 'attachments': {'data': [{'title': 'Video giới thiệu tour'}]}})
check(
    'a post with no text uses the attachment title',
    built.get('text') == 'Video giới thiệu tour',
    built,
)
instagram_video = {
    'id': 'm1',
    'caption': 'Áo len',
    'permalink': 'https://www.instagram.com/p/x/',
    'media_type': 'VIDEO',
    'media_url': 'https://v.mp4',
    'thumbnail_url': 'https://t.jpg',
}
built = card_of(instagram_video, True)
check(
    'an Instagram video shows the thumbnail and never the video file',
    built
    == {
        'id': 'm1',
        'url': 'https://www.instagram.com/p/x/',
        'text': 'Áo len',
        'image': 'https://t.jpg',
    },
    built,
)
check(
    'long text is trimmed',
    len(card_of({'message': 'a' * 2000})['text']) == messenger_bot.MAX_POST_TEXT,
)


def read_card(bodies_by_id, chat, post_id='', permalink=''):
    """Read the card for `chat` against a Graph serving `bodies_by_id`; unknown ids are refused.

    For a comment thread a second thread under the same post is read too, to see the cache."""
    requests = []

    def graph(request):
        requests.append((request.url.path, request.url.params.get('fields')))
        body = bodies_by_id.get(request.url.path.rsplit('/', 1)[-1])
        if body is None:
            return httpx.Response(400, json={'error': {'code': 10, 'message': 'no permission'}})
        return httpx.Response(200, json=body)

    async def go():
        bot = page_bot()
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
            first = await bot._post_card(client, chat, post_id, permalink)
            second = None
            if chat.startswith('cmt:'):
                second = await bot._post_card(client, 'cmt:555_777', post_id, permalink)
        return first, second

    first, second = asyncio.run(go())
    return first, second, requests


post_reply = {
    'id': POST_ID,
    'message': TOUR,
    'permalink_url': POST_URL,
    'full_picture': 'https://scontent/x.jpg',
}
card, second, requests = read_card({POST_ID: post_reply}, THREAD)
check(
    'without a post id in the webhook, the comment id leads to the post',
    card.get('id') == POST_ID
    and card.get('text') == TOUR
    and card.get('url', '').endswith('/555')
    and card.get('at'),
    card,
)
check(
    'another thread under the same post reads nothing new',
    len(requests) == 1 and second.get('text') == TOUR,
    requests,
)

comment_only = {
    TOP_COMMENT: {'permalink_url': 'https://www.facebook.com/x/posts/555?comment_id=100'}
}
card, _, requests = read_card(comment_only, THREAD)
check(
    "an unreadable post still gets the comment's own link",
    card.get('url', '').endswith('comment_id=100') and not card.get('text'),
    (card, requests),
)

card, _, requests = read_card({}, THREAD, '', POST_URL)
check('when Graph gives nothing, the webhook link is used', card.get('url') == POST_URL, card)

card, _, requests = read_card({}, THREAD)
check('nothing readable means no card', card == {}, card)

instagram_comment = {
    'id': 'c1',
    'media': {
        'id': 'm1',
        'caption': 'Áo len mới về',
        'permalink': 'https://www.instagram.com/p/x/',
        'media_type': 'IMAGE',
        'media_url': 'https://i.jpg',
    },
}
card, _, requests = read_card({'c1': instagram_comment}, 'igc:c1')
check(
    'an Instagram comment thread reaches its media through the comment',
    card.get('text') == 'Áo len mới về'
    and card.get('image') == 'https://i.jpg'
    and len(requests) == 1
    and requests[0][0].endswith('/c1')
    and requests[0][1] == messenger_bot.IG_MEDIA_FIELDS,
    (card, requests),
)


# 2. A new comment stores its card on the conversation


async def new_comment(mode):
    observed = {}

    async def answer(text, meta, progress):
        observed.update(meta=dict(meta or {}))
        return {'text': ''}

    bot = page_bot(answer)

    async def known_card(client, chat, post_id='', permalink=''):
        observed['asked'] = (chat, post_id, permalink)
        return {'id': post_id, 'url': permalink, 'text': TOUR_LONG, 'at': 1.0}

    async def no_send(client, path, payload):
        return {'ok': True, 'id': 'x'}

    bot._post_card = known_card
    bot._post_json = no_send
    real_mode = messenger_bot.comment_mode
    messenger_bot.comment_mode = lambda account_id: mode
    comment = {
        'comment_id': TOP_COMMENT,
        'root_id': TOP_COMMENT,
        'post_id': POST_ID,
        'from_id': '9',
        'from_name': 'Lan',
        'message': 'ib',
        'photo': '',
        'video': '',
        'permalink': POST_URL,
    }
    try:
        await bot._on_comment(comment)
        for pending in list(bot._current.values()):
            await pending
        await asyncio.sleep(0)
    finally:
        messenger_bot.comment_mode = real_mode
        if bot._client:
            await bot._client.aclose()
    return observed


for mode in ('inbox', 'reply'):
    observed = asyncio.run(new_comment(mode))
    turn_meta = observed.get('meta') or {}
    stored_card = (turn_meta.get('conversation_metadata') or {}).get('post', {})
    check(
        f"{mode} mode: the card goes with the turn to the conversation, built from the webhook's "
        'post id and link',
        stored_card.get('text') == TOUR_LONG
        and observed.get('asked') == (THREAD, POST_ID, POST_URL),
        observed,
    )
    check(
        f'{mode} mode: the model still hears which post it is',
        TOUR in turn_meta.get('ghi_chu_dau', ''),
        turn_meta,
    )


# 3. The inbox store merges conversation metadata

comment_event = {
    'channel': 'messenger',
    'account_id': 'acc1',
    'external_chat_id': THREAD,
    'sender_type': 'customer',
    'sender_id': '9',
    'sender_name': 'Lan',
    'text': 'ib',
}


def store_event(message_id, **changes):
    return conversations.ghi_su_kien(dict(comment_event, external_message_id=message_id, **changes))


def metadata_of(conversation_id):
    return (conversations.chi_tiet(conversation_id) or {}).get('metadata') or {}


thread_id = store_event(
    'm1', conversation_metadata={'post': {'id': POST_ID, 'text': TOUR, 'at': 1.0}}
).get('conversation_id')
conversations._set_meta_key(thread_id, 'blocked', False)
store_event('m2', text='giá sao ạ')
stored = metadata_of(thread_id)
check(
    'the card stays on the conversation, and a later message without one leaves it alone',
    stored.get('post', {}).get('text') == TOUR and 'blocked' in stored,
    stored,
)
store_event(
    'm3', conversation_metadata={'post': {'id': POST_ID, 'text': 'Tour Đà Lạt mới', 'at': 2.0}}
)
stored = metadata_of(thread_id)
check(
    'a newer card replaces the old one, other keys are kept',
    stored.get('post', {}).get('text') == 'Tour Đà Lạt mới' and 'blocked' in stored,
    stored,
)
check(
    'set_post_card ignores an empty card',
    conversations.set_post_card(thread_id, {}) is False
    and metadata_of(thread_id).get('post', {}).get('text') == 'Tour Đà Lạt mới',
)


# 4. Older threads get their card when opened

older_id = store_event('o1', external_chat_id='cmt:555_200')['conversation_id']
older = conversations.chi_tiet(older_id)
due = inbox_routes._post_card_due
check('an older comment thread without a card is due', due(older), older.get('metadata'))
check(
    'a Messenger chat and a recent card are not due; an aged card is',
    not due(dict(older, external_chat_id='123'))
    and not due(dict(older, metadata={'post': {'text': 'x', 'at': 1000.0}}), now=2000.0)
    and due(
        dict(older, metadata={'post': {'text': 'x', 'at': 1.0}}),
        now=1.0 + messenger_bot.POST_CARD_TTL,
    ),
)

asked_chats = []


async def first_read_only(self, chat, post_id='', permalink=''):
    # the first read finds the post, every later read finds nothing
    asked_chats.append(chat)
    if len(asked_chats) > 1:
        return {}
    return {'id': POST_ID, 'text': TOUR, 'url': POST_URL, 'at': 5.0}


real_post_card = messenger_bot.MessengerBot.post_card
messenger_bot.MessengerBot.post_card = first_read_only
try:
    asyncio.run(inbox_routes._fill_post_card(older))
    filled = metadata_of(older_id).get('post') or {}
    check(
        'opening the thread fills its card in the background',
        filled.get('text') == TOUR and asked_chats == ['cmt:555_200'],
        (filled, asked_chats),
    )
    empty_id = store_event('p1', external_chat_id='cmt:555_300')['conversation_id']
    empty_thread = conversations.chi_tiet(empty_id)
    asyncio.run(inbox_routes._fill_post_card(empty_thread))
    check(
        'an empty read is not repeated on the next open',
        not due(empty_thread),
        inbox_routes._POST_MISSED,
    )
finally:
    messenger_bot.MessengerBot.post_card = real_post_card

if failures:
    print(f'\nFAIL - test_messenger_post_card: {len(failures)} failed')
    sys.exit(1)
print('\nOK - test_messenger_post_card: all pass')
