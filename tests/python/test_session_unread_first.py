"""The history column puts unread chats first (2026-11-19).

Owner: "những tin chấm đỏ mà chưa đọc em sắp xếp kéo lên trên đầu giúp anh nếu không sẽ rất khó tìm
những tin chưa đọc". The history column calls GET /sessions with unread_first=1: pinned chats keep
the top, every unread chat follows, then the rest newest first. An unread chat too old for the
first page is still pulled onto it. Callers that do not ask for this (the "latest chat to continue"
lookup with limit=1) keep the plain newest-first order.

    python tests/run.py session_unread_first
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-unread-first-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'conv.db')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-unread-first-brains-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'

import sessions  # noqa: E402

failed_names = []


def check(name, passed, detail=''):
    note = '  ' + str(detail) if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + name + note)
    if not passed:
        failed_names.append(name)


def add_chat(store, brain, title=None, read=False, answered=True):
    """One web chat with a question (and usually an answer); `read` clears its red dot."""
    extra = {'title': title} if title is not None else {}
    chat_id = store.create_session(brain=brain, engine='cli', channel='web', **extra)
    store.append_message(chat_id, 'user', 'hỏi')
    if answered:
        store.append_message(chat_id, 'assistant', 'đáp')
    if read:
        store.mark_read(chat_id)
    time.sleep(0.01)  # keep timestamps strictly increasing
    return chat_id


# Part 1: ordering in the store itself. Chats are created oldest first.
history = sessions.SessionStore(Path(STATE_DIR) / 'store.db')
old_unread = add_chat(history, '/b', 'cũ chưa đọc')
pinned_read = add_chat(history, '/b', 'ghim đã đọc', read=True)
for number in range(5):
    add_chat(history, '/b', 'đã đọc %d' % number, read=True)
mid_unread = add_chat(history, '/b', 'giữa chưa đọc')
newest_read = add_chat(history, '/b', 'mới nhất đã đọc', read=True)
history.set_pinned(pinned_read, True)


def listed_ids(**options):
    return [row['id'] for row in history.list_sessions(brain='/b', **options)]


by_date = listed_ids()
check(
    'by default the newest chat comes right after the pinned one',
    by_date[:2] == [pinned_read, newest_read],
    by_date[:3],
)

unread_order = listed_ids(unread_first=True)
check('pinned chats stay on top', unread_order[0] == pinned_read)
check(
    'unread chats come next, newest first',
    unread_order[1:3] == [mid_unread, old_unread],
    unread_order[:4],
)
check('read chats follow, newest first', unread_order[3] == newest_read)
check('the order holds every chat once', sorted(unread_order) == sorted(by_date))

first_page = listed_ids(unread_first=True, limit=3)
check(
    'an old unread chat makes the first page',
    old_unread in first_page and mid_unread in first_page,
    first_page,
)
check('without unread_first it would not', old_unread not in listed_ids(limit=3))

history.mark_read(mid_unread)
after_reading = listed_ids(unread_first=True)
check(
    'a chat read meanwhile drops back to its date place',
    after_reading[1] == old_unread and after_reading.index(mid_unread) > 2,
    after_reading,
)

history.set_pinned(old_unread, True)
with_two_pins = listed_ids(unread_first=True)
check(
    'an unread pinned chat stays in the pinned group',
    set(with_two_pins[:2]) == {pinned_read, old_unread},
    with_two_pins,
)

# Part 2: the HTTP route forwards the flag, and the history column always sends it.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

app_store = main.get_store()
unread_chat = add_chat(app_store, '/r')
read_chat = add_chat(app_store, '/r', read=True)
client = TestClient(main.app)


def route_ids(**params):
    rows = client.get('/sessions', params={'brain': '/r', **params}).json()['sessions']
    return [row['id'] for row in rows]


check(
    'GET /sessions?unread_first=1 puts the unread chat first',
    route_ids(unread_first=1)[:2] == [unread_chat, read_chat],
)
check('GET /sessions without it keeps the newest chat first', route_ids(limit=1) == [read_chat])

sessions_ui = (Path(ROOT) / 'dashboard' / 'sessions-ui.js').read_text(encoding='utf-8')
check('the history column asks for unread_first', '&unread_first=1' in sessions_ui)
check(
    'the history column labels the group with the unread text',
    "isUnreadRow(chat)\n\t\t\t\t\t? window.t('sess.unread')" in sessions_ui,
)

print('\nFAIL:' if failed_names else '\nOK - session_unread_first', failed_names or '')
sys.exit(1 if failed_names else 0)
