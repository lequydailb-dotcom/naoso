"""Personal Zalo, one-to-one chat: a captionless photo reaches the bot and sticks to the next
few text turns.

    python tests/run.py zalo_anh_rieng      (no network, fake MCP)

The real conversation: a teacher sent a photo of a worked solution, then "check xem đúng chưa".
The bot asked who they were, and once that was answered the photo sat in an older message, so the
bot claimed it "could not read the photo". The teacher re-sent the photo with no caption and it
vanished entirely: in a private chat a photo without text never reached the bot (only groups kept
captionless photos around).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpar-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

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


ACCOUNT = {'id': 'zalo-1', 'label': 'Lớp Toán Mẫu', 'connector_id': 'zalo'}
SOLUTION_PHOTO = 'https://photo-stal-30.zdn.vn/no/jpg/abc/bai-lam.jpg'
QUOTED_PHOTO = 'https://zalo.example/anh-khac.jpg'
turns = []  # (text, meta) handed to the answer function
message_numbers = itertools.count(1)


async def fake_mcp(conn, tool, args):
    return {'success': True} if tool == 'zalo_send_message' else {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.start = lambda: True


async def record_answer(text, meta, progress):
    turns.append((text, dict(meta)))
    return {'text': 'Dạ em xem rồi ạ.', 'files': []}


def incoming(thread, text='', photo='', group=False):
    return {
        'chat_type': 'group' if group else 'private',
        'message_type': 'image' if photo else 'text',
        'text': text or photo,
        'external_chat_id': thread,
        'sender_id': 'u9' if group else thread,
        'sender_name': 'Thầy Hoàng',
        'created_at': time.time(),
        'metadata': {'image_url': photo} if photo else {},
        'external_message_id': f'p{next(message_numbers)}',
        'sender_type': 'customer',
    }


def first_turn():
    return turns[0] if turns else ('', {})


async def deliver(transport, event):
    turns.clear()
    await transport.xu_ly(event)


async def scenario():
    transport = zp.Transport(
        'zalo-1', [], record_answer, cfg_fn=lambda: {'id': 'bot-x', 'reply_when': 'mention'}
    )
    transport.start()

    await deliver(transport, incoming('t1', photo=SOLUTION_PHOTO))
    check(
        'CANARY: a captionless private photo reaches the bot (it used to be dropped)',
        len(turns) == 1,
        turns,
    )
    text, meta = first_turn()
    check(
        'the turn carries the photo so the bot can look at it',
        meta.get('co_anh') and meta.get('image_url') == SOLUTION_PHOTO,
        meta,
    )
    check('plus a line saying it came with no text', 'không kèm lời nhắn' in text, text)

    await deliver(transport, incoming('t1', text='Check xem đúng chưa'))
    text, meta = first_turn()
    check(
        'CANARY: the following text turn still sees that photo',
        meta.get('co_anh') and meta.get('image_url') == SOLUTION_PHOTO and meta.get('anh_truoc'),
        meta,
    )
    check(
        'with a line saying the photo came in an earlier message',
        'Kèm ảnh khách gửi lúc' in text and text.startswith('Check xem đúng chưa'),
        text,
    )

    await deliver(transport, incoming('t1', text='Nguyễn Văn Hoàng, giáo viên lớp 2K12'))
    check(
        'one turn further on (saying who they are) the photo is still there',
        turns and turns[0][1].get('image_url') == SOLUTION_PHOTO,
        turns,
    )

    # A message QUOTING another photo gets that one, not the last photo remembered.
    real_quote_lookup = zc.anh_duoc_quote
    zc.anh_duoc_quote = lambda conn, thread, md: QUOTED_PHOTO
    try:
        await deliver(transport, incoming('t1', text='Còn ảnh này thì sao'))
    finally:
        zc.anh_duoc_quote = real_quote_lookup
    meta = turns[0][1] if turns else {}
    check(
        'CANARY: a quoted photo beats the remembered one',
        meta.get('image_url') == QUOTED_PHOTO
        and meta.get('anh_quote')
        and not meta.get('anh_truoc'),
        meta,
    )

    zc._ANH_RIENG[('zalo-1', 't1')] = (time.time() - zc.ANH_RIENG_GIAY - 1, SOLUTION_PHOTO)
    await deliver(transport, incoming('t1', text='Cảm ơn ạ'))
    check(
        'once ANH_RIENG_GIAY has passed the old photo is no longer attached',
        turns and not turns[0][1].get('co_anh'),
        turns,
    )

    await deliver(transport, incoming('t2', text='Cho em hỏi lịch học'))
    check(
        "a different chat never inherits this chat's photo",
        turns and not turns[0][1].get('co_anh'),
        turns,
    )

    await deliver(transport, incoming('g1', photo=SOLUTION_PHOTO, group=True))
    check('a captionless group photo: unchanged, no reply', not turns, turns)

    linkless_image = incoming('t3')
    linkless_image['message_type'] = 'image'
    await deliver(transport, linkless_image)
    check(
        "a private 'image' with no link at all: still no reply (nothing to show)", not turns, turns
    )
    transport.stop()

    with open(__file__, encoding='utf-8') as this_file:
        check('no em dash', chr(0x2014) not in this_file.read())


asyncio.run(scenario())
print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
