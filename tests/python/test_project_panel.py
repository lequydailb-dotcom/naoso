"""Project panel: a group of conversations can carry instructions, documents and links.

    python tests/run.py project_panel      (no network)

A project used to be nothing more than a label that kept the chat list tidy. This round gave it
a store and an API, so it now holds its own instructions, a list of brain documents and a list
of links.

Two design choices are pinned here because the tempting alternative is wrong in both cases:

1. `project_files` carries no `brain` column. A project lives in exactly one brain
   (`projects.brain`) and a path is only meaningful inside that brain. A second copy of the
   brain on each file row would let data point a project at a foreign brain, slipping past the
   `_safe_path` fence without any code bug for a reviewer to spot. The brain is always read from
   the project row.

2. Removing a project only takes the label off its conversations, yet it drops its files and
   links for good. Conversations exist on their own; a project's documents have no meaning once
   the project is gone, so keeping them would only leave orphans behind.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-proj-'))

import sessions  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    marker = 'ok   ' if condition else 'FAIL '
    suffix = f'  [{detail}]' if detail and not condition else ''
    print(marker + name + suffix)
    if not condition:
        failed_labels.append(name)


def file_rows(project_id):
    return store.get_project_full(project_id)['files']


def link_rows(project_id):
    return store.get_project_full(project_id)['links']


def file_ids(project_id):
    return [row['id'] for row in file_rows(project_id)]


def count_rows(table, project_id):
    query = f'SELECT COUNT(*) c FROM {table} WHERE project_id = ?'
    return store._read(query, (project_id,))[0]['c']


def section_of(text, start, end):
    """The slice of `text` after the first `start`, cut at the next `end`."""
    return text.split(start, 1)[1].split(end, 1)[0]


store = sessions.SessionStore(os.path.join(tempfile.mkdtemp(prefix='naota-proj-db-'), 's.db'))
cap = sessions.PROJECT_INSTRUCTIONS_MAX
palette_note = 'Green palette. Avoid blue.'

# --- Instructions: save, rename, clear, and trim when stored --------------------------------
project = store.create_project('Green Wood', brain='brain')
check(
    'fresh project starts with empty instructions',
    not (store.get_project(project) or {}).get('instructions'),
)

store.update_project(project, instructions=palette_note)
check(
    'saved instructions read back unchanged',
    store.get_project(project)['instructions'] == palette_note,
)

store.update_project(project, name='Green Wood 2')
check(
    'a rename leaves the instructions alone (None means untouched)',
    store.get_project(project)['instructions'] == palette_note,
)

store.update_project(project, instructions='')
check('an empty string wipes the instructions', store.get_project(project)['instructions'] == '')

# The cap must apply when writing, not only when the prompt is built. Otherwise the stored text
# keeps growing and the user believes everything is saved while Naota reads just the start.
store.update_project(project, instructions='x' * (cap + 500))
stored_length = len(store.get_project(project)['instructions'])
check(
    f'overlong instructions are trimmed to {cap} when stored', stored_length == cap, stored_length
)
store.update_project(project, instructions='Green palette.')

# --- Documents and links ---------------------------------------------------------------------
price_file = store.add_project_file(project, '05 - Projects/price-list.md')
check(
    'without a given name the file is named after its path',
    file_rows(project)[0]['name'] == 'price-list.md',
)
check(
    're-adding a known path hands back the first id and adds no row',
    store.add_project_file(project, '05 - Projects/price-list.md') == price_file
    and len(file_rows(project)) == 1,
)
check('a blank path is refused', store.add_project_file(project, '   ') is None)

brief_file = store.add_project_file(project, '06 - Sources/brief.md', 'Landing brief')
check(
    'an explicit display name survives',
    any(row['name'] == 'Landing brief' for row in file_rows(project)),
)

rival_link = store.add_project_link(project, 'https://doi-thu-mau.vn', 'Competitor')
check('one link is stored', len(link_rows(project)) == 1)
check(
    'the same URL twice still yields a single row',
    store.add_project_link(project, 'https://doi-thu-mau.vn') == rival_link
    and len(link_rows(project)) == 1,
)

# A pin lifts a file to the top. The panel shows this order and the prompt uses it too.
store.set_project_file_pinned(project, brief_file, True)
check(
    'pinning moves the file to the head of the list',
    file_rows(project)[0]['id'] == brief_file,
    [row['name'] for row in file_rows(project)],
)
store.set_project_file_pinned(project, brief_file, False)
# The brief was added after the price list, so newest-first keeps it on top.
check('after unpinning the list is newest first again', file_rows(project)[0]['id'] == brief_file)

# --- Equal timestamps: newest first must not rely on the clock moving --------------------------
# A fast machine can give two adds in a row the very same time.time(). Sorting by
# (pinned, added_at) alone left that tie to SQLite, which sometimes put the older row first.
# Every row below is stamped with one frozen time, and insertion order (rowid) has to decide,
# for the project file and link lists and the session file and link lists alike.
from unittest import mock  # noqa: E402

tie_project = store.create_project('Tie project', brain='brain')
store.get_or_create('s-tie', brain='brain', engine='cli', model='sonnet')
with mock.patch.object(sessions.time, 'time', return_value=1_700_000_000.0):
    first_file = store.add_project_file(tie_project, 'a/first.md')
    second_file = store.add_project_file(tie_project, 'a/second.md')
    first_link = store.add_project_link(tie_project, 'https://first.example')
    second_link = store.add_project_link(tie_project, 'https://second.example')
    first_chat_file = store.add_session_file('s-tie', 'a/first.md')
    second_chat_file = store.add_session_file('s-tie', 'a/second.md')
    first_chat_link = store.add_session_link('s-tie', 'https://first.example')
    second_chat_link = store.add_session_link('s-tie', 'https://second.example')

tie_view = store.get_project_full(tie_project)
check(
    'precondition: the two project files carry one and the same timestamp',
    len({row['added_at'] for row in tie_view['files']}) == 1,
    tie_view['files'],
)
check(
    'equal time, project files: the later one is listed first',
    [row['id'] for row in tie_view['files']] == [second_file, first_file],
    [row['name'] for row in tie_view['files']],
)
check(
    'equal time, project links: the later one is listed first',
    [row['id'] for row in tie_view['links']] == [second_link, first_link],
    [row['url'] for row in tie_view['links']],
)
check(
    'equal time, chat files: the later one is listed first',
    [row['id'] for row in store.list_session_files('s-tie')] == [second_chat_file, first_chat_file],
)
check(
    'equal time, chat links: the later one is listed first',
    [row['id'] for row in store.list_session_links('s-tie')] == [second_chat_link, first_chat_link],
)
store.set_project_file_pinned(tie_project, first_file, True)
check(
    'equal time: a pinned file still beats the tie-break',
    file_ids(tie_project) == [first_file, second_file],
)
store.set_project_file_pinned(tie_project, first_file, False)
check(
    'equal time: unpinning restores newest first',
    file_ids(tie_project) == [second_file, first_file],
)
store.delete_project(tie_project)

# --- A guessed id cannot touch another project's rows ---------------------------------------
other_project = store.create_project('Other project', brain='brain')
check(
    'removing a real file id through the wrong project changes nothing',
    store.remove_project_file(other_project, price_file) is False and len(file_rows(project)) == 2,
)
check(
    'pinning through the wrong project is refused too',
    store.set_project_file_pinned(other_project, price_file, True) is False,
)
check(
    'and so is removing a link through it',
    store.remove_project_link(other_project, rival_link) is False,
)

# --- The sidebar list carries counts only, never the instructions ---------------------------
summary = next(item for item in store.list_projects('brain') if item['id'] == project)
check('list_projects reports the file count', summary['file_count'] == 2, summary)
check('list_projects reports the link count', summary['link_count'] == 1, summary)
check('it only flags that instructions exist', summary['has_instructions'] == 1, summary)
check(
    'the instructions text itself is left out (the sidebar redraws often)',
    'instructions' not in summary,
    list(summary.keys()),
)
check(
    'the file and link lists are left out as well',
    'files' not in summary and 'links' not in summary,
)

# --- Deleting: chats lose the label, files and links are dropped ----------------------------
store.get_or_create('s-test', brain='brain', engine='cli', model='sonnet')
store.set_project('s-test', project)
store.delete_project(project)
check('the deleted project is gone', store.get_project(project) is None)
check('get_project_full on a deleted project gives None', store.get_project_full(project) is None)
leftover_files = count_rows('project_files', project)
leftover_links = count_rows('project_links', project)
check('no file rows outlive their project', leftover_files == 0, leftover_files)
check('no link rows outlive it either', leftover_links == 0, leftover_links)
chat_rows = store._read("SELECT COUNT(*) c FROM sessions WHERE id = 's-test'")[0]['c']
check('the conversation itself stays, just without the label', chat_rows == 1, chat_rows)
check('the unrelated project is not affected', store.get_project(other_project) is not None)

# --- Source guards: the brain column must never come back -----------------------------------
sessions_src = (SERVER / 'sessions.py').read_text(encoding='utf-8')
files_table = section_of(sessions_src, 'CREATE TABLE IF NOT EXISTS project_files', ');')
check(
    'GUARD: project_files has no brain column, the project supplies it',
    'brain' not in files_table,
    files_table,
)

main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
add_file_route = section_of(main_src, 'def projects_add_file', '\n@app.')
check(
    'GUARD: adding a file reads the brain from the project, never from the request',
    'project.get("brain")' in add_file_route and 'brain: str = Form' not in add_file_route,
    add_file_route[:200],
)
# Since 2026-11-12 the project, chat and agent add routes share `_asset_target`, which accepts a
# single file or a whole folder. The path still has to pass `_safe_path` before it is stored.
asset_target_fn = section_of(main_src, 'def _asset_target', '\ndef ')
check(
    'GUARD: the path goes through _safe_path before the store is written',
    '_asset_target(' in add_file_route
    and '_safe_path(' in asset_target_fn
    and add_file_route.index('_asset_target(') < add_file_route.index('add_project_file('),
    add_file_route[:200],
)

# Uploads have to land in a lasting folder. media_gc prunes attachments/ by age (30 days by
# default) and by total size, while project documents are meant to stay, so they go to Sources.
ui_src = (ROOT / 'dashboard' / 'sessions-ui.js').read_text(encoding='utf-8')
upload_one_fn = section_of(ui_src, 'async function uploadOne', '\n\tasync function')
check(
    'GUARD: project uploads target sources, never attachments',
    "'folder', 'sources'" in upload_one_fn and 'attachments' not in upload_one_fn,
    upload_one_fn[:300],
)
# Only the server knows the real folder name: one brain says "01 - Sources", and the browse
# root may sit above the brain. A name hardcoded in the page would make a second folder.
check(
    'GUARD: the page takes the folder from the path the server sends back',
    'uploaded.path' in upload_one_fn and 'homeCuaBrain' not in ui_src,
    upload_one_fn[:300],
)
upload_route = section_of(main_src, 'async def files_upload', '\n@app.')
check(
    'the upload route maps a logical folder name to the real folder on disk',
    '_THU_MUC_LOGIC' in upload_route and '_resolve_subfolder' in upload_route,
    upload_route[:300],
)
check(
    'it answers with the exact path used, so the caller does not rebuild it',
    '"path":' in upload_route and '"dir":' in upload_route,
    upload_route[:300],
)
check(
    'a folder name outside the known set is refused instead of guessed',
    'Thư mục không hợp lệ' in upload_route,
    upload_route[:300],
)

# Files that already sat in attachments before being attached must be spared as well; the fix
# would otherwise only protect new uploads while older ones still disappear.
check(
    'GUARD: media_gc is handed the attached file paths to keep',
    'all_project_file_paths' in main_src
    and 'giu_path' in (SERVER / 'media_gc.py').read_text(encoding='utf-8'),
)
check(
    'the store can list every path attached to any project',
    'def all_project_file_paths' in sessions_src,
)

add_link_route = section_of(main_src, 'def projects_add_link', '\n@app.')
url_refusal_fn = section_of(main_src, 'def _http_url_refusal', '\n\n\n')
check(
    'GUARD: a link must be http or https',
    '_http_url_refusal(clean)' in add_link_route and '^https?://' in url_refusal_fn,
    add_link_route[:200],
)

# --- A real upload, on top of reading the source --------------------------------------------
# String checks show what the code claims; only an upload shows where the file ends up. The
# classic slip is a brain whose folder is "01 - Sources": a guessed name would create a sibling
# "sources" folder, and the user would not find the file they just sent.
from fastapi.testclient import TestClient  # noqa: E402
import main as main_module  # noqa: E402

brain_dir = tempfile.mkdtemp(prefix='brain-proj-')
sources_dir = os.path.join(brain_dir, '01 - Sources')
os.makedirs(sources_dir, exist_ok=True)
client = TestClient(main_module.app, base_url='http://127.0.0.1')
pdf_reply = client.post(
    '/files/upload',
    data={'brain': brain_dir, 'folder': 'sources'},
    files={'file': ('report.pdf', b'%PDF-1.4 test', 'application/pdf')},
).json()
check(
    'the upload succeeds and reports the path it wrote',
    pdf_reply.get('ok') and pdf_reply.get('path'),
    pdf_reply,
)
check(
    'GUARD: the existing Sources folder is reused, no sibling folder appears',
    sorted(os.listdir(brain_dir)) == ['01 - Sources'],
    sorted(os.listdir(brain_dir)),
)
check('the uploaded file is actually inside it', os.listdir(sources_dir) == ['report.pdf'])
check('the reported path names that folder', '01 - Sources/report.pdf' in pdf_reply.get('path', ''))
bad_folder_reply = client.post(
    '/files/upload',
    data={'brain': brain_dir, 'folder': 'misc'},
    files={'file': ('x.txt', b'x', 'text/plain')},
)
check(
    'an unknown folder name gets a 400 and the brain stays untouched',
    bad_folder_reply.status_code == 400,
    bad_folder_reply.text,
)

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)}: ' + '; '.join(failed_labels))
    raise SystemExit(1)
print('ALL PASS')
