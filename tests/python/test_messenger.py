"""Tests for the Facebook Messenger channel, where a dedicated bot answers a Page's inbox.

    python tests/run.py messenger

Runs offline. Listed by how much damage a regression would do:

  1. The webhook URL is public. Any POST not signed by a known app secret is rejected before it is
     read, and the GET handshake echoes the challenge only for the correct verify token.
  2. Each event goes to the bot of the Page it was addressed to and no other; echoes of the Page's
     own messages are skipped; a message Meta delivers twice is answered once.
  3. A whole turn: seen marker, typing indicator, then the answer to the sender as plain text
     (Messenger prints Markdown as is), cut into pieces below the 2000-character limit.
  4. The registry lists the channel as a bot channel with a webhook, so the Chatbot page, the
     inbox and the bot store handle it without channel-specific code.
  5. Credentials pasted into a single field are split correctly; Meta error codes become words.
  6. Start-up: a missing or wrong App secret stops the bot with a reason (otherwise every webhook
     fails the signature check and the bot looks fine while hearing nothing); a failed automatic
     subscribe is only a warning, since a Page subscribed by hand in the Meta app still delivers.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-messenger-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import chatbot_store  # noqa: E402
import messenger_bot  # noqa: E402

failures = []


def check(name, ok, detail=''):
    tail = '' if ok else f'  [{detail}]'
    print(('ok   ' if ok else 'FAIL ') + name + tail)
    if not ok:
        failures.append(name)


def run(coro):
    return asyncio.run(coro)


APP_SECRET = 'b' * 32
PAGE_TOKEN = 'EAA' + 'y' * 60
PAGE_ID = '1234567890123'
OTHER_PAGE = '999'
CUSTOMER = '555'
CREDENTIALS = {'page_id': PAGE_ID, 'access_token': PAGE_TOKEN, 'app_secret': APP_SECRET}


def message_event(mid, text='hi', sender=CUSTOMER, **extra):
    """A messaging event from `sender` to our Page; extra keys go inside `message`."""
    message = {'mid': mid, 'text': text, **extra}
    return {
        'sender': {'id': sender},
        'recipient': {'id': PAGE_ID},
        'timestamp': 1,
        'message': message,
    }


def quiet_bot(answer=None, **options):
    return messenger_bot.MessengerBot(
        dict(CREDENTIALS), '', answer, giau_trang_thai=True, **options
    )


def stub_graph(bot, record, display_name=''):
    """Replace the bot's Graph calls: every POST is recorded, the sender's name is fixed."""

    async def post_json(client, path, payload):
        record(path, payload)
        return {'ok': True}

    async def name_of(client, psid, instagram=False):
        return display_name

    bot._post_json = post_json
    bot._name_of = name_of


async def finish_pending(bot):
    for task in list(bot._current.values()):
        await task


async def close_client(bot):
    if bot._client:
        await bot._client.aclose()


# ---- 1. Credentials, plain-text formatting, Meta errors ----

split = messenger_bot.split_credentials(f'{PAGE_TOKEN} {PAGE_ID}\n{APP_SECRET}')
check(
    'the three credentials are told apart by their shape, in any order', split == CREDENTIALS, split
)
check(
    'a credential that was not pasted stays empty',
    messenger_bot.split_credentials(PAGE_ID + ' ' + PAGE_TOKEN)['app_secret'] == '',
)

markdown_answer = '## Học phí\n**Lớp 9**: 1.200.000đ\n- Thứ 2\n* Thứ 5\n[Đăng ký](https://lop-hoc-mau.vn/dk)\n`mã`'
expected_plain = (
    'Học phí\nLớp 9: 1.200.000đ\n• Thứ 2\n• Thứ 5\nĐăng ký (https://lop-hoc-mau.vn/dk)\nmã'
)
plain = messenger_bot.md_to_plain(markdown_answer)
check('Markdown is turned into plain text for Messenger', plain == expected_plain, plain)
check(
    'asterisks used as multiplication are not touched',
    messenger_bot.md_to_plain('2 * 3 * 4 = 24') == '2 * 3 * 4 = 24',
)

long_answer = ('Một câu khá dài về lịch học. ' * 200).strip()
pieces = messenger_bot._chunks(long_answer)
check(
    'a long answer is cut into pieces under 2000 characters without losing words',
    len(pieces) > 1
    and all(len(piece) <= 2000 for piece in pieces)
    and ' '.join(pieces).split() == long_answer.split(),
    [len(piece) for piece in pieces],
)

explain = messenger_bot._explain_error
window_text = explain(10, 'x', 2018278)
check(
    'the 24-hour window error is explained (the subcode decides)',
    '24' in window_text and '2018278' in window_text,
    window_text,
)
check('code 1545041 is the 24-hour window as well', '24' in explain(1545041))
check('code 200 explains the pages_messaging review', 'pages_messaging' in explain(200))
check('an unknown code keeps the message Meta sent', explain(999, 'boom') == 'boom (999)')
# Code 200 is also used for an app Meta blocked and for an app cut off from the account; neither
# of those is development mode.
blocked_text = explain(200, 'API access blocked.', 5258005)
check(
    'a blocked app is not explained as development mode',
    'developers.facebook.com' in blocked_text
    and 'Live' not in blocked_text
    and 'pages_messaging' not in blocked_text,
    blocked_text,
)
blocked_text = explain(200, '', 5258005)
check(
    'the subcode alone is enough to recognise a blocked app',
    'developers.facebook.com' in blocked_text and 'Live' not in blocked_text,
    blocked_text,
)
cut_off_text = explain(200, 'Cannot call API for app 123 on behalf of user 456')
check(
    'an app cut off from the account is told to reconnect the Page',
    ('Kết nối lại Page' in cut_off_text or 'Connect the Page again' in cut_off_text)
    and 'Live' not in cut_off_text,
    cut_off_text,
)
check(
    'a bare code 200 still explains development mode',
    'pages_messaging' in explain(200, ' Permissions error'),
)

# ---- 2. Registry: Messenger is a bot channel with a webhook ----

spec = channels.spec('messenger')
check('the channel registry knows messenger', spec is not None and spec.kind == 'bot')
check(
    'messenger supports a dedicated bot, no groups, and sends text and files',
    spec
    and spec.nl('bot')
    and not spec.nl('nhom')
    and spec.nl('gui_chu')
    and spec.nl('gui_file')
    and spec.nl('tra_loi_tu_naota'),
    spec and spec.nang_luc,
)
ui_entries = {entry['id']: entry for entry in channels.cho_giao_dien()}
messenger_ui = ui_entries.get('messenger', {})
telegram_ui = ui_entries.get('telegram', {})
check(
    'the UI entry includes the webhook path',
    messenger_ui.get('webhook') == '/messenger/webhook',
    ui_entries.get('messenger'),
)
check('channels without a webhook show an empty path', telegram_ui.get('webhook') == '')
# The add-account form links to a step-by-step guide; a missing file would be a dead link.
guide = messenger_ui.get('huong_dan') or {}
check(
    'the UI entry links a guide in both languages and both files exist',
    guide.get('vi')
    and guide.get('en')
    and (ROOT / 'docs' / guide['vi']).is_file()
    and (ROOT / 'docs' / 'en' / guide['en']).is_file(),
    guide,
)
check('channels without a guide link none', telegram_ui.get('huong_dan') == {})
# The add-account form sends Messenger users to its Connections card instead of a second connect.
check(
    'only Messenger has a Connections card',
    messenger_ui.get('the_ket_noi') is True and telegram_ui.get('the_ket_noi') is False,
)
check(
    'the bot store accepts messenger as a channel',
    'messenger' in chatbot_store.KENH,
    chatbot_store.KENH,
)
check(
    'a Messenger PSID is a valid chat id',
    bool(chatbot_store._CHAT_ID_RE.match('24987361234567890')),
)


# ---- 3. Routing webhook events to the right bot ----


class RecordingBot(messenger_bot.MessengerBot):
    """Bot that only collects what the webhook router hands to it."""

    def __init__(self, page):
        creds = dict(CREDENTIALS, page_id=page)
        super().__init__(creds, '', None, giau_trang_thai=True)
        self.customer_events = []
        self.staff_events = []

    async def _safe_event(self, ev):
        self.customer_events.append(ev)

    async def _safe_staff(self, ev):
        self.staff_events.append(ev)


def page_payload(entries, kind='page'):
    return {'object': kind, 'entry': entries}


async def route_mixed_batch():
    own_bot = RecordingBot(PAGE_ID)
    other_bot = RecordingBot(OTHER_PAGE)
    registry = messenger_bot._REGISTRY
    registry.clear()
    registry.update({PAGE_ID: own_bot, OTHER_PAGE: other_bot})
    read_receipt = {
        'sender': {'id': CUSTOMER},
        'recipient': {'id': PAGE_ID},
        'read': {'watermark': 1},
    }
    postback = {
        'sender': {'id': CUSTOMER},
        'postback': {'title': 'Bắt đầu', 'payload': 'GET_STARTED'},
    }
    our_entry = {
        'id': PAGE_ID,
        'messaging': [
            message_event('m1'),
            message_event('m2', is_echo=True),
            read_receipt,
            postback,
        ],
    }
    unknown_entry = {'id': '777', 'messaging': [message_event('m3')]}
    accepted = await messenger_bot.handle_webhook(page_payload([our_entry, unknown_entry]))
    await asyncio.sleep(0)
    instagram = page_payload(
        [{'id': PAGE_ID, 'messaging': [message_event('m4')]}], kind='instagram'
    )
    instagram_accepted = await messenger_bot.handle_webhook(instagram)
    registry.clear()
    return accepted, own_bot, other_bot, instagram_accepted


accepted, own_bot, other_bot, instagram_accepted = run(route_mixed_batch())
delivered = [event.get('message', {}).get('mid') or 'postback' for event in own_bot.customer_events]
check(
    'the message and the postback reach the bot of that Page',
    delivered == ['m1', 'postback'],
    own_bot.customer_events,
)
check(
    'the read receipt is skipped and the echo goes to the staff handler (2026-11-18)',
    accepted == 3 and [event['message']['mid'] for event in own_bot.staff_events] == ['m2'],
    (accepted, own_bot.staff_events),
)
check(
    "a different Page's bot receives nothing",
    other_bot.customer_events == [],
    other_bot.customer_events,
)
check('objects other than page are ignored', instagram_accepted == 0)


# ---- 4. A full turn with Graph stubbed out ----

QUESTION = 'Lớp 9 học khi nào ạ?'


async def answered_turn():
    graph_calls = []
    received = {}

    async def answer(text, meta, progress):
        received['text'] = text
        received['meta'] = dict(meta)
        return {'text': '**Dạ**, lớp 9 học tối thứ 3 ạ.'}

    bot = quiet_bot(answer)
    stub_graph(bot, lambda path, payload: graph_calls.append((path, payload)), 'Phụ huynh A')
    await bot._on_event(message_event('mid.1', QUESTION))
    await bot._on_event(message_event('mid.1', QUESTION))  # Meta delivers the same message again
    await finish_pending(bot)
    await asyncio.sleep(0)
    await close_client(bot)
    return graph_calls, received


graph_calls, received = run(answered_turn())
sender_actions = [
    payload.get('sender_action') for _p, payload in graph_calls if payload.get('sender_action')
]
sent_texts = [payload['message']['text'] for _p, payload in graph_calls if payload.get('message')]
meta = received.get('meta', {})
check(
    'the bot gets the customer text and the turn details',
    received.get('text') == QUESTION
    and meta.get('chat_id') == CUSTOMER
    and meta.get('platform') == 'messenger'
    and meta.get('chat_type') == 'private'
    and meta.get('user_name') == 'Phụ huynh A'
    and meta.get('message_id') == 'mid.1',
    received,
)
check(
    'seen marker goes first, then typing while the answer is made',
    sender_actions[:2] == ['mark_seen', 'typing_on'],
    sender_actions,
)
check(
    'the answer is sent once, as plain text',
    sent_texts == ['Dạ, lớp 9 học tối thứ 3 ạ.'],
    sent_texts,
)


def is_page_response(path, payload):
    return (
        path == f'{PAGE_ID}/messages'
        and payload.get('messaging_type') == 'RESPONSE'
        and payload['recipient'] == {'id': CUSTOMER}
    )


check(
    "the answer is a RESPONSE to the sender on the Page's messages endpoint",
    any(is_page_response(path, payload) for path, payload in graph_calls),
    graph_calls,
)
check('a customer bot shows no tool trail', not any('⚙' in text for text in sent_texts), sent_texts)


async def silent_turn():
    payloads = []

    async def answer(text, meta, progress):
        return {'text': '', 'files': [], 'im_lang': True}

    bot = quiet_bot(answer)
    stub_graph(bot, lambda path, payload: payloads.append(payload))
    await bot._on_event(message_event('mid.2', 'ok'))
    await finish_pending(bot)
    await close_client(bot)
    return payloads


check(
    'a turn the bot chooses to stay silent on sends no text',
    not any(p.get('message') for p in run(silent_turn())),
)


async def turn_blocked_by_precheck():
    payloads = []
    bot = quiet_bot(None, precheck_fn=lambda text, meta: {})
    stub_graph(bot, lambda path, payload: payloads.append(payload))
    await bot._on_event(message_event('mid.3', '3h sáng hỏi'))
    await close_client(bot)
    return payloads


check(
    'a precheck returning {} (for example outside active hours) keeps the bot silent',
    not any(p.get('message') for p in run(turn_blocked_by_precheck())),
)


# ---- 4b. Start-up: App secret proven through appsecret_proof, failed subscribe only warns ----
import httpx  # noqa: E402

graph_params = []
PROOF_ERROR = {
    'error': {'message': 'Invalid appsecret_proof provided in the API argument', 'code': 100}
}


def fake_graph(request):
    params = dict(request.url.params)
    graph_params.append(params)
    if params.get('appsecret_proof') == messenger_bot.appsecret_proof(PAGE_TOKEN, APP_SECRET):
        return httpx.Response(200, json={'id': PAGE_ID, 'name': 'Trung tâm'})
    return httpx.Response(400, json=PROOF_ERROR)


async def whoami_with(secret):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_graph)) as client:
        return await messenger_bot.whoami(client, PAGE_ID, PAGE_TOKEN, secret)


right = run(whoami_with(APP_SECRET))
check(
    'whoami sends appsecret_proof and accepts the correct App secret',
    right.get('ok')
    and right.get('bot_name') == 'Trung tâm'
    and 'appsecret_proof' in graph_params[-1],
    right,
)
wrong = run(whoami_with('c' * 32))
check(
    'a wrong App secret is refused when connecting, with a reason in words',
    not wrong.get('ok') and 'App secret' in wrong.get('error', ''),
    wrong,
)


async def start_and_stop(bot, identity, subscription):
    """Start `bot` with whoami and subscribe_page stubbed, wait until it settles, then stop it.

    Returns whether the bot was registered for the Page while it ran.
    """
    saved = (messenger_bot.whoami, messenger_bot.subscribe_page)

    async def stub_whoami(c, page_id, token, app_secret=''):
        return identity

    async def stub_subscribe(c, page_id, token):
        return subscription

    messenger_bot.whoami = stub_whoami
    messenger_bot.subscribe_page = stub_subscribe
    try:
        bot.start()
        for _attempt in range(50):
            await asyncio.sleep(0)
            if bot.status != 'starting':
                break
        registered = messenger_bot.registered().get(PAGE_ID) is bot
        bot.stop()
        return registered
    finally:
        messenger_bot.whoami, messenger_bot.subscribe_page = saved


def start_fresh(creds, identity, subscription):
    bot = messenger_bot.MessengerBot(creds, '', None)
    return bot, run(start_and_stop(bot, identity, subscription))


HEALTHY = {'ok': True, 'username': PAGE_ID}
bot, registered = start_fresh(CREDENTIALS, HEALTHY, {'ok': True})
check(
    'start: a healthy Page is registered without a warning',
    registered and not bot.loi_danh_tinh,
    (registered, bot.loi_danh_tinh),
)
bot, registered = start_fresh(CREDENTIALS, HEALTHY, {'ok': False, 'error': '(200)'})
check(
    'start: if subscribing fails the Page is still registered, with a hint to subscribe by hand',
    registered and 'Webhooks' in bot.loi_danh_tinh and not bot.last_error,
    (registered, bot.loi_danh_tinh, bot.last_error),
)
bot, registered = start_fresh(dict(CREDENTIALS, app_secret=''), {'ok': True}, {'ok': True})
check(
    'start: without an App secret the bot does not start (the webhook would answer 401 forever)',
    not registered and bot.status in ('error', 'stopped') and 'App secret' in bot.last_error,
    (registered, bot.last_error),
)
bot, registered = start_fresh(
    CREDENTIALS, {'ok': False, 'error': 'App secret không khớp'}, {'ok': True}
)
check(
    'start: a wrong App secret stops the start',
    not registered and 'App secret' in bot.last_error,
    bot.last_error,
)

# Owner, 2026-11-19: a Page added by pasting its token showed its numeric id on the bot card. The
# start-up already asks Graph for the Page name, so it is now saved on the account, replacing only
# a label Naota generated itself.
import channel_accounts  # noqa: E402


def start_for_account(account_id, identity):
    bot = messenger_bot.MessengerBot(CREDENTIALS, '', None)
    bot.account_id = account_id
    run(start_and_stop(bot, identity, {'ok': True}))
    return channel_accounts.get_account(account_id) or {}


def saved_page_name(account):
    return (account.get('meta') or {}).get('bot_name')


account_id, _ = channel_accounts.create_account(
    {
        'channel': 'messenger',
        'token': f'{PAGE_ID} {PAGE_TOKEN} {APP_SECRET}',
        'external_id': PAGE_ID,
    }
)
account = start_for_account(account_id, dict(HEALTHY, bot_name='Trung tâm'))
check(
    'start: the Page name is saved and replaces a label that was just the Page ID',
    account.get('label') == 'Trung tâm' and saved_page_name(account) == 'Trung tâm',
    account,
)
channel_accounts.update_account(account_id, {'label': 'TT Q7'})
account = start_for_account(account_id, dict(HEALTHY, bot_name='Trung tâm mới'))
check(
    'start: a label typed by the owner stays, while the new Page name is still saved in meta',
    account.get('label') == 'TT Q7' and saved_page_name(account) == 'Trung tâm mới',
    account,
)
channel_accounts.delete_account(account_id)

# ---- 5. Webhook endpoints through TestClient ----
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://localhost')
fake_settings = {'messenger': {'verify_token': 'ms-vt-1'}}
saved_hooks = (
    main.cfgmod.read_settings,
    main.cfgmod.update_settings,
    main._ms_account_secrets,
    messenger_bot.handle_webhook,
)
forwarded = []


async def record_webhook(payload):
    forwarded.append(payload)
    return 1


def merge_settings(patch):
    fake_settings.update(patch)
    return fake_settings


def handshake(verify_token, challenge):
    params = {'hub.mode': 'subscribe', 'hub.verify_token': verify_token, 'hub.challenge': challenge}
    return client.get('/messenger/webhook', params=params)


def post_webhook(body, signature=None):
    headers = {'X-Hub-Signature-256': signature} if signature is not None else None
    if headers is None:
        return client.post('/messenger/webhook', content=body)
    return client.post('/messenger/webhook', content=body, headers=headers)


main.cfgmod.read_settings = lambda: fake_settings
main.cfgmod.update_settings = merge_settings
main._ms_account_secrets = lambda: [APP_SECRET]
messenger_bot.handle_webhook = record_webhook
try:
    response = handshake('ms-vt-1', '1158201444')
    check(
        'GET handshake echoes the challenge when the verify token is right',
        response.status_code == 200 and response.text == '1158201444',
        (response.status_code, response.text),
    )
    response = handshake('nope', '1')
    check(
        'GET handshake rejects a wrong verify token',
        response.status_code == 403,
        response.status_code,
    )
    empty_body = json.dumps({'object': 'page', 'entry': []}).encode()
    response = post_webhook(empty_body, 'sha256=00')
    check(
        'POST with a bad signature is rejected and never parsed',
        response.status_code == 401 and not forwarded,
        response.status_code,
    )
    response = post_webhook(empty_body)
    check('POST with no signature is rejected', response.status_code == 401, response.status_code)
    digest = hmac.new(APP_SECRET.encode(), empty_body, hashlib.sha256).hexdigest()
    response = post_webhook(empty_body, 'sha256=' + digest)
    check(
        "POST signed with a Messenger account's app secret goes through",
        response.status_code == 200 and len(forwarded) == 1,
        (response.status_code, response.text),
    )
    info = client.get('/channels/webhook-info', params={'channel': 'messenger'}).json()
    check(
        'webhook info returns the address and verify token to paste into Meta',
        info.get('webhook_url', '').endswith('/messenger/webhook')
        and info.get('verify_token') == 'ms-vt-1'
        and info.get('https') is False,
        info,
    )
    response = client.get('/channels/webhook-info', params={'channel': 'telegram'})
    check(
        'webhook info refuses a channel that has no webhook',
        response.status_code == 400,
        response.status_code,
    )
finally:
    (
        main.cfgmod.read_settings,
        main.cfgmod.update_settings,
        main._ms_account_secrets,
        messenger_bot.handle_webhook,
    ) = saved_hooks


# ---- Parity audit (2026-11-20): ads, stickers, video, stories, retries ----


async def audit_turns():
    received = []

    async def answer(text, meta, progress):
        received.append((text, dict(meta)))
        return {'text': 'ok'}

    bot = quiet_bot(answer)
    stub_graph(bot, lambda path, payload: None, 'Khách')

    async def turn(event):
        await bot._on_event(event)
        await finish_pending(bot)
        await asyncio.sleep(0)

    def image(url, sticker_id):
        return [{'type': 'image', 'payload': {'url': url, 'sticker_id': sticker_id}}]

    # First message from a click-to-Messenger ad, carrying the referral.
    ad_referral = {
        'source': 'ADS',
        'type': 'OPEN_THREAD',
        'ad_id': '123',
        'ads_context_data': {'ad_title': 'Áo khoác sale 50%'},
    }
    await turn(message_event('a1', 'Còn hàng không?', sender='601', referral=ad_referral))
    # An existing chat opened from an m.me link: the referral arrives on its own, the text after it.
    lone_referral = {
        'sender': {'id': '602'},
        'recipient': {'id': PAGE_ID},
        'referral': {'source': 'SHORTLINK', 'ref': 'tet-2027'},
    }
    messenger_bot._REGISTRY.clear()
    messenger_bot._REGISTRY[PAGE_ID] = bot
    await messenger_bot.handle_webhook(
        page_payload([{'id': PAGE_ID, 'messaging': [lone_referral]}])
    )
    messenger_bot._REGISTRY.clear()
    await turn(message_event('a2', 'Cho em hỏi giá', sender='602'))
    await turn(message_event('a2b', 'Thêm câu nữa', sender='602'))
    # A thumbs-up like and a sticker: described in words, nothing downloaded.
    await turn(
        message_event(
            'a3',
            '',
            sender='603',
            attachments=image('https://scontent.example/like.png', 369239263222822),
        )
    )
    await turn(
        message_event(
            'a4', '', sender='604', attachments=image('https://scontent.example/s.png', 1234)
        )
    )
    # A video is passed to the runtime to watch.
    video = [{'type': 'video', 'payload': {'url': 'https://video.example/clip.mp4'}}]
    await turn(message_event('a5', 'Lỗi thế này', sender='605', attachments=video))
    # A reply to an Instagram story.
    story = {'story': {'url': 'https://ig.example/story/1', 'id': 's1'}}
    await turn(message_event('a6', 'Đẹp quá', sender='606', reply_to=story))
    await close_client(bot)
    return received


received = run(audit_turns())
last_by_chat = {meta.get('chat_id'): (text, meta) for text, meta in received}
NOTHING = ('', {})


def text_for(chat_id):
    return last_by_chat.get(chat_id, NOTHING)[0]


check(
    'ad click: the ad title comes with the first message',
    'Áo khoác sale 50%' in text_for('601') and 'Còn hàng không?' in last_by_chat['601'][0],
    last_by_chat.get('601'),
)
shortlink_texts = [text for text, meta in received if meta.get('chat_id') == '602']
check(
    "a lone m.me ref is attached to the person's next message, and only that one",
    len(shortlink_texts) == 2
    and 'tet-2027' in shortlink_texts[0]
    and 'Cho em hỏi giá' in shortlink_texts[0]
    and 'tet-2027' not in shortlink_texts[1],
    shortlink_texts,
)
check('a thumbs-up like is described in words', '👍' in text_for('603'), last_by_chat.get('603'))
check(
    'a sticker is described in words, not downloaded',
    'sticker' in text_for('604').lower(),
    last_by_chat.get('604'),
)
check(
    'a video is passed to the runtime to watch',
    last_by_chat.get('605', NOTHING)[1].get('video_url') == 'https://video.example/clip.mp4',
    last_by_chat.get('605'),
)
check(
    'a reply to an Instagram story is named as such',
    'story' in text_for('606') and 'Đẹp quá' in last_by_chat['606'][0],
    last_by_chat.get('606'),
)
check(
    'referral note for the website chat plugin',
    'website' in messenger_bot.referral_note({'source': 'CUSTOMER_CHAT_PLUGIN'}).lower(),
)
check('an empty referral gives no note', messenger_bot.referral_note({}) == '')


class CannedResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


async def send_after_first_error(error_code):
    """Send once through _post_json with a client that fails first with error_code, then succeeds."""
    replies = [
        CannedResponse(400, {'error': {'code': error_code, 'message': 'x'}}),
        CannedResponse(200, {'message_id': 'm'}),
    ]

    class ScriptedClient:
        posts = 0

        async def post(self, *args, **kwargs):
            ScriptedClient.posts += 1
            return replies.pop(0)

    bot = messenger_bot.MessengerBot(dict(CREDENTIALS), '', None)
    real_sleep = asyncio.sleep

    async def no_wait(_seconds):
        await real_sleep(0)

    messenger_bot.asyncio.sleep = no_wait
    try:
        result = await bot._post_json(ScriptedClient(), f'{PAGE_ID}/messages', {'x': 1})
    finally:
        messenger_bot.asyncio.sleep = real_sleep
    return result, ScriptedClient.posts


for code in (613, 1200):
    result, posts = run(send_after_first_error(code))
    check(f'code {code}: waits, then sends again', result.get('ok') and posts == 2, (result, posts))
result, posts = run(send_after_first_error(551))
check(
    'a real refusal (551, blocked) is not retried',
    not result.get('ok') and posts == 1,
    (result, posts),
)

print()
if failures:
    print(f'{len(failures)} FAIL:')
    for name in failures:
        print('  - ' + name)
    sys.exit(1)
print('OK - test_messenger: all passed')
