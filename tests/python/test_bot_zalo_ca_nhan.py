"""A dedicated bot answering on its own on a PERSONAL Zalo account.

    python tests/run.py bot_zalo_ca_nhan      (offline, the MCP is faked)

Background: personal Zalo used to only RECORD messages into the inbox, bots could only be attached
to Telegram and Zalo Bot, and the "New bot" form did not even offer Zalo. The chosen design: the
bot REPLIES BY ITSELF and DECIDES BY ITSELF whether a reply is appropriate, with no per-contact
switch (the owner runs this account personally and already watches it through the inbox).

Because every message goes out under THE OWNER'S NAME, the guard rails below matter most:

  1. Only TEXT messages count: photos, voice and files are skipped. Groups that were NOT allowed are
     skipped as well (allowed groups do get replies, see test_bot_zalo_nhom.py).
  2. OLD messages (the MCP backlog right after start) are skipped so yesterday's questions are not
     answered again.
  3. If the owner just typed into that chat BY HAND, the bot steps back.
  4. The bot's own reply, coming back through the polling loop as an owner message, is NOT stored a
     second time and does NOT count as "the owner typed"; otherwise the bot would silence itself
     right after its first reply.
  5. A bot answer of [IM_LANG] means send nothing and log nothing as bot speech.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpbot-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import channels  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


ACCOUNT = {'id': 'zalo-1', 'label': 'Zalo của tôi', 'connector_id': 'zalo'}
GREETING = 'Dạ em chào anh chị ạ'
sent_messages = []  # every zalo_send_message call
mcp_inbox = []  # what the fake MCP returns on its next read
engine_reply = {'text': GREETING}
engine_turns = []


def ms_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


def incoming(
    msg_id, text, seconds_ago, *, thread='u1', sender='u1', kind='text', thread_type=0, **extra
):
    """One message in the shape the Zalo MCP returns, timestamped `seconds_ago`."""
    message = {
        'threadId': thread,
        'from': sender,
        'type': kind,
        'text': text,
        'id': msg_id,
        'ts': ms_ago(seconds_ago),
        'threadType': thread_type,
    }
    message.update(extra)
    return message


def from_owner(msg_id, text, seconds_ago):
    return incoming(msg_id, text, seconds_ago, sender='me', isSelf=True)


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent_messages.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {
            'threads': [
                {'threadId': 'u1', 'name': 'Khách A', 'type': 'user'},
                {'threadId': 'g1', 'name': 'Nhóm B', 'type': 'group'},
            ]
        }
    if tool == 'zalo_get_messages':
        batch = list(mcp_inbox)
        mcp_inbox.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
# Deliver each message at once: the waiting window has its own file (test_zalo_cho_khach_nhan_xong.py).
zc.CHO_KHACH_IM = 0


async def fake_engine(text, meta, progress, *, channel='', bot=None):
    """Replaces the model: notes the turn and returns the configured reply."""
    engine_turns.append(
        {'text': text, 'channel': channel, 'prompt': chatbot_runtime.build_bot_prompt(bot)}
    )
    return {'text': engine_reply['text'], 'files': []}


def wire_agent(agent_meta, agent_body):
    chatbot_runtime.wire(
        answer=fake_engine,
        brain_root=lambda b: tempfile.mkdtemp(prefix='brain-'),
        read_agent=lambda br, slug: (agent_meta, agent_body),
    )


wire_agent({'name': 'Lan', 'role': 'Trợ lý bán hàng'}, 'Tư vấn ngắn gọn.')

# 1. Personal Zalo is a channel a bot can attach to, and the form offers it.
personal_spec = channels.spec('zalo_personal')
check(
    'personal Zalo can host a bot (it has a Transport) although it is a kind=account channel',
    personal_spec and personal_spec.kind == 'account' and personal_spec.nl('bot'),
)
check(
    'but it cannot be used to create an account from a token',
    'zalo_personal' not in channels.bot_token_ids(),
)
# A bot can work inside allowed Zalo groups, so the form must show the group section. This check
# used to assert the opposite while bots only answered private chats; the group behaviour itself is
# covered by test_bot_zalo_nhom.py.
personal_ui = next(entry for entry in channels.cho_giao_dien() if entry['id'] == 'zalo_personal')
check(
    'the bot form shows the group section for this channel (bots answer in allowed groups)',
    personal_ui['co_nhom'],
)
virtual_account = channel_accounts.get_account('zalo-1')
check(
    'the Zalo connection shows up as a channel account (virtual, carrying the connection id)',
    virtual_account
    and virtual_account['id'] == 'zalo-1'
    and virtual_account['channel'] == 'zalo_personal'
    and virtual_account['token_set'],
    virtual_account,
)
check(
    'it is listed for picking in the New bot form',
    any(account['id'] == 'zalo-1' for account in channel_accounts.tai_khoan_ao()),
)
check('an unknown connection has no account', channel_accounts.get_account('khong-co') is None)
check(
    'the virtual token is the connection id itself (the supervisor sees something to run)',
    channel_accounts.get_token('zalo-1') == 'zalo-1',
)

# 2. Creating a bot on personal Zalo.
bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
    }
)
check('a bot can be created on personal Zalo', bool(bot_id) and not create_error, create_error)
created = chatbot_store.get_bot(bot_id)
check(
    'the bot reports a token (so the form does not flag it) and its channel is personal Zalo',
    created['token_set'] and created['channel'] == 'zalo_personal',
    (created.get('token_set'), created.get('channel')),
)
second_id, second_error = chatbot_store.create_bot(
    {'name': 'Hai', 'agent_slug': 'hai', 'brain': 'b', 'account_ids': ['zalo-1']}
)
check('one account holds one bot only', not second_id and 'trực' in second_error, second_error)
check(
    'an account that has a bot is no longer free',
    bool(chatbot_store.bots_using_account('zalo-1')),
)


async def wait_sent(sent: list, n: int, limit: float = 3.0):
    """Wait for the fake Zalo to hold `n` sent messages (at most `limit` s), then a beat for strays.

    A fixed 0.3 s pause was flaky: the first bot turn after start also loads the plugins (around
    0.3 s, now on a worker thread), so the reply arrived after this step's check and inside the
    next one. Only steps expecting a reply use this; steps expecting silence keep a fixed wait."""
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    while len(sent) < n and loop.time() < end:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)


def stored_messages():
    with conversations._conn() as cx:
        return [
            (row[0], row[1])
            for row in cx.execute('SELECT text, sender_type FROM messages ORDER BY id').fetchall()
        ]


def stored_sender_types():
    with conversations._conn() as cx:
        return [
            row[0] for row in cx.execute('SELECT sender_type FROM messages ORDER BY id').fetchall()
        ]


def bot_lines():
    return [row for row in stored_messages() if row[1] == 'ai']


async def poll_once():
    await zc.doc_mot_lan(dict(ACCOUNT))


async def poll_and_settle():
    await poll_once()
    await asyncio.sleep(0.3)


async def run_live_bot():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check(
        'starting the bot works and registers it with the polling loop',
        started and zc.co_bot('zalo-1'),
        start_error,
    )
    state = chatbot_runtime.status(bot_id)
    check('the bot card shows it alive (poller running)', state['running'], state)

    # A new PRIVATE customer message: the bot answers.
    mcp_inbox.append(incoming('m1', 'Bên em còn hàng không?', 5, senderName='Khách A'))
    await poll_once()
    await wait_sent(sent_messages, 1)
    check(
        'a private customer message gets exactly one bot reply',
        len(sent_messages) == 1,
        sent_messages,
    )
    first = sent_messages[0] if sent_messages else {}
    check(
        'sent to the right person, as a private chat, with the right text',
        sent_messages
        and first['threadId'] == 'u1'
        and first['type'] == 0
        and first['text'] == GREETING,
        sent_messages,
    )
    check(
        'the model is told it may DECIDE to stay silent on this channel',
        engine_turns and '[IM_LANG]' in engine_turns[0]['prompt'],
        engine_turns[:1],
    )

    chat_rows = (
        conversations.tin_cua_cuoc_chat('zalo_personal', 'zalo-1', 'u1')
        if hasattr(conversations, 'tin_cua_cuoc_chat')
        else None
    )
    if chat_rows is None:
        with conversations._conn() as cx:
            chat_rows = [
                dict(row)
                for row in cx.execute(
                    'SELECT sender_type, text FROM messages ORDER BY id'
                ).fetchall()
            ]
    kinds = [row['sender_type'] for row in chat_rows]
    check(
        'the inbox has the customer message and the bot line, ONCE each (no duplicate)',
        kinds.count('customer') == 1 and kinds.count('ai') == 1,
        kinds,
    )

    # The echo: the bot's own reply comes back as if the owner had typed it.
    mcp_inbox.append(from_owner('m2', GREETING, 1))
    await poll_once()
    kinds = stored_sender_types()
    check(
        "CANARY: the echo of the bot's reply is NOT stored again as a 'real person' message",
        kinds.count('human') == 0,
        kinds,
    )
    check(
        'nor counted as the owner typing (or the bot would mute itself after one reply)',
        not zc.chu_vua_nhan_tay('zalo-1', 'u1'),
    )

    # Guard rails: a group, a photo and an old message.
    sent_messages.clear()
    mcp_inbox.extend(
        [
            incoming(
                'g-1', 'Cả nhà ơi', 2, thread='g1', sender='u9', thread_type=1, senderName='Ai đó'
            ),
            incoming('a-1', '', 2, kind='image'),
            incoming('cu-1', 'Hỏi từ hôm qua', zc.TUOI_TOI_DA + 600),
        ]
    )
    turns_before = len(engine_turns)
    await poll_and_settle()
    check(
        'group, photo and old message: the bot does NOT reply and spends no model turn',
        not sent_messages and len(engine_turns) == turns_before,
        (sent_messages, len(engine_turns) - turns_before),
    )

    # The owner just typed into this chat: the bot steps aside.
    mcp_inbox.extend(
        [
            from_owner('t-1', 'Để anh trả lời nhé', 20),
            incoming('k-2', 'Vậy giá bao nhiêu anh?', 3),
        ]
    )
    await poll_and_settle()
    check(
        'the owner just typed, so the bot stays quiet',
        not sent_messages and len(engine_turns) == turns_before,
        sent_messages,
    )
    check(
        'but the customer message still reaches the inbox',
        any(row[0] == 'Vậy giá bao nhiêu anh?' for row in stored_messages()),
    )

    # Once the hand-off window is over the bot answers again.
    zc._TAY[('zalo-1', 'u1')] = time.time() - zc.TAY_IM - 5
    mcp_inbox.append(incoming('k-3', 'Alo anh ơi', 2))
    await poll_and_settle()
    check('after the hand-off window the bot replies again', len(sent_messages) == 1, sent_messages)

    # The bot DECIDES to stay silent.
    sent_messages.clear()
    engine_reply['text'] = '[IM_LANG]'
    zc._TAY.clear()
    lines_before = bot_lines()
    mcp_inbox.append(incoming('k-4', 'Tối nay đi nhậu không?', 2))
    await poll_and_settle()
    check('a bot answer of [IM_LANG] sends nothing', not sent_messages, sent_messages)
    check('and is not stored in the inbox as bot speech', bot_lines() == lines_before)

    chatbot_runtime.stop_bot(bot_id)
    check('stopping the bot unregisters it from the polling loop', not zc.co_bot('zalo-1'))


asyncio.run(run_live_bot())

# 3. The "personal Zalo" paragraph exists only on this channel.
PLAIN_BOT = {'name': 'Lan', 'agent': {'brain': 'b', 'slug': 'lan'}}


def prompt_on(bot, channel):
    return chatbot_runtime.build_bot_prompt(dict(bot, _kenh_luot=channel))


check(
    'the Telegram prompt has NO decide-to-stay-silent paragraph',
    '[IM_LANG]' not in prompt_on(PLAIN_BOT, 'telegram'),
)
check('the personal Zalo prompt has it', '[IM_LANG]' in prompt_on(PLAIN_BOT, 'zalo_personal'))

# The owner's role file wins over Naota's personal-Zalo default.
# The default paragraph used to come AFTER the Agent file and flatly said "private matters: do NOT
# answer", which overrode the owner's own words (a teacher's Agent said a student sharing something
# personal still gets one short reply, yet "Thầy ơi con buồn quá" got silence). It now comes BEFORE
# the Agent file and says the Agent takes precedence.
wire_agent(
    {'name': 'Trợ lý', 'role': 'Trợ lý lớp học'},
    'Học sinh kể chuyện riêng thì vẫn đáp một câu ngắn rồi kéo về việc lớp.',
)
CLASS_BOT = {
    'name': 'Trợ lý',
    'agent': {'brain': 'b', 'slug': 'tro-ly'},
    '_kenh_luot': 'zalo_personal',
}
class_prompt = chatbot_runtime.build_bot_prompt(CLASS_BOT)
check(
    'personal Zalo keeps its default paragraph (stay silent when unsure)',
    '[IM_LANG]' in class_prompt,
)
check(
    "the default paragraph says outright that the owner's role guidance WINS over it",
    'LUÔN thắng đoạn này' in class_prompt,
)
check(
    'the default paragraph comes BEFORE the Agent file (the owner rule is read last)',
    0
    <= class_prompt.index('Zalo CÁ NHÂN của chủ')
    < class_prompt.index('Học sinh kể chuyện riêng'),
    class_prompt,
)
check(
    'the stay-quiet-on-private-matters rule only covers messages the role guidance does NOT mention',
    class_prompt.index('hướng dẫn vai KHÔNG nói tới')
    < class_prompt.index('chuyện riêng tư, chuyện gia đình'),
)
check('Telegram does not have this paragraph', '[IM_LANG]' not in prompt_on(CLASS_BOT, 'telegram'))
wire_agent({}, '')
no_agent_prompt = chatbot_runtime.build_bot_prompt(CLASS_BOT)
check(
    'a bot whose Agent fails to load keeps the safe default (silence)',
    '[IM_LANG]' in no_agent_prompt and 'chưa nạp được hướng dẫn' in no_agent_prompt,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
