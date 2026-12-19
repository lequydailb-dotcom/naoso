"""When staff reply from the channel's own app, the bot keeps out of that chat for a while.

    python tests/run.py staff_step_aside      (no network)

Before this, a reply typed in the Zalo OA app or the Page inbox was saved, yet the chat still
belonged to the bot, so the customer's next message got a bot answer on top of the staff one.
Now the bot holds back for the bot's `nhuong_tay_phut` minutes, measured from the latest staff
message, then picks the chat up again on its own. The chat mode stays "ai" throughout. The
feature is off until the owner enters a number (blank or 0 means never).

Messages the channel produces by itself (a greeting, an instant auto reply a few seconds after
the customer wrote) must not count as staff, otherwise every new customer would meet silence.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-staff-aside-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_gateway  # noqa: E402
import chatbot_runtime as runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-staff-aside-brain-'))
engine_prompts = []


async def stand_in_engine(text, meta=None, progress=None, channel='telegram', bot=None):
    engine_prompts.append(text)
    return {'text': 'Dạ em chào chị ạ', 'files': []}


runtime.wire(
    answer=stand_in_engine,
    brain_root=lambda _brain: str(BRAIN_DIR),
    read_agent=lambda _brain, _slug: ({'name': 'Hoa'}, ''),
)
bot_settings = {
    'name': 'Shop bot',
    'agent_slug': 'cskh',
    'brain': 'b',
    'token': '1:staff',
    'nhuong_tay_phut': '10',
}
bot_id, _error = chatbot_store.create_bot(bot_settings)
answer = runtime._make_answer_fn(bot_id)
BOT = chatbot_store.get_bot(bot_id)
NOW = time.time()


def meta_for(chat, **extra):
    base = {'chat_id': chat, 'chat_type': 'private', 'user_name': 'Lan', 'user_id': chat}
    base.update(extra)
    return base


def staff_says(chat, text='Em gửi chị báo giá ạ', mid='', ts=None, files=None):
    """Record a message typed by staff in the Zalo OA app; returns how many rows were saved."""
    event = {
        'chat_id': chat,
        'account_id': '',
        'message_id': mid,
        'text': text,
        'platform': 'zalo_oa',
        'files': files or [],
        'ts': NOW if ts is None else ts,
    }
    return run(runtime.record_staff_message(bot_id, event))


def customer_wrote(chat, text, at, mid):
    """Store an older customer message directly, stamped at `at`."""
    event = runtime._bot_event(
        BOT,
        meta_for(chat),
        sender_type='customer',
        sender_name='Lan',
        text=text,
        external_message_id=mid,
    )
    event['created_at'] = at
    return conversations.ghi_su_kien(event)


def engine_calls_during(coro_factory):
    calls_before = len(engine_prompts)
    reply = run(coro_factory())
    return reply, len(engine_prompts) - calls_before


def customer_turn(chat, text, **extra):
    """Run one customer turn through the bot; returns (reply, engine calls made)."""
    return engine_calls_during(lambda: answer(text, meta_for(chat, **extra)))


def chat_mode(chat):
    account, channel = runtime._tai_khoan_cua(BOT, meta_for(chat))
    return conversations.che_do(channel, account, chat)


def has_mark(chat):
    return runtime._staff_key(BOT, meta_for(chat)) in runtime._STAFF_AT


@contextmanager
def bot_minutes(value):
    """Serve this bot with `nhuong_tay_phut` overridden while the block runs."""
    real_get_bot = chatbot_store.get_bot

    def patched(requested_id):
        if requested_id != bot_id:
            return real_get_bot(requested_id)
        return dict(real_get_bot(requested_id) or {}, nhuong_tay_phut=value)

    chatbot_store.get_bot = patched
    try:
        yield
    finally:
        chatbot_store.get_bot = real_get_bot


yield_seconds = runtime.staff_yield_seconds

# ---- 1. how long to hold back comes from the bot setting ----
check(
    "blank setting: the bot never steps aside for staff (owner's default)",
    all(
        yield_seconds(setting) == 0
        for setting in ({}, {'nhuong_tay_phut': ''}, {'nhuong_tay_phut': None})
    ),
)
check(
    'a number of minutes is used',
    yield_seconds({'nhuong_tay_phut': 3}) == 180 and yield_seconds({'nhuong_tay_phut': '5'}) == 300,
)
check('0 = never step aside', yield_seconds({'nhuong_tay_phut': 0}) == 0)

# ---- 2. staff replied: bot quiet, chat still "ai", the customer's message kept ----
quote_chat = 'chat-a'
customer_wrote(quote_chat, 'Cho em xin báo giá', NOW - 120, 'a1')
saved = staff_says(quote_chat, mid='oa-1')
check('the staff message is recorded', saved == 1, saved)
reply, calls = customer_turn(quote_chat, 'Còn hàng không shop?', received_at=NOW + 30)
check(
    "the bot stays quiet for the customer's next message",
    reply.get('im_lang') is True and not reply.get('text') and calls == 0,
    (reply, calls),
)
account, channel = runtime._tai_khoan_cua(BOT, meta_for(quote_chat))
recent = conversations.tin_gan_day(channel, account, quote_chat, 10)
check(
    "the customer's message is still in the inbox",
    any(row['text'] == 'Còn hàng không shop?' for row in recent),
    recent,
)
check(
    'the chat stays in ai mode: nothing to hand back',
    chat_mode(quote_chat) == 'ai',
    chat_mode(quote_chat),
)

# Push the mark past the 10 minute window: the bot is back.
runtime._STAFF_AT[runtime._staff_key(BOT, meta_for(quote_chat))] = time.time() - 601
reply, calls = customer_turn(quote_chat, 'Shop ơi?')
check(
    'after the step-aside time the bot answers again',
    calls == 1 and reply.get('text'),
    (reply, calls),
)
check('and the mark is gone', not has_mark(quote_chat))

# A duplicate delivery of the same staff message must not restart the window.
duplicate = staff_says(quote_chat, mid='oa-1', ts=time.time())
check(
    'a repeated message id is not recorded and does not step aside again',
    duplicate == 0 and not has_mark(quote_chat),
    duplicate,
)

# ---- 3. channel-made messages are not staff ----
welcome_chat = 'chat-b'
saved = staff_says(welcome_chat, text='Cảm ơn bạn đã quan tâm OA!', mid='oa-w')
reply, calls = customer_turn(welcome_chat, 'Chào shop', received_at=NOW + 60)
check(
    'a welcome message (the customer never wrote) is recorded but the bot still answers',
    saved == 1 and calls == 1 and reply.get('text'),
    (saved, reply, calls),
)

auto_chat = 'chat-c'
customer_wrote(auto_chat, 'user_submit_info', NOW - 3, 'c1')
saved = staff_says(auto_chat, text='Hãy bấm QUAN TÂM để nhận tin', mid='oa-auto')
reply, calls = customer_turn(auto_chat, 'Shop có ship không?', received_at=NOW + 60)
check(
    "an automatic reply 3 seconds after the customer's message does not silence the bot",
    saved == 1 and calls == 1,
    (saved, reply, calls),
)

# The auto reply may be saved before the customer's own turn reaches the runtime (that turn can
# be waiting on a name lookup or a download). It came seconds after the customer, so it is
# still automatic and its mark is dropped.
early_chat = 'chat-d'
customer_wrote(early_chat, 'Hôm qua em có hỏi', NOW - 86400, 'd1')
saved = staff_says(early_chat, text='Shop sẽ trả lời bạn sớm nhất', mid='oa-auto2', ts=NOW)
check('the automatic reply was taken for a person at first', has_mark(early_chat))
reply, calls = customer_turn(early_chat, 'Cho em hỏi giá', received_at=NOW - 2)
check('the message that triggered it is answered', calls == 1 and reply.get('text'), (reply, calls))
reply, calls = customer_turn(early_chat, 'Em cần gấp ạ', received_at=NOW + 40)
check('and so is the next one: the mark was dropped', calls == 1, (reply, calls))

person_chat = 'chat-e'
customer_wrote(person_chat, 'Cho em hỏi', NOW - 90, 'e1')
saved = staff_says(person_chat, text='Dạ chị cần gì ạ?', mid='oa-p')
reply, calls = customer_turn(person_chat, 'Em muốn đặt 2 chai', received_at=NOW + 20)
check(
    'a person answering 90 seconds later does make the bot step aside',
    saved == 1 and calls == 0 and reply.get('im_lang'),
    (saved, reply, calls),
)

# The old auto-reply test used abs(), so a customer answering staff within 10 seconds made the
# staff reply look automatic and the bot talked over the person.
quick_chat = 'chat-i'
customer_wrote(quick_chat, 'Cho em hỏi size', NOW - 90, 'i1')
saved = staff_says(quick_chat, text='Dạ chị mặc size M nhé', mid='oa-i', ts=NOW)
reply, calls = customer_turn(quick_chat, 'Vậy lấy M ạ', received_at=NOW + 6.9)
check(
    'the customer answers a staff member 6.9 s later, and the bot stays out',
    saved == 1 and calls == 0 and reply.get('im_lang') is True,
    (saved, reply, calls),
)
check('and the step-aside mark is kept for the rest of the time', has_mark(quick_chat))


def auto_reply(offset):
    return runtime.is_auto_reply(NOW + offset, NOW)


check(
    "a staff message stamped up to 2 s before the customer's (webhooks out of order) is still automatic",
    auto_reply(-1.5) is True and auto_reply(3) is True,
)
check(
    "3 s or more before the customer's message it is a person",
    auto_reply(-3) is False and auto_reply(-6.9) is False,
)
check(
    "a message 10 s or more after the customer's is a person, as before",
    auto_reply(10) is False and auto_reply(90) is False,
)

# A customer message can land in the store between the staff message arriving and being saved,
# so the newest customer row is a few seconds AFTER the staff message; that is still a person.
check(
    'a staff message 5 s before the newest stored customer message is remembered',
    runtime.note_staff_message(BOT, meta_for('chat-j'), NOW, NOW + 5) is True
    and has_mark('chat-j'),
)
check(
    'one 2 s after it is still taken for an automatic reply',
    runtime.note_staff_message(BOT, meta_for('chat-k'), NOW + 2, NOW) is False
    and not has_mark('chat-k'),
)

# A gathered turn (quiet wait, or messages queued while busy) carries the LAST message's meta.
# The channel auto-replies to the FIRST one, so knowing only the last arrival made a customer
# who wrote twice look like they were answering a person, and the bot went silent.
gathered_chat = 'chat-l'
customer_wrote(gathered_chat, 'Hôm qua em có hỏi', NOW - 86400, 'l1')
staff_says(
    gathered_chat,
    text='Cảm ơn bạn đã nhắn tin, shop sẽ trả lời sớm',
    mid='oa-auto-l',
    ts=NOW + 1,
)
first = meta_for(gathered_chat, received_at=NOW, message_id='l2')
second = meta_for(gathered_chat, received_at=NOW + 4, message_id='l3')
combined = bot_gateway.merge_meta(first, second)
check(
    'a gathered turn keeps when each message arrived',
    combined.get('received_times') == [NOW, NOW + 4],
    combined.get('received_times'),
)
reply, calls = engine_calls_during(lambda: answer('Shop ơi\nCòn hàng không', combined))
check(
    'an automatic reply to the first of two gathered messages does not silence the bot',
    calls == 1 and reply.get('text'),
    reply,
)
check('and its mark is dropped', not has_mark(gathered_chat))

answering_chat = 'chat-m'
customer_wrote(answering_chat, 'Cho em hỏi size', NOW - 90, 'm1')
staff_says(answering_chat, text='Dạ chị mặc size M nhé', mid='oa-m', ts=NOW)
combined = bot_gateway.merge_meta(
    meta_for(answering_chat, received_at=NOW + 3),
    meta_for(answering_chat, received_at=NOW + 6),
)
reply, calls = engine_calls_during(lambda: answer('Vậy lấy M\nShip luôn nhé', combined))
check(
    'two gathered messages answering a staff member still keep the bot out',
    calls == 0 and reply.get('im_lang') is True,
    reply,
)

cap = bot_gateway.RECEIVED_TIMES_MAX
merged_meta = {}
for step in range(cap + 10):
    merged_meta = bot_gateway.merge_meta(
        merged_meta or meta_for('x', received_at=NOW), meta_for('x', received_at=NOW + step + 1)
    )
arrivals = merged_meta.get('received_times') or []
check(
    'the arrival list is capped and keeps the first arrival',
    len(arrivals) == cap and arrivals[0] == NOW and arrivals[-1] == NOW + cap + 10,
    (len(arrivals), arrivals[:2], arrivals[-1:]),
)

# ---- 4. empty events, bots set to 0 or blank, group chats ----
empty_chat = 'chat-f'
customer_wrote(empty_chat, 'Alo', NOW - 90, 'f1')
check(
    'an empty event is not recorded and does not step aside',
    staff_says(empty_chat, text='', mid='oa-empty') == 0 and not has_mark(empty_chat),
)

zero_chat = 'chat-g'
customer_wrote(zero_chat, 'Alo', NOW - 90, 'g1')
staff_says(zero_chat, mid='oa-g')
with bot_minutes(0):
    reply, calls = customer_turn(zero_chat, 'Còn hàng không?', received_at=NOW + 30)
check('a bot set to 0 minutes never steps aside', calls == 1 and reply.get('text'), (reply, calls))

blank_chat = 'chat-h'
customer_wrote(blank_chat, 'Alo', NOW - 90, 'h1')
staff_says(blank_chat, mid='oa-h')
with bot_minutes(None):
    reply, calls = customer_turn(blank_chat, 'Còn hàng không?', received_at=NOW + 30)
check(
    'a bot with the setting left blank never steps aside either (the default)',
    calls == 1 and reply.get('text'),
    (reply, calls),
)

group_meta = dict(meta_for(person_chat), chat_type='group')
check(
    'a group chat is never held back by a staff mark',
    runtime.staff_yielding(BOT, group_meta, NOW + 20) is False
    and runtime.staff_yielding(BOT, meta_for(person_chat, received_at=NOW + 20), NOW + 20) is True,
)

# The mark store has a ceiling.
for index in range(runtime._STAFF_AT_MAX + 50):
    runtime.note_staff_message(BOT, meta_for(f'many-{index}'), NOW + index, NOW - 100)
check(
    'old marks are dropped when there are too many',
    len(runtime._STAFF_AT) <= runtime._STAFF_AT_MAX,
    len(runtime._STAFF_AT),
)

print()
if failures:
    print(f'{len(failures)} FAILED:')
    for label in failures:
        print('  - ' + label)
    sys.exit(1)
print('OK - test_staff_step_aside: all pass')
