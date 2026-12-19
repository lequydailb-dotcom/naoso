"""Lark and Feishu used as a customer CHATBOT channel.

Run with `python tests/run.py lark_chatbot`. No network: httpx.MockTransport plays the Lark
Open API.

Lark used to be an admin channel only; now the Chatbot page can use it too. Covered here:
  1. The channel registry lists it in one module, with every capability a customer bot needs
     (groups, text, files, replying from the inbox).
  2. One account secret, "cli_... SECRET [lark|feishu]", is parsed and checked against Lark,
     then Feishu.
  3. An app the admin Lark channel already uses is refused, because Lark splits one app's
     events between its connections.
  4. The transport finds the right cloud on its own when the secret does not name one.
  5. In customer mode group messages reach the bot without an @mention (the chatbot decides
     whether to answer), the inbox learns the sender's and the group's names, and a missing
     permission is asked about once and then remembered.
  6. A reply from the inbox goes out through the same Lark API.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-larkbot-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import localefmt  # noqa: E402

localefmt.dat_ngon_ngu_yeu_cau('vi')

import bot_images  # noqa: E402
import channels  # noqa: E402
import config  # noqa: E402
import lark_bot  # noqa: E402
from channels import lark  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = '' if cond else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def reply(payload, status=200):
    return httpx.Response(status, json=payload)


NO_PERMISSION = {'code': 99991672, 'msg': 'no permission'}


class FakeLarkCloud:
    """Answers the few Open API calls the bot makes, for both clouds, and logs every request."""

    # cloud -> app_id -> app_secret
    apps = {'lark': {'cli_lark': 's1', 'cli_nobot': 's3'}, 'feishu': {'cli_feishu': 's2'}}

    def __init__(self):
        self.calls = []
        self.granted = {'contact': True, 'chat': True}

    def lookups(self):
        """How many name lookups (user or group) have been made so far."""
        return sum(1 for call in self.calls if '/contact/' in call[2] or '/im/v1/chats/' in call[2])

    def __call__(self, request):
        cloud = 'feishu' if 'feishu.cn' in str(request.url) else 'lark'
        path = request.url.path
        query = request.url.query.decode() if request.url.query else ''
        self.calls.append((cloud, request.method, path, query))
        body = json.loads(request.content.decode() or '{}') if request.content else {}
        auth = request.headers.get('authorization', '')

        if path.endswith('/tenant_access_token/internal'):
            app_id = body.get('app_id')
            if self.apps[cloud].get(app_id) != body.get('app_secret'):
                return reply({'code': 10003, 'msg': 'invalid param'})
            return reply({'code': 0, 'tenant_access_token': f't-{cloud}-{app_id}', 'expire': 7200})
        if path == '/open-apis/bot/v3/info':
            if 'cli_nobot' in auth:
                return reply({'code': 99991672, 'msg': 'app has no bot ability'})
            return reply({'code': 0, 'bot': {'open_id': 'ou_bot', 'app_name': 'Shop Bot'}})
        if path.startswith('/open-apis/contact/v3/users/'):
            if not self.granted['contact']:
                return reply(NO_PERMISSION)
            return reply({'code': 0, 'data': {'user': {'name': 'Anna Müller'}}})
        if path.startswith('/open-apis/im/v1/chats/'):
            if not self.granted['chat']:
                return reply(NO_PERMISSION)
            return reply({'code': 0, 'data': {'name': 'Kunden Gruppe'}})
        if path == '/open-apis/im/v1/messages':
            return reply({'code': 0, 'data': {'message_id': 'om_sent', 'body': body}})
        return reply({'code': 404, 'msg': 'not mocked'}, status=404)


CLOUD = FakeLarkCloud()
RealAsyncClient = httpx.AsyncClient
MOCK_TRANSPORT = httpx.MockTransport(CLOUD)


class MockedAsyncClient(RealAsyncClient):
    """Every httpx.AsyncClient made while the test runs talks to FakeLarkCloud."""

    def __init__(self, *args, **kwargs):
        kwargs['transport'] = MOCK_TRANSPORT
        super().__init__(*args, **kwargs)


def verify(secret):
    return asyncio.run(lark.verify_token(secret))


def text_event(chat_type, text='Hallo, gibt es das in Blau?', mid='om_1', mentions=None):
    """An im.message.receive_v1 envelope from Anna, in the group chat or in a private chat."""
    message = {
        'message_id': mid,
        'chat_id': 'oc_g1' if chat_type == 'group' else 'oc_p1',
        'chat_type': chat_type,
        'message_type': 'text',
        'content': json.dumps({'text': text}),
        'mentions': mentions or [],
    }
    return {
        'header': {'event_type': 'im.message.receive_v1', 'event_id': 'e-' + mid},
        'event': {
            'sender': {'sender_type': 'user', 'sender_id': {'open_id': 'ou_anna'}},
            'message': message,
        },
    }


async def deliver(bot, envelope):
    """Feed one event to `bot` and return what it would have dispatched to the chatbot."""
    dispatched = []

    async def capture(client, chat, text, meta):
        dispatched.append((chat, text, dict(meta)))

    bot._dispatch = capture
    async with httpx.AsyncClient() as client:
        await bot._on_event(client, envelope)
    return dispatched


def customer_transport(secret='cli_lark s1'):
    return lark.Transport(secret, '', None, giau_trang_thai=True)


def registry_entry():
    spec = channels.spec('lark')
    check(
        'Lark is in the channel registry as a token bot',
        spec is not None and spec.kind == 'bot' and 'lark' in channels.bot_token_ids(),
    )
    check(
        'capabilities: groups, text, files, reply from the inbox, attach a bot',
        all(spec.nl(cap) for cap in ('nhom', 'gui_chu', 'gui_file', 'tra_loi_tu_naota', 'bot')),
        spec.nang_luc,
    )
    card = next(item for item in channels.cho_giao_dien() if item['id'] == 'lark')
    check(
        'the Chatbot page gets the setup line and the Lark logo',
        'App ID' in card['lay_token'] and card['logo'] == 'lark' and card['co_nhom'],
    )
    check(
        'a customer bot on Lark sends the images it writes',
        bot_images.channel_sends_files('lark'),
    )


def account_secret():
    check(
        'parse: id, secret, no cloud',
        lark.parse_token(' cli_a  sec ') == {'app_id': 'cli_a', 'app_secret': 'sec', 'domain': ''},
    )
    check(
        'parse: a trailing cloud word pins the cloud',
        lark.parse_token('cli_a sec Feishu')
        == {'app_id': 'cli_a', 'app_secret': 'sec', 'domain': 'feishu'},
    )
    result = verify('cli_lark s1')
    check(
        'verify: a Lark app',
        result.get('ok')
        and result['username'] == 'cli_lark'
        and result['bot_name'] == 'Shop Bot'
        and result['account_type'] == 'Lark'
        and result['vao_duoc_nhom'],
        result,
    )
    result = verify('cli_feishu s2')
    check(
        'verify: a Feishu app is found without the cloud word',
        result.get('ok') and result['account_type'] == 'Feishu',
        result,
    )
    CLOUD.calls.clear()
    result = verify('cli_feishu s2 feishu')
    check(
        'verify: a pinned cloud asks only that cloud',
        result.get('ok') and {call[0] for call in CLOUD.calls} == {'feishu'},
        CLOUD.calls,
    )
    for name, secret, must_mention in (
        ('verify: wrong secret says so and points at Feishu', 'cli_lark wrong', 'feishu'),
        ('verify: an app without the Bot feature gets the exact fix', 'cli_nobot s3', 'Bot'),
        ('verify: a missing secret is caught before any call', 'cli_lark', 'App Secret'),
    ):
        result = verify(secret)
        check(name, not result.get('ok') and must_mention in result['error'], result)


def admin_app_is_refused():
    config.update_settings({'lark': {'app_id': 'cli_lark'}})
    result = verify('cli_lark s1')
    check(
        "verify: the admin channel's app is refused",
        not result.get('ok') and 'kênh admin' in result['error'],
        result,
    )
    config.update_settings({'lark': {'app_id': ''}})


async def tenant_token_for(secret):
    transport = customer_transport(secret)
    async with httpx.AsyncClient() as client:
        token = await transport._tenant_token(client)
    return transport, token


def transport_finds_its_cloud():
    transport, token = asyncio.run(tenant_token_for('cli_feishu s2'))
    check(
        'transport: a Feishu app with no cloud word switches to Feishu and stays there',
        token == 't-feishu-cli_feishu'
        and transport.domain == 'feishu'
        and transport.base == lark_bot.DOMAINS['feishu'],
        (token, transport.domain),
    )
    try:
        asyncio.run(tenant_token_for('cli_feishu s2 lark'))
        stayed_pinned = False
    except RuntimeError:
        stayed_pinned = True
    check("transport: a pinned cloud is never switched behind the owner's back", stayed_pinned)
    check(
        'transport: customer mode, no allow-list',
        transport.giau_trang_thai and not transport.chat_ids,
    )


def customer_mode_events():
    bot = customer_transport()
    CLOUD.calls.clear()
    dispatched = asyncio.run(deliver(bot, text_event('group')))
    check(
        'customer bot: a group message without @mention still reaches the chatbot',
        len(dispatched) == 1,
        dispatched,
    )
    meta = dispatched[0][2] if dispatched else {}
    check(
        "customer bot: the inbox gets the sender's name and the group's name",
        meta.get('user_name') == 'Anna Müller' and meta.get('chat_title') == 'Kunden Gruppe',
        meta,
    )
    first_lookups = CLOUD.lookups()
    asyncio.run(deliver(bot, text_event('group', mid='om_2')))
    later_lookups = CLOUD.lookups()
    check(
        'customer bot: names are cached, not asked on every message',
        first_lookups == 2 and later_lookups == 2,
        (first_lookups, later_lookups),
    )

    CLOUD.granted.update(contact=False, chat=False)
    dispatched = asyncio.run(deliver(customer_transport(), text_event('private', mid='om_3')))
    check(
        'customer bot: without the contact permission the message still goes through, id kept',
        len(dispatched) == 1
        and dispatched[0][2].get('user_name') == ''
        and dispatched[0][2].get('user_id') == 'ou_anna',
        dispatched,
    )
    CLOUD.granted.update(contact=True, chat=True)

    admin = lark_bot.LarkBot({'app_id': 'cli_lark', 'app_secret': 's1'}, 'ou_anna', None)
    CLOUD.calls.clear()
    dispatched = asyncio.run(deliver(admin, text_event('group', mid='om_4')))
    check(
        'admin channel unchanged: a group message without @mention is ignored, no name lookups',
        dispatched == [] and not any('/contact/' in call[2] for call in CLOUD.calls),
        (dispatched, CLOUD.calls),
    )


def reply_from_the_inbox():
    CLOUD.calls.clear()
    ok, err = asyncio.run(
        channels.gui('lark', {'token': 'cli_lark s1'}, 'oc_g1', 'Ja, in Blau ab Lager.', 'group')
    )
    sent = [call for call in CLOUD.calls if call[2] == '/open-apis/im/v1/messages']
    check(
        'reply from the inbox reaches the Lark chat',
        ok and not err and sent and 'receive_id_type=chat_id' in sent[0][3],
        (ok, err, CLOUD.calls),
    )
    ok, err = asyncio.run(channels.gui('lark', {'token': ''}, 'oc_g1', 'x'))
    check('an account without credentials says so', not ok and 'App ID' in err, err)


httpx.AsyncClient = MockedAsyncClient
try:
    registry_entry()
    account_secret()
    admin_app_is_refused()
    transport_finds_its_cloud()
    customer_mode_events()
    reply_from_the_inbox()
finally:
    httpx.AsyncClient = RealAsyncClient

for source in (SERVER / 'channels' / 'lark.py', SERVER / 'lark_bot.py', Path(__file__)):
    check(f'no em dash in {source.name}', chr(0x2014) not in source.read_text(encoding='utf-8'))

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
