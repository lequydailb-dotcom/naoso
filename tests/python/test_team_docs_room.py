"""Pictures sent to a team are still accepted once its document list is full (2026-11-12).

    python tests/run.py team_docs_room

Reported by a customer: "up hình tới một lúc nó không cho up nữa". A conversation keeps at most
SESSION_ASSETS_MAX documents and every picture sent to a team uses two slots (the image and its
description), so after roughly 25 picture messages the list was full and each new file vanished
without a word.

- When the list is full, the team's oldest pictures and picture descriptions make room for the
  new file; their files stay on disk. Documents the owner attached are never pushed out.
- If a file still cannot be kept (the owner's documents fill the list) the answer says so.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-team-docs-room-'))

from fastapi.testclient import TestClient  # noqa: E402
import main as M  # noqa: E402
import sessions  # noqa: E402
import team_docs  # noqa: E402

failures = []


def check(name, cond, extra=''):
    shown = f'  [{str(extra)[:500]}]' if not cond and extra != '' else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{shown}")
    if not cond:
        failures.append(name)


LIST_CAP = sessions.SESSION_ASSETS_MAX
brain = Path(tempfile.mkdtemp(prefix='naota-brain-team-docs-room-')).resolve()
for rel, text in (
    ('agents/lan.md', '---\nname: Lan\nrole: Thành viên\n---\nBạn là Lan.\n'),
    ('docs/bang-gia.md', '# Bảng giá\n'),
):
    (brain / rel).parent.mkdir(exist_ok=True)
    (brain / rel).write_text(text, encoding='utf-8')

M._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
client = TestClient(M.app, base_url='http://127.0.0.1:8080')
BRAIN_QUERY = f'?brain={brain}'
chat_store = M.get_store()
M.STAGING.mkdir(parents=True, exist_ok=True)
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'0' * 32


def new_team(name):
    """Create a one-member team and return (team_id, session_id)."""
    payload = {'name': name, 'members': ['lan'], 'leader_slug': 'lan'}
    created = client.post(f'/teams{BRAIN_QUERY}', json=payload).json()['team']
    return created['team_id'], created['session_id']


def stage(name, data=PNG_BYTES):
    """Put a file in the upload staging folder, as the browser upload would."""
    staged_file = M.STAGING / name
    staged_file.write_bytes(data)
    return {'path': str(staged_file), 'name': name}


# The pruning rule by itself.
sample_rows = [
    {'id': 'pic1', 'path': 'attachments/teams/t1/1.png', 'added_at': 1},
    {'id': 'desc1', 'path': 'attachments/teams/t1/1 - mo ta anh.txt', 'added_at': 2},
    {'id': 'brain', 'path': 'docs/bang-gia.md', 'added_at': 0},
    {'id': 'pdf', 'path': 'attachments/teams/t1/hop-dong.pdf', 'added_at': 0.5},
    {'id': 'pic2', 'path': 'attachments/teams/t1/2.JPG', 'added_at': 3},
    {'id': 'desc2', 'path': 'attachments/teams/t1/x - mo ta anh (2).txt', 'added_at': 2.5},
]
check(
    'the oldest picture leaves first',
    team_docs.rows_to_drop(sample_rows, 'attachments/teams/t1', 1) == ['pic1'],
)
check(
    'only pictures and their descriptions may leave, oldest first',
    team_docs.rows_to_drop(sample_rows, 'attachments/teams/t1/', 9)
    == ['pic1', 'desc1', 'desc2', 'pic2'],
)
check(
    "another team's folder is not touched",
    team_docs.rows_to_drop(sample_rows, 'attachments/teams/t2', 3) == [],
)

# A team that is sent one picture after another.
team_id, session_id = new_team('Thiết kế Web')
search = client.get(f'/files/search{BRAIN_QUERY}&mode=name&q=bang-gia').json()
price_list = {'brain_path': search['items'][0]['path'], 'name': 'bang-gia.md'}
contract = stage('hop-dong.txt', 'Hợp đồng'.encode('utf-8'))
client.post(f'/teams/{team_id}/files{BRAIN_QUERY}', json={'attachments': [price_list, contract]})
taken = []
for index in range(LIST_CAP + 15):
    reply = client.post(
        f'/teams/{team_id}/messages{BRAIN_QUERY}',
        json={
            'text': f'ảnh {index}',
            'client_msg_id': f'm{index}',
            'attachments': [stage(f'anh-{index:03d}.png')],
        },
    )
    # Accepted means: the message was posted, names the file, the file is now a team document,
    # and no note warned about files.
    taken.append(
        reply.status_code == 200
        and f'anh-{index:03d}.png' in reply.json().get('text', '')
        and any(
            f['name'] == f'anh-{index:03d}.png' for f in chat_store.list_session_files(session_id)
        )
        and not [note for note in (reply.json().get('notes') or []) if 'file' in note]
    )
check(
    f'all {LIST_CAP + 15} pictures are taken, none dropped and no warning',
    all(taken),
    [index for index, ok in enumerate(taken) if not ok][:5],
)
listed = [f['name'] for f in chat_store.list_session_files(session_id)]
check('the list stays within the cap', len(listed) == LIST_CAP, len(listed))
check(
    'the newest picture is in the list, the oldest left it',
    f'anh-{LIST_CAP + 14:03d}.png' in listed and 'anh-000.png' not in listed,
)
check(
    "the owner's documents are still there",
    'bang-gia.md' in listed and 'hop-dong.txt' in listed,
    listed[:6],
)
check(
    'a picture that left the list is still on disk',
    (brain / 'attachments' / 'teams' / team_id / 'anh-000.png').is_file(),
)
message_texts = [
    m['content']
    for m in client.get(f'/teams/{team_id}/messages{BRAIN_QUERY}&limit=200').json()['messages']
]
check('and its message still names it', any('anh-000.png' in created for created in message_texts))

# A picture description makes room for itself the same way.
import asyncio  # noqa: E402

count_before = len(chat_store.list_session_files(session_id))
add_document = M._team_doc_adder(
    chat_store,
    session_id,
    M._files_rel(M._files_root(str(brain)), brain / 'attachments' / 'teams' / team_id),
)
saved = team_docs.save_description(
    ['anh-moi.png'],
    'Một chiếc xe màu đỏ',
    'Naota',
    dest_dir=brain / 'attachments' / 'teams' / team_id,
    to_rel=lambda staged_file: M._files_rel(M._files_root(str(brain)), Path(staged_file)),
    add=add_document,
    pin=lambda fid: chat_store.set_session_file_pinned(session_id, fid, True),
)
check(
    'a picture description is kept on a full list too',
    bool(saved) and len(chat_store.list_session_files(session_id)) == count_before == LIST_CAP,
    saved,
)

# A list filled with the owner's own documents: the refusal is spoken, not silent.
docs_team_id, docs_session_id = new_team('Tài liệu')
for index in range(LIST_CAP):
    chat_store.add_session_file(
        docs_session_id, f'docs/tai-lieu-{index}.md', f'tai-lieu-{index}.md'
    )
reply = client.post(
    f'/teams/{docs_team_id}/messages{BRAIN_QUERY}',
    json={'text': 'xem ảnh này', 'client_msg_id': 'x1', 'attachments': [stage('khong-vao.png')]},
)
body = reply.json()
check(
    'the message still goes when its file cannot be kept',
    reply.status_code == 200
    and body.get('message_id')
    and 'khong-vao.png' not in body.get('text', ''),
    body,
)
check(
    'and the answer says the file was left out, with the reason and the way out',
    any(
        str(LIST_CAP) in note and 'Info' in note or str(LIST_CAP) in note and 'Thông tin' in note
        for note in body.get('notes') or []
    ),
    body.get('notes'),
)
reply = client.post(
    f'/teams/{docs_team_id}/messages{BRAIN_QUERY}',
    json={'text': '', 'client_msg_id': 'x2', 'attachments': [stage('khong-vao-2.png')]},
)
check(
    "a file alone that cannot be kept is refused with that reason, not 'empty message'",
    reply.status_code == 400 and str(LIST_CAP) in str(reply.json().get('error')),
    reply.json(),
)
check(
    "nothing of the owner's left the list",
    len(chat_store.list_session_files(docs_session_id)) == LIST_CAP,
)

print('')
if failures:
    print(f'RED: {len(failures)}')
    sys.exit(1)
print('All green.')
