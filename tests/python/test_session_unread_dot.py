"""The red unread dot in chat history lists.

A chat is unread when Naota replied after the owner last had it open. Only chats read on the
dashboard qualify (web and partner chats); Telegram and bot chats were already read where they
took place.

    python tests/run.py session_unread_dot
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-unread-')
os.environ['NAOTA_STATE_DIR'] = _STATE
os.environ['NAOTA_SESSIONS_DB'] = str(Path(_STATE) / 'conv.db')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-unread-brains-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'

import sessions  # noqa: E402

fails = []
BRAIN = '/b'
PARTNER_CHANNEL = 'agent:nguoi-viet'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        fails.append(name)


def unread_by_id(store, **filters):
    return {row['id']: row['unread'] for row in store.list_sessions(brain=BRAIN, **filters)}


def open_chat(store, channel):
    return store.create_session(brain=BRAIN, engine='cli', channel=channel)


def let_clock_move():
    # Read marks compare timestamps, so the next message must land strictly later.
    time.sleep(0.01)


# ---- Who gets the dot ----
db_path = Path(_STATE) / 'old.db'
store = sessions.SessionStore(db_path)
web_chat = open_chat(store, 'web')
telegram_chat = open_chat(store, 'telegram')
partner_chat = open_chat(store, PARTNER_CHANNEL)
unanswered_chat = open_chat(store, 'web')
for chat in (web_chat, telegram_chat, partner_chat, unanswered_chat):
    store.append_message(chat, 'user', 'xin chào')
store.append_message(unanswered_chat, 'user', 'còn câu nữa')
for chat in (web_chat, telegram_chat, partner_chat):
    store.append_message(chat, 'assistant', 'chào anh')

unread = unread_by_id(store)
check('a reply nobody looked at is unread', unread[web_chat] is True)
check('a telegram chat is never unread on the dashboard', unread[telegram_chat] is False)
check('a chat with no reply yet is not unread', unread[unanswered_chat] is False)
check(
    'partner chat counts too',
    unread_by_id(store, channel=PARTNER_CHANNEL)[partner_chat] is True,
)
check('unread is a real bool in the list', isinstance(unread[web_chat], bool))

# Every partner kind lights the dot. Bot and team chats never do: teams keep their own unread
# count and customer bot chats are read in the bot inbox.
channels = ('workflow:viet-blog', 'coding:naota-app', 'bot:shop', 'team:marketing', 'teammate:an')
chat_by_channel = {channel: open_chat(store, channel) for channel in channels}
for chat in chat_by_channel.values():
    store.append_message(chat, 'user', 'giao việc')
    store.append_message(chat, 'assistant', 'xong rồi')
check(
    'workflow and coding chats count as partner chats',
    store.is_unread(chat_by_channel['workflow:viet-blog']) is True
    and store.is_unread(chat_by_channel['coding:naota-app']) is True,
)
never_dotted = ('bot:shop', 'team:marketing', 'teammate:an')
check(
    'bot and team chats never get the history dot',
    not any(store.is_unread(chat_by_channel[channel]) for channel in never_dotted),
)
for chat in chat_by_channel.values():
    store.mark_read(chat)

# ---- Marking read ----
check('mark_read on an existing chat', store.mark_read(web_chat) is True)
check(
    'read chat loses the dot',
    unread_by_id(store)[web_chat] is False and store.is_unread(web_chat) is False,
)
check('mark_read never moves the mark back', store.mark_read(web_chat, at=1.0) is False)
check(
    'mark_read on an unknown chat is harmless',
    store.mark_read('khong-co') is False and store.is_unread('khong-co') is False,
)

let_clock_move()
store.append_message(web_chat, 'assistant', 'kết quả việc nền')
check('a new reply after reading lights the dot again', store.is_unread(web_chat) is True)
store.append_message(unanswered_chat, 'user', 'câu thứ ba')
check("the owner's own message never lights the dot", store.is_unread(unanswered_chat) is False)

# ---- Upgrade from a store that predates the read table: old chats must not all light up ----
store.mark_read(partner_chat)
store.append_message(partner_chat, 'assistant', 'câu trả lời cũ')
store._conn.execute('DROP TABLE session_read')
store._conn.commit()
upgraded = sessions.SessionStore(db_path)
table_names = {
    row[0] for row in upgraded._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
}
check('migration adds the session_read table', 'session_read' in table_names)
check(
    'chats from before the upgrade count as read',
    not any(unread_by_id(upgraded).values())
    and not any(unread_by_id(upgraded, channel=PARTNER_CHANNEL).values()),
)
let_clock_move()
upgraded.append_message(web_chat, 'assistant', 'tin sau khi nâng cấp')
check('a reply after the upgrade still lights the dot', upgraded.is_unread(web_chat) is True)
upgraded.delete(web_chat)
leftover_marks = upgraded._conn.execute(
    'SELECT COUNT(*) FROM session_read WHERE session_id = ?', (web_chat,)
).fetchone()[0]
check('deleting a chat drops its read mark', leftover_marks == 0)

# The read mark is kept outside the `sessions` table on purpose: the qualified native trial
# context reads an exact column list there, and any new column would make every trial on a web
# chat fail with unsupported_sql_context_schema.
import improvement_trial_sql_context as SQLCTX  # noqa: E402

raw_db = sqlite3.connect(str(db_path))
raw_db.row_factory = sqlite3.Row
try:
    SQLCTX._schema(raw_db, 'sessions', SQLCTX._SESSION_FIELDS, SQLCTX._SESSION_COLUMNS)
    check('sessions keeps the column list the trial context accepts', True)
except ValueError as error:
    check('sessions keeps the column list the trial context accepts (%s)' % error, False)
finally:
    raw_db.close()

# ---- Route: POST /sessions/{id}/read clears the dot and tells other tabs only on a change ----
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

app_store = main.get_store()
answered_chat = app_store.create_session(brain=BRAIN, engine='cli', channel='web')
app_store.append_message(answered_chat, 'user', 'hỏi')
app_store.append_message(answered_chat, 'assistant', 'đáp')
broadcasts = []
real_publish = main._CHAT_RUNTIME.publish


async def record_broadcast(event):
    broadcasts.append(event)


main._CHAT_RUNTIME.publish = record_broadcast
try:
    client = TestClient(main.app)
    read_url = '/sessions/' + answered_chat + '/read'
    response = client.post(read_url)
    check(
        'route answers was_unread',
        response.status_code == 200 and response.json() == {'ok': True, 'was_unread': True},
    )
    check('route marks it read', app_store.is_unread(answered_chat) is False)
    check(
        'route broadcasts session_read once',
        broadcasts == [{'type': 'session_read', 'session_id': answered_chat}],
    )
    response = client.post(read_url)
    check(
        'second call is quiet',
        response.json()['was_unread'] is False and len(broadcasts) == 1,
    )
    listing = client.get('/sessions', params={'brain': BRAIN}).json()
    rows = [row for row in listing['sessions'] if row['id'] == answered_chat]
    check('GET /sessions carries the unread field', rows and rows[0]['unread'] is False)
finally:
    main._CHAT_RUNTIME.publish = real_publish

print('\nFAIL:' if fails else '\nOK - session_unread_dot', fails or '')
sys.exit(1 if fails else 0)
