"""The chat view loads gradually: opening a conversation fetches only its tail, and
older parts arrive as the user scrolls up.

    python tests/run.py chat_tai_dan

The problem seen: opening a very long chat drew a thousand bubbles at once,
froze for a few seconds, and often stopped half-way up instead of landing on the
latest answer.

Two things are easy to get wrong, and this test guards exactly those:

1. `limit` MUST stay optional. Many other paths in the server still call
   get_messages to build the engine's context; making "last 30 only" the default
   would silently cut Naota's memory mid-conversation with no visible error.

2. The cursor must be the PAIR (ts, id), not the id alone. Messages are shown in
   `ORDER BY ts, id` order, and back-filled messages (bots, background work) get
   a large id but an early timestamp. An id-only cursor would skip messages or
   repeat ones already shown, and both failures are silent.
"""

import _paths  # noqa: F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-taidan-'))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from sessions import get_store  # noqa: E402

fails = []


def check(name, cond, detail='') -> None:
    note = ('  [' + str(detail) + ']') if not cond and detail else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


BRAIN = tempfile.mkdtemp(prefix='naota-brain-taidan-')
store = get_store()
client = TestClient(main.app, base_url='http://127.0.0.1')


def new_conversation(sid):
    store.get_or_create(sid, brain=BRAIN, engine='cli', model='x')
    return sid


def texts(messages):
    return [message['content'] for message in messages]


def page_before(sid, anchor, limit):
    """The page of messages just before `anchor`, using the (ts, id) cursor."""
    return client.get(
        f'/sessions/{sid}/messages',
        params={'limit': limit, 'before_ts': anchor['ts'], 'before_id': anchor['id']},
    ).json()


LONG_CHAT = new_conversation('cuoc-sieu-dai')
for number in range(100):
    role = 'user' if number % 2 == 0 else 'assistant'
    store.append_message(LONG_CHAT, role, f'tin so {number}')

# Part 1: the old shape is unchanged when no limit is given.
full = client.get(f'/sessions/{LONG_CHAT}').json()
check('without limit the WHOLE conversation is returned', len(full.get('messages', [])) == 100)
check('without limit there is no has_more (old shape kept)', 'has_more' not in full)
check(
    "the session store's get_messages still returns everything",
    len(store.get_messages(LONG_CHAT)) == 100,
)

# Part 2: opening a conversation returns only its TAIL.
opened = client.get(f'/sessions/{LONG_CHAT}?limit=30').json()
tail = opened.get('messages', [])
check('limit=30 returns exactly 30 messages', len(tail) == 30)
check(
    'and they are the LAST 30',
    texts(tail)[0] == 'tin so 70' and texts(tail)[-1] == 'tin so 99',
)
check(
    'in forward order (oldest first) so bubbles are drawn in order',
    [message['ts'] for message in tail] == sorted(message['ts'] for message in tail),
)
check('it says there is more above', opened.get('has_more') is True)
check('with the total count for the whole conversation', opened.get('total') == 100)

# Part 3: scrolling up returns the older part.
second_page = page_before(LONG_CHAT, tail[0], 30)
second_messages = second_page.get('messages', [])
check('the next page has exactly 30 messages', len(second_messages) == 30)
check(
    'it joins RIGHT before the previous page, nothing missed or repeated',
    texts(second_messages)[0] == 'tin so 40' and texts(second_messages)[-1] == 'tin so 69',
)
check('there is still more above', second_page.get('has_more') is True)

collected = []
anchor = second_messages[0]
rounds = 0
while rounds < 20:
    rounds += 1
    reply = page_before(LONG_CHAT, anchor, 30)
    older = reply.get('messages', [])
    if not older:
        break
    collected = older + collected
    anchor = older[0]
    if not reply.get('has_more'):
        break
check(
    'scrolling on to the start collects the remaining 40 messages',
    len(collected) == 40,
    len(collected),
)
check(
    'starting at the very first message', texts(collected)[0] == 'tin so 0' if collected else False
)
check('the paging loop stops instead of running forever', rounds < 20, rounds)

# Part 4: timestamps that do NOT grow with the id.
SKEWED_CHAT = new_conversation('cuoc-lech-gio')
store.append_message(SKEWED_CHAT, 'user', 'A')
store.append_message(SKEWED_CHAT, 'assistant', 'B')
# Insert directly a message with the LARGEST id but the EARLIEST timestamp.
with store._lock:
    store._conn.execute(
        'INSERT INTO messages (session_id, role, content, ts) VALUES (?,?,?,?)',
        (SKEWED_CHAT, 'user', 'Z-som-nhat', 1.0),
    )
    store._conn.commit()
skewed_tail = client.get(f'/sessions/{SKEWED_CHAT}?limit=2').json().get('messages', [])
check(
    'the earliest message is not in the tail even though its id is largest',
    texts(skewed_tail) == ['A', 'B'],
    texts(skewed_tail),
)
skewed_older = page_before(SKEWED_CHAT, skewed_tail[0], 5)
check(
    'scrolling up returns the back-filled message, not one already shown',
    texts(skewed_older.get('messages', [])) == ['Z-som-nhat'],
    texts(skewed_older.get('messages', [])),
)
check('at the start of the conversation has_more is off', skewed_older.get('has_more') is False)

# Part 5: edge cases.
check(
    'a session that does not exist gives 404',
    client.get('/sessions/khong-co-that/messages').status_code == 404,
)
EMPTY_CHAT = new_conversation('cuoc-rong')
empty = client.get(f'/sessions/{EMPTY_CHAT}?limit=30').json()
check(
    'a conversation with no messages: empty and nothing above',
    empty.get('messages') == [] and empty.get('has_more') is False and empty.get('total') == 0,
)
no_cursor = client.get(f'/sessions/{LONG_CHAT}/messages', params={'limit': 3}).json()
check(
    'without a cursor it falls back to the tail instead of failing',
    texts(no_cursor['messages']) == ['tin so 97', 'tin so 98', 'tin so 99'],
)

print('')
if fails:
    print(f'ĐỎ {len(fails)} mục')
    sys.exit(1)
print('Tất cả xanh.')
