"""A long bot answer that Zalo splits into several messages never makes the bot step aside.

    python tests/run.py zalo_long_answer_echo      (offline, no MCP)

What went wrong: a personal-Zalo bot sent a long answer and Zalo delivered it as two messages. About
90 s later the history catch-up (`zalo_personal_channel.catch_up`) found part two in naota-zalo's
`history.jsonl` and stored it as the OWNER's message ("recovered": true). That set `_TAY`, and the bot
kept out of the chat for `nhuong_tay_phut`, leaving the next two customer messages unanswered. The
answer's inbox row is a SINGLE message that only carries the first part's id (`attach_echo_id`), and
`_own_already_stored` ignored rows with an id and only matched identical or same-prefix text.
A second report showed the same thing: after each long AI message, one or two "human" copies a second
or two later, then silence.

What is pinned here:
  1. a later part the live feed missed is recognised from what the bot remembers sending (`_DA_GUI`);
  2. a later part the live feed already treated as an echo is not stored again (the reported case);
  3. the same after a restart, with nothing remembered: the part sits inside the stored answer;
  4. short parts the bot split on purpose (`bot_split`), and a picture the bot sent;
  5. the owner typing on the phone still makes the bot step aside, live or recovered, even when the
     words repeat something the bot or the owner already sent.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zlongecho-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_split  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


NOW = time.time()
ACCOUNT = 'zalo-1'
CONNECTION = {
    'id': ACCOUNT,
    'label': 'Shop',
    'connector_id': 'zalo',
    'env': {'HOME': tempfile.mkdtemp(prefix='zhome-')},
}
delivered_parts = []
handed_to_bot = []


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        delivered_parts.append(str(args.get('text') or ''))
        return {'success': True}
    return {}


zc._ket_noi = lambda: [CONNECTION]
zc._goi = fake_mcp
zp.NGHI_GIUA_DOAN = 0
zc._giao_cho_bot = lambda conn, ev: handed_to_bot.append(ev)
reader_state = zc._TT.setdefault(ACCOUNT, {})
reader_state['first_read'] = NOW - 3600
reader_state['drained'] = True
reader_state['ten'] = {
    chat: {'name': 'Khach ' + chat, 'type': 'dm'}
    for chat in ('c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7')
}


def zalo_message(msg_id, chat, text, seconds_ago, mine=False, kind='text'):
    """A message in the shape naota-zalo files it (the live feed uses the same shape)."""
    return {
        'msgId': str(msg_id),
        'threadId': chat,
        'threadType': 'dm',
        'senderId': 'me' if mine else 'u-' + chat,
        'senderName': 'Me' if mine else 'Khach ' + chat,
        'isSelf': mine,
        'text': text,
        'timestamp': int((NOW - seconds_ago) * 1000),
        'type': kind,
    }


def own_parts(chat, parts, first_age):
    """The bot's own parts as echoes, `<chat>-1`, `<chat>-2`..., two seconds apart."""
    return [
        zalo_message(f'{chat}-{n}', chat, part, first_age - 2 * (n - 1), mine=True)
        for n, part in enumerate(parts, start=1)
    ]


def bot_replies(chat, answer, seconds_ago):
    """Mimic a bot turn: the inbox row comes first (no id yet, the joined text), then
    `Transport._gui` remembers the whole answer and `gui` sends it piece by piece. Returns the
    pieces Zalo received."""
    conversations.ghi_su_kien(
        {
            'channel': 'zalo_personal',
            'account_id': ACCOUNT,
            'account_name': 'Shop',
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': 'ai',
            'sender_id': '',
            'sender_name': 'Bot',
            'message_type': 'text',
            'text': bot_split.joined(answer),
            'external_message_id': '',
            'created_at': NOW - seconds_ago,
        }
    )
    zc.ghi_da_gui(ACCOUNT, chat, answer)
    delivered_parts.clear()
    ok, err = asyncio.run(zp.gui({'id': ACCOUNT}, chat, answer))
    assert ok, err
    return list(delivered_parts)


def live_feed(*messages):
    zc._ghi_lo(CONNECTION, list(messages), reader_state['ten'])


def recover(messages):
    return zc.catch_up(CONNECTION, list(messages), NOW)


def stored_rows(chat):
    chats = {c['external_chat_id']: c for c in conversations.danh_sach(limit=100)}
    conv = chats.get(chat)
    return conversations.tin_nhan(int(conv['id']), limit=200) if conv else []


def owner_texts(chat):
    return [m['text'] for m in stored_rows(chat) if m['sender_type'] == 'human']


def steps_aside(chat):
    return zc.chu_vua_nhan_tay(ACCOUNT, chat, NOW)


PARAGRAPHS = '\n\n'.join(
    'Lop ' + str(i) + '. Lich hoc toi thu hai, thu tu va thu sau, moi buoi chin muoi phut, hoc phi '
    'tron goi da gom tai lieu va bai tap ve nha cho ca khoa.' * 3
    for i in range(5)
)
LONG_ANSWER = (
    PARAGRAPHS
    + '\n\nChi can em giu cho lop nao thi nhan lai cho em nhe, em giu cho trong hai ngay a.'
)


def live_feed_missed_part_two():
    # The reported case: the live feed only saw part one, the catch-up meets part two ~90 s later.
    parts = bot_replies('c1', LONG_ANSWER, 120)
    check('the long answer left as two messages', len(parts) == 2, [len(p) for p in parts])
    first, second = own_parts('c1', parts, 118)
    live_feed(first)
    bot_row = next(m for m in stored_rows('c1') if m['sender_type'] == 'ai')
    check(
        "the live echo of part one put its id on the answer's row",
        bot_row['external_message_id'] == 'c1-1',
        bot_row,
    )
    check('part one did not make the bot step aside', not steps_aside('c1'))
    customer = zalo_message('c1-k', 'c1', 'Vay lop toi thu hai con cho khong em?', 60)
    written = recover([first, second, customer])
    check(
        "part two is not stored as the owner's message", owner_texts('c1') == [], owner_texts('c1')
    )
    check('part two does not make the bot step aside', not steps_aside('c1'), zc._TAY)
    check(
        "the customer's missed message is still recovered",
        written == 1 and stored_rows('c1')[-1]['sender_type'] == 'customer',
        [(m['sender_type'], m['text'][:30]) for m in stored_rows('c1')],
    )
    check(
        'the memory of what the bot sent is used up',
        not zc._la_tieng_vong(ACCOUNT, 'c1', parts[1]),
    )


def live_feed_saw_both_parts():
    # This happened after EVERY long answer.
    parts = bot_replies('c2', LONG_ANSWER, 120)
    echoes = own_parts('c2', parts, 118)
    live_feed(*echoes)
    check(
        "live: both parts count as the bot's echo",
        owner_texts('c2') == [] and not steps_aside('c2'),
        owner_texts('c2'),
    )
    check(
        'live: the echo of part two is kept in mind for the catch-up',
        zc._echo_id_seen(ACCOUNT, 'c2', 'c2-2'),
    )
    recover(echoes)
    check(
        'catch-up: part two already seen live is not stored again',
        owner_texts('c2') == [],
        owner_texts('c2'),
    )
    check('catch-up: and the bot does not step aside', not steps_aside('c2'), zc._TAY)


def after_a_restart():
    # Nothing in memory any more, only the inbox row.
    parts = bot_replies('c3', LONG_ANSWER, 300)
    echoes = own_parts('c3', parts, 298)
    live_feed(echoes[0])
    zc._DA_GUI.clear()
    zc._ECHO_IDS.clear()
    recover(echoes)
    check(
        "restart: part two is inside the stored answer, so it is not the owner's",
        owner_texts('c3') == [],
        owner_texts('c3'),
    )
    check('restart: the bot does not step aside', not steps_aside('c3'), zc._TAY)


def split_parts_and_pictures():
    split_answer = 'Da chi oi[TACH_TIN]Lop toi thu hai con hai cho a[TACH_TIN]Ok a'
    parts = bot_replies('c4', split_answer, 120)
    check(
        'bot_split: three messages',
        parts == ['Da chi oi', 'Lop toi thu hai con hai cho a', 'Ok a'],
        parts,
    )

    def split_echoes():
        return [
            zalo_message(f'c4-{n}', 'c4', part, 118 - n, mine=True) for n, part in enumerate(parts)
        ]

    live_feed(*split_echoes())
    recover(split_echoes())
    check(
        "bot_split: no part is stored as the owner's, however short",
        owner_texts('c4') == [],
        owner_texts('c4'),
    )
    check('bot_split: the bot does not step aside', not steps_aside('c4'), zc._TAY)
    zc.ghi_da_gui_anh(ACCOUNT, 'c4', 1)
    live_feed(zalo_message('c4-img', 'c4', '', 60, mine=True, kind='chat.photo'))
    recover([zalo_message('c4-img', 'c4', '', 60, mine=True, kind='chat.photo')])
    check(
        "a picture the bot sent is not the owner's, live or recovered",
        owner_texts('c4') == [] and not steps_aside('c4'),
        owner_texts('c4'),
    )


def owner_on_the_phone():
    parts = bot_replies('c5', LONG_ANSWER, 200)
    live_feed(*own_parts('c5', parts, 198))
    typed = 'De anh goi lai cho chi chieu nay nhe'
    recover([zalo_message('c5-o', 'c5', typed, 30, mine=True)])
    check(
        "a recovered message the owner typed is stored as the owner's",
        owner_texts('c5') == [typed],
        owner_texts('c5'),
    )
    check(
        'a recovered message the owner typed makes the bot step aside', steps_aside('c5'), zc._TAY
    )
    check(
        "the owner's message is not remembered as an echo",
        not zc._echo_id_seen(ACCOUNT, 'c5', 'c5-o'),
    )

    repeated = 'Chi oi lop toi thu hai bat dau tu ngay muoi lam nhe'
    live_feed(zalo_message('c6-a', 'c6', repeated, 100, mine=True))
    check(
        'live: a message the owner typed makes the bot step aside',
        owner_texts('c6') == [repeated] and steps_aside('c6'),
        owner_texts('c6'),
    )
    zc._TAY.pop((ACCOUNT, 'c6'), None)
    recover([zalo_message('c6-b', 'c6', repeated, 80, mine=True)])
    check(
        'the owner sending the same words again makes a separate message',
        owner_texts('c6') == [repeated, repeated],
        owner_texts('c6'),
    )
    check('and the bot steps aside for it', steps_aside('c6'), zc._TAY)

    parts = bot_replies('c7', LONG_ANSWER, 150)
    live_feed(*own_parts('c7', parts, 148))
    # Both words occur inside the bot's answer too, but parts only match from RECONCILE_PART_MIN characters.
    recover(
        [
            zalo_message('c7-o', 'c7', 'da', 20, mine=True),
            zalo_message('c7-p', 'c7', 'Chi can', 10, mine=True),
        ]
    )
    check(
        'a short recovered message from the owner is never mistaken for part of the answer',
        sorted(owner_texts('c7')) == ['Chi can', 'da'] and steps_aside('c7'),
        owner_texts('c7'),
    )


live_feed_missed_part_two()
live_feed_saw_both_parts()
after_a_restart()
split_parts_and_pictures()
owner_on_the_phone()

check(
    'the bot is handed nothing that was recovered',
    not any((e.get('metadata') or {}).get('recovered') for e in handed_to_bot),
    handed_to_bot,
)

channel_source = open(os.path.join(SERVER, 'zalo_personal_channel.py'), encoding='utf-8').read()
check(
    'the live read and the catch-up use the same echo check',
    channel_source.count('_own_echo(') >= 3,
)
this_file = open(__file__, encoding='utf-8').read()
check('no em dash or en dash', not any(c in this_file for c in (chr(0x2014), chr(0x2013))))

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
