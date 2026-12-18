"""An assistant whose name has diacritics ("mây-work.md") can open Settings, be edited, deleted and
exported, and a NEW assistant gets an ASCII file name.

    python tests/run.py agent_slug_co_dau      (no network, temporary brain)

The bug: on the Colleagues page, the Settings tab of the assistant "Mây Work" always said "This
assistant could not be loaded" although it kept running. Its file is `agents/mây-work.md`:
`_slugify` of old kept the Vietnamese letters, while GET /agents/get (and delete, export) checked
the slug with `valid_slug`, which only accepted plain ASCII, so every assistant named with
diacritics broke in those places. The Studio template set had the same trouble: a sample workflow
calls the verification step `kiem-chung-vien` but the file created was `kiểm-chứng-viên.md`.

What is pinned:
  1. An assistant with diacritics can be read through GET /agents/get, also when the file name on
     disk is decomposed (NFD, macOS) and the browser sends the composed form (NFC).
  2. It can be deleted and exported.
  3. Path-escaping slugs are still refused: `../x`, `a/b`, `..\\x`, empty.
  4. NEW assistants and workflows get ASCII file names; the Studio templates match the names that
     the sample workflows call."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import pathlib
import sys
import tempfile
import unicodedata
from urllib.parse import quote

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agslug-')
import main  # noqa: E402
import skill_router  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def record(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{info!r}]'))
    if not passed:
        _failures.append(label)


BRAIN_DIR = pathlib.Path(tempfile.mkdtemp(prefix='naota-brain-agslug-'))
AGENTS_DIR = BRAIN_DIR / 'agents'
AGENTS_DIR.mkdir(parents=True)


def make_agent(slug, label):
    (AGENTS_DIR / f'{slug}.md').write_text(
        f'---\ntype: agent\nname: {label}\nrole: vai\n---\nPrompt của {label}.', encoding='utf-8'
    )


make_agent('mây-work', 'Mây Work')
make_agent(unicodedata.normalize('NFD', 'người-giải-thích'), 'Người giải thích')
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
brain_q = quote(str(BRAIN_DIR), safe='')


# Read: an assistant whose file name has diacritics must open.
resp = client.get(f"/agents/get?slug={quote('mây-work')}&brain={brain_q}")
record(
    'GET /agents/get đọc được trợ lý tên có dấu',
    resp.status_code == 200 and resp.json().get('prompt') == 'Prompt của Mây Work.',
    (resp.status_code, resp.text[:120]),
)
resp = client.get(
    f"/agents/get?slug={quote(unicodedata.normalize('NFC', 'người-giải-thích'))}&brain={brain_q}"
)
record(
    'file tên dạng tách dấu (NFD) vẫn tìm ra bằng slug dạng dựng sẵn (NFC)',
    resp.status_code == 200 and 'Người giải thích' in resp.json().get('prompt', ''),
    (resp.status_code, resp.text[:120]),
)


# Export works for the same name.
resp = client.get(f"/export?kind=agent&slug={quote('mây-work')}&brain={brain_q}&deps=0")
record(
    'xuất được trợ lý tên có dấu',
    resp.status_code == 200 and resp.content[:2] == b'PK',
    (resp.status_code, resp.text[:120]),
)
# Delete works for the same name.
resp = client.post('/agents/delete', data={'slug': 'mây-work', 'brain': str(BRAIN_DIR)})
record(
    'xoá được trợ lý tên có dấu',
    resp.status_code == 200 and not (AGENTS_DIR / 'mây-work.md').exists(),
    resp.text[:120],
)


# Escaping the agents folder is still refused: path separators, empty, leading dash or dot, drive colon.
for bad_slug in ('../x', 'a/b', '..\\x', 'a\\b', '', '-x', '.hidden', 'x:y'):
    record(f'chặn slug {bad_slug!r}', not skill_router.valid_file_slug(bad_slug))
record(
    'slug skill vẫn chỉ ASCII như cũ',
    not skill_router.valid_slug('mây-work') and skill_router.valid_slug('may-work'),
)


# Creating a new assistant: the file name is ASCII, even though the display name has diacritics.
resp = client.post(
    '/agents', data={'name': 'Đội Mây Work', 'role': 'vai', 'prompt': 'p', 'brain': str(BRAIN_DIR)}
)
record(
    'trợ lý mới đặt tên file không dấu',
    resp.status_code == 200 and (AGENTS_DIR / 'doi-may-work.md').is_file(),
    (resp.status_code, sorted(md_file.name for md_file in AGENTS_DIR.iterdir())),
)
resp = client.post(
    '/workflows', data={'name': 'Quy trình Bống', 'steps': '[]', 'brain': str(BRAIN_DIR)}
)
record(
    'quy trình mới đặt tên file không dấu',
    resp.status_code == 200 and (BRAIN_DIR / 'workflows' / 'quy-trinh-bong.md').is_file(),
    (resp.status_code, resp.text[:120]),
)

SEED_DIR = pathlib.Path(tempfile.mkdtemp(prefix='naota-brain-seed-'))
resp = client.post('/studio/seed', data={'brain': str(SEED_DIR)})
record(
    'bộ mẫu: trợ lý kiểm chứng khớp tên quy trình mẫu gọi (kiem-chung-vien)',
    (SEED_DIR / 'agents' / 'kiem-chung-vien.md').is_file(),
    sorted(md_file.name for md_file in (SEED_DIR / 'agents').glob('*.md')),
)

print()
if _failures:
    print(f'ĐỎ {len(_failures)} mục: ' + ', '.join(_failures))
    sys.exit(1)
print('Tất cả xanh.')
