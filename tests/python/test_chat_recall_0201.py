"""Chat recall: a turn gets a few relevant lines from the owner's other chats placed in front of it.

    python tests/run.py chat_recall

Only the owner's own chats in the same brain may feed recall. Team rooms, customer chatbot chats,
other brains and the chat being answered are all left out, and recall must never break a turn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-recall-')

import chat_recall  # noqa: E402
import sessions  # noqa: E402

failures = []
TOPIC = 'landing page nước mắm Phan Thiết'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


store = sessions.SessionStore(Path(tempfile.mkdtemp()) / 's.sqlite3')


def seed_chat(brain, channel, title, *messages):
    """Create a session and append (role, text) pairs to it; returns the session id."""
    session_id = store.create_session(brain=brain, channel=channel, title=title)
    for role, text in messages:
        store.append_message(session_id, role, text)
    return session_id


# Created in this order on purpose: the earlier owner chat, then every kind that must be skipped,
# and last the chat the owner is typing in now.
earlier = seed_chat(
    'shop',
    'web',
    'Landing nước mắm',
    ('user', 'Làm landing page nước mắm Phan Thiết, màu cam, nút đặt hàng Zalo'),
    ('assistant', 'Đã dựng landing page nước mắm Phan Thiết với nút đặt hàng qua Zalo.'),
)
team_room = seed_chat(
    'shop', 'team:abc', 'Team', ('user', 'Landing page nước mắm Phan Thiết bản team bí mật')
)
customer_chat = seed_chat(
    'shop',
    'chatbot:xyz',
    'Khách',
    ('user', 'Khách hỏi landing page nước mắm Phan Thiết giá bao nhiêu'),
)
foreign_brain = seed_chat(
    'khac', 'web', 'Khác', ('user', 'landing page nước mắm Phan Thiết ở brain khác')
)
current = seed_chat('shop', 'web', 'Mới')

found = chat_recall.recall(
    store, 'làm tiếp landing page nước mắm hôm trước nhé', brain='shop', current_sid=current
)
found_ids = [hit['session_id'] for hit in found]
check('finds the earlier owner chat', len(found) == 1 and found_ids[0] == earlier)
check(
    'team and chatbot chats never feed recall',
    not any(sid in (team_room, customer_chat) for sid in found_ids),
)
check('other brain not searched', foreign_brain not in found_ids)


# Asking from inside the earlier chat itself: either nothing comes back, or nothing from that chat.
def recall_inside_earlier():
    return chat_recall.recall(store, TOPIC, brain='shop', current_sid=earlier)


check(
    'current chat excluded',
    not recall_inside_earlier()
    or all(hit['session_id'] != earlier for hit in recall_inside_earlier()),
)
check(
    'short message gets nothing',
    chat_recall.recall(store, 'ok nhé', brain='shop', current_sid=current) == [],
)

block = chat_recall.block(found)
check(
    'block fenced and labelled as data',
    block.startswith('[' + chat_recall.BLOCK_TITLE)
    and 'dữ liệu' in block
    and block.endswith(']\n\n'),
)
check('excerpt markers removed', '>>>' not in block and '<<<' not in block)
check('empty hits give no block', chat_recall.block([]) == '')

search_terms = chat_recall.terms('Làm giúp nước mắm')
check('terms drop stop words and fold marks', 'nuoc' in search_terms and 'giup' not in search_terms)

owner_channels = ('', 'agent:lan')
other_channels = ('team:1', 'chatbot:1', 'zalo:1')
check(
    'owner channels only',
    all(chat_recall.allowed_channel(ch) for ch in owner_channels)
    and not any(chat_recall.allowed_channel(ch) for ch in other_channels),
)


class LockedStore:
    """A store whose search always fails, as a locked SQLite file would."""

    def search(self, *_args, **_kwargs):
        raise RuntimeError('db locked')


check(
    'a search error never breaks the turn',
    chat_recall.recall(LockedStore(), TOPIC, brain='shop') == [],
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
