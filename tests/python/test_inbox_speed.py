"""Keeping the Chatbot page fast on a large inbox.

The owner's complaint: "trang chatbot, hội thoại, bot và thống kê load rất lâu".

  1. The messages table carries both time indexes that every count by time leans on ("messages
     today" on the inbox and on each bot card, refreshed every 5 seconds, and the Stats tab),
     so none of those counts scans the full table.
  2. "New chats" on the Stats tab keeps its meaning: a private chat whose first message falls
     inside the period.
  3. Stats tab cache: a finished period is counted once, the current period is recounted after
     its short cache expires, and deleting a chat empties the cache.
  4. The inbox requests channel accounts and the conversation list together, not in sequence.

    python tests/python/test_inbox_speed.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-inbox-speed-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL inbox store sits outside the temp folder: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

# 1. The time indexes.
db = conversations._conn()
index_sql = {
    name: sql
    for _kind, name, sql in db.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type='index'"
    ).fetchall()
}
time_index = str(index_sql.get('ix_msg_time'))
chat_time_index = str(index_sql.get('ix_msg_conv_time'))
check(
    'there is an index on message time',
    'ix_msg_time' in index_sql and 'created_at' in time_index,
    index_sql.keys(),
)
check(
    'there is an index on chat then message time',
    'ix_msg_conv_time' in index_sql
    and 'conversation_id' in chat_time_index
    and 'created_at' in chat_time_index,
)
plan_rows = db.execute(
    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages m WHERE m.created_at>=? AND m.sender_type='customer'",
    (0,),
).fetchall()
query_plan = ' '.join(str(step[-1]) for step in plan_rows)
check(
    'counting messages from a moment on goes through the index instead of a full scan',
    'ix_msg_time' in query_plan,
    query_plan,
)

# 2. What counts as a new chat.
DAY = 86400
START = time.time() - 40 * DAY


def store(chat, sender, ts, chat_type='private', text='hi'):
    conversations.ghi_su_kien(
        {
            'channel': 'telegram',
            'account_id': 'acc1',
            'external_chat_id': chat,
            'chat_type': chat_type,
            'sender_type': sender,
            'sender_id': 'k' + chat,
            'sender_name': 'Khách',
            'text': text,
            'created_at': ts,
        }
    )


store('old', 'customer', START + 1 * DAY)  # first wrote well before the period
store('old', 'customer', START + 31 * DAY)
store('new', 'customer', START + 31 * DAY)  # first message lands inside the period
store('new', 'ai', START + 31 * DAY + 60)
store('grp', 'customer', START + 31 * DAY, chat_type='group')  # groups never count as new chats
store('late', 'customer', START + 35 * DAY)  # first message comes after the period
since = START + 30 * DAY
until = START + 33 * DAY
period = conversations.insights(since, until)
check(
    'only a private chat that starts in the period is new, not an older chat or a group',
    period['new_chats'] == 1,
    period['new_chats'],
)
check(
    'the period counts the customer messages inside it',
    period['customer'] == 3 and period['ai'] == 1,
    (period['customer'], period['ai']),
)
check(
    'the A.I. reply makes one 60-second wait',
    period['waits'] == 1 and period['wait_avg'] == 60.0,
    (period['waits'], period['wait_avg']),
)
check(
    'filtering by account leaves only that account',
    conversations.insights(since, until, 'telegram:other')['customer'] == 0,
)

# 3. The Stats tab cache.
cached = conversations.insights_cached
conversations._insights_cache.clear()
now = START + 40 * DAY
finished = cached(since, until, now=now)
store('new2', 'customer', START + 32 * DAY)  # say, history imported into a finished period
check(
    'a finished period is counted once and then reused',
    cached(since, until, now=now)['customer'] == finished['customer'],
)
check(
    'every read from the cache is a separate copy',
    cached(since, until, now=now) is not cached(since, until, now=now),
)

current_since = START + 34 * DAY
current = cached(current_since, now, now=now)
store('late', 'customer', START + 36 * DAY)
check(
    'the current period is reused for a few seconds',
    cached(current_since, now + 5, now=now + 5)['customer'] == current['customer'],
)
expired = now + conversations.INSIGHTS_KEEP_OPEN + 1
check(
    'after that it is recounted and includes the new message',
    cached(current_since, expired, now=expired)['customer'] == current['customer'] + 1,
)

imported_chat = conversations.conversation_id_of('telegram', 'acc1', 'new2')
conversations.delete_conversation(imported_chat)
check('deleting a chat empties the cache', not conversations._insights_cache)
check(
    'and the finished period is correct again',
    cached(since, until, now=now)['customer'] == finished['customer'],
)

for offset in range(conversations.INSIGHTS_CACHE_MAX + 5):
    cached(START + offset, START + offset + 1, now=now)
check(
    'the cache never grows past its limit',
    len(conversations._insights_cache) <= conversations.INSIGHTS_CACHE_MAX,
    len(conversations._insights_cache),
)

# 4. The inbox makes its requests in parallel.
dashboard_js = (Path(ROOT) / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
render_inbox = dashboard_js[
    dashboard_js.index('function renderInbox(') : dashboard_js.index('function filterState(')
]
waits_for_accounts = re.search(
    r'\.then\(function \(\) \{\s*paintHead\(\);\s*load\(\);', render_inbox
)
check(
    'the inbox asks for the list without waiting on the accounts first',
    'load(false, accountsReady)' in render_inbox and waits_for_accounts is None,
)

# The routes keep answering.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
first_page = client.get('/conversations?limit=40')
payload = first_page.json()
expected_keys = ('facets', 'stats', 'who_counts', 'tags', 'channels', 'phone_lookup')
check(
    'GET /conversations still returns the list along with its counts',
    first_page.status_code == 200
    and payload.get('ok')
    and isinstance(payload.get('items'), list)
    and all(key in payload for key in expected_keys),
    payload,
)
check(
    'every row has a name and its flags',
    all('bot_name' in item and 'need_reply' in item and 'who' in item for item in payload['items']),
)
next_page = client.get('/conversations?limit=1&offset=1')
check(
    'later pages carry the rows and nothing else',
    next_page.status_code == 200 and set(next_page.json()) == {'ok', 'items'},
    next_page.json().keys(),
)
insights_page = client.get('/conversations/insights?days=7')
check(
    'GET /conversations/insights still answers',
    insights_page.status_code == 200
    and insights_page.json().get('ok')
    and 'before' in insights_page.json(),
    insights_page.text[:200],
)

print('\n' + ('ALL OK' if not failures else f'{len(failures)} FAILED: {failures}'))
sys.exit(1 if failures else 0)
