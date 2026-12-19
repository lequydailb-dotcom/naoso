"""An owner bell is never dropped without a trace.

Run with `python tests/run.py escalation_bell`; the engine and the bell are fakes, no network.

When a bot hands a hard message to the owner ([BAO_CHU]) the customer gets no reply and the
owner hears about it through the Naota bell. The bell used to ring at most once per chat every
10 minutes, and an escalation that fell inside that gap was simply lost, so a customer nobody
answered stayed invisible. What is checked:
  1. the `bell_gap_min` setting (minutes; 0 = every time; blank = the default 10) is cleaned,
     stored and cleared;
  2. the first escalation rings straight away;
  3. escalations inside the gap ring ONCE when the gap is over, with the count and the newest
     message;
  4. there is no follow up ring if a person replied to the customer in between;
  5. `bell_gap_min = 0` rings for every escalation, and a bot's own gap wins;
  6. the form has the control and both dictionaries carry its text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bell-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(label, passed, context=''):
    note = f'  [{context}]' if context and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


# 1. Cleaning the setting
clean = chatbot_store.clean_bell_gap
check(
    'clean: blank or junk becomes unset',
    all(clean(junk) is None for junk in ('', None, 'abc', True)),
)
check('clean: 0 and a number are kept', clean('0') == 0 and clean(15) == 15)
check(
    'clean: anything out of range becomes unset',
    clean(-1) is None and clean(chatbot_store.BELL_GAP_MAX + 1) is None,
)

RUNG = []
ENGINE_INPUTS = []
ESCALATION = '[BAO_CHU] Khách xin giảm giá, cần chủ quyết.'


async def _fake_engine(text, meta, progress, *, channel='', bot=None, **kw):
    ENGINE_INPUTS.append(text)
    return {'text': ESCALATION, 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-bell-'))
chatbot_runtime.wire(
    answer=_fake_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda br, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
    notify=RUNG.append,
)
new_bot = {
    'name': 'Lan',
    'agent_slug': 'lan',
    'brain': 'b',
    'muc_quyen': 'suggest',
    'reply_when': 'auto',
    'bell_gap_min': 'x',
}
bot_id, error = chatbot_store.create_bot(new_bot)
check('(setup) the bot exists', bool(bot_id) and not error, error)


def stored_gap():
    return chatbot_store.get_bot(bot_id).get('bell_gap_min')


def set_gap(value):
    chatbot_store.update_bot(bot_id, {'bell_gap_min': value})


check('create: an unreadable gap is stored as unset', stored_gap() is None)
set_gap('25')
check('update: a gap is stored', stored_gap() == 25)
check(
    "the bot's own gap is what counts",
    chatbot_runtime.bell_gap_seconds(chatbot_store.get_bot(bot_id)) == 25 * 60,
)
set_gap('999')
check('update: an invalid gap leaves the previous one', stored_gap() == 25)
set_gap('')
check('update: blank clears it', stored_gap() is None)
check(
    'unset means the default gap',
    chatbot_runtime.bell_gap_seconds(chatbot_store.get_bot(bot_id))
    == chatbot_runtime.BAO_CHU_BELL_GAP_S,
)

reply_to = chatbot_runtime._make_answer_fn(bot_id)


def meta(chat='u1', name='Chị Hoa'):
    return dict(
        chat_id=chat,
        chat_type='private',
        user_id=chat,
        user_name=name,
        message_id='',
        platform='telegram',
        _kenh='telegram',
    )


def gap_ends_in(chat, seconds=0.3):
    """Backdate the chat's last bell so that its quiet gap runs out `seconds` from now."""
    gap = chatbot_runtime.bell_gap_seconds(chatbot_store.get_bot(bot_id))
    chatbot_runtime._BAO_CHU_BELL[(bot_id, chat)] = time.time() - gap + seconds


async def held_then_rung():
    await reply_to('Lấy 10 thùng giảm 20% được không em?', meta())
    rang_first = len(RUNG)
    gap_ends_in('u1')
    await reply_to('Thế 15 thùng thì sao?', meta())
    await reply_to('Hay 20 thùng giảm 30%?', meta())
    rang_during_gap = len(RUNG)
    await asyncio.sleep(0.8)
    return rang_first, rang_during_gap, len(RUNG)


# 2 and 3. First ring at once, the rest held for one follow up
rang_first, rang_during_gap, rang_after_gap = asyncio.run(held_then_rung())
check('the first escalation rings at once', rang_first == 1, RUNG)
check('escalations inside the gap do not ring right away', rang_during_gap == 1, RUNG)
check('...and ring ONCE as the gap ends', rang_after_gap == 2, RUNG)
latest = RUNG[-1] if RUNG else ''
check(
    'the follow up gives the count and the newest message',
    len(RUNG) == 2 and '2' in latest and '20 thùng giảm 30%' in latest and 'Chị Hoa' in latest,
    RUNG[-1:],
)
check(
    'nothing stays held afterwards',
    not chatbot_runtime._BELL_HELD and not chatbot_runtime._BELL_TASKS,
)


async def answered_by_a_person():
    customer = meta('u2', 'Anh Nam')
    await reply_to('Đổi trả lô hôm qua được không em?', customer)
    rang_before = len(RUNG)
    gap_ends_in('u2')
    await reply_to('Anh cần đổi gấp nhé', customer)
    owner_reply = chatbot_runtime._bot_event(
        chatbot_store.get_bot(bot_id),
        meta('u2', 'Anh Nam'),
        sender_type='human',
        sender_name='Chủ shop',
        message_type='text',
        text='Dạ anh gửi ảnh lô hàng giúp em ạ',
    )
    conversations.ghi_su_kien(owner_reply)
    await asyncio.sleep(0.8)
    return rang_before, len(RUNG)


# 4. A human reply cancels the held ring
rang_before, rang_after = asyncio.run(answered_by_a_person())
check(
    'someone replied to the customer in between: no follow up ring',
    rang_before == 3 and rang_after == 3,
    RUNG,
)

# 5. Gap 0 rings for everything
set_gap('0')
count_before = len(RUNG)
for question in ('Câu khó một', 'Câu khó hai'):
    asyncio.run(reply_to(question, meta('u3', 'Khách 3')))
check('bell_gap_min = 0 rings for every escalation', len(RUNG) == count_before + 2, RUNG)

# 6. Form, dictionaries and the create route
chatbots_js = (ROOT / 'dashboard' / 'chatbots.js').read_text(encoding='utf-8')
check(
    'form: the bell gap control gets saved',
    'id="cbBellGap"' in chatbots_js
    and "const bell = field('#cbBellGap')" in chatbots_js
    and 'bell_gap_min: timing.bell' in chatbots_js,
)
words = ('cb.bell_gap', 'cb.ph_bell_gap', 'cb.hint_bell_gap', 'cb.bell_gap_sai')
for lang in ('vi', 'en'):
    dictionary_file = ROOT / 'dashboard' / 'i18n' / f'{lang}.json'
    dictionary = json.loads(dictionary_file.read_text(encoding='utf-8'))
    check(f"i18n {lang}: the control's text is there", all(dictionary.get(key) for key in words))
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the create route takes the setting',
    'bell_gap_min: str = Form("")' in main_source and '"bell_gap_min": bell_gap_min' in main_source,
)

check('this file has no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
