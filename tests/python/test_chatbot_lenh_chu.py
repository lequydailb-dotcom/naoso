"""In "Naota soạn" (an inbox draft written with an instruction), the owner's order beats both the
documents and the earlier chat.

    python tests/run.py chatbot_lenh_chu      (no network, fake engine)

What happened in the field: earlier in a Zalo chat the bot had written "em đã chuyển anh Nam kiểm
tra lịch học". The owner then typed "lịch đã xác nhận 20h ngày 21 và ngày 22" and pressed Naota
soạn, and the draft still said the schedule was unconfirmed and anh Nam was checking. The order
travelled only as a mild note placed BEFORE the customer's words, while the system prompt said
"no document matched, say you have no information". Pinned here:
  1. With an order, the system prompt ends with the owner's order block, which states it as a
     confirmed fact ranking above documents and chat history and rules out hedging.
  2. With an order, the "document-only bot found nothing, say you do not know" block is left out.
  3. In the turn text, the note comes AFTER the customer's words (the last thing the model reads).
  4. Without an order, prompt and turn text are exactly as before (no block, no note).
  5. The order never spills into the bot's next live turn.
  6. No fixed list of forbidden phrases (owner, same day: "không linh hoạt"); one principle only,
     the order wins.
  7. Learning (owner, same day): a sent reply the owner ordered or rewrote is added to the Agent's
     knowledge file, newest first, one entry per order, attached to the Agent's Documents so the
     bot reads it; an untouched A.I. draft teaches nothing; a later customer question finds the
     entry through the bot's document search.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-lenhchu-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402

failed = []


def check(name, cond, more=''):
    shown = ('  [' + str(more)[:400] + ']') if more != '' and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failed.append(name)


CUSTOMER_ID = '1000000001'  # made-up platform ids, never real people
ZALO_ACCOUNT = 'acc-test-1'
BRAIN = Path(tempfile.mkdtemp(prefix='brain-lenhchu-'))
seen_prompts = []
seen_turns = []


async def fake_engine(text, meta=None, progress=None, channel='telegram', bot=None, **_kw):
    seen_prompts.append(chatbot_runtime.build_bot_prompt(bot))
    seen_turns.append(text)
    return {'text': 'Dạ lịch học đợt tới là 20h ngày 21 và ngày 22 ạ.', 'files': []}


chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda _b: str(BRAIN),
    read_agent=lambda _brain, _slug: (
        {'name': 'Trợ lý thử', 'role': 'Trực kênh'},
        'Luật riêng của Agent.',
    ),
)
bot_id, problem = chatbot_store.create_bot(
    {
        'name': 'Bot thử',
        'agent_slug': 'tro-ly',
        'brain': 'b',
        'token': '1:x',
        'channel': 'zalo',
        'muc_quyen': 'suggest',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('(setup) bot created', bool(bot_id) and not problem, problem)
saved, problem = chatbot_store.update_bot(bot_id, {'nguon_tra_loi': 'tai_lieu'})
check(
    '(setup) bot answers from documents only',
    saved and (chatbot_store.get_bot(bot_id) or {}).get('nguon_tra_loi') == 'tai_lieu',
    problem,
)

CONVERSATION = {
    'id': 'c1',
    'bot_id': bot_id,
    'channel': 'zalo_personal',
    'channel_account_id': 'zalo_personal:' + ZALO_ACCOUNT,
    'external_chat_id': CUSTOMER_ID,
    'chat_type': 'private',
    'title': '',
}
LAST_QUESTION = 'Oke nhắn mình lịch học đợt tới nhé'


def from_customer(text, message_id, at):
    return {
        'sender_type': 'customer',
        'text': text,
        'sender_id': CUSTOMER_ID,
        'sender_name': 'Khách',
        'external_message_id': message_id,
        'created_at': at,
    }


HISTORY = [
    from_customer('Cho mình xin lịch học qua zoom', 'x1', 1),
    {
        'sender_type': 'ai',
        'text': 'Dạ em đã chuyển anh Nam kiểm tra lịch học đợt tới giúp bác.',
        'created_at': 2,
    },
    from_customer(LAST_QUESTION, 'x3', 3),
]
ORDER = 'lịch đã xác nhận 20h ngày 21 và ngày 22'
ORDER_HEADING = '## LỆNH CỦA CHỦ CHO CÂU TRẢ LỜI NÀY'


def draft(messages=HISTORY, **kwargs):
    return asyncio.run(chatbot_runtime.manual_answer(CONVERSATION, messages, draft=True, **kwargs))


# --- 1 to 3: a draft with an order
result = draft(instruction=ORDER)
check('draft with an order answers', result.get('ok') and not result.get('silent'), result)
prompt, turn = seen_prompts[-1], seen_turns[-1]
check(
    "system prompt carries the owner's order block, with the order",
    ORDER_HEADING in prompt and ORDER in prompt,
    prompt[-800:],
)
check(
    'the order block is the LAST part of the system prompt',
    prompt.rstrip().endswith(chatbot_runtime._LENH_CHU.format(lenh=ORDER).rstrip()),
    prompt[-400:],
)
order_block = ' '.join(
    (prompt[prompt.index(ORDER_HEADING) :] if ORDER_HEADING in prompt else '').split()
)
check(
    "the block puts the owner's newest word above documents and chat history",
    all(
        phrase in order_block
        for phrase in ('lời mới nhất của chủ', 'tài liệu', 'trước đó trong cuộc chat', 'theo lệnh')
    ),
    order_block,
)
# Owner, 2026-11-19: no fixed forbidden-phrase list, so an order such as "báo khách là đang kiểm
# tra" keeps working.
order_texts = (chatbot_runtime._LENH_CHU + chatbot_runtime._INSTRUCTION_NOTE).lower()
check(
    'no fixed list of banned phrases in the order texts',
    not any(
        phrase in order_texts
        for phrase in (
            'chưa xác nhận',
            'đang kiểm tra',
            'đang chờ kiểm tra',
            'nhờ người khác',
            'không nói',
        )
    ),
    order_block,
)
check(
    "document-only bot: 'nothing found, say you do not know' is dropped when the owner gave the answer",
    chatbot_runtime._KHONG_TAI_LIEU_CHAT.strip() not in prompt,
    prompt,
)
owner_note = chatbot_runtime._INSTRUCTION_NOTE.format(lenh=ORDER)
check(
    "the turn: customer's words first, the owner's note after them",
    LAST_QUESTION in turn
    and owner_note in turn
    and turn.index(LAST_QUESTION) < turn.index(owner_note)
    and turn.rstrip().endswith(owner_note),
    turn,
)
# --- an order while no customer message is waiting: the turn is only the note
draft([HISTORY[1]], instruction=ORDER)
check(
    'order alone (no customer message): the turn is the note alone',
    seen_turns[-1] == owner_note and ORDER_HEADING in seen_prompts[-1],
    seen_turns[-1],
)
draft(instruction='báo "20h" ngày 21')
quoted = '"báo \'20h\' ngày 21"'
check(
    "a quote in the order cannot break the note's quotes",
    quoted in seen_turns[-1] and quoted in seen_prompts[-1],
    seen_turns[-1],
)

# --- 4: no order, nothing changes
draft()
check(
    'no order: no order block, no note',
    ORDER_HEADING not in seen_prompts[-1] and 'Lệnh của chủ' not in seen_turns[-1],
    seen_turns[-1],
)
check(
    'no order: the document-only rule still applies',
    chatbot_runtime._KHONG_TAI_LIEU_CHAT.strip() in seen_prompts[-1],
    seen_prompts[-1][-400:],
)

# --- 5: nothing spills into the next live turn
live_answer = chatbot_runtime._make_answer_fn(bot_id)
draft(instruction=ORDER)
prompts_so_far = len(seen_prompts)
live_meta = {
    'chat_type': 'private',
    'chat_id': CUSTOMER_ID,
    'user_id': CUSTOMER_ID,
    'user_name': 'Khách',
    'platform': 'zalo_personal',
    '_kenh': 'zalo_personal',
    'account_id': ZALO_ACCOUNT,
    'message_id': 'm9',
    'mentioned': True,
}
asyncio.run(live_answer('cho em hỏi', live_meta))
live_ran = len(seen_prompts) > prompts_so_far
check(
    'the next live turn has no order block',
    live_ran and ORDER_HEADING not in seen_prompts[-1],
    seen_prompts[-1][-300:] if live_ran else 'no turn',
)
check(
    'the stored bot never keeps the order', '_lenh_chu' not in (chatbot_store.get_bot(bot_id) or {})
)

# --- 7: learning from what the owner confirmed
import chatbot_grounding  # noqa: E402

attached_docs = []
chatbot_runtime._deps['agent_add_doc'] = lambda brain, slug, rel, name='': attached_docs.append(
    (brain, slug, rel, name)
)
check("should_learn: the owner's order", chatbot_runtime.should_learn('x', 'lịch 21', 'x'))
check(
    'should_learn: the owner rewrote the draft',
    chatbot_runtime.should_learn('Dạ 20h ạ', '', 'Dạ 19h ạ'),
)
check(
    'should_learn: an untouched A.I. draft (spaces aside) teaches nothing',
    not chatbot_runtime.should_learn('Dạ  20h ạ\n', '', 'Dạ 20h ạ'),
)


def learn(sent, order, original, conversation=CONVERSATION):
    return chatbot_runtime.learn_from_owner(conversation, HISTORY, sent, order, original)


FIRST_SENT = 'Dạ bác, lịch học đợt tới là 20h ngày 21 và ngày 22 ạ.'
result = learn(FIRST_SENT, ORDER, 'Dạ em chưa có lịch ạ')
knowledge_rel = f'{chatbot_runtime.LEARN_DIR}/tro-ly.md'
knowledge_file = BRAIN / knowledge_rel


def knowledge():
    return knowledge_file.read_text(encoding='utf-8')


written = knowledge() if knowledge_file.is_file() else ''
check(
    "learned: the knowledge file is written in the Agent's brain",
    result.get('learned') and result.get('path') == knowledge_rel and knowledge_file.is_file(),
    result,
)
check(
    "learned: the entry holds the question, the owner's order and the sent reply",
    f'- Khách hỏi: {LAST_QUESTION}' in written
    and f'- Chủ xác nhận: {ORDER}' in written
    and f'- Câu đã gửi khách: {FIRST_SENT}' in written,
    written,
)
check(
    "learned: the file is attached to the Agent's Documents",
    attached_docs and attached_docs[-1][1:3] == ('tro-ly', knowledge_rel),
    attached_docs,
)
learn('Dạ lịch học là 20h ngày 21 và 22 bác nhé.', ORDER, '')
written = knowledge()
check(
    'the same order again keeps one entry, the newest',
    written.count(f'- Chủ xác nhận: {ORDER}') == 1
    and '20h ngày 21 và 22 bác nhé' in written
    and FIRST_SENT not in written,
    written,
)
learn('Dạ học phí K8 là 2 triệu ạ.', 'học phí K8 2 triệu', '')
written = knowledge()
check('newest entry on top', written.index('học phí K8 2 triệu') < written.index(ORDER), written)
result = learn('Dạ\n## không phải tiêu đề\n- x', '', 'Dạ ạ')
check(
    'a multi-line rewrite is learned and stays inside its entry',
    result.get('learned')
    and '\n## không phải' not in knowledge()
    and 'Dạ ## không phải tiêu đề - x' in knowledge(),
    result,
)
result = learn('Dạ vâng ạ', '', 'Dạ vâng ạ')
check(
    'an untouched draft is not learned',
    not result.get('learned') and result.get('reason') == 'nothing_new',
    result,
)
found = chatbot_grounding.thu_thap(
    str(BRAIN), 'lịch học đợt tới khi nào', 4, None, '', (knowledge_rel,)
)
check(
    "a later customer question finds the confirmed answer in the bot's documents",
    found.get('co') and ORDER in (found.get('khoi') or ''),
    found,
)
saved_cap = chatbot_runtime.LEARN_MAX_ENTRIES
chatbot_runtime.LEARN_MAX_ENTRIES = 3
for n in range(5):
    learn(f'Dạ mục {n} ạ', f'lệnh số {n}', '')
chatbot_runtime.LEARN_MAX_ENTRIES = saved_cap
check(
    'the file keeps only the newest entries',
    knowledge().count('\n## ') <= 3
    and 'lệnh số 4' in knowledge()
    and 'lệnh số 0' not in knowledge(),
)
result = learn('x', 'y', '', conversation={'bot_id': 'khong-co'})
check(
    'unknown bot: nothing learned, no error',
    not result.get('learned') and result.get('reason') == 'no_agent',
    result,
)

with open(__file__, encoding='utf-8') as handle:
    this_file = handle.read()
check(
    'no em or en dash in the order texts or this test',
    not any(
        dash in text
        for dash in (chr(0x2014), chr(0x2013))
        for text in (chatbot_runtime._LENH_CHU, chatbot_runtime._INSTRUCTION_NOTE, this_file)
    ),
)

if failed:
    print(f'\nĐỎ: {len(failed)}: ' + ' | '.join(failed))
    sys.exit(1)
print('\nOK - test_chatbot_lenh_chu: tất cả pass')
