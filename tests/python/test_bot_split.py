"""Bots can send one answer as a few short messages (bot_split).

    python tests/run.py bot_split      (offline, MCP and engine are faked)

The ask: let the bot choose to send several short messages instead of one big block. The Agent puts
a `[TACH_TIN]` line between the pieces and the channel delivers each piece separately. Originally
only personal Zalo honoured it and every other channel got one long block. A capability table
(`bot_split.CHANNELS`) now lists the channels that split, and both the prompt hint and the step that
joins a turn's text consult it. Covered here:
  1. parts/joined: empty pieces are dropped, at most MAX_PARTS, and `joined` never keeps a marker;
  1b. the table: personal Zalo, Zalo OA, Messenger and Telegram split, comment threads never do,
      the transports take their message length from it, and `outgoing` never leaks a marker;
  2. the prompt hint only reaches a bot on a channel (and chat) that splits;
  3. on a splitting channel the answer keeps the marker for the sender, while the bot log and inbox
     store the joined text;
  4. on any other channel, and in a Page comment thread, the marker turns into a blank line;
  5. the Zalo sender sends one message per piece, records each as its own echo, still cuts a piece
     that is too long, and tags only the first piece in a group;
  5b. Messenger, Zalo OA and Telegram send one message per piece, Messenger and OA record each as
      the bot's echo, Telegram quotes only on the first piece, and the owner's own bot never splits;
  6. "Reply for me" and Try bot show the joined text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-split-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_split  # noqa: E402
import chatbot_log  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


MARK = bot_split.SPLIT_MARK
FIRST_PART = 'Dạ mẫu 500ml giá 120k ạ.'
SECOND_PART = 'Chị lấy thêm chai 1 lít không, đang có ưu đãi ạ?'
PARTS = [FIRST_PART, SECOND_PART]
SPLIT_REPLY = f'{FIRST_PART}\n{MARK}\n{SECOND_PART}'
JOINED_REPLY = f'{FIRST_PART}\n\n{SECOND_PART}'
QUESTION = 'Mắm 500ml bao nhiêu em?'

# 1. Cutting into parts and joining back.
check('no marker: one part', bot_split.parts('Dạ còn ạ') == ['Dạ còn ạ'])
check(
    'marker splits, blanks dropped',
    bot_split.parts(f'Giá 120k ạ\n{MARK}\n\n{MARK}\nChị lấy thêm không?')
    == ['Giá 120k ạ', 'Chị lấy thêm không?'],
)
check('marker is matched loosely (case, spaces)', bot_split.parts('a [ tach_tin ] b') == ['a', 'b'])
six_parts = bot_split.parts(MARK.join('abcdef'))
check(
    'at most MAX_PARTS, overflow joins the last',
    six_parts == ['a', 'b', 'c', 'd\n\ne\n\nf'],
    six_parts,
)
check('joined: blank line instead of the marker', bot_split.joined(f'a\n{MARK}\nb') == 'a\n\nb')
check('joined: untouched without marker', bot_split.joined('a\n\nb') == 'a\n\nb')
check('joined never keeps a marker', MARK not in bot_split.joined(MARK.join('abcdefgh')))

# 1b. The capability table.
import messenger_bot  # noqa: E402
import telegram_bot  # noqa: E402
import zalo_oa_bot  # noqa: E402

splits = bot_split.splits
check(
    'table: the four chat channels split',
    all(splits(name) for name in ('zalo_personal', 'zalo_oa', 'messenger', 'telegram')),
)
check(
    'table: a channel not in the table does not split',
    not splits('zalo') and not splits('api') and not splits(''),
)
check(
    'table: a Facebook or Instagram comment thread never splits',
    not splits('messenger', 'cmt:123_456')
    and not splits('messenger', 'igc:789')
    and splits('messenger', 'ig:42'),
)
check(
    'table: comment prefixes match the Messenger transport',
    set(bot_split.COMMENT_PREFIXES)
    == {messenger_bot.COMMENT_PREFIX, messenger_bot.IG_COMMENT_PREFIX},
)
table = bot_split.CHANNELS
check(
    'table: transports read their message length from it',
    messenger_bot.MAX_MSG == table['messenger'].max_len
    and zalo_oa_bot.MAX_MSG == table['zalo_oa'].max_len
    and telegram_bot.MAX_CHUNK == table['telegram'].max_len
    and zp.TIN_TOI_DA == table['zalo_personal'].max_len,
)
check(
    'table: every entry says how formatting shows',
    all(
        entry.markup in ('zalo', 'markdown', 'plain') and entry.max_len > 0
        for entry in table.values()
    ),
)
check(
    'outgoing: split -> one message per part',
    bot_split.outgoing(f'a\n{MARK}\nb', True) == ['a', 'b'],
)
check(
    'outgoing: no split -> one message, marker gone',
    bot_split.outgoing(f'a\n{MARK}\nb', False) == ['a\n\nb'],
)
check('outgoing: no marker -> unchanged', bot_split.outgoing('a\n\nb', True) == ['a\n\nb'])

# 2-4. A real bot turn through the runtime.
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-split-'))
engine_seen = []


async def fake_engine(text, meta, progress, *, channel='', bot=None, **kw):
    engine_seen.append({'prompt': chatbot_runtime.build_bot_prompt(bot or {}), 'channel': channel})
    return {'text': SPLIT_REPLY, 'files': []}


def last_prompt_has_hint():
    return bool(engine_seen) and MARK in engine_seen[-1]['prompt']


chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda b: str(BRAIN_DIR),
    read_agent=lambda br, slug: ({'name': 'Lan', 'role': 'Bán nước mắm'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
)
bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('(setup) bot created', bool(bot_id) and not create_error, create_error)
answer_fn = chatbot_runtime._make_answer_fn(bot_id)


def turn_meta(channel, chat='u1'):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'user_id': chat,
        'user_name': 'Chị Hoa',
        'message_id': '',
        'account_id': 'zl-1' if channel == 'zalo_personal' else '',
        'platform': channel,
        '_kenh': channel,
    }


def ask(channel, chat='u1'):
    return asyncio.run(answer_fn(QUESTION, turn_meta(channel, chat)))


def reply_text(result):
    return (result or {}).get('text')


result = ask('zalo_personal')
check('personal Zalo: prompt carries the split hint', last_prompt_has_hint())
check(
    'personal Zalo: the answer keeps the marker for the sender',
    MARK in str(reply_text(result)),
    result,
)
log_rows = chatbot_log.doc(bot_id)
logged_reply = str(log_rows[-1].get('dap')) if log_rows else ''
check(
    'bot log records the joined text',
    log_rows and MARK not in logged_reply and '120k ạ.\n\nChị lấy thêm' in logged_reply,
    log_rows[-1:],
)

# Telegram, Messenger and Zalo OA used to join the pieces at this point and now split (the earlier
# version of this check encoded the bug). A channel missing from the table, Zalo Bot, still joins.
for channel in ('telegram', 'messenger', 'zalo_oa'):
    result = ask(channel, chat='u-' + channel)
    check(f'{channel}: prompt carries the split hint', last_prompt_has_hint(), channel)
    check(
        f'{channel}: the answer keeps the marker for the sender',
        MARK in str(reply_text(result)),
        result,
    )

result = ask('zalo', chat='u2')
check('other channel: no split hint in the prompt', engine_seen and not last_prompt_has_hint())
check(
    'other channel: one message, blank line instead of the marker',
    reply_text(result) == JOINED_REPLY,
    result,
)

result = ask('messenger', chat='cmt:111_222')
check(
    'Page comment thread: no split hint in the prompt',
    engine_seen and not last_prompt_has_hint(),
)
check(
    'Page comment thread: one reply, blank line instead of the marker',
    reply_text(result) == JOINED_REPLY,
    result,
)

# 5. The personal Zalo sender.
zalo_calls = []
echo_texts = []


async def fake_zalo_tool(conn, tool, args):
    zalo_calls.append((tool, dict(args)))
    return {'success': True, 'messageId': str(len(zalo_calls))}


zc._goi = fake_zalo_tool
zc.ket_noi_theo_id = lambda cid: {'id': cid, 'label': 'Zalo'} if cid == 'zl-1' else None
zc.ghi_da_gui = lambda cid, chat, text: echo_texts.append(text)
zp.NGHI_GIUA_DOAN = 0
ZALO_ACCOUNT = {'id': 'zl-1'}

sent_ok, send_error = asyncio.run(zp.gui(ZALO_ACCOUNT, 'u1', SPLIT_REPLY, 'private'))
sent_texts = [args['text'] for tool, args in zalo_calls if tool == 'zalo_send_message']
check(
    'sender: one Zalo message per part',
    sent_ok and sent_texts == PARTS,
    (sent_ok, send_error, sent_texts),
)
check(
    'sender: each part remembered as our own echo',
    all(text in echo_texts for text in sent_texts),
    echo_texts,
)
check('sender: no marker ever sent', not any(MARK in text for text in sent_texts))

zalo_calls.clear()
plain_message = 'Một tin bình thường.\n\nCó dòng trống nhưng không tách.'
asyncio.run(zp.gui(ZALO_ACCOUNT, 'u1', plain_message, 'private'))
check('sender: a blank line alone does not split', len(zalo_calls) == 1, zalo_calls)

zalo_calls.clear()
too_long = 'x ' * (zp.TIN_TOI_DA)
asyncio.run(zp.gui(ZALO_ACCOUNT, 'u1', f'Ngắn.\n{MARK}\n{too_long}', 'private'))
check(
    'sender: an over-long part is still cut',
    len(zalo_calls) >= 3 and zalo_calls[0][1]['text'] == 'Ngắn.',
    len(zalo_calls),
)

zalo_calls.clear()
tagged_sends = []


async def fake_send_tagged(conn, chat_id, text, mention, styles=()):
    tagged_sends.append((text, mention))
    return True, ''


zp._send_tagged = fake_send_tagged
HOA = {'uid': '9', 'name': 'Hoa'}
asyncio.run(zp.gui(ZALO_ACCOUNT, 'g1', f'Phần một\n{MARK}\nPhần hai', 'group', HOA))
mentions = [mention for _, mention in tagged_sends]
check(
    'group: only the first part tags the person',
    mentions[:1] == [HOA]
    and all(mention is None for mention in mentions[1:])
    and [args['text'] for _, args in zalo_calls] == ['Phần hai'],
    (tagged_sends, zalo_calls),
)

# 5b. The Messenger, Zalo OA and Telegram senders.
import chat_files  # noqa: E402

bot_split.PART_PAUSE_S = 0

messenger_posts = []
messenger = messenger_bot.MessengerBot(
    {'page_id': '1001', 'access_token': 'EAA' + 'x' * 60, 'app_secret': 'a' * 32},
    '',
    None,
    giau_trang_thai=True,
)


async def fake_graph_post(client, path, payload):
    messenger_posts.append((path, payload))
    return {'ok': True, 'message_id': f'm{len(messenger_posts)}'}


messenger._post_json = fake_graph_post
asyncio.run(messenger._send(None, 'psid-7', SPLIT_REPLY))
messages_sent = [
    payload['message']['text'] for path, payload in messenger_posts if path.endswith('/messages')
]
check('Messenger: one message per part', messages_sent == PARTS, messenger_posts)
check(
    "Messenger: each part remembered as the bot's own echo",
    all(chat_files.is_own_echo('messenger', 'psid-7', text=part) for part in PARTS),
)
messenger_posts.clear()
asyncio.run(messenger._send(None, 'cmt:111_222', SPLIT_REPLY))
only_post = messenger_posts[0] if messenger_posts else ('', {'message': ''})
check(
    'Messenger: a comment thread gets one reply, no marker',
    len(messenger_posts) == 1
    and only_post[0] == '111_222/comments'
    and MARK not in only_post[1]['message']
    and '120k ạ.\n\nChị lấy' in only_post[1]['message'],
    messenger_posts,
)

oa_bodies = []
zalo_oa = zalo_oa_bot.ZaloOABot('', '', None, giau_trang_thai=True)


async def fake_oa_call(
    client, method, path, *, json_body=None, params=None, files=None, retry=True
):
    oa_bodies.append(json_body)
    return {'ok': True, 'data': {'message_id': f'o{len(oa_bodies)}'}}


zalo_oa._call = fake_oa_call
asyncio.run(zalo_oa._send(None, 'oa-user-3', SPLIT_REPLY))
check(
    'Zalo OA: one message per part',
    [body['message']['text'] for body in oa_bodies] == PARTS,
    oa_bodies,
)
check(
    "Zalo OA: each part remembered as the bot's own echo",
    all(chat_files.is_own_echo('zalo_oa', 'oa-user-3', text=part) for part in PARTS),
)

telegram_bodies = []


class FakeTelegramResponse:
    status_code = 200
    text = '{}'

    def json(self):
        return {'ok': True}


async def fake_telegram_post(client, method, **kw):
    telegram_bodies.append(kw.get('json') or {})
    return FakeTelegramResponse()


customer_bot = telegram_bot.TelegramBot('1:x', '', None, giau_trang_thai=True)
customer_bot._post = fake_telegram_post
asyncio.run(customer_bot._send(None, '-100', SPLIT_REPLY, reply_to=55))
check(
    'Telegram: one message per part',
    len(telegram_bodies) == 2 and MARK not in str(telegram_bodies),
    telegram_bodies,
)
check(
    'Telegram: only the first part quotes the question',
    len(telegram_bodies) == 2
    and 'reply_parameters' in telegram_bodies[0]
    and 'reply_parameters' not in telegram_bodies[1],
    telegram_bodies,
)
telegram_bodies.clear()
owner_bot = telegram_bot.TelegramBot('1:x', '', None, giau_trang_thai=False)
owner_bot._post = fake_telegram_post
asyncio.run(owner_bot._send(None, '42', f'Cờ {MARK} là dấu tách tin của bot'))
check(
    "Telegram: the owner's own bot never splits or rewrites",
    len(telegram_bodies) == 1 and 'TACH' in str(telegram_bodies[0]),
    telegram_bodies,
)

# 6. Try bot shows the joined text.
preview = asyncio.run(chatbot_runtime.try_message(bot_id, QUESTION))
preview_text = str(preview.get('text'))
check(
    'try: joined text, no marker',
    preview.get('would_reply') and MARK not in preview_text and '\n\n' in preview_text,
    preview,
)

this_file = open(__file__, encoding='utf-8').read()
check(
    'no em dash in this file or bot_split.py',
    chr(0x2014) not in this_file
    and chr(0x2014) not in (SERVER / 'bot_split.py').read_text(encoding='utf-8'),
)

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
