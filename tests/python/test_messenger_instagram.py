"""Instagram handled through the Facebook Page connection.

    python tests/run.py messenger_instagram      (no network: Graph is faked)

Checked here, most damaging breakage first:

  1. `object: "instagram"` webhooks land on the bot of the linked Page, looked up by the Instagram account id;
     echoes, other fields and unknown accounts are dropped, and Facebook Page webhooks route exactly as before.
  2. A direct message becomes conversation `ig:<user>`, a comment `igc:<top-level comment>`; comments written by
     the account itself are skipped, and a reply below a comment joins that comment's thread.
  3. Sending: a direct message goes to `/<page>/messages` with the bare user id, a comment answer to
     `/<comment>/replies` and never `/comments`; a file under an Instagram comment is refused with an explanation.
  4. With Instagram switched off (or not linked) its events are dropped; Facebook is not affected.
  5. A private reply sent from an Instagram comment opens the `ig:` chat where the person's answer will arrive.
  6. Instagram permissions are requested only when the owner ticks Instagram: a Meta app without the Instagram
     use case rejects the whole login because of them."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-ig-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import channel_accounts  # noqa: E402
import conversations  # noqa: E402
import messenger_bot  # noqa: E402
import messenger_oauth  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{note}]'))
    if not passed:
        failed_labels.append(label)


PAGE_ID = '1234567890123'
IG_ID = '17841400000000001'
APP_SECRET = 'c' * 32
PAGE_TOKEN = 'EAA' + 't' * 60
CUSTOMER = '900'

account_id, error = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{PAGE_ID} {PAGE_TOKEN} {APP_SECRET}',
        'external_id': PAGE_ID,
        'label': 'Shop',
        'meta': {'bot_name': 'Shop', 'ig_id': IG_ID, 'ig_username': 'shop.vn', 'instagram': 'on'},
    }
)
expect('an account with a linked Instagram', bool(account_id), error)
expect(
    'instagram_of reads the link',
    messenger_bot.instagram_of(account_id) == {'id': IG_ID, 'username': 'shop.vn', 'on': True},
    messenger_bot.instagram_of(account_id),
)


def comment_change(comment_id, parent='', author=CUSTOMER, text='Giá sao shop?'):
    """One `changes[]` entry of an Instagram comments webhook."""
    value = {
        'id': comment_id,
        'text': text,
        'from': {'id': author, 'username': 'lan.nguyen'},
        'media': {'id': '1799', 'media_product_type': 'FEED'},
    }
    if parent:
        value['parent_id'] = parent
    return {'field': 'comments', 'value': value}


def comment_event(comment_id, **kwargs):
    return messenger_bot.ig_comment_event(comment_change(comment_id, **kwargs)['value'], IG_ID)


# ---- 1-2. Routing and conversation ids ----
top_comment = comment_event('c1')
reply_comment = comment_event('c2', parent='c1')
expect(
    'a top-level Instagram comment is its own thread',
    top_comment and top_comment['root_id'] == 'c1' and top_comment['instagram'],
    top_comment,
)
expect(
    'a reply joins the top-level thread',
    reply_comment and reply_comment['root_id'] == 'c1',
    reply_comment,
)
expect("the account's own comment is skipped", comment_event('c3', author=IG_ID) is None)
expect('the commenter is named by username', top_comment['from_name'] == 'lan.nguyen', top_comment)
expect(
    'ids: igc: is a comment, ig: is not, both are Instagram, raw ids strip the prefix',
    messenger_bot.is_comment_chat('igc:1')
    and not messenger_bot.is_comment_chat('ig:1')
    and messenger_bot.is_instagram_chat('ig:1')
    and messenger_bot.is_instagram_chat('igc:1')
    and not messenger_bot.is_instagram_chat('cmt:1')
    and all(
        messenger_bot.raw_chat_id(chat) == raw
        for chat, raw in (('ig:42', '42'), ('igc:c1', 'c1'), ('cmt:5', '5'), ('777', '777'))
    ),
)

INSTAGRAM_WEBHOOK = {
    'object': 'instagram',
    'entry': [
        {
            'id': IG_ID,
            'changes': [comment_change('c1'), {'field': 'mentions', 'value': {}}],
            'messaging': [
                {
                    'sender': {'id': CUSTOMER},
                    'recipient': {'id': IG_ID},
                    'message': {'mid': 'm1', 'text': 'hi'},
                },
                {
                    'sender': {'id': IG_ID},
                    'recipient': {'id': CUSTOMER},
                    'message': {'mid': 'm2', 'text': 'x', 'is_echo': True},
                },
            ],
        },
        {
            'id': '999',  # an Instagram account no bot owns
            'messaging': [{'sender': {'id': '1'}, 'message': {'mid': 'm3', 'text': 'y'}}],
        },
    ],
}
PAGE_WEBHOOK = {
    'object': 'page',
    'entry': [
        {
            'id': PAGE_ID,
            'messaging': [{'sender': {'id': '77'}, 'message': {'mid': 'f1', 'text': 'fb'}}],
        }
    ],
}


async def route_both_webhooks():
    dispatched = []  # ('c', comment) or ('m', instagram flag, event)

    class RecordingBot:
        async def _safe_comment(self, comment):
            dispatched.append(('c', comment))

        async def _safe_event(self, event, instagram=False):
            dispatched.append(('m', instagram, event))

    messenger_bot._IG_REGISTRY.clear()
    messenger_bot._REGISTRY.clear()
    messenger_bot._IG_REGISTRY[IG_ID] = RecordingBot()
    messenger_bot._REGISTRY[PAGE_ID] = RecordingBot()
    instagram_count = await messenger_bot.handle_webhook(INSTAGRAM_WEBHOOK)
    page_count = await messenger_bot.handle_webhook(PAGE_WEBHOOK)
    await asyncio.sleep(0)
    messenger_bot._IG_REGISTRY.clear()
    messenger_bot._REGISTRY.clear()
    return instagram_count, page_count, dispatched


instagram_count, page_count, dispatched = asyncio.run(route_both_webhooks())
expect(
    "Instagram comment and message reach the linked Page's bot; echoes, other fields, unknown accounts do not",
    instagram_count == 2
    and [item[0] for item in dispatched[:2]] == ['c', 'm']
    and dispatched[1][1] is True,
    (instagram_count, dispatched),
)
expect(
    'Facebook Page webhooks still route as before',
    page_count == 1 and dispatched[-1][0] == 'm' and dispatched[-1][1] is False,
    dispatched,
)


# ---- 2-4. Bot turns ----
def build_bot(answer):
    bot = messenger_bot.MessengerBot(
        {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': APP_SECRET},
        '',
        answer,
        giau_trang_thai=True,
    )
    bot.account_id = account_id
    bot.ig_id = IG_ID
    return bot


async def play_turn(reply_text, post_result, deliver, patch_bot=None):
    """Build a bot that answers `reply_text`, record its Graph posts, feed it one item
    through `deliver(bot)`, wait for the turn, and return (posts, what the bot saw)."""
    graph_posts, turn = [], {}

    async def answer(text, meta, progress):
        turn.update(text=text, meta=dict(meta or {}))
        return {'text': reply_text}

    bot = build_bot(answer)

    async def record_post(client, path, payload):
        graph_posts.append((path, payload))
        return post_result

    bot._post_json = record_post
    if patch_bot:
        patch_bot(bot)
    try:
        await deliver(bot)
        for running in list(bot._current.values()):
            await running
        await asyncio.sleep(0)
    finally:
        if bot._client:
            await bot._client.aclose()
    return graph_posts, turn


async def direct_message_turn():
    async def name_lookup(client, psid, instagram=False):
        return 'Lan' if instagram else '?'

    def use_name_lookup(bot):
        bot._name_of = name_lookup

    async def deliver(bot):
        await bot._on_event(
            {'sender': {'id': CUSTOMER}, 'message': {'mid': 'm1', 'text': 'Còn hàng không?'}},
            instagram=True,
        )

    return await play_turn('Dạ chào chị', {'ok': True}, deliver, use_name_lookup)


graph_posts, turn = asyncio.run(direct_message_turn())
meta = turn.get('meta') or {}
expect(
    'an Instagram message runs a turn in conversation ig:<user>, named, marked Instagram',
    turn.get('text') == 'Còn hàng không?'
    and meta.get('chat_id') == 'ig:900'
    and meta.get('user_name') == 'Lan'
    and meta.get('instagram'),
    turn,
)
message_posts = [post for post in graph_posts if (post[1] or {}).get('message')]
expect(
    'the answer goes to /<page>/messages with the bare Instagram user id',
    message_posts
    == [
        (
            f'{PAGE_ID}/messages',
            {
                'recipient': {'id': CUSTOMER},
                'messaging_type': 'RESPONSE',
                'message': {'text': 'Dạ chào chị'},
            },
        )
    ],
    graph_posts,
)


async def comment_turn(mode='reply', instagram_on=True):
    async def post_card(client, chat, post_id='', permalink=''):
        return {'text': 'Áo len mới về' if chat.startswith('igc:') else '?'}

    def use_post_card(bot):
        bot._post_card = post_card

    async def deliver(bot):
        await bot._on_comment(dict(reply_comment))

    real_mode, real_instagram_of = messenger_bot.comment_mode, messenger_bot.instagram_of
    messenger_bot.comment_mode = lambda account: mode
    messenger_bot.instagram_of = lambda account: {
        'id': IG_ID,
        'username': 'shop.vn',
        'on': instagram_on,
    }
    try:
        return await play_turn('Dạ 150k ạ', {'ok': True, 'id': 'r1'}, deliver, use_post_card)
    finally:
        messenger_bot.comment_mode, messenger_bot.instagram_of = real_mode, real_instagram_of


graph_posts, turn = asyncio.run(comment_turn())
meta = turn.get('meta') or {}
expect(
    'an Instagram comment runs in thread igc:<top-level>, told it is a public Instagram comment',
    meta.get('chat_id') == 'igc:c1'
    and 'Instagram' in meta.get('ghi_chu_dau', '')
    and 'PUBLIC COMMENT' in meta.get('ghi_chu_dau', '')
    and 'Áo len' in meta.get('chat_title', '')
    and meta.get('instagram'),
    meta,
)
expect(
    'the public answer goes to /<comment>/replies, never /comments',
    graph_posts == [('c1/replies', {'message': 'Dạ 150k ạ'})],
    graph_posts,
)
graph_posts, turn = asyncio.run(comment_turn(instagram_on=False))
expect('Instagram off: comments are dropped', not turn and not graph_posts, (turn, graph_posts))


async def send_file_under_comment():
    bot = build_bot(None)
    image_path = os.path.join(os.environ['NAOTA_STATE_DIR'], 'a.jpg')
    with open(image_path, 'wb') as handle:
        handle.write(b'\xff\xd8\xff')
    return await bot.send_file(image_path, '', chat='igc:c1')


sent_ok, refusal = asyncio.run(send_file_under_comment())
expect(
    'a file under an Instagram comment is refused in words',
    not sent_ok and refusal,
    (sent_ok, refusal),
)

# ---- 5. Private reply from an Instagram comment ----
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

private_posts = []


async def record_private_post(self, client, path, payload):
    private_posts.append((path, payload))
    return {'ok': True, 'recipient_id': CUSTOMER, 'message_id': 'm_priv'}


messenger_bot.MessengerBot._post_json = record_private_post
comment_conversation = conversations.ghi_su_kien(
    {
        'channel': 'messenger',
        'account_id': account_id,
        'external_chat_id': 'igc:c1',
        'chat_type': 'private',
        'chat_title': 'Bình luận Instagram',
        'sender_type': 'customer',
        'sender_id': CUSTOMER,
        'sender_name': 'lan.nguyen',
        'text': 'Giá?',
        'external_message_id': 'c1',
    }
)['conversation_id']
response = TestClient(main.app).post(
    f'/conversations/{comment_conversation}/private-reply', data={'text': 'Em gửi giá ạ'}
)
body = response.json()
expect(
    'a private reply from an Instagram comment is a Private Reply to that comment',
    response.status_code == 200
    and private_posts
    and private_posts[0][1].get('recipient') == {'comment_id': 'c1'},
    (body, private_posts),
)
dm_conversation = conversations.conversation_id_of('messenger', account_id, 'ig:900')
expect(
    "it opens the ig:<user> chat the person's answer lands in",
    dm_conversation and body.get('dm_conversation_id') == dm_conversation,
    (dm_conversation, body),
)


# ---- 6. Extra permissions only when ticked ----
def scopes_of(**ticks):
    url = messenger_oauth.login_url('1', 'https://x/cb', 's', **ticks)
    return parse_qs(urlparse(url).query)


plain = scopes_of()
with_instagram = scopes_of(instagram=True)
expect('no Instagram permission unless asked', 'instagram' not in plain['scope'][0], plain['scope'])
expect(
    'ticked: instagram_basic, instagram_manage_messages, instagram_manage_comments',
    all(scope in with_instagram['scope'][0].split(',') for scope in messenger_oauth.IG_SCOPES),
    with_instagram['scope'],
)
# read_insights is a separate optional tick for the same reason: an app lacking it rejects
# the login.
with_insights = scopes_of(insights=True)
expect(
    'no read_insights unless asked, ticked alone it adds read_insights and no Instagram',
    'read_insights' not in plain['scope'][0].split(',')
    and 'read_insights' not in with_instagram['scope'][0].split(',')
    and 'read_insights' in with_insights['scope'][0].split(',')
    and 'instagram' not in with_insights['scope'][0],
    (plain, with_instagram, with_insights),
)

print()
if failed_labels:
    print(f'ĐỎ: {len(failed_labels)}: ' + '; '.join(failed_labels))
    sys.exit(1)
print('OK - test_messenger_instagram: all pass')
