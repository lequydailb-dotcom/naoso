"""A per-chat exception on a personal Zalo bot, exercised end to end.

    python tests/run.py zalo_ngoai_le      (no network, fake MCP)

One bot answers a parent at its own level ("Read only") and the owner's mother at the level her
exception grants ("Full power"), going through the real read loop, Transport and bot runtime.
Her exception also gives her a 10 s wait of her own while everyone else keeps the channel's
default (`CHO_KHACH_IM`).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpngoaile-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402,F401
import channels  # noqa: E402,F401
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo của tôi', 'connector_id': 'zalo'}
MOTHER = 'u_me'
PARENT = 'u_ph1'
LEVEL_MARKER = 'QUYỀN CỦA CUỘC CHAT NÀY'
PERSONAL_ZALO_MARKER = 'Kênh này là Zalo CÁ NHÂN'
sent = []
inbox = []
turns = []  # {'chat', 'text', 'muc', 'prompt'} per engine call
message_numbers = itertools.count(1)


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': [{'threadId': t, 'name': t, 'type': 'user'} for t in (MOTHER, PARENT)]}
    if tool == 'zalo_get_messages':
        batch = list(inbox)
        inbox.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.start = lambda: True  # keep the background read loop from racing the manual reads below


async def recording_engine(text, meta, progress, *, channel='', bot=None, **_):
    turns.append(
        {
            'chat': (meta or {}).get('chat_id'),
            'text': text,
            'muc': (bot or {}).get('muc_quyen'),
            'prompt': chatbot_runtime.build_bot_prompt(bot),
        }
    )
    return {'text': 'Dạ con đây ạ', 'files': []}


chatbot_runtime.wire(
    answer=recording_engine,
    brain_root=lambda b: tempfile.mkdtemp(prefix='brain-'),
    read_agent=lambda br, slug: ({'name': 'Trợ lý', 'role': 'Trợ lý trung tâm'}, 'Trả lời ngắn.'),
)


def text_message(thread, text, quiet_for):
    return {
        'threadId': thread,
        'from': thread,
        'type': 'text',
        'text': text,
        'id': f'm{next(message_numbers)}',
        'ts': int((time.time() - quiet_for) * 1000),
        'threadType': 0,
    }


async def read_messages(*messages, turns_expected=0):
    """Run one read pass, then wait up to 3 s for the bot to reach `turns_expected` turns in all.

    A fixed short pause is not enough: the first turn after start also loads the plugins, which
    takes about 0.3 s on a worker thread.
    """
    inbox.extend(messages)
    await zc.doc_mot_lan(dict(ACCOUNT))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3.0
    while len(turns) < turns_expected and loop.time() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)


async def release_waiting(seconds_ahead):
    zc.xa_hang_cho('zalo-1', time.time() + seconds_ahead)
    await asyncio.sleep(0.3)


def chats_answered():
    return [t['chat'] for t in turns]


mother_exception = {
    'account_id': 'zalo-1',
    'chat_id': MOTHER,
    'ten': 'Mẹ',
    'muc_quyen': 'full',
    'cho_giay': 10,
}
bot_id, create_error = chatbot_store.create_bot(
    {'name': 'Trợ lý Zalo', 'agent_slug': 'tro-ly', 'brain': 'b', 'account_ids': ['zalo-1']}
)
update_ok, update_error = chatbot_store.update_bot(
    bot_id, {'xac_nhan_ngoai_le': True, 'ngoai_le': json.dumps([mother_exception])}
)


async def scenario():
    check(
        '(setup) a read-only personal Zalo bot with one exception for her chat',
        bot_id and update_ok and chatbot_store.get_bot(bot_id)['muc_quyen'] == 'suggest',
        (create_error, update_error),
    )
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('(setup) the bot is running', started and zc.co_bot('zalo-1'), start_error)
    check("the default wait is the channel's", zc.CHO_KHACH_IM == 5)

    # A parent and the mother write at once; both have been quiet for 6 s.
    await read_messages(
        text_message(PARENT, 'Cho em hỏi lịch học', 6),
        text_message(MOTHER, 'Con ơi sửa giúp mẹ file này', 6),
        turns_expected=1,
    )
    check(
        'the parent (default 5 s wait, quiet 6 s) is answered straight after the read',
        chats_answered() == [PARENT],
        turns,
    )
    check(
        'the mother (her own 10 s wait, quiet 6 s) is still waiting', ('zalo-1', MOTHER) in zc._GOM
    )
    check(
        'a chat waiting under its own exception keeps the fast read pace',
        zc._nhip_cua('zalo-1') == zc.NHIP_NHANH,
    )
    await release_waiting(5)
    check('after 10 s of quiet she is answered once', chats_answered() == [PARENT, MOTHER], turns)

    turn_by_chat = {t['chat']: t for t in turns}
    parent_turn = turn_by_chat[PARENT]
    mother_turn = turn_by_chat[MOTHER]
    check(
        "CANARY: the parent's turn runs at the bot's level (Read only)",
        parent_turn['muc'] == 'suggest',
        turn_by_chat,
    )
    check(
        "CANARY: her turn runs at her exception's level (Full power)",
        mother_turn['muc'] == 'full',
        turn_by_chat,
    )
    check(
        "her prompt states the level, the parent's does not",
        LEVEL_MARKER in mother_turn['prompt'] and LEVEL_MARKER not in parent_turn['prompt'],
    )
    mother_prompt = mother_turn['prompt']
    check(
        "CANARY: the exception line sits AFTER the personal-Zalo 'stay silent on family matters' "
        'paragraph, so her messages are not dropped as family chat',
        PERSONAL_ZALO_MARKER in mother_prompt
        and mother_prompt.index(LEVEL_MARKER) > mother_prompt.index(PERSONAL_ZALO_MARKER)
        and 'đừng im chỉ vì đó là chuyện riêng' in mother_prompt,
        mother_prompt[-500:],
    )
    check(
        'each got a reply in their own chat',
        sorted(s['threadId'] for s in sent) == [MOTHER, PARENT],
        sent,
    )
    check(
        'the bot record itself is still Read only',
        chatbot_store.get_bot(bot_id)['muc_quyen'] == 'suggest',
    )

    # Dropping the exception applies from the next message, with no restart.
    chatbot_store.update_bot(bot_id, {'ngoai_le': '[]'})
    turns.clear()
    await read_messages(text_message(MOTHER, 'Mẹ hỏi thêm', 6))
    check(
        "exception removed: her chat drops to the bot's level and the default wait",
        [(t['chat'], t['muc']) for t in turns] == [(MOTHER, 'suggest')],
        turns,
    )
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(scenario())
print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
