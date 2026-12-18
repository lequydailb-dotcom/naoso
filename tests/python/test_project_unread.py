"""A project's unread badge counts every unread chat in its history, not only the first page.

Also covered: the "Chưa xếp nhóm" (ungrouped) dot, brain aliases on older projects, and the
rule that a chat still running or open on screen is skipped by every unread counter.
"""

from _paths import ROOT, SERVER  # noqa: F401
import tempfile
from pathlib import Path

from sessions import SessionStore

# Channels whose chats never show in project history, so they never light a badge.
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


with tempfile.TemporaryDirectory() as tmp:
    store = SessionStore(Path(tmp) / 'sessions.db')
    first = store.create_project('First', brain='/b')
    second = store.create_project('Second', brain='/b')
    other_brain_project = store.create_project('Other brain', brain='/other')

    def new_chat(project, channel='web', reply=True, brain='/b'):
        """A chat filed under `project`; with `reply` it ends on an unseen assistant answer."""
        session_id = store.create_session(brain=brain, channel=channel)
        store.set_project(session_id, project)
        store.append_message(session_id, 'user', 'Question')
        if reply:
            store.append_message(session_id, 'assistant', 'Answer')
        return session_id

    def badge_counts(**kwargs):
        projects = store.list_projects(brain='/b', **kwargs)
        return {project['id']: project.get('unread_count') for project in projects}

    def ungrouped_unread():
        return store.count_unread(brain=['/b'], project='none')

    assert badge_counts() == {first: 0, second: 0}, 'Empty projects have no unread replies'

    # One genuinely unread chat, surrounded by chats that must not count.
    unread = new_chat(first)
    store.append_message(unread, 'assistant', 'Another answer')
    store.mark_read(new_chat(first))
    new_chat(first, reply=False)
    store.archive(new_chat(first))
    for channel in HIDDEN_CHANNELS:
        new_chat(first, channel=channel)
    new_chat(other_brain_project, brain='/other')
    assert badge_counts() == {
        first: 1,
        second: 0,
    }, 'Only unread chats visible in project history count'

    # Push the unread chat past the first page with 25 newer, already-read chats.
    for _ in range(25):
        store.mark_read(new_chat(first))
    first_page = store.list_sessions(brain='/b', project=first, limit=20)
    assert not any(session['unread'] for session in first_page)
    assert badge_counts()[first] == 1, "Pagination never hides a project's unread badge"
    assert len(store.list_projects(brain='/other')) == 1, 'Project counts stay scoped to the brain'

    # Everything that can happen to the unread chat moves the badge accordingly.
    store.mark_read(unread)
    assert badge_counts()[first] == 0, 'Reading the last unread chat clears its project'
    store.mark_unread(unread)
    assert badge_counts()[first] == 1, 'Mark as unread restores its project badge'
    store.set_project(unread, second)
    assert badge_counts() == {first: 0, second: 1}, 'Moving a chat transfers the unread count'
    store.archive(unread)
    assert badge_counts()[second] == 0, 'Archiving clears the project badge'
    store.archive(unread, False)
    assert badge_counts()[second] == 1, 'Restoring an unread chat restores its project badge'
    store.delete(unread)
    assert badge_counts()[second] == 0, 'Deleting the last unread chat clears its project'

    alias_project = store.create_project('Default brain alias', brain='brain')
    new_chat(alias_project, brain='/canonical/default')
    assert (
        store.list_projects(brain='brain')[0]['unread_count'] == 1
    ), 'Brain aliases on older projects do not hide replies in their canonical sessions'

    # Owner request, 2026-11-20: chats outside any project light the "Chưa xếp nhóm" row
    # just as a project lights its folder.
    baseline = ungrouped_unread()
    loose = new_chat(None)
    new_chat(None, channel='agent:writer')
    new_chat(None, brain='/other')
    assert (
        ungrouped_unread() == baseline + 1
    ), 'Only unread history chats of this brain with no project count'
    store.set_project(loose, first)
    assert ungrouped_unread() == baseline, 'Moving a chat into a project clears the ungrouped dot'
    store.set_project(loose, None)
    assert ungrouped_unread() == baseline + 1, 'Taking it out of its project brings the dot back'
    store.mark_read(loose)
    assert ungrouped_unread() == baseline, 'Reading the chat clears the ungrouped dot'

    # Owner request, 2026-11-20: a chat that is still running (or open on screen) is not
    # unread yet, so the dashboard passes it in `skip`.
    running = new_chat(second)
    assert badge_counts()[second] == 1
    assert (
        badge_counts(skip=[running])[second] == 0
    ), 'A running chat does not light its project folder'
    store.set_project(running, None)
    assert store.count_unread(brain=['/b'], project='none', skip=[running]) == (
        ungrouped_unread() - 1
    ), 'A running chat does not light the ungrouped row'
    rail_all = store.unread_summary(['/b'])
    rail_skipping = store.unread_summary(['/b'], skip=[running, '', "x' OR 1"])
    assert rail_skipping['chat'] == rail_all['chat'] - 1, 'A running chat does not light the rail'
    oversized_skip = ['s%d' % n for n in range(500)]
    assert (
        store.count_unread(brain=['/b'], project='none', skip=oversized_skip) == ungrouped_unread()
    ), 'A long skip list is capped, never a huge query'
    store._conn.close()

print('OK - project unread counts')
