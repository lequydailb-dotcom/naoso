"""In a 1-1 chat the bot may keep quiet and pass a hard question to the owner instead.

Run with: python tests/run.py private_escalation   (offline, the engine is faked)

The ask: in "Tự đánh giá" mode (reply_when=auto) only group messages were judged, so a private chat
always got an answer, guessed or not. Now a private chat in that mode can end a third way besides
replying or [IM_LANG]: the Agent answers [BAO_CHU] with a short note, the customer gets nothing,
and the owner hears about it through the Naota bell. What is pinned down:
  1. the 1-1 paragraph is added to the prompt only on a private turn in auto mode;
  2. a [BAO_CHU] answer sends nothing, rings the bell with the customer's text and the note, and
     is logged as `bot_bao_chu`;
  3. repeating it in the same chat inside the gap is logged without ringing; a different chat rings;
  4. the marker never reaches a customer, even from a turn that was not given the paragraph;
  5. "Reply for me" and "Try bot" read the marker as silence, and Try says it would alert the owner.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-private-escalation-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_log  # noqa: E402
import chatbot_reply_policy as rp  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import chatbot_tu_dong  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


engine_calls = []
bell = []
next_reply = {'text': 'Dạ em chào anh chị ạ'}
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-private-escalation-'))


async def fake_engine(text, meta, progress, *, channel='', bot=None, **kw):
    engine_calls.append({'text': text, 'prompt': chatbot_runtime.build_bot_prompt(bot or {})})
    return {'text': next_reply['text'], 'files': []}


async def silent_judge(prompt, purpose=''):
    return '{}'


def lan_agent(brain, slug):
    return {'name': 'Lan', 'role': 'Trợ lý bán nước mắm'}, 'Trả lời ngắn gọn.'


chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda b: str(BRAIN_DIR),
    read_agent=lan_agent,
    session_probe=lambda key: ('sid-1', 0),
    session_undo=lambda key, keep: None,
    notify=bell.append,
)
rp.wire(ask=silent_judge)

bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'reply_when': 'auto',
        'groups': [],
    }
)
check('(setup) bot created', bool(bot_id) and not create_error, create_error)
answer = chatbot_runtime._make_answer_fn(bot_id)


def telegram_meta(chat='u1', name='Chị Hoa', chat_type='private'):
    return {
        'chat_id': chat,
        'chat_type': chat_type,
        'user_id': chat,
        'user_name': name,
        'message_id': '',
        'platform': 'telegram',
        '_kenh': 'telegram',
    }


def customer_says(text, meta=None, reply=None):
    if reply is not None:
        next_reply['text'] = reply
    return asyncio.run(answer(text, meta or telegram_meta()))


def set_mode(reply_when):
    chatbot_store.update_bot(bot_id, {'reply_when': reply_when})


def last_prompt_has_marker():
    return engine_calls and '[BAO_CHU]' in engine_calls[-1]['prompt']


def helper_functions():
    note = chatbot_runtime.escalation_note
    check('escalation_note: no marker gives None', note('Dạ còn ạ') is None)
    check(
        'escalation_note: marker with a note gives the note',
        note('[BAO_CHU] Khách xin giảm giá 20%') == 'Khách xin giảm giá 20%',
    )
    check('escalation_note: a bare marker gives an empty note', note('[bao_chu]') == '')
    check(
        'escalation_note: IM_LANG is removed from the note',
        note('[IM_LANG] [BAO_CHU] cần chủ') == 'cần chủ',
    )
    silent = chatbot_runtime.is_silent_answer
    check(
        'is_silent_answer knows both markers',
        silent('[IM_LANG]') and silent('x [BAO_CHU] y') and not silent('Dạ'),
    )
    allowed = chatbot_tu_dong.private_escalation
    check(
        'private_escalation: yes for a private chat in auto mode',
        allowed({'reply_when': 'auto'}, {'chat_type': 'private'}),
    )
    check(
        'private_escalation: no in mention mode',
        not allowed({'reply_when': 'mention'}, {'chat_type': 'private'}),
    )
    check(
        'private_escalation: no inside a group',
        not allowed({'reply_when': 'auto'}, {'chat_type': 'group'}),
    )
    check(
        'the judge prompts drop the marker from chat text',
        '[BAO_CHU]' not in rp.clean_chat_text('a [BAO_CHU] b'),
    )


def paragraph_only_on_private_auto():
    result = customer_says('Chai 500ml còn không em?', reply='Dạ còn hàng ạ')
    check(
        'an ordinary private answer is sent',
        (result or {}).get('text') == 'Dạ còn hàng ạ',
        result,
    )
    check('a private auto turn gets the escalation paragraph', last_prompt_has_marker())
    check('an ordinary answer rings no bell', bell == [], bell)
    set_mode('mention')
    customer_says('Chai 500ml còn không em?')
    check(
        'mention mode leaves the paragraph out',
        engine_calls and '[BAO_CHU]' not in engine_calls[-1]['prompt'],
    )
    set_mode('auto')


def escalation_reaches_owner_only():
    result = customer_says(
        'Em ơi lấy 10 thùng giảm cho chị 20% được không?',
        reply='[BAO_CHU] Khách xin giảm 20% cho đơn 10 thùng, cần chủ quyết giá.',
    )
    outcome = result or {}
    check(
        'escalation: the customer is sent nothing',
        outcome.get('text') == '' and outcome.get('im_lang') is True,
        result,
    )
    check('escalation: the result carries bao_chu', outcome.get('bao_chu') is True, result)
    check('escalation: the bell rings once', len(bell) == 1, bell)
    check(
        "the bell quotes the customer and includes the bot's note",
        bell
        and '10 thùng giảm cho chị 20%' in bell[0]
        and 'cần chủ quyết giá' in bell[0]
        and 'Chị Hoa' in bell[0],
        bell,
    )
    log_rows = chatbot_log.doc(bot_id)
    escalations = [row for row in log_rows if row.get('bo_qua') == 'bot_bao_chu']
    check(
        'the log records bot_bao_chu together with the note',
        len(escalations) == 1 and 'cần chủ quyết giá' in str(escalations[0].get('dap')),
        log_rows,
    )
    check(
        'an escalation counts neither as a reply nor as stuck',
        chatbot_log.tom_tat(bot_id).get('bi', 0) == 0,
        chatbot_log.tom_tat(bot_id),
    )


def bell_gap_per_chat():
    customer_says('Thế 15 thùng thì sao?')
    check('same chat again inside the gap: the bell stays quiet', len(bell) == 1, bell)
    customer_says('Anh muốn đổi trả lô hàng hôm qua', telegram_meta(chat='u2', name='Anh Nam'))
    check(
        'a different chat rings a bell of its own', len(bell) == 2 and 'Anh Nam' in bell[-1], bell
    )


def marker_never_leaks():
    set_mode('mention')
    result = customer_says(
        'Câu gì đó', telegram_meta(chat='u3', name='Khách 3'), reply='Dạ để em hỏi lại [BAO_CHU]'
    )
    check(
        'a marker from a turn without the paragraph still sends nothing',
        (result or {}).get('text') == '',
        result,
    )
    check('...and the owner is still told', len(bell) == 3 and 'Khách 3' in bell[-1], bell)
    set_mode('auto')


def try_bot():
    next_reply['text'] = '[BAO_CHU] Khách hỏi lịch giao Tết, tài liệu chưa có.'
    trial = asyncio.run(chatbot_runtime.try_message(bot_id, 'Tết shop giao tới ngày nào?'))
    check('try: it would not reply', trial.get('ok') and trial.get('would_reply') is False, trial)
    check(
        'try: stage agent_escalated with the escalate flag set',
        trial.get('stage') == 'agent_escalated' and trial.get('escalate') is True,
        trial,
    )
    check("try: the reason is the bot's note", 'lịch giao Tết' in str(trial.get('reason')), trial)
    check('try: a trial never rings the bell', len(bell) == 3, bell)


helper_functions()
paragraph_only_on_private_auto()
escalation_reaches_owner_only()
bell_gap_per_chat()
marker_never_leaks()
try_bot()

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
