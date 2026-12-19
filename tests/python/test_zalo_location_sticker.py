"""Personal Zalo: a shared location, and a sticker sent on its own in a private chat, both reach the bot.

    python tests/run.py zalo_location_sticker      (offline)

A location (`chat.location.new`) used to be stored as "other" and never answered, so a customer who
was asked to pin an address for the delivery fee heard nothing back. A lone sticker in a private chat
(a "hi" to start talking) was lost as well, because the merged turn had no words. Covered here:
1. A location turns into a text event with its coordinates, written the way every other channel writes
   them, plus `metadata.location`, whatever shape naota-zalo or an older MCP delivers.
2. The bot receives a location like a text, and it merges with the words around it.
3. A lone sticker in a private chat reaches the bot at most once per `STICKER_TURN_GAP`, merged or not;
   in a group it is still ignored, and next to words it adds nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zloc-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import conversations  # noqa: E402,F401
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


CONNECTION = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo'}
THREAD_NAMES = {'t1': {'name': 'Lan', 'type': 'dm'}}
STICKER_TEXT = '[chat.sticker: {"id":23037,"catId":10398,"type":7}]'
LOCATION_TEXT = '[location: 10.7769, 106.7009 - 12 Nguyễn Huệ]'


def normalise(number, **fields):
    """Run one raw MCP message from Lan in thread t1 through chuan_hoa_tin."""
    raw = {
        'id': f'm{number}',
        'threadId': 't1',
        'threadType': 'dm',
        'senderId': 't1',
        'senderName': 'Lan',
        'timestamp': int(time.time() * 1000),
        **fields,
    }
    return zc.chuan_hoa_tin(CONNECTION, raw, THREAD_NAMES)


def location_shapes():
    event = normalise(
        1,
        type='chat.location.new',
        text='[chat.location.new: {"params":"{\\"latitude\\":10.776889,\\"longitude\\":106.700806}"}]',
        attachment={'type': 'chat.location.new', 'url': None, 'description': None},
    )
    check(
        "CANARY: a location becomes a text event (it used to be 'other')",
        event and event['message_type'] == 'text',
        event,
    )
    check(
        'the text holds the coordinates',
        event and event['text'] == '[location: 10.776889, 106.700806]',
        event and event['text'],
    )
    location = event['metadata'].get('location', {}) if event else {}
    check(
        'metadata.location has lat and lng',
        event and location.get('lat') == 10.776889 and location.get('lng') == 106.700806,
        event and event['metadata'],
    )

    event = normalise(
        2,
        type='chat.location.new',
        text='12 Nguyễn Huệ, Quận 1',
        attachment={
            'type': 'chat.location.new',
            'url': 'https://maps.google.com/maps?q=10.7769,106.7009',
            'description': '12 Nguyễn Huệ, Quận 1',
        },
    )
    check(
        'a map link supplies the coordinates and the title supplies the address',
        event and event['text'] == '[location: 10.7769, 106.7009 - 12 Nguyễn Huệ, Quận 1]',
        event and event['text'],
    )

    event = normalise(
        3,
        msgType='chat.location.new',
        content={'title': 'Nhà riêng', 'params': {'lat': '21.0285', 'lng': '105.8542'}},
    )
    check(
        'raw content with a params dict from an older MCP works too',
        event
        and event['text'] == '[location: 21.0285, 105.8542 - Nhà riêng]'
        and event['message_type'] == 'text',
        event,
    )

    event = normalise(4, type='chat.location.new', text='[chat.location.new]')
    check(
        'without any coordinates it is still a text the bot can see',
        event and event['message_type'] == 'text' and event['text'] == '[location]',
        event,
    )

    sticker = normalise(5, type='chat.sticker', text=STICKER_TEXT)
    # From the PR 2223 review: numbers are read in full, and prices in a place name are not coordinates.
    check(
        'a scaled latitude is rejected instead of being truncated',
        zc._coordinates(['{"latitude":10776900,"longitude":106700900}']) is None,
    )
    check(
        'prices in a title are not taken as coordinates',
        zc._coordinates(['Kho 12.500, 30.000d']) is None,
    )
    check(
        'a map link with only a few decimals still works',
        zc._coordinates(['@10.77,106.70,15z']) == (10.77, 106.7),
    )
    check(
        'a sticker stays a sticker event', sticker and sticker['message_type'] == 'sticker', sticker
    )
    event = normalise(6, type='text', text='Giao tới 10.5, 106.5 nha')
    check(
        'an ordinary text that contains numbers is left alone',
        event
        and event['text'] == 'Giao tới 10.5, 106.5 nha'
        and 'location' not in event['metadata'],
        event,
    )


event_numbers = itertools.count(1)


def inbox_event(kind, text='', chat='t1', group=False):
    return {
        'chat_type': 'group' if group else 'private',
        'message_type': kind,
        'text': text,
        'external_chat_id': chat,
        'sender_id': 'u9' if group else chat,
        'sender_name': 'Lan',
        'created_at': time.time(),
        'metadata': {},
        'external_message_id': f'x{next(event_numbers)}',
        'sender_type': 'customer',
        'account_id': 'zalo-1',
    }


def merging():
    merged = zc.gop_tin(
        [inbox_event('text', LOCATION_TEXT), inbox_event('text', 'ship tới đây bao nhiêu')]
    )
    check(
        'a location followed by a question merge into one text turn',
        merged['message_type'] == 'text'
        and LOCATION_TEXT in merged['text']
        and 'ship tới đây bao nhiêu' in merged['text'],
        merged,
    )
    merged = zc.gop_tin(
        [inbox_event('sticker', STICKER_TEXT), inbox_event('sticker', STICKER_TEXT)]
    )
    check(
        "CANARY: only stickers give a 'sticker' turn",
        merged['message_type'] == 'sticker' and not merged['text'],
        merged,
    )
    merged = zc.gop_tin([inbox_event('sticker', STICKER_TEXT), inbox_event('text', 'chào shop')])
    check(
        'a sticker beside words adds nothing to them',
        merged['message_type'] == 'text' and merged['text'] == 'chào shop',
        merged,
    )


bot_turns = []


async def fake_mcp(conn, tool, args):
    return {'success': True} if tool == 'zalo_send_message' else {}


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
zc.start = lambda: True


async def answer(text, meta, progress):
    bot_turns.append((text, dict(meta)))
    return {'text': 'Dạ em chào chị ạ.', 'files': []}


def first_turn_text():
    return bot_turns[0][0] if bot_turns else ''


async def live_bot():
    transport = zp.Transport(
        'zalo-1', [], answer, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    transport.start()

    def sticker_in(chat, group=False):
        return inbox_event('sticker', STICKER_TEXT, chat=chat, group=group)

    await transport.xu_ly(inbox_event('text', LOCATION_TEXT))
    check(
        'CANARY: a location in a private chat reaches the bot',
        len(bot_turns) == 1 and LOCATION_TEXT in bot_turns[0][0],
        bot_turns,
    )

    bot_turns.clear()
    await transport.xu_ly(zc.gop_tin([sticker_in('t2')]))
    check(
        'CANARY: a merged private turn of only a sticker reaches the bot',
        len(bot_turns) == 1,
        bot_turns,
    )
    text = first_turn_text()
    check(
        "it says a sticker was sent instead of passing Zalo's raw data",
        'sticker' in text and 'catId' not in text,
        text,
    )

    bot_turns.clear()
    await transport.xu_ly(zc.gop_tin([sticker_in('t2')]))
    check('a second lone sticker inside STICKER_TURN_GAP gets no answer', not bot_turns, bot_turns)

    bot_turns.clear()
    await transport.xu_ly(sticker_in('t3'))
    text = first_turn_text()
    check(
        'a single sticker event that skipped the merge wait also reaches the bot',
        len(bot_turns) == 1 and 'catId' not in text,
        bot_turns,
    )

    bot_turns.clear()
    zp._STICKER_TURNS[('zalo-1', 't3')] = time.time() - zp.STICKER_TURN_GAP - 1
    await transport.xu_ly(sticker_in('t3'))
    check(
        'once STICKER_TURN_GAP has passed a sticker is answered again',
        len(bot_turns) == 1,
        bot_turns,
    )

    bot_turns.clear()
    await transport.xu_ly(sticker_in('g1', group=True))
    check('a lone sticker in a group is still not answered', not bot_turns, bot_turns)
    transport.stop()


location_shapes()
merging()
asyncio.run(live_bot())

for path in (
    Path(__file__),
    ROOT / 'server' / 'zalo_personal_channel.py',
    ROOT / 'server' / 'channels' / 'zalo_personal.py',
):
    content = path.read_text(encoding='utf-8')
    check(
        f'no em or en dash in {path.name}',
        chr(0x2014) not in content and chr(0x2013) not in content,
    )

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
