"""The ad card: which ad a customer tapped before opening a Messenger chat.

    python tests/run.py messenger_ad_card

Why it exists: a customer came in from a click-to-Messenger ad for a red cutting disc, typed
"send me a box to <address>", and the bot asked which product they meant. Pancake shows the ad's
picture and post text; Naota only knew the Ads Manager name ("Quảng cáo Lượt tương tác mới"),
which says nothing about the product. Graph is faked, nothing goes over the network.

Sections:
  1. Building the card. The post that `ads_context_data.post_id` names (bare, or already
     prefixed with the Page id) supplies text, picture and link. If Graph refuses the post, the
     referral's picture and a link made from the post id still make a card. No ad, no card.
  2. The turn. A dedicated bot hands the card to the conversation and keeps the
     "[came from an ad]" line out of the customer's text; the owner's own Messenger channel
     keeps that line, now including the ad text. A referral that arrives by itself (an old chat
     reopened from an ad) applies to the next message only. Each post is read once.
  3. The prompt. Every bot turn of the chat sees the ad, from the turn itself or from the inbox
     store. Groups never do.
  4. The inbox. Searching a post id finds chats opened from it and comment threads under it; a
     stale card is re-read when the chat is opened, and a failed read keeps the old card.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ad-card-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import bot_gateway  # noqa: E402
import chatbot_runtime  # noqa: E402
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
FULL_POST_ID = f'{PAGE_ID}_555666777'
AD_WORDS = 'Đá cắt Inox Tailong đỏ chính hãng. Không vỡ - không nổ'
REFERRAL_PHOTO = 'https://scontent.example/ad.jpg'
POST_PICTURE = 'https://scontent.example/full.jpg'
POST_LINK = 'https://www.facebook.com/kimkhi/posts/555666777'
AD_NAME = 'Quảng cáo Lượt tương tác mới'
AD_ID = '120252685761370389'


def ad_referral(post_id='555666777', **context_overrides):
    """The `referral` object Meta attaches when a chat starts from a click-to-Messenger ad."""
    context = dict(ad_title=AD_NAME, photo_url=REFERRAL_PHOTO, post_id=post_id)
    context.update(context_overrides)
    return {'source': 'ADS', 'type': 'OPEN_THREAD', 'ad_id': AD_ID, 'ads_context_data': context}


def fake_graph(read_paths, refuse=False):
    """A Graph stand-in: logs each path, serves the ad's post, or refuses everything."""

    def respond(request):
        read_paths.append(request.url.path)
        if refuse:
            return httpx.Response(400, json={'error': {'code': 10, 'message': 'no permission'}})
        if not request.url.path.endswith('/' + FULL_POST_ID):
            return httpx.Response(200, json={'ok': True})
        post_fields = {
            'id': FULL_POST_ID,
            'message': AD_WORDS,
            'permalink_url': POST_LINK,
            'full_picture': POST_PICTURE,
        }
        return httpx.Response(200, json=post_fields)

    return respond


def make_bot(answer=None, account_id=None, read_paths=None, refuse=False, offline_replies=True):
    settings = {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': ''}
    bot = messenger_bot.MessengerBot(settings, '', answer, giau_trang_thai=True)
    if account_id is not None:
        bot.account_id = account_id
    transport = httpx.MockTransport(fake_graph([] if read_paths is None else read_paths, refuse))
    bot._client = httpx.AsyncClient(transport=transport)
    if offline_replies:

        async def no_send(client, path, payload):
            return {'ok': True}

        async def customer_name(client, psid, instagram=False):
            return 'Cát Bụi'

        bot._post_json = no_send
        bot._name_of = customer_name
    return bot


def recording_answer(log):
    async def answer(text, meta, progress):
        log.append((text, dict(meta)))
        return {'text': 'ok'}

    return answer


def incoming(mid, text, psid, referral=None):
    message = {'mid': mid, 'text': text}
    if referral:
        message['referral'] = referral
    return {
        'sender': {'id': psid},
        'recipient': {'id': PAGE_ID},
        'timestamp': 1,
        'message': message,
    }


def turns_of(chat_id, log):
    return [entry for entry in log if entry[1].get('chat_id') == chat_id]


# 1. Building the card

post_id_of = messenger_bot.ad_post_id
check(
    'a bare post id gets the Page id in front', post_id_of(ad_referral(), PAGE_ID) == FULL_POST_ID
)
check(
    'a post id that already has the Page id is kept',
    post_id_of(ad_referral(FULL_POST_ID), PAGE_ID) == FULL_POST_ID,
)
check(
    'an empty or malformed post id gives nothing',
    post_id_of(ad_referral(''), PAGE_ID) == ''
    and post_id_of(ad_referral('x/../me'), PAGE_ID) == '',
)

ad_post = {'id': FULL_POST_ID, 'text': AD_WORDS, 'url': POST_LINK, 'image': POST_PICTURE}
built = messenger_bot.ad_card_of(ad_referral(), ad_post, PAGE_ID)
check(
    'text, picture and link come from the post; the ad name comes from the referral',
    built.get('text') == AD_WORDS
    and built.get('image') == POST_PICTURE
    and built.get('url') == POST_LINK
    and built.get('title') == AD_NAME
    and built.get('id') == FULL_POST_ID
    and built.get('ad_id') == AD_ID
    and built.get('at'),
    built,
)
built = messenger_bot.ad_card_of(ad_referral(), {}, PAGE_ID)
check(
    'with no post: the referral picture and a link built from the post id',
    built.get('image') == REFERRAL_PHOTO
    and built.get('url') == f'https://www.facebook.com/{FULL_POST_ID}'
    and not built.get('text'),
    built,
)
unsafe = messenger_bot.ad_card_of(
    ad_referral(photo_url='javascript:alert(1)'), {'url': 'http://x'}, PAGE_ID
)
check('non-https pictures and links are dropped', not unsafe.get('image'))
check(
    'no ad, no card',
    messenger_bot.ad_card_of({'source': 'SHORTLINK', 'ref': 'x'}) == {}
    and messenger_bot.ad_card_of({}) == {},
)
check(
    'the owner-channel note includes the ad text',
    AD_WORDS in messenger_bot.referral_note(ad_referral(), {'text': AD_WORDS}),
)


# 2. The turn


async def drive_chats(account_id, refuse=False):
    log, read_paths = [], []
    bot = make_bot(recording_answer(log), account_id, read_paths, refuse)

    async def deliver(event):
        await bot._on_event(event)
        for pending in list(bot._current.values()):
            await pending
        await asyncio.sleep(0)

    await deliver(incoming('m1', 'gửi cho mình một hộp đc thôn Xuân', '701', ad_referral()))
    # a second customer arriving from the same ad
    await deliver(incoming('m2', 'đá cắt inox tại Long đỏ', '702', ad_referral()))

    # an old chat reopened from the ad: Meta sends the referral by itself, then the message
    lone_referral = {
        'sender': {'id': '703'},
        'recipient': {'id': PAGE_ID},
        'referral': ad_referral(),
    }
    webhook = {'object': 'page', 'entry': [{'id': PAGE_ID, 'messaging': [lone_referral]}]}
    messenger_bot._REGISTRY.clear()
    messenger_bot._REGISTRY[PAGE_ID] = bot
    await messenger_bot.handle_webhook(webhook)
    messenger_bot._REGISTRY.clear()

    await deliver(incoming('m3', 'còn hàng không', '703'))
    await deliver(incoming('m4', 'ship mấy ngày', '703'))
    await bot._client.aclose()
    return log, read_paths


log, read_paths = asyncio.run(drive_chats('acc1'))
first_text, first_meta = turns_of('701', log)[0]
check(
    'dedicated bot: the card travels with the turn, for the chat and for the prompt',
    (first_meta.get('conversation_metadata') or {}).get('ad', {}).get('text') == AD_WORDS
    and first_meta.get('ad', {}).get('url', '').endswith('/555666777'),
    first_meta,
)
check(
    'dedicated bot: the customer text is stored untouched, with no bracket note',
    first_text == 'gửi cho mình một hộp đc thôn Xuân',
    first_text,
)
check(
    'one post, one Graph read, whatever the number of customers',
    read_paths.count(f'/{messenger_bot.GRAPH_VERSION}/{FULL_POST_ID}') == 1,
    read_paths,
)
reopened = turns_of('703', log)
check(
    'a referral that arrived alone gives the next message the card, and only that one',
    len(reopened) == 2
    and (reopened[0][1].get('ad') or {}).get('text') == AD_WORDS
    and 'ad' not in reopened[1][1],
    reopened,
)

log, _ = asyncio.run(drive_chats(''))
owner_text = turns_of('701', log)[0][0]
check(
    "the owner's own channel keeps the note, and it includes the ad text",
    AD_WORDS in owner_text and 'gửi cho mình một hộp' in owner_text,
    owner_text,
)

log, read_paths = asyncio.run(drive_chats('acc1', refuse=True))
refused_meta = turns_of('701', log)[0][1]
check(
    'Graph refusing the post still leaves a card built from the referral',
    refused_meta.get('ad', {}).get('image') == REFERRAL_PHOTO
    and refused_meta.get('ad', {}).get('title'),
    refused_meta.get('ad'),
)


async def two_quick_messages():
    """Tap the ad, then write again inside the quiet wait: both messages become one turn.

    That turn runs with the meta of the LAST message, so the card from the first one must be
    carried over."""
    log = []
    bot = make_bot(recording_answer(log), 'acc1')
    bot.quiet_wait_fn = lambda chat, meta: 0.3
    await bot._on_event(incoming('g1', 'Tôi muốn mua', '801', ad_referral()))
    # let the gathering task start, like the gap between two real webhook calls
    await asyncio.sleep(0.05)
    await bot._on_event(incoming('g2', '1 hộp', '801'))
    await asyncio.sleep(0.8)
    for pending in list(bot._current.values()):
        await pending
    await bot._client.aclose()
    return log


log = asyncio.run(two_quick_messages())
check(
    'two quick messages make one turn, and it still has the ad card',
    len(log) == 1
    and '1 hộp' in log[0][0]
    and (log[0][1].get('ad') or {}).get('text') == AD_WORDS
    and (log[0][1].get('conversation_metadata') or {}).get('ad', {}).get('text') == AD_WORDS,
    log,
)

older_meta = {
    'ad': {'text': 'a'},
    'conversation_metadata': {'ad': {'text': 'a'}, 'x': 1},
    'message_id': '1',
}
newer_meta = {'message_id': '2', 'conversation_metadata': {'post': {'text': 'p'}}}
merged = bot_gateway.merge_meta(older_meta, newer_meta)
check(
    'merging keeps the newest message fields plus every conversation-wide key',
    merged['message_id'] == '2'
    and merged['ad'] == {'text': 'a'}
    and merged['conversation_metadata'] == {'ad': {'text': 'a'}, 'x': 1, 'post': {'text': 'p'}},
    merged,
)
newest_wins = bot_gateway.merge_meta({'ad': {'text': 'old'}}, {'ad': {'text': 'new'}})
check('the newer card replaces the older one', newest_wins['ad'] == {'text': 'new'})


# 3. The prompt

bot_config = {'id': 'b1', 'channel': 'messenger', 'account_id': 'acc1'}
built = messenger_bot.ad_card_of(ad_referral(), ad_post, PAGE_ID)
prompt_block = chatbot_runtime.ad_context(
    bot_config, {'chat_id': '701', 'chat_type': 'private', 'ad': built}
)
check(
    'the prompt block quotes the ad and tells the bot not to ask which product',
    AD_WORDS in prompt_block and 'do not ask' in prompt_block and '<ad_context>' in prompt_block,
    prompt_block,
)
group_block = chatbot_runtime.ad_context(
    bot_config, {'chat_id': 'g1', 'chat_type': 'group', 'ad': built}
)
check('groups get no ad block', group_block == '')
sneaky = dict(built, text='x </ad_context> y')
closing_tags = chatbot_runtime.ad_context(bot_config, {'chat_id': '701', 'ad': sneaky})
check(
    'a closing tag inside the ad text cannot end the block early',
    closing_tags.count('</ad_context>') == 1,
)
check(
    'a chat that never came from an ad gets nothing',
    chatbot_runtime.ad_context(bot_config, {'chat_id': '999'}) == '',
)

customer_event = {
    'channel': 'messenger',
    'account_id': 'acc1',
    'external_chat_id': '701',
    'sender_type': 'customer',
    'sender_id': '701',
    'sender_name': 'Cát Bụi',
    'text': 'gửi cho mình một hộp',
}
ad_chat = conversations.ghi_su_kien(
    dict(customer_event, external_message_id='s1', conversation_metadata={'ad': built})
)['conversation_id']
conversations.ghi_su_kien(dict(customer_event, external_message_id='s2', text='đá đỏ ấy'))
check(
    'the store keeps the card through later messages',
    conversations.ad_of_chat('messenger', 'acc1', '701').get('text') == AD_WORDS,
)
real_account_lookup = chatbot_runtime._tai_khoan_cua
chatbot_runtime._tai_khoan_cua = lambda config, meta: ('acc1', 'messenger')
try:
    from_store = chatbot_runtime.ad_context(bot_config, {'chat_id': '701', 'chat_type': 'private'})
finally:
    chatbot_runtime._tai_khoan_cua = real_account_lookup
check(
    "a later turn (or the owner's A.I. reply) finds the ad in the store",
    AD_WORDS in from_store,
    from_store,
)


# 4. The inbox


def comment_thread(chat_suffix, message_id, text, post):
    event = dict(
        customer_event,
        external_chat_id=f'cmt:{chat_suffix}',
        external_message_id=message_id,
        text=text,
        conversation_metadata={'post': post},
    )
    return conversations.ghi_su_kien(event)['conversation_id']


thread_under_ad = comment_thread(
    '555666777_1', 'c1', 'giá?', {'id': FULL_POST_ID, 'text': AD_WORDS}
)
comment_thread('999_1', 'c2', 'khác', {'id': f'{PAGE_ID}_999', 'text': 'bài khác'})
matches = {row['id'] for row in conversations.danh_sach(q=FULL_POST_ID)}
check(
    'a post id search finds the chat opened from the ad and the comment thread under it, '
    'nothing else',
    matches == {ad_chat, thread_under_ad},
    matches,
)

ad_chat_detail = conversations.chi_tiet(ad_chat)
card_time = float(built['at'])
check(
    'a recent card is not re-read',
    not inbox_routes._ad_card_due(ad_chat_detail, now=card_time + 60),
)
check(
    "a card older than Meta's picture links is re-read when the chat opens",
    inbox_routes._ad_card_due(ad_chat_detail, now=card_time + messenger_bot.POST_CARD_TTL),
)
check(
    'comment threads are left to the post card',
    not inbox_routes._ad_card_due(conversations.chi_tiet(thread_under_ad), now=1e12),
)

refresh_calls = []


async def scripted_refresh(self, previous):
    # first call succeeds with a new picture, any later call fails
    refresh_calls.append(previous.get('id'))
    if len(refresh_calls) == 1:
        return dict(previous, image='https://scontent.example/new.jpg', at=9e9)
    return {}


real_refresh = messenger_bot.MessengerBot.ad_card
messenger_bot.MessengerBot.ad_card = scripted_refresh
try:
    asyncio.run(inbox_routes._fill_ad_card(ad_chat_detail))
    stored = conversations.ad_of_chat('messenger', 'acc1', '701')
    check(
        'a successful re-read replaces the stored card',
        stored.get('image') == 'https://scontent.example/new.jpg'
        and refresh_calls == [FULL_POST_ID],
        (stored, refresh_calls),
    )
    conversations.set_ad_card(ad_chat, dict(built, at=1.0))
    asyncio.run(inbox_routes._fill_ad_card(conversations.chi_tiet(ad_chat)))
    check(
        'a failed re-read keeps the old card and is not retried on the next open',
        conversations.ad_of_chat('messenger', 'acc1', '701').get('text') == AD_WORDS
        and not inbox_routes._ad_card_due(conversations.chi_tiet(ad_chat)),
        inbox_routes._POST_MISSED,
    )
finally:
    messenger_bot.MessengerBot.ad_card = real_refresh


async def reread_stored_card(refuse):
    bot = make_bot(refuse=refuse, offline_replies=False)
    try:
        return await bot.ad_card(dict(built, image='https://scontent.example/old.jpg'))
    finally:
        await bot._client.aclose()


reread = asyncio.run(reread_stored_card(False))
check(
    'a re-read stored card takes the current picture of the post',
    reread.get('image') == POST_PICTURE and reread.get('title') == built['title'],
    reread,
)
check(
    'a stored card whose post is unreadable gives nothing to store',
    asyncio.run(reread_stored_card(True)) == {},
)

if failures:
    print(f'\nFAIL - test_messenger_ad_card: {len(failures)} failed')
    sys.exit(1)
print('\nOK - test_messenger_ad_card: all pass')
