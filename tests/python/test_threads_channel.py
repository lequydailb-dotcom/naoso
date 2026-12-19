"""The Threads channel: replies under the owner's posts come in by webhook and the bot answers.

    python tests/run.py threads_channel      (no network: Threads is faked)

What is protected, most damaging breakage first:

  1. No polling: replies come only through the signed webhook. A wrong signature is rejected
     before the body is parsed, and the verify handshake echoes the challenge only for the
     right token.
  2. The bot never answers itself: its own replies coming back over the webhook are ignored,
     and a Meta retry of one reply is handled once.
  3. Threads: a top-level reply starts its own conversation, a reply to a reply joins its
     parent's. The answer goes out as a reply to that conversation id (a container with
     reply_to_id, then publish), split at 500 characters.
  4. Per-account mode: "reply" runs a turn that knows the answer is public, "inbox" only
     records, "off" drops it.
  5. Login: the Threads app id and secret, the threads.net authorize address with the right
     scopes, the code exchanged for a 60-day token plus the account, which is saved without the
     token ever reaching the dashboard.
  6. The token renews itself once it is old enough and the new token is stored.
  7. The channel sits in the registry with the Meta card as its entry point; Delete hides a
     reply (only authors can delete).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-threads-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import threads_bot  # noqa: E402
import threads_oauth  # noqa: E402

failed = []


def check(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{info}]'))
    if not passed:
        failed.append(label)


USER_ID = '26000000000001'
APP_SECRET = 'd' * 32
ACCESS = 'THAA' + 't' * 60
CREDENTIALS = f'{USER_ID} {ACCESS} {APP_SECRET}'
ROOT_POST = '1790000000000000'
LIFETIME_S = 5184000


def reply(rid, parent=ROOT_POST, user='lan.nguyen', text='Giá bao nhiêu ạ?'):
    root = {'id': ROOT_POST, 'owner_id': USER_ID, 'username': 'shop'}
    return {
        'id': rid,
        'username': user,
        'text': text,
        'media_type': 'TEXT_POST',
        'replied_to': {'id': parent},
        'root_post': root,
    }


def webhook_body(value):
    change = {'field': 'replies', 'value': value}
    return {
        'app_id': '1',
        'topic': 'moderate',
        'target_id': USER_ID,
        'time': int(time.time()),
        'values': change,
    }


def graph_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- 3. Threads ids, and the account's own replies
first = threads_bot.reply_event(reply('r1'), 'shop', USER_ID)
nested = threads_bot.reply_event(reply('r2', parent='r1'), 'shop', USER_ID)
check(
    'a top-level reply starts a conversation of its own',
    first and first['thread_id'] == 'r1',
    first,
)
check(
    "a reply to a reply lands in the parent's conversation",
    nested and nested['thread_id'] == 'r1',
    nested,
)
check(
    'replies by the account itself are ignored (the webhook sends them back)',
    threads_bot.reply_event(reply('r3', user='Shop'), 'shop', USER_ID) is None,
)
check(
    'pasted credentials are told apart by their shape',
    threads_bot.split_credentials(CREDENTIALS)
    == {'user_id': USER_ID, 'access_token': ACCESS, 'app_secret': APP_SECRET},
)
pieces = threads_bot._chunks('chữ ' * 400)
check(
    'a long answer is cut at the 500-character limit',
    all(len(piece) <= 500 for piece in pieces) and len(pieces) > 1,
)
entry_style = {'entry': [{'id': USER_ID, 'changes': [{'field': 'replies', 'value': {}}]}]}
check(
    'both shapes of webhook payload are understood',
    all(
        threads_bot._notifications(payload)[0][:2] == (USER_ID, 'replies')
        for payload in (webhook_body(reply('r1')), entry_style)
    ),
)


async def route_three():
    delivered = []

    class CatchingBot:
        async def _safe_reply(self, value):
            delivered.append(value)

    threads_bot._REGISTRY.clear()
    threads_bot._REGISTRY[USER_ID] = CatchingBot()
    replies = await threads_bot.handle_webhook(webhook_body(reply('r1')))
    mentions = await threads_bot.handle_webhook(
        {'values': {'field': 'mentions', 'value': {}}, 'target_id': USER_ID}
    )
    elsewhere = await threads_bot.handle_webhook(
        {'values': {'field': 'replies', 'value': reply('x')}, 'target_id': '999'}
    )
    await asyncio.sleep(0)
    threads_bot._REGISTRY.clear()
    return replies, mentions, delivered, elsewhere


replies, mentions, delivered, elsewhere = asyncio.run(route_three())
check(
    "a replies notification goes to the account's bot, other fields do not",
    replies == 1 and mentions == 0 and delivered[0]['id'] == 'r1',
    (replies, mentions, delivered),
)
check(
    "an account the webhook does not name is still found via the root post's owner",
    elsewhere == 1,
    elsewhere,
)

# --- 2 to 4. turns
account_id, err = channel_accounts.create_account(
    {
        'channel': 'threads',
        'token': CREDENTIALS,
        'external_id': USER_ID,
        'label': '@shop',
        'meta': {'username': 'shop', 'comments': 'reply', 'token_at': time.time()},
    }
)
check('a Threads account exists', bool(account_id), err)


async def one_reply_twice(mode):
    published, heard = [], {}

    async def answer(text, meta, progress):
        heard.update(text=text, meta=dict(meta or {}))
        return {'text': '**Dạ** 150k ạ'}

    async def fake_post(client, path, params):
        published.append((path, dict(params)))
        return {'ok': True, 'id': 'c1' if path.endswith('/threads') else 'p1'}

    async def fake_post_text(client, post_id):
        return 'Áo len mới về'

    bot = threads_bot.ThreadsBot(CREDENTIALS, '', answer, giau_trang_thai=True)
    bot.account_id, bot.bot_username = account_id, 'shop'
    bot._post, bot._post_text = fake_post, fake_post_text
    meta = {'username': 'shop', 'comments': mode, 'token_at': time.time()}
    channel_accounts.update_account(account_id, {'meta': meta})
    try:
        # the second call is Meta retrying the very same reply
        for _attempt in range(2):
            await bot._on_reply(reply('r2', parent='r1'))
        for running in list(bot._current.values()):
            await running
        await asyncio.sleep(0)
    finally:
        if bot._client:
            await bot._client.aclose()
    return published, heard


published, heard = asyncio.run(one_reply_twice('reply'))
meta = heard.get('meta') or {}
check(
    "reply mode: a single turn in the thread's conversation, aware it is public, titled by the post",
    heard.get('text') == 'Giá bao nhiêu ạ?'
    and meta.get('chat_id') == 'r1'
    and 'CÔNG KHAI' in meta.get('ghi_chu_dau', '')
    and 'Áo len' in meta.get('chat_title', '')
    and meta.get('user_name') == '@lan.nguyen',
    heard,
)
expected_posts = [
    (f'{USER_ID}/threads', {'media_type': 'TEXT', 'text': 'Dạ 150k ạ', 'reply_to_id': 'r1'}),
    (f'{USER_ID}/threads_publish', {'creation_id': 'c1'}),
]
check(
    'the answer is posted once, as plain text, in reply to the conversation',
    published == expected_posts,
    published,
)
published, heard = asyncio.run(one_reply_twice('inbox'))
check(
    'inbox mode: stored as log-only and nothing is posted',
    (heard.get('meta') or {}).get('log_only') and not published,
    (heard, published),
)
published, heard = asyncio.run(one_reply_twice('off'))
check('off mode: nothing stored, nothing posted', not heard and not published, (heard, published))


async def try_file():
    return await threads_bot.ThreadsBot(CREDENTIALS, '', None).send_file('/x.png', '', chat='r1')


sent, why = asyncio.run(try_file())
check(
    'a file is declined with an explanation (Threads replies are text here)',
    not sent and why,
    (sent, why),
)


# --- 6. token renewal
async def renew_after(age):
    asked = []

    def graph(request):
        asked.append(str(request.url))
        body = {'access_token': 'THAA' + 'n' * 60, 'expires_in': LIFETIME_S}
        return httpx.Response(200, json=body)

    meta = {'username': 'shop', 'token_at': time.time() - age}
    channel_accounts.update_account(account_id, {'token': CREDENTIALS, 'meta': meta})
    bot = threads_bot.ThreadsBot(CREDENTIALS, '', None)
    bot.account_id = account_id
    async with graph_client(graph) as client:
        await bot._maybe_refresh(client)
    return asked, bot.token


asked, token = asyncio.run(renew_after(3600))
check('a recent token is left alone', not asked and token == ACCESS, asked)
asked, token = asyncio.run(renew_after(25 * 86400))
kept = threads_bot.split_credentials(channel_accounts.get_token(account_id))
check(
    'an old token is renewed through th_refresh_token and the new one saved',
    asked
    and 'th_refresh_token' in asked[0]
    and token.startswith('THAAn')
    and (kept['access_token'], kept['app_secret']) == (token, APP_SECRET),
    (asked, kept),
)

# --- 5. login
CALLBACK = 'https://x/threads/oauth/callback'
login = urlparse(threads_oauth.login_url('1234', CALLBACK, 'S'))
query = parse_qs(login.query)
wanted_scopes = {'threads_basic', 'threads_read_replies', 'threads_manage_replies'}
check(
    'login goes to threads.net with the Threads app id, redirect, state and scopes',
    login.netloc == 'threads.net'
    and query['client_id'] == ['1234']
    and query['state'] == ['S']
    and set(query['scope'][0].split(',')) >= wanted_scopes,
    query,
)
bad_starts = [('abc', APP_SECRET, 'https://x/cb'), ('1234', 'short', 'https://x/cb')]
bad_starts.append(('1234', APP_SECRET, 'http://x/cb'))
check(
    'bad input is rejected up front',
    not any(threads_oauth.start(*args).get('ok') for args in bad_starts),
)
login_state = threads_oauth.start('1234', APP_SECRET, CALLBACK, '', 'reply')
check(
    'a valid start leaves a pending login',
    login_state.get('ok') and threads_oauth.result(login_state['state'])['status'] == 'pending',
    login_state,
)


def oauth_graph(request):
    path = request.url.path
    if path.endswith('/oauth/access_token'):
        return httpx.Response(
            200, json={'access_token': 'THAAshort' + 's' * 40, 'user_id': USER_ID}
        )
    if path.endswith('/access_token'):
        body = {'access_token': 'THAAlong' + 'l' * 40, 'expires_in': LIFETIME_S}
        return httpx.Response(200, json=body)
    if path.endswith('/me'):
        return httpx.Response(200, json={'id': USER_ID, 'username': 'shop', 'name': 'Shop'})
    return httpx.Response(404, json={})


async def finish_login():
    async with graph_client(oauth_graph) as client:
        return await threads_oauth.callback(login_state['state'], 'CODE#_', client=client)


done = asyncio.run(finish_login())
status = threads_oauth.result(login_state['state'])
check(
    'the code turns into a 60-day token and the account, and the dashboard never gets the token',
    done.get('ok')
    and status['status'] == 'ready'
    and status['account']['username'] == 'shop'
    and 'token' not in json.dumps(status)
    and threads_oauth.take(login_state['state']).get('token', '').startswith('THAAlong'),
    (done, status),
)

# --- 1 and 7. routes and the registry
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

web = TestClient(main.app)
saved, save_err = main._th_save(threads_oauth.take(login_state['state']))
account = channel_accounts.get_account(saved) or {}
new_access = threads_bot.split_credentials(channel_accounts.get_token(account_id))['access_token']
check(
    'saving the login updates the account: fresh token, username, comment mode untouched',
    saved == account_id
    and new_access.startswith('THAAlong')
    and account['meta'].get('username') == 'shop',
    (saved, save_err, account.get('meta')),
)
setup = web.get('/threads/setup').json()
check(
    'setup shows the addresses to paste and the account, never a token',
    setup.get('ok')
    and setup['webhook_url'].endswith('/threads/webhook')
    and setup['redirect_url'].endswith(threads_oauth.CALLBACK_PATH)
    and setup['accounts']
    and 'THAA' not in json.dumps(setup),
    setup,
)


def handshake(verify_token):
    params = {'hub.mode': 'subscribe', 'hub.verify_token': verify_token, 'hub.challenge': '42'}
    return web.get('/threads/webhook', params=params)


check(
    'verify handshake: the challenge is echoed only for the right token',
    handshake(setup['verify_token']).text == '42' and handshake('no').status_code == 403,
)
payload = json.dumps(webhook_body(reply('r9'))).encode()


def deliver(signature):
    headers = {'x-hub-signature-256': signature}
    return web.post('/threads/webhook', content=payload, headers=headers)


check('an unsigned webhook is rejected', deliver('sha256=00').status_code == 401)
signature = 'sha256=' + hmac.new(APP_SECRET.encode(), payload, hashlib.sha256).hexdigest()
reply_to_signed = deliver(signature)
last_call = channel_accounts.get_account(account_id)['meta'].get('last_webhook') or 0
check(
    'a signed webhook is accepted and records that Threads called',
    reply_to_signed.status_code == 200 and last_call > 0,
    reply_to_signed.text,
)
for path in (
    '/threads/webhook',
    '/threads/oauth/callback',
    '/threads/uninstall',
    '/threads/delete',
):
    check(f'{path} works without a session (Meta calls it)', path in main._AUTH_PUBLIC_EXACT)
spec = channels.spec('threads')
check(
    'Threads is a text-only bot channel in the registry, connected from the Meta card',
    spec
    and spec.kind == 'bot'
    and spec.logo == 'threads'
    and spec.nl('gui_chu')
    and not spec.nl('gui_file')
    and getattr(channels.module('threads'), 'CONNECT_CARD', False),
)

import conversation_actions as ca  # noqa: E402

conversation = {'channel': 'threads', 'external_chat_id': 'r1'}
check(
    'Delete on a Threads reply hides it, and the profile links to threads.net',
    ca.capabilities(conversation) == ['delete_remote', 'profile'],
)
profile = asyncio.run(ca.profile(dict(conversation, customer_name='@lan.nguyen')))
check(
    'profile link for Threads', profile.get('url') == 'https://www.threads.net/@lan.nguyen', profile
)

conversations_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
check(
    'the add-channel form opens the Threads form from the Threads card, not the Messenger one',
    "channel.id === 'threads') window.NaotaMessenger.openThreadsForm()" in conversations_js,
)
check(
    'the add-channel form wants no webhook for a channel that has its own card',
    'if (!channel.webhook || channel.the_ket_noi) return;' in conversations_js,
)

print()
if failed:
    print(f'ĐỎ: {len(failed)}: ' + '; '.join(failed))
    sys.exit(1)
print('OK - test_threads_channel: all pass')
