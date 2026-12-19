"""Messenger: signing in with Facebook, and Page comments landing in the inbox.

    python tests/run.py messenger_comments

Graph is faked, nothing leaves the machine. Ordered by how much a break would hurt:

  1. Comment threads look like Pancake's: a top-level comment starts the conversation
     `cmt:<comment id>`, replies under it join that conversation, and comments written by the
     Page itself (every reply Naota posts) are ignored so the bot never answers itself.
  2. Sending into a comment conversation posts a reply under the top-level comment, never a
     Messenger message, and never shows typing.
  3. Comment modes: "reply" runs a bot turn that knows the comment is public, "inbox" only
     records it, "off" drops it. In inbox mode the answer function records and says nothing.
  4. `feed` is optional: if Meta refuses it, the Page is still subscribed for messages.
  5. Facebook login: bad input is refused before any call, a wrong App secret is refused, the
     login URL carries redirect, state and scopes, the callback turns the code into a Page list,
     and no token ever reaches anything the dashboard reads.
  6. Routes: callback and privacy page are public, finish saves each ticked Page with its
     comment mode, and the comment mode can be changed later.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import asyncio
import json
import os
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-cmt-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import messenger_bot  # noqa: E402
import messenger_oauth  # noqa: E402
import messenger_setup  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(f'{"ok   " if passed else "FAIL "}{label}{"" if passed else f"  [{detail}]"}')
    if not passed:
        failures.append(label)


PAGE_ID = '1234567890123'
PAGE_SECRET = 'c' * 32
PAGE_TOKEN = 'EAA' + 't' * 60
POST_ID = f'{PAGE_ID}_555'
TOP_COMMENT = '555_100'
REPLY_COMMENT = '555_101'
SECOND_PAGE = '222333444555'


def page_settings():
    return {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': PAGE_SECRET}


def feed_change(
    comment_id, parent_id, text='Giá bao nhiêu shop?', author='777', verb='add', item='comment'
):
    """One entry of a `feed` webhook, the way Meta sends a new comment."""
    value = {
        'item': item,
        'verb': verb,
        'comment_id': comment_id,
        'post_id': POST_ID,
        'parent_id': parent_id,
        'message': text,
        'from': {'id': author, 'name': 'Chị Lan'},
    }
    return {'field': 'feed', 'value': value}


def as_event(change_entry, page=PAGE_ID):
    return messenger_bot.comment_event(change_entry['value'], page)


# 1. Comment threads

top_event = as_event(feed_change(TOP_COMMENT, POST_ID))
reply_event = as_event(feed_change(REPLY_COMMENT, TOP_COMMENT))
check(
    'a top-level comment starts its own thread',
    top_event and top_event['root_id'] == TOP_COMMENT,
    top_event,
)
check(
    'a reply joins the thread of the comment above it',
    reply_event and reply_event['root_id'] == TOP_COMMENT,
    reply_event,
)

# Photo posts: Meta sends `parent_id` as `<photo>_<object>` but `post_id` as `<page>_<object>`,
# so even a top-level comment never matched its post. Answers went out as fresh comments on the
# photo, and all the photo's commenters ended up in one shared thread.
PHOTO_PAGE_ID = '1589144664707632'
PHOTO_OBJECT = '1655417483054401'
PHOTO_PARENT = f'3751790248267239_{PHOTO_OBJECT}'


def photo_comment(comment_id, parent_id):
    value = {
        'item': 'comment',
        'verb': 'add',
        'comment_id': comment_id,
        'post_id': f'{PHOTO_PAGE_ID}_{PHOTO_OBJECT}',
        'parent_id': parent_id,
        'message': 'Còn size M không?',
        'from': {'id': '9', 'name': 'Khách'},
    }
    return messenger_bot.comment_event(value, PHOTO_PAGE_ID)


first_on_photo = photo_comment(f'{PHOTO_OBJECT}_111', PHOTO_PARENT)
second_on_photo = photo_comment(f'{PHOTO_OBJECT}_333', PHOTO_PARENT)
reply_on_photo = photo_comment(f'{PHOTO_OBJECT}_222', f'{PHOTO_OBJECT}_111')
check(
    'a top-level comment on a photo starts its own thread',
    first_on_photo and first_on_photo['root_id'] == f'{PHOTO_OBJECT}_111',
    first_on_photo,
)
check(
    'two commenters on the same photo get separate threads',
    second_on_photo and second_on_photo['root_id'] == f'{PHOTO_OBJECT}_333',
    second_on_photo,
)
check(
    'a reply under a photo comment joins that comment thread',
    reply_on_photo and reply_on_photo['root_id'] == f'{PHOTO_OBJECT}_111',
    reply_on_photo,
)
check(
    'the post card of a photo thread points at the photo post',
    messenger_bot.post_id_of_comment(first_on_photo['root_id'], PHOTO_PAGE_ID)
    == f'{PHOTO_PAGE_ID}_{PHOTO_OBJECT}',
)
check('a comment with no parent is top-level', messenger_bot.is_top_level_comment('', POST_ID))
check(
    "a parent equal to the post's bare object id (videos) is also top-level",
    messenger_bot.is_top_level_comment(PHOTO_OBJECT, f'{PHOTO_PAGE_ID}_{PHOTO_OBJECT}'),
)
check(
    "the Page's own comment (a reply Naota posted) is ignored",
    as_event(feed_change('555_102', TOP_COMMENT, author=PAGE_ID)) is None,
)
check(
    'edited comments are ignored',
    as_event(feed_change(TOP_COMMENT, POST_ID, verb='edited')) is None,
)
check(
    'reactions and posts are ignored',
    as_event(feed_change(TOP_COMMENT, POST_ID, item='reaction')) is None,
)
check(
    'comment conversations are recognised by their prefix',
    messenger_bot.is_comment_chat('cmt:1') and not messenger_bot.is_comment_chat('555'),
)


async def route_feed_webhook():
    delivered = []

    class RecordingBot:
        async def _safe_comment(self, comment):
            delivered.append(comment)

        async def _safe_event(self, event):
            delivered.append(('msg', event))

    ours = {
        'id': PAGE_ID,
        'changes': [
            feed_change(TOP_COMMENT, POST_ID),
            feed_change('x', POST_ID, verb='remove'),
            {'field': 'ratings', 'value': {}},
        ],
    }
    someone_else = {'id': '999', 'changes': [feed_change(TOP_COMMENT, POST_ID)]}
    messenger_bot._REGISTRY.clear()
    messenger_bot._REGISTRY[PAGE_ID] = RecordingBot()
    handled = await messenger_bot.handle_webhook({'object': 'page', 'entry': [ours, someone_else]})
    await asyncio.sleep(0)
    messenger_bot._REGISTRY.clear()
    return handled, delivered


handled, delivered = asyncio.run(route_feed_webhook())
check(
    "only feed changes of a known Page reach that Page's bot",
    handled == 1 and len(delivered) == 1 and delivered[0]['comment_id'] == TOP_COMMENT,
    (handled, delivered),
)


# 2 and 3. A bot turn on a comment, per mode

BOT_REPLY = '**Dạ** 150k ạ, chị nhắn Page để em tư vấn thêm nhé.'


async def comment_turn(mode, event):
    posted, answered = [], {}

    async def answer(text, meta, progress):
        answered.update(text=text, meta=dict(meta or {}))
        return {'text': BOT_REPLY}

    bot = messenger_bot.MessengerBot(page_settings(), '', answer, giau_trang_thai=True)

    async def record_post(client, path, payload):
        posted.append((path, payload))
        return {'ok': True, 'id': '555_900'}

    async def known_post_card(client, chat, post_id='', permalink=''):
        return {
            'id': post_id,
            'url': 'https://www.facebook.com/p/1',
            'text': 'Áo thun cotton mùa hè, giảm 20% hôm nay',
        }

    async def tag_rendered(client, path, params):
        # the app has Page Mentioning, so Meta turned @[777] into a real tag
        tags = [{'id': '777', 'name': 'Chị Lan'}]
        return {'message': 'Chị Lan Dạ 150k ạ', 'message_tags': tags}, ''

    bot._post_json = record_post
    bot._graph_read = tag_rendered
    bot._post_card = known_post_card
    real_mode = messenger_bot.comment_mode
    messenger_bot.comment_mode = lambda account_id: mode
    try:
        await bot._on_comment(event)
        await bot._on_comment(event)  # Meta delivers the same webhook twice
        for pending in list(bot._current.values()):
            await pending
        await asyncio.sleep(0)
    finally:
        messenger_bot.comment_mode = real_mode
        if bot._client:
            await bot._client.aclose()
    return posted, answered


posted, answered = asyncio.run(comment_turn('reply', reply_event))
turn_meta = answered.get('meta') or {}
opening_note = turn_meta.get('ghi_chu_dau', '')
check(
    "reply mode: the bot receives the comment text inside the thread's conversation",
    answered.get('text') == 'Giá bao nhiêu shop?'
    and turn_meta.get('chat_id') == 'cmt:' + TOP_COMMENT
    and turn_meta.get('comment')
    and turn_meta.get('user_name') == 'Chị Lan'
    and turn_meta.get('message_id') == REPLY_COMMENT,
    answered,
)
check(
    'reply mode: the model hears the reply is public, and the inbox title names the post',
    'PUBLIC COMMENT' in opening_note and 'Áo thun' in turn_meta.get('chat_title', ''),
    turn_meta,
)
check(
    'reply mode: the model hears it cannot DM the commenter, so it never claims it did',
    'cannot send them a private message' in opening_note
    and 'never say you have messaged' in opening_note,
    turn_meta.get('ghi_chu_dau'),
)
# the public answer opens with the tag, the rest is plain text, and it is sent exactly once
expected_post = (
    f'{TOP_COMMENT}/comments',
    {'message': '@[777] Dạ 150k ạ, chị nhắn Page để em tư vấn thêm nhé.'},
)
check(
    'reply mode: one plain-text answer under the top-level comment, tagging the commenter',
    posted == [expected_post],
    posted,
)
check(
    'reply mode: no seen marker or typing indicator on a comment',
    not any(payload.get('sender_action') for _, payload in posted),
    posted,
)

posted, answered = asyncio.run(comment_turn('inbox', top_event))
check(
    'inbox mode: handed to the answer function as log-only, nothing posted',
    (answered.get('meta') or {}).get('log_only') and not posted,
    (answered, posted),
)
posted, answered = asyncio.run(comment_turn('off', top_event))
check(
    'off mode: nothing recorded and nothing posted',
    not answered and not posted,
    (answered, posted),
)


async def type_reply_in_inbox():
    requests = []

    def graph(request):
        requests.append((request.method, request.url.path, json.loads(request.content or b'{}')))
        return httpx.Response(200, json={'id': '555_901'})

    bot = messenger_bot.MessengerBot(page_settings(), '', None)
    real_client = httpx.AsyncClient

    class FakedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs['transport'] = httpx.MockTransport(graph)
            super().__init__(*args, **kwargs)

    httpx.AsyncClient = FakedClient
    try:
        outcome = await bot.send_text('cmt:' + TOP_COMMENT, 'Dạ em gửi chị bảng giá ạ')
    finally:
        httpx.AsyncClient = real_client
    return outcome, requests


outcome, requests = asyncio.run(type_reply_in_inbox())
check(
    'a reply typed in the inbox is posted under the comment',
    outcome == (True, '')
    and requests
    and requests[0][1].endswith(f'/{TOP_COMMENT}/comments')
    and requests[0][2] == {'message': 'Dạ em gửi chị bảng giá ạ'},
    (outcome, requests),
)


async def send_pdf_to_comment():
    bot = messenger_bot.MessengerBot(page_settings(), '', None)
    price_list = os.path.join(os.environ['NAOTA_STATE_DIR'], 'bang-gia.pdf')
    with open(price_list, 'wb') as handle:
        handle.write(b'%PDF-1.4')
    return await bot.send_file(price_list, '', chat='cmt:' + TOP_COMMENT)


sent, reason = asyncio.run(send_pdf_to_comment())
check(
    'a file that is not a picture is refused for a comment, with a reason',
    not sent and reason,
    (sent, reason),
)


# 4. Subscribing: `feed` may be refused

MESSAGE_FIELDS = 'messages,messaging_postbacks,message_echoes,messaging_referrals,standby'


async def subscribe(refuse_feed):
    asked_fields = []

    def graph(request):
        fields = dict(request.url.params).get('subscribed_fields', '')
        asked_fields.append(fields)
        if refuse_feed and 'feed' in fields:
            refusal = {'error': {'code': 200, 'message': 'needs pages_read_user_content'}}
            return httpx.Response(200, json=refusal)
        return httpx.Response(200, json={'success': True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as client:
        return await messenger_bot.subscribe_page(client, PAGE_ID, PAGE_TOKEN), asked_fields


outcome, asked_fields = asyncio.run(subscribe(False))
check(
    'subscribing asks for messages, postbacks, echoes, referrals, standby and feed',
    outcome == {'ok': True, 'feed': True} and asked_fields == [MESSAGE_FIELDS + ',feed'],
    (outcome, asked_fields),
)
outcome, asked_fields = asyncio.run(subscribe(True))
check(
    'feed refused: the Page stays subscribed for messages',
    outcome.get('ok') and outcome.get('feed') is False and asked_fields[-1] == MESSAGE_FIELDS,
    (outcome, asked_fields),
)

row = messenger_setup.comments_item(['pages_messaging'], ['messages'])
check(
    'the comments row warns (never red) and names what is missing',
    row['ok'] is None and 'pages_manage_engagement' in row['detail'] and 'feed' in row['detail'],
    row,
)
row = messenger_setup.comments_item(list(messenger_setup.COMMENT_SCOPES), ['messages', 'feed'])
check('the comments row is green with the permissions and feed', row['ok'] is True, row)
# the same login also publishes posts (the Facebook Pages tools reuse this connection)
check('the login asks for permission to post', 'pages_manage_posts' in messenger_oauth.SCOPES)
check(
    'the posting row warns without pages_manage_posts and is green with it',
    messenger_setup.posts_item(['pages_messaging'])['ok'] is None
    and messenger_setup.posts_item(['pages_manage_posts'])['ok'] is True,
)
# post insights are opt-in, so their row can only warn
check(
    'read_insights is not among the permissions always asked for',
    'read_insights' not in messenger_oauth.SCOPES
    and messenger_oauth.INSIGHTS_SCOPES == ('read_insights',),
)
missing_insights = messenger_setup.insights_item(['pages_messaging'])
check(
    'the insights row warns without read_insights and is green with it',
    missing_insights['ok'] is None
    and missing_insights['detail'] == 'read_insights'
    and messenger_setup.insights_item(['read_insights'])['ok'] is True,
)


# 5. Facebook login

APP_ID = '987654321098765'
APP_SECRET = 'd' * 32
REDIRECT = 'https://naota.example.com/messenger/oauth/callback'
SHORT_USER_TOKEN = 'EAAshort' + 's' * 50
LONG_USER_TOKEN = 'EAAlong' + 'l' * 50


def graph_error(status, code, message):
    return httpx.Response(status, json={'error': {'code': code, 'message': message}})


def facebook(request):
    """Graph as the login flow sees it: app check, code exchange, long-lived exchange, Pages."""
    path = request.url.path.split('/', 2)[-1]
    params = dict(request.url.params)
    if path == APP_ID:
        if params.get('access_token') != f'{APP_ID}|{APP_SECRET}':
            return graph_error(400, 190, 'Invalid OAuth access token')
        return httpx.Response(200, json={'id': APP_ID, 'name': 'Shop App'})
    if path == 'oauth/access_token':
        good_code = (
            params.get('code') == 'good'
            and params.get('redirect_uri') == REDIRECT
            and params.get('client_secret') == APP_SECRET
        )
        if good_code:
            return httpx.Response(200, json={'access_token': SHORT_USER_TOKEN})
        if params.get('fb_exchange_token') == SHORT_USER_TOKEN:
            return httpx.Response(200, json={'access_token': LONG_USER_TOKEN})
        return graph_error(400, 100, 'Invalid verification code')
    if path == 'me/accounts':
        if params.get('access_token') != LONG_USER_TOKEN or not params.get('appsecret_proof'):
            return graph_error(400, 190, 'bad')
        pages = [
            {
                'id': PAGE_ID,
                'name': 'Shop Áo',
                'access_token': 'EAApage' + 'p' * 50,
                'picture': {'data': {'url': 'https://x/p.jpg'}},
            },
            {'id': SECOND_PAGE, 'name': 'Shop Giày', 'access_token': 'EAApage2' + 'q' * 50},
        ]
        return httpx.Response(200, json={'data': pages})
    return httpx.Response(404, json={'error': {'message': 'unexpected ' + path}})


def no_long_lived(request):
    """Meta gives the short-lived token but refuses to extend it."""
    extending = dict(request.url.params).get('fb_exchange_token')
    if request.url.path.endswith('oauth/access_token') and extending:
        return graph_error(400, 1, 'Error validating client secret.')
    return facebook(request)


def against(handler, call):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await call(client)

    return asyncio.run(go())


def start_login(app_id=APP_ID, secret=APP_SECRET, redirect=REDIRECT, **options):
    return against(
        facebook,
        lambda client: messenger_oauth.start(app_id, secret, redirect, client=client, **options),
    )


def login_query(login):
    return parse_qs(urlparse(login.get('url', '')).query)


refused = start_login(app_id='abc')
check(
    'start refuses an App ID that is not numeric',
    not refused['ok'] and refused['error'],
    refused,
)
refused = start_login(secret='short')
check('start refuses an App secret that is too short', not refused['ok'], refused)
refused = start_login(redirect='http://1.2.3.4:8000/messenger/oauth/callback')
check(
    'start refuses plain HTTP, Meta requires an HTTPS redirect',
    not refused['ok'] and 'HTTPS' in refused['error'],
    refused,
)
refused = start_login(secret='e' * 32)
check(
    'start refuses an App secret belonging to another app',
    not refused['ok'] and 'App secret' in refused['error'],
    refused,
)
login = start_login(brain='shop')
query = login_query(login)
check(
    'start returns the Facebook login URL with redirect, state and scopes',
    login['ok']
    and urlparse(login['url']).netloc == 'www.facebook.com'
    and query.get('client_id') == [APP_ID]
    and query.get('redirect_uri') == [REDIRECT]
    and query.get('state') == [login['state']]
    and 'pages_messaging' in query['scope'][0]
    and 'pages_manage_engagement' in query['scope'][0],
    login,
)
state = login['state']
check(
    'the login is pending until the callback',
    messenger_oauth.result(state)['status'] == 'pending',
)
check(
    'read_insights is only asked for when ticked',
    'read_insights' not in query['scope'][0].split(','),
    query['scope'],
)
with_insights = start_login(insights=True)
insights_query = login_query(with_insights)
check(
    'ticked: start adds read_insights on top of the Page permissions',
    with_insights['ok']
    and 'read_insights' in insights_query['scope'][0].split(',')
    and 'pages_messaging' in insights_query['scope'][0]
    and messenger_oauth._pending[with_insights['state']]['insights'] is True,
    insights_query,
)

finished = against(facebook, lambda client: messenger_oauth.callback(state, 'bad', client=client))
check(
    'a bad code is an error, and result() says so too',
    not finished['ok'] and messenger_oauth.result(state)['status'] == 'error',
    finished,
)

state = start_login()['state']
finished = against(facebook, lambda client: messenger_oauth.callback(state, 'good', client=client))
ready = messenger_oauth.result(state)
check(
    'the callback lists the Pages this person manages',
    finished['ok']
    and ready['status'] == 'ready'
    and [page['id'] for page in ready['pages']] == [PAGE_ID, SECOND_PAGE]
    and ready['pages'][0]['picture'] == 'https://x/p.jpg',
    ready,
)
visible = json.dumps(ready) + json.dumps(finished)
hidden_values = (SHORT_USER_TOKEN, LONG_USER_TOKEN, APP_SECRET, 'EAApage')
check(
    'nothing the dashboard reads holds a token or a secret',
    all(value not in visible for value in hidden_values),
    visible[:200],
)
check(
    'take() gives the long-lived user token to the server side only',
    messenger_oauth.take(state).get('user_token') == LONG_USER_TOKEN,
)

short_only = start_login()
failed_extend = against(
    no_long_lived,
    lambda client: messenger_oauth.callback(short_only['state'], 'good', client=client),
)
check(
    'if the long-lived exchange is refused, the login fails instead of keeping a 1-2 hour token',
    not failed_extend['ok']
    and messenger_oauth.result(short_only['state'])['status'] == 'error'
    and not messenger_oauth.take(short_only['state']),
    failed_extend,
)

cancelled_login = start_login()
cancelled = asyncio.run(
    messenger_oauth.callback(cancelled_login['state'], '', 'access_denied', 'Permissions error')
)
check(
    'cancelling on Facebook is reported',
    not cancelled['ok'] and messenger_oauth.result(cancelled_login['state'])['status'] == 'error',
    cancelled,
)
check('an unknown state reads as expired', messenger_oauth.result('nope')['status'] == 'expired')
check(
    'take() gives nothing for a login that is not ready',
    messenger_oauth.take(cancelled_login['state']) == {},
)
messenger_oauth._purge(now=10**12)
check('logins expire', messenger_oauth.result(state)['status'] == 'expired')

privacy = messenger_oauth.privacy_html('Shop OS', ['Shop <Áo>'])
check(
    'privacy page: two languages, how to delete data, names escaped',
    'Chính sách quyền riêng tư' in privacy
    and 'Privacy policy' in privacy
    and 'delete my data' in privacy
    and 'Shop &lt;Áo&gt;' in privacy
    and '<Áo>' not in privacy,
)


# 3b. The chatbot answer function: a log-only turn records and stays quiet

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402

recorded = []
saved_hooks = (
    chatbot_store.get_bot,
    chatbot_store.ap_ngoai_le,
    chatbot_runtime.record_customer_message,
)
chatbot_store.get_bot = lambda bot_id: {'id': bot_id, 'name': 'Bot', 'brain': 'x'}
chatbot_store.ap_ngoai_le = lambda config, meta: config
chatbot_runtime.record_customer_message = lambda config, meta, text: recorded.append(
    (meta.get('chat_id'), text)
)
try:
    answer_fn = chatbot_runtime._make_answer_fn('b1')
    log_only_meta = {'chat_id': 'cmt:1', 'log_only': True}
    reply = asyncio.run(answer_fn('Còn size M không?', log_only_meta, None))
finally:
    (
        chatbot_store.get_bot,
        chatbot_store.ap_ngoai_le,
        chatbot_runtime.record_customer_message,
    ) = saved_hooks
check(
    'a log-only turn records the comment and stays silent',
    reply.get('im_lang') and recorded == [('cmt:1', 'Còn size M không?')],
    (reply, recorded),
)

inbox_chat = {
    'channel': 'messenger',
    'channel_account_id': 'messenger:acc1',
    'external_chat_id': 'cmt:' + TOP_COMMENT,
    'chat_type': 'private',
}
last_message = {
    'sender_id': '777',
    'sender_name': 'Chị Lan',
    'external_message_id': REPLY_COMMENT,
}
manual = chatbot_runtime.manual_meta(inbox_chat, last_message)
check(
    'asking the bot from the inbox about a comment tells the model it is public',
    'PUBLIC COMMENT' in manual.get('ghi_chu_dau', ''),
    manual,
)


# 6. Routes

import channel_accounts  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# the owner's HTTPS proxy on a VPS: requests hit localhost carrying forwarded headers
client = TestClient(
    main.app,
    base_url='http://localhost',
    headers={'x-forwarded-proto': 'https', 'x-forwarded-host': 'naota.example.com'},
)
public_paths = main._AUTH_PUBLIC_EXACT
check(
    'the callback and the privacy page are public',
    '/messenger/oauth/callback' in public_paths and '/messenger/privacy' in public_paths,
)
page = client.get('/messenger/privacy')
check(
    'the privacy page is served as HTML',
    page.status_code == 200 and 'Privacy policy' in page.text,
    page.status_code,
)
setup = client.get('/messenger/setup').json()
check(
    'setup hands out the redirect and privacy addresses to paste into Meta',
    setup.get('oauth_redirect') == 'https://naota.example.com/messenger/oauth/callback'
    and setup.get('privacy_url') == 'https://naota.example.com/messenger/privacy',
    setup,
)

real_start = main.messenger_oauth.start
start_kwargs = []


async def capture_start_kwargs(*args, **kwargs):
    start_kwargs.append(kwargs)
    return {'ok': True, 'state': 'st-x', 'url': 'https://www.facebook.com/x'}


main.messenger_oauth.start = capture_start_kwargs
try:
    for extra in ({'insights': True}, {'instagram': True}):
        body = {'app_id': APP_ID, 'app_secret': APP_SECRET, **extra}
        client.post('/messenger/oauth/start', json=body)
finally:
    main.messenger_oauth.start = real_start
ticks = [(kwargs.get('insights'), kwargs.get('instagram')) for kwargs in start_kwargs]
check(
    'the start route forwards the insights tick separately from Instagram',
    ticks == [(True, False), (False, True)],
    start_kwargs,
)
page = client.get('/messenger/oauth/callback', params={'state': 'nope', 'code': 'x'})
check(
    'the callback with an unknown state shows an error page instead of crashing',
    page.status_code == 200 and '⚠' in page.text,
    page.status_code,
)

# a login already in the ready state, finished against a faked connect
messenger_oauth._pending['st-ready'] = {
    'created': time.time(),
    'status': 'ready',
    'app_id': APP_ID,
    'app_secret': APP_SECRET,
    'redirect_uri': REDIRECT,
    'brain': '',
    'label': '',
    'user_token': LONG_USER_TOKEN,
    'error': '',
    'pages': [
        {'id': PAGE_ID, 'name': 'Shop Áo', 'picture': ''},
        {'id': SECOND_PAGE, 'name': 'Shop Giày', 'picture': ''},
    ],
}
connects = []


async def connect_first_page_only(
    page_id, app_id, app_secret, token, webhook_url, verify_token, client=None
):
    connects.append((page_id, token, webhook_url))
    if page_id == SECOND_PAGE:
        return {'ok': False, 'error': 'lỗi 210', 'step': 'token'}
    return {
        'ok': True,
        'page_token': 'EAApagetok' + 'z' * 50,
        'page_name': 'Shop Áo',
        'check': {'ok': True, 'items': []},
        'repair_errors': [],
    }


real_connect = main.messenger_setup.connect
main.messenger_setup.connect = connect_first_page_only
try:
    finish = client.post(
        '/messenger/oauth/finish',
        json={'state': 'st-ready', 'page_ids': [PAGE_ID, SECOND_PAGE, '666'], 'comments': 'reply'},
    )
finally:
    main.messenger_setup.connect = real_connect
finish_body = finish.json()
per_page = {entry['page_id']: entry for entry in finish_body.get('results', [])}
check(
    'finish connects only Pages from this login, using the long-lived user token',
    [entry[0] for entry in connects] == [PAGE_ID, SECOND_PAGE]
    and connects[0][1] == LONG_USER_TOKEN
    and connects[0][2] == 'https://naota.example.com/messenger/webhook',
    connects,
)
check(
    'finish reports every Page separately',
    finish_body.get('ok')
    and per_page[PAGE_ID]['ok']
    and not per_page[SECOND_PAGE]['ok']
    and per_page[SECOND_PAGE]['error'] == 'lỗi 210',
    finish_body,
)
saved_account = channel_accounts.owner_of(PAGE_ID, 'messenger') or {}
check(
    'the Page is saved together with its comment mode',
    (saved_account.get('meta') or {}).get('comments') == 'reply'
    and per_page[PAGE_ID]['account']['comments'] == 'reply',
    saved_account.get('meta'),
)
finish_text = json.dumps(finish_body)
check(
    'the finish response holds no token',
    'EAApagetok' not in finish_text and LONG_USER_TOKEN not in finish_text,
)
check(
    'the login is kept while a Page failed, so it can be retried',
    messenger_oauth.take('st-ready') != {},
)

# signing in again to add a Page reuses the App secret stored with an already connected Page
secrets_used = []


async def capture_secret(*args, **kwargs):
    secrets_used.append(args[1])
    return {'ok': True, 'state': 'st-y', 'url': 'https://www.facebook.com/y'}


main.messenger_oauth.start = capture_secret
try:
    for app_id, typed_secret in ((APP_ID, ''), (APP_ID, 'e' * 32), ('111222333', '')):
        client.post('/messenger/oauth/start', json={'app_id': app_id, 'app_secret': typed_secret})
finally:
    main.messenger_oauth.start = real_start
check(
    'a blank App secret for a saved app uses the stored one, a typed one wins, '
    'an unknown app gets none',
    secrets_used == [APP_SECRET, 'e' * 32, ''],
    secrets_used,
)
setup = client.get('/messenger/setup').json()
check(
    'setup lists the saved app with its Pages and never the secret',
    [app['app_id'] for app in setup.get('apps', [])] == [APP_ID]
    and 'Shop Áo' in setup['apps'][0]['pages']
    and APP_SECRET not in json.dumps(setup),
    setup.get('apps'),
)

# a Page or Threads account belongs to this Naota, not to one brain, so the Connections card of
# EVERY brain lists it and offers its app
OTHER_APP = '777888999000'
other_page_id, _ = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'external_id': '888999000111',
        'brain': 'brain-a',
        'token': '888999000111 EAAother' + 'o' * 40 + ' ' + 'f' * 32,
        'label': 'Shop Nón',
        'meta': {'app_id': OTHER_APP, 'bot_name': 'Shop Nón'},
    }
)
threads_id, _ = channel_accounts.create_account(
    {
        'channel': 'threads',
        'external_id': '424242',
        'brain': 'brain-a',
        'token': 'THtok' + 't' * 40,
        'label': '@shopnon',
        'meta': {'username': 'shopnon', 'app_id': OTHER_APP},
    }
)
for brain in ('brain-b', 'brain-a', ''):
    params = {'brain': brain} if brain else {}
    messenger_card = client.get('/messenger/setup', params=params).json()
    threads_card = client.get('/threads/setup', params=params).json()
    listed_pages = {account['page_id'] for account in messenger_card.get('accounts', [])}
    listed_threads = {account['user_id'] for account in threads_card.get('accounts', [])}
    listed_apps = {app['app_id'] for app in messenger_card.get('apps', [])}
    check(
        f"the Connections card of brain '{brain or '(none)'}' lists the Pages and Threads "
        'accounts of every brain',
        {'888999000111', PAGE_ID} <= listed_pages
        and '424242' in listed_threads
        and OTHER_APP in listed_apps,
        (brain, messenger_card.get('accounts'), threads_card.get('accounts')),
    )
check(
    'listing every brain never sends a token or a secret',
    'EAAother' not in json.dumps(messenger_card)
    and 'f' * 32 not in json.dumps(messenger_card)
    and 'THtok' not in json.dumps(threads_card),
)
channel_accounts.delete_account(other_page_id)
channel_accounts.delete_account(threads_id)

login_result = client.get('/messenger/oauth/result', params={'state': 'st-ready'}).json()
already = {page['id']: page.get('connected') for page in login_result.get('pages', [])}
check(
    'the login result marks the Page this Naota already has',
    already == {PAGE_ID: True, SECOND_PAGE: False},
    already,
)
check(
    'marking leaves the pending login itself untouched',
    all('connected' not in page for page in messenger_oauth._pending['st-ready']['pages']),
)


def set_comment_mode(mode):
    body = {'account_id': saved_account.get('id'), 'mode': mode}
    return client.post('/messenger/comments', json=body)


changed = set_comment_mode('off')
check(
    'the comment mode can be changed later',
    changed.status_code == 200
    and changed.json()['account']['comments'] == 'off'
    and messenger_bot.comment_mode(saved_account.get('id')) == 'off',
    changed.text,
)
changed = set_comment_mode('loud')
check('an unknown comment mode is refused', changed.status_code == 400, changed.status_code)
expired = client.post('/messenger/oauth/finish', json={'state': 'gone', 'page_ids': [PAGE_ID]})
check('finishing an expired login is refused', expired.status_code == 400, expired.status_code)

print()
if failures:
    print(f'{len(failures)} FAILED')
    sys.exit(1)
print('all ok')
