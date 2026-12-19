"""A bot remembers the whole private chat, and nothing reaches a chat twice.

    python tests/run.py bot_inbox_history_send_once      (NO network: engines, tools, channels faked)

The bot answered as if it knew nothing.
  - Staff and Page/OA messages are stored as `human`, and the history builder dropped every
    LEADING non-customer message, so a chat the staff (or the Page itself) had opened read empty.
  - The history was read from the inbox once, on the first turn after a restart, and then lived
    in RAM: whatever the staff, the owner or the Page wrote afterwards never reached the bot.
The inbox is now the source of truth on every turn (`chatbot_runtime.sync_private_history`), and
a bot at full access, which runs on the owner's engine thread, gets whatever that thread missed in
front of its question.

A model sends a photo or its answer to the chat with a tool, then the end of the turn sends the
same photo or text again. An earlier idea matched tool NAMES; `delivery_ledger` records what any
tool call or send path delivered to a chat, by what its arguments name, and the end of the turn
(owner turns in `main._tg_answer`, bot turns in `chatbot_runtime`) leaves out what already arrived.
"""

import _paths  # noqa: F401  (adds server/ to sys.path)
import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bot-send-once-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import delivery_ledger  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


NOW = time.time()
BOT = {
    'id': 'bot_s',
    'name': 'Shop bot',
    'brain': 'brain-bot',
    'channel': 'zalo',
    'agent': {'brain': 'brain', 'slug': 'sales'},
}
stored_count = [0]


def store(chat, sender, text, mid='', chat_type='private', metadata=None):
    """Writes one inbox row; each row gets a later time than the one before."""
    stored_count[0] += 1
    return conversations.ghi_su_kien(
        {
            'channel': 'zalo',
            'account_id': 'bot_s',
            'account_name': 'Shop bot',
            'bot_id': 'bot_s',
            'external_chat_id': chat,
            'chat_type': chat_type,
            'chat_title': '',
            'sender_type': sender,
            'sender_id': 'u1' if sender == 'customer' else '',
            'sender_name': 'An',
            'text': text,
            'external_message_id': mid or f'{chat}-{stored_count[0]}',
            'created_at': NOW - 5000 + stored_count[0],
            'metadata': metadata or {},
        }
    )


def turn_meta(chat, mid='', chat_type='private'):
    return {
        'chat_id': chat,
        'chat_type': chat_type,
        'message_id': mid,
        'user_id': 'u1',
        'user_name': 'An',
    }


BRAIN = Path(tempfile.mkdtemp(prefix='brain-send-once-'))
chatbot_runtime.wire(
    answer=None,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda brain, slug: ({'name': 'Sales', 'role': 'Sells clothes.'}, 'Be brief.'),
)
import main  # noqa: E402

model_requests = []
DEFAULT_REPLY = 'Dạ mai giao ạ.'
next_reply = {'text': DEFAULT_REPLY}


def fake_stream(prov, key, model, messages, reasoning='off'):
    model_requests.append([dict(message) for message in messages])

    async def stream():
        if next_reply['text']:
            yield {'type': 'text', 'content': next_reply['text']}
        yield {'type': 'usage', 'input': 10, 'output': 5}

    return stream()


main._api_stream = fake_stream


def bot_turn(session, chat, text, mid):
    """One bot turn the way chatbot_runtime runs it: the customer's message is already in the
    inbox, and the reply is stored after the turn."""
    bot = {**BOT, '_tai_lieu': {'co': False, 'khoi': '', 'nguon': []}}
    reply = asyncio.run(
        main._tg_answer_engine(
            text,
            turn_meta(chat, mid),
            None,
            chat_id=chat,
            sess=session,
            brain='brain-bot',
            mcfg={},
            prov='openrouter',
            kind='api',
            api_key='k',
            api_model='m',
            bot=bot,
        )
    )
    if isinstance(reply, dict) and reply.get('text'):
        store(chat, 'ai', reply['text'])
    return reply


def new_session():
    return {'last': None, 'sent': set()}


def last_request_texts():
    return [message['content'] for message in model_requests[-1] if message['role'] != 'system']


def last_roles():
    return [message['role'] for message in model_requests[-1]]


def joined_texts():
    return '\n'.join(last_request_texts())


def appears_in_order(text, *pieces) -> bool:
    positions = [text.find(piece) for piece in pieces]
    return all(position >= 0 for position in positions) and positions == sorted(positions)


def roles_alternate(request) -> bool:
    roles = [message['role'] for message in request if message['role'] != 'system']
    return (
        bool(roles)
        and roles[0] == 'user'
        and roles[-1] == 'user'
        and all(left != right for left, right in zip(roles, roles[1:]))
    )


# ---- A1. a chat the staff (or the Page) opened is not empty for the bot ----
store('s1', 'human', 'Chào chị, em là Lan bên shop, chị cần tư vấn mẫu nào ạ?')
store('s1', 'human', 'Báo giá áo khoác lông vũ: 350.000đ')
store('s1', 'customer', 'Giá đó còn áp dụng không em?', mid='s1-a')
reply = bot_turn(new_session(), 's1', 'Giá đó còn áp dụng không em?', 's1-a')
check('A1 the turn answers', isinstance(reply, dict) and reply.get('text'), reply)
check(
    "A1 what the staff wrote before the customer's first message reaches the model",
    '350.000đ' in joined_texts() and 'em là Lan' in joined_texts(),
    last_request_texts(),
)
check(
    'A1 the history still opens with a customer (user) message and never repeats a role',
    roles_alternate(model_requests[-1]),
    last_roles(),
)
check(
    'A1 the question is the last thing the model reads',
    last_request_texts()[-1].endswith('Giá đó còn áp dụng không em?'),
    last_request_texts()[-1:],
)
history = chatbot_runtime.private_history(BOT, turn_meta('s1', 's1-a'), 30)
check(
    "A1 private_history keeps the staff's opening messages as a user note",
    len(history) == 1 and history[0]['role'] == 'user' and '350.000đ' in history[0]['content'],
    history,
)

# ---- A2. a staff message written AFTER the first turn reaches the bot on the next one ----
store('s2', 'customer', 'Shop còn áo size L không?', mid='s2-a')
session_two = new_session()
bot_turn(session_two, 's2', 'Shop còn áo size L không?', 's2-a')
# Typed in the OA app, the Page inbox or Naota's inbox.
store('s2', 'human', 'Em gửi chị mã giảm 10% nhé: GIAM10')
store('s2', 'customer', 'Mã đó dùng thế nào?', mid='s2-b')
bot_turn(session_two, 's2', 'Mã đó dùng thế nào?', 's2-b')
check(
    'A2 the staff message written after the first turn reaches the bot',
    joined_texts().count('GIAM10') == 1,
    last_request_texts(),
)
check(
    "A2 the bot's own reply is not repeated from the inbox",
    joined_texts().count(DEFAULT_REPLY) == 1,
    last_request_texts(),
)
check('A2 the roles still alternate', roles_alternate(model_requests[-1]), last_roles())
check(
    "A2 the staff message sits after the bot's reply and before the question",
    appears_in_order(joined_texts(), DEFAULT_REPLY, 'GIAM10', 'Mã đó dùng thế nào?'),
    last_request_texts(),
)

# A chat taken over and then handed back: what the customer and the staff said meanwhile, in order.
store('s2', 'customer', 'Còn màu đỏ không?')
store('s2', 'human', 'Dạ còn màu đỏ ạ')
store('s2', 'customer', 'Lấy 1 cái màu đỏ', mid='s2-c')
bot_turn(session_two, 's2', 'Lấy 1 cái màu đỏ', 's2-c')
check(
    'A2 messages written while the chat was taken over reach the bot, in order',
    appears_in_order(joined_texts(), 'Còn màu đỏ không?', 'Dạ còn màu đỏ ạ', 'Lấy 1 cái màu đỏ'),
    last_request_texts(),
)

# A draft the owner rewrote before sending is stored as the bot's message although RAM never held
# it: it reaches the bot.
store('s2', 'ai', 'Chủ shop sửa: giao trong 2 giờ, miễn phí ship')
store('s2', 'customer', 'Ok shop', mid='s2-d')
bot_turn(session_two, 's2', 'Ok shop', 's2-d')
check(
    'A2 a stored bot message the RAM history never held (a rewritten draft) reaches the bot',
    'miễn phí ship' in joined_texts(),
    last_request_texts(),
)
check(
    'A2 nothing was added twice over four turns',
    joined_texts().count('GIAM10') == 1 and joined_texts().count('Dạ còn màu đỏ ạ') == 1,
    last_request_texts(),
)

# What the bot sent itself with a tool during its turn comes back as a `human` row marked
# `via: tool` (an `inbox_reply`, a Zalo send echo): the bot already holds those words and does not
# get them twice.
TRACKING_REPLY = 'Dạ em gửi chị mã vận đơn VD123 ạ'
next_reply['text'] = TRACKING_REPLY
store('s2', 'customer', 'Mã vận đơn đâu em?', mid='s2-d2')
bot_turn(session_two, 's2', 'Mã vận đơn đâu em?', 's2-d2')
next_reply['text'] = DEFAULT_REPLY
store('s2', 'human', TRACKING_REPLY, metadata={'tu_naota': True, 'via': 'tool'})
store('s2', 'customer', 'Cảm ơn shop', mid='s2-e')
bot_turn(session_two, 's2', 'Cảm ơn shop', 's2-e')
check(
    'A2 what the bot sent itself with a tool is not added a second time',
    joined_texts().count('VD123') == 1,
    last_request_texts(),
)

# ---- A3. a burst joined into one turn (personal Zalo) is not sent twice ----
store('s3', 'customer', 'Thầy ơi')
store('s3', 'customer', 'cho em hỏi')
store('s3', 'customer', 'lớp 9 còn chỗ không ạ', mid='s3-c')
bot_turn(new_session(), 's3', 'Thầy ơi\ncho em hỏi\nlớp 9 còn chỗ không ạ', 's3-c')
check(
    'A3 each message of the burst reaches the model once',
    joined_texts().count('Thầy ơi') == 1,
    last_request_texts(),
)

# ---- A4. a failed turn: its question is not lost, two customer messages never sit in a row ----
store('s4', 'customer', 'Hỏi A', mid='s4-a')
session_four = new_session()
bot_turn(session_four, 's4', 'Hỏi A', 's4-a')
store('s4', 'customer', 'Hỏi B', mid='s4-b')
next_reply['text'] = ''
failed_turn = bot_turn(session_four, 's4', 'Hỏi B', 's4-b')
next_reply['text'] = DEFAULT_REPLY
check('A4 (setup) the turn failed', isinstance(failed_turn, str), failed_turn)
check(
    'A4 a failed turn hands the history back to the inbox',
    session_four.get('bot') is None,
    session_four.get('bot'),
)
store('s4', 'customer', 'Hỏi C', mid='s4-c')
bot_turn(session_four, 's4', 'Hỏi C', 's4-c')
check(
    'A4 the question of the failed turn reaches the next turn',
    any('Hỏi B' in text for text in last_request_texts()),
    last_request_texts(),
)
check(
    'A4 the unanswered and the new question go as one user message',
    roles_alternate(model_requests[-1]) and last_request_texts()[-1].endswith('Hỏi C'),
    last_roles(),
)

# ---- A5. groups keep their RAM history (the group context brings the inbox each turn) ----
group_session = {'bot': [{'role': 'user', 'content': 'x'}, {'role': 'assistant', 'content': 'y'}]}
question = chatbot_runtime.sync_private_history(
    group_session, BOT, turn_meta('g1', 'm', 'group'), 'hỏi nhóm', 30
)
check(
    "A5 a group's RAM history and question are left alone",
    question == 'hỏi nhóm'
    and len(group_session['bot']) == 2
    and chatbot_runtime.HISTORY_MARK not in group_session,
    group_session,
)

# ---- A6. a bot at full access: what its engine thread missed rides in front of the question ----
full_session = {}


def catch_up(mid, text, session=None, chat='f1', chat_type='private', **options):
    return chatbot_runtime.full_turn_catch_up(
        full_session if session is None else session,
        BOT,
        turn_meta(chat, mid, chat_type),
        text,
        30,
        **options,
    )


store('f1', 'customer', 'Có áo len không?')
store('f1', 'ai', 'Dạ có ạ, giá 200k.')
store('f1', 'human', 'Em gửi thêm: hôm nay giảm 20% (mã LEN20)')
store('f1', 'customer', 'Mua 2 cái', mid='f1-a')
question = catch_up('f1-a', 'Mua 2 cái')
check(
    "A6 the first full turn hears the staff message after the bot's last reply",
    'LEN20' in question,
    question,
)
check(
    'A6 ...but not what its thread already holds',
    'Có áo len không?' not in question and '200k' not in question,
    question,
)
check('A6 the question stays last', question.endswith('Mua 2 cái'), question)
store('f1', 'ai', 'Dạ em lên đơn 2 áo ạ.')
store('f1', 'human', 'Ship trong 2 giờ')
store('f1', 'customer', 'Ok', mid='f1-b')
question = catch_up('f1-b', 'Ok')
check(
    'A6 the next full turn hears only what is new',
    'Ship trong 2 giờ' in question and 'LEN20' not in question,
    question,
)
store('f1', 'ai', 'Dạ vâng ạ.')
question = catch_up('f1-x', 'Hỏi tiếp')
check('A6 nothing new: the question as it is', question == 'Hỏi tiếp', question)
# A full turn that sent nothing (it failed) keeps the staff message it was shown.
store('f1', 'ai', 'Dạ.')
store('f1', 'human', 'Pin chưa về trạm, nhờ khách liên hệ nhà hàng')
store('f1', 'customer', 'Sao rồi em?', mid='f1-c')
question = catch_up('f1-c', 'Sao rồi em?')
check('#2073 the turn hears the staff message', 'Pin chưa về trạm' in question, question)
store('f1', 'customer', 'Em ơi?', mid='f1-d')  # that turn failed: no reply reached the inbox
question = catch_up('f1-d', 'Em ơi?')
check(
    '#2073 after a failed turn the staff message is shown again',
    'Pin chưa về trạm' in question and 'Sao rồi em?' in question,
    question,
)
store('f1', 'ai', 'Dạ pin chưa về trạm ạ.')
store('f1', 'customer', 'Cảm ơn', mid='f1-e')
question = catch_up('f1-e', 'Cảm ơn')
check('#2073 once a reply went out, nothing is repeated', question == 'Cảm ơn', question)
# The label sits right before the question, after the note, in a group and with nothing new too.
store('f1', 'ai', 'Dạ không có gì ạ.')
store('f1', 'human', 'Khách quen, tặng thêm quà')
store('f1', 'customer', 'Xin chào', mid='f1-f')
LABEL = chatbot_runtime.customer_label()
question = catch_up('f1-f', 'Xin chào', label=LABEL)
check(
    'the customer label goes between the note and the question',
    question.endswith(LABEL + '\nXin chào')
    and question.index('tặng thêm quà') < question.index(LABEL),
    question,
)
store('f1', 'ai', 'Dạ em chào anh ạ.')
store('f1', 'customer', 'C ui', mid='f1-g')
question = catch_up('f1-g', 'C ui', label=LABEL)
check('nothing new: the labelled question', question == LABEL + '\nC ui', question)
question = catch_up('m2', '[An] Xin chào', session={}, chat='g1', chat_type='group', label=LABEL)
check('a group question is labelled too', question == LABEL + '\n[An] Xin chào', question)
check(
    'the labelled question still counts as the stored one in the engine bootstrap',
    main._is_turn_question('Xin chào', LABEL + '\nXin chào'),
)
check(
    "A6 the stored question still counts as this turn's question in the engine bootstrap",
    main._is_turn_question('Mua 2 cái', '[Said in this private chat ...]\nMua 2 cái')
    and not main._is_turn_question('', 'x'),
)

# ---- B1. delivery_ledger: by what the arguments name, never by the tool's name ----
RED_COAT = BRAIN / 'attachments' / 'ao-do.png'
RED_COAT.parent.mkdir(parents=True, exist_ok=True)
RED_COAT.write_bytes(b'\x89PNG\r\n\x1a\n' + b'red coat' * 64)
RED_COAT_COPY = BRAIN / 'tmp-copy.png'
shutil.copy(RED_COAT, RED_COAT_COPY)
BLUE_COAT = BRAIN / 'attachments' / 'ao-xanh.png'
BLUE_COAT.write_bytes(b'\x89PNG\r\n\x1a\n' + b'blue coat' * 64)
RED, BLUE = str(RED_COAT), str(BLUE_COAT)


def leftover_files(chat, since, files, text=''):
    return delivery_ledger.trim_reply(chat, since, text, files)[1]


def text_already_sent(chat, since, text):
    return delivery_ledger.trim_reply(chat, since, text, [])[0]


turn_start = time.time()
delivery_ledger.note_call(
    {'threadId': 'T1', 'threadType': 0, 'paths': [RED], 'caption': 'Áo đỏ'},
    '{"success": true, "messageId": "1"}',
)
remaining = leftover_files('T1', turn_start, [RED, BLUE])
check(
    'B1 a file a tool sent to the chat is left out, another one stays',
    remaining == [BLUE],
    remaining,
)
remaining = leftover_files('T1', turn_start, [{'path': str(RED_COAT_COPY), 'caption': 'x'}])
check(
    'B1 the same bytes under another name are left out too (dicts keep their shape)',
    remaining == [],
    remaining,
)
remaining = leftover_files('T2', turn_start, [RED])
check('B1 another chat still gets the file', remaining == [RED], remaining)
remaining = leftover_files('T1', time.time() + 1, [RED])
check('B1 what was sent before the turn started does not count', remaining == [RED], remaining)
delivery_ledger.note_call({'threadId': 'T3', 'paths': [RED]}, 'ERROR: Zalo refused the image')
check('B1 a send that failed is not a delivery', leftover_files('T3', turn_start, [RED]) == [RED])
delivery_ledger.note_call(
    {'threadId': 'T4', 'success': False, 'paths': [RED]}, '{"success": false}'
)
check('B1 success: false is not a delivery', leftover_files('T4', turn_start, [RED]) == [RED])

delivery_ledger.note_call({'to': 'T1', 'message': '**Dạ** áo đỏ còn size L ạ'}, 'sent')
check(
    'B1 the same text, Markdown and spaces aside, counts as sent',
    text_already_sent('T1', turn_start, 'Dạ  áo đỏ còn size L ạ'),
)
check(
    'B1 a different text is sent',
    not text_already_sent('T1', turn_start, 'Dạ áo đỏ hết size L rồi ạ'),
)
check(
    "B1 the chat id with Naota's prefix matches the raw id a tool names",
    text_already_sent('zalo:T1', turn_start, 'dạ áo đỏ còn size l ạ'),
)

# ---- B2. every send path records: plugin tools and hub tools of any name, the channel registry ----
import plugins_host  # noqa: E402

handled_calls = []


async def post_handler(args, ctx):
    handled_calls.append(dict(args))
    return {'ok': True}


turn_start = time.time()
writer_tool = plugins_host._make_call(
    {'name': 'acme_chat_post', 'handler': post_handler, 'min_mode': 'full'}, None, 'full'
)
asyncio.run(writer_tool({'conversation': 'P1', 'attachment': RED, 'body': 'Mẫu áo đỏ đây ạ'}))
said, remaining = delivery_ledger.trim_reply('P1', turn_start, 'Mẫu áo đỏ đây ạ', [RED])
check(
    'B2 a plugin tool nobody named delivers: its file and text are not sent again',
    said and remaining == [],
    (said, remaining),
)
reader_tool = plugins_host._make_call(
    {'name': 'acme_chat_peek', 'handler': post_handler, 'min_mode': 'readonly'}, None, 'full'
)
asyncio.run(reader_tool({'conversation': 'P2', 'attachment': RED}))
check(
    'B2 a read-only plugin tool delivers nothing',
    leftover_files('P2', turn_start, [RED]) == [RED],
)

import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402

tool_class = {'value': 'write'}


async def answer_ok(route, fn, args):
    return '{"ok": true}'


mcp_client.call_route = answer_ok
mcp_catalog.get = lambda cid: {}
mcp_catalog.classify = lambda c, t, a: tool_class['value']
mcp_catalog.allowed = lambda *a, **k: (True, '')
mcp_hub._audit_append = lambda rec: None
hub_tool = mcp_hub._guard(
    {'conn': {'id': 'c1', 'connector_id': 'x', 'label': 'Shop'}, 'tool': 'push_media', 'spec': {}},
    'shop__push_media',
    'full',
)
asyncio.run(hub_tool({'recipient': 'H1', 'file': RED}))
check('B2 a hub tool that acts outside delivers', leftover_files('H1', turn_start, [RED]) == [])
tool_class['value'] = 'read'
asyncio.run(hub_tool({'recipient': 'H2', 'file': RED}))
check('B2 a hub read delivers nothing', leftover_files('H2', turn_start, [RED]) == [RED])

import channels  # noqa: E402


class AlwaysSends:
    @staticmethod
    async def gui(tk, chat_id, text, chat_type='private', **extra):
        return True, ''

    @staticmethod
    async def send_file(tk, chat_id, path, caption='', chat_type='private'):
        return True, ''


fake_spec = channels.KenhSpec(
    id='fakech', nhan='Fake', kind='webhook', nang_luc={'tra_loi_tu_naota': True, 'gui_file': True}
)
real_spec, real_module = channels.spec, channels.module
channels.spec = lambda kind: fake_spec if kind == 'fakech' else real_spec(kind)
channels.module = lambda kind: AlwaysSends if kind == 'fakech' else real_module(kind)
PRICE_LIST_REPLY = 'Dạ shop gửi chị bảng giá ạ'
asyncio.run(channels.gui('fakech', {}, 'C1', PRICE_LIST_REPLY))
asyncio.run(channels.send_file('fakech', {}, 'C1', RED))
said, remaining = delivery_ledger.trim_reply('C1', turn_start, PRICE_LIST_REPLY, [RED])
check(
    'B2 what the inbox (or inbox_reply through it) sent is not sent again',
    said and remaining == [],
    (said, remaining),
)
channels.spec, channels.module = real_spec, real_module

# ---- B3. a bot turn: a photo and an answer a tool already sent are not sent again ----
engine_plan = {'thread': 'u9', 'send_image': True, 'send_text': False}
BOT_ANSWER = 'Dạ mẫu áo đỏ còn size L ạ'


async def bot_engine(text, meta, progress, *, channel='', bot=None, **kw):
    # The model used a send tool during its turn (whatever its name), then wrote a reply with the
    # same photo embedded.
    if engine_plan['send_image']:
        delivery_ledger.note_call(
            {'thread': engine_plan['thread'], 'images': ['attachments/ao-do.png']},
            'ok',
            base_dir=str(BRAIN),
        )
    if engine_plan['send_text']:
        delivery_ledger.note_call({'thread': engine_plan['thread'], 'text': BOT_ANSWER}, 'ok')
    return {'text': BOT_ANSWER + '\n![Áo đỏ](attachments/ao-do.png)', 'files': []}


chatbot_runtime.wire(
    answer=bot_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Bán áo'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
)
bot_id, error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('B3 (setup) bot created', bool(bot_id) and not error, error)
answer = chatbot_runtime._make_answer_fn(bot_id)


def zalo_turn(chat, number):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'user_id': chat,
        'user_name': 'Chị Hoa',
        'message_id': f'{chat}-{number}',
        'account_id': 'zl-1',
        'platform': 'zalo_personal',
        '_kenh': 'zalo_personal',
    }


def ask_bot(thread, send_image, send_text, chat):
    engine_plan.update(thread=thread, send_image=send_image, send_text=send_text)
    return asyncio.run(answer('Còn áo đỏ không em?', zalo_turn(chat, 1)))


result = ask_bot('u8', False, False, 'u8')
check(
    'B3 (control) without a tool send, the embedded photo goes out with the reply',
    result.get('text') == BOT_ANSWER and len(result.get('files') or []) == 1,
    result,
)
result = ask_bot('u9', True, False, 'u9')
check(
    'B3 the photo a tool already sent is not sent again; the words still go',
    result.get('text') == BOT_ANSWER and not result.get('files'),
    result,
)
result = ask_bot('u10', True, True, 'u10')
check(
    'B3 everything already delivered: the turn stays quiet (nothing sent twice)',
    result.get('im_lang') and not result.get('text') and not result.get('files'),
    result,
)
ai_rows = [
    row
    for row in conversations.tin_gan_day('zalo_personal', 'zl-1', 'u10', 10)
    if row.get('sender_type') == 'ai'
]
check('B3 ...and the inbox does not get the answer a second time', ai_rows == [], ai_rows)
result = ask_bot('someone-else', True, True, 'u11')
check(
    'B3 a send to ANOTHER chat does not count for this one',
    result.get('text') == BOT_ANSWER and len(result.get('files') or []) == 1,
    result,
)

# ---- B4. an owner turn (Telegram, Zalo Bot, Slack...): the end sends only what has not arrived ----
OWNER_REPLY = {'text': 'Báo cáo doanh thu tuần đã gửi anh', 'files': [RED, BLUE]}


async def owner_engine_one_file(text, meta, progress, **kw):
    delivery_ledger.note_call({'chat_id': 'T7', 'document': RED}, 'ok')
    return dict(OWNER_REPLY)


async def owner_engine_everything(text, meta, progress, **kw):
    delivery_ledger.note_call(
        {'chat_id': 'T8', 'text': OWNER_REPLY['text'], 'files': [RED, BLUE]}, 'ok'
    )
    return dict(OWNER_REPLY)


def owner_turn(engine, chat_id, user_id, channel):
    main._tg_answer_engine = engine
    return asyncio.run(
        main._tg_answer(
            'Gửi anh báo cáo',
            {'chat_id': chat_id, 'user_id': user_id, 'chat_type': 'private'},
            None,
            channel=channel,
            ghi_kho=False,
        )
    )


result = owner_turn(owner_engine_one_file, 'zalo:T7', 'T7', 'zalo')
check(
    'B4 an owner turn leaves out the file a tool already delivered to the same chat',
    result.get('files') == [BLUE] and result.get('text') == OWNER_REPLY['text'],
    result,
)
result = owner_turn(owner_engine_everything, 'T8', 'T8', 'telegram')
check(
    'B4 everything already delivered: an owner turn is quiet, not an empty message',
    result.get('im_lang') and not result.get('text') and not result.get('files'),
    result,
)

if failed:
    print(f'\nFAIL {len(failed)}: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_bot_inbox_history_send_once: all pass')
