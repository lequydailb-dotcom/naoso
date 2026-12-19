"""Team sharing over HTTP: GET /teams/{id}/export then POST /teams/import, on the real app with
no model behind it.

Run:
    python tests/run.py team_share_routes
"""

import _paths  # noqa: F401  (puts server/ on sys.path; must precede tempfile)
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-share-')
SOURCE = Path(tempfile.mkdtemp(prefix='naota-team-share-src-'))
TARGET = Path(tempfile.mkdtemp(prefix='naota-team-share-dst-'))


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


# Source brain: two partners, one carrying a model pin and a key that export must strip, plus the
# skill that partner lists.
write(
    SOURCE / 'skills' / 'viet-email' / 'SKILL.md',
    '---\nname: viet-email\ngroup: Marketing\n---\nViết email.\n',
)
write(
    SOURCE / 'agents' / 'lan.md',
    '---\nname: Lan\nrole: Marketing\nmodel: claude-opus\nskills:\n- viet-email\n---\n'
    'Key sk-ant-api03-SECRETSECRETSECRET.\n',
)
write(SOURCE / 'agents' / 'minh.md', '---\nname: Minh\nrole: Sales\n---\nBạn là Minh.\n')
# Target brain already has its own Minh, which import has to leave alone.
write(TARGET / 'agents' / 'minh.md', '---\nname: Minh của tôi\n---\nGiữ nguyên.\n')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  {extra}' if extra and not cond else ''))
    if not cond:
        fails.append(name)


def import_bundle(payload, preview=False):
    form = {'brain': str(TARGET)}
    if preview:
        form['preview'] = '1'
    return client.post('/teams/import', data=form, files=payload)


# Nothing may start a real job run during the test.
main._TEAM_API.deps.spawn = lambda job: None
client = TestClient(main.app, base_url='http://127.0.0.1:8080')

created = client.post(
    f'/teams?brain={SOURCE}',
    json={
        'name': 'Team Marketing',
        'description': 'Chạy quảng cáo',
        'members': ['lan', 'minh'],
        'leader_slug': 'lan',
    },
)
check('team created', created.status_code == 200, created.text[:200])
team_id = created.json()['team']['team_id']

exported = client.get(f'/teams/{team_id}/export?brain={SOURCE}')
check(
    'export answers a zip',
    exported.status_code == 200 and exported.headers['content-type'] == 'application/zip',
    exported.text[:200],
)
bundle = zipfile.ZipFile(io.BytesIO(exported.content))
manifest = json.loads(bundle.read('naota-team.json'))
check(
    'manifest names members and leader',
    sorted(manifest['members']) == ['lan', 'minh']
    and manifest['leader'] == 'lan'
    and manifest['name'] == 'Team Marketing',
)
shared_lan = bundle.read('agents/lan.md').decode()
check('partner file cleaned', 'model:' not in shared_lan and 'SECRETSECRET' not in shared_lan)
check('member skill included', 'skills/viet-email/SKILL.md' in bundle.namelist())
check('unknown team refused', client.get(f'/teams/nope/export?brain={SOURCE}').status_code == 404)

upload = {'file': ('team.naota.zip', exported.content, 'application/zip')}
preview = import_bundle(upload, preview=True)
check(
    'preview lists the team',
    preview.status_code == 200 and sorted(preview.json().get('members') or []) == ['lan', 'minh'],
    preview.text[:200],
)
check('preview writes nothing', not (TARGET / 'agents' / 'lan.md').exists())

imported = import_bundle(upload)
outcome = imported.json()
check(
    'import builds the team',
    imported.status_code == 200
    and outcome.get('ok')
    and outcome['team']['name'] == 'Team Marketing',
    imported.text[:300],
)
check(
    'new partner imported, existing kept',
    'agent:lan' in outcome['imported']
    and 'agent:minh' in outcome['kept']
    and 'Minh của tôi' in (TARGET / 'agents' / 'minh.md').read_text(encoding='utf-8'),
)
check('skill imported', (TARGET / 'skills' / 'viet-email' / 'SKILL.md').is_file())
listing = client.get(f'/teams?brain={TARGET}').json()
check(
    'team listed in the new brain',
    any(t['name'] == 'Team Marketing' for t in listing.get('teams', [])),
)
garbage = import_bundle({'file': ('x.zip', b'not a zip', 'application/zip')})
check('a non-team file is refused', garbage.status_code == 400)

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
