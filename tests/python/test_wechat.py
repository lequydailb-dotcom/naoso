"""WeChat channel: a dedicated bot answering the followers of a WeChat Official Account.

    python tests/run.py wechat

Offline: api.weixin.qq.com is replaced by an httpx.MockTransport. Ordered by how much a break
would hurt:

  1. The webhook URL is PUBLIC. A request not signed with Naota's own token, or with a stale
     timestamp, is turned away before any bot sees it. An account holding an EncodingAESKey
     accepts encrypted messages only, and only those that open with ITS key and name ITS AppID.
  2. A message reaches the bot of the account it was addressed to: by key in Safe mode, by
     Original ID (pasted or learned) in Plaintext mode. WeChat's retries are answered once.
  3. A complete turn: the route says "success" immediately and the answer goes back through the
     customer service API as plain text, raw UTF-8, no more than 2048 bytes per message.
  4. An access token WeChat rejects is fetched again once and the call repeated; the errors an
     owner can fix (IP whitelist, unverified account, 48 hour window) are explained in words.
  5. The channel is registered as a bot channel with a webhook, and its token is a stored secret.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import time
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wechat-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import chatbot_store  # noqa: E402
import config as cfgmod  # noqa: E402
import wechat_bot as wc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = '' if passed else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def run(coroutine):
    return asyncio.run(coroutine)


def read_file(*parts):
    with open(os.path.join(*parts), encoding='utf-8') as handle:
        return handle.read()


APP_ID = 'wx1234567890abcdef'
APP_ID_B = 'wxfedcba0987654321'
APP_SECRET = '0123456789abcdef0123456789abcdef'
AES_KEY = 'abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG'  # 43 characters long
AES_KEY_B = 'ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyxwvut'
GH = 'gh_0123456789ab'
GH_B = 'gh_ba9876543210'
OPENID = 'oABCD1234efgh5678ijkl9012mnop'
TOKEN = 'naotatoken0123456789abcdef012345'
NONCE = 'n0nce'
CREDS = f'{APP_ID} {APP_SECRET}'

# ---- A fake api.weixin.qq.com ----
fake = {
    'n': 0,
    'access': '',
    'sent': [],
    'raw': [],
    'bad': set(),
    'whitelist': True,
    'typing': 0,
    'uploads': 0,
    'forced': 0,
}


def wechat_json(payload, status=200):
    return httpx.Response(status, json=payload)


def issue_token(body):
    if not fake['whitelist']:
        return wechat_json({'errcode': 40164, 'errmsg': 'invalid ip 203.0.113.9, not in whitelist'})
    if body.get('appid') not in (APP_ID, APP_ID_B) or body.get('secret') != APP_SECRET:
        return wechat_json({'errcode': 40125, 'errmsg': 'invalid appsecret'})
    forced = bool(body.get('force_refresh'))
    if forced:
        fake['forced'] += 1
    # A new token is minted on the first call, or when a refresh is forced on a revoked one.
    if not fake['access'] or (fake['access'] in fake['bad'] and forced):
        fake['n'] += 1
        fake['access'] = f"tok{fake['n']}_" + 'y' * 60
    return wechat_json({'access_token': fake['access'], 'expires_in': 7200})


async def fake_wechat(request):
    path = request.url.path
    if path == '/cgi-bin/stable_token':
        return issue_token(json.loads(request.content))
    access = request.url.params.get('access_token', '')
    if access != fake['access'] or access in fake['bad']:
        return wechat_json(
            {'errcode': 40001, 'errmsg': 'invalid credential, access_token is invalid'}
        )
    if path == '/cgi-bin/message/custom/typing':
        fake['typing'] += 1
        return wechat_json({'errcode': 0, 'errmsg': 'ok'})
    if path == '/cgi-bin/media/upload':
        fake['uploads'] += 1
        return wechat_json({'type': 'image', 'media_id': 'MEDIA1', 'created_at': 1})
    if path == '/cgi-bin/message/custom/send':
        fake['raw'].append(request.content)
        fake['sent'].append(json.loads(request.content))
        return wechat_json({'errcode': 0, 'errmsg': 'ok'})
    return wechat_json({'errcode': -1, 'errmsg': 'not faked'}, status=404)


RealAsyncClient = httpx.AsyncClient


def mocked_client(**options):
    options.pop('transport', None)
    return RealAsyncClient(transport=httpx.MockTransport(fake_wechat), **options)


wc.httpx = types.SimpleNamespace(AsyncClient=mocked_client, Timeout=httpx.Timeout)


# ---- Building WeChat requests ----
def sign(*parts):
    return hashlib.sha1(''.join(sorted(parts)).encode()).hexdigest()


def now_stamp():
    return str(int(time.time()))


def envelope(to, sender, created, inner):
    return (
        f'<xml><ToUserName><![CDATA[{to}]]></ToUserName>'
        f'<FromUserName><![CDATA[{sender}]]></FromUserName>'
        f'<CreateTime>{created}</CreateTime>{inner}</xml>'
    )


def text_xml(content='Giá bao nhiêu ạ?', to=GH, msg_id='6054768590064713728'):
    inner = (
        '<MsgType><![CDATA[text]]></MsgType>'
        f'<Content><![CDATA[{content}]]></Content><MsgId>{msg_id}</MsgId>'
    )
    return envelope(to, OPENID, 1700000000, inner)


def event_xml(event, key='', ts=1700000005):
    inner = (
        '<MsgType><![CDATA[event]]></MsgType>'
        f'<Event><![CDATA[{event}]]></Event><EventKey><![CDATA[{key}]]></EventKey>'
    )
    return envelope(GH, OPENID, ts, inner)


def plain_request(xml=None, ts=None, token=TOKEN):
    stamp = now_stamp() if ts is None else str(ts)
    query = {'signature': sign(token, stamp, NONCE), 'timestamp': stamp, 'nonce': NONCE}
    return (xml or text_xml()).encode(), query


def safe_request(xml=None, key=AES_KEY, app_id=APP_ID, to=GH, token=TOKEN):
    stamp = now_stamp()
    cipher_text = wc.encrypt(key, app_id, xml or text_xml(to=to))
    body = (
        f'<xml><ToUserName><![CDATA[{to}]]></ToUserName>'
        f'<Encrypt><![CDATA[{cipher_text}]]></Encrypt></xml>'
    ).encode()
    query = {
        'msg_signature': sign(token, stamp, NONCE, cipher_text),
        'timestamp': stamp,
        'nonce': NONCE,
        'encrypt_type': 'aes',
        'signature': sign(token, stamp, NONCE),
    }
    return body, query


def compat_request(to=GH, key=AES_KEY, app_id=APP_ID):
    """Compatible mode: the plaintext fields AND the ciphertext, carrying both signatures."""
    stamp = now_stamp()
    plain = text_xml(to=to)
    cipher_text = wc.encrypt(key, app_id, plain)
    body = plain.replace('</xml>', f'<Encrypt><![CDATA[{cipher_text}]]></Encrypt></xml>').encode()
    query = {
        'signature': sign(TOKEN, stamp, NONCE),
        'msg_signature': sign(TOKEN, stamp, NONCE, cipher_text),
        'timestamp': stamp,
        'nonce': NONCE,
        'encrypt_type': 'aes',
    }
    return body, query


# ---- 1. Pasted credentials ----
parsed = wc.split_credentials(f'{APP_SECRET}\n{APP_ID}  {GH} {AES_KEY}')
check(
    'pasted credentials are told apart by their shape, in any order',
    parsed == {'app_id': APP_ID, 'app_secret': APP_SECRET, 'aes_key': AES_KEY, 'original_id': GH},
    parsed,
)
named = wc.split_credentials(f'appid={APP_ID} secret={APP_SECRET} EncodingAESKey={AES_KEY}')
check(
    'key=value parts are read by their name',
    named['app_id'] == APP_ID and named['aes_key'] == AES_KEY,
    named,
)
check(
    'credentials written back parse to the same thing',
    wc.split_credentials(wc.dump_credentials(parsed)) == parsed,
)
check(
    'the AES key may be missing, AppID and AppSecret may not',
    wc.missing_parts(wc.split_credentials(CREDS)) == []
    and wc.missing_parts(wc.split_credentials(APP_ID)) == ['AppSecret'],
)
check(
    'a 43 character key decodes to 32 bytes, anything else to None',
    len(wc.aes_key_bytes(AES_KEY)) == 32 and wc.aes_key_bytes('short') is None,
)

# ---- 2. Signature, freshness, encryption and XML ----
stamp = now_stamp()
check(
    'the signature is the sha1 of token, timestamp and nonce, sorted',
    wc.check_signature(TOKEN, sign(TOKEN, stamp, 'abc'), stamp, 'abc'),
)
check(
    'another token is refused',
    not wc.check_signature('other', sign(TOKEN, stamp, 'abc'), stamp, 'abc'),
)
check(
    'an empty token never matches',
    not wc.check_signature('', sign('', stamp, 'abc'), stamp, 'abc'),
)
check('an empty signature is refused', not wc.check_signature(TOKEN, '', stamp, 'abc'))
signed_enc = sign(TOKEN, stamp, 'abc', 'ENC')
check(
    'msg_signature also covers the ciphertext',
    wc.check_signature(TOKEN, signed_enc, stamp, 'abc', 'ENC')
    and not wc.check_signature(TOKEN, signed_enc, stamp, 'abc', 'ENC2'),
)
check(
    'a recent timestamp is fresh; an old, empty or garbled one is not',
    wc.fresh_timestamp(stamp)
    and not wc.fresh_timestamp(int(time.time()) - 3600)
    and not wc.fresh_timestamp('')
    and not wc.fresh_timestamp('abc'),
)

sealed = wc.encrypt(AES_KEY, APP_ID, text_xml())
opened_xml, opened_app = wc.decrypt(AES_KEY, sealed)
check(
    'encrypt then decrypt gives back the message and the AppID',
    opened_xml == text_xml() and opened_app == APP_ID,
    (opened_xml, opened_app),
)


def hand_built_envelope(message, app_id):
    """Seal a message the way WeChat documents it: 16 random bytes, big-endian length, message,
    AppID, PKCS#7 padding to 32 bytes, AES-CBC with the first 16 key bytes as the IV."""
    key = base64.b64decode(AES_KEY + '=')
    clear = b'R' * 16 + struct.pack('>I', len(message)) + message + app_id.encode()
    pad = 32 - len(clear) % 32
    clear += bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(encryptor.update(clear) + encryptor.finalize()).decode()


check(
    'an envelope built from the published layout opens',
    wc.decrypt(AES_KEY, hand_built_envelope(b'hello', APP_ID)) == ('hello', APP_ID),
)


def opens_as_this_account(attempt):
    try:
        return attempt()[1] == APP_ID
    except ValueError:
        return False


for description, attempt in (
    ("another account's key", lambda: wc.decrypt(AES_KEY_B, sealed)),
    ('garbage', lambda: wc.decrypt(AES_KEY, '!!!not base64!!!')),
    ('a truncated ciphertext', lambda: wc.decrypt(AES_KEY, sealed[:40])),
):
    check(f'{description} does not open as this account', not opens_as_this_account(attempt))

check('flat XML reads into a dict', wc.parse_xml(text_xml())['Content'] == 'Giá bao nhiêu ạ?')
with_dtd = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><xml><Content>&a;</Content></xml>'
check('a document with a DTD is refused without parsing', wc.parse_xml(with_dtd) == {})
oversized_xml = '<xml><Content>' + 'x' * (wc.MAX_BODY + 1) + '</Content></xml>'
check(
    'non XML, a wrong root and an oversized body are all refused',
    wc.parse_xml('{}') == {}
    and wc.parse_xml('<a><b>1</b></a>') == {}
    and wc.parse_xml(oversized_xml) == {},
)


# ---- 3. Text size limits ----
def byte_sizes(pieces):
    return [len(piece.encode('utf-8')) for piece in pieces]


long_answer = ('Dạ nước mắm cốt nhỉ ủ chượp mười hai tháng ạ. ' * 200).strip()
pieces = wc.chunks_by_bytes(long_answer)
check(
    'a long answer is cut into pieces of at most 2000 bytes',
    len(pieces) > 1 and all(size <= wc.MAX_BYTES for size in byte_sizes(pieces)),
    byte_sizes(pieces),
)
check(
    'nothing is dropped and no character is split',
    ''.join(pieces).replace(' ', '') == long_answer.replace(' ', ''),
)
check('a short answer stays in one piece', wc.chunks_by_bytes('你好') == ['你好'])
check(
    'text with no spaces still splits between characters',
    all(size <= wc.MAX_BYTES for size in byte_sizes(wc.chunks_by_bytes('汉' * 3000))),
)

# ---- 4. Errors explained in words ----
check(
    'the IP whitelist error keeps the IP WeChat reported',
    '203.0.113.9' in wc._explain_error(40164, 'invalid ip 203.0.113.9, not in whitelist')
    and 'whitelist' in wc._explain_error(40164, 'x').lower(),
)
check('an unverified account is explained', '48001' in wc._explain_error(48001))
check('the 48 hour window is explained', '48' in wc._explain_error(45015))
check("an unknown code keeps WeChat's message", wc._explain_error(99999, 'boom') == 'boom (99999)')

# ---- 5. Channel registry ----
spec = channels.spec('wechat')
check('wechat is registered as a bot channel', spec is not None and spec.kind == 'bot')
check(
    'wechat has a bot, private chats only, sends text and images',
    spec.nl('bot')
    and not spec.nl('nhom')
    and spec.nl('gui_chu')
    and spec.nl('gui_file')
    and spec.nl('tra_loi_tu_naota'),
    spec.nang_luc,
)
ui_entries = {entry['id']: entry for entry in channels.cho_giao_dien()}
wechat_entry = ui_entries.get('wechat', {})
check(
    'the UI entry has the webhook path, a guide and a logo',
    wechat_entry.get('webhook') == '/wechat/webhook'
    and ui_entries['wechat']['huong_dan'].get('vi') == '36-wechat.md'
    and ui_entries['wechat']['logo'] == 'wechat',
    ui_entries.get('wechat'),
)
for language, folder in (('vi', 'docs'), ('en', os.path.join('docs', 'en'))):
    guide = os.path.join(ROOT, folder, ui_entries['wechat']['huong_dan'][language])
    check(f'the {language} guide linked from the form exists', os.path.isfile(guide))
check('icons.js draws the logo', 'wechat: channel(' in read_file(ROOT, 'dashboard', 'icons.js'))
check('the bot store accepts wechat', 'wechat' in chatbot_store.KENH, chatbot_store.KENH)
check('an OpenID passes the chat id pattern', bool(chatbot_store._CHAT_ID_RE.match(OPENID)))
check('the webhook token is encrypted at rest', 'wechat.webhook_token' in cfgmod._SECRET_PATHS)

# ---- 6. Checking what the owner pasted ----
wechat_module = channels.module('wechat')
outcome = run(wechat_module.verify_token(CREDS))
check(
    'good credentials pass and the account is named by its AppID',
    outcome.get('ok') and outcome.get('username') == APP_ID,
    outcome,
)
outcome = run(wechat_module.verify_token(f'{APP_ID} ' + 'f' * 32))
check(
    'a wrong AppSecret is refused in words even with a cached token for the right one',
    not outcome.get('ok') and 'AppSecret' in outcome.get('error', ''),
    outcome,
)


async def token_for_other_secret():
    async with mocked_client() as client:
        return await wc.TOKENS.get(client, {'app_id': APP_ID, 'app_secret': 'f' * 32})


check(
    'a cached token is never handed to a different AppSecret',
    run(token_for_other_secret())[0] == '',
)
outcome = run(wechat_module.verify_token(APP_ID))
check(
    'a missing AppSecret is named',
    not outcome.get('ok') and 'AppSecret' in outcome.get('error', ''),
    outcome,
)
fake['whitelist'] = False
outcome = run(wechat_module.verify_token(CREDS))
fake['whitelist'] = True
check(
    'an IP outside the whitelist is refused, naming the IP to add',
    not outcome.get('ok') and '203.0.113.9' in outcome.get('error', ''),
    outcome,
)
wc.TOKENS.drop(APP_ID)


# ---- 7. The webhook: what is trusted, and which bot gets it ----
class RecordingBot(wc.WeChatBot):
    """A WeChat bot that keeps every message handed to it instead of answering."""

    def __init__(self, cred, account_id=''):
        super().__init__(cred, '', None, giau_trang_thai=True, account_id=account_id)
        self.got = []

    async def _safe_message(self, msg):
        self.got.append(msg)


def register_only(*bots):
    wc._REGISTRY.clear()
    wc._ORIGINAL.clear()
    for bot in bots:
        wc._REGISTRY[bot.app_id] = bot
        if bot.original_id:
            wc._ORIGINAL[bot.original_id] = bot.app_id


async def post_webhook(body, query, *bots, token=TOKEN):
    register_only(*bots)
    result = await wc.handle_webhook(body, query, token)
    await asyncio.sleep(0)
    return result


def hook(body, query, *bots, token=TOKEN):
    return run(post_webhook(body, query, *bots, token=token))


SUCCESS = (200, 'success')

bot_a = RecordingBot(CREDS)
body, query = plain_request()
check(
    'a signed plaintext message reaches the single account and is acknowledged',
    hook(body, query, bot_a) == SUCCESS
    and len(bot_a.got) == 1
    and bot_a.got[0]['Content'] == 'Giá bao nhiêu ạ?',
    bot_a.got,
)
check(
    'the account learns its Original ID from that message',
    bot_a.original_id == GH and wc._ORIGINAL.get(GH) == APP_ID,
)

bot_a = RecordingBot(CREDS)
check(
    'a wrong signature is refused before any bot',
    hook(body, {**query, 'signature': '0' * 40}, bot_a)[0] == 401 and not bot_a.got,
)
check(
    'a signature made with another token is refused',
    hook(body, query, bot_a, token='someone-else')[0] == 401 and not bot_a.got,
)
stale_body, stale_query = plain_request(ts=int(time.time()) - 3600)
check(
    'a properly signed but old request is refused (replay)',
    hook(stale_body, stale_query, bot_a)[0] == 401 and not bot_a.got,
)
check(
    'a body that is not WeChat XML is refused',
    hook(b'{}', query, bot_a)[0] == 400 and not bot_a.got,
)

# Two Plaintext accounts: the Original ID decides, and without one nothing is guessed.
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {GH}')
bot_b = RecordingBot(f'{APP_ID_B} {APP_SECRET} {GH_B}')
body_b, query_b = plain_request(text_xml(to=GH_B))
hook(body_b, query_b, bot_a, bot_b)
check(
    'with Original IDs pasted, a plaintext message reaches its own account',
    not bot_a.got and len(bot_b.got) == 1,
    (bot_a.got, bot_b.got),
)
bot_a = RecordingBot(CREDS)
bot_b = RecordingBot(f'{APP_ID_B} {APP_SECRET}')
result = hook(body, query, bot_a, bot_b)
check(
    'two accounts without their id: nothing is guessed and both say why',
    result == SUCCESS
    and not bot_a.got
    and not bot_b.got
    and 'gh_' in bot_a.last_error
    and 'gh_' in bot_b.last_error,
    (bot_a.got, bot_b.got, bot_a.last_error),
)

# Safe mode.
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {AES_KEY}')
bot_b = RecordingBot(f'{APP_ID_B} {APP_SECRET} {AES_KEY_B}')
safe_body, safe_query = safe_request(text_xml(to=GH_B), key=AES_KEY_B, app_id=APP_ID_B, to=GH_B)
result = hook(safe_body, safe_query, bot_a, bot_b)
check(
    'an encrypted message reaches the account whose key opens it',
    result == SUCCESS
    and not bot_a.got
    and len(bot_b.got) == 1
    and bot_b.got[0]['FromUserName'] == OPENID,
    (bot_a.got, bot_b.got),
)
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {AES_KEY}')
check(
    'a wrong msg_signature is refused',
    hook(safe_body, {**safe_query, 'msg_signature': '0' * 40}, bot_a)[0] == 401 and not bot_a.got,
)
# The right key, but the envelope names another AppID: not a message for this account.
foreign_body, foreign_query = safe_request(key=AES_KEY, app_id=APP_ID_B)
check(
    'an envelope naming another AppID is not handed over',
    hook(foreign_body, foreign_query, bot_a) == SUCCESS and not bot_a.got,
)
plain_body, plain_query = plain_request()
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {AES_KEY} {GH}')
result = hook(plain_body, plain_query, bot_a)
check(
    'an account with a key refuses unencrypted messages and says how to fix it',
    result == SUCCESS
    and not bot_a.got
    and ('Safe mode' in bot_a.last_error or 'an toàn' in bot_a.last_error),
    (bot_a.got, bot_a.last_error),
)

compat_body, compat_query = compat_request()
bot_a = RecordingBot(CREDS)
check(
    'Compatible mode reaches a keyless account through the plaintext copy',
    hook(compat_body, compat_query, bot_a) == SUCCESS and len(bot_a.got) == 1,
    bot_a.got,
)
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {AES_KEY}')
check(
    'Compatible mode reaches an account with the key through the ciphertext',
    hook(compat_body, compat_query, bot_a) == SUCCESS
    and len(bot_a.got) == 1
    and not bot_a.last_error,
    (bot_a.got, bot_a.last_error),
)
bot_a = RecordingBot(f'{APP_ID} {APP_SECRET} {AES_KEY_B}')
check(
    "a key that cannot open WeChat's messages shows on the bot card and nothing is handed over",
    hook(compat_body, compat_query, bot_a) == SUCCESS
    and not bot_a.got
    and 'EncodingAESKey' in bot_a.last_error,
    bot_a.last_error,
)
bot_a = RecordingBot(CREDS)
keyless_body, keyless_query = safe_request()
check(
    'Safe mode reaching an account without a key shows on the bot card',
    hook(keyless_body, keyless_query, bot_a) == SUCCESS
    and not bot_a.got
    and 'EncodingAESKey' in bot_a.last_error,
    bot_a.last_error,
)

# ---- 8. A complete turn ----
account_id, create_error = channel_accounts.create_account(
    {'channel': 'wechat', 'token': CREDS, 'label': 'Shop'}
)
check('the account is saved from the pasted string', account_id and not create_error, create_error)


async def drain(bot, enough, rounds):
    """Wait until `enough()` holds or the rounds run out, then finish the bot's open turns."""
    for _ in range(rounds):
        await asyncio.sleep(0.01)
        if enough():
            break
    for pending in list(bot._current.values()):
        await pending
    if bot._client:
        await bot._client.aclose()
    register_only()


async def one_turn():
    handed = {}
    fake['sent'].clear()
    fake['raw'].clear()

    async def answer(text, meta, progress):
        handed['text'] = text
        handed['meta'] = dict(meta)
        return {'text': '**Dạ** chai 500ml giá 85.000đ ạ. 谢谢'}

    bot = wc.WeChatBot(CREDS, '', answer, giau_trang_thai=True, account_id=account_id)
    register_only(bot)
    body, query = plain_request()
    first = await wc.handle_webhook(body, query, TOKEN)
    retry = await wc.handle_webhook(body, query, TOKEN)  # WeChat retrying the same MsgId
    follow_inner = '<MsgType><![CDATA[event]]></MsgType><Event><![CDATA[subscribe]]></Event>'
    follow_body, follow_query = plain_request(envelope(GH, OPENID, 1700000001, follow_inner))
    await wc.handle_webhook(follow_body, follow_query, TOKEN)  # a follow event is not a turn
    await drain(bot, lambda: fake['sent'], 20)
    return handed, first, retry


handed, first_reply, retry_reply = run(one_turn())
check(
    'WeChat hears "success" right away, on the retry as well',
    first_reply == retry_reply == SUCCESS,
    (first_reply, retry_reply),
)
check(
    'the customer text and its meta reach the bot',
    handed.get('text') == 'Giá bao nhiêu ạ?'
    and handed['meta'].get('platform') == 'wechat'
    and handed['meta'].get('chat_id') == OPENID
    and handed['meta'].get('chat_type') == 'private',
    handed,
)
expected_reply = {
    'touser': OPENID,
    'msgtype': 'text',
    'text': {'content': 'Dạ chai 500ml giá 85.000đ ạ. 谢谢'},
}
check(
    'one plain text answer to the sender through the customer service API',
    fake['sent'] == [expected_reply],
    fake['sent'],
)
check(
    'the JSON is sent as raw UTF-8, never as \\u escapes',
    bool(fake['raw']) and b'\\u' not in fake['raw'][0] and '谢谢'.encode('utf-8') in fake['raw'][0],
    fake['raw'],
)
check(
    'the learned Original ID is saved to the account store',
    wc.split_credentials(channel_accounts.get_token(account_id))['original_id'] == GH,
    channel_accounts.get_token(account_id),
)


async def menu_taps():
    """A "click" menu button starts a turn like a typed message; no other event does."""
    questions = []
    fake['sent'].clear()

    async def answer(text, meta, progress):
        questions.append(text)
        return {'text': 'Dạ bảng giá ạ'}

    bot = wc.WeChatBot(CREDS, '', answer, giau_trang_thai=True, account_id=account_id)
    register_only(bot)
    events = (
        event_xml('CLICK', 'NY_PRICE'),
        event_xml('CLICK', 'NY_PRICE'),  # retried by WeChat
        event_xml('CLICK', 'NY_ADDRESS'),  # a second button in the same second
        event_xml('VIEW', 'https://shop.example/menu'),
        event_xml('subscribe'),
        event_xml('CLICK', ''),
    )
    for xml in events:
        await wc.handle_webhook(*plain_request(xml), TOKEN)
    await drain(bot, lambda: len(fake['sent']) >= 2, 50)
    return questions


questions = run(menu_taps())
check(
    'each menu button starts one turn naming its key; retries, link menus, follows and empty keys start none',
    sorted(questions)
    == [
        '[The user tapped the WeChat menu button: NY_ADDRESS]',
        '[The user tapped the WeChat menu button: NY_PRICE]',
    ]
    and len(fake['sent']) == 2
    and fake['sent'][0]['touser'] == OPENID,
    (questions, fake['sent']),
)

# WeChat suddenly rejects the token: one fresh token, one retry of the send.
fake['bad'].add(fake['access'])
minted_before = fake['n']
forced_before = fake['forced']
account = {'id': account_id, 'token': channel_accounts.get_token(account_id)}
sent_ok, send_error = run(channels.gui('wechat', account, OPENID, 'Dạ'))
check(
    'a 40001 on send asks for one new token and retries',
    sent_ok and fake['n'] == minted_before + 1 and fake['forced'] == forced_before + 1,
    (sent_ok, send_error, fake['n'], fake['forced']),
)

# Pictures go out as uploaded media; documents are refused with a reason.
files_dir = tempfile.mkdtemp(prefix='naota-wechat-f-')
image_path = os.path.join(files_dir, 'chai.png')
pdf_path = os.path.join(files_dir, 'chai.pdf')
with open(image_path, 'wb') as handle:
    handle.write(b'\x89PNG\r\n\x1a\n' + b'0' * 64)
with open(pdf_path, 'wb') as handle:
    handle.write(b'%PDF-1.4')
fake['sent'].clear()
sender = wc.WeChatBot(CREDS, '', None, giau_trang_thai=True)
sent_ok, send_error = run(sender.send_file(image_path, '', chat=OPENID))
check(
    'a picture is uploaded, then sent by its media id',
    sent_ok
    and fake['uploads'] == 1
    and fake['sent'] == [{'touser': OPENID, 'msgtype': 'image', 'image': {'media_id': 'MEDIA1'}}],
    (sent_ok, send_error, fake['sent']),
)
sent_ok, send_error = run(sender.send_file(pdf_path, '', chat=OPENID))
check(
    'a document is refused with a reason and nothing goes out',
    not sent_ok and send_error and len(fake['sent']) == 1,
    (sent_ok, send_error),
)

# ---- 9. HTTP endpoints through TestClient ----
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://localhost')


def webhook_info():
    return client.get('/channels/webhook-info', params={'channel': 'wechat'})


response = webhook_info()
info = response.json() if response.status_code == 200 else {}
given_token = info.get('verify_token', '')
check(
    "webhook-info returns the WeChat address and a Token WeChat's form accepts",
    info.get('webhook_url', '').endswith('/wechat/webhook')
    and given_token.isalnum()
    and 3 <= len(given_token) <= 32,
    response.text,
)
check(
    'plain http gets a warning in words, not a refusal',
    bool(info.get('warning')) and info.get('https') is True,
    info,
)
check(
    'the same Token comes back every time', webhook_info().json().get('verify_token') == given_token
)
with open(cfgmod.SETTINGS_PATH, encoding='utf-8') as handle:
    stored_token = json.load(handle).get('wechat', {}).get('webhook_token', '')
check(
    'settings.json does not hold the Token in clear',
    stored_token and stored_token != given_token,
    stored_token,
)


def verify_url(signature):
    stamp = now_stamp()
    return client.get(
        '/wechat/webhook',
        params={
            'signature': signature(stamp),
            'timestamp': stamp,
            'nonce': 'n1',
            'echostr': 'ECHO123',
        },
    )


response = verify_url(lambda stamp: sign(given_token, stamp, 'n1'))
check(
    'the URL check with the right signature echoes echostr',
    response.status_code == 200 and response.text == 'ECHO123',
    (response.status_code, response.text),
)
response = verify_url(lambda stamp: '0' * 40)
check(
    'the URL check with a wrong signature is refused',
    response.status_code == 403 and 'ECHO123' not in response.text,
    response.status_code,
)
response = client.get('/wechat/webhook')
check(
    'the URL check with no parameters is refused', response.status_code == 403, response.status_code
)

listener = RecordingBot(CREDS)
register_only(listener)
body, query = plain_request(token=given_token)
response = client.post('/wechat/webhook', params={**query, 'signature': '0' * 40}, content=body)
check(
    'a POST with a bad signature is refused',
    response.status_code == 401 and not listener.got,
    response.status_code,
)
response = client.post('/wechat/webhook', content=body)
check(
    'a POST with no signature is refused',
    response.status_code == 401 and not listener.got,
    response.status_code,
)
response = client.post('/wechat/webhook', params=query, content=body)
check(
    "a POST signed with Naota's Token is handed over and answered success",
    response.status_code == 200 and response.text == 'success' and len(listener.got) == 1,
    (response.status_code, response.text),
)
response = client.post('/wechat/webhook', params=query, content=b'x' * (wc.MAX_BODY + 10))
check(
    'an oversized POST is refused without reading it',
    response.status_code == 413,
    response.status_code,
)
register_only()

main_source = read_file(SERVER, 'main.py')
public_exact_block = main_source.split('_AUTH_PUBLIC_EXACT = (')[1].split('\n# Endpoint')[0]
check('the webhook is an exact public path', '"/wechat/webhook",' in public_exact_block)
import bot_shield  # noqa: E402

check("the bot shield lets WeChat's servers in", '/wechat/webhook' in bot_shield.MACHINE_EXACT)

print()
if failures:
    print(f'{len(failures)} FAILED: ' + '; '.join(failures))
    sys.exit(1)
print('all good')
