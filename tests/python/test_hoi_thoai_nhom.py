"""Pinning conversations, grouping them into Projects, project icons: the store and the endpoints.

Run with: python tests/run.py hoi_thoai_nhom

All three live in one table, so they are tested together. What this file guards, ordered by how
badly a break would hurt:

1. DELETING A PROJECT MUST NOT DELETE CONVERSATIONS. People group chats to tidy up; one misclick
   that took a month of conversations along would have no undo. The rule exists only in code
   (the project_id column is added by ALTER TABLE, so it cannot declare a foreign key), which is
   why a test must guard it, or the next refactor loses it.
2. AN OLD DB MUST UPGRADE ITSELF. The two new columns come from ALTER TABLE; CREATE TABLE IF NOT
   EXISTS adds no column to a DB that already exists, and everyone has a long-lived
   conversations.db.
3. A LABEL CAN BE SET BEFORE THE ROW EXISTS. The dashboard makes the conversation id on the client
   the moment Send is pressed, while the DB row only appears when the server handles the turn.
   Without a "create it if missing" branch, "a new chat lands in the open project" would fail on
   the VERY first message, the moment the user is watching most closely.

No network; the DB sits in a temp folder.
"""

from _paths import ROOT, SERVER, moi_duong_dan  # noqa: E402,F401  (puts server/ on sys.path)
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import mock

import sessions

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def fresh_store():
    return sessions.SessionStore(Path(tempfile.mkdtemp(prefix='naota-sess-')) / 'c.db')


def listed_ids(store, **filters):
    return [row['id'] for row in store.list_sessions(brain='brain', **filters)]


def started_chat(store, title, text):
    session_id = store.create_session(brain='brain', title=title)
    store.append_message(session_id, 'user', text)
    return session_id


# Part 1: pinning moves a chat to the top and does NOT touch its timestamp.
store = fresh_store()
older = started_chat(store, 'Cũ', 'câu cũ')
newer = started_chat(store, 'Mới', 'câu mới')

check('without pins the newest comes first', listed_ids(store) == [newer, older])

stamp_before = store.get_session(older)['updated_at']
store.set_pinned(older, True)
stamp_after = store.get_session(older)['updated_at']
check('a pinned chat moves to the top', listed_ids(store) == [older, newer])
# If pinning bumped updated_at, the chat would jump into the "Today" group and reshuffle the rest:
# a sorting action must never pretend the user "just talked".
check('pinning does NOT move the timestamp', stamp_before == stamp_after)
check(
    'the pinned column reaches the interface', store.list_sessions(brain='brain')[0]['pinned'] == 1
)
store.set_pinned(older, False)
check('unpinning restores time order', listed_ids(store) == [newer, older])

# Part 1b: rows sharing one timestamp still come back newest first.
# On a fast machine two writes in a row can read the same time.time(). Ordering by pinned and
# updated_at alone left the tie to SQLite, which put the older row first about two runs in three.
# The clock is frozen so every row gets the SAME timestamp.
with mock.patch.object(sessions.time, 'time', return_value=1_700_000_000.0):
    tied = fresh_store()
    tied_old = started_chat(tied, 'Older', 'older message')
    tied_new = started_chat(tied, 'Newer', 'newer message')
    check(
        'tied timestamps: the rows really share one updated_at',
        tied.get_session(tied_old)['updated_at'] == tied.get_session(tied_new)['updated_at'],
    )
    check(
        'tied timestamps: the newest conversation comes first',
        listed_ids(tied) == [tied_new, tied_old],
    )
    tied.set_pinned(tied_old, True)
    check(
        'tied timestamps: a pinned conversation stays on top',
        listed_ids(tied) == [tied_old, tied_new],
    )
    tied.set_pinned(tied_old, False)
    check(
        'tied timestamps: unpinning goes back to newest first',
        listed_ids(tied) == [tied_new, tied_old],
    )

    project_old = tied.create_project('Older project', brain='brain')
    project_new = tied.create_project('Newer project', brain='brain')
    check(
        'tied timestamps: the newest project comes first',
        [project['id'] for project in tied.list_projects(brain='brain')]
        == [project_new, project_old],
    )

# Part 2: conversations have NO icon of their own; icons belong to Projects.
# Every row in the list is a conversation, so an icon there sorts nothing and only adds one more
# button to a crowded row. Icons are for TELLING GROUPS APART, which is what a Project is.
check(
    'CANARY: the store has no way left to set an icon on a conversation',
    not hasattr(store, 'set_icon'),
)
check(
    'the conversation list no longer returns an icon column',
    'icon' not in store.list_sessions(brain='brain')[0],
)

# Part 3: projects filter and count, and DELETING ONE ONLY REMOVES THE LABEL.
project_id = store.create_project('Khách hàng', icon='folder', brain='brain')
store.set_project(older, project_id)
projects = store.list_projects(brain='brain')
check(
    'the project is listed with its conversation count',
    len(projects) == 1 and projects[0]['session_count'] == 1,
)
check(
    'filtering by project returns exactly that chat',
    listed_ids(store, project=project_id) == [older],
)
check(
    'filtering by "none" returns the ungrouped chat', listed_ids(store, project='none') == [newer]
)
check('without a filter both still show', len(store.list_sessions(brain='brain')) == 2)


def project_icon():
    return store.get_project(project_id)['icon']


store.update_project(project_id, name='Khách VIP', icon='')
project = store.get_project(project_id)
check('the project is renamed', project['name'] == 'Khách VIP')
check("an empty icon removes the project's icon", project['icon'] is None)
store.update_project(project_id, icon='message-circle')
check('an icon name with a hyphen is valid', project_icon() == 'message-circle')
store.update_project(project_id, icon='  Star ')
check('it is lowercased and trimmed', project_icon() == 'star')
for junk in ('🔥', 'x' * 60, 'a b', '../../etc', '<svg>'):
    store.update_project(project_id, icon='star')
    store.update_project(project_id, icon=junk)
    check(f'the junk icon value {junk[:12]!r} is refused, not stored', project_icon() is None)
store.update_project(project_id, name='   ')
check(
    'a name made of spaces KEEPS the old name instead of blanking it',
    store.get_project(project_id)['name'] == 'Khách VIP',
)

unlabelled = store.delete_project(project_id)
check('deleting a project reports how many chats lost the label', unlabelled == 1)
check(
    'CANARY: deleting a project does NOT delete conversations',
    len(store.list_sessions(brain='brain')) == 2,
)
check('the chat goes back to ungrouped', store.get_session(older)['project_id'] is None)
check('the project is gone from the list', store.list_projects(brain='brain') == [])

# Projects belong to a brain: switching brains switches the project list, with no mixing.
store.create_project('Của brain khác', brain='brain-2')
check(
    'projects are filtered by brain',
    len(store.list_projects(brain='brain')) == 0 and len(store.list_projects(brain='brain-2')) == 1,
)

# Part 4: labelling a conversation that does NOT exist yet (a new chat while a project is open).
second_project = store.create_project('Dự án A', brain='brain')
check(
    'without a brain it refuses rather than make a ghost row',
    store.set_project('chua-ton-tai', second_project) is False,
)
check('and the ghost row really is not created', store.get_session('chua-ton-tai') is None)
check(
    'with a brain it creates the row and labels it',
    store.set_project('sid-moi', second_project, brain='brain') is True,
)
created = store.get_session('sid-moi')
check(
    'the new row carries the right brain and project',
    created['brain'] == 'brain' and created['project_id'] == second_project,
)
# The chat turn that follows calls get_or_create on THAT id; it must get the same row back (with
# its project label), not overwrite it with a blank one.
store.get_or_create('sid-moi', brain='brain', engine='cli', model='opus')
after_turn = store.get_session('sid-moi')
check(
    'CANARY: the next chat turn does not wipe the project label',
    after_turn['project_id'] == second_project and after_turn['engine'] == 'cli',
)

# Part 5: an OLD DB (without the new columns) upgrades itself and loses nothing.
old_db = Path(tempfile.mkdtemp(prefix='naota-old-')) / 'old.db'
connection = sqlite3.connect(str(old_db))
connection.executescript(
    """
CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, brain TEXT NOT NULL DEFAULT 'brain',
  engine TEXT, model TEXT, cli_session_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  msg_count INTEGER NOT NULL DEFAULT 0, parent_session_id TEXT, archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  role TEXT NOT NULL, content TEXT, ts REAL NOT NULL, tool_calls_json TEXT);
INSERT INTO sessions (id,title,brain,created_at,updated_at) VALUES ('cu1','Hội thoại cũ','brain',1,1);
"""
)
connection.commit()
connection.close()

upgraded = sessions.SessionStore(old_db)
old_rows = upgraded.list_sessions(brain='brain')
check(
    'the old DB opens and keeps its conversation',
    len(old_rows) == 1 and old_rows[0]['title'] == 'Hội thoại cũ',
)
check(
    'the old DB has every new column with a safe default',
    old_rows[0]['pinned'] == 0 and old_rows[0]['project_id'] is None,
)
indexes = {row[0] for row in upgraded._read("SELECT name FROM sqlite_master WHERE type='index'")}
# This index must be created AFTER the ALTER loop. Put by mistake in _SCHEMA_SQL, it makes an old
# DB raise "no such column" and abort the whole schema setup, and the app opens no conversation.
check(
    'the project-column index is created once the column exists', 'idx_sessions_project' in indexes
)
upgraded.set_pinned('cu1', True)
check(
    'a chat from the old DB can be pinned right away',
    upgraded.list_sessions(brain='brain')[0]['pinned'] == 1,
)

# Part 6: the endpoints exist at the right paths.
import main  # noqa: E402

routes = moi_duong_dan(main.app)
for path in (
    '/projects',
    '/projects/{project_id}/update',
    '/projects/{project_id}/delete',
    '/sessions/{session_id}/pin',
    '/sessions/{session_id}/project',
):
    check(f'the endpoint {path} exists', path in routes)
check(
    'CANARY: there is no endpoint left for a conversation icon',
    '/sessions/{session_id}/icon' not in routes,
)

if failures:
    print('\nFAIL - test_hoi_thoai_nhom: ' + str(len(failures)) + ' lỗi: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_hoi_thoai_nhom: tất cả pass')
