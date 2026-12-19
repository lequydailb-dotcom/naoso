"""The Connections store in English: the overlay file system/mcp-catalog.en.json.

    python tests/run.py catalog_ban_dich

The base catalog is written in Vietnamese; the English text is an overlay applied while the UI
copy is built (server/catalog_i18n.py). The two files live apart, so drifting apart is SILENT:
add a connector, an input field or a wizard step to the base and forget the translation, and an
English reader sees Vietnamese slipped into the page. This test catches exactly those spots, and
also does one real pass through public_catalog.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-cat-'))
import catalog_i18n  # noqa: E402
import localefmt  # noqa: E402
import mcp_catalog  # noqa: E402

failures = []
VIETNAMESE = re.compile('[ăđơưảãạằắẳẵặầấẩẫậẻẽẹềếểễệỉĩịỏõọồốổỗộờớởỡợủũụừứửữựỳỷỹỵ]', re.I)
DASHES = ('\u2014', '\u2013')


def check(label, passed, detail=''):
    head = 'ok  ' if passed else 'FAIL'
    print(f'{head} {label}' + (f'  [{detail}]' if not passed else ''))
    if not passed:
        failures.append(label)


def has_vi(text):
    return bool(text) and VIETNAMESE.search(text) is not None


def system_file(name):
    return (ROOT / 'system' / name).read_text(encoding='utf-8')


base = {entry['id']: entry for entry in json.loads(system_file('mcp-catalog.json'))['connectors']}
overlay_text = system_file('mcp-catalog.en.json')
overlay = json.loads(overlay_text)['connectors']

unknown = set(overlay) - set(base)
check('bản dịch không nhắc connector không có trong catalog', not unknown, unknown)


def untranslated(cid, entry, tr):
    """Display strings with Vietnamese in the base that the overlay leaves empty."""
    auth = entry.get('auth') or {}
    top = {
        'name': entry.get('name'),
        'description': entry.get('description'),
        'group_line': entry.get('group_line'),
        'risk': entry.get('risk'),
        'guide': auth.get('guide'),
    }
    out = [f'{cid}.{key}' for key, text in top.items() if has_vi(text) and not tr.get(key)]
    tr_fields = tr.get('fields') or {}
    for field in auth.get('fields') or []:
        key = field.get('key')
        tr_field = tr_fields.get(key) or {}
        for part in ('label', 'placeholder'):
            if has_vi(field.get(part)) and not tr_field.get(part):
                out.append(f'{cid}.fields.{key}.{part}')
    return out


def misaligned(cid, entry, tr):
    """Translated lists that are matched by position must have the same length as the base."""
    auth = entry.get('auth') or {}
    out = []
    steps, tr_steps = auth.get('steps') or [], tr.get('steps') or []
    if len(steps) != len(tr_steps) and any(has_vi(s.get('text', '')) for s in steps):
        out.append(f'{cid}.steps {len(steps)}!={len(tr_steps)}')
    links = (auth.get('setup') or {}).get('links') or []
    tr_links = (tr.get('setup') or {}).get('links') or []
    if len(links) != len(tr_links) and any(has_vi(x.get('label', '')) for x in links):
        out.append(f'{cid}.setup.links {len(links)}!={len(tr_links)}')
    return out


missing, uneven = [], []
for cid, entry in base.items():
    tr = overlay.get(cid) or {}
    missing += untranslated(cid, entry, tr)
    uneven += misaligned(cid, entry, tr)
check(
    'mọi chữ hiển thị tiếng Việt của catalog đều có bản tiếng Anh',
    missing == [],
    ', '.join(missing[:6]),
)
check(
    'số bước wizard và link cài đặt khớp bản gốc (khớp theo vị trí)',
    uneven == [],
    ', '.join(uneven[:6]),
)
check(
    'bản tiếng Anh không lẫn chữ Việt',
    not has_vi(overlay_text),
    VIETNAMESE.findall(overlay_text)[:5],
)
check(
    'bản tiếng Anh không dùng em dash / en dash',
    not any(dash in overlay_text for dash in DASHES),
)


# A real run, through the same call the dashboard makes.
def catalog_by_id():
    return {entry['id']: entry for entry in mcp_catalog.public_catalog()}


shown_vi = catalog_by_id()
token = localefmt.dat_ngon_ngu_yeu_cau('en')
shown_en = catalog_by_id()
localefmt.bo_ngon_ngu_yeu_cau(token)
shown_vi_again = catalog_by_id()

if 'botcake' in shown_en:
    botcake = shown_en['botcake']
    check(
        'tiếng Anh: mô tả Botcake ra bản tiếng Anh',
        botcake['description'].startswith('Customers, tags'),
    )
    check(
        'tiếng Anh: nhãn ô nhập cũng dịch',
        "The page's API key" in [f['label'] for f in botcake['fields']],
    )
    check(
        'tiếng Việt: vẫn là bản gốc',
        shown_vi['botcake']['description'] == base['botcake']['description'],
    )
if 'gmail' in shown_en:

    def first_link(entry):
        return entry['setup']['links'][0]['label']

    check(
        'tiếng Anh: nhãn link cài đặt dịch',
        first_link(shown_en['gmail']) == 'Enrol in Developer Preview',
    )
    check(
        'phủ bản dịch KHÔNG làm bẩn catalog gốc đang cache (gọi lại tiếng Việt vẫn ra tiếng Việt)',
        first_link(shown_vi_again['gmail']) == first_link(base['gmail']['auth']),
    )
VISIBLE = ('name', 'description', 'group_line', 'guide', 'risk', 'fields', 'steps', 'setup')
leaky = [
    cid
    for cid, entry in shown_en.items()
    if cid in overlay
    and has_vi(json.dumps({key: entry.get(key) for key in VISIBLE}, ensure_ascii=False))
]
check('tiếng Anh: không còn chữ Việt trong chữ hiển thị của connector có bản dịch', leaky == [])

# A language that IS registered but has no mcp-catalog.<code>.json yet must get English, not
# fall back to Vietnamese. Simulated by letting the registry accept "ja" for the test.
import lang_registry  # noqa: E402

real_normalise = lang_registry.chuan_hoa
real_read_overlay = catalog_i18n._doc_lop_phu


def accept_ja(code):
    return 'ja' if str(code).startswith('ja') else real_normalise(code)


lang_registry.chuan_hoa = accept_ja
try:
    ja = catalog_i18n.lop_phu('ja')
    check(
        'thứ tiếng chưa có file catalog riêng dùng bản tiếng Anh',
        ja is catalog_i18n._doc_lop_phu('en') and bool(catalog_i18n.lop_phu('ja')),
    )
finally:
    lang_registry.chuan_hoa = real_normalise

# A half-translated file for a third language: connectors it lacks must take the English text,
# not drop straight to Vietnamese (found by someone translating the handbook).
catalog_i18n._doc_lop_phu = lambda code: (
    {'botcake': {'description': 'JA'}} if code == 'ja' else real_read_overlay(code)
)
lang_registry.chuan_hoa = accept_ja
try:
    partial = catalog_i18n.lop_phu('ja')
    check(
        'thứ tiếng thứ ba dịch dở: mục đã dịch dùng bản của nó',
        partial['botcake']['description'] == 'JA',
    )
    check(
        'thứ tiếng thứ ba dịch dở: mục chưa dịch dùng bản tiếng Anh',
        partial.get('gmail') == overlay.get('gmail'),
    )
finally:
    catalog_i18n._doc_lop_phu = real_read_overlay
    lang_registry.chuan_hoa = real_normalise
check(
    'ngôn ngữ gốc của catalog thì không phủ gì',
    catalog_i18n.lop_phu(lang_registry.MAC_DINH) == {},
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_catalog_ban_dich: tất cả pass')
