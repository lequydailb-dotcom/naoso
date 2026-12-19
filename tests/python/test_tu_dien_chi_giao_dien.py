"""Community dictionaries that exist only for the dashboard (`dashboard/i18n/xx.json`) show up in the language pickers.

    python tests/run.py tu_dien_chi_giao_dien      (NO network)

German arrived as nothing more than `dashboard/i18n/de.json` (CONTRIBUTING.md, Translations,
item 2), while the server registry knows only vi and en. Therefore:
  1. GET /settings leaves `lang_list` as the languages the server itself speaks (reply
     language, voice) and adds `ui_lang_list`: those plus every dashboard dictionary the
     server does not know, so a picker can offer "Deutsch";
  2. broken files and strange file names are never offered;
  3. an unknown `ui_lang` stored on the server still falls back to the registry default. That
     is why the dashboard stores English for a dashboard-only language (pinned in
     tests/js/test_i18n_theo_trinh_duyet.js).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tudien-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import lang_registry as L  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(detail)[:300]}]'))
    if not passed:
        failures.append(label)


def load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


I18N_DIR = ROOT / 'dashboard' / 'i18n'

# 1. The dictionaries that really ship in the repo.
shipped = L.dashboard_only_languages(I18N_DIR)
check(
    'German is offered with its own name',
    {'ma': 'de', 'ten': 'Deutsch', 'ten_en': 'Deutsch', 'chi_giao_dien': True} in shipped,
    shipped,
)
check(
    'vi and en are not repeated as dashboard-only',
    not any(entry['ma'] in ('vi', 'en') for entry in shipped),
    shipped,
)
german_keys = load_json(I18N_DIR / 'de.json')
english_keys = load_json(I18N_DIR / 'en.json')
unknown_keys = [key for key in german_keys if key not in english_keys]
check('de.json only uses keys that exist in en.json', not unknown_keys, unknown_keys[:5])

# 2. A folder full of awkward files: only the sound dictionaries are offered.
scratch_dir = Path(tempfile.mkdtemp(prefix='naota-i18n-'))
AWKWARD_FILES = {
    'fr.json': json.dumps({'_meta.name': 'Français', 'nav.x': 'y'}),
    'pt-br.json': json.dumps({'nav.x': 'y'}),
    'ja.json': '{ broken',
    'x_evil.json': '{}',
    'en.json': '{}',
    'index.js': '',
}
for file_name, body in AWKWARD_FILES.items():
    (scratch_dir / file_name).write_text(body, encoding='utf-8')
offered = {entry['ma']: entry['ten'] for entry in L.dashboard_only_languages(scratch_dir)}
check(
    'valid files offered, a file without _meta.name shows its code',
    offered.get('fr') == 'Français' and offered.get('pt-br') == 'pt-br',
    offered,
)
check(
    "a broken JSON file, an odd file name and the server's own languages are not offered",
    'ja' not in offered and 'x_evil' not in offered and 'en' not in offered,
    offered,
)
check(
    'a missing folder is an empty list, not a crash',
    L.dashboard_only_languages(scratch_dir / 'nope') == [],
)

# 3. The server still turns an unknown code into its default.
check(
    'the server normalises an unknown code to its default (so the dashboard must send English)',
    L.chuan_hoa('de') == '' and L.MAC_DINH == 'vi',
)

# 4. What GET /settings hands to the dashboard.
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

response = TestClient(main.app, base_url='http://127.0.0.1:7777').get('/settings')
settings = response.json()


def codes(key):
    return [entry['ma'] for entry in settings.get(key, [])]


check(f'GET /settings answers ({response.status_code})', response.status_code == 200)
check(
    'lang_list stays the languages the server speaks',
    codes('lang_list') == list(L.LANGS),
    settings.get('lang_list'),
)
check(
    'ui_lang_list = lang_list + German',
    codes('ui_lang_list') == list(L.LANGS) + ['de'],
    settings.get('ui_lang_list'),
)

for source_file in (SERVER / 'lang_registry.py', Path(__file__)):
    check(
        f'no em dash in {source_file.name}',
        chr(0x2014) not in source_file.read_text(encoding='utf-8'),
    )

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
