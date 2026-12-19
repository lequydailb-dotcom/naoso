"""Slack and WhatsApp: the owner's control channel and the customer-bot channel.

    python tests/run.py slack_whatsapp

Runs offline. What it guards, worst breakage first:

  1. The WhatsApp webhook is a PUBLIC URL. A POST that no known app secret signed is refused
     before anything reads it, and the GET handshake echoes the challenge only for the right
     verify token.
  2. Control channels FAIL CLOSED: an empty allow-list admits nobody, and a stranger receives a
     pairing code rather than the owner's brain.
  3. Work handed over from Slack or WhatsApp reports back there (prefix routing), not to
     Telegram where the person who asked would never see it.
  4. The Slack event filter: the bot ignores itself and channel chatter it was not called into,
     answers DMs, maps "!stop" to "/stop", and never answers a message twice.
  5. Credentials pasted into one field are split correctly; secrets are masked on read and kept
     when the form sends an empty field.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-slackwa-'))

import channel_context  # noqa: E402
import channels  # noqa: E402
import chatbot_store  # noqa: E402
import owner_channels  # noqa: E402
import slack_bot  # noqa: E402
import whatsapp_bot  # noqa: E402

_fails = []
APP_SECRET = 'a' * 32
WA_TOKEN = 'EAA' + 'x' * 50
TOOL_LINE = '⚙ Đang gọi: pos_statistics'
MD_ANSWER = {'text': '**Revenue** up 12%'}


def check(name, ok, detail=''):
    if ok:
        print('ok   ' + name)
        return
    print(f'FAIL {name}  [{detail!r}]')
    _fails.append(name)


def run(coro):
    return asyncio.run(coro)


def sign(secret, raw):
    return 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def wa_bot(answer=None, **extra):
    """A WhatsAppBot on phone number id 111 with a valid-looking token and app secret."""
    creds = {'phone_number_id': '111', 'access_token': WA_TOKEN, 'app_secret': APP_SECRET}
    return whatsapp_bot.WhatsAppBot(creds, '', answer, **extra)


@contextlib.contextmanager
def instant_sleep(module, log=None):
    """Make `module.asyncio.sleep` yield at once (optionally logging the asked delay)."""
    real = asyncio.sleep

    async def fast(seconds):
        if log is not None:
            log.append(seconds)
        await real(0)

    module.asyncio.sleep = fast
    try:
        yield
    finally:
        module.asyncio.sleep = real


class _Resp:
    def __init__(self, code, body, headers=None):
        self.status_code = code
        self._body = body
        self.headers = headers or {}

    def json(self):
        return self._body


def scripted_client(replies):
    """An HTTP client stub whose post() hands out `replies` in order and counts the calls."""

    class Client:
        n = 0

        async def post(self, *_a, **_k):
            Client.n += 1
            return replies.pop(0)

    return Client


# ---- 1. Credentials pasted into one field ----
split = slack_bot.split_tokens
check(
    'Slack: two tokens split in any order', split('xapp-1-A, xoxb-2-B') == ('xoxb-2-B', 'xapp-1-A')
)
check('Slack: one token missing gives an empty slot', split('xoxb-only') == ('xoxb-only', ''))
creds = whatsapp_bot.split_credentials(' '.join(('123456789012345', 'EAA' + 'x' * 60, APP_SECRET)))
check(
    'WhatsApp: phone id, token and secret told apart by shape',
    creds['phone_number_id'] == '123456789012345'
    and creds['access_token'].startswith('EAA')
    and creds['app_secret'] == APP_SECRET,
    creds,
)

# ---- 2. Formatting ----
mrk = slack_bot.md_to_mrkdwn('### Title\n**bold** [site](https://x.io)\n```**raw**```')
check(
    'Slack mrkdwn: heading and bold become *x*, link becomes <url|text>, code untouched',
    all(piece in mrk for piece in ('*Title*', '*bold*', '<https://x.io|site>', '```**raw**```')),
    mrk,
)
wa_text = whatsapp_bot.md_to_whatsapp('**bold** and [site](https://x.io)')
check(
    'WhatsApp format: bold, link spelled out', wa_text == '*bold* and site (https://x.io)', wa_text
)
pieces = slack_bot._chunks('line\n' * 3000)
check('long Slack answers split under the limit', max(len(p) for p in pieces) <= slack_bot.MAX_MSG)

# ---- 3. Webhook signature ----
raw_body = b'{"object":"whatsapp_business_account"}'
key = 'f' * 32
signed = sign(key, raw_body)
verify = whatsapp_bot.verify_signature
check('signature: right secret passes', verify(raw_body, signed, ['x' * 32, key]))
check('signature: wrong secret refused', not verify(raw_body, signed, ['x' * 32]))
check(
    'signature: no secret configured refuses everything', not verify(raw_body, signed, ['', None])
)
check('signature: tampered body refused', not verify(raw_body + b' ', signed, [key]))
check('signature: missing header refused', not verify(raw_body, '', [key]))


# ---- 4. The webhook hands each message to the bot registered for its number ----
class FakeWA:
    def __init__(self):
        self.got = []
        self.last_error = ''

    async def _safe_message(self, msg, contacts):
        self.got.append((msg.get('id'), contacts.get(msg.get('from'))))


def _change(phone_id, messages, contacts=None):
    value = {'metadata': {'phone_number_id': phone_id}, 'messages': messages}
    if contacts is not None:
        value['contacts'] = contacts
    return {'value': value}


async def _route():
    fake = FakeWA()
    whatsapp_bot._REGISTRY['111'] = fake
    ours = _change(
        '111',
        [{'id': 'wamid.1', 'from': '8490', 'type': 'text', 'text': {'body': 'hi'}}],
        [{'wa_id': '8490', 'profile': {'name': 'Lan'}}],
    )
    other = _change('999', [{'id': 'wamid.2', 'from': '1', 'type': 'text'}])
    count = await whatsapp_bot.handle_webhook({'entry': [{'changes': [ours, other]}]})
    await asyncio.sleep(0)
    whatsapp_bot._REGISTRY.pop('111', None)
    return count, fake.got


routed = run(_route())
check(
    'webhook: message goes to the bot of ITS phone number id only',
    routed == (1, [('wamid.1', 'Lan')]),
    routed,
)

# ---- 5. Owner channel: fail-closed pairing, prefixes, routing ----
fake_settings = {
    'slack': {'enabled': True, 'bot_token': 'xoxb-1', 'app_token': 'xapp-1', 'allow': ''},
    'whatsapp': {
        'enabled': True,
        'phone_number_id': '111',
        'access_token': WA_TOKEN,
        'app_secret': APP_SECRET,
        'allow': '84901',
    },
}


def read_settings():
    return json.loads(json.dumps(fake_settings))


def update_settings(patch):
    for section, values in patch.items():
        fake_settings.setdefault(section, {}).update(values)


for chan in owner_channels.ALL:
    chan.wire(read_settings=read_settings, update_settings=update_settings)

S = owner_channels.SLACK
W = owner_channels.WHATSAPP
STRANGER = 'U0STRANGER'


def slack_from(user, text='hi', **extra):
    return S.precheck(text, {'user_id': user, 'chat_id': 'D1', **extra})


first = slack_from(STRANGER, 'hello', user_name='Kim')
check(
    'Slack control: empty allow-list blocks everyone (fail-closed)',
    first is not None and 'reply' in first,
    first,
)
pin = S.queue.get(STRANGER, {}).get('ma', '')
check(
    'stranger gets a 4-digit pairing code in the reply',
    len(pin) == 4 and pin in first['reply'],
    first,
)
check('asking again within 10 minutes stays quiet', slack_from(STRANGER, 'again') == {'reply': ''})
S.allow(STRANGER, True)
check('after Allow the same user passes', slack_from(STRANGER) is None)
check('allow writes the settings', STRANGER in fake_settings['slack']['allow'])
check('allowed by SENDER id, so a channel id is not a key', slack_from('U0OTHER') is not None)


def wa_from(number):
    return W.precheck('hi', {'user_id': number, 'chat_id': number})


check('WhatsApp control: allowed number passes', wa_from('84901') is None)
check('WhatsApp control: other number gets a code', 'reply' in (wa_from('1555') or {}))
check(
    'by_prefix finds the channel and raw id',
    owner_channels.by_prefix('whatsapp:84901') == (W, '84901'),
)
check('by_prefix ignores other prefixes', owner_channels.by_prefix('zalo:abc') == (None, ''))
check('missing() is empty when the channel can carry results', W.missing() == '')
fake_settings['whatsapp']['allow'] = ''
check('missing() names the gap when nobody is allowed', 'WhatsApp' in W.missing())
fake_settings['whatsapp']['allow'] = '84901'


async def _answer_prefix():
    seen = {}

    async def answer(text, meta, progress, channel=None, bot=None):
        seen['meta'], seen['channel'] = meta, channel
        return {'text': 'ok'}

    W.wire(answer=answer)
    await W.answer('hi', {'chat_id': '84901'})
    return seen


seen = run(_answer_prefix())
check(
    'answer prefixes the chat id (session, brain and owner_chat key)',
    (seen['meta']['chat_id'], seen['channel']) == ('whatsapp:84901', 'whatsapp'),
    seen,
)

# ---- 6. Background results find their way home by prefix (main._gui_qua_kenh) ----
import main  # noqa: E402
import bot_gateway  # noqa: E402

# The tool trail and status message checked below only show while the owner's switch is on
# (settings.chat.tool_trace, off by default).
bot_gateway.set_trace_source(lambda: True)

outbox = []


async def capture_send(raw, text):
    outbox.append((raw, text))
    return True, ''


saved_senders = S.send_to, W.send_to
S.send_to = W.send_to = capture_send
via_slack = run(main._gui_qua_kenh('slack:D123', 'done'))
via_wa = run(main._tg_send_to('whatsapp:84901', 'reminder'))
S.send_to, W.send_to = saved_senders
check(
    'loop/Kanban result for slack:... goes to Slack',
    via_slack == (True, '') and ('D123', 'done') in outbox,
    outbox,
)
check(
    'reminder for whatsapp:... goes to WhatsApp',
    via_wa == (True, '') and ('84901', 'reminder') in outbox,
    outbox,
)

# ---- 7. Webhook endpoints over TestClient ----
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://localhost')
saved_cfg = main.cfgmod.read_settings, main.cfgmod.update_settings
main.cfgmod.read_settings, main.cfgmod.update_settings = read_settings, update_settings
fake_settings['whatsapp']['verify_token'] = 'vt-123'
CHUNK = 65536


class _Stream:
    """A chunked upload without Content-Length that counts how much the server pulled."""

    def __init__(self, chunks):
        self.total, self.sent, self.headers = chunks, 0, {}

    async def stream(self):
        for _ in range(self.total):
            self.sent += CHUNK
            yield b'y' * CHUNK


def handshake(token):
    params = {'hub.mode': 'subscribe', 'hub.verify_token': token, 'hub.challenge': '42'}
    return client.get('/whatsapp/webhook', params=params)


try:
    resp = handshake('vt-123')
    check(
        'GET handshake echoes the challenge for the right verify token',
        resp.status_code == 200 and resp.text == '42',
        (resp.status_code, resp.text),
    )
    resp = handshake('nope')
    check('GET handshake refuses a wrong verify token', resp.status_code == 403, resp.status_code)
    empty = json.dumps({'entry': []}).encode()

    def post_signed(signature):
        return client.post(
            '/whatsapp/webhook', content=empty, headers={'X-Hub-Signature-256': signature}
        )

    resp = post_signed('sha256=00')
    check('POST with a bad signature is refused', resp.status_code == 401, resp.status_code)
    resp = post_signed(sign(APP_SECRET, empty))
    check(
        "POST signed with the control number's app secret is accepted",
        resp.status_code == 200,
        resp.status_code,
    )
    # 2026-11-10: bodies are read up to a cap, never whole. Earlier `await request.body()` ran
    # before the size check on these public routes, so anyone could make the server hold GBs.
    oversized = b'x' * (main.WEBHOOK_BODY_MAX + 1)
    for hook in ('whatsapp', 'messenger', 'threads', 'zalo-oa', 'wechat'):
        path = f'/{hook}/webhook'
        code = client.post(path, content=oversized).status_code
        check(f'{path}: a body over the cap is refused with 413', code == 413, code)

    big = _Stream(2000)  # about 131 MB offered
    check(
        'a chunked body is dropped as soon as it passes the cap',
        run(main._read_capped_body(big)) is None and big.sent <= main.WEBHOOK_BODY_MAX + 2 * CHUNK,
        big.sent,
    )
    check(
        'a small chunked body is read whole',
        len(run(main._read_capped_body(_Stream(3))) or b'') == 3 * CHUNK,
    )
    main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
    check(
        'no public webhook reads the body whole any more',
        'raw = await request.body()\n    if len(raw) > 2_000_000' not in main_src,
    )
    info = client.get('/whatsapp/status').json()
    check(
        'status shows the webhook URL and verify token to paste into Meta',
        info.get('webhook_url', '').endswith('/whatsapp/webhook')
        and info.get('verify_token') == 'vt-123',
        info,
    )
finally:
    main.cfgmod.read_settings, main.cfgmod.update_settings = saved_cfg


# ---- 8. Slack event filter ----
def ev(kind='message', **fields):
    """A Slack event dict; `kind` is its type."""
    return {'type': kind, **fields}


def dm(text, ts, **extra):
    return ev(channel='D1', channel_type='im', text=text, ts=ts, **extra)


def in_channel(text, ts, channel='C1', **extra):
    return ev(channel=channel, channel_type='channel', user='U2', text=text, ts=ts, **extra)


class Probe(slack_bot.SlackBot):
    def __init__(self, owner=True):
        super().__init__('xoxb-1 xapp-1', '', None, giau_trang_thai=not owner)
        self.bot_id = 'UBOT'
        self.dispatched = []

    async def _display_name(self, client, uid):
        return 'Kim'

    async def _dispatch(self, client, chat, text, meta=None):
        self.dispatched.append((chat, text, meta.get('chat_type'), self._thread.get(chat)))

    async def _send(self, client, chat, text, reply_markup=None):
        return None


async def _events():
    probe = Probe(owner=True)
    feed = (
        dm('hello', '1.1', user='U1'),
        dm('hello', '1.1', user='U1'),
        dm('echo', '1.2', bot_id='B1'),
        in_channel('people talking', '1.3'),
        ev('app_mention', channel='C1', user='U2', text='<@UBOT> sales today?', ts='1.4'),
        in_channel('<@UBOT> sales today?', '1.4'),
        dm('!stop', '1.5', user='U1'),
        dm('edit', '1.6', user='U1', subtype='message_changed'),
    )
    for event in feed:
        await probe._on_event(None, event)
    return probe.dispatched


got = run(_events())
said = [row[1] for row in got]
check('DM is answered', ('D1', 'hello', 'private', None) in got, got)
check('the same message is never answered twice', said.count('hello') == 1, got)
check("the bot's own messages and edits are ignored", not {'echo', 'edit'} & set(said), got)
check(
    'channel chatter without a mention is ignored by the owner bot',
    'people talking' not in said,
    got,
)
check(
    'a mention is answered once, in the thread, with the mention stripped',
    [row for row in got if row[0] == 'C1'] == [('C1', 'sales today?', 'group', '1.4')],
    got,
)
check('!stop becomes /stop (Slack keeps / for its own commands)', '/stop' in said, got)


# ---- 8b. One full turn per transport (Graph and Slack API faked) ----
async def _tool_then_answer(text, meta, progress):
    await progress(TOOL_LINE)
    return MD_ANSWER


async def _wa_turn():
    posted = []
    bot = wa_bot(_tool_then_answer)

    async def post(client, path, payload):
        posted.append((path, payload))
        return {'ok': True}

    bot._post_json = post
    incoming = {'id': 'wamid.9', 'from': '8490', 'type': 'text', 'text': {'body': 'sales?'}}
    await bot._on_message(incoming, {'8490': 'Lan'})
    for task in list(bot._current.values()):
        await task
    if bot._client:
        await bot._client.aclose()
    return [payload for _path, payload in posted]


sent_payloads = run(_wa_turn())
texts = [p['text']['body'] for p in sent_payloads if p.get('type') == 'text']
reads = [p for p in sent_payloads if p.get('status') == 'read']
check(
    'WhatsApp turn: marked read on arrival, typing only once the turn starts',
    len(reads) >= 2 and 'typing_indicator' not in reads[0] and 'typing_indicator' in reads[1],
    reads,
)
check(
    'WhatsApp turn: answer goes to the sender, Markdown converted, tool trail attached',
    texts and texts[-1].startswith('*Revenue* up 12%') and 'pos_statistics' in texts[-1],
    texts,
)


# ---- 8d. WhatsApp parity audit (2026-11-20) ----
async def _wa_blocked():
    """A bot the owner paused (precheck says no): it marks read but never shows "typing..."."""
    posted = []
    bot = wa_bot(precheck_fn=lambda t, m: {}, giau_trang_thai=True)

    async def post(client, path, payload):
        posted.append(payload)
        return {'ok': True}

    bot._post_json = post
    await bot._on_message(
        {'id': 'wamid.1', 'from': '8490', 'type': 'text', 'text': {'body': 'hi'}}, {}
    )
    if bot._client:
        await bot._client.aclose()
    return posted


paused = run(_wa_blocked())
check(
    'WhatsApp: a paused bot marks read but shows no typing indicator',
    paused and all('typing_indicator' not in p for p in paused),
    paused,
)


def wa_text_of(msg):
    return run(wa_bot()._message_text(None, msg, '8490'))


def _item(sku, qty, price):
    return {'product_retailer_id': sku, 'quantity': qty, 'item_price': price, 'currency': 'VND'}


order = wa_text_of(
    {
        'type': 'order',
        'order': {
            'catalog_id': 'C1',
            'text': 'giao chiều nay',
            'product_items': [_item('AO-01', '2', '150000'), _item('QUAN-02', 1, 200000)],
        },
    }
)
check(
    'WhatsApp: a catalog order reaches the bot with items, total and note',
    all(part in order for part in ('AO-01 x2', 'QUAN-02 x1', '500000 VND', 'giao chiều nay')),
    order,
)
person = {
    'name': {'formatted_name': 'Lan'},
    'phones': [{'phone': '+84 90 111'}],
    'emails': [{'email': 'l@x.vn'}],
}
contact = wa_text_of({'type': 'contacts', 'contacts': [person]})
check(
    'WhatsApp: a shared contact card reaches the bot', 'Lan: +84 90 111; l@x.vn' in contact, contact
)
flow = {'type': 'nfm_reply', 'nfm_reply': {'response_json': '{"size": "M"}'}}
form = wa_text_of({'type': 'interactive', 'interactive': flow})
check('WhatsApp: a Flow (form) answer reaches the bot', '{"size": "M"}' in form, form)
place = {'latitude': 10.7, 'longitude': 106.6, 'name': 'Shop', 'address': '1 Le Loi'}
loc = wa_text_of({'type': 'location', 'location': place})
check('WhatsApp: a location keeps its name and address', 'Shop - 1 Le Loi' in loc, loc)
check(
    'WhatsApp: reactions stay silent',
    wa_text_of({'type': 'reaction', 'reaction': {'emoji': '👍'}}) == '',
)
notes = whatsapp_bot.context_notes(
    {
        'context': {'referred_product': {'product_retailer_id': 'AO-01'}},
        'referral': {'headline': 'Sale 50%', 'source_url': 'https://fb.me/x'},
    }
)
check(
    'WhatsApp: product asked about and the ad the customer came from are noted',
    all(part in notes for part in ('AO-01', 'Sale 50%', 'https://fb.me/x')),
    notes,
)
referral = {
    'headline': 'Sale 50%',
    'body': 'Áo khoác  gió\n2 lớp',
    'source_url': 'https://fb.me/x',
    'image_url': 'https://scontent/x.jpg',
    'source_type': 'ad',
}
card = whatsapp_bot.ad_card({'referral': referral})
want = {
    'title': 'Sale 50%',
    'text': 'Áo khoác gió 2 lớp',
    'url': 'https://fb.me/x',
    'image': 'https://scontent/x.jpg',
}
check(
    'WhatsApp: the ad becomes a card for the inbox and the bot',
    all(card.get(k) == v for k, v in want.items()) and card.get('at'),
    card,
)
check('WhatsApp: no referral, no card', whatsapp_bot.ad_card({'type': 'text'}) == {})


async def _wa_rate_limit():
    Client = scripted_client(
        [
            _Resp(400, {'error': {'code': 131056, 'message': 'pair rate limit'}}),
            _Resp(200, {'messages': [{}]}),
        ]
    )
    bot = wa_bot()
    with instant_sleep(whatsapp_bot):
        result = await bot._post_json(Client(), '111/messages', {'x': 1})
    return result, Client.n


result, tries = run(_wa_rate_limit())
check(
    'WhatsApp: a rate-limit refusal waits and sends again',
    result.get('ok') and tries == 2,
    (result, tries),
)


async def _slack_turn():
    api_calls = []
    bot = slack_bot.SlackBot('xoxb-1 xapp-1', '', _tool_then_answer)

    async def api(client, method, token=None, **payload):
        api_calls.append((method, payload))
        return {'ok': True, 'ts': '9.9'}

    bot._api = api
    bot._thread['C1'] = '1.4'
    await bot._handle_turn(None, 'C1', 'sales?', {'chat_type': 'group'})
    return api_calls


api_calls = run(_slack_turn())
posts = [body for method, body in api_calls if method == 'chat.postMessage']
updates = [body for method, body in api_calls if method == 'chat.update']
check(
    'Slack turn: status message, then the answer, both in the thread',
    len(posts) == 2 and {p.get('thread_ts') for p in posts} == {'1.4'},
    posts,
)
check(
    'Slack turn: answer converted to mrkdwn',
    posts and posts[-1]['text'] == '*Revenue* up 12%',
    posts,
)
check(
    'Slack turn: status message becomes the tool trail',
    updates and 'pos_statistics' in updates[-1]['text'],
    updates,
)

# ---- 8c. Slack parity audit (2026-11-20) ----
check(
    'Slack outbound: & < > escaped, line-start quote kept, links still links',
    slack_bot.md_to_mrkdwn('> q a<b & c>d [s](https://x.io/?a=1&b=2)')
    == '> q a&lt;b &amp; c&gt;d <https://x.io/?a=1&amp;b=2|s>',
)
typed = 'hi <@U1> in <#C9|sales> <!here> <https://x.io|x.io> <https://a.b|docs> a &lt; b &amp; c'
check(
    'Slack inbound: mentions, channels, links and entities read as typed',
    slack_bot.inbound_text(typed, {'U1': 'Kim'})
    == 'hi @Kim in #sales @here https://x.io docs (https://a.b) a < b & c',
)


class FakeApi(slack_bot.SlackBot):
    """Logs every Web API call and answers conversations.* from small lookup tables."""

    def __init__(self, owner=True, replies=None, channels_info=None):
        super().__init__('xoxb-1 xapp-1', '', None, giau_trang_thai=not owner)
        self.bot_id = 'UBOT'
        self.calls, self.dispatched, self.events = [], [], []
        self.replies = replies or {}
        self.channels_info = channels_info or {}

        async def on_event(kind, info):
            self.events.append((kind, info))

        self.event_fn = on_event

    def count(self, method):
        return [name for name, _ in self.calls].count(method)

    async def _request(self, client, method, token=None, json_body=None, form=None):
        args = (form or {}) if json_body is None else json_body
        self.calls.append((method, args))
        if method == 'conversations.replies':
            return {'ok': True, 'messages': self.replies.get(args.get('ts'), [])}
        if method == 'conversations.info':
            found = self.channels_info.get(args.get('channel'))
            return (
                {'ok': True, 'channel': found} if found else {'ok': False, 'error': 'missing_scope'}
            )
        if method == 'users.info':
            return {'ok': True, 'user': {'profile': {'display_name': 'Kim'}}}
        return {'ok': True, 'ts': '9.9'}

    async def _dispatch(self, client, chat, text, meta=None):
        self.dispatched.append((chat, text, dict(meta or {})))


async def _audit():
    # A thread the bot answered before a restart: memory is empty, the API says the bot is in it.
    history = {'5.0': [{'user': 'U2', 'ts': '5.0'}, {'user': 'UBOT', 'ts': '5.1'}]}
    known = FakeApi(replies=history, channels_info={'C1': {'id': 'C1', 'name': 'sales'}})
    for text, ts, root in (
        ('and yesterday?', '5.2', '5.0'),
        ('again', '5.3', '5.0'),
        ('not ours', '6.1', '6.0'),
    ):
        await known._on_event(None, in_channel(text, ts, thread_ts=root))

    # A channel without channels:read: no name, and only one lookup.
    blind = FakeApi(owner=False)
    for word, ts in (('hi', '7.1'), ('yo', '7.2')):
        await blind._on_event(
            None, ev('app_mention', channel='C7', user='U2', text=f'<@UBOT> {word}', ts=ts)
        )

    # Joining and leaving.
    member = FakeApi(owner=False, channels_info={'C3': {'id': 'C3', 'name': 'support'}})
    for event in (
        ev('member_joined_channel', user='U9', channel='C3'),
        ev('member_joined_channel', user='UBOT', channel='C3'),
        ev('channel_left', channel='C3'),
    ):
        await member._on_event(None, event)
    return {
        'dispatched': known.dispatched,
        'replies_calls': known.count('conversations.replies'),
        'info_calls': known.count('conversations.info'),
        'no_scope_titles': [row[2].get('chat_title') for row in blind.dispatched],
        'no_scope_info_calls': blind.count('conversations.info'),
        'events': member.events,
    }


audit = run(_audit())
turns = audit['dispatched']
check(
    'Slack: a thread the bot answered before a restart is still answered',
    [row[1] for row in turns] == ['and yesterday?', 'again']
    and all(row[2]['reply_to_bot'] for row in turns),
    turns,
)
check(
    'Slack: a thread the bot never spoke in stays people talking',
    all(row[1] != 'not ours' for row in turns),
    turns,
)
check(
    'Slack: each thread is looked up once, not per message',
    audit['replies_calls'] == 2,
    audit['replies_calls'],
)
check(
    'Slack: channel name in chat_title, looked up once',
    turns and turns[0][2]['chat_title'] == '#sales' and audit['info_calls'] == 1,
    (turns, audit['info_calls']),
)
check('Slack: the turn carries its own thread', turns and turns[0][2]['thread_ts'] == '5.0', turns)
check(
    'Slack: no channels:read scope means no name, and one failed lookup only',
    audit['no_scope_titles'] == ['', ''] and audit['no_scope_info_calls'] == 1,
    audit,
)
check(
    'Slack: bot added to / removed from a channel is reported like Telegram',
    [(kind, i['chat_id'], i['chat_title']) for kind, i in audit['events']]
    == [('vao_nhom', 'C3', '#support'), ('roi_nhom', 'C3', '')],
    audit['events'],
)


async def _thread_race():
    """Turn A (thread 1.0) is still running when thread 2.0 of the same channel speaks up:
    A's answer must still land in thread 1.0."""
    posted = []
    release = asyncio.Event()

    async def slow_answer(text, meta, progress):
        await release.wait()
        return {'text': 'answer A'}

    bot = slack_bot.SlackBot('xoxb-1 xapp-1', '', slow_answer, giau_trang_thai=True)

    async def api(client, method, token=None, **payload):
        if method == 'chat.postMessage':
            posted.append(payload)
        return {'ok': True, 'ts': '9.9'}

    bot._api = api
    bot._thread['C1'] = '1.0'
    turn = asyncio.create_task(
        bot._handle_turn(None, 'C1', 'q A', {'chat_type': 'group', 'thread_ts': '1.0'})
    )
    await asyncio.sleep(0)
    bot._thread['C1'] = '2.0'  # what _on_event does when the newer message arrives
    release.set()
    await turn
    return posted


raced = run(_thread_race())
check(
    'Slack: a running answer stays in its own thread when another thread speaks up',
    [p.get('thread_ts') for p in raced] == ['1.0'],
    raced,
)


async def _rate_limit():
    Client = scripted_client(
        [
            _Resp(429, {'ok': False, 'error': 'ratelimited'}, {'Retry-After': '1'}),
            _Resp(200, {'ok': True, 'ts': '1'}),
        ]
    )
    bot = slack_bot.SlackBot('xoxb-1 xapp-1', '', None)
    waited = []
    with instant_sleep(slack_bot, waited):
        result = await bot._api(Client(), 'chat.postMessage', channel='C1', text='x')
    return result, Client.n, waited


limited = run(_rate_limit())
check(
    'Slack: HTTP 429 waits Retry-After and sends again',
    limited[0].get('ok') and limited[1:] == (2, [1]),
    limited,
)

# ---- 9. Registry, store and prompt ----
slack_spec, wa_spec = channels.spec('slack'), channels.spec('whatsapp')
check(
    'both channels in the registry as bot channels with a token account',
    {'slack', 'whatsapp'}.issubset(channels.bot_token_ids()),
)
check('WhatsApp declares no groups, Slack does', slack_spec.nl('nhom') and not wa_spec.nl('nhom'))
check(
    'both can send text from the inbox (owner takeover)',
    slack_spec.nl('tra_loi_tu_naota') and wa_spec.nl('tra_loi_tu_naota'),
)
check(
    'chatbot store accepts Slack channel ids',
    chatbot_store._CHAT_ID_RE.match('C0ABC1234') is not None,
)
for src in ('slack', 'whatsapp'):
    prefix = src + ':'
    block = channel_context.build_channel_block(
        src, {'chat_id': prefix + 'X1', 'user_name': 'Kim', 'chat_type': 'private'}
    )
    check(
        f'{src} prompt keeps the prefix so results come back',
        f'`{prefix}`' in block and prefix + 'X1' in block,
    )
    check(f'{src} prompt forbids tables', 'do not use tables' in block)
    check(
        f'{src} prompt has no long dashes', not any(dash in block for dash in ('\u2014', '\u2013'))
    )
wa_block = channel_context.build_channel_block('whatsapp', {'chat_id': 'whatsapp:1'})
check('WhatsApp prompt warns about the 24-hour window', '24 HOURS' in wa_block)

# ---- 10. Settings: masked on read, kept when the form sends nothing ----
import config as cfgmod  # noqa: E402

# Back to the real (temp-dir) settings: saving restarts the channel, and under the fake settings
# above it would be "enabled" and try to reach Slack. The real ones stay disabled.
for chan in owner_channels.ALL:
    chan.wire(read_settings=cfgmod.read_settings, update_settings=cfgmod.update_settings)
cfgmod.update_settings({'slack': {'bot_token': 'xoxb-real-1234', 'app_token': 'xapp-real-5678'}})


def save_section(section, values):
    client.post('/settings', data={'section': section, 'data': json.dumps(values)})
    return cfgmod.read_settings().get(section, {})


saved = save_section(
    'slack', {'enabled': False, 'allow': 'U1, U2', 'bot_token': '', 'app_token': '••••5678'}
)
check(
    'empty or masked secret fields keep the saved tokens',
    (saved.get('bot_token'), saved.get('app_token')) == ('xoxb-real-1234', 'xapp-real-5678'),
    saved,
)
check('allow-list normalised', saved.get('allow') == 'U1, U2', saved.get('allow'))
check('a disabled channel does not start a connection', owner_channels.SLACK.bot is None)
shown = client.get('/settings').json().get('slack', {})
check(
    'GET /settings masks Slack tokens',
    shown.get('bot_token', '').startswith('••••') and shown.get('bot_token_set'),
    shown,
)
saved = save_section('whatsapp', {'phone_number_id': '+1 555-0100 999', 'access_token': 'EAAnew'})
check(
    'phone number id keeps digits only, new token saved',
    (saved.get('phone_number_id'), saved.get('access_token')) == ('15550100999', 'EAAnew'),
    saved,
)

if _fails:
    print(f'\nFAIL - {len(_fails)} check(s) failed')
    sys.exit(1)
print('\nOK - test_slack_whatsapp: all pass')
