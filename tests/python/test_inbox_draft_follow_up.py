"""Inbox A.I. drafts once the chat has moved on, and the order kept when a draft is dropped.

    python tests/run.py inbox_draft_follow_up      (no network, fake engine)

What is covered:
  1. When the customer's last message already has an answer after it (from the owner or the
     bot), the draft turn is the follow-up note rather than that old message, and the history
     loses no row: `message_id` stays empty, so `_without_current` keeps everything, the
     owner's newest message too.
  2. The same with an order: follow-up note, then the order note, and the order shows up in
     the system prompt.
  3. Old behaviour holds: a customer message still waiting is answered as before, "reply for
     me" (no draft) never goes the follow-up way, and a chat with only bot messages and no
     order still has nothing to draft.
  4. A follow-up does not look at the customer's earlier photo again.
  5. Dashboard: dropping a draft puts its order back into the composer if that is empty.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-followup-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail != '' and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


CUSTOMER_ID = '1000000002'  # made-up platform ids, no real person behind them
ACCOUNT_ID = 'acc-test-2'
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-followup-'))
engine_turns = []


async def fake_engine(text, meta=None, progress=None, channel='telegram', bot=None, **kw):
    engine_turns.append(
        {
            'text': text,
            'meta': dict(meta or {}),
            'prompt': chatbot_runtime.build_bot_prompt(bot),
            'kw': kw,
        }
    )
    return {'text': 'Dạ em gửi anh lịch tập tuần này ạ.', 'files': []}


def last_turn():
    return engine_turns[-1] if engine_turns else {}


def draft(history, **options):
    return asyncio.run(chatbot_runtime.manual_answer(chat, history, **options))


chatbot_runtime.wire(
    answer=fake_engine,
    brain_root=lambda brain: str(BRAIN_DIR),
    read_agent=lambda brain, slug: ({'name': 'Trợ lý thử', 'role': 'Trực kênh'}, 'Luật riêng.'),
)
bot_id, create_error = chatbot_store.create_bot(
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
check('(setup) the bot exists', bool(bot_id) and not create_error, create_error)

chat = {
    'id': 'c-follow',
    'bot_id': bot_id,
    'channel': 'zalo_personal',
    'channel_account_id': 'zalo_personal:' + ACCOUNT_ID,
    'external_chat_id': CUSTOMER_ID,
    'chat_type': 'private',
    'title': '',
}


def owner_message(text, message_id, created_at):
    return {
        'sender_type': 'human',
        'text': text,
        'external_message_id': message_id,
        'created_at': created_at,
    }


OLD_QUESTION = 'Dạo này anh khỏe không'
customer_question = {
    'sender_type': 'customer',
    'text': OLD_QUESTION,
    'sender_id': CUSTOMER_ID,
    'sender_name': 'Khách',
    'external_message_id': 'm1',
    'created_at': 1,
}
owner_reply = owner_message('Anh khỏe, cảm ơn em', 'm2', 2)
owner_nudge = owner_message('Tuần này em có tập không', 'm3', 3)
answered_chat = [customer_question, owner_reply, owner_nudge]

# 1. A follow-up with no order.
result = draft(answered_chat, draft=True)
turn = last_turn()
check('follow-up: a draft is returned', result.get('ok') and not result.get('silent'), result)
check(
    'follow-up: the engine gets the follow-up note, not the old question',
    turn.get('text') == chatbot_runtime._FOLLOW_UP_NOTE
    and OLD_QUESTION not in turn.get('text', ''),
    turn.get('text'),
)
check(
    'follow-up: the message id is empty, so no history row is removed',
    turn.get('meta', {}).get('message_id') == '',
    turn.get('meta'),
)
history_left = chatbot_runtime._without_current(
    answered_chat, turn.get('meta', {}), turn.get('text', '')
)
check(
    "follow-up: the history is the full chat, ending with the owner's newest message",
    [row['external_message_id'] for row in history_left] == ['m1', 'm2', 'm3'],
    history_left,
)
check(
    'follow-up: it stays a draft and writes nothing to the session store',
    turn.get('kw', {}).get('ghi_kho') is False,
    turn.get('kw'),
)

# 2. A follow-up with an order.
ORDER = 'rủ khách tập thứ 7'
result = draft(answered_chat, draft=True, instruction=ORDER)
turn = last_turn()
order_note = chatbot_runtime._INSTRUCTION_NOTE.format(lenh=ORDER)
check(
    'follow-up with order: follow-up note comes first, order note last',
    turn['text'] == chatbot_runtime._FOLLOW_UP_NOTE + '\n\n' + order_note,
    turn['text'],
)
check(
    'follow-up with order: the system prompt carries the order',
    ORDER in turn['prompt'],
    turn['prompt'][-300:],
)

# 3. The paths that must not change.
result = draft([owner_reply, customer_question], draft=True)
turn = last_turn()
check(
    "customer still waiting: the engine gets the customer's message as before",
    turn['text'] == OLD_QUESTION,
    turn['text'],
)
check(
    "customer still waiting: that message's id is taken out of the history as before",
    turn['meta'].get('message_id') == 'm1',
    turn['meta'],
)
turns_before = len(engine_turns)
result = draft(answered_chat, draft=False)
check(
    '"reply for me" without a draft skips the follow-up path',
    len(engine_turns) == turns_before + 1 and engine_turns[-1]['text'] == OLD_QUESTION,
    engine_turns[-1]['text'] if len(engine_turns) > turns_before else result,
)
turns_before = len(engine_turns)
result = draft([owner_reply], draft=True)
check(
    'no customer message and no order: still nothing to draft',
    result.get('code') == 'no_message' and len(engine_turns) == turns_before,
    result,
)
blank_bot_line = {'sender_type': 'ai', 'text': '  '}
check(
    '_is_follow_up ignores a bot message that is only spaces',
    not chatbot_runtime._is_follow_up([customer_question, blank_bot_line], customer_question),
)

# 4. The earlier photo is left alone.
customer_photo = {
    'sender_type': 'customer',
    'text': '[ảnh]',
    'message_type': 'image',
    'sender_id': CUSTOMER_ID,
    'sender_name': 'Khách',
    'external_message_id': 'p1',
    'created_at': 1,
    'metadata': {'image_url': 'https://example.invalid/a.jpg'},
}
result = draft([customer_photo, owner_nudge], draft=True)
turn = last_turn()
check(
    'follow-up after a photo: the turn carries no image',
    not turn['meta'].get('co_anh')
    and not turn['meta'].get('image_url')
    and turn['text'] == chatbot_runtime._FOLLOW_UP_NOTE,
    turn['meta'],
)

# 5. The dashboard side.
dashboard_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
drop_start = dashboard_js.find('async function dropDraft(conv)')
drop_body = (
    dashboard_js[drop_start : dashboard_js.find('\n\t}\n', drop_start)] if drop_start >= 0 else ''
)
check(
    'dropDraft reads the order off the draft before throwing it away',
    'conv.draft' in drop_body
    and 'instruction' in drop_body
    and drop_body.find('instruction') < drop_body.find("action: 'discard'"),
    drop_body,
)
check(
    'dropDraft refills the composer with the order only when it is empty',
    'replyBox()' in drop_body
    and '!input.value.trim()' in drop_body
    and 'input.value = instruction' in drop_body,
    drop_body,
)

check('this file has no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
