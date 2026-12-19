"""A bot remembers that it is waiting for an answer.

Run alone:  python tests/run.py open_question
Offline, with a fake engine and a fake judge.

The case: a group bot in "Tự đánh giá" mode asked a customer "Chị cần mấy kg ạ?", and two hours
later the customer replied "7kg e ơi". No question mark, no question word, well past the
three-minute follow-up window, so the judge's gate said `no_signal` and the bot said nothing.

Now, when the last message the bot (or a staff member) sent to one person in a chat asks
something, that opens a question. While it stays open (for hours) the person's next message in
that chat counts as a follow-up. Checked here:
  1. `asks_question`: a cautious detector that looks only at the end of the message and respects
     diacritics;
  2. the store: open, claimed once (the same message again gets the same answer), closed after,
     scoped to one person and one chat, expiring, forgotten with the bot, persisted in sqlite so
     it survives a reset of the in-memory state;
  3. the signal: an open question turns "7kg e ơi" into a follow-up candidate; without one it is
     `no_signal`;
  4. end to end in a Telegram group: the same person's late answer is judged and answered;
     another person, another group, an expired question, a second message after the answer all
     stay silent; a reply without a question closes it; a human takeover stays silent;
  5. a staff member's hand-typed question to one tagged person opens one too (the personal Zalo
     hook), an untargeted question does not.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-openq-')
os.environ.pop('NAOTA_REPLY_POLICY_SHADOW', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_reply_policy as rp  # noqa: E402
import chatbot_reply_policy_store as st  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


# Part 1: asks_question over a table of messages.
QUESTION_CASES = {
    'Chị cần mấy kg ạ?': True,
    'Chị cần mấy kg ạ': True,
    'Anh lấy thêm không ạ': True,
    'anh lay them khong a': True,
    'Chị nhận được hàng chưa': True,
    'Chị ship về đâu ạ 😊': True,
    'Chị đặt bao nhiêu cái ạ': True,
    'Shop gửi chị ảnh mẫu nhé. Chị ưng mẫu nào ạ': True,
    'Giá 120k ạ.\n\nChị lấy mấy chai ạ?': True,
    'chị lấy màu gì chị': True,
    'Dạ không ạ': False,
    'Chưa ạ': False,
    'Không có gì ạ': False,
    'Không sao đâu chị': False,
    'Dạ size nào cũng được ạ': False,
    'Cảm ơn chị nhé 😊': False,
    'Dạ vâng, em ghi nhận ạ.': False,
    'Chị ưng mẫu nào ạ? Em gửi thêm ảnh nhé.': False,
    'Chị cần gì cứ nhắn em nhé': False,
    'Xem tại https://shop.vn/sp?id=3': False,
    'Hàng về rồi chị ơi!': False,
    '': False,
}
mismatches = {
    text: expected
    for text, expected in QUESTION_CASES.items()
    if rp.asks_question(text) != expected
}
check('asks_question: every case as expected', not mismatches, mismatches)

# Part 2: the store.
WINDOW = rp.OPEN_QUESTION_S
now = time.time()


def claim(bot, chat, person, message, at=None):
    return st.claim_open_question(
        bot, chat, person, message, now if at is None else at, WINDOW, now
    )


def open_question(bot, chat, person, asker, asked_at):
    st.set_open_question(bot, chat, person, asker, asked_at)


open_question('b1', 'g1', 'u1', 'bot', now - 7200)
check(
    "store: the addressee's late message claims the question",
    claim('b1', 'g1', 'u1', 'm1') == 'bot',
)
check(
    'store: the same message again gets the same answer (judged twice)',
    claim('b1', 'g1', 'u1', 'm1') == 'bot',
)
check(
    'store: the next message of that person is no longer an answer',
    claim('b1', 'g1', 'u1', 'm2', at=now + 5) == '',
)
open_question('b1', 'g1', 'u1', 'staff', now - 60)
check('store: another person in the chat claims nothing', claim('b1', 'g1', 'u2', 'm3') == '')
check('store: the same person in another chat claims nothing', claim('b1', 'g2', 'u1', 'm4') == '')
check('store: another bot claims nothing', claim('b2', 'g1', 'u1', 'm5') == '')
check(
    'store: a message from before the question is not its answer',
    claim('b1', 'g1', 'u1', 'm6', at=now - 120) == '',
)
check('store: who asked is kept', claim('b1', 'g1', 'u1', 'm7') == 'staff')
open_question('b1', 'g1', 'u3', 'bot', now - WINDOW - 10)
check('store: an expired question claims nothing', claim('b1', 'g1', 'u3', 'm8') == '')
open_question('b1', 'g1', 'u4', 'bot', now - 30)
st.clear_open_question('b1', 'g1', 'u4')
check('store: a cleared question claims nothing', claim('b1', 'g1', 'u4', 'm9') == '')
open_question('b1', 'g1', 'u5', 'bot', now - 30)
rp.reset_runtime_state()
check('store: survives a restart of the RAM state', claim('b1', 'g1', 'u5', 'm10') == 'bot')
open_question('b9', 'g1', 'u1', 'bot', now - 30)
st.delete_bot('b9')
check('store: deleting the bot forgets its questions', claim('b9', 'g1', 'u1', 'm11') == '')
open_question('b8', 'g1', 'u1', 'bot', now - 30)
st.forget('b8', 'g1')
check('store: forgetting a chat forgets its questions', claim('b8', 'g1', 'u1', 'm12') == '')


def run_sql(statement, params=()):
    connection = sqlite3.connect(str(st.db_path()))
    try:
        rows = connection.execute(statement, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


columns = [row[1] for row in run_sql('PRAGMA table_info(open_questions)')]
check(
    'store: ids and times only, never the words',
    'text' not in columns and 'addressee' in columns,
    columns,
)

# Part 3: what the gate sees.
profile = rp.BotProfile(bot_id='b1', name='Lan')


def event(**overrides):
    fields = {
        'channel': 'telegram',
        'bot_id': 'b1',
        'chat_id': 'g1',
        'chat_type': 'group',
        'msg_id': 'x',
        'ts': time.time(),
        'text': '7kg e ơi',
        'sender_id': 'u1',
    }
    fields.update(overrides)
    return rp.Event(**fields)


with_question = rp.compute_signals(event(open_question='bot'), profile, rp.AddressResult())
check(
    'signal: an open question makes the message a follow-up',
    with_question['follow_up']['value'] == 1.0,
    with_question['follow_up'],
)
check(
    "gate: '7kg e ơi' answering an open question is a candidate",
    rp.coarse_gate(event(open_question='bot'), 'none', with_question) == (True, ''),
)
without_question = rp.compute_signals(event(), profile, rp.AddressResult())
plain_gate = rp.coarse_gate(event(), 'none', without_question)
check(
    'gate: the same words without an open question stay no_signal',
    plain_gate == (False, 'no_signal'),
    plain_gate,
)
staff_prompt = rp.build_prompt(
    event(open_question='staff'), profile, 'possible', rp.AddressResult(), with_question, [], []
)
check('judge prompt says who asked', 'question the staff asked them' in staff_prompt)

# Part 4: end to end in a Telegram group.
engine_inputs = []
judge_prompts = []
bot_reply = {'text': 'Dạ chị cần mấy kg ạ?'}


async def fake_engine(text, meta, progress, *, channel='', bot=None, **_options):
    engine_inputs.append(text)
    return {'text': bot_reply['text'], 'files': []}


async def fake_judge(prompt, purpose=''):
    if purpose != 'judge':
        return ''
    judge_prompts.append(prompt)
    return '{"verdict":"reply","score":0.9,"reason":"answers the bot"}'


BRAIN = Path(tempfile.mkdtemp(prefix='brain-openq-'))
chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda _brain: str(BRAIN),
    read_agent=lambda _brain, _slug: ({'name': 'Lan', 'role': 'Bán gạo'}, 'Trả lời ngắn.'),
    session_probe=lambda _key: ('sid', 0),
    session_undo=lambda _key, _keep: None,
)
rp.wire(ask=fake_judge)
bot_id, error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'reply_when': 'auto',
        'groups': ['-1001', '-1002'],
    }
)
check('(setup) bot created', bool(bot_id) and not error, error)
answer = chatbot_runtime._make_answer_fn(bot_id)
message_counter = [0]


def meta(chat='-1001', uid='u1', name='Chị Hoa', mentioned=False):
    message_counter[0] += 1
    return {
        'chat_id': chat,
        'chat_type': 'group',
        'user_id': uid,
        'user_name': name,
        'message_id': f'tg{message_counter[0]}',
        'platform': 'telegram',
        '_kenh': 'telegram',
        'mentioned': mentioned,
    }


def turn(text, message_meta):
    return asyncio.run(answer(text, message_meta)) or {}


def age_questions(seconds):
    run_sql('UPDATE open_questions SET asked_ts=asked_ts-? WHERE bot_id=?', (seconds, bot_id))


def ask_again(uid='u1', chat='-1001'):
    """The customer tags the bot and the bot answers with a question, so one is open for that
    customer. Whatever the judge learned in the previous scenario (an answered "7kg e ơi" becomes
    a positive example) is forgotten first, so each scenario measures the open question alone."""
    st.forget(bot_id)
    bot_reply['text'] = 'Dạ chị cần mấy kg ạ?'
    reply = turn('Lan ơi gạo ST25 còn không em', meta(chat=chat, uid=uid, mentioned=True))
    return reply.get('text') == 'Dạ chị cần mấy kg ạ?'


def silent_and_unjudged(reply, judged_before):
    return len(judge_prompts) == judged_before and not reply.get('text')


check('(setup) the bot asks the customer in the group', ask_again())
age_questions(2 * 3600)
bot_reply['text'] = 'Dạ em lên đơn 7kg cho chị ạ.'
judged = len(judge_prompts)
reply = turn('7kg e ơi', meta())
check(
    'late answer of the same person: judged', len(judge_prompts) == judged + 1, len(judge_prompts)
)
check(
    'late answer of the same person: the bot answers',
    reply.get('text') == 'Dạ em lên đơn 7kg cho chị ạ.',
    reply,
)

judged = len(judge_prompts)
reply = turn('Ok e, tối chị qua lấy', meta())
check(
    "the answer closed it: the person's next message is not a follow-up",
    silent_and_unjudged(reply, judged),
    (len(judge_prompts), reply),
)

check('(setup) the bot asks again', ask_again())
judged = len(judge_prompts)
reply = turn('7kg e ơi', meta(uid='u2', name='Anh Nam'))
check('another person in the group: silent, not judged', silent_and_unjudged(reply, judged), reply)
reply = turn('7kg e ơi', meta(chat='-1002'))
check(
    'the same person in another group: silent, not judged',
    silent_and_unjudged(reply, judged),
    reply,
)

age_questions(rp.OPEN_QUESTION_S + 60)
reply = turn('7kg e ơi', meta())
check('expired question: silent, not judged', silent_and_unjudged(reply, judged), reply)

check('(setup) the bot asks again', ask_again())
bot_reply['text'] = 'Dạ vâng, em ghi nhận ạ.'
turn('Lan ơi chị đổi ý rồi nhé', meta(mentioned=True))
judged = len(judge_prompts)
reply = turn('7kg e ơi', meta())
check('a later bot reply without a question closes it', silent_and_unjudged(reply, judged), reply)

check('(setup) the bot asks again', ask_again())
account_id, channel = chatbot_runtime._tai_khoan_cua(chatbot_store.get_bot(bot_id), meta())
conversation_id = conversations.conversation_id_of(channel, account_id, '-1001')
conversations.dat_che_do(conversation_id, 'human')
judged, engine_calls = len(judge_prompts), len(engine_inputs)
reply = turn('7kg e ơi', meta())
check(
    'taken over by a person: the bot stays silent',
    not reply.get('text') and len(engine_inputs) == engine_calls and len(judge_prompts) == judged,
    reply,
)
conversations.dat_che_do(conversation_id, 'ai')

# Personal Zalo judges a group message twice, first in the transport's `prepare`, then in the
# turn itself. Both must see the open question.
check('(setup) the bot asks again', ask_again())
hooks = chatbot_runtime.PolicyHooks(bot_id)
bot_reply['text'] = 'Dạ em lên đơn 7kg cho chị ạ.'


async def prepare_then_answer(message_meta):
    decision = hooks.prepare('7kg e ơi', message_meta)
    return decision, await answer('7kg e ơi', message_meta)


judged = len(judge_prompts)
decision, reply = asyncio.run(prepare_then_answer(meta()))
check(
    'judged twice (transport, then turn): both see the answer',
    (decision or {}).get('action') == 'answer'
    and len(judge_prompts) == judged + 1
    and (reply or {}).get('text') == 'Dạ em lên đơn 7kg cho chị ạ.',
    (decision, reply),
)

# Part 5: a question typed by a staff member.
staff_message = {
    'external_chat_id': '-1001',
    'chat_type': 'group',
    'message_type': 'text',
    'created_at': time.time(),
    'text': '@Anh Nam anh lấy mấy bao ạ',
    'metadata': {'mentions': [{'uid': 'u2'}]},
}


def staff_variant(**changes):
    return dict(staff_message, **changes)


check('staff: a question tagging one person opens one', hooks.staff_wrote(staff_message) is True)
check(
    "staff: one quoting a person's message opens one",
    hooks.staff_wrote(
        staff_variant(text='Chị lấy loại nào ạ', metadata={'replyTo': {'senderId': 'u3'}})
    )
    is True,
)
check(
    'staff: a question to the whole group opens none',
    hooks.staff_wrote(staff_variant(text='Cả nhà ai cần gạo không ạ', metadata={})) is False,
)
two_tags = {'mentions': [{'uid': 'u2'}, {'uid': 'u4'}]}
check(
    'staff: a question tagging two people opens none',
    hooks.staff_wrote(staff_variant(metadata=two_tags)) is False,
)
age_questions(3600)
bot_reply['text'] = 'Dạ em ghi 3 bao cho anh ạ.'
judged = len(judge_prompts)
reply = turn('3 bao nhé', meta(uid='u2', name='Anh Nam'))
check(
    "staff question: the tagged person's late answer is judged and answered",
    len(judge_prompts) == judged + 1
    and reply.get('text') == 'Dạ em ghi 3 bao cho anh ạ.'
    and 'question the staff' in judge_prompts[-1],
    reply,
)

import types  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

zc._BOTS['zl-9'] = types.SimpleNamespace(policy=hooks)
zc._note_staff_question(
    'zl-9',
    staff_variant(
        text='Chị Hoa lấy mấy kg ạ', created_at=time.time(), metadata={'mentions': ['u1']}
    ),
)
check(
    "personal Zalo: the owner's hand-typed question reaches the bot on duty",
    st.claim_open_question(bot_id, '-1001', 'u1', 'zk1', time.time() + 1, rp.OPEN_QUESTION_S)
    == 'staff',
)
# With no bot on duty for the account nothing happens and nothing raises.
zc._note_staff_question('zl-unknown', staff_message)
zc._BOTS.pop('zl-9', None)

chatbot_store.update_bot(bot_id, {'reply_when': 'mention'})
check(
    'mention mode: nothing is tracked',
    hooks.staff_wrote(staff_variant(created_at=time.time())) is False,
)

with open(__file__, encoding='utf-8') as this_file:
    check('no em dash in this file', chr(0x2014) not in this_file.read())

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
