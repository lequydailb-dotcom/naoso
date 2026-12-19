"""Personal Zalo: the owner's own replies reach the Inbox, and a limit notice never reaches a customer.

    python tests/run.py zalo_tin_cua_minh      (offline, fake MCP)

Two bugs from the field:

1. Replies the owner or staff typed on a phone never showed in the bot Inbox. The cause was in
   naota-zalo, whose `mcp.js` dropped every `isSelf` message from the live buffer. naota-zalo
   1.3.0 keeps them with `isSelf: true`, so Naota now has to cope:
   - the owner's hand typed message enters the Inbox as a real person and the bot steps back;
   - the echo of a text the bot just sent is NOT written a second time (handled earlier already);
   - neither is the echo of a PHOTO the bot just sent (with no text to compare, it used to count
     as the owner typing and silenced the bot for 10 minutes);
   - text the owner typed in the Inbox (Naota already wrote it) does not appear twice.
2. The bot posted "You've hit your session limit · resets 4:40am (UTC)" into a group, tagging the
   person who asked. That text came back as a normal answer rather than an error, so the technical
   error branch never caught it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zself-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


CONN = {'id': 'zalo-9', 'label': 'Zalo shop', 'connector_id': 'zalo'}
sent_messages = []
pending_feed = []
engine_reply = {'v': 'Dạ còn hàng ạ'}


def millis_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


async def fake_tool_call(conn, tool, args):
    if tool == 'zalo_send_message':
        sent_messages.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': [{'threadId': 'u1', 'name': 'Khách A', 'threadType': 'dm'}]}
    if tool == 'zalo_get_messages':
        batch = list(pending_feed)
        pending_feed.clear()
        return {'messages': batch, 'cursor': 1, 'hasMore': False}
    return {}


zc._ket_noi = lambda: [dict(CONN)]
zc._goi = fake_tool_call
# Deliver each message at once: this file guards other fences; the waiting window has its own file
# (test_zalo_cho_khach_nhan_xong.py).
zc.CHO_KHACH_IM = 0


async def fake_engine(text, meta, progress, *, channel='', bot=None):
    return {'text': engine_reply['v'], 'files': []}


chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda brain: tempfile.mkdtemp(prefix='brain-'),
    read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Ngắn gọn.'),
)

# A counter instead of time.time_ns(): the Windows clock is coarse, two messages built back to back
# could share an id, and the store then dropped the second one as a duplicate (seen as a flaky run).
message_numbers = itertools.count(1)


def feed_message(**overrides):
    """A message shaped like naota-zalo 1.3.0's live feed (normalizeMessage)."""
    message = {
        'threadId': 'u1',
        'threadType': 'dm',
        'senderId': 'u1',
        'senderName': 'Khách A',
        'isSelf': False,
        'type': 'text',
        'text': '',
        'id': f'm{next(message_numbers)}',
        'timestamp': millis_ago(1),
    }
    message.update(overrides)
    return message


def own_photo(url):
    return feed_message(
        isSelf=True,
        senderId='me-uid',
        type='chat.photo',
        text='',
        attachment={'type': 'chat.photo', 'url': url},
    )


def inbox_rows():
    with conversations._conn() as connection:
        rows = connection.execute('SELECT sender_type, text FROM messages ORDER BY id').fetchall()
    return [(row[0], row[1]) for row in rows]


def sent_texts():
    return [message.get('text') for message in sent_messages]


# ---- 1. engine_notice only catches a notice that IS the whole answer ----
notice = chatbot_runtime.engine_notice
check(
    'catches the Claude limit notice exactly as it came',
    bool(notice("You've hit your session limit · resets 4:40am (UTC)")),
)
# Running out of the monthly extra spend too: this text reached a Zalo customer because the
# recogniser did not know it yet.
SPEND = (
    "You've hit your monthly spend limit · raise it at "
    'https://claude.ai/settings/usage?from=cc_cli_limit_message · your 5-hour limit resets 7am (UTC)'
)
check("catches 'monthly spend limit' exactly as in the screenshot", bool(notice(SPEND)))
check('also with a curly apostrophe (You’ve)', bool(notice(SPEND.replace("'", '\u2019'))))
check(
    'catches engine errors like API Error and Credit balance',
    bool(notice('API Error: 529 overloaded')) and bool(notice('Credit balance is too low')),
)
check('leaves a real answer alone', not notice('Dạ bên em còn hàng, anh chị cần mấy cái ạ?'))
long_answer_quoting = (
    'Dạ khi app báo "You\'ve hit your session limit" thì anh chờ tới giờ mở lại rồi thử lại ạ. '
    + 'Ngoài ra ' * 60
)
check('leaves a long answer that QUOTES the notice alone', not notice(long_answer_quoting))
check('nothing in, nothing out', notice('') == '' and notice(None) == '')

bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-9'],
        'muc_quyen': 'suggest',
    }
)
check('a bot tied to the personal Zalo is created', bool(bot_id) and not create_error, create_error)


async def customer_asks(text):
    pending_feed.append(feed_message(text=text))
    await zc.doc_mot_lan(dict(CONN))
    await asyncio.sleep(0.3)


async def read_feed():
    await zc.doc_mot_lan(dict(CONN))


async def run_bot_scenarios():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('the bot starts', started, start_error)

    # ---- 2. A limit notice arriving as an answer is NOT sent to the customer ----
    engine_reply['v'] = "You've hit your session limit · resets 4:40am (UTC)"
    await customer_asks('Shop còn hàng không ạ?')
    texts = sent_texts()
    check(
        "CANARY: the 'session limit' text does NOT reach the customer",
        not any('session limit' in (text or '') for text in texts),
        texts,
    )
    # Running out is a technical fault: the customer gets nothing (they used to get "one moment").
    check('out of turns: the customer gets nothing, not even an apology', not any(texts), texts)
    check(
        'the Inbox does not log the limit notice as the bot speaking',
        not any('session limit' in text and sender == 'ai' for sender, text in inbox_rows()),
        inbox_rows(),
    )
    sent_messages.clear()

    # ---- 2b. The 'monthly spend limit' text does not reach the customer either ----
    engine_reply['v'] = SPEND
    await customer_asks('Còn size M không shop?')
    texts = sent_texts()
    check(
        "CANARY: the 'monthly spend limit' text does NOT reach the customer", not any(texts), texts
    )
    check(
        "the Inbox does not log the 'spend limit' text as the bot speaking",
        not any('spend limit' in text and sender == 'ai' for sender, text in inbox_rows()),
        inbox_rows(),
    )
    sent_messages.clear()
    engine_reply['v'] = 'Dạ còn hàng ạ'
    await asyncio.sleep(0.05)

    # ---- 3. The owner types on the phone (isSelf): it enters the Inbox and the bot steps back ----
    zc._TAY.clear()
    owner_text = 'Anh ơi em gửi báo giá qua mail rồi nhé'
    pending_feed.append(
        feed_message(isSelf=True, senderId='me-uid', senderName='Chủ shop', text=owner_text)
    )
    await read_feed()
    rows = inbox_rows()
    check(
        "the owner's typed message enters the Inbox as a real person",
        ('human', owner_text) in rows,
        rows,
    )
    check(
        'the bot steps back from the chat the owner just typed in',
        zc.chu_vua_nhan_tay('zalo-9', 'u1'),
    )
    check('nothing is sent in answer to our own message', not sent_messages, sent_messages)

    # ---- 4. Echoes of PHOTOS the bot just sent: not logged, not taken for the owner typing ----
    zc._TAY.clear()
    rows_before = len(inbox_rows())
    zc.ghi_da_gui_anh('zalo-9', 'u1', 2)
    pending_feed.extend([own_photo('https://x/a.jpg'), own_photo('https://x/b.jpg')])
    await read_feed()
    check(
        'CANARY: the two photos the bot sent come back without adding a row',
        len(inbox_rows()) == rows_before,
        inbox_rows()[rows_before:],
    )
    check(
        'and the bot does not silence itself thinking the owner just typed',
        not zc.chu_vua_nhan_tay('zalo-9', 'u1'),
    )
    pending_feed.append(own_photo('https://x/c.jpg'))
    await read_feed()
    rows = inbox_rows()
    check(
        "a THIRD photo (sent by the owner) still enters the Inbox, not as 'khách gửi'",
        len(rows) == rows_before + 1 and rows[-1][0] == 'human' and 'khách' not in rows[-1][1],
        rows[rows_before:],
    )

    chatbot_runtime.stop_bot(bot_id)


asyncio.run(run_bot_scenarios())

# ---- 5. Text the owner types in the Inbox is remembered as an echo (Naota wrote it already) ----
inbox_route = (SERVER / 'routes' / 'conversations.py').read_text(encoding='utf-8')
# owner_reply may also pass the comment a Reply answers (`reply_comment=`); the echo flag is what
# matters here.
check(
    'a reply typed in the Inbox registers its echo before sending',
    'await _send_text(c, txt, echo_guard=True)' in inbox_route
    or 'await _send_text(c, txt, echo_guard=True, reply_comment=target)' in inbox_route,
)
channel_source = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')
check(
    'the bot records how many photos it sends before sending them',
    'zc.ghi_da_gui_anh(self.conn_id, thread, count)' in channel_source,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
