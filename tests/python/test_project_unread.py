"""The unread badge of a project counts all its unread chats, not just those on the first page.

The same file covers the dot on the "Chưa xếp nhóm" (ungrouped) row, older projects saved under a
brain alias, and the rule that a chat which is still running or open on screen never counts as
unread anywhere.
"""

from _paths import ROOT, SERVER  # noqa: F401
import tempfile
from pathlib import Path

from sessions import SessionStore

# Chats on these channels are kept out of project history, so they must never light a badge.
HIDDEN_CHANNELS = (
    'telegram',
    'zalo',
    'bot:shop',
    'team:group',
    'teammate:member',
    'agent:writer',
    'workflow:write',
    'coding:repo',
)


with tempfile.TemporaryDirectory() as scratch:
    store = SessionStore(Path(scratch) / 'sessions.db')
    alpha = store.create_project('First', brain='/b')
    beta = store.create_project('Second', brain='/b')
    foreign = store.create_project('Other brain', brain='/other')

    def add_chat(project, channel='web', reply=True, brain='/b'):
        """File a chat under `project`; with `reply` the last message is an unseen answer."""
        chat_id = store.create_session(brain=brain, channel=channel)
        store.set_project(chat_id, project)
        store.append_message(chat_id, 'user', 'Question')
        if reply:
            store.append_message(chat_id, 'assistant', 'Answer')
        return chat_id

    def badges(**options):
        return {
            row['id']: row.get('unread_count') for row in store.list_projects(brain='/b', **options)
        }

    def loose_unread(**options):
        return store.count_unread(brain=['/b'], project='none', **options)

    assert badges() == {alpha: 0, beta: 0}, 'projects without chats start at zero'

    # A single chat that really is unread, hidden among chats that must be ignored.
    target = add_chat(alpha)
    store.append_message(target, 'assistant', 'Another answer')
    store.mark_read(add_chat(alpha))
    add_chat(alpha, reply=False)
    store.archive(add_chat(alpha))
    for channel in HIDDEN_CHANNELS:
        add_chat(alpha, channel=channel)
    add_chat(foreign, brain='/other')
    assert badges() == {alpha: 1, beta: 0}, 'only unread chats that history shows are counted'

    # Bury the unread chat under 25 newer chats that are already read.
    for _ in range(25):
        store.mark_read(add_chat(alpha))
    page_one = store.list_sessions(brain='/b', project=alpha, limit=20)
    assert not any(row['unread'] for row in page_one)
    assert badges()[alpha] == 1, 'the badge survives the unread chat falling off page one'
    assert len(store.list_projects(brain='/other')) == 1, 'counting stays inside one brain'

    # Each thing that can happen to the chat moves the badge with it.
    store.mark_read(target)
    assert badges()[alpha] == 0, 'reading the only unread chat clears the project'
    store.mark_unread(target)
    assert badges()[alpha] == 1, 'marking it unread lights the project again'
    store.set_project(target, beta)
    assert badges() == {alpha: 0, beta: 1}, 'moving the chat moves the count'
    store.archive(target)
    assert badges()[beta] == 0, 'archiving takes the badge away'
    store.archive(target, False)
    assert badges()[beta] == 1, 'unarchiving an unread chat brings the badge back'
    store.delete(target)
    assert badges()[beta] == 0, 'deleting the only unread chat clears the project'

    aliased = store.create_project('Default brain alias', brain='brain')
    add_chat(aliased, brain='/canonical/default')
    alias_count = store.list_projects(brain='brain')[0]['unread_count']
    assert alias_count == 1, 'an alias brain on an old project still sees its canonical chats'

    # Owner request of 2026-11-20: chats in no project light the "Chưa xếp nhóm" row, the same
    # way a project lights its own folder.
    start = loose_unread()
    stray = add_chat(None)
    add_chat(None, channel='agent:writer')
    add_chat(None, brain='/other')
    assert (
        loose_unread() == start + 1
    ), 'only unread history chats of this brain without a project count'
    store.set_project(stray, alpha)
    assert loose_unread() == start, 'filing the chat into a project turns the dot off'
    store.set_project(stray, None)
    assert loose_unread() == start + 1, 'taking it back out turns the dot on again'
    store.mark_read(stray)
    assert loose_unread() == start, 'reading the chat turns the dot off'

    # Owner request of 2026-11-20: a chat still running (or open on screen) is not unread yet,
    # and the dashboard sends it in `skip`.
    busy = add_chat(beta)
    assert badges()[beta] == 1
    assert badges(skip=[busy])[beta] == 0, 'a running chat leaves its project folder dark'
    store.set_project(busy, None)
    assert (
        loose_unread(skip=[busy]) == loose_unread() - 1
    ), 'a running chat leaves the ungrouped row dark'
    rail_full = store.unread_summary(['/b'])
    rail_skipped = store.unread_summary(['/b'], skip=[busy, '', "x' OR 1"])
    assert rail_skipped['chat'] == rail_full['chat'] - 1, 'a running chat leaves the rail dark'
    huge_skip = ['s%d' % n for n in range(500)]
    assert (
        loose_unread(skip=huge_skip) == loose_unread()
    ), 'a very long skip list is capped, not sent whole'
    store._conn.close()

print('OK - project unread counts')
