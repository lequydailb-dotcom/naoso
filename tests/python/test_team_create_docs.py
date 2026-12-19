"""Attaching documents while a team is created, and adding brain files to a team without a new upload.

    python tests/run.py team_create_docs

Added 2026-11-12. A customer complained "tạo team mới thì lại phải up lại các file": the files
were in the brain already, there was just no way to pick them. The owner asked for it at creation
time: "làm phần này khi tạo team luôn, thêm file và thêm link tài liệu".

- POST /teams accepts `attachments` (a staged upload given by `path`, or a brain file given by
  `brain_path`, which is what /files/search returns) and `links`. The team is created regardless
  and the answer reports what was added and how many items were refused.
- POST /teams/{id}/files accepts the same `brain_path` form (used by the Info tab's search).
- Paths outside the brain and links that are not http(s) are never accepted; resending the
  create request adds nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-team-create-docs-'))

from fastapi.testclient import TestClient  # noqa: E402
import main as M  # noqa: E402

failures = []


def check(name, cond, extra=''):
    shown = f'  [{str(extra)[:500]}]' if not cond and extra != '' else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{shown}")
    if not cond:
        failures.append(name)


brain = Path(tempfile.mkdtemp(prefix='naota-brain-team-create-docs-')).resolve()
BRAIN_FILES = {
    'agents/lan.md': '---\nname: Lan\nrole: Thành viên\n---\nBạn là Lan.\n',
    'docs/bang-gia.md': '# Bảng giá\nRửa xe 100k\n',
    'docs/quy-trinh.md': '# Quy trình\n',
}
for rel, text in BRAIN_FILES.items():
    (brain / rel).parent.mkdir(exist_ok=True)
    (brain / rel).write_text(text, encoding='utf-8')
outside = Path(tempfile.mkdtemp(prefix='naota-outside-')) / 'secret.md'
outside.write_text('not for a team', encoding='utf-8')

M._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
client = TestClient(M.app, base_url='http://127.0.0.1:8080')
BRAIN_QUERY = f'?brain={brain}'
chat_store = M.get_store()


def search_path(name):
    """The brain path /files/search gives for the first file whose name matches."""
    url = f'/files/search{BRAIN_QUERY}&mode=name&limit=20&q={name}'
    return client.get(url).json()['items'][0]['path']


def team_documents(session_id):
    """(file names, link urls) the Info tab of a team's chat shows."""
    assets = client.get(f'/sessions/{session_id}/assets{BRAIN_QUERY}').json()
    file_names = [entry['name'] for entry in assets['files']]
    link_urls = [link['url'] for link in assets['links']]
    return file_names, link_urls


def matching_names(words):
    url = f'/files/search{BRAIN_QUERY}&mode=name&limit=20'
    items = client.get(url, params={'q': words}).json()['items']
    return [item['name'] for item in items]


# Search: the words as a person would type them.
check(
    "several words find a name that holds them all, whatever sits between ('bảng giá' -> bang-gia.md)",
    matching_names('bảng giá') == ['bang-gia.md'] and matching_names('gia bang') == ['bang-gia.md'],
    (matching_names('bảng giá'), matching_names('gia bang')),
)
check(
    'one word and a word that is not there behave as before',
    matching_names('quy') == ['quy-trinh.md'] and matching_names('bảng lương') == [],
    (matching_names('quy'), matching_names('bảng lương')),
)

# A new team gets a brain file, an uploaded file and a link at once (plus some that must bounce).
M.STAGING.mkdir(parents=True, exist_ok=True)
staged = M.STAGING / 'hop-dong.txt'
staged.write_text('Hợp đồng mẫu', encoding='utf-8')
price_path = search_path('bang-gia')
created = client.post(
    f'/teams{BRAIN_QUERY}',
    json={
        'name': 'Thiết kế Web',
        'members': ['lan'],
        'leader_slug': 'lan',
        'client_req_id': 'req-1',
        'attachments': [
            {'brain_path': price_path, 'name': 'bang-gia.md'},
            {'path': str(staged), 'name': 'hop-dong.txt'},
            {'brain_path': '../../../etc/passwd', 'name': 'passwd'},
            {'path': str(outside), 'name': 'secret.md'},
        ],
        'links': [
            'https://docs.google.com/document/d/1',
            'javascript:alert(1)',
            'https://docs.google.com/document/d/1',
        ],
    },
)
created_body = created.json()
check(
    'the team is created',
    created.status_code == 200 and created_body.get('ok') and created_body['team']['team_id'],
    created_body,
)
documents = created_body.get('documents') or {}
check(
    'the brain file and the upload went in',
    sorted(entry['name'] for entry in documents.get('files', []))
    == ['bang-gia.md', 'hop-dong.txt'],
    documents,
)
check(
    'one link went in (the repeat counts once, the javascript: one is refused)',
    documents.get('links') == 1,
    documents,
)
check(
    'the answer counts what did not go in: two bad paths and one bad link',
    documents.get('failed') == 3,
    documents,
)
team_id, session_id = created_body['team']['team_id'], created_body['team']['session_id']
doc_files, doc_links = team_documents(session_id)
check('the Info tab lists both files', {'bang-gia.md', 'hop-dong.txt'} <= set(doc_files), doc_files)
check('and the link', doc_links == ['https://docs.google.com/document/d/1'], doc_links)
check(
    'nothing from outside the brain got in',
    'secret.md' not in doc_files and 'passwd' not in doc_files,
    doc_files,
)
file_rows = {entry['name']: entry for entry in chat_store.list_session_files(session_id)}
check(
    'text files are pinned, so member turns read them from the first message',
    file_rows.get('bang-gia.md', {}).get('pinned')
    and file_rows.get('hop-dong.txt', {}).get('pinned'),
    file_rows,
)
check(
    'the brain file stays where it is (no copy)',
    (brain / 'docs' / 'bang-gia.md').is_file()
    and not (brain / 'attachments' / 'teams' / team_id / 'bang-gia.md').exists(),
)
check(
    "the upload is copied into the brain, under the team's folder",
    (brain / 'attachments' / 'teams' / team_id / 'hop-dong.txt').is_file(),
)
docs_block = M._team_docs_block(M._TEAM_API.teams().get(team_id))
check(
    'a member turn is told about the documents',
    'bang-gia.md' in docs_block and 'docs.google.com' in docs_block,
    docs_block[:300],
)

# Repeating the create request adds nothing.
resent = client.post(
    f'/teams{BRAIN_QUERY}',
    json={
        'name': 'Thiết kế Web',
        'members': ['lan'],
        'leader_slug': 'lan',
        'client_req_id': 'req-1',
        'attachments': [{'brain_path': search_path('quy-trinh'), 'name': 'quy-trinh.md'}],
        'links': ['https://example.com/again'],
    },
)
resent_body = resent.json()
check(
    'a resend returns the team already made',
    resent_body.get('duplicate') is True and resent_body['team']['team_id'] == team_id,
    resent_body,
)
check(
    'and adds no document',
    'documents' not in resent_body and team_documents(session_id) == (doc_files, doc_links),
    team_documents(session_id),
)

# Without documents, creation works exactly as it used to.
plain_created = client.post(
    f'/teams{BRAIN_QUERY}',
    json={'name': 'Không tài liệu', 'members': ['lan'], 'leader_slug': 'lan'},
)
check(
    'no documents asked: no `documents` in the answer',
    plain_created.status_code == 200 and 'documents' not in plain_created.json(),
    plain_created.json(),
)

# Even when every document fails, the team itself is kept.
broken_docs = client.post(
    f'/teams{BRAIN_QUERY}',
    json={
        'name': 'Hỏng tài liệu',
        'members': ['lan'],
        'leader_slug': 'lan',
        'attachments': [{'brain_path': 'docs/khong-co.md', 'name': 'x'}],
        'links': ['ftp://a.b/c'],
    },
)
broken_body = broken_docs.json()
check(
    'the team still exists when no document could be added',
    broken_docs.status_code == 200
    and broken_body['team']['team_id']
    and broken_body['documents'] == {'files': [], 'links': 0, 'failed': 2},
    broken_body,
)

# No more than CREATE_DOCS_MAX of each kind is taken.
import team_api  # noqa: E402

too_many_links = [f'https://example.com/{item}' for item in range(team_api.CREATE_DOCS_MAX + 5)]
capped = client.post(
    f'/teams{BRAIN_QUERY}',
    json={'name': 'Nhiều link', 'members': ['lan'], 'leader_slug': 'lan', 'links': too_many_links},
)
check(
    'links beyond the cap are left out',
    capped.json()['documents']['links'] == team_api.CREATE_DOCS_MAX,
    capped.json().get('documents'),
)

# From the Info tab, a brain file is added to a team that already exists.
plain_team_id, plain_session_id = (
    plain_created.json()['team']['team_id'],
    plain_created.json()['team']['session_id'],
)
attached = client.post(
    f'/teams/{plain_team_id}/files{BRAIN_QUERY}',
    json={'attachments': [{'brain_path': search_path('quy-trinh'), 'name': 'quy-trinh.md'}]},
)
check(
    'POST /teams/{id}/files takes a brain file by its search path',
    attached.status_code == 200
    and [entry['name'] for entry in attached.json()['files']] == ['quy-trinh.md'],
    attached.json(),
)
check(
    "and it shows in that team's documents",
    'quy-trinh.md' in team_documents(plain_session_id)[0],
    team_documents(plain_session_id),
)
escaped = client.post(
    f'/teams/{plain_team_id}/files{BRAIN_QUERY}',
    json={'attachments': [{'brain_path': '../outside.md', 'name': 'o'}]},
)
check('a path that leaves the brain is refused', escaped.status_code == 400, escaped.json())

print('')
if failures:
    print(f'RED: {len(failures)}')
    sys.exit(1)
print('All green.')
