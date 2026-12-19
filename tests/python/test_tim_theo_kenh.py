"""The search box in a teammate's history column must only find THAT teammate's chats.

    python tests/run.py tim_theo_kenh

The history column on the teammates page reuses the chat page module (dashboard/sessions-ui.js)
with a channel filter. The list itself already went through `/sessions?channel=`, but the SEARCH
box called `/sessions/search`, which scanned the whole brain. Typing one word there could surface
a chat between the user and the main brain, and clicking it threw you out of the assistant you
had open.
"""

from _paths import SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-timkenh-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'conv.db')

import sessions  # noqa: E402

QUERY = 'ngân sách'
BRAIN = 'b'

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


store = sessions.SessionStore(str(Path(STATE_DIR) / 'kho.db'))
chat_ids = {}
for channel in ('web', 'agent:nguoi-viet', 'agent:ke-toan', 'workflow:ban-tin'):
    chat_ids[channel] = store.create_session(brain=BRAIN, channel=channel)
    # Every chat holds the same words, so only the channel filter can tell them apart.
    store.append_message(chat_ids[channel], 'user', 'ngân sách quảng cáo tháng này')


def found_ids(channel=None):
    if channel is None:
        rows = store.search(QUERY, brain=BRAIN)
    else:
        rows = store.search(QUERY, brain=BRAIN, channel=channel)
    return {row['session_id'] for row in rows}


writer_hits = found_ids('agent:nguoi-viet')
check(
    'without a channel the whole brain is searched, as before',
    found_ids() == set(chat_ids.values()),
)
check(
    "with a channel ONLY that teammate's chats come back",
    writer_hits == {chat_ids['agent:nguoi-viet']},
)
check(
    "no other assistant's chat slips through",
    chat_ids['agent:ke-toan'] not in writer_hits
    and chat_ids['workflow:ban-tin'] not in writer_hits,
)
check(
    'a workflow channel filters correctly too',
    found_ids('workflow:ban-tin') == {chat_ids['workflow:ban-tin']},
)
check(
    'a channel that does not exist returns nothing',
    store.search(QUERY, brain=BRAIN, channel='agent:khong-co-ai') == [],
)
# An empty string means "no filter", not "filter on the empty channel": the endpoint passes
# Query("") down, and a literal `s.channel = ''` would match no row at all.
check('an empty string means no filter', len(store.search(QUERY, brain=BRAIN, channel='')) == 4)
check('blank spaces also mean no filter', len(store.search(QUERY, brain=BRAIN, channel='  ')) == 4)

store.close()
if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - tim theo kenh')
