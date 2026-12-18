"""Personal Zalo: the bot waits until the customer stops typing, then answers ONCE.

    python tests/run.py cho_khach_nhan_xong      (offline, fake MCP)

The ask: customers often split one thought over several messages ("Thầy ơi" / "cho em hỏi" /
"lớp 9 còn chỗ không ạ"). Handing each over at once makes the bot reply to the greeting before
the question arrives, which gives it away as a machine. Private messages are now grouped per chat
and only handed over once the customer has been quiet for `CHO_KHACH_IM` seconds, confirmed by a
read pass.

Nothing here waits on the clock: message times are back-dated, and the release time is passed
to `xa_hang_cho` by hand.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpcho-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_gateway  # noqa: E402
import channels  # noqa: E402,F401
import conversations  # noqa: E402,F401
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo của tôi', 'connector_id': 'zalo'}
PRIVATE_THREADS = ('u1', 'u2', 'u3', 'u4')
sent = []  # every zalo_send_message call
inbox = []  # what the fake MCP returns on the next read
turns = []  # every (text, meta) handed to the answer function
message_numbers = itertools.count(1)
last_message_id = {'value': ''}


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        threads = [{'threadId': t, 'name': 'Khách ' + t, 'type': 'user'} for t in PRIVATE_THREADS]
        return {'threads': threads + [{'threadId': 'g1', 'name': 'Nhóm', 'type': 'group'}]}
    if tool == 'zalo_get_messages':
        batch = list(inbox)
        inbox.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
# Keep the background read loop from running alongside the manual steps below (it would also drain
# `inbox`). Part 8 runs that very loop, under control.
real_start = zc.start
zc.start = lambda: True


def message(thread, text, seconds_ago, *, ours=False, group=False, kind='text', **extra):
    message_id = f'm{next(message_numbers)}'
    last_message_id['value'] = message_id
    msg = {
        'threadId': thread,
        'from': 'me' if ours else (extra.pop('from', None) or thread),
        'type': kind,
        'text': text,
        'id': message_id,
        'ts': int((time.time() - seconds_ago) * 1000),
        'threadType': 1 if group else 0,
    }
    if ours:
        msg['isSelf'] = True
    msg.update(extra)
    return msg


async def record_answer(text, meta, progress):
    turns.append((text, dict(meta)))
    return {'text': 'Dạ thầy chào anh chị ạ', 'files': []}


def start_transport():
    transport = zp.Transport(
        'zalo-1', [], record_answer, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    transport.start()
    return transport


async def read(*messages):
    inbox.extend(messages)
    await zc.doc_mot_lan(dict(ACCOUNT))
    await asyncio.sleep(0.2)


async def release(seconds_ahead):
    released = zc.xa_hang_cho('zalo-1', time.time() + seconds_ahead)
    await asyncio.sleep(0.2)
    return released


def clear_records():
    sent.clear()
    turns.clear()


def waiting(thread):
    return ('zalo-1', thread) in zc._GOM


def nothing_waiting():
    return not any(key[0] == 'zalo-1' for key in zc._GOM)


def nothing_happened():
    return not turns and not sent


async def three_quick_messages():
    """Three messages within 5 s: ONE turn, all three thoughts, in order."""
    await read(
        message('u1', 'Thầy ơi', 4),
        message('u1', 'cho em hỏi', 3),
        message('u1', 'lớp 9 còn chỗ không ạ', 1),
    )
    check(
        'just arrived, customer quiet for 3 s: the bot has NOT answered yet',
        nothing_happened(),
        turns,
    )
    check(
        'a waiting chat puts the account on the fast read pace',
        zc._nhip_cua('zalo-1') == zc.NHIP_NHANH,
    )
    check('short of 5 quiet seconds nothing is released', await release(2) == 0 and not turns)
    released = await release(5)
    check(
        'after 5 quiet seconds: exactly ONE turn',
        released == 1 and len(turns) == 1 and len(sent) == 1,
        (released, turns, sent),
    )
    check(
        'the turn joins all three in order with line breaks, like the bot_gateway queue',
        turns and turns[0][0] == 'Thầy ơi\ncho em hỏi\nlớp 9 còn chỗ không ạ',
        turns[:1],
    )
    check(
        'the turn carries the LAST message id (the Inbox sees it as known, no duplicate)',
        turns and turns[0][1]['message_id'] == last_message_id['value'],
        turns[:1],
    )
    check(
        'the reply goes to the right person, as a private chat',
        sent and sent[0]['threadId'] == 'u1' and sent[0]['threadType'] == 0,
        sent,
    )
    check('once released the queue is empty', nothing_waiting())


async def two_messages_far_apart():
    """Two messages 8 s apart: TWO turns."""
    clear_records()
    # With a 2 s fast pace there is always a read in between that sees 5 quiet seconds.
    await read(message('u2', 'Cho em xin lịch học', 14))
    check(
        'the first message was already 14 s quiet when read: released right after',
        len(turns) == 1,
        turns,
    )
    await read(message('u2', 'À thêm học phí nữa ạ', 6))
    check(
        'the second message, 8 s later: a second turn of its own',
        len(turns) == 2 and len(sent) == 2,
        turns,
    )
    check(
        'one message per turn',
        [t[0] for t in turns] == ['Cho em xin lịch học', 'À thêm học phí nữa ạ'],
        turns,
    )


async def owner_types_meanwhile():
    """The owner writes by hand inside the window: the bot keeps quiet."""
    clear_records()
    await read(message('u3', 'Thầy ơi', 3), message('u3', 'con em học lớp 8', 2))
    check('waiting for the customer to finish', waiting('u3'))
    await read(message('u3', 'Để thầy gọi lại cho chị nhé', 1, ours=True))
    check("the owner typing drops that chat's queue", not waiting('u3'))
    await release(30)
    check(
        'the owner typed inside the window: the bot stays quiet and spends no model turn',
        nothing_happened(),
        (turns, sent),
    )
    await read(message('u3', 'Dạ vâng ạ', 1))
    await release(30)
    check(
        'the customer keeps writing while the owner is talking: the bot still holds back',
        nothing_happened(),
        (turns, sent),
    )


async def bot_switched_off_or_restarted(transport):
    """Off mid-wait: nothing is sent. Settings saved (bot restarted): still answered once."""
    clear_records()
    await read(message('u4', 'Cho em hỏi', 3), message('u4', 'học phí bao nhiêu ạ', 2))
    check('waiting', waiting('u4'))
    transport.stop()
    check('with no bot left the read pace drops back to normal', zc._nhip_cua('zalo-1') == zc.NHIP)
    await release(30)
    check('bot off: at release time with no bot the queue is discarded', nothing_waiting())
    restarted = start_transport()
    await release(30)
    check(
        'a bot switched off mid-wait sends nothing, even after it is switched back on',
        nothing_happened(),
        (turns, sent),
    )
    clear_records()
    await read(message('u5', 'Cho em hỏi', 3), message('u5', 'lớp 9 còn chỗ không ạ', 2))
    restarted.stop()  # saving bot settings = start_bot: stop, then register again at once
    replacement = start_transport()
    await release(30)
    check(
        'CANARY: saving bot settings while the customer is typing still answers them exactly once',
        len(turns) == 1 and 'lớp 9 còn chỗ không ạ' in turns[0][0],
        turns,
    )
    return replacement


def queue_item(kind, text, message_id=None, image=None):
    item = {'message_type': kind, 'text': text, 'metadata': {'image_url': image} if image else {}}
    if message_id is not None:
        item['external_message_id'] = message_id
    return item


async def merging_rules():
    """Groups are not batched; a photo followed by text becomes a question with a photo."""
    clear_records()
    merged = zc.gop_tin(
        [
            queue_item('image', 'https://x/a.jpg', 'a', image='https://x/a.jpg'),
            queue_item('text', 'xem giúp em bài này', 'b'),
        ]
    )
    check(
        'a bare photo then text: the turn is an image message with the link, the text is the question',
        merged['message_type'] == 'image'
        and merged['metadata']['image_url'] == 'https://x/a.jpg'
        and merged['text'] == 'xem giúp em bài này',
    )
    album = zc.gop_tin(
        [
            queue_item('image', f'https://x/{n}.jpg', f'p{n}', image=f'https://x/{n}.jpg')
            for n in range(3)
        ]
    )
    check(
        'A merged album keeps every photo, the last as image_url',
        album['metadata']['image_url'] == 'https://x/2.jpg'
        and album['metadata'].get('more_images')
        == [{'url': 'https://x/0.jpg', 'msg': 'p0'}, {'url': 'https://x/1.jpg', 'msg': 'p1'}],
        album['metadata'],
    )
    sticker_then_text = zc.gop_tin(
        [
            queue_item('sticker', '[Zalo cá nhân: khách gửi sticker]'),
            queue_item('text', 'ạ'),
        ]
    )
    check(
        'voice/sticker only count as still typing and add no text', sticker_then_text['text'] == 'ạ'
    )
    check(
        'CANARY: a customer opening with many greetings still gets the real question (the last one) to the bot',
        bot_gateway.noi_tin(['Thầy ơi'] * 6 + ['lớp 9 còn chỗ không ạ']).endswith(
            'lớp 9 còn chỗ không ạ'
        ),
    )
    digits = [str(n) for n in range(9)]
    check(
        "merging keeps order and the bot_gateway queue's character limit",
        bot_gateway.noi_tin(digits) == '\n'.join(digits)
        and len(bot_gateway.noi_tin(['x' * 3000, 'y' * 3000])) <= bot_gateway.MAX_CHO_KY_TU,
    )
    zc._ID_MINH.pop('zalo-1', None)
    queue_before = zc._GOM.copy()
    await read(message('g1', 'Cả nhà ơi', 2, group=True, **{'from': 'u9'}))
    check(
        'a GROUP message never enters the queue (it goes straight through as before)',
        zc._GOM == queue_before,
    )


async def window_disabled():
    """With the window set to 0 every message is handed over at once, as it used to be."""
    clear_records()
    zc.CHO_KHACH_IM = 0
    try:
        await read(message('u1', 'Alo', 1))
        check(
            'CHO_KHACH_IM = 0: answered at once, no batching',
            len(turns) == 1 and not zc._GOM,
            (turns, zc._GOM),
        )
        check('and no fast read pace', zc._nhip_cua('zalo-1') == zc.NHIP)
    finally:
        zc.CHO_KHACH_IM = 5


def read_pace_rules():
    """Only a hot account reads fast; once it cools down it is back to 20 s."""
    zc._NONG['zalo-1'] = time.time() - zc.NONG_GIAY - 1
    check(
        'customer quiet for over 60 s with nothing waiting: back to the 20 s pace',
        zc._nhip_cua('zalo-1') == zc.NHIP,
    )
    check('an account without a bot never reads fast', zc._nhip_cua('zalo-khac') == zc.NHIP)
    check('the loop sleeps 20 s when no account is hot', zc._nhip_vong() == zc.NHIP)


async def real_read_loop():
    """The real loop (scaled-down pace): only the hot account reads fast.

    zalo-1 has a bot and just got a private customer message; zalo-2 only records to the Inbox.
    """
    reads_per_account = {'zalo-1': 0, 'zalo-2': 0}
    saved_mcp, saved_accounts, saved_settings = zc._goi, zc._ket_noi, zc._cau_hinh
    saved_paces = (zc.NHIP, zc.NHIP_NHANH)

    async def counting_mcp(conn, tool, args):
        if tool == 'zalo_get_messages':
            reads_per_account[conn['id']] += 1
            return {'messages': [], 'nextCursor': '1'}
        return await saved_mcp(conn, tool, args)

    zc._goi = counting_mcp
    zc._ket_noi = lambda: [
        dict(ACCOUNT),
        {'id': 'zalo-2', 'label': 'Zalo hai', 'connector_id': 'zalo'},
    ]
    zc._cau_hinh = lambda: {'zalo-2': True}
    zc.NHIP, zc.NHIP_NHANH = 1.0, 0.25
    zc._NONG['zalo-1'] = time.time()
    try:
        real_start()
        await asyncio.sleep(2.2)
    finally:
        zc.stop()
        zc._goi, zc._ket_noi, zc._cau_hinh = saved_mcp, saved_accounts, saved_settings
        zc.NHIP, zc.NHIP_NHANH = saved_paces
    check(
        'the hot account reads on the fast pace (about 4 times per normal tick)',
        reads_per_account['zalo-1'] >= 6,
        reads_per_account,
    )
    check(
        'the account that is not hot keeps the normal pace and is not dragged along',
        2 <= reads_per_account['zalo-2'] <= 4,
        reads_per_account,
    )


async def main():
    check(
        'by default it waits 5 s and reads every 2 s while a customer has just written',
        zc.CHO_KHACH_IM == 5 and zc.NHIP_NHANH == 2 and zc.NHIP == 20,
    )
    transport = start_transport()
    await three_quick_messages()
    await two_messages_far_apart()
    await owner_types_meanwhile()
    transport = await bot_switched_off_or_restarted(transport)
    await merging_rules()
    await window_disabled()
    read_pace_rules()
    await real_read_loop()
    transport.stop()


asyncio.run(main())
print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
