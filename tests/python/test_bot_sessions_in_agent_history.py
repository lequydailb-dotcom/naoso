"""Chats handled by a dedicated bot belong to its Agent's history, not to the main Chat list.

    python tests/run.py bot_sessions_in_agent_history      (offline)

The request: the customer conversations that used to show up under Chat should appear as replies
inside the history of the Agent the chatbot is linked to. A bot session uses the channel
`bot:<name>`; until this change only the teammate channels (`agent:`, `workflow:`, `coding:`) were
left out of the Chat history, so bot sessions leaked in.

What is guarded:
  1. CHAT no longer lists bot sessions, and still lists ordinary chats.
  2. An AGENT'S HISTORY lists the sessions of every bot that uses that Agent, plus the owner's own
     chats with it, and never the sessions of a bot built on another Agent.
  3. The search box in the Agent history follows the same rule (it stays inside the open assistant).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-botsess-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'  # same reason as test_workflow_runs_api.py
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_store  # noqa: E402
import sessions  # noqa: E402

failures = []


def check(label, passed, detail=''):
    extra = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + extra)
    if not passed:
        failures.append(label)


def session_ids(rows):
    return {row['id'] for row in rows}


def bot_channels(channels):
    return [ch for ch in channels if ch.startswith('bot:')]


def bot_channel_of(bot_id):
    return 'bot:' + chatbot_store.get_bot(bot_id)['slug']


# A private store with one session per kind of channel.
store = sessions.SessionStore(Path(tempfile.mkdtemp(prefix='sess-')) / 's.db')


def new_session(channel, title):
    return store.create_session(brain='brain', engine='cli', title=title, channel=channel)


web_chat = new_session('web', 'chat thường của chủ')
telegram_chat = new_session('telegram', 'chat telegram')
owner_with_lan = new_session('agent:lan', 'chủ chat với Lan')
bot_an_chat = new_session('bot:naota-an', 'khách nhắn Naota An')
bot_mai_chat = new_session('bot:nhi-mai', 'khách nhắn Nhi Mai')
workflow_run = new_session('workflow:viet-bai', 'chạy quy trình')
coding_run = new_session('coding:repo', 'coding')

FIRST_MESSAGES = {
    web_chat: 'đổi bộ não ở đâu',
    owner_with_lan: 'đổi bộ não giúp mình',
    bot_an_chat: 'khách hỏi đổi bộ não thế nào',
    bot_mai_chat: 'khách hỏi đổi bộ não của Nhi Mai',
}
for sid, text in FIRST_MESSAGES.items():
    store.append_message(sid, 'user', text)


def listed(**filters):
    return session_ids(store.list_sessions(limit=50, brain=['brain'], **filters))


def found(**filters):
    return {row['session_id'] for row in store.search('đổi bộ não', brain=['brain'], **filters)}


# 1. The Chat list.
chat_list = listed()
check(
    'Chat still lists plain and Telegram chats', {web_chat, telegram_chat} <= chat_list, chat_list
)
check('Chat does NOT list bot sessions', not ({bot_an_chat, bot_mai_chat} & chat_list), chat_list)
check(
    'Chat still hides teammate channels (as before)',
    not ({owner_with_lan, workflow_run, coding_run} & chat_list),
)
check(
    "the self-learning pass (channel='*') still sees every session, bots included",
    {web_chat, owner_with_lan, bot_an_chat, bot_mai_chat, workflow_run, coding_run}
    <= listed(channel='*'),
)

# 2. The Agent history.
lan_history = listed(channel='agent:lan', also_channels=['bot:naota-an'])
check(
    "the Agent history holds the owner's chat and the sessions of that Agent's bot",
    lan_history == {owner_with_lan, bot_an_chat},
    lan_history,
)
check('a bot built on ANOTHER Agent stays out', bot_mai_chat not in lan_history)
check(
    'without extra channels nothing changes (owner chat only)',
    listed(channel='agent:lan') == {owner_with_lan},
)
both_bots = listed(channel='agent:lan', also_channels=['bot:naota-an', 'bot:nhi-mai'])
check(
    'several bots on one Agent all show up',
    both_bots == {owner_with_lan, bot_an_chat, bot_mai_chat},
    both_bots,
)

# 3. Search.
hits = found(channel='agent:lan', also_channels=['bot:naota-an'])
check(
    "searching the Agent history finds the owner's session and that Agent's bot",
    hits == {owner_with_lan, bot_an_chat},
    hits,
)
hits = found(channel='agent:lan')
check('searching without extra channels is unchanged', hits == {owner_with_lan}, hits)
hits = found()
check(
    'searching from Chat still covers every channel (old behaviour kept)',
    {web_chat, owner_with_lan, bot_an_chat, bot_mai_chat} <= hits,
    hits,
)

# 4. How the endpoint maps an Agent to its bot channels.
import main  # noqa: E402


def history_channels(brain, channel):
    return main._agent_history_channels(brain, channel)


def admin_channels_for(slug):
    return [f'{ch}@{slug}' for ch in main.OWNER_TURN_CHANNELS]


an_bot, an_error = chatbot_store.create_bot(
    {'name': 'Naota An', 'agent_slug': 'lan', 'brain': 'brain'}
)
mai_bot, mai_error = chatbot_store.create_bot(
    {'name': 'Nhi Mai', 'agent_slug': 'hoa', 'brain': 'brain'}
)
check(
    '(setup) two bots on two different Agents',
    an_bot and mai_bot and not an_error and not mai_error,
    (an_error, mai_error),
)
lan_channels = history_channels('brain', 'agent:lan')
an_slug = chatbot_store.get_bot(an_bot)['slug']
check(
    "the Agent lan's bot channel is exactly that bot's session channel (bot:<slug>)",
    bot_channels(lan_channels) == ['bot:' + an_slug],
    lan_channels,
)
# Owner chats from admin channels that were routed to the agent join as `<channel>@<slug>`.
check(
    "agent history also holds the owner's admin chats routed to it",
    [ch for ch in lan_channels if not ch.startswith('bot:')] == admin_channels_for('lan'),
    lan_channels,
)
check(
    'an Agent with no bot adds no bot channel (only the admin channels that call it)',
    history_channels('brain', 'agent:khong-ai-dung') == admin_channels_for('khong-ai-dung'),
)
check(
    'a channel that is not agent: merges nothing',
    history_channels('brain', 'workflow:viet-bai') == []
    and history_channels('brain', '') == []
    and history_channels('brain', None) == [],
)

# This needs a REAL second brain folder: a name with no folder behind it runs, and stores its
# chats, in the default brain (covered further down).
SEPARATE_BRAIN = tempfile.mkdtemp(prefix='brain-rieng-')
separate_bot, separate_error = chatbot_store.create_bot(
    {'name': 'Bot Brain Riêng', 'agent_slug': 'lan', 'brain': SEPARATE_BRAIN}
)
check(
    '(setup) a bot on the same Agent but in a SEPARATE brain',
    separate_bot and not separate_error,
    separate_error,
)
lan_channels = history_channels('brain', 'agent:lan')
check(
    "a bot in another brain does not leak into the open brain's history",
    bot_channels(lan_channels) == ['bot:' + an_slug],
    lan_channels,
)
separate_channels = history_channels(SEPARATE_BRAIN, 'agent:lan')
check(
    "and the separate brain's history has its own bot channel",
    bot_channel_of(separate_bot) in separate_channels,
    separate_channels,
)

# Fix from 2026-11-20 (the owner found a bot's Telegram chats missing from its agent's history):
# bots are matched by the brain their chats are STORED under (`_brain_key`, which is what
# `_tg_answer` writes), not by the literal string in the bot record. Every brain below is the
# default brain written differently, so those chats live in the default brain and must appear there.
default_dir = str(main._default_brain_dir())
DEFAULT_BRAIN_SPELLINGS = (
    ('Bot Duong Dan', default_dir),
    ('Bot Gach Cuoi', default_dir.rstrip('/') + '/'),
    ('Bot Duong Cu', '/khong-con/thu-muc-brain-cu'),
)
spelled_channels = {}
for bot_name, brain_value in DEFAULT_BRAIN_SPELLINGS:
    new_id, _error = chatbot_store.create_bot(
        {'name': bot_name, 'agent_slug': 'lan', 'brain': brain_value}
    )
    spelled_channels[bot_name] = bot_channel_of(new_id)
lan_channels = history_channels('brain', 'agent:lan')
for bot_name, channel in spelled_channels.items():
    check(
        f'a bot storing the default brain spelled differently ({bot_name}) still joins the Agent history',
        channel in lan_channels,
        lan_channels,
    )
check(
    'a REAL separate brain still stays out',
    bot_channel_of(separate_bot) not in lan_channels,
    lan_channels,
)

import unicodedata  # noqa: E402

accented_slug = 'tro-ly-hồng'
nfd_bot, nfd_error = chatbot_store.create_bot(
    {
        'name': 'Bot Hong',
        'agent_slug': unicodedata.normalize('NFD', accented_slug),
        'brain': 'brain',
    }
)
nfc_channels = history_channels('brain', 'agent:' + unicodedata.normalize('NFC', accented_slug))
check(
    'accented Agent names: NFD (macOS file names) and NFC still match',
    nfd_bot and bot_channel_of(nfd_bot) in nfc_channels,
    (nfd_error, nfc_channels),
)

# 5. Over HTTP, merging bot sessions is OPT-IN. When the teammate page picks "the latest session to
#    continue" (limit=1), a customer session mixed in would send the owner's next message into it.
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
app_store = main.get_store()


def fetch(path, result_key, **params):
    return client.get(path, params=params).json()[result_key]


owner_latest = app_store.create_session(
    brain='brain', engine='cli', title='chủ chat với Lan', channel='agent:lan'
)
app_store.append_message(owner_latest, 'user', 'đổi bộ não giúp mình')
bot_latest = app_store.create_session(
    brain='brain', engine='cli', title='khách nhắn Naota An', channel='bot:' + an_slug
)
app_store.append_message(bot_latest, 'user', 'khách hỏi đổi bộ não')

rows = fetch('/sessions', 'sessions', brain='brain', channel='agent:lan', limit=1)
check(
    "default (picking a session to continue): ONLY the Agent's own session, even if a bot one is newer",
    [row['id'] for row in rows] == [owner_latest],
    rows,
)
rows = fetch('/sessions', 'sessions', brain='brain', channel='agent:lan', limit=20, bots=1)
check(
    "bots=1 (history column): that Agent's bot sessions are merged in",
    {row['id'] for row in rows} == {owner_latest, bot_latest},
    [row['id'] for row in rows],
)
rows = fetch('/sessions', 'sessions', brain='brain', limit=50)
check('the Chat list over HTTP has no bot session', bot_latest not in {row['id'] for row in rows})
rows = fetch('/sessions/search', 'results', q='đổi bộ não', brain='brain', channel='agent:lan')
check(
    "default search: only the Agent's sessions",
    {row['session_id'] for row in rows} == {owner_latest},
    rows,
)
rows = fetch(
    '/sessions/search', 'results', q='đổi bộ não', brain='brain', channel='agent:lan', bots=1
)
check(
    'search with bots=1: bot sessions merged in',
    {row['session_id'] for row in rows} == {owner_latest, bot_latest},
    rows,
)

# 6. The UI: a Bot badge in the Agent history.
sessions_js = (ROOT / 'dashboard' / 'sessions-ui.js').read_text(encoding='utf-8')
check(
    'UI: bot sessions in the Agent history carry the sess.bot_badge label',
    "if (channelFilter && channelId.startsWith('bot:')) return window.t('sess.bot_badge');"
    in sessions_js,
)
# A single helper, channelParams, builds the channel part of the list, the search and the project
# counts of the history column, so those three always agree on what an Agent's history contains.
helper_body = sessions_js[sessions_js.index('function channelParams()') :]
helper_body = helper_body[: helper_body.index('\n\t}\n')]
check(
    "UI: only the Agent's history column and search box ask for merged bot sessions (bots=1)",
    sessions_js.count("'&bots=1'") == 1
    and "'&bots=1'" in helper_body
    and "channelFilter.startsWith('agent:')" in helper_body
    # one definition plus the list, the search, /projects and the chip's fallback load
    and sessions_js.count('channelParams()') == 5,
)
workspace_js = (ROOT / 'dashboard' / 'workspace.js').read_text(encoding='utf-8')
check(
    'the teammate page picking a session to continue does NOT ask for bot sessions',
    '&limit=1' in workspace_js and 'bots=' not in workspace_js,
)
import json  # noqa: E402

for lang in ('vi', 'en'):
    words = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(f'i18n {lang} has sess.bot_badge', bool(words.get('sess.bot_badge')))

# 7. A bot session in a GROUP is titled with the GROUP name; a history full of
#    "[Person] @Naota An ..." previews is hard to read.
group_session = app_store.create_session(
    brain='brain', engine='cli', title='', channel='bot:' + an_slug
)
app_store.append_message(group_session, 'user', '[Hoàng Ngọc Vương] @Naota An hầy')
listed_group = next(
    row
    for row in app_store.list_sessions(limit=50, brain=['brain'], channel='*')
    if row['id'] == group_session
)
check(
    '(setup) an unnamed group session currently shows its first message',
    listed_group['preview'].startswith('[Hoàng Ngọc Vương]'),
)
name_group = app_store.name_group_session


def title_of(sid):
    return app_store.get_session(sid)['title']


check(
    'the session is named after the group',
    name_group(group_session, '  Lớp   NAOTA ') is True and title_of(group_session) == 'Lớp NAOTA',
    app_store.get_session(group_session),
)
check(
    'an existing title is NOT overwritten (including one the owner set)',
    name_group(group_session, 'Nhóm khác') is False and title_of(group_session) == 'Lớp NAOTA',
)
later_group = app_store.create_session(
    brain='brain', engine='cli', title='', channel='bot:' + an_slug
)
check(
    'a group with no title yet: nothing is set, a later turn can still name it',
    name_group(later_group, '') is False
    and name_group(later_group, None) is False
    and name_group(later_group, '   ') is False
    and not (title_of(later_group) or ''),
)
check(
    'once a later turn knows the group name it is set', name_group(later_group, 'Nhóm mới') is True
)
check('a missing session does not crash', name_group('khong-co', 'Nhóm') is False)
check(
    'a long name is cut to 80 characters',
    name_group(
        app_store.create_session(brain='brain', engine='cli', title='', channel='bot:x'), 'N' * 300
    )
    is True,
)
main_code = (SERVER / 'main.py').read_text(encoding='utf-8')
answer_start = main_code.index('async def _tg_answer(')
answer_head = main_code[answer_start : answer_start + 12000]
check(
    'the _tg_answer shell names bot sessions after the group, only for bots and group messages',
    'if bot and chatbot_runtime._rp_is_group(meta):' in answer_head
    and 'name_group_session(conv_sid' in answer_head,
)
import chatbot_runtime  # noqa: E402

is_group = chatbot_runtime._rp_is_group
check(
    "only group messages rename the session: a customer's private chat keeps its first message",
    is_group({'chat_type': 'group'}) is True
    and is_group({'chat_type': 'private'}) is False
    and is_group({}) is False,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
