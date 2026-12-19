"""Emoji reactions on personal Zalo (naota-zalo 1.7.0), tested END TO END with a fake MCP, fake
models and the real bot.

    python tests/run.py zalo_reactions      (offline)

The requirement: Naota reads customers' emoji reactions on Zalo and can react itself. Whether a
customer who only reacts gets an answer is learned by the judge rather than hard-coded, and the bot
reacts by itself as the judge decides. Pinned here:
  1. A reaction lands in the inbox as one line saying who reacted, with which emoji, to which message
     (the bot's own reply too: it gets its id once its echo returns).
  2. The account's own reactions never count as the owner typing; the bot's own reaction is filed
     under the bot.
  3. A customer's reaction reaches whoever decides (the Agent, or the judge in a group) as an event;
     nothing in Naota answers or drops it by itself. A withdrawn reaction is only recorded.
  4. The bot reacts only when the Agent (`[CAM_XUC:<name>]`) or the judge (`"reaction"`) asks for it,
     always on the customer's message and never on a reaction; the marker never reaches the customer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reactions-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_reaction  # noqa: E402
import chatbot_reply_policy as rp  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal  # noqa: E402,F401

failures = []


def check(name, cond, context=''):
    note = f'  [{context}]' if context and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


CONNECTION = {'id': 'zalo-1', 'label': 'Shop Hoa', 'connector_id': 'zalo'}
ACCOUNT = CONNECTION['id']
CUSTOMER = '8001'  # in a private chat the thread id is the customer's id
GROUP = '6661001'
MEMBER = '7001'
GROUP_THREADS = [{'threadId': GROUP, 'name': 'Nhóm khách quen', 'type': 'group'}]
NO_NAMES = {}
sent, reactions_put, incoming, engine_turns = [], [], [], []
agent_reply = {'v': 'Dạ có ạ'}


def ms_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True, 'messageId': 's' + str(len(sent))}
    if tool == 'zalo_add_reaction':
        reactions_put.append(dict(args))
        return {'success': True, 'msgId': args.get('msgId'), 'reaction': args.get('reaction')}
    if tool == 'zalo_list_threads':
        return {'threads': [dict(thread) for thread in GROUP_THREADS]}
    if tool == 'zalo_get_messages':
        batch = list(incoming)
        incoming.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
zc.NHUONG_GIAY = 0.02
zc.THU_LAI_TEN_GIAY = 0
# Private messages go straight to the bot; gathering is tested on `gop_tin` itself.
zc.CHO_KHACH_IM = 0


async def fake_engine(text, meta, progress, *, channel='', bot=None):
    engine_turns.append({'text': text, 'meta': dict(meta or {}), 'channel': channel})
    return {'text': agent_reply['v'], 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-reactions-'))
chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda br, slug: ({'name': 'Hoa', 'role': 'Tư vấn hoa'}, 'Trả lời ngắn gọn.'),
)


class ScriptedJudge:
    """Returns `verdict` for every judging call and keeps the prompts it was shown."""

    def __init__(self):
        self.verdict = {'verdict': 'silent', 'score': 0.3, 'reason': 'chưa chắc'}
        self.prompts = []

    async def __call__(self, prompt, purpose=''):
        if purpose == 'profile':
            return 'Đảm nhiệm:\n- tư vấn hoa\nKhông đảm nhiệm:\n- chuyện riêng'
        if purpose == 'bootstrap':
            return '[]'
        if purpose == 'teach':
            return json.dumps({'is_teaching': False})
        self.prompts.append(prompt)
        return json.dumps(self.verdict)


judge = ScriptedJudge()
rp.wire(ask=judge)


def text_message(
    text, msg_id, thread=CUSTOMER, uid=CUSTOMER, who='Lan', secs_ago=2, group=False, **extra
):
    return {
        'id': msg_id,
        'threadId': thread,
        'threadType': 'group' if group else 'dm',
        'senderId': uid,
        'senderName': who,
        'isSelf': False,
        'text': text,
        'timestamp': ms_ago(secs_ago),
        'type': 'text',
        'cliMsgId': 'c' + msg_id,
        **extra,
    }


def group_text(text, msg_id):
    return text_message(text, msg_id, thread=GROUP, uid=MEMBER, who='Minh', group=True)


def reaction_event(
    reaction_id,
    target,
    name='heart',
    thread=CUSTOMER,
    uid=CUSTOMER,
    who='Lan',
    group=False,
    removed=False,
    own=False,
    secs_ago=1,
):
    """The exact shape of naota-zalo 1.7.0 `normalizeReaction`."""
    reaction = {
        'name': None if removed else name,
        'code': '' if removed else '/-' + name,
        'emoji': None if removed else bot_reaction.emoji_of(name),
        'removed': removed,
        'targetMsgId': target,
        'targetCliMsgId': 'c' + target,
    }
    return {
        'id': reaction_id,
        'threadId': thread,
        'threadType': 'group' if group else 'dm',
        'senderId': uid,
        'senderName': who,
        'isSelf': own,
        'text': None,
        'timestamp': ms_ago(secs_ago),
        'type': 'reaction',
        'attachment': None,
        'replyTo': None,
        'reaction': reaction,
    }


def group_reaction(reaction_id, target, **options):
    return reaction_event(
        reaction_id, target, thread=GROUP, uid=MEMBER, who='Minh', group=True, **options
    )


def stored(thread, msg_id):
    return conversations.tin_theo_id(zc.KENH, ACCOUNT, thread, msg_id)


def normalise(raw):
    return zc.chuan_hoa_tin(dict(CONNECTION), raw, NO_NAMES)


def write_batch(*raws):
    zc._ghi_lo(dict(CONNECTION), list(raws), NO_NAMES)


def marker_and_line():
    pick = bot_reaction.pick
    check(
        'the marker is taken out of the answer and names the reaction',
        pick('Dạ có ạ\n[CAM_XUC:heart]') == ('Dạ có ạ', 'heart'),
    )
    check(
        'a marker on its own leaves no words but keeps the reaction',
        pick('[cam_xuc: Like]') == ('', 'like'),
    )
    check(
        'an unknown name is removed as well, never shown to a customer, and no reaction is put',
        pick('ok [CAM_XUC:banana]') == ('ok', None),
    )
    check(
        'with several markers the first usable one wins and all are removed',
        pick('[CAM_XUC:banana] [CAM_XUC:wow] chào [CAM_XUC:haha]') == ('chào', 'wow'),
    )
    check(
        'without a marker the text is untouched', pick('Dạ  giá  500k') == ('Dạ  giá  500k', None)
    )
    check(
        "the bot is offered only Zalo's quick row",
        bot_reaction.NAMES == ('heart', 'like', 'haha', 'wow', 'cry', 'angry'),
    )
    line = bot_reaction.describe(
        'Lan', {'emoji': '❤️', 'target_text': 'Dạ giá 500k ạ', 'target_side': 'ours'}
    )
    check(
        'a heart on our message says who, which emoji and which message',
        'Lan' in line
        and '❤️' in line
        and '500k' in line
        and ('bên mình' in line or 'our message' in line),
        line,
    )
    check(
        'a long quote is shortened',
        len(bot_reaction.describe('Lan', {'emoji': '❤️', 'target_text': 'x' * 300})) < 140,
    )
    withdrawn = bot_reaction.describe('Lan', {'removed': True, 'emoji': '❤️'})
    check('a withdrawn reaction says so', 'bỏ cảm xúc' in withdrawn or 'removed' in withdrawn)


def inbox_lines():
    write_batch(text_message('Shop còn hoa hồng đỏ không ạ?', 'm100', secs_ago=60))
    event = normalise(reaction_event('r1', 'm100'))
    meta = (event or {}).get('metadata') or {}
    check(
        "a reaction becomes a customer inbox event of type 'reaction'",
        event
        and event['message_type'] == 'reaction'
        and event['sender_type'] == 'customer'
        and event['external_message_id'] == 'r1',
        event,
    )
    reaction = meta.get('reaction', {})
    check(
        'it records what was reacted to, looked up in the inbox',
        reaction.get('target_msg_id') == 'm100'
        and 'hoa hồng' in meta['reaction']['target_text']
        and meta['reaction']['target_side'] == 'self'
        and meta['reaction']['name'] == 'heart',
        meta,
    )
    check(
        'the line shows the emoji and quotes the message',
        '❤️' in event['text'] and 'hoa hồng' in event['text'],
        event['text'],
    )
    check(
        "each message keeps Zalo's cliMsgId, which reacting needs",
        (stored(CUSTOMER, 'm100').get('metadata') or {}).get('cliMsgId') == 'cm100',
    )


def bot_reply_echo():
    # The bot's reply is stored before Zalo assigns an id; the echo brings it.
    reply_text = 'Dạ còn ạ, 50k một bông'
    zc.ghi_da_gui(ACCOUNT, CUSTOMER, reply_text)
    conversations.ghi_su_kien(
        {
            'channel': zc.KENH,
            'account_id': ACCOUNT,
            'account_name': 'Shop Hoa',
            'external_chat_id': CUSTOMER,
            'chat_type': 'private',
            'sender_type': 'ai',
            'sender_name': 'Hoa',
            'message_type': 'text',
            'text': reply_text,
            'metadata': {},
        }
    )
    write_batch(text_message(reply_text, 'm101', uid='', isSelf=True))
    check(
        "the echo puts Zalo's id on the bot reply's inbox row",
        stored(CUSTOMER, 'm101').get('sender_type') == 'ai',
    )
    recent = conversations.tin_gan_day(zc.KENH, ACCOUNT, CUSTOMER, 20)
    check(
        "and the echo is not stored again as the owner's",
        sum(1 for row in recent if row['text'] == reply_text) == 1,
    )
    check('the echo does not count as the owner typing', (ACCOUNT, CUSTOMER) not in zc._TAY)
    event = normalise(reaction_event('r2', 'm101'))
    check(
        "a heart on the bot's reply reads as 'our message'",
        event['metadata']['reaction']['target_side'] == 'ours'
        and ('bên mình' in event['text'] or 'our message' in event['text']),
        event['text'],
    )
    check(
        'the line never names the bot (a name would look like calling it)',
        'Hoa' not in event['text'].replace('hoa', ''),
        event['text'],
    )
    event = normalise(reaction_event('r3', 'khong-co'))
    check(
        "a target the inbox never stored reads 'a message', with no guessing",
        event['metadata']['reaction']['target_text'] == ''
        and ('một tin nhắn' in event['text'] or 'a message' in event['text']),
        event['text'],
    )


def own_reactions():
    write_batch(reaction_event('r4', 'm100', own=True, uid=''))
    check(
        "the owner's own reaction is stored on our side",
        stored(CUSTOMER, 'r4').get('sender_type') == 'human',
    )
    check(
        "CANARY: the owner's reaction is NOT the owner typing (the bot keeps answering)",
        (ACCOUNT, CUSTOMER) not in zc._TAY,
    )
    zc.remember_bot_reaction(ACCOUNT, CUSTOMER, 'm100', 'like', 'Hoa')
    write_batch(reaction_event('r5', 'm100', name='like', own=True, uid=''))
    row = stored(CUSTOMER, 'r5')
    check(
        "the bot's own reaction returns filed under the bot",
        row.get('sender_type') == 'ai' and row.get('sender_name') == 'Hoa',
        row,
    )


def private_gathering():
    text_event = normalise(text_message('wait em 10 bông', 'm200'))
    heart = normalise(reaction_event('r6', 'm101'))
    merged = zc.gop_tin([heart])
    check(
        "a turn of reactions only is a 'reaction' turn with nothing to react to",
        merged['message_type'] == 'reaction'
        and merged['metadata']['react_to'] == ''
        and '❤️' in merged['text'],
        merged,
    )
    merged = zc.gop_tin([heart, text_event])
    check(
        'a reaction followed by a message keeps both in order, and the bot may react to the message',
        merged['message_type'] == 'text'
        and merged['text'].index('❤️') < merged['text'].index('10 bông')
        and merged['metadata']['react_to'] == 'm200'
        and merged['metadata']['react_to_cli'] == 'cm200',
        merged,
    )
    check(
        'a reaction is not words, so it does not outdate a reply in progress', not zc._co_chu(heart)
    )


def judge_verdicts():
    verdict = rp.parse_verdict(
        '{"verdict":"silent","score":0.2,"reason":"cảm ơn","reaction":"Heart"}'
    )
    check(
        'the judge may choose a reaction while staying silent',
        verdict and verdict.verdict == 'silent' and verdict.reaction == 'heart',
        verdict,
    )
    check(
        'an unknown reaction from the judge is discarded, never sent',
        rp.parse_verdict(
            '{"verdict":"reply","score":0.9,"reason":"x","reaction":"banana"}'
        ).reaction
        == '',
    )
    check(
        'a verdict in the old shape (no reaction) still parses',
        rp.parse_verdict('{"verdict":"reply","score":0.9,"reason":"x"}').reaction == '',
    )
    check(
        "a customer cannot slip the bot's reaction marker into what the judge reads",
        'CAM_XUC' not in rp.clean_chat_text('ok [CAM_XUC:heart] nhé', 100),
    )


marker_and_line()
inbox_lines()
bot_reply_echo()
own_reactions()
private_gathering()
judge_verdicts()

bot_id, error = chatbot_store.create_bot(
    {
        'name': 'Hoa',
        'agent_slug': 'hoa',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
        'reply_when': 'auto',
        'groups': [GROUP],
    }
)
check(
    "the bot exists (private chats answered, the group on 'Tự đánh giá')",
    bool(bot_id) and not error,
    error,
)


async def read_once(wait=0.2):
    await zc.doc_mot_lan(dict(CONNECTION))
    started = time.time()
    while zc._VIEC and time.time() - started < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(wait)


def clear_logs():
    sent.clear()
    reactions_put.clear()
    engine_turns.clear()
    judge.prompts.clear()
    zc._TAY.clear()


async def deliver(raw, reply=None, wait=0.2):
    if reply is not None:
        agent_reply['v'] = reply
    incoming.append(raw)
    await read_once(wait)


async def private_chat_agent_decides():
    clear_logs()
    await deliver(
        text_message('shop ơi có hoa cúc không', 'm300'),
        'Dạ có ạ, chị lấy mấy bông?\n[CAM_XUC:heart]',
    )
    check(
        "the Agent's answer is sent without the marker",
        len(sent) == 1
        and 'CAM_XUC' not in sent[0]['text']
        and sent[0]['text'].startswith('Dạ có ạ'),
        sent,
    )
    expected = [
        {
            'threadId': CUSTOMER,
            'threadType': 0,
            'msgId': 'm300',
            'reaction': 'heart',
            'cliMsgId': 'cm300',
        }
    ]
    check(
        "and its reaction lands on the customer's message with the private type",
        reactions_put == expected,
        reactions_put,
    )
    recent = conversations.tin_gan_day(zc.KENH, ACCOUNT, CUSTOMER, 40)
    check(
        "the inbox stores the bot's words without the marker",
        not any('CAM_XUC' in (row['text'] or '') for row in recent),
    )
    check(
        'the bot prompt explains reacting on personal Zalo, and nowhere else',
        '[CAM_XUC:'
        in chatbot_runtime.build_bot_prompt({'name': 'Hoa', '_kenh_luot': 'zalo_personal'})
        and '[CAM_XUC:'
        not in chatbot_runtime.build_bot_prompt({'name': 'Hoa', '_kenh_luot': 'telegram'}),
    )

    clear_logs()
    await deliver(text_message('ok em cảm ơn shop', 'm301'), '[CAM_XUC:like]')
    check(
        'a reaction-only answer sends nothing and puts the reaction',
        not sent
        and reactions_put
        and reactions_put[0]['reaction'] == 'like'
        and reactions_put[0]['msgId'] == 'm301',
        (sent, reactions_put),
    )

    clear_logs()
    await deliver(reaction_event('r10', 'm101'), '[IM_LANG]')
    check(
        "a customer's lone reaction reaches the Agent as one turn (no hard-coded skipping)",
        len(engine_turns) == 1 and '❤️' in engine_turns[0]['text'],
        engine_turns,
    )
    check(
        'the Agent picked silence: nothing sent and nothing reacted',
        not sent and not reactions_put,
        (sent, reactions_put),
    )
    clear_logs()
    await deliver(reaction_event('r11', 'm101', name='wow'), 'Dạ em cảm ơn chị\n[CAM_XUC:heart]')
    check('when the Agent answers a reaction it answers with words', len(sent) == 1, sent)
    check('CANARY: the bot never reacts to a reaction', not reactions_put, reactions_put)

    clear_logs()
    await deliver(reaction_event('r12', 'm101', removed=True))
    check(
        'a withdrawn reaction is recorded and not given to the bot',
        not engine_turns and stored(CUSTOMER, 'r12').get('message_type') == 'reaction',
        engine_turns,
    )


async def group_judge_decides():
    clear_logs()
    judge.verdict = {
        'verdict': 'silent',
        'score': 0.3,
        'reason': 'khách cảm ơn',
        'reaction': 'heart',
    }
    await deliver(group_text('có ai biết shop giao hoa tận nơi không?', 'g1'))
    check(
        'the judge ran on a question addressed to nobody',
        len(judge.prompts) == 1,
        len(judge.prompts),
    )
    check(
        'its prompt offers a reaction on this message',
        judge.prompts and '"reaction"' in judge.prompts[0],
    )
    expected = [
        {'threadId': GROUP, 'threadType': 1, 'msgId': 'g1', 'reaction': 'heart', 'cliMsgId': 'cg1'}
    ]
    check(
        'silent with a heart: nothing said, the heart goes on that message with the group type',
        not sent and reactions_put == expected,
        (sent, reactions_put),
    )

    # A member reacting to the bot's answer right after it is a follow-up for the judge to weigh (and learn from).
    clear_logs()
    judge.verdict = {'verdict': 'reply', 'score': 0.9, 'reason': 'đúng việc'}
    await deliver(
        group_text('shop có giao hoa tận nơi không ạ?', 'g3'),
        'Dạ shop giao tận nơi trong nội thành ạ',
    )
    check('(setup) the bot answered Minh in the group', len(sent) == 1, sent)
    echo = text_message(
        sent[0]['text'] if sent else '', 'g4', thread=GROUP, uid='', group=True, isSelf=True
    )
    await deliver(echo, wait=0.05)
    check(
        "(setup) the echo put an id on the bot's group reply",
        stored(GROUP, 'g4').get('sender_type') == 'ai',
    )

    clear_logs()
    judge.verdict = {'verdict': 'silent', 'score': 0.2, 'reason': 'chỉ thả tim', 'reaction': 'like'}
    await deliver(group_reaction('gr1', 'g4'))
    prompt = judge.prompts[-1] if judge.prompts else ''
    check(
        "Minh's heart on the bot's answer is passed to the judge (no hard-coded rule)",
        len(judge.prompts) == 1,
        len(judge.prompts),
    )
    check(
        'the judge is told it is a reaction on our message',
        'THẢ CẢM XÚC' in prompt and 'bên mình' in prompt,
        prompt[-700:],
    )
    check('the judge is not offered a reaction to a reaction', '"reaction"' not in prompt)
    check(
        'silent: nothing said and no reaction put',
        not sent and not reactions_put,
        (sent, reactions_put),
    )
    import chatbot_reply_policy_store as policy_store

    logged = next(
        (row for row in policy_store.recent_decisions(bot_id) if '❤️' in (row['text'] or '')), None
    )
    check(
        "the decision is logged like any message, so the owner's thumbs can teach it",
        logged is not None
        and logged['verdict'] == 'silent'
        and logged['silence_code'] == 'judge_silent',
        logged,
    )

    clear_logs()
    judge.verdict = {'verdict': 'reply', 'score': 0.9, 'reason': 'tim báo giá'}
    await deliver(group_reaction('gr2', 'g4', name='wow'), 'Dạ chị cần đặt mấy bó ạ?')
    check(
        'when the judge has learned such a reaction needs words, the bot answers',
        len(sent) == 1,
        sent,
    )
    latest = policy_store.recent_decisions(bot_id)[:1]
    check(
        "CANARY: a reaction quoting the bot's words is not read as calling the bot by name",
        not any(row.get('address_level') == 'certain' for row in latest),
        latest,
    )


async def end_to_end():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('the bot started', started, start_error)
    await private_chat_agent_decides()
    await group_judge_decides()
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(end_to_end())

check(
    'no em dash in the new files',
    all(
        chr(0x2014) not in path.read_text(encoding='utf-8')
        for path in (Path(__file__), SERVER / 'bot_reaction.py')
    ),
)

if failures:
    print(f'\nFAIL - test_zalo_reactions: {len(failures)} lỗi: ' + '; '.join(failures))
    sys.exit(1)
print('\nOK - test_zalo_reactions: all pass')
