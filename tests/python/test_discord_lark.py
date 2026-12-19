"""The Discord and Lark/Feishu admin channels.

    python tests/run.py discord_lark

No network: a local WebSocket server plays both platforms. Covered, worst breakage first:

  1. Lark's wire format. Frames are protobuf (`pbbp2.Frame`) encoded by hand, and the bytes must
     equal what the official SDK writes. Each data frame must be acknowledged with
     `{"code": 200}` or Lark sends it again, and an event split over several frames must be put
     back together before it is read.
  2. Both channels FAIL CLOSED, like Slack: an empty allow-list lets nobody in and strangers get a
     pairing code. The allow-list names PEOPLE (Discord user id, Lark open_id), never chats.
  3. Discord's gateway: identify with NO privileged intent, heartbeat, accept READY, answer DMs
     and mentions, ignore bots and server chatter, and STOP retrying on a bad token (close 4004)
     rather than hammering Discord forever.
  4. Settings: new secrets are encrypted at rest, masked when read, kept when the form sends
     nothing; saving through /settings restarts the right channel. Lark defaults to the
     international cloud.
  5. Background results return on the channel that asked (discord:/lark: prefixes).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dclark-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import websockets  # noqa: E402

import channel_context  # noqa: E402
import discord_bot  # noqa: E402
import lark_bot  # noqa: E402
import owner_channels  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{detail!r}]'))
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


def raises_value_error(action):
    try:
        action()
    except ValueError:
        return True
    return False


async def wait_briefly(event, seconds):
    try:
        await asyncio.wait_for(event.wait(), seconds)
    except asyncio.TimeoutError:
        pass


# ---------------------------------------------------------------- part 1: Lark frame codec
EVENT_HEADERS = {'type': 'event', 'message_id': 'm-1', 'sum': '1', 'seq': '0', 'trace_id': 't'}
sample_frame = {
    'seq_id': 7,
    'log_id': 2**40 + 3,
    'service': 1234,
    'method': 1,
    'headers': EVENT_HEADERS,
    'payload': json.dumps({'x': 'Xin chào'}).encode(),
    'log_id_new': 'new-1',
}
decoded = lark_bot.decode_frame(lark_bot.encode_frame(sample_frame))
check(
    'frame round-trips every field',
    all(decoded[key] == sample_frame[key] for key in sample_frame),
    decoded,
)

# Byte for byte what the official SDK (lark-oapi 1.7.3, protobuf) emits as its ping: SeqID 0,
# LogID 0, service 42, method 0, a single header type=ping. Field order and wire types must agree.
SDK_PING = bytes.fromhex('0800' '1000' '182a' '2000' '2a0c0a0474797065120470696e67')
codec_bot = lark_bot.LarkBot({'app_id': 'a', 'app_secret': 'b'}, '', None)
codec_bot._service_id = 42
our_ping = codec_bot._ping_frame()
check('ping frame is byte-identical to the official SDK', our_ping == SDK_PING, our_ping.hex())
with_unknown_field = lark_bot.encode_frame({'method': 1}) + bytes.fromhex('5005')
check(
    'unknown fields are skipped, not fatal',
    lark_bot.decode_frame(with_unknown_field)['method'] == 1,
)
check(
    'a truncated frame raises instead of returning garbage',
    raises_value_error(lambda: lark_bot.decode_frame(b'\x0a\xff')),
)

ack = lark_bot.decode_frame(codec_bot.ack_frame(sample_frame, 0.0))
check(
    "ack keeps the frame's headers, adds biz_rt, payload {code:200}",
    ack['headers']['message_id'] == 'm-1'
    and 'biz_rt' in ack['headers']
    and json.loads(ack['payload']) == {'code': 200}
    and ack['seq_id'] == 7,
    ack,
)


def split_part(seq, payload):
    headers = dict(EVENT_HEADERS, sum='2', seq=seq, message_id='big')
    return dict(sample_frame, headers=headers, payload=payload)


second_half = split_part('1', b'"b":2}')
first_half = split_part('0', b'{"a":1,')
check('first half of a split event waits', codec_bot.assemble(second_half) is None)
check(
    'second half joins in seq order, whatever order they came in',
    json.loads(codec_bot.assemble(first_half)) == {'a': 1, 'b': 2},
)

check(
    'Lark ids pick their receive_id_type by prefix',
    [lark_bot.receive_id_type(rid) for rid in ('oc_1', 'ou_2', 'on_3')]
    == ['chat_id', 'open_id', 'union_id'],
)
check(
    'Lark is the default cloud, Feishu only when picked',
    owner_channels.lark_domain('') == 'lark'
    and owner_channels.lark_domain('FEISHU') == 'feishu'
    and lark_bot.LarkBot({'app_id': 'a', 'app_secret': 'b'}, '', None).base
    == 'https://open.larksuite.com',
)


# ---------------------------------------------------------------- part 2: a Lark session
def lark_message_event(
    msg_id, text, chat_type='p2p', chat='oc_dm', sender='ou_owner', mentions=None
):
    message = {
        'message_id': msg_id,
        'chat_id': chat,
        'chat_type': chat_type,
        'message_type': 'text',
        'content': json.dumps({'text': text}),
        'mentions': mentions or [],
    }
    return {
        'schema': '2.0',
        'header': {'event_id': 'ev-' + msg_id, 'event_type': 'im.message.receive_v1'},
        'event': {
            'sender': {'sender_id': {'open_id': sender}, 'sender_type': 'user'},
            'message': message,
        },
    }


def lark_data_frame(payload, frame_id):
    headers = {'type': 'event', 'message_id': frame_id, 'sum': '1', 'seq': '0', 'trace_id': 't'}
    return lark_bot.encode_frame(
        {
            'seq_id': 1,
            'service': 99,
            'method': 1,
            'headers': headers,
            'payload': json.dumps(payload).encode(),
        }
    )


BOT_MENTION = [{'key': '@_user_1', 'id': {'open_id': 'ou_bot'}}]
LARK_INBOUND = (
    (lark_message_event('om_1', 'doanh thu hôm nay?'), 'f1'),
    (lark_message_event('om_1', 'doanh thu hôm nay?'), 'f1-redelivered'),
    (
        lark_message_event(
            'om_2', '@_user_1 báo cáo tuần', chat_type='group', chat='oc_grp', mentions=BOT_MENTION
        ),
        'f2',
    ),
    (lark_message_event('om_3', 'hai người nói chuyện', chat_type='group', chat='oc_grp'), 'f3'),
    (lark_message_event('om_4', '!stop'), 'f4'),
)


async def lark_session():
    acks, pings, dispatched = [], [], []
    all_acked = asyncio.Event()

    async def fake_lark(ws):
        for event, frame_id in LARK_INBOUND:
            await ws.send(lark_data_frame(event, frame_id))
        try:
            async for raw in ws:
                frame = lark_bot.decode_frame(raw)
                (pings if frame['method'] == 0 else acks).append(frame)
                if len(acks) >= 5:
                    all_acked.set()
        except websockets.exceptions.ConnectionClosed:
            pass

    async with websockets.serve(fake_lark, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        bot = lark_bot.LarkBot({'app_id': 'cli_x', 'app_secret': 's', 'domain': 'lark'}, '', None)
        bot.bot_id = 'ou_bot'

        async def record_dispatch(client, chat, text, meta=None):
            dispatched.append((chat, text, meta['chat_type'], meta['user_id'], meta['mentioned']))

        async def local_endpoint(client):
            bot._service_id = 99
            return f'ws://127.0.0.1:{port}/?device_id=d&service_id=99'

        async def always_known(client):
            return True

        bot._dispatch = record_dispatch
        bot._endpoint = local_endpoint
        bot._whoami = always_known
        bot.start()
        await wait_briefly(all_acked, 5)
        await asyncio.sleep(0.2)
        final_status = bot.status
        bot.stop()
    return acks, pings, dispatched, final_status


acks, pings, lark_dispatched, lark_status = run(lark_session())
check('Lark: connected status after the socket opens', lark_status == 'polling', lark_status)
check(
    'Lark: every data frame is acknowledged with code 200',
    len(acks) == 5 and all(json.loads(frame['payload']) == {'code': 200} for frame in acks),
    len(acks),
)
check(
    'Lark: a ping goes out on connect, as a control frame with the service id',
    pings and pings[0]['headers'].get('type') == 'ping' and pings[0]['service'] == 99,
    pings[:1],
)
lark_texts = [entry[1] for entry in lark_dispatched]
check(
    'Lark: DM answered, sender open_id is the user id',
    ('oc_dm', 'doanh thu hôm nay?', 'private', 'ou_owner', False) in lark_dispatched,
    lark_dispatched,
)
check(
    'Lark: a redelivered event is answered once',
    lark_texts.count('doanh thu hôm nay?') == 1,
    lark_dispatched,
)
check(
    'Lark: a group mention is answered with the @_user_1 key stripped',
    ('oc_grp', 'báo cáo tuần', 'group', 'ou_owner', True) in lark_dispatched,
    lark_dispatched,
)
check(
    'Lark: group chatter without a mention is ignored',
    'hai người nói chuyện' not in lark_texts,
    lark_dispatched,
)
check('Lark: !stop becomes /stop', '/stop' in lark_texts, lark_dispatched)

rich_post = {
    'message_type': 'post',
    'content': json.dumps(
        {
            'title': 'Tiêu đề',
            'content': [[{'tag': 'text', 'text': 'dòng một'}], [{'tag': 'a', 'href': 'https://x'}]],
        }
    ),
    'mentions': [],
}
check(
    'Lark: rich-text (post) messages read as text',
    run(codec_bot.message_text(None, rich_post, {})) == 'Tiêu đề\ndòng một\nhttps://x',
)


class HandshakeRefused(Exception):
    headers = {'handshake-status': '514', 'handshake-msg': 'too many connections'}


check(
    "Lark: a handshake refusal header becomes the owner's error",
    'too many' in lark_bot.handshake_error(HandshakeRefused()),
)


# ---------------------------------------------------------------- part 3: a Discord session
def discord_message(msg_id, channel, author, content, msg_type=0, **extra):
    return {
        'id': msg_id,
        'channel_id': channel,
        'author': author,
        'content': content,
        'type': msg_type,
        **extra,
    }


OWNER = {'id': '42', 'username': 'quy'}
DISCORD_INBOUND = [
    discord_message('1', 'dm1', OWNER, 'hello'),
    discord_message('1', 'dm1', OWNER, 'hello'),  # the same message delivered twice
    discord_message('2', 'c1', {'id': '42'}, 'people talking', guild_id='g'),
    discord_message(
        '3', 'c1', {'id': '42'}, '<@999> sales?', guild_id='g', mentions=[{'id': '999'}]
    ),
    discord_message('4', 'dm1', {'id': '7', 'bot': True}, 'beep'),
    discord_message('5', 'dm1', {'id': '42'}, '!new'),
    discord_message('6', 'dm1', {'id': '42'}, 'pinned', msg_type=6),
]
READY_EVENT = {
    'op': 0,
    's': 1,
    't': 'READY',
    'd': {
        'session_id': 'sess',
        'resume_gateway_url': '',
        'user': {'id': '999', 'username': 'naota'},
    },
}


async def discord_session(close_code=None):
    received, dispatched = [], []
    identified = asyncio.Event()

    async def after_identify(ws):
        if close_code:
            await ws.close(code=close_code)
            return False
        await ws.send(json.dumps(READY_EVENT))
        for offset, message in enumerate(DISCORD_INBOUND):
            event = {'op': 0, 's': 2 + offset, 't': 'MESSAGE_CREATE', 'd': message}
            await ws.send(json.dumps(event))
        return True

    async def fake_gateway(ws):
        await ws.send(json.dumps({'op': 10, 'd': {'heartbeat_interval': 150}}))
        try:
            async for raw in ws:
                payload = json.loads(raw)
                received.append(payload)
                opcode = payload.get('op')
                if opcode == 1:
                    await ws.send(json.dumps({'op': 11}))
                if opcode == 2:
                    identified.set()
                    if not await after_identify(ws):
                        return
        except websockets.exceptions.ConnectionClosed:
            pass

    async with websockets.serve(fake_gateway, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        bot = discord_bot.DiscordBot('Bot tok.en', '', None)

        async def record_dispatch(client, chat, text, meta=None):
            dispatched.append((chat, text, meta['chat_type'], meta['user_id']))

        async def known_bot(client):
            bot.bot_id = '999'
            return True

        async def local_gateway(client):
            return f'ws://127.0.0.1:{port}'

        bot._dispatch = record_dispatch
        bot._whoami = known_bot
        bot._gateway_url = local_gateway
        bot.start()
        await wait_briefly(identified, 5)
        await asyncio.sleep(0.6)
        task_finished = bot._task.done() if bot._task else True
        snapshot = (bot.status, bot.last_error, task_finished)
        bot.stop()
    return received, dispatched, snapshot


received, discord_dispatched, discord_state = run(discord_session())
identifies = [payload for payload in received if payload.get('op') == 2]
check(
    "Discord: token given as 'Bot xxx' is cleaned",
    discord_bot.DiscordBot('Bot abc', '', None).token == 'abc',
)
PRIVILEGED_INTENTS = (1 << 1) | (1 << 8) | (1 << 15)
check(
    'Discord: identifies once, without any privileged intent',
    len(identifies) == 1
    and identifies[0]['d']['intents'] == discord_bot.INTENTS
    and not identifies[0]['d']['intents'] & PRIVILEGED_INTENTS,
    identifies,
)
opcodes = [payload.get('op') for payload in received]
check('Discord: heartbeats are sent', 1 in opcodes, opcodes)
check('Discord: READY marks the channel running', discord_state[0] == 'polling', discord_state)
discord_texts = [entry[1] for entry in discord_dispatched]
check(
    'Discord: DM answered once',
    discord_dispatched.count(('dm1', 'hello', 'private', '42')) == 1,
    discord_dispatched,
)
check(
    'Discord: server chatter without a mention is ignored',
    'people talking' not in discord_texts,
    discord_dispatched,
)
check(
    'Discord: a mention is answered with the mention stripped',
    ('c1', 'sales?', 'group', '42') in discord_dispatched,
    discord_dispatched,
)
check(
    'Discord: other bots and system messages are ignored',
    not any(text in ('beep', 'pinned') for text in discord_texts),
    discord_dispatched,
)
check('Discord: !new becomes /new', '/new' in discord_texts, discord_dispatched)

_, _, closed_state = run(discord_session(close_code=4004))
check(
    'Discord: close 4004 (bad token) stops retrying and says why',
    closed_state[0] == 'error' and closed_state[2] and 'token' in closed_state[1].lower(),
    closed_state,
)

pieces = discord_bot._chunks('```\n' + 'x = 1\n' * 500 + '```')
check(
    'Discord: long answers split under 2000 characters',
    all(len(piece) <= 2000 for piece in pieces) and len(pieces) > 1,
)
check(
    'Discord: a code block cut in two stays a code block on both sides',
    all(piece.count('```') % 2 == 0 for piece in pieces),
    [piece[:10] + '...' + piece[-10:] for piece in pieces],
)


# ---------------------------------------------------------------- part 4: pairing, prefixes, context
fake_settings = {
    'discord': {'enabled': True, 'bot_token': 't', 'allow': ''},
    'lark': {'enabled': True, 'app_id': 'cli', 'app_secret': 's', 'allow': 'ou_owner'},
}


def merge_into_fake(patch):
    for section, values in patch.items():
        fake_settings.setdefault(section, {}).update(values)


for channel in owner_channels.ALL:
    channel.wire(
        read_settings=lambda: json.loads(json.dumps(fake_settings)),
        update_settings=merge_into_fake,
    )
DISCORD, LARK = owner_channels.DISCORD, owner_channels.LARK
refusal = DISCORD.precheck('hi', {'user_id': '42', 'chat_id': 'dm1', 'user_name': 'Lan'})
check(
    'Discord control: empty allow-list blocks everyone, gives a pairing code',
    refusal is not None and DISCORD.queue.get('42', {}).get('ma', 'x') in refusal['reply'],
    refusal,
)
check(
    'the refusal names the renamed page',
    'Kênh Admin' in refusal['reply'] or 'Admin channels' in refusal['reply'],
    refusal,
)
DISCORD.allow('42', True)
check(
    'Discord: after Allow the user passes in any channel',
    DISCORD.precheck('hi', {'user_id': '42', 'chat_id': 'c9'}) is None,
)
check(
    'Lark: allowed by open_id, not by chat id',
    LARK.precheck('hi', {'user_id': 'ou_owner', 'chat_id': 'oc_x'}) is None
    and LARK.precheck('hi', {'user_id': 'ou_other', 'chat_id': 'oc_x'}) is not None,
)
check(
    'by_prefix finds discord: and lark:',
    owner_channels.by_prefix('discord:dm1') == (DISCORD, 'dm1')
    and owner_channels.by_prefix('lark:oc_1') == (LARK, 'oc_1'),
)
check(
    'Discord and Lark trust the chat id a turn produced (a DM channel is not a user id)',
    DISCORD.trust_turn_ids and LARK.trust_turn_ids and not owner_channels.WHATSAPP.trust_turn_ids,
)
for source, own_rule in (('discord', '2000 characters'), ('lark', 'has NO tables')):
    block = channel_context.build_channel_block(
        source, {'chat_id': f'{source}:X', 'chat_type': 'group', 'user_name': 'An'}
    )
    check(
        f'context block for {source}: keeps the {source}: prefix and its own rule',
        f'`{source}:`' in block and own_rule in block,
        block[-600:],
    )


# ---------------------------------------------------------------- part 5: settings and routing
import config as cfgmod  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

for channel in owner_channels.ALL:
    channel.wire(read_settings=cfgmod.read_settings, update_settings=cfgmod.update_settings)
client = TestClient(main.app, base_url='http://localhost')


def save_section(section, values):
    client.post('/settings', data={'section': section, 'data': json.dumps(values)})


check(
    'new secrets are encrypted at rest',
    {'discord.bot_token', 'lark.app_secret'} <= set(cfgmod._SECRET_PATHS),
)
check(
    'Lark settings default to the international cloud',
    cfgmod.read_settings().get('lark', {}).get('domain') == 'lark',
)
save_section(
    'lark',
    {
        'enabled': False,
        'app_id': '  cli_abc  ',
        'app_secret': 'sec-1',
        'domain': 'Feishu',
        'allow': 'ou_1;ou_2',
    },
)
save_section('lark', {'app_secret': '', 'allow': 'ou_1, ou_2'})
lark_saved = cfgmod.read_settings().get('lark', {})
check(
    'Lark: app id trimmed, domain normalised, empty secret keeps the saved one',
    lark_saved.get('app_id') == 'cli_abc'
    and lark_saved.get('domain') == 'feishu'
    and lark_saved.get('app_secret') == 'sec-1',
    lark_saved,
)
save_section('discord', {'enabled': False, 'bot_token': 'disc-123456', 'allow': '42'})
shown = client.get('/settings').json()
check(
    'GET /settings masks Discord and Lark secrets',
    shown['discord']['bot_token'].startswith('••••')
    and shown['discord']['bot_token_set']
    and shown['lark']['app_secret'].startswith('••••'),
    (shown.get('discord'), shown.get('lark')),
)
check(
    'a disabled channel does not connect',
    owner_channels.DISCORD.bot is None and owner_channels.LARK.bot is None,
)
discord_status = client.get('/discord/status').json()
check(
    '/discord/status answers in the shared shape',
    discord_status.get('configured') is True and discord_status.get('allow_ids') == ['42'],
    discord_status,
)
check(
    '/lark/test explains what is missing instead of failing silently',
    client.post('/lark/test').json().get('ok') is False,
)

delivered = []


async def capture_send(raw, text):
    delivered.append((raw, text))
    return True, ''


real_senders = (DISCORD.send_to, LARK.send_to)
DISCORD.send_to = capture_send
LARK.send_to = capture_send
loop_result = run(main._gui_qua_kenh('discord:dm1', 'done'))
reminder_result = run(main._tg_send_to('lark:oc_1', 'reminder'))
DISCORD.send_to, LARK.send_to = real_senders
check(
    'loop/Kanban result for discord:... goes to Discord',
    loop_result == (True, '') and ('dm1', 'done') in delivered,
    delivered,
)
check(
    'reminder for lark:... goes to Lark',
    reminder_result == (True, '') and ('oc_1', 'reminder') in delivered,
    delivered,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
