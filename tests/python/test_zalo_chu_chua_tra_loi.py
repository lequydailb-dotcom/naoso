"""Personal Zalo: the bot steps aside after the owner types by hand, yet answers a customer the owner
has left waiting for 10 minutes.

    python tests/run.py chu_chua_tra_loi      (offline, the MCP is faked)

The request: when the owner has not replied within 10 minutes, the bot should answer as sensibly as it
can. The real case: at 11:51 the owner typed "Mẹ nhắn tin gì vào đây đi", and at 11:52 the customer
sent a .docx and a photo. The bot held back for 10 minutes because of the hand-typed message, and by
then the messages were older than `TUOI_TOI_DA` (3 minutes) and were dropped, so nobody answered.

No real waiting happens here: `rewind` moves every remembered time (the owner's last hand-typed
message, the held messages) into the past as though the clock had moved on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpchu-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import conversations  # noqa: E402,F401
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, context=''):
    note = f'  [{context}]' if context and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


ACCOUNT = 'zalo-1'
CONNECTION = {'id': ACCOUNT, 'label': 'Lớp Toán Mẫu', 'connector_id': 'zalo'}
sent = []  # arguments of every zalo_send_message call
pending_messages = []  # what the fake MCP returns on its next read
bot_turns = []  # (text, meta) of every turn that reached answer_fn
message_ids = iter(range(1, 10_000))

# The bot's LIVE settings: some steps set `nhuong_tay_phut` and remove it again.
bot_settings = {'id': 'bot-x', 'reply_when': 'mention'}


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        people = [
            {'threadId': t, 'name': 'Khách ' + t, 'type': 'user'}
            for t in ('u1', 'u2', 'u3', 'u4', 'u5')
        ]
        return {'threads': people + [{'threadId': 'g1', 'name': 'Nhóm', 'type': 'group'}]}
    if tool == 'zalo_get_messages':
        batch = list(pending_messages)
        pending_messages.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
zc.start = lambda: True  # keep the background reader from racing the manual steps


def message(thread, text, seconds_ago, *, mine=False, group=False, kind='text', **extra):
    sender = 'me' if mine else (extra.pop('from', None) or thread)
    built = {
        'threadId': thread,
        'from': sender,
        'type': kind,
        'text': text,
        'id': f'm{next(message_ids)}',
        'ts': int((time.time() - seconds_ago) * 1000),
        'threadType': 1 if group else 0,
    }
    if mine:
        built['isSelf'] = True
    built.update(extra)
    return built


def from_member(thread, text, seconds_ago, member):
    return message(thread, text, seconds_ago, group=True, **{'from': member})


async def answer(text, meta, progress):
    bot_turns.append((text, dict(meta)))
    return {'text': 'Dạ em nhận được rồi ạ, thầy sẽ xem và phản hồi mình sớm nhé.', 'files': []}


async def read_in(*messages):
    pending_messages.extend(messages)
    await zc.doc_mot_lan(dict(CONNECTION))
    await asyncio.sleep(0.2)


def rewind(seconds):
    """Pretend `seconds` have passed: shift the owner's hand-typed times and the held messages back."""
    for key in list(zc._TAY):
        zc._TAY[key] -= seconds
    for held in zc._CHO_CHU.values():
        held['dau'] -= seconds
        for event in held['evs']:
            event['created_at'] = float(event.get('created_at') or time.time()) - seconds


async def release_due():
    released = zc.xa_cho_chu(ACCOUNT, time.time())
    await asyncio.sleep(0.3)
    return released


def is_held(thread):
    return (ACCOUNT, thread) in zc._CHO_CHU


def reset_log():
    sent.clear()
    bot_turns.clear()


async def owner_silent_ten_minutes():
    # The 14/10 case: owner types, customer sends a file and a captionless photo, owner says nothing.
    await read_in(message('u1', 'Mẹ nhắn tin gì vào đây đi', 50, mine=True))
    await read_in(
        message(
            'u1',
            'Ke-hoach-sinh-hoat-chuyen-de-quy-4.docx',
            3,
            kind='share.file',
            fileName='Ke-hoach-sinh-hoat-chuyen-de-quy-4.docx',
        ),
        message('u1', '', 2, kind='chat.photo', url='https://photo.zdn.vn/a.jpg'),
    )
    check(
        'owner just typed by hand: the customer messages are HELD and the bot waits',
        is_held('u1') and not bot_turns and not sent,
        (zc._CHO_CHU.keys(), bot_turns),
    )
    rewind(400)
    check(
        "only 6-7 minutes so far: not the bot's turn yet",
        await release_due() == 0 and not bot_turns,
    )
    rewind(200)
    released = await release_due()
    check(
        'CANARY: after 10 quiet minutes the bot answers exactly ONCE',
        released == 1 and len(bot_turns) == 1 and len(sent) == 1,
        (released, bot_turns, sent),
    )
    text, meta = bot_turns[0] if bot_turns else ('', {})
    check(
        'the agent is told the owner has been quiet 10 minutes since the last hand-typed message',
        'chủ nick nhắn tay lần cuối lúc' in text and 'rồi 10 phút không nhắn thêm gì' in text,
        text,
    )
    check(
        'and what the customer attached (file name, a photo), so it replies to that instead of nothing',
        'file Ke-hoach-sinh-hoat-chuyen-de-quy-4.docx' in text and 'một ảnh' in text,
        text,
    )
    check(
        'the note says plainly it is not the customer speaking',
        'không phải lời khách' in text,
        text,
    )
    check(
        'the turn carries the photo so the bot can look at it',
        meta.get('co_anh') and meta.get('image_url') == 'https://photo.zdn.vn/a.jpg',
        meta,
    )
    check(
        'the reply goes to the right person, in a private chat',
        sent and sent[0]['threadId'] == 'u1' and sent[0]['threadType'] == 0,
        sent,
    )
    check('once answered, nothing is held any more', not is_held('u1'))
    await release_due()
    check('no second answer', len(bot_turns) == 1)


async def owner_replies_in_time():
    reset_log()
    await read_in(message('u2', 'Để thầy xem', 30, mine=True))
    await read_in(message('u2', 'Dạ thầy xem giúp con lịch học ạ', 2))
    check('held', is_held('u2'))
    await read_in(message('u2', 'Lịch con thứ 3, 5 nhé', 1, mine=True))
    check('the owner replies by hand: the held message is dropped', not is_held('u2'))
    rewind(700)
    await release_due()
    check(
        'CANARY: owner already replied, so the bot stays quiet 10 minutes later',
        not bot_turns and not sent,
        (bot_turns, sent),
    )


async def owner_replies_from_inbox():
    # Replies sent from the Inbox come back as echoes the reader filters out, so the Inbox reports it.
    reset_log()
    await read_in(message('u3', 'Chào chị', 30, mine=True))
    await read_in(message('u3', 'Học phí lớp 9 bao nhiêu ạ', 2))
    check('held', is_held('u3'))
    zc.bo_cho_chu(ACCOUNT, 'u3')
    rewind(700)
    await release_due()
    check(
        'bo_cho_chu: the bot does not answer a message someone already handled',
        not bot_turns and not sent,
        (bot_turns, sent),
    )
    route = (SERVER / 'routes' / 'conversations.py').read_text(encoding='utf-8')
    check(
        'the Inbox calls bo_cho_chu after a successful send into a personal Zalo chat',
        'zc.bo_cho_chu(account_id' in route
        and route.index('zc.bo_cho_chu(account_id') > route.index('outcome = await channels.gui('),
    )


async def several_messages_one_turn():
    reset_log()
    await read_in(message('u4', 'Alo', 30, mine=True))
    await read_in(
        message('u4', 'Thầy ơi', 4),
        message('u4', 'con em học lớp 8', 3),
        message('u4', 'còn chỗ không ạ', 2),
    )
    rewind(610)
    await release_due()
    check(
        'three held messages become ONE turn, in order, with the note at the end',
        len(bot_turns) == 1
        and bot_turns[0][0].startswith(
            'Thầy ơi\ncon em học lớp 8\ncòn chỗ không ạ\n[Ghi chú của Naota'
        ),
        bot_turns,
    )
    check(
        'with no file attached the note does not mention one',
        bot_turns and 'gửi kèm' not in bot_turns[0][0],
        bot_turns,
    )


async def no_hand_typing_keeps_old_path():
    # Without a hand-typed message the usual 5-second customer wait applies unchanged.
    reset_log()
    await read_in(message('u5', 'Cho em hỏi lịch học', 8))
    check(
        'no hand-typed message from the owner: nothing is held and the bot answers as usual',
        not is_held('u5') and len(bot_turns) == 1,
        (zc._CHO_CHU.keys(), bot_turns),
    )


async def group_without_setting():
    reset_log()
    await read_in(message('g1', 'Cả nhà ơi', 30, group=True, mine=True))
    await read_in(from_member('g1', 'Thầy ơi mai học không ạ', 2, 'u9'))
    check(
        'group with no step-aside minutes set: nothing is held for the owner',
        not is_held('g1') and not bot_turns,
        bot_turns,
    )
    zc._TAY.pop((ACCOUNT, 'g1'), None)


async def group_with_setting():
    # Minutes set: a direct tag is answered at once, the rest wait, then one turn per person.
    reset_log()
    bot_settings['nhuong_tay_phut'] = 10
    await read_in(message('g1', 'Cả nhà ơi', 30, group=True, mine=True))
    await read_in(
        from_member('g1', 'Thầy ơi mai học không ạ', 3, 'u9'),
        from_member('g1', 'Con em nghỉ buổi mai ạ', 2, 'u8'),
    )
    check(
        'group: messages that tag nobody are held for the owner',
        is_held('g1') and not bot_turns,
        bot_turns,
    )
    zc._ID_MINH[ACCOUNT] = {'uid': 'me', 'ten': 'Lớp Toán Mẫu'}
    await read_in(from_member('g1', '@Lớp Toán Mẫu lớp mai học mấy giờ ạ', 1, 'u7'))
    check(
        'group: a message tagging the account is answered straight away',
        len(bot_turns) == 1 and 'lớp mai học mấy giờ' in bot_turns[0][0],
        bot_turns,
    )
    bot_turns.clear()
    rewind(610)
    released = await release_due()
    check(
        'group: when the wait ends each person gets a turn (two people, two turns)',
        released == 2 and len(bot_turns) == 2,
        (released, bot_turns),
    )
    check(
        'group: each turn notes the owner has been quiet since the last hand-typed message',
        all('chủ nick nhắn tay lần cuối lúc' in turn[0] for turn in bot_turns),
        bot_turns,
    )
    bot_settings.pop('nhuong_tay_phut', None)


async def wait_counts_from_hand_typing():
    # The clock starts at the HAND-TYPED message, not at the first customer message.
    reset_log()
    zc._TAY.pop((ACCOUNT, 'u2'), None)
    await read_in(message('u2', 'Để thầy xem', 500, mine=True))
    check(
        'hand-typed 500 seconds ago: still inside the 10-minute step-aside',
        zc.chu_vua_nhan_tay(ACCOUNT, 'u2'),
    )
    await read_in(message('u2', 'Dạ vâng ạ', 2))
    rewind(110)
    await release_due()
    check(
        'answered once 10 minutes have passed since the hand-typed message, though the customer waited 2',
        len(bot_turns) == 1 and 'Dạ vâng ạ' in bot_turns[0][0],
        bot_turns,
    )


async def guards(transport):
    # Old buffered messages, the feature switched off, and the bot switched off.
    reset_log()
    zc._TAY[(ACCOUNT, 'u6')] = time.time()
    yesterday = {
        'external_chat_id': 'u6',
        'created_at': time.time() - zc.TUOI_TOI_DA - 5,
        'message_type': 'text',
        'text': 'tin hôm qua',
    }
    zc._giu_cho_chu(ACCOUNT, yesterday)
    check(
        "an old message from the start-up buffer is not held (no answering yesterday's question)",
        not is_held('u6'),
    )

    await read_in(message('u2', 'Thầy đây', 20, mine=True))
    zc.CHO_CHU_TRA_LOI = 0
    try:
        await read_in(message('u2', 'Thầy ơi', 2))
        check('CHO_CHU_TRA_LOI = 0: nothing is held, as before', not is_held('u2'))
    finally:
        zc.CHO_CHU_TRA_LOI = 600

    await read_in(message('u2', 'Thầy ơi', 2))
    check('held', is_held('u2'))
    transport.stop()
    rewind(700)
    await release_due()
    check(
        'with the bot stopped nothing is sent when time is up, and the hold is dropped',
        not bot_turns and not sent and not is_held('u2'),
        (bot_turns, sent),
    )

    check(
        'the reader status reports the owner wait time',
        zc.trang_thai().get('cho_chu_tra_loi') == 600,
    )


def files_travel_with_the_turn():
    # The bot may download files, so the note must not claim it "could not open" them.
    file_event = zc.chuan_hoa_tin(
        dict(CONNECTION),
        {
            'threadId': 'u9',
            'from': 'u9',
            'type': 'share.file',
            'id': 'f9',
            'ts': int(time.time() * 1000),
            'threadType': 0,
            'text': 'Bang-diem.xlsx',
            'attachment': {'url': 'https://files.zdn.vn/x', 'description': 'Bang-diem.xlsx'},
        },
        {},
    )
    text_event = dict(
        file_event,
        message_type='text',
        text='thầy xem giúp con',
        metadata={},
        external_message_id='t9',
    )
    merged = zc.gop_cho_chu([file_event, text_event])
    attachments = (merged.get('metadata') or {}).get('attachments') or []
    check(
        'the held turn carries the file so xu_ly can download it (metadata.attachments)',
        [item.get('name') for item in attachments] == ['Bang-diem.xlsx'],
        merged,
    )
    check(
        'the note names the file taken from the attachment',
        'file Bang-diem.xlsx' in merged['text'],
        merged['text'],
    )
    check(
        'the note does not guess whether the bot can open it (xu_ly records the download result)',
        'không mở được' not in merged['text'],
        merged['text'],
    )
    channel_source = (SERVER / 'zalo_personal_channel.py').read_text(encoding='utf-8')
    check(
        'the time in the note follows the Settings time zone, not the server clock',
        'localefmt.tz()' in channel_source,
    )
    check(
        'no em dash anywhere',
        chr(0x2014) not in open(__file__, encoding='utf-8').read()
        and chr(0x2014) not in channel_source,
    )


async def main():
    check(
        'by default the owner gets 10 minutes, the same span the bot steps aside after hand typing',
        zc.CHO_CHU_TRA_LOI == 600 and zc.TAY_IM == 600,
    )
    transport = zp.Transport(ACCOUNT, [], answer, cfg_fn=lambda: bot_settings)
    transport.start()
    await owner_silent_ten_minutes()
    await owner_replies_in_time()
    await owner_replies_from_inbox()
    await several_messages_one_turn()
    await no_hand_typing_keeps_old_path()
    await group_without_setting()
    await group_with_setting()
    await wait_counts_from_hand_typing()
    await guards(transport)
    files_travel_with_the_turn()


asyncio.run(main())
print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
