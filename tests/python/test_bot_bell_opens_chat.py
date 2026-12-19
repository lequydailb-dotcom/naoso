"""The bot's "needs a human" bell opens the customer's chat, and any bot may hand off a hard
private question.

    python tests/run.py bot_bell_opens_chat      (no network; the engine and the bell are fakes)

Covered:
  1. the escalation bell carries `chatbot-chat:<conversation id>` for the customer's chat;
  2. a notify that accepts only the text (older wiring) still rings;
  3. `escalate_private`: None keeps the old rule (on only with reply_when=auto), True or False
     decide on any bot, and a group turn never escalates this way;
  4. the store cleans, saves and clears the field, and the create route accepts it;
  5. the dashboard: the bell opens the chat through NaotaOpenConv, the bot form draws the tick and
     sends it, both dictionaries carry its words, and the inbox keeps the channel of a notice that
     has no session.
"""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import contextlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bell-chat-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import chatbot_tu_dong  # noqa: E402
import conversations  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


rings = []


def ring(text, channel=''):
    rings.append((text, channel))


async def escalating_engine(text, meta, progress, *, channel='', bot=None, **kw):
    return {'text': '[BAO_CHU] Khách xin giảm giá, cần chủ quyết.', 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-bell-chat-'))
chatbot_runtime.wire(
    answer=escalating_engine,
    brain_root=lambda brain: str(BRAIN),
    read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
    notify=ring,
)

# A Messenger-style bot has no groups, so its form always saved reply_when=mention. The tick
# alone switches escalation on.
bot_id, error = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'reply_when': 'mention',
        'escalate_private': '1',
    }
)
check('(setup) bot created', bool(bot_id) and not error, error)


def saved_flag():
    return chatbot_store.get_bot(bot_id).get('escalate_private')


check('store: the tick is saved', saved_flag() is True)


def private_turn(chat='psid-1', name='Chị Hoa'):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'user_id': chat,
        'user_name': name,
        'message_id': '',
        'platform': 'telegram',
        '_kenh': 'telegram',
    }


answer = chatbot_runtime._make_answer_fn(bot_id)
asyncio.run(answer('Lấy 10 thùng giảm 20% được không em?', private_turn()))
bot_config = chatbot_store.get_bot(bot_id)
account_id, channel_kind = chatbot_runtime._tai_khoan_cua(bot_config, private_turn())
conversation_id = conversations.conversation_id_of(channel_kind, account_id, 'psid-1')
check('(setup) the customer chat is stored', conversation_id > 0, conversation_id)
check(
    'an escalation with reply_when=mention still rings, thanks to the tick',
    len(rings) == 1,
    rings,
)
check(
    'the bell names the customer chat',
    rings and rings[-1][1] == f'chatbot-chat:{conversation_id}',
    rings[-1:],
)

# ---- 2. the older notify wiring ----
text_only_rings = []
chatbot_runtime._deps['notify'] = lambda text: text_only_rings.append(text)
check(
    'a notify that takes only the text still rings',
    chatbot_runtime._goi_chu(bot_config, 'Chị Hoa', 'lý do', private_turn())
    and len(text_only_rings) == 1,
)
chatbot_runtime._deps['notify'] = ring
check(
    'no stored chat: no link, and it still rings',
    chatbot_runtime._goi_chu(bot_config, 'X', 'lý do', private_turn('never-seen'))
    and rings[-1][1] == '',
    rings[-1:],
)

# ---- 3. the rule ----
escalates = chatbot_tu_dong.private_escalation
PRIVATE, GROUP = {'chat_type': 'private'}, {'chat_type': 'group'}
RULE_CASES = (
    ('unset: on with reply_when=auto (the old rule)', {'reply_when': 'auto'}, PRIVATE, True),
    ('unset: off otherwise (the old rule)', {'reply_when': 'mention'}, PRIVATE, False),
    (
        'ticked: on whatever reply_when says',
        {'reply_when': 'mention', 'escalate_private': True},
        PRIVATE,
        True,
    ),
    (
        'unticked: off even in Tự đánh giá',
        {'reply_when': 'auto', 'escalate_private': False},
        PRIVATE,
        False,
    ),
    ('a group turn never escalates this way', {'escalate_private': True}, GROUP, False),
)
for label, config, turn, expected in RULE_CASES:
    check(label, escalates(config, turn) is expected)

# ---- 4. the store and the route ----
clean = chatbot_store.clean_escalate_private
check(
    'clean: blank means unset, on and off are read',
    clean('') is None and clean(None) is None and clean('1') is True and clean('0') is False,
)
chatbot_store.update_bot(bot_id, {'escalate_private': '0'})
check('update: unticked is saved', saved_flag() is False)
chatbot_store.update_bot(bot_id, {'escalate_private': ''})
check('update: blank goes back to the old rule', saved_flag() is None)
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the create route accepts the field',
    'escalate_private: str = Form("")' in main_source
    and '"escalate_private": escalate_private' in main_source,
)
check(
    "the bell's channel reaches the inbox",
    'channel=channel, level="urgent")' in main_source
    and 'session_channel = "" if sid else str(channel or "")' in main_source,
)

# ---- 5. the dashboard ----
DASHBOARD = ROOT / 'dashboard'
bell_script = (DASHBOARD / 'notifications.js').read_text(encoding='utf-8')
check(
    'the bell opens the customer chat',
    'chatbot-chat:' in bell_script and 'window.NaotaOpenConv(' in bell_script,
)
bot_form = (DASHBOARD / 'chatbots.js').read_text(encoding='utf-8')
check(
    'the form draws the tick and saves it',
    bool(re.search(r"tickRow\(\s*'cbEscPrivate',", bot_form))
    and '<input type="checkbox" id="${id}"' in bot_form
    and "escalate_private: flag(tickOf('#cbEscPrivate'))" in bot_form,
)
for lang in ('vi', 'en'):
    words = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(
        f"i18n {lang}: the tick's words exist",
        bool(words.get('cb.esc_private')) and bool(words.get('cb.hint_esc_private')),
    )

check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nPASS')
