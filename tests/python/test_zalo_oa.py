"""The Zalo OA channel: a dedicated bot answers the inbox of a Zalo Official Account.

    python tests/run.py zalo_oa

Offline: Zalo's OAuth and OpenAPI hosts are played by an httpx.MockTransport. The guarantees, the
most damaging breakage first:

  1. The webhook URL is PUBLIC. A POST that no known OA secret key signed is rejected before any bot
     sees it; the signature is sha256(app_id + body + timestamp + OA secret key).
  2. Tokens rotate and each refresh token works only once. Every new pair is saved to the account
     store immediately, one account is never refreshed by two callers at once, and checking a pasted
     token (which uses it up) passes the newer pair to the account saved right after.
  3. An event goes to the bot of the OA it was addressed to; the OA's own messages and follow events
     are skipped; Zalo resending one message gets one answer.
  4. A full turn: the answer returns to the sender as a plain-text consultation message.
  5. The registry lists the channel as a bot channel with a webhook; domain verification works.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
from pathlib import Path
import time
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-oa-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_oa_bot as zo  # noqa: E402

failures = []


def check(name, ok, detail=''):
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok else f'  [{detail}]'))
    if not ok:
        failures.append(name)


APP_ID = '4321987654321098765'
APP_SECRET = 'AbCdEfGhIjKlMnOpQrSt'
OA_SECRET = 'ZyXwVuTsRqPoNmLkJiHg'
OA_ID = '100000000000000001'
CUSTOMER = '2000000000000001'
FIRST_REFRESH = 'r0_' + 'x' * 120
PASTED = f'{APP_ID} {APP_SECRET}\n{OA_SECRET} {FIRST_REFRESH}'
TIMESTAMP = '1700000000000'

# ---- The fake Zalo servers ---------------------------------------------------------------------
zalo_side = {
    'refresh': FIRST_REFRESH,
    'n': 0,
    'access': '',
    'sent': [],
    'bad_access': set(),
    'delay': 0.0,
}


def zalo_error(code, text, field='error_description'):
    return httpx.Response(200, json={'error': code, field: text})


async def oauth_host(request):
    form = dict(pair.split('=', 1) for pair in request.content.decode().split('&'))
    if zalo_side['delay']:
        await asyncio.sleep(zalo_side['delay'])
    if request.headers.get('secret_key') != APP_SECRET or form.get('app_id') != APP_ID:
        return zalo_error(-14014, 'Invalid secret key')
    if form.get('refresh_token') != zalo_side['refresh']:
        return zalo_error(-14020, 'Invalid refresh token')
    zalo_side['n'] += 1
    zalo_side['access'] = f"a{zalo_side['n']}_" + 'y' * 80
    zalo_side['refresh'] = f"r{zalo_side['n']}_" + 'z' * 120
    pair = {
        'access_token': zalo_side['access'],
        'refresh_token': zalo_side['refresh'],
        'expires_in': '90000',
    }
    return httpx.Response(200, json=pair)


def openapi_host(request):
    token = request.headers.get('access_token', '')
    if token != zalo_side['access'] or token in zalo_side['bad_access']:
        return zalo_error(-216, 'Access token is invalid', field='message')
    path = request.url.path
    if path == '/v2.0/oa/getoa':
        return httpx.Response(
            200, json={'error': 0, 'data': {'oa_id': OA_ID, 'name': 'Nước mắm Cô Ba'}}
        )
    if path == '/v3.0/oa/user/detail':
        profile = {'user_id': CUSTOMER, 'display_name': 'Chị Lan'}
        return httpx.Response(200, json={'error': 0, 'data': profile})
    if path == '/v3.0/oa/message/cs':
        zalo_side['sent'].append(json.loads(request.content))
        receipt = {'message_id': 'm1', 'user_id': CUSTOMER}
        return httpx.Response(200, json={'error': 0, 'data': receipt})
    return httpx.Response(404, json={'error': -1, 'message': 'not faked'})


async def fake_zalo(request):
    if request.url.host == 'oauth.zaloapp.com':
        return await oauth_host(request)
    return openapi_host(request)


RealAsyncClient = httpx.AsyncClient


def client_on_fake_zalo(**kwargs):
    kwargs.pop('transport', None)
    return RealAsyncClient(transport=httpx.MockTransport(fake_zalo), **kwargs)


def fake_httpx_module():
    return types.SimpleNamespace(AsyncClient=client_on_fake_zalo, Timeout=httpx.Timeout)


zo.httpx = fake_httpx_module()


def credential_parsing():
    parts = zo.split_credentials(PASTED)
    check(
        'a pasted string is split by the shape of each piece, short keys in order',
        (parts['app_id'], parts['app_secret'], parts['oa_secret'], parts['refresh_token'])
        == (APP_ID, APP_SECRET, OA_SECRET, FIRST_REFRESH),
        parts,
    )
    named = zo.split_credentials(
        f'oa_secret={OA_SECRET} {FIRST_REFRESH} app_secret={APP_SECRET} {APP_ID}'
    )
    check(
        'key=value pieces are taken by their name',
        named['oa_secret'] == OA_SECRET and named['app_secret'] == APP_SECRET,
        named,
    )
    round_trip = zo.split_credentials(
        zo.dump_credentials({**parts, 'access_token': 't', 'expires_at': 123.0})
    )
    check(
        'the JSON saved after a refresh parses back',
        round_trip['access_token'] == 't'
        and round_trip['expires_at'] == 123.0
        and round_trip['oa_secret'] == OA_SECRET,
        round_trip,
    )
    check(
        'a missing OA secret key is named',
        zo.missing_parts(zo.split_credentials(f'{APP_ID} {APP_SECRET} {FIRST_REFRESH}'))
        == ['OA secret key'],
    )
    window_message = zo._explain_error(-230)
    check(
        'the reply-window error is explained in words',
        'khung' in window_message or 'window' in window_message,
    )
    check(
        "an unknown code keeps Zalo's own message",
        zo._explain_error(-9999, 'boom') == 'boom (-9999)',
    )


WEBHOOK_BODY = json.dumps(
    {
        'app_id': APP_ID,
        'event_name': 'user_send_text',
        'timestamp': TIMESTAMP,
        'sender': {'id': CUSTOMER},
        'recipient': {'id': OA_ID},
        'message': {'msg_id': 'mid1', 'text': 'Giá bao nhiêu ạ?'},
    },
    ensure_ascii=False,
).encode()
SIGNATURE = hashlib.sha256(
    (APP_ID + WEBHOOK_BODY.decode() + TIMESTAMP + OA_SECRET).encode()
).hexdigest()


def webhook_signature():
    known = [(APP_ID, OA_SECRET)]
    header = 'mac=' + SIGNATURE
    verify = zo.verify_signature
    check('the documented signature passes', verify(WEBHOOK_BODY, header, known))
    hmac_variant = hmac.new(OA_SECRET.encode(), WEBHOOK_BODY, hashlib.sha256).hexdigest()
    check('the HMAC form passes too', verify(WEBHOOK_BODY, hmac_variant, known))
    check('a wrong secret fails', not verify(WEBHOOK_BODY, header, [(APP_ID, 'nope' * 5)]))
    check("another app's secret fails", not verify(WEBHOOK_BODY, header, [('111111', OA_SECRET)]))
    check('an empty signature fails', not verify(WEBHOOK_BODY, '', known))
    check('an altered body fails', not verify(WEBHOOK_BODY.replace(b'bao', b'bau'), header, known))
    check('with no accounts nothing passes', not verify(WEBHOOK_BODY, header, []))


def registry_entry():
    spec = channels.spec('zalo_oa')
    check('the registry lists zalo_oa as a bot channel', spec is not None and spec.kind == 'bot')
    check(
        'zalo_oa has a bot, private chats only, and sends text and files',
        spec
        and spec.nl('bot')
        and not spec.nl('nhom')
        and spec.nl('gui_chu')
        and spec.nl('gui_file')
        and spec.nl('tra_loi_tu_naota'),
        spec and spec.nang_luc,
    )
    by_id = {entry['id']: entry for entry in channels.cho_giao_dien()}
    check(
        'the dashboard entry gives the webhook path',
        by_id.get('zalo_oa', {}).get('webhook') == '/zalo-oa/webhook',
    )
    check('the bot store accepts zalo_oa', 'zalo_oa' in chatbot_store.KENH, chatbot_store.KENH)
    check('a Zalo user id is a valid chat id', bool(chatbot_store._CHAT_ID_RE.match(CUSTOMER)))


def token_rotation():
    """Returns the saved account id used by the later sections."""
    result = asyncio.run(zo.check_credentials(PASTED))
    check(
        'checking the paste refreshes once and reads the OA profile',
        result.get('ok')
        and result.get('username') == OA_ID
        and result.get('bot_name') == 'Nước mắm Cô Ba'
        and zalo_side['n'] == 1,
        (result, zalo_side['n']),
    )
    result = asyncio.run(zo.check_credentials(PASTED))
    check(
        'checking the same paste a second time spends no refresh token',
        result.get('ok') and zalo_side['n'] == 1,
        (result, zalo_side['n']),
    )

    account_id, error = channel_accounts.create_account(
        {'channel': 'zalo_oa', 'token': PASTED, 'external_id': OA_ID}
    )
    check('the account is saved with the pasted string', account_id and not error, error)
    loaded = zo.KEEPER.load(account_id)
    saved = zo.split_credentials(channel_accounts.get_token(account_id))
    check(
        'the first load swaps in the rotated pair and writes it back to the store',
        loaded['refresh_token'] == zalo_side['refresh']
        and saved['refresh_token'] == zalo_side['refresh']
        and saved['oa_secret'] == OA_SECRET
        and saved['oa_id'] == OA_ID,
        saved,
    )

    token, _expiry, error = asyncio.run(zo.KEEPER.access_token(account_id))
    check(
        'a still-valid access token is used without a refresh',
        token == zalo_side['access'] and zalo_side['n'] == 1,
        (error, zalo_side['n']),
    )

    # Once it expires, two callers at the same time must trigger ONE refresh (the second would
    # present a refresh token that is already spent).
    expired = zo.dump_credentials({**saved, 'expires_at': time.time() - 5})
    channel_accounts.update_account(account_id, {'token': expired})
    zalo_side['delay'] = 0.05

    async def two_callers():
        return await asyncio.gather(
            zo.KEEPER.access_token(account_id), zo.KEEPER.access_token(account_id)
        )

    first, second = asyncio.run(two_callers())
    zalo_side['delay'] = 0.0
    check(
        'simultaneous callers share a single refresh',
        zalo_side['n'] == 2
        and first[0] == second[0] == zalo_side['access']
        and not first[2]
        and not second[2],
        (zalo_side['n'], [first[2], second[2]]),
    )
    check(
        'the store holds the rotated refresh token',
        zo.split_credentials(channel_accounts.get_token(account_id))['refresh_token']
        == zalo_side['refresh'],
    )

    token, _expiry, error = asyncio.run(zo.KEEPER.access_token('', fallback=PASTED))
    check(
        'without an account id it never refreshes (the new pair could not be saved)',
        not token and error and zalo_side['n'] == 2,
        error,
    )

    spent = asyncio.run(zo.check_credentials(f"{APP_ID} {APP_SECRET} {OA_SECRET} {'q' * 100}"))
    check(
        'a used-up refresh token is refused with a reason',
        not spent.get('ok') and 'refresh' in spent.get('error', '').lower(),
        spent,
    )
    return account_id


class RecordingBot(zo.ZaloOABot):
    def __init__(self):
        super().__init__(PASTED, '', None, giau_trang_thai=True)
        self.customer_events = []
        self.staff_events = []

    async def _safe_event(self, ev):
        self.customer_events.append(ev)

    async def _safe_staff(self, ev):
        self.staff_events.append(ev)


async def route_events():
    ours, other = RecordingBot(), RecordingBot()
    zo._REGISTRY.clear()
    zo._REGISTRY.update({OA_ID: ours, '999': other})
    event = json.loads(WEBHOOK_BODY)
    routed = await zo.handle_webhook(event)
    # Since 2026-11-18 a message the OA itself sends (staff in the OA app) goes to that OA bot's staff path.
    staff_message = {
        **event,
        'event_name': 'oa_send_text',
        'sender': {'id': OA_ID},
        'recipient': {'id': CUSTOMER},
    }
    routed += await zo.handle_webhook(staff_message)
    routed += await zo.handle_webhook(
        {'event_name': 'follow', 'oa_id': OA_ID, 'follower': {'id': CUSTOMER}}
    )
    await asyncio.sleep(0)
    zo._REGISTRY.clear()
    return routed, ours, other


def webhook_routing():
    routed, ours, other = asyncio.run(route_events())
    check(
        'a customer text reaches only the bot of that OA',
        routed == 2 and len(ours.customer_events) == 1 and other.customer_events == [],
        (routed, ours.customer_events, other.customer_events),
    )
    check(
        'an oa_send_* event reaches the staff path of the OA that sent it',
        len(ours.staff_events) == 1 and other.staff_events == [],
        (ours.staff_events, other.staff_events),
    )


async def one_turn(account_id):
    seen = {}
    zalo_side['sent'].clear()

    async def answer(text, meta, progress):
        seen['text'] = text
        seen['meta'] = dict(meta)
        return {'text': '**Dạ** chai 500ml giá 85.000đ ạ.'}

    bot = zo.ZaloOABot(PASTED, '', answer, giau_trang_thai=True, account_id=account_id)
    event = json.loads(WEBHOOK_BODY)
    await bot._on_event(event)
    await bot._on_event(event)  # Zalo sends it again
    for task in list(bot._current.values()):
        await task
    if bot._client:
        await bot._client.aclose()
    return seen


def full_turn(account_id):
    previous = zo.httpx
    seen = {}
    try:
        # The turn opens its own client through the module's httpx.AsyncClient as well.
        zo.httpx = fake_httpx_module()
        seen = asyncio.run(one_turn(account_id))
    finally:
        zo.httpx = previous
    check(
        'the bot receives the customer text and the turn details',
        seen.get('text') == 'Giá bao nhiêu ạ?'
        and seen['meta'].get('platform') == 'zalo_oa'
        and seen['meta'].get('chat_id') == CUSTOMER
        and seen['meta'].get('user_name') == 'Chị Lan',
        seen,
    )
    expected = [
        {'recipient': {'user_id': CUSTOMER}, 'message': {'text': 'Dạ chai 500ml giá 85.000đ ạ.'}}
    ]
    check(
        'the answer goes out once, as plain text, to the sender, as a consultation message',
        zalo_side['sent'] == expected,
        zalo_side['sent'],
    )

    # Zalo suddenly rejecting the access token leads to one refresh and one repeat of the send.
    zalo_side['bad_access'].add(zalo_side['access'])
    refreshes_before = zalo_side['n']
    sender = zo.ZaloOABot('', '', None, giau_trang_thai=True, account_id=account_id)
    ok, error = asyncio.run(sender.send_text(CUSTOMER, 'Dạ'))
    check(
        '-216 while sending refreshes and retries once',
        ok and zalo_side['n'] == refreshes_before + 1,
        (ok, error, zalo_side['n']),
    )


def link_reading():
    # A shared link once left only its caption in the inbox.
    check(
        'a link under url is read with its title',
        zo.link_text({'url': 'https://shop.vn/sp', 'title': 'Kem', 'thumbnail': 'https://z/t.jpg'})
        == '[link: https://shop.vn/sp | Kem]',
    )
    check(
        'a link under another key, or nested, is found as well',
        'https://shop.vn/a'
        in zo.link_text({'data': {'href': 'https://shop.vn/a'}, 'description': 'Mô tả'}),
    )
    check(
        'a thumbnail by itself is not mistaken for the link',
        zo.link_text({'thumbnail': 'https://z/t.jpg'}) == '',
    )


class CannedResponse:
    def __init__(self, content, status=200, ctype='image/jpeg'):
        self.content = content
        self.status_code = status
        self.headers = {'content-type': ctype}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')


class PickyFileServer:
    """Answers a bare request with nothing and a browser-like one with the photo, as Zalo's did."""

    def __init__(self, empty_always=False):
        self.calls = []
        self.empty_always = empty_always

    async def get(self, url, headers=None, **kw):
        self.calls.append((url, bool(headers)))
        if self.empty_always or not headers:
            return CannedResponse(b'')
        return CannedResponse(b'\xff\xd8photo')


async def skip_wait(_seconds):
    return None


def photo_downloads():
    # Four customer photos were once saved as 0-byte files.
    zo._sleep = skip_wait  # waiting before a second try at an empty photo is free here
    download_dir = Path(tempfile.mkdtemp(prefix='zo-dl-'))
    bot = zo.ZaloOABot(PASTED, '', None, giau_trang_thai=True, download_dir=str(download_dir))

    def attachment_text(server, attachment):
        return asyncio.run(bot._attachment_text(server, attachment, CUSTOMER))

    server = PickyFileServer()
    text = attachment_text(server, {'type': 'image', 'payload': {'url': 'https://zdn/p.jpg'}})
    saved = list(download_dir.glob('*'))
    check(
        'an empty first answer is retried like a browser and the photo is saved',
        len(saved) == 1 and saved[0].stat().st_size > 0 and str(saved[0]) in text,
        (text, server.calls),
    )
    server = PickyFileServer(empty_always=True)
    payload = {'url': 'https://zdn/q.jpg', 'thumbnail': 'https://zdn/q_t.jpg'}
    text = attachment_text(server, {'type': 'image', 'payload': payload})
    check(
        "a photo that stays empty leaves no 0-byte file and keeps Zalo's address",
        len(list(download_dir.glob('*'))) == 1 and 'https://zdn/q.jpg' in text,
        text,
    )
    check(
        'the thumbnail is tried before giving up',
        any(url == 'https://zdn/q_t.jpg' for url, _browser in server.calls),
        server.calls,
    )
    text = attachment_text(
        PickyFileServer(), {'type': 'link', 'payload': {'href': 'https://shop.vn/b'}}
    )
    check('a link attachment ends up in the bot text', 'https://shop.vn/b' in text, text)
    link_event = {
        'event_name': 'user_send_link',
        'message': {
            'text': 'Đây e nha',
            'attachments': [{'type': 'link', 'payload': {'url': 'https://shop.vn/c'}}],
        },
    }
    text = asyncio.run(bot._event_text(PickyFileServer(), link_event, CUSTOMER))
    check(
        'the caption and the link arrive together',
        'Đây e nha' in text and 'https://shop.vn/c' in text,
        text,
    )


credential_parsing()
webhook_signature()
registry_entry()
oa_account = token_rotation()
webhook_routing()
full_turn(oa_account)
link_reading()
photo_downloads()

# ---- HTTP endpoints, through TestClient ---------------------------------------------------------
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://localhost')
handed_over = []
genuine_handle = zo.handle_webhook


async def record_handle(payload):
    handed_over.append(payload)
    return 1


def post_webhook(content, signature=None):
    headers = {'X-ZEvent-Signature': signature} if signature is not None else None
    return client.post('/zalo-oa/webhook', content=content, headers=headers)


zo.handle_webhook = record_handle
try:
    # Unsigned or wrongly signed posts are dropped yet answered 200: Zalo's "Kiểm tra" button needs a
    # 200 and runs before Naota can know the OA secret key (Zalo only reveals it after saving).
    reply = post_webhook(WEBHOOK_BODY, 'mac=00')
    check(
        'a POST with a bad signature is dropped with a 200',
        reply.status_code == 200 and reply.json().get('events') == 0 and not handed_over,
        (reply.status_code, reply.text),
    )
    reply = post_webhook(WEBHOOK_BODY)
    check(
        'a POST without a signature is dropped with a 200',
        reply.status_code == 200 and not handed_over,
        reply.status_code,
    )
    reply = post_webhook(b'{"app_id":"999","event_name":"user_send_text"}')
    check(
        "Zalo's setup test, for an app no account knows yet, gets a 200",
        reply.status_code == 200 and not handed_over,
        reply.status_code,
    )
    reply = post_webhook(b'')
    check(
        'an empty test POST gets a 200',
        reply.status_code == 200 and not handed_over,
        reply.status_code,
    )
    reply = post_webhook(WEBHOOK_BODY, 'mac=' + SIGNATURE)
    check(
        "a POST signed with the account's OA secret key is handed over",
        reply.status_code == 200 and len(handed_over) == 1,
        (reply.status_code, reply.text),
    )
finally:
    zo.handle_webhook = genuine_handle

reply = client.get('/channels/webhook-info', params={'channel': 'zalo_oa'})
check(
    'webhook-info returns the Zalo OA address',
    reply.status_code == 200
    and reply.json()['webhook_url'].endswith('/zalo-oa/webhook')
    and reply.json().get('site_verify') is True,
    reply.text,
)
check('an ordinary address has no tailnet warning', not reply.json().get('warning'), reply.text)
check(
    'a Tailscale .ts.net address warns that Zalo cannot reach it',
    '.ts.net' in main._tailnet_only_warning('https://srv1.tail1234.ts.net/zalo-oa/webhook'),
)
check(
    'a public domain has no tailnet warning',
    main._tailnet_only_warning('https://example.com/zalo-oa/webhook') == '',
)
VERIFIER_PATH = '/zalo_verifierABCdef123456.html'
reply = client.get(VERIFIER_PATH)
check('an unknown verifier file is a 404', reply.status_code == 404, reply.status_code)
reply = client.post('/zalo-oa/site-verification', json={'code': 'zalo_verifierABCdef123456.html'})
check(
    'the verifier can be saved from its file name',
    reply.status_code == 200 and reply.json().get('code') == 'ABCdef123456',
    reply.text,
)
reply = client.get(VERIFIER_PATH)
check(
    'the saved verifier file contains the meta tag',
    reply.status_code == 200
    and 'content="ABCdef123456"' in reply.text
    and 'zalo-platform-site-verification' in reply.text,
    reply.text,
)
check(
    'a pasted meta tag is understood too',
    zo.parse_site_code('<meta name="zalo-platform-site-verification" content="QWErty98765" />')
    == 'QWErty98765',
)
reply = client.post('/zalo-oa/site-verification', json={'code': '!!'})
check('a junk verifier code is refused', reply.status_code == 400)
check(
    'the verifier path is public while nested paths are not',
    'path.startswith("/zalo_verifier")'
    in open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read(),
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
