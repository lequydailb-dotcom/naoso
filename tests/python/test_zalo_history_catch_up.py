"""Private Zalo messages the live feed missed are recovered from naota-zalo's history file.

    python tests/run.py zalo_history_catch_up      (offline, no MCP)

What happened in the field: the inbox showed a private chat ending at 09:28 while the phone kept going
until 09:53, in both directions, and `zalo_get_history` held every message. The owner asked for no
timer, only work when something signals it. So `zalo_personal_channel` watches naota-zalo's
`history.jsonl`: an unchanged file costs a single stat call, new lines are queued, and `catch_up`
writes the ones the inbox lacks. Covered here (the module's comment block lists the same rules):
  the signal itself (no work while the file stays the same size, only new lines are read, a line
  still being written waits, a rewritten file is handled), 1. private chats only, 2. a new line waits
  RECONCILE_MIN_AGE and for the live buffer to drain, 3. nothing goes to the bot, and the owner's own
  message still counts as hand typing, 4. the account's own sentence already stored without an id is
  not duplicated and receives the id, 5. stickers and short emoji are skipped, 6. older messages only
  fill gaps in chats the inbox already follows;
and also: a late arrival never becomes the chat's last message, and identical words sent twice stay
two messages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zcatch-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


NOW = time.time()
ACCOUNT = 'zalo-1'


def history_line(
    msg_id,
    thread,
    text,
    minutes_ago,
    mine=False,
    thread_type='dm',
    sender='u-xa',
    name='Xuan Anh',
    kind='text',
):
    """One line of history.jsonl as naota-zalo writes it."""
    return {
        'msgId': str(msg_id),
        'threadId': thread,
        'threadType': thread_type,
        'senderId': 'me' if mine else sender,
        'senderName': 'Me' if mine else name,
        'isSelf': mine,
        'text': text,
        'timestamp': int((NOW - minutes_ago * 60) * 1000),
        'type': kind,
    }


def live_event(msg_id, thread, text, minutes_ago, sender_type='customer'):
    """A message as the live feed stores it in the inbox."""
    return {
        'channel': 'zalo_personal',
        'account_id': ACCOUNT,
        'account_name': 'Lan Anh',
        'external_chat_id': thread,
        'chat_type': 'private',
        'sender_type': sender_type,
        'sender_id': 'u-xa' if sender_type == 'customer' else '',
        'sender_name': 'Xuan Anh',
        'message_type': 'text',
        'text': text,
        'external_message_id': msg_id,
        'created_at': NOW - minutes_ago * 60,
    }


# What the live feed left behind: the chat ends at the poster exchange (09:28 in the report).
conversations.ghi_su_kien(live_event('1', 'xa', 'E vac di chay ads luon ma', 30, 'human'))
conversations.ghi_su_kien(live_event('2', 'xa', 'no lam qua poster xin the nhi', 29))
# A bot reply sent through the inbox; Zalo has not assigned it an id yet.
bot_reply = live_event('', 'xa', 'Da, poster ben em lam bang AI a', 28, 'ai')
conversations.ghi_su_kien(dict(bot_reply, sender_name='Bot'))

HISTORY = [
    history_line(1, 'xa', 'E vac di chay ads luon ma', 30, mine=True),
    history_line(2, 'xa', 'no lam qua poster xin the nhi', 29),
    history_line(3, 'xa', 'Da, poster ben em lam bang AI a', 28, mine=True),  # bot echo, rule 4
    history_line(4, 'xa', 'next version duoc release lien tuc a', 20),
    history_line(5, 'xa', 'cai nay la update realtime theo khach hang', 19, mine=True),
    history_line(6, 'xa', '', 18, kind='chat.sticker'),  # rule 5
    history_line(7, 'xa', '\U0001f44d', 17),  # rule 5
    history_line(8, 'xa', 'that nghiep thoi chu co sao dau e', 16),
    history_line(9, 'g1', 'tin trong nhom', 15, thread_type='group', sender='u-g'),  # rule 1
    history_line(10, 'xa', 'vua nhan xong', 0.5),  # rule 2: still too new
    history_line(
        11, 'new', 'old chat before the first read', 50, sender='u-n', name='Khach N'
    ),  # 6
    history_line(12, 'new', 'new chat after the first read', 5, sender='u-n', name='Khach N'),
]
CONNECTION = {
    'id': ACCOUNT,
    'label': 'Lan Anh',
    'connector_id': 'zalo',
    'env': {'HOME': tempfile.mkdtemp(prefix='naota-zhome-')},
}
HISTORY_FILE = zc.history_path(CONNECTION)
os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
LATER = NOW + zc.RECONCILE_MIN_AGE + 1
builtin_open = open


def append_lines(*lines, partial=''):
    with builtin_open(HISTORY_FILE, 'a', encoding='utf-8') as handle:
        for line in lines:
            handle.write(json.dumps(line, ensure_ascii=False) + '\n')
        handle.write(partial)


def chats_by_thread():
    return {chat['external_chat_id']: chat for chat in conversations.danh_sach(limit=50)}


def chat_texts(chat):
    return [m['text'] for m in conversations.tin_nhan(int(chat['id']), limit=200)]


def drain_twice():
    zc._history_turn(CONNECTION, state, NOW)
    zc._history_turn(CONNECTION, state, LATER)


handed_to_bot = []
zc._giao_cho_bot = lambda conn, ev: handed_to_bot.append(ev)
state = zc._TT.setdefault(ACCOUNT, {})
state['first_read'] = NOW - 10 * 60
state['drained'] = True
state['ten'] = {'xa': {'name': 'Xuan Anh', 'type': 'dm'}, 'g1': {'name': 'Nhom', 'type': 'group'}}

# ---- The signal: an unchanged file costs nothing
append_lines(*HISTORY[:3])
check(
    'the first look at an existing file queues its recent private messages',
    zc.watch_history(CONNECTION, NOW) == 3,
)
check('an unchanged file is neither read nor queued', zc.watch_history(CONNECTION, NOW) == 0)

open_count = {'n': 0}


def counting_open(*args, **kwargs):
    if args and str(args[0]) == HISTORY_FILE:
        open_count['n'] += 1
    return builtin_open(*args, **kwargs)


zc.open = counting_open  # shadows the builtin inside the module only
for _ in range(50):
    zc._history_turn(CONNECTION, state, NOW)
check('a full idle day of read turns never opens the file', open_count['n'] == 0, open_count)
check(
    'a full idle day of read turns adds nothing to the queue',
    len(state.get('history_pending') or []) == 3,
    state.get('history_pending'),
)

# ---- New lines arrive while the last one is still half written
last_line = json.dumps(HISTORY[11])
append_lines(*HISTORY[3:11], partial=last_line[:20])
queued = zc.watch_history(CONNECTION, NOW)
check(
    'only complete new private lines are queued (the group line and the half line are not)',
    queued == 7,
    queued,
)
check('those lines cost a single open of the file', open_count['n'] == 1, open_count)
with builtin_open(HISTORY_FILE, 'a', encoding='utf-8') as handle:
    handle.write(last_line[20:] + '\n')
check('the finished half line is queued on the next look', zc.watch_history(CONNECTION, NOW) == 1)

# ---- Rule 2: hold back before RECONCILE_MIN_AGE and while the live buffer is not drained
zc._history_turn(CONNECTION, state, NOW + 10)
chat = chats_by_thread()['xa']
check('rule 2: queued lines wait for RECONCILE_MIN_AGE', int(chat['message_count']) == 3, chat)
state['drained'] = False
zc._history_turn(CONNECTION, state, LATER)
chat = chats_by_thread()['xa']
check(
    'rule 2: nothing is released while the live buffer still has messages',
    int(chat['message_count']) == 3,
    chat,
)
state['drained'] = True
zc._history_turn(CONNECTION, state, LATER)

chats = chats_by_thread()
chat = chats.get('xa') or {}
rows = conversations.tin_nhan(int(chat['id']))
texts = [m['text'] for m in rows]
check(
    'the chat gets the messages it was missing',
    texts[-4:]
    == [
        'next version duoc release lien tuc a',
        'cai nay la update realtime theo khach hang',
        'that nghiep thoi chu co sao dau e',
        'vua nhan xong',
    ],
    texts,
)
check(
    "rule 4: the bot's sentence is stored only once",
    texts.count('Da, poster ben em lam bang AI a') == 1,
    texts,
)
bot_row = next(m for m in rows if m['text'].startswith('Da, poster'))
check("rule 4: the bot's row now carries Zalo's id", bot_row['external_message_id'] == '3', bot_row)
owner_row = next(m for m in rows if m['text'].startswith('cai nay la update'))
check(
    "the owner's recovered message is stored as human",
    owner_row['sender_type'] == 'human',
    owner_row,
)
check(
    "the customer's recovered message is stored as customer",
    rows[-1]['sender_type'] == 'customer',
    rows[-1],
)
check(
    'every recovered message is marked as recovered',
    all((m.get('metadata') or {}).get('recovered') for m in rows[-4:]),
    rows[-4:],
)
check(
    'rule 5: the sticker and the short emoji are skipped',
    not any(m['message_type'] == 'sticker' or m['text'] == '\U0001f44d' for m in rows),
    texts,
)
check('rule 1: the group is left alone', 'g1' not in chats, list(chats))
check('rule 3: the bot is handed nothing', handed_to_bot == [], handed_to_bot)
check(
    "rule 3: the owner's recovered message counts as hand typing",
    zc._TAY.get((ACCOUNT, 'xa'), 0) >= NOW - 19 * 60 - 1,
    zc._TAY,
)
check('recovered customer messages are unread', int(chat.get('unread_count') or 0) >= 2, chat)
check(
    "the newest message is the chat's last message",
    chat.get('last_message', '') == 'vua nhan xong',
    chat,
)
unknown_chat = chats.get('new') or {}
unknown_rows = conversations.tin_nhan(int(unknown_chat['id'])) if unknown_chat else []
unknown_texts = [m['text'] for m in unknown_rows]
check(
    'rule 6: a chat the inbox did not know only gets messages newer than the first read',
    unknown_texts == ['new chat after the first read'],
    unknown_texts,
)
check(
    'the queue is empty after the release',
    not state.get('history_pending'),
    state.get('history_pending'),
)

# ---- naota-zalo compacts the file (same recent lines again): nothing is stored twice
count_before = int(chat['message_count'])
with builtin_open(HISTORY_FILE, 'rb') as handle:
    old_bytes = handle.read()
os.remove(HISTORY_FILE)
with builtin_open(HISTORY_FILE, 'wb') as handle:
    handle.write(old_bytes.split(b'\n', 1)[1])  # shorter file, same recent lines
zc.watch_history(CONNECTION, NOW)
zc._history_turn(CONNECTION, state, LATER)
chat = chats_by_thread()['xa']
check(
    'a rewritten file is read again and nothing is stored twice',
    int(chat['message_count']) == count_before,
    chat,
)

# ---- A message found late does not push out the last message
conversations.ghi_su_kien(live_event('50', 'xa', 'newest live message', 1))
append_lines(history_line(51, 'xa', 'older message found late', 10))
drain_twice()
chat = chats_by_thread()['xa']
check('the older message found late is stored', 'older message found late' in chat_texts(chat))
check(
    'the older message found late does not become the last message',
    chat.get('last_message') == 'newest live message',
    chat,
)

# ---- The live feed keeps its rule: whatever it writes last is the last message
conversations.ghi_su_kien(live_event('60', 'xa', 'live but stamped earlier', 3))
chat = chats_by_thread()['xa']
check(
    'a live message becomes the last message regardless of its timestamp',
    chat.get('last_message') == 'live but stamped earlier',
    chat,
)

# ---- The owner sends the same words twice: two separate messages
conversations.ghi_su_kien(live_event('70', 'xa', 'ok', 4, 'human'))
append_lines(
    history_line(70, 'xa', 'ok', 4, mine=True),
    history_line(71, 'xa', 'ok', 3.5, mine=True),
)
drain_twice()
oks = [m for m in conversations.tin_nhan(int(chat['id']), limit=200) if m['text'] == 'ok']
check(
    'identical words typed twice by the owner are kept as two messages',
    sorted(m['external_message_id'] for m in oks) == ['70', '71'],
    oks,
)

# ---- A replay older than RECONCILE_WINDOW is never stored
append_lines(history_line(80, 'xa', 'a replay from yesterday', 24 * 60))
drain_twice()
check(
    'a replayed message older than RECONCILE_WINDOW is skipped',
    'a replay from yesterday' not in chat_texts(chat),
)

# ---- With no history file nothing goes wrong
other_account = dict(CONNECTION, id='other', env={'HOME': tempfile.mkdtemp()})
check('without a history file nothing happens', zc.watch_history(other_account, NOW) == 0)

# ---- No MCP call and no timer: the read loop runs the turn after each good read
module_source = builtin_open(
    os.path.join(SERVER, 'zalo_personal_channel.py'), encoding='utf-8'
).read()
check(
    'the read loop runs the history turn on a worker thread after each good read',
    'await asyncio.to_thread(_history_turn, conn, state)' in module_source,
)
catch_up_section = module_source[
    module_source.index('# Catching up from the history') : module_source.index('# The read loop\n')
]
check('catching up never calls the MCP', 'zalo_search_history' not in catch_up_section)

check('no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
