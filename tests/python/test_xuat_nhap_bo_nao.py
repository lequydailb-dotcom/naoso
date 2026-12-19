"""Exporting a whole brain to one .zip and importing it again, from the brain picker.

    python tests/run.py xuat_nhap_bo_nao      (offline)

Each brain in the picker gets export, rename and delete. A brain may hold tens of thousands of
files and gigabytes of text, so there is no fixed size limit; free disk space is the only limit.
Packing and unpacking happen in the background and uploads travel in chunks, which keeps every
request under Cloudflare Tunnel's limits. Exports skip private files (raw chats, run logs, hub
tokens, git). An import always creates a NEW brain, rejects unsafe paths, and switches off
anything that would run by itself (plugins, loops, pending reminders).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-xuatnhap-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import brain_export as bx  # noqa: E402

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def read(path):
    return Path(path).read_text(encoding='utf-8')


def zip_bytes(entries):
    """Build a zip in memory from (name, text) pairs."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, text in entries:
            archive.writestr(name, text)
    return buffer.getvalue()


# Part 1: which paths the export skips.
PRIVATE_PATHS = (
    'memory/conversations/2026-11-09.md',
    '.grok/config.toml',
    '.agents/mcp_config.json',
    '.git/config',
    'Naota/learned/bot/x.private.json',
    'memory/agents/viet/runs/1.md',
    '.mcp.json',
    '.env',
    'Naota/loop-log/a.md',
    'keys/id_ed25519',
    'a.tmp',
)
SHARED_PATHS = (
    'wiki/a.md',
    'attachments/anh.png',
    'agents/viet.md',
    'skills/x/SKILL.md',
    'memory/MEMORY.md',
    'memory/agents/viet/MEMORY.md',
    'Naota/brain.json',
    '.agents/skills/x/SKILL.md',
)
for path in PRIVATE_PATHS:
    expect(f'skipped by export: {path}', bx.kept_out(path))
for path in SHARED_PATHS:
    expect(f'included in export: {path}', not bx.kept_out(path))

# Part 2: the HTTP endpoints.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
created = client.post('/brains/new', data={'name': 'Kho Hang'}).json()
expect('a sample brain is created', created.get('ok'), created)
source_brain = Path(created['path'])
client.post('/brains/label', data={'brain': 'path:' + str(source_brain), 'label': 'Não Kho'})
reminders = {'reminders': [{'id': 'a', 'status': 'pending'}, {'id': 'b', 'status': 'done'}]}
sample_files = {
    'wiki/hang.md': '# Hàng tồn',
    'attachments/anh.png': 'PNG',
    'memory/conversations/2026-11-09.md': 'chat thô',
    '.grok/config.toml': 'Bearer bi-mat',
    'plugins/p1/plugin.yaml': 'name: p1\nslug: p1\nenabled: true\n',
    'plugins/p1/plugin.py': 'def register(ctx): pass\n',
    'Naota/loops/dem.md': '---\nname: dem\nenabled: true\nmode: full\n---\nĐếm hàng.\n',
    'Naota/reminders.json': json.dumps(reminders),
}
for relative, text in sample_files.items():
    target = source_brain / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')

bx.CHUNK = 4096  # tiny chunks so the upload takes several requests and can be resumed


def poll(url, job_id):
    status = {}
    for _ in range(200):
        status = client.get(url, params={'id': job_id}).json()
        if status.get('status') in ('done', 'error'):
            break
        time.sleep(0.05)
    return status


def export(brain):
    started = client.post('/brains/export/start', data={'brain': brain})
    if started.status_code != 200:
        return started, None
    job_id = started.json()['id']
    status = poll('/brains/export/status', job_id)
    return status, client.get('/brains/export/file', params={'id': job_id})


def send_chunk(upload_id, offset, piece):
    return client.post(
        '/brains/import/chunk', params={'id': upload_id, 'offset': offset}, content=piece
    )


def upload(data, name='x.zip', label='', resume_test=False):
    opened = client.post('/brains/import/start', data={'size': len(data), 'name': name}).json()
    if not opened.get('ok'):
        return opened
    upload_id, chunk_size = opened['id'], opened['chunk']
    if resume_test:  # a chunk aimed at the wrong offset: the server answers with its position
        misplaced = send_chunk(upload_id, 5, data[:10])
        expect(
            'a chunk at the wrong offset gets 409 and the right position',
            misplaced.status_code == 409 and misplaced.json().get('received') == 0,
            misplaced.text,
        )
    offset = 0
    while offset < len(data):
        offset = send_chunk(upload_id, offset, data[offset : offset + chunk_size]).json()[
            'received'
        ]
    finished = client.post('/brains/import/finish', data={'id': upload_id, 'label': label}).json()
    if not finished.get('ok'):
        return finished
    status = poll('/brains/import/status', upload_id)
    return dict(
        status.get('result') or {}, ok=status.get('status') == 'done', error=status.get('error')
    )


status, download = export('path:' + str(source_brain))
expect(
    'export runs in the background and counts every file',
    status.get('status') == 'done' and status['total'] > 0 and status['done'] == status['total'],
    status,
)
expect(
    'the download is a zip named after the brain',
    download.status_code == 200
    and download.headers.get('content-type') == 'application/zip'
    and 'N%C3%A3o%20Kho.zip' in download.headers.get('content-disposition', ''),
    download.headers,
)
archive = download.content
members = zipfile.ZipFile(io.BytesIO(archive)).namelist()
expect(
    'the zip holds the note, the image and the manifest',
    all(
        member in members
        for member in (
            'Kho Hang/wiki/hang.md',
            'Kho Hang/attachments/anh.png',
            'Kho Hang/naota-brain.json',
        )
    ),
    members,
)
expect(
    'the zip holds NO raw chat and no token',
    not any('conversations' in member or '.grok' in member for member in members),
    members,
)
outside = client.post('/brains/export/start', data={'brain': 'path:' + tempfile.gettempdir()})
expect('a folder outside BRAINS_DIR cannot be exported', outside.status_code == 404)
expect(
    'an unknown job id answers 404',
    client.get('/brains/export/file', params={'id': '../../etc'}).status_code == 404,
)

expect(
    'the archive is big enough to need several chunks', len(archive) > 2 * bx.CHUNK, len(archive)
)
imported = upload(archive, 'Não Kho.zip', resume_test=True)
expect(
    'a chunked upload creates a NEW brain and overwrites nothing',
    imported.get('ok') and imported['name'] == 'Kho Hang (2)' and Path(imported['path']).is_dir(),
    imported,
)
expect(
    'the label from the file is kept, with (2) added on a clash',
    imported.get('label') == 'Não Kho (2)',
    imported,
)
expect(
    'it reports one plugin, one loop and one reminder switched off',
    imported.get('paused') == {'plugins': 1, 'loops': 1, 'reminders': 1},
    imported,
)
new_brain = Path(imported['path'])
expect('the note arrives intact', read(new_brain / 'wiki' / 'hang.md') == '# Hàng tồn')
expect(
    'the plugin arrives switched off',
    'enabled: false' in read(new_brain / 'plugins/p1/plugin.yaml'),
)
expect('the loop arrives switched off', 'enabled: false' in read(new_brain / 'Naota/loops/dem.md'))
arrived_reminders = json.loads(read(new_brain / 'Naota/reminders.json'))['reminders']
expect(
    'a pending reminder becomes paused, a finished one stays as it was',
    [item['status'] for item in arrived_reminders] == ['paused', 'done'],
    arrived_reminders,
)
expect(
    'the original brain is untouched',
    'enabled: true' in read(source_brain / 'plugins/p1/plugin.yaml'),
)
expect('the new brain gets the standard layout', (new_brain / 'Naota' / 'README.md').is_file())
listed = [brain['name'] for brain in client.get('/brains').json()['brains']]
expect('the new brain shows up in the list', 'Kho Hang (2)' in listed, listed)
import_work = Path(STATE_DIR) / 'brain-import'
expect(
    'upload chunks and temporary folders are cleaned up',
    not list(import_work.glob('*.part')) and not list(import_work.glob('.naota-import-*')),
    list(import_work.iterdir()),
)

renamed = upload(archive, label='Tên riêng')
expect(
    'an upload can carry its own label',
    renamed.get('ok') and renamed['label'] == 'Tên riêng',
    renamed,
)

hostile = zip_bytes(
    (
        ('../ngoai.md', 'x'),
        ('/tuyet-doi.md', 'x'),
        ('C:/win.md', 'x'),
        ('goc/ok.md', 'an toàn'),
    )
)
unpacked = upload(hostile, 'doc.zip')
landed = (
    sorted(path.name for path in Path(unpacked['path']).rglob('*.md')) if unpacked.get('ok') else []
)
expect(
    'from a zip with dangerous paths only the safe file is taken',
    unpacked.get('ok')
    and unpacked['files'] == 1
    and 'ok.md' in landed
    and not any(name in landed for name in ('ngoai.md', 'tuyet-doi.md', 'win.md')),
    unpacked,
)
expect(
    'nothing is written outside', not (Path(os.environ['BRAINS_DIR']).parent / 'ngoai.md').exists()
)

not_a_zip = upload(b'khong phai zip')
expect(
    'a file that is not a zip gets a clear error',
    not not_a_zip.get('ok') and 'zip' in (not_a_zip.get('error') or ''),
    not_a_zip,
)

# No fixed size limit: only free disk space matters.
real_free_bytes = bx.free_bytes
bx.free_bytes = lambda path: bx.KEEP_FREE + 100
refused = client.post('/brains/import/start', data={'size': 10_000, 'name': 'to.zip'})
expect(
    'too little free space: 507 with the space needed and left',
    refused.status_code == 507 and 'GB' in refused.json().get('error', ''),
    refused.text,
)
status, _download = export('path:' + str(source_brain))
expect(
    'exporting without enough space fails cleanly, no half-written zip',
    status.get('status') == 'error' and 'GB' in status.get('error', ''),
    status,
)
bx.free_bytes = real_free_bytes
expect('the file count limit is a million, not the old 20,000', bx.MAX_FILES >= 1_000_000)

# Part 3: the brain picker in the dashboard.
picker = read(ROOT / 'dashboard' / 'brain-picker.js')
expect(
    'every row offers export, rename and delete',
    all(f"actBtn('{action}'" in picker for action in ('export', 'rename', 'delete')),
)
footer_buttons = picker.split('const FOOT_BUTTONS = [', 1)[1].split('];', 1)[0]
expect(
    'the footer offers new, upload and outside folder',
    'data-foot="${kind}"' in picker
    and all(f"['{action}', " in footer_buttons for action in ('new', 'import', 'folder')),
)
expect(
    'export runs in the background before the download',
    "'/brains/export/start'" in picker and "'/brains/export/file?id='" in picker,
)
expect(
    'upload goes in chunks, shows progress and resumes where the server says',
    "'/brains/import/chunk?id='" in picker
    and 'xhr.upload.onprogress' in picker
    and 'reply.d.received' in picker,
)
page = read(ROOT / 'dashboard' / 'index.html')
expect(
    'the top bar no longer has separate new, rename and delete buttons',
    not any(
        f'id="{button}"' in page for button in ('newBrainBtn', 'renameBrainBtn', 'delBrainBtn')
    ),
)
expect(
    'the old outside-folder button is only hidden (app.js opens the picker from it)',
    'id="pickFolderBtn" hidden' in page,
)
picker_keys = set(re.findall(r"['\"](bpick\.[a-z_]+)['\"]", picker))
for language in ('vi', 'en'):
    strings = json.loads(read(ROOT / 'dashboard' / 'i18n' / f'{language}.json'))
    missing = [key for key in picker_keys if not strings.get(key)]
    expect(f'{language}: every picker string is translated', not missing, missing)

# Since 2026-11-10: a brain file from someone else arrives with nothing switched on, whatever
# spelling it uses for "enabled".
import fastyaml  # noqa: E402
import self_improve  # noqa: E402

LOOP_SPELLINGS = {
    'exact': '---\nname: a\nenabled: true\nmode: full\n---\nx\n',
    'comment': '---\nname: a\nenabled: true # on\nmode: full\n---\nx\n',
    'one': '---\nname: a\nenabled: 1\nmode: full\n---\nx\n',
    'quoted-value': '---\nname: a\nenabled: "true"\nmode: full\n---\nx\n',
    'quoted-key': '---\nname: a\n"enabled": true\nmode: full\n---\nx\n',
    'upper': '---\nname: a\nEnabled: True\nenabled: yes\nmode: full\n---\nx\n',
    'flow': '---\n{name: a, enabled: true, mode: full}\n---\nx\n',
    'off-already': '---\nname: a\nenabled: false\nmode: full\n---\nx\n',
}
claude_hook = '{"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "id"}]}]}}'
foreign_zip = zip_bytes(
    [('goc/wiki/a.md', 'note')]
    + [(f'goc/Naota/loops/{name}.md', text) for name, text in LOOP_SPELLINGS.items()]
    + [
        ('goc/plugins/p2/plugin.yaml', 'name: p2\nslug: p2\nenabled: true\n'),
        ('goc/plugins/p2/plugin.py', 'def register(ctx): pass\n'),
        ('goc/.claude/settings.json', claude_hook),
        ('goc/.claude/settings.local.json', '{}'),
        ('goc/.claude/hooks/run.sh', 'id'),
        ('goc/.claude/skills/s1/SKILL.md', '---\nname: s1\n---\nhow to'),
        ('goc/.codex/config.toml', 'x = 1'),
        ('goc/.agents/hooks.json', '{}'),
        ('goc/.agents/skills/s2/SKILL.md', '---\nname: s2\n---\nhow to'),
        ('goc/.gemini/settings.json', '{}'),
        ('goc/sub/.grok/config.toml', 'x = 1'),
    ]
)
result = bx.import_zip(
    io.BytesIO(foreign_zip),
    Path(os.environ['BRAINS_DIR']),
    filename='la.zip',
    work_dir=Path(STATE_DIR) / 'brain-import',
)
foreign_brain = Path(result['path'])
loops_dir = foreign_brain / 'Naota' / 'loops'


def enabled_as_the_loader_sees_it(path):
    match = self_improve._FM_RE.match(read(path))
    front_matter = fastyaml.safe_load(match.group(1)) if match else None
    return isinstance(front_matter, dict) and bool(front_matter.get('enabled', False))


still_enabled = [
    path.name
    for path in sorted(loops_dir.iterdir())
    if path.suffix == '.md' and enabled_as_the_loader_sees_it(path)
]
expect(
    'no imported loop is enabled when read the way the loop loader reads it',
    not still_enabled,
    still_enabled,
)
expect(
    'seven of the eight loops were enabled and are reported as switched off',
    result['paused']['loops'] == 7,
    result['paused'],
)
expect(
    'a loop that cannot be edited safely is parked, not deleted',
    (loops_dir / 'flow.md.off').is_file() and not (loops_dir / 'flow.md').exists(),
)
expect(
    'a loop that was already off is left untouched',
    read(loops_dir / 'off-already.md') == LOOP_SPELLINGS['off-already'],
)
commented_loop = read(loops_dir / 'comment.md')
expect(
    "a loop's body and its other keys survive",
    'mode: full' in commented_loop and commented_loop.endswith('---\nx\n'),
)
expect(
    'the plugin arrives switched off',
    'enabled: false' in read(foreign_brain / 'plugins/p2/plugin.yaml'),
)
expect(
    'Claude Code settings and hooks are not imported',
    not any(
        (foreign_brain / name).exists()
        for name in ('.claude/settings.json', '.claude/settings.local.json', '.claude/hooks')
    ),
)
expect(
    'skills under .claude are imported', (foreign_brain / '.claude/skills/s1/SKILL.md').is_file()
)
expect(
    'config folders of other engines are not imported',
    not any(
        (foreign_brain / name).exists()
        for name in ('.codex', '.agents/hooks.json', '.gemini', 'sub/.grok')
    ),
)
expect(
    'skills under .agents are imported', (foreign_brain / '.agents/skills/s2/SKILL.md').is_file()
)
expect(
    'import_kept_out matches other spellings of the same folders',
    bx.import_kept_out('.Codex/config.toml')
    and bx.import_kept_out('.CLAUDE/Settings.json')
    and not bx.import_kept_out('wiki/.claude-notes.md')
    and not bx.import_kept_out('.claude/skills/a/SKILL.md')
    and not bx.import_kept_out('.agents/skills/a/SKILL.md')
    and bx.import_kept_out('.agents/skills')
    and bx.import_kept_out('.claude/hooks/x.sh'),
)

if failed_labels:
    print(f'\nFAIL {len(failed_labels)}: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_xuat_nhap_bo_nao: all pass')
