"""New members joining a Zalo group (naota-zalo 1.1.0).

    python tests/run.py zalo_vao_nhom      (offline, the MCP and the CLI are faked)

The bot owner wants to know who just joined a group and when, so the bot's Agent can greet and tag
that person the way the owner's instructions say. Naota only supplies the ABILITY and has no greeting
of its own. naota-zalo 1.1.0 puts each join into the message feed as a `group.join` message that the
newcomer appears to "send".

Four things are guarded:
  1. A `group.join` message becomes a join event in the Inbox, carrying the time Zalo reported.
  2. The event reaches the Agent in an allowed group EVEN when the bot only answers when named, and
     the answer tags the right newcomer.
  3. Naota does not greet on its own: with no instruction the Agent returns [IM_LANG] and nothing goes
     out.
  4. Nothing machine-like is ever said in front of the group: a group that is not allowed stays quiet
     and does not count as someone calling the bot; an engine error is quiet too, no "trục trặc".
     (The hourly reply cap has been removed.)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpjoin-')
os.environ['NAOTA_REPLY_POLICY_SHADOW'] = '1'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import chatbot_tu_dong  # noqa: E402
import conversations  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal  # noqa: E402

failures = []


def check(name, cond, context=''):
    note = f'  [{context}]' if context and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


CONNECTION = {
    'id': 'zalo-1',
    'label': 'Naota An',
    'connector_id': 'zalo',
    'env': {'HOME': '/state/zalo-1'},
}
ALLOWED_GROUP = '6660001'
UNKNOWN_GROUP = '6660009'
GROUP_THREADS = [
    {'threadId': ALLOWED_GROUP, 'name': 'Zoom | NAOTA', 'type': 'group'},
    {'threadId': UNKNOWN_GROUP, 'name': 'Nhóm lạ', 'type': 'group'},
]
mcp_sent, incoming, engine_turns, cli_sends = [], [], [], []
agent_reply = {'v': 'Chào bạn, mừng bạn vào nhóm!'}


def ms_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        mcp_sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': [dict(thread) for thread in GROUP_THREADS]}
    if tool == 'zalo_get_messages':
        batch = list(incoming)
        incoming.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


async def fake_cli(conn, command, positionals=None, options=None, timeout=120):
    cli_sends.append(
        {'command': list(command), 'pos': list(positionals or []), 'opts': list(options or [])}
    )
    return True, {'message': {'msgId': 'm1'}}, ''


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
zc.NHUONG_GIAY = 0.05
zc.THU_LAI_TEN_GIAY = 0
zalo_cli.run_cli = fake_cli


async def fake_engine(text, meta, progress, *, channel='', bot=None):
    engine_turns.append({'text': text, 'meta': dict(meta or {})})
    if isinstance(agent_reply['v'], Exception):
        raise agent_reply['v']
    return {'text': agent_reply['v'], 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-zpjoin-'))
chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda br, slug: (
        {'name': 'Lan', 'role': 'Trợ lý nhóm'},
        'Ai mới vào nhóm thì chào và hỏi họ đang làm nghề gì.',
    ),
)


def join_message(uid, name, thread=ALLOWED_GROUP, secs_ago=2, added_by_me=False):
    """The exact shape of naota-zalo 1.1.0 `joinToBufferMessage`."""
    at = ms_ago(secs_ago)
    return {
        'id': f'join:{thread}:{uid}:{at}',
        'threadId': thread,
        'threadType': 'group',
        'senderId': uid,
        'senderName': name,
        'text': f'[{name} joined the group]',
        'timestamp': at,
        'type': 'group.join',
        'attachment': None,
        'replyTo': None,
        'event': {
            'kind': 'join',
            'groupName': 'Zoom | NAOTA',
            'addedBy': '1' if added_by_me else None,
            'addedByMe': added_by_me,
            'time': at,
        },
    }


def group_chat(uid, text, msg_id, name=None):
    message = {'threadId': ALLOWED_GROUP, 'from': uid}
    if name is not None:
        message['senderName'] = name
    message.update(
        {'type': 'text', 'text': text, 'id': msg_id, 'ts': ms_ago(1), 'threadType': 'group'}
    )
    return message


THREAD_NAMES = {ALLOWED_GROUP: {'name': 'Zoom | NAOTA', 'type': 'group'}}


def normalise(raw):
    return zc.chuan_hoa_tin(dict(CONNECTION), raw, THREAD_NAMES)


def join_event_shape():
    raw = join_message('7001', 'Thu Hà', secs_ago=60)
    event = normalise(raw)
    joined = (event or {}).get('metadata', {}).get('member_join')
    check(
        'group.join becomes a join event whose SENDER is the newcomer (so the answer tags them)',
        event
        and event['chat_type'] == 'group'
        and event['sender_id'] == '7001'
        and event['sender_name'] == 'Thu Hà'
        and event['sender_type'] == 'customer'
        and joined is not None,
        event,
    )
    check(
        'the join time Zalo reported is kept (in seconds)',
        joined and abs(joined['time'] - raw['timestamp'] / 1000) < 0.01,
        joined,
    )
    check(
        "the Inbox shows 'vừa vào nhóm' rather than the MCP's raw English",
        event
        and ('vừa vào nhóm' in event['text'] or 'joined the group' in event['text'])
        and 'Thu Hà' in event['text'],
        event and event['text'],
    )
    plain = normalise(group_chat('7001', 'hi', 'x'))
    check('an ordinary message carries NO join flag', 'member_join' not in plain['metadata'])

    agent_line = zalo_personal.cau_vao_nhom(event)
    check(
        'the line for the Agent says it is an event, with the name and the join time',
        'KHÔNG phải tin nhắn' in agent_line
        and 'Thu Hà' in agent_line
        and 'vừa vào nhóm lúc' in agent_line,
        agent_line,
    )
    check(
        'CANARY: the Agent is told to stay silent with [IM_LANG] when its instructions say nothing about newcomers (Naota never greets on its own)',
        chatbot_runtime.IM_LANG in agent_line,
        agent_line,
    )
    added_by_us = normalise(join_message('7002', 'Nam', added_by_me=True))
    check(
        'someone added by this very account is described that way',
        'chính tài khoản này thêm vào' in zalo_personal.cau_vao_nhom(added_by_us),
    )


def gate_rules():
    settings = {'audience': 'nhom', 'groups': [ALLOWED_GROUP], 'reply_when': 'mention'}
    silence = chatbot_runtime._ly_do_im
    check(
        'allowed group, mention-only mode: a join event still reaches the Agent',
        silence(settings, {'chat_type': 'group', 'chat_id': ALLOWED_GROUP, 'member_join': True})
        == '',
    )
    check(
        'an ordinary message that names nobody stays quiet as before',
        silence(settings, {'chat_type': 'group', 'chat_id': ALLOWED_GROUP}) == 'khong_goi_ten',
    )
    check(
        'in a group that is not allowed a join event does not get through either',
        silence(settings, {'chat_type': 'group', 'chat_id': UNKNOWN_GROUP, 'member_join': True})
        == 'nhom_chua_bat',
    )
    check(
        'Tự đánh giá mode does not judge a join event as if it were a question',
        not chatbot_tu_dong.can_danh_gia(
            {'reply_when': 'auto'}, {'chat_type': 'group', 'member_join': True}
        ),
    )


join_event_shape()
gate_rules()

bot_id, error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
        'reply_when': 'mention',
        'groups': [ALLOWED_GROUP],
    }
)
check('a mention-only bot can be created', bool(bot_id) and not error, error)


async def read_once(wait=0.2):
    await zc.doc_mot_lan(dict(CONNECTION))
    started = time.time()
    while zc._VIEC and time.time() - started < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(wait)


async def arrive(raw):
    incoming.append(raw)
    await read_once()


async def greeting_and_silence():
    await arrive(join_message('7101', 'Thu Hà'))
    check(
        'a newcomer in an allowed group gives the Agent exactly one turn',
        len(engine_turns) == 1,
        engine_turns,
    )
    check(
        "that turn is the event line with the newcomer's name",
        engine_turns
        and 'vừa vào nhóm' in engine_turns[-1]['text']
        and 'Thu Hà' in engine_turns[-1]['text'],
        engine_turns[-1:] and engine_turns[-1]['text'],
    )
    first = cli_sends[0] if cli_sends else {}
    check(
        "the Agent's words go into the group and TAG the right newcomer",
        len(cli_sends) == 1
        and first['pos'][0] == ALLOWED_GROUP
        and first['pos'][1].startswith('@Thu Hà ')
        and '7101' in ' '.join(first['opts'])
        and not mcp_sent,
        (cli_sends, mcp_sent),
    )

    cli_sends.clear()
    agent_reply['v'] = '[IM_LANG]'
    await arrive(join_message('7102', 'Bình'))
    check(
        'when the Agent returns [IM_LANG] nothing is sent',
        not cli_sends and not mcp_sent,
        (cli_sends, mcp_sent),
    )


async def quiet_cases():
    engine_turns.clear()
    agent_reply['v'] = 'Chào bạn!'
    await arrive(join_message('7103', 'Lạ', thread=UNKNOWN_GROUP))
    check(
        'a group that is not allowed costs no model turn and sends nothing',
        not engine_turns and not cli_sends and not mcp_sent,
        (engine_turns, cli_sends),
    )
    waiting = [row for row in chatbot_runtime.nhom_cho(bot_id) if row['chat_id'] == UNKNOWN_GROUP]
    check(
        'CANARY: joining an unknown group does NOT count as someone calling the bot',
        all(int(row.get('lan') or 0) == 0 for row in waiting),
        waiting,
    )

    agent_reply['v'] = RuntimeError('engine hỏng')
    await arrive(join_message('7105', 'Tây'))
    check(
        "an engine error stays quiet, no 'trục trặc' apology in front of the group",
        not cli_sends and not mcp_sent,
        (cli_sends, mcp_sent),
    )
    agent_reply['v'] = 'Chào bạn!'

    engine_turns.clear()
    await arrive(join_message('7106', 'Cũ', secs_ago=3600))
    check(
        'a join event that is too old (start-up buffer) is skipped', not engine_turns, engine_turns
    )


async def no_hourly_cap():
    # The hourly reply cap is gone. Earlier (per person, and before that for the whole group) anyone
    # over the cap got "Anh chị nhắn hơi nhanh..." with their own name tagged.
    cli_sends.clear()
    engine_turns.clear()
    agent_reply['v'] = 'Dạ em trả lời đây ạ'
    for number, (uid, name) in enumerate((('7201', 'An'), ('7202', 'Lê Minh Tâm'))):
        await arrive(group_chat(uid, '@Naota An cho hỏi lịch học', f'r{number}', name=name))
    replies = [send['pos'][1] for send in cli_sends]
    check(
        'two different people tagging the bot are both answered',
        len(engine_turns) == 2 and not any('nhắn hơi nhanh' in text for text in replies),
        replies,
    )
    await arrive(group_chat('7202', '@Naota An hỏi thêm câu nữa', 'r9', name='Lê Minh Tâm'))
    check(
        'CANARY: the same person tagging the bot again is still answered (no hourly ceiling any more)',
        len(engine_turns) == 3
        and not any('nhắn hơi nhanh' in send['pos'][1] for send in cli_sends),
        len(engine_turns),
    )


async def live_run():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('the bot starts', started, start_error)
    await greeting_and_silence()
    await quiet_cases()
    await no_hourly_cap()

    with conversations._conn() as db:
        texts = [row[0] for row in db.execute('SELECT text FROM messages').fetchall()]
    check(
        'the Inbox records that the newcomer joined',
        any('Thu Hà' in text and ('vừa vào nhóm' in text or 'joined' in text) for text in texts),
        texts,
    )
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(live_run())

if failures:
    print(f'\nFAIL - test_zalo_vao_nhom: {len(failures)} lỗi: {failures}')
    raise SystemExit(1)
print('\nOK - test_zalo_vao_nhom: tất cả pass')
