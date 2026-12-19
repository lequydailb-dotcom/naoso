"""From the inbox, every group gets its own "speak when".

    python tests/run.py group_reply_when      (no network)

The Conversations page Info panel has "In this group, the AI speaks up when". It used to rewrite the bot's
own `reply_when`, so choosing "Every message" for one group switched every group of that bot. The choice now
lives on the conversation, for that one group, and by default it follows the bot. Checked:
  1. storage: the choice remembers the bot it was made under; blank or unknown gives control back to the bot;
  2. `apply_chat_reply_when`: only the chosen group changes; other groups and private chats keep the bot's
     setting; a choice made under a different bot is ignored; applying twice does no harm;
  3. the gate: a group on "always" lets an unaddressed message pass while the bot says "mention", and the
     other way round; the channel precheck uses the same choice;
  4. route and list: POST /conversations/{id}/reply-when sets and clears it, rejects private chats and unknown
     values; each list row has reply_when, reply_when_bot and reply_when_own;
  5. wiring: the live turn, the inbox "Reply for me", the Zalo personal transport and the panel all use it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-group-rw-')
os.environ.update(
    NAOTA_STATE_DIR=STATE_DIR,
    NAOTA_SESSIONS_DB=str(Path(STATE_DIR) / 'sessions.db'),
    BRAINS_DIR=str(Path(STATE_DIR) / 'brains'),
    NAOTA_ALLOWED_HOSTS='testserver',
)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime as rt  # noqa: E402
import chatbot_store  # noqa: E402
import conversations as conv  # noqa: E402

failed = []


def expect(label, passed, detail=''):
    extra = '  [' + str(detail)[:300] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + extra)
    if not passed:
        failed.append(label)


if STATE_DIR not in str(conv.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conv.DB_PATH}. STOP.')
    sys.exit(1)

bot_id, problem = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'audience': 'nhom',
        'groups': ['-1001', '-1002'],
        'reply_when': 'mention',
    }
)
expect(
    '(setup) a bot that talks in groups when it is called', bool(bot_id) and not problem, problem
)


def incoming(chat, kind='group'):
    """Log one customer message in a chat and return the conversation id."""
    event = {
        'channel': 'telegram',
        'account_id': 'acc1',
        'external_chat_id': chat,
        'chat_type': kind,
        'chat_title': 'Nhóm ' + chat if kind == 'group' else '',
        'sender_type': 'customer',
        'sender_id': 'u' + chat,
        'sender_name': 'Khách',
        'text': 'Chào cả nhà',
        'bot_id': bot_id,
    }
    return conv.ghi_su_kien(event)['conversation_id']


def meta(chat, kind='group', **extra):
    return {
        'chat_id': chat,
        'chat_type': kind,
        'user_id': 'u' + chat,
        'user_name': 'Khách',
        'message_id': '',
        'account_id': 'acc1',
        'platform': 'telegram',
        '_kenh': 'telegram',
        **extra,
    }


def pick(cid, value, owner=None):
    return conv.set_chat_reply_when(cid, value, bot_id if owner is None else owner)


def own_pick(cid):
    return conv.chat_reply_when(conv.chi_tiet(cid))


def effective(cfg, chat, **extra):
    return rt.apply_chat_reply_when(cfg, meta(chat, **extra))


def silence(cfg, chat, **extra):
    return rt._ly_do_im_co_ban(effective(cfg, chat, **extra), meta(chat, **extra))


def bot_says(value):
    chatbot_store.update_bot(bot_id, {'reply_when': value})
    return chatbot_store.get_bot(bot_id)


group_a, group_b, private = incoming('-1001'), incoming('-1002'), incoming('501', 'private')
bot = chatbot_store.get_bot(bot_id)

# ---- 1. storage ----
expect('nothing chosen yet: the group follows the bot', not own_pick(group_a))
expect("choose 'always' for group 1", pick(group_a, 'always'))
saved = own_pick(group_a)
expect(
    '...stored along with the bot it was chosen under',
    saved.get('value') == 'always' and saved.get('bot_id') == bot_id,
    saved,
)
expect(
    '...can be read back by channel key',
    conv.chat_reply_when_of_chat('telegram', 'acc1', '-1001').get('value') == 'always',
)
expect('an unknown value gives control back', pick(group_a, 'loud') and not own_pick(group_a))
pick(group_a, 'always')
expect('a conversation that does not exist', not pick(999999, 'always'))

# ---- 2. apply ----
applied = effective(bot, '-1001')
expect(
    'group 1 runs on its own choice',
    applied.get('reply_when') == 'always' and applied.get('_bot_reply_when') == 'mention',
    applied.get('reply_when'),
)
expect(
    '...on a copy, leaving the bot record alone',
    bot.get('reply_when') == 'mention' and '_bot_reply_when' not in bot,
)
expect("group 2 stays on the bot's setting", effective(bot, '-1002') is bot)
expect('a private chat never picks up a group choice', effective(bot, '501', kind='private') is bot)
expect(
    'a second apply keeps what the first set',
    rt.apply_chat_reply_when(dict(applied, reply_when='auto'), meta('-1001'))['reply_when']
    == 'auto',
)
expect(
    'the conversation row can be read as well',
    rt.chat_reply_when(bot, conv=conv.chi_tiet(group_a)) == 'always',
)
pick(group_b, 'auto', 'bot_other')
expect('a choice made under another bot is not applied', effective(bot, '-1002') is bot)
pick(group_b, '')
expect(
    'choosing what the bot already has changes nothing',
    pick(group_b, 'mention') and effective(bot, '-1002') is bot,
)
pick(group_b, '')

# ---- 3. the gate ----
expect("group 1 on 'always': an unaddressed message gets through", silence(bot, '-1001') == '')
expect(
    "group 2 with the bot on 'mention': that message stays quiet",
    silence(bot, '-1002') == 'khong_goi_ten',
)
bot = bot_says('always')
pick(group_b, 'mention')
expect(
    "the other way: bot on 'always', group 2 on 'mention' stays quiet when not addressed",
    silence(bot, '-1002') == 'khong_goi_ten',
)
expect('...yet still answers when called by name', silence(bot, '-1002', mentioned=True) == '')
precheck = rt._make_precheck_fn(bot_id)
expect(
    'the channel precheck uses the choice (group 2 quiet)',
    precheck('ai biết không', meta('-1002')) == {},
)
expect('...and lets group 1 pass', precheck('ai biết không', meta('-1001')) is None)
expect(
    "open questions follow an 'auto' choice on a group",
    pick(group_b, 'auto')
    and rt._tracks_questions(bot, meta('-1002'))
    and not rt._tracks_questions(bot, meta('-1001')),
)
bot = bot_says('mention')
pick(group_b, '')

# ---- 4. route and list ----
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

http = TestClient(main.app)


def post_pick(cid, value):
    return http.post(f'/conversations/{cid}/reply-when', data={'value': value})


body = post_pick(group_b, 'auto').json()
row = body.get('conversation') or {}
expect(
    "route: group 2 set to 'auto'",
    body.get('ok')
    and row.get('reply_when') == 'auto'
    and row.get('reply_when_own') == 'auto'
    and row.get('reply_when_bot') == 'mention',
    body,
)
expect(
    '...while the bot itself stays as it was',
    chatbot_store.get_bot(bot_id).get('reply_when') == 'mention',
)
listed = {
    item['id']: item for item in http.get('/conversations?limit=50').json().get('items') or []
}
first = listed.get(group_a, {})
expect(
    'list: group 1 shows the choice it made',
    first.get('reply_when') == 'always' and first.get('reply_when_own') == 'always',
    listed.get(group_a),
)
expect(
    "list: a group without a choice shows the bot's",
    not listed.get(group_b, {}).get('reply_when_own') or listed[group_b]['reply_when'] == 'auto',
)
body = post_pick(group_b, '').json()
expect(
    'route: blank gives control back to the bot',
    body.get('ok')
    and body['conversation'].get('reply_when_own') == ''
    and body['conversation'].get('reply_when') == 'mention',
    body,
)
expect('route: an unknown value is rejected', post_pick(group_b, 'loud').status_code == 400)
reply = post_pick(private, 'always')
expect(
    'route: a private chat is rejected',
    reply.status_code == 400 and reply.json().get('code') == 'not_group',
)
expect('route: a conversation that does not exist', post_pick(999999, 'auto').status_code == 404)

# ---- 5. wiring ----
runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
expect(
    'the live turn goes through the choice',
    'cfg = apply_chat_reply_when(cfg, meta)\n        ceiling = channel_ceiling' in runtime_src,
)
expect(
    "the inbox 'Reply for me' goes through it",
    'cfg = apply_chat_reply_when(\n        apply_chat_partner(chatbot_store.ap_ngoai_le(cfg, meta), meta), meta\n    )'
    in runtime_src,
)
expect(
    'both judge hooks go through it',
    runtime_src.count('apply_chat_reply_when(chatbot_store.get_bot(self.bot_id), meta)') == 2,
)
zalo_src = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')
expect(
    'Zalo personal reads the mode group by group',
    'self._che_do_nhom()' not in zalo_src and 'chatbot_runtime.apply_chat_reply_when(' in zalo_src,
)
panel_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
expect(
    'panel: the selector saves onto this group',
    "'/conversations/' + targetId + '/reply-when'" in panel_js
    and "conv.reply_when_own || ''" in panel_js,
)
expect("panel: it no longer rewrites the bot's reply_when", 'patch.reply_when' not in panel_js)
for lang in ('vi', 'en'):
    words = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    keys = ('ib.i_when', 'ib.i_when_bot', 'ib.t_when_group', 'ib.t_when_follow')
    expect(f'i18n {lang}: every word the panel uses is there', all(words.get(k) for k in keys))

with open(__file__, encoding='utf-8') as fh:
    expect('this file has no em dash', chr(0x2014) not in fh.read())

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nPASS')
