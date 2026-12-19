"""Projects inside an assistant's own chat history.

    python tests/run.py agent_projects      (offline, no model)

An assistant can work across several projects, so its history column on the Partners page now
shows the same project bar as the Chat page. This file covers:
  1. Per-column counts: the bar of an assistant column counts that assistant's chats in each
     project, and the Chat page bar no longer counts assistant chats. The delete prompt still
     reports every chat that a project removal would unlink, whatever the channel.
  2. POST /sessions/new puts the new chat in the chosen project, and quietly drops a project id
     that no longer exists or lives in a different brain (the chat is still created).
  3. A private-chat turn inside a project receives the project's instructions, documents and
     learnt notes, both from the dashboard and from the CLI / Telegram prompt builder; a chat
     outside any project gets nothing extra.
  4. The static dashboard wiring for the column, the new-chat path and the project chip.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-projects-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-agent-projects-brain-'))
OTHER_BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-agent-projects-other-'))
LAN_AGENT = '---\nname: Lan\nrole: Writer\n---\nYou are Lan, the writer.\n'
for brain_dir in (BRAIN_DIR, OTHER_BRAIN_DIR):
    agents_dir = brain_dir / 'agents'
    agents_dir.mkdir()
    (agents_dir / 'lan.md').write_text(LAN_AGENT, encoding='utf-8', newline='\n')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
store = main.get_store()
brain = str(BRAIN_DIR)
brain_key = main._brain_key(brain)
LAN = 'agent:lan'


def project_of(session_id):
    return (store.get_session(session_id) or {}).get('project_id')


# --- 1. Counts belong to the history column that shows them ---
village = store.create_project('Village', brain=brain)
site = store.create_project('Site', brain=brain)


def seed_chat(channel, project=None, unread=False):
    """Store a one-question chat on `channel`, optionally in `project`, read unless `unread`."""
    session_id = store.create_session(brain=brain_key, channel=channel)
    if project:
        store.set_project(session_id, project)
    for role, text in (('user', 'Question'), ('assistant', 'Answer')):
        store.append_message(session_id, role, text)
    if not unread:
        store.mark_read(session_id)
    return session_id


seed_chat('web', village)
lan_unread_village = seed_chat(LAN, village, unread=True)
lan_read_village = seed_chat(LAN, village)
seed_chat(LAN, site)
seed_chat('agent:minh', village, unread=True)
lan_ungrouped = seed_chat(LAN, unread=True)


def project_counts(**filters):
    """{project id: (session_count, unread_count, total_count)} as list_projects reports them."""
    counts = {}
    for proj in store.list_projects(brain=brain, **filters):
        counts[proj['id']] = (proj['session_count'], proj['unread_count'], proj['total_count'])
    return counts


chat_page = project_counts()
check(
    "Chat page: a project counts Naota's own chats only",
    chat_page[village][0] == 1 and chat_page[site][0] == 0,
    chat_page,
)
check(
    "Chat page: an assistant's unread chat does not light the folder",
    chat_page[village][1] == 0,
    chat_page,
)
lan_column = project_counts(channel=LAN)
check(
    "Lan's history: Village holds Lan's two chats, Site one",
    lan_column[village][0] == 2 and lan_column[site][0] == 1,
    lan_column,
)
check(
    "Lan's history: the unread dot is Lan's own",
    lan_column[village][1] == 1 and lan_column[site][1] == 0,
    lan_column,
)
check(
    'total_count names every chat a delete would unlink, any channel',
    lan_column[village][2] == 4 and chat_page[village][2] == 4,
    lan_column,
)
check(
    "Lan's chats in no project light 'Chưa xếp nhóm' in her history only",
    store.count_unread(brain=[brain_key], project='none', channel=LAN) == 1
    and store.count_unread(brain=[brain_key], project='none') == 0,
)

# Archiving hides a chat from the count (as from the list) but not from total_count.
store.archive(lan_read_village)
lan_column = project_counts(channel=LAN)
visible_in_village = store.list_sessions(brain=[brain_key], project=village, channel=LAN)
check(
    'an archived chat leaves the count as it leaves the list; total_count keeps it for the delete question',
    lan_column[village][0] == 1 and lan_column[village][2] == 4 and len(visible_in_village) == 1,
    lan_column,
)
store.archive(lan_read_village, False)


def get_json(path, **params):
    return client.get(path, params={'brain': brain, **params}).json()


body = get_json('/projects', channel=LAN, bots=1)
lan_sessions = {proj['id']: proj['session_count'] for proj in body['projects']}
check(
    'GET /projects?channel=agent:lan counts that history',
    lan_sessions == {village: 2, site: 1},
    body,
)
check(
    'GET /projects?channel=agent:lan: ungrouped dot of that history',
    body['ungrouped_unread'] == 1,
    body,
)
body = get_json('/projects')
check(
    'GET /projects without channel keeps the Chat page counts',
    {proj['id']: proj['session_count'] for proj in body['projects']} == {village: 1, site: 0}
    and body['ungrouped_unread'] == 0,
    body,
)


def lan_history_ids(project):
    listing = get_json('/sessions', channel=LAN, bots=1, project=project)
    return listing, {sess['id'] for sess in listing['sessions']}


body, ids = lan_history_ids(village)
check(
    "the history list filtered on Village holds exactly Lan's Village chats",
    ids == {lan_unread_village, lan_read_village},
    body,
)
body, ids = lan_history_ids('none')
check(
    "'Chưa xếp nhóm' in Lan's history holds her chat in no project",
    ids == {lan_ungrouped},
    body,
)


# --- 2. POST /sessions/new honours the picked project ---
def open_chat(channel=LAN, project_id=None):
    form = {'brain': brain, 'channel': channel}
    if project_id is not None:
        form['project_id'] = project_id
    return client.post('/sessions/new', data=form)


body = open_chat(project_id=site).json()
check('a new chat with Lan is born in the picked project', project_of(body['id']) == site, body)
body = open_chat().json()
check('without a project it opens in none, as before', not project_of(body['id']), body)
body = open_chat(project_id='gone').json()
check(
    'a project that is gone is ignored, the chat still opens',
    body.get('id') and not project_of(body['id']),
    body,
)
other_brain_project = store.create_project('Other brain', brain=str(OTHER_BRAIN_DIR))
body = open_chat(project_id=other_brain_project).json()
check(
    'a project of another brain is ignored',
    body.get('id') and not project_of(body['id']),
    body,
)
resp = open_chat(channel='agent:nobody', project_id=site)
check('an unknown assistant is still a 404, project or not', resp.status_code == 404, resp.text)

# --- 3. What a private-chat turn inside a project receives ---
store.update_project(site, instructions="SITE_RULE: answer with the site's tone.")
store.add_project_note(site, 'SITE_FACT: the launch is in March.', kind='fact', source='owner')
site_chat = open_chat(project_id=site).json()['id']
plain_chat = open_chat().json()['id']


def lan_prompt(session_id):
    return main._agent_turn_system_prompt(brain, 'lan', session_id)


site_prompt = lan_prompt(site_chat)
plain_prompt = lan_prompt(plain_chat)
check(
    'the assistant keeps its own prompt',
    'You are Lan, the writer.' in site_prompt,
    site_prompt[:300],
)
check(
    "a chat in a project carries the project's instructions",
    'SITE_RULE' in site_prompt,
    site_prompt[-1500:],
)
check('and what was learnt about the project', 'SITE_FACT' in site_prompt, site_prompt[-1500:])
check(
    'and says whose rules they are and where project facts go',
    all(
        marker in site_prompt
        for marker in ('# Project of this chat: Site', f'project="{site}"', 'agent="lan"')
    ),
)
check(
    'a chat in no project carries no project block',
    'SITE_RULE' not in plain_prompt and '# Project of this chat' not in plain_prompt,
)
check(
    "the assistant's own document guide yields to the project in a project chat",
    'a document about that project goes to the project instead' in site_prompt,
)
check(
    'no session, no block (a turn before the chat is stored)',
    main._agent_project_block('lan', '') == '',
)
store.set_project(plain_chat, site)
check(
    'moving a chat into the project brings the block on its next turn',
    'SITE_RULE' in lan_prompt(plain_chat),
)
store.delete_project(site)
check(
    'deleting the project drops the block, the chat stays',
    'SITE_RULE' not in lan_prompt(plain_chat) and store.get_session(plain_chat),
)

# The dashboard path builds its prompt from the same pieces; the exact order is pinned by
# test_dm_reactions.py, here we only confirm the project block is part of it.
import inspect  # noqa: E402

main_source = inspect.getsource(main)
check(
    'the dashboard agent turn appends the project block too',
    '+ _agent_project_block(slug, self.sid)\n' in main_source,
)

# --- 4. Dashboard wiring, read from the static sources ---
sessions_js = (ROOT / 'dashboard' / 'sessions-ui.js').read_text(encoding='utf-8')
workspace_js = (ROOT / 'dashboard' / 'workspace.js').read_text(encoding='utf-8')


def js_body(marker, end='\n\t}'):
    return sessions_js.split(marker)[1].split(end)[0]


# A single pane builder draws both the compact and the full column, so the bar shows in both.
check(
    "the compact column (an assistant's history) draws the project bar",
    "const projectSlot = usesProjects() ? '<div class=\"cside-proj\"></div>' : '';" in sessions_js
    and '${projectSlot}' in js_body('function chatPaneHtml')
    and "chatPaneHtml(true, 'on')" in sessions_js
    and "chatPaneHtml(false, '')" in sessions_js,
)
check("a workflow's history stays without projects", '/^(agent|coding):/' in sessions_js)
check(
    'each column keeps its own pick; the Chat page keeps its old key',
    "return `${PROJECT_PICK_KEY}.${activeBrain()}${channel ? `|${channel}` : ''}`;" in sessions_js,
)
check(
    "a chat the dashboard mints is claimed into the Chat page's pick, whatever column is mounted",
    'const proj = chatPageProject();' in js_body('claim: (sid) =>', '},'),
)
check(
    "the row menu offers 'Chuyển vào project' wherever projects are on",
    "if (usesProjects()) markup += rowMenuItem('proj', 'folder', 'sess.move_to', { more: true });"
    in sessions_js,
)
check(
    "a new project from an assistant's history opens a chat with that assistant",
    'newChatHandler ? newChatHandler() : sessionsApi() && sessionsApi().new()' in sessions_js,
)
check(
    "switching columns hides the other column's counts until this one's arrive",
    'proj.unread_count = 0;\n\t\t\t\tproj.session_count = null;' in sessions_js
    and "proj.session_count == null ? '' : String(proj.session_count)" in sessions_js,
)
check(
    "the chip's fallback load asks for the mounted column's counts",
    'const url = `/projects?brain=${encodeURIComponent(activeBrain())}${channelParams()}`;'
    in sessions_js
    and 'await getJson(url)' in js_body('async function drawChatChips'),
)
check(
    "an unsaved chat on the Partners page shows the assistant column's pick",
    'const picked = onPartnersPage() ? pickedProject() : chatPageProject();' in sessions_js,
)
check(
    'the Partners page sends the picked project with POST /sessions/new',
    'var projects = window.NaotaProjects;' in workspace_js
    and 'projects.forChannel(channel)' in workspace_js
    and "project_id: projectId || ''" in workspace_js,
)
check(
    "the Partners page bar shows the chat's project chip alone (it has its own paperclip)",
    'class="proj-chip-host ws-proj-host" data-proj-only' in workspace_js
    and "host.hasAttribute('data-proj-only') ? chipHtml : markup" in sessions_js,
)

if fails:
    print(f'\nFAIL - test_agent_projects: {len(fails)}')
    raise SystemExit(1)
print('\nOK - test_agent_projects')
