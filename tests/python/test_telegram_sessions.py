"""Telegram chats must ROLL OVER to a new stored session instead of growing for ever, and each
session must say which channel it came from.

    python tests/run.py telegram_sessions        (NO network)

Background: Telegram was wired into the session store (`test_luu_luot_chat.py` covers the
SAVING side). That exposed the opposite problem. On the dashboard people press "+ Hội thoại
mới" themselves, so no session runs on and on; on Telegram almost NOBODY types `/reset`, so one
Chat ID tied to one session meant a session that never ended until the server restarted. Opening
it pulled in thousands of messages, because `openStoredSession` in `dashboard/app.js` draws ALL
of `sess.messages` with no paging (the "Xem thêm" button in the sidebar pages the LIST of chats,
not the messages inside one).

What this test pins for that fix:
  1. `sessions.py`: the `channel` column ('web' by default, added to old databases on open) and
     `archive_stale`.
  2. `main.py::_tg_conv_sid`: the actual roll-over rules. Keep the session while the chat is
     warm, start a new one after a long pause, at the message ceiling, or when the dashboard
     deleted it.
  3. A design constraint: rolling over touches only the STORED RECORD, never the engine context.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sqlite3
import sys
import tempfile
import time

STATE_DIR = tempfile.mkdtemp(prefix='naota-tgsess-')
os.environ.setdefault('NAOTA_STATE_DIR', STATE_DIR)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from sessions import SessionStore  # noqa: E402

DAY = 86400
BRAIN = 'brain'

# The schema from before the channel column existed.
PRE_CHANNEL_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT, brain TEXT NOT NULL DEFAULT 'brain',
    engine TEXT, model TEXT, cli_session_id TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    msg_count INTEGER NOT NULL DEFAULT 0, parent_session_id TEXT,
    archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, ts REAL NOT NULL, tool_calls_json TEXT);
INSERT INTO sessions (id, brain, created_at, updated_at) VALUES ('cu', 'brain', 1.0, 1.0);
"""

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def open_store(file_name):
    return SessionStore(os.path.join(STATE_DIR, file_name))


def force_column(store, column, value, *session_ids):
    """Overwrite one column of some sessions directly, to fake age or length."""
    marks = ','.join('?' * len(session_ids))
    sql = f'UPDATE sessions SET {column}=? WHERE id IN ({marks})'
    store._write(lambda c: c.execute(sql, (value, *session_ids)))


def listed_ids(store, **kwargs):
    return {row['id'] for row in store.list_sessions(limit=50, **kwargs)}


# ------------------------------------------------------------------
# Part 1: the channel column and archive_stale
# ------------------------------------------------------------------
store = open_store('chan.db')
web_sid = store.create_session(brain=BRAIN, engine='cli', model='opus')
tg_sid = store.create_session(brain=BRAIN, engine='cli', model='opus', channel='telegram')

check("a web session defaults to channel='web'", store.get_session(web_sid)['channel'] == 'web')
check(
    "a Telegram session keeps channel='telegram'",
    store.get_session(tg_sid)['channel'] == 'telegram',
)

store.append_message(tg_sid, 'user', 'doanh thu hôm nay')
store.append_message(tg_sid, 'assistant', 'Hôm nay 12 đơn.')
tg_row = {row['id']: row for row in store.list_sessions(limit=10)}.get(tg_sid) or {}
check('list_sessions returns the channel column', 'channel' in tg_row)
check(
    "list_sessions shows the Telegram session's channel correctly",
    tg_row.get('channel') == 'telegram',
)
check(
    'append_message still counts msg_count correctly', store.get_session(tg_sid)['msg_count'] == 2
)

now = time.time()
cutoff = now - 30 * DAY
force_column(store, 'updated_at', now - 40 * DAY, tg_sid, web_sid)
check('archive_stale files away exactly one session', store.archive_stale('telegram', cutoff) == 1)
check(
    'archive_stale: the cold Telegram session is archived',
    store.get_session(tg_sid)['archived'] == 1,
)
check('archive_stale leaves the web channel alone', store.get_session(web_sid)['archived'] == 0)

warm_sid = store.create_session(brain=BRAIN, channel='telegram')
check(
    'archive_stale skips a session that is still warm',
    store.archive_stale('telegram', cutoff) == 0 and store.get_session(warm_sid)['archived'] == 0,
)
check('an archived session is NOT in the default list', tg_sid not in listed_ids(store))
check(
    'an archived session still comes back when archives are asked for',
    tg_sid in listed_ids(store, include_archived=True),
)
check(
    'an archived session can still be found by search',
    any(h['session_id'] == tg_sid for h in store.search('doanh thu')),
)

# An OLD database without the channel column must be upgraded on open, not break.
legacy = sqlite3.connect(os.path.join(STATE_DIR, 'legacy.db'))
legacy.executescript(PRE_CHANNEL_SCHEMA)
legacy.commit()
legacy.close()

upgraded = open_store('legacy.db')
check('an old database gains the channel column', upgraded.get_session('cu')['channel'] == 'web')
check(
    'an old database accepts writes after the upgrade',
    bool(upgraded.create_session(brain=BRAIN, channel='telegram')),
)


# ------------------------------------------------------------------
# Part 2: the real roll-over rules in main.py::_tg_conv_sid
# ------------------------------------------------------------------
import main  # noqa: E402

rolling = open_store('rotate.db')


def new_chat_state():
    """A Telegram chat as kept in memory, with the same keys _tg_session() builds."""
    return {'cli': None, 'codex': None, 'or': None, 'last': None, 'sent': set(), 'brain': None}


def current_sid(chat):
    return main._tg_conv_sid(rolling, chat, BRAIN, 'cli', 'opus')


def go_quiet(sid, seconds):
    """Pretend the chat has been silent for `seconds` by pushing updated_at back."""
    force_column(rolling, 'updated_at', time.time() - seconds, sid)


chat = new_chat_state()
first = current_sid(chat)
check('the first turn creates a session', bool(first))
check("the session is remembered in chat['sid'] for the next turn", chat['sid'] == first)
check(
    "a Telegram session carries channel='telegram'",
    rolling.get_session(first)['channel'] == 'telegram',
)
# The brain column stores the CANONICAL key (an absolute path), not the literal "brain" it used
# to; see main.py::_brain_key and test_phien_telegram_hien_o_thanh_ben.py.
check(
    'the brain is stored as its canonical key',
    rolling.get_session(first)['brain'] == main._brain_key(BRAIN),
)
check('a warm chat REUSES the same session', current_sid(chat) == first)

# Roll over after a long pause.
go_quiet(first, main._TG_CONV_IDLE_S - 60)
check('a pause under the limit keeps the session', current_sid(chat) == first)
go_quiet(first, main._TG_CONV_IDLE_S + 60)
second = current_sid(chat)
check('a pause over the limit starts a NEW session', second != first)
check(
    'the new session is labelled Telegram as well',
    rolling.get_session(second)['channel'] == 'telegram',
)

# Roll over at the length ceiling.
force_column(rolling, 'msg_count', main._TG_CONV_MAX_MSGS - 1, second)
check('below the message ceiling the session is kept', current_sid(chat) == second)
force_column(rolling, 'msg_count', main._TG_CONV_MAX_MSGS, second)
third = current_sid(chat)
check('at the message ceiling a NEW session starts', third != second)
check(
    'the new session starts from 0 messages (no further growth)',
    rolling.get_session(third)['msg_count'] == 0,
)

# Rolling over must leave the engine context alone: that is the whole reason this is acceptable.
earlier_history = [{'role': 'user', 'content': 'cũ'}]
chat['cli'] = 'engine-gia'
chat['or'] = list(earlier_history)
force_column(rolling, 'msg_count', main._TG_CONV_MAX_MSGS, third)
fourth = current_sid(chat)
check('after that it still rolls to a new session', fourth != third)
check("rolling over does NOT touch the chat's Claude CLI engine", chat['cli'] == 'engine-gia')
check('rolling over does NOT touch the in-memory API history', chat['or'] == earlier_history)

# A session deleted on the dashboard.
rolling.delete(fourth)
fifth = current_sid(chat)
check('a deleted session leads to a new one, the old id is NOT revived', fifth != fourth)
check('no revival: the old id still does not exist', rolling.get_session(fourth) is None)

# Two different chats never share a session.
other_chat = new_chat_state()
check('another chat gets its OWN session', current_sid(other_chat) != fifth)
check('the first chat keeps its session despite the new chat', current_sid(chat) == fifth)

# /reset and switching brain make main set chat['sid'] = None; rolling must respect that.
chat['sid'] = None
check(
    "clearing chat['sid'] (/reset, brain switch) starts a NEW session", current_sid(chat) != fifth
)

# The limits have to exist and be positive (renaming a constant turns this red).
for constant, label in (
    ('_TG_CONV_IDLE_S', 'the pause limit'),
    ('_TG_CONV_MAX_MSGS', 'the message ceiling'),
    ('_TG_CONV_ARCHIVE_DAYS', 'the archive age'),
):
    value = getattr(main, constant)
    check(f'{label} is a positive number', isinstance(value, int) and value > 0)

# Archiving rides along with a roll-over and only targets the Telegram channel.
cold_tg = rolling.create_session(brain=BRAIN, channel='telegram')
cold_web = rolling.create_session(brain=BRAIN, channel='web')
force_column(
    rolling, 'updated_at', time.time() - (main._TG_CONV_ARCHIVE_DAYS + 5) * DAY, cold_tg, cold_web
)
chat['sid'] = None
current_sid(chat)  # one roll-over brings one clean-up with it
check(
    'a roll-over also archives cold Telegram sessions',
    rolling.get_session(cold_tg)['archived'] == 1,
)
check('archiving leaves a cold web session alone', rolling.get_session(cold_web)['archived'] == 0)

print()
if failures:
    print('FAILED (%d): %s' % (len(failures), ', '.join(failures)))
    sys.exit(1)
print('ALL PASS')
