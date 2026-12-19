"""Brain seed files follow the language the user picks.

    python tests/run.py brain_seed_ngon_ngu

The default brain is created at server start, before Naota knows which language the user reads,
so it comes out in Vietnamese. Once the user settles the interface language, every seed file that
is STILL UNTOUCHED gets rewritten in that language. "Untouched" is decided by an exact character
comparison with the seed text, so the fragile part is the Vietnamese copy in brain_seed_i18n.py
drifting away from the original constants in main.py / meta_tools.py: a single differing character
and no file is recognised any more, without any error.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-seed-'))
import brain_seed_i18n as bs  # noqa: E402
import localefmt  # noqa: E402
import meta_tools  # noqa: E402

failures = []
VIETNAMESE_MARKS = re.compile('[ăđơưảãạằắẳẵặầấẩẫậẻẽẹềếểễệỉĩịỏõọồốổỗộờớởỡợủũụừứửữựỳỷỹỵ]', re.I)
SEEDS = bs.HAT_GIONG


def check(label, passed, detail=''):
    print(f"{'ok  ' if passed else 'FAIL'} {label}" + ('' if passed else f'  [{detail}]'))
    if not passed:
        failures.append(label)


# The original constants are read straight out of main.py's source; importing all of main just
# for three strings would be far too heavy.
main_code = (SERVER / 'main.py').read_text(encoding='utf-8')


def constant_in_main(name):
    found = re.search(rf'^{name} = \(\n(.*?)\n\)', main_code, re.S | re.M)
    if not found:
        return None
    return eval('(' + found.group(1) + ')')  # noqa: S307 - text taken from this repo's own code


ORIGINALS = (
    ('dashboard', constant_in_main('DASHBOARD_SEED')),
    ('memory', constant_in_main('MEMORY_SEED')),
    ('naota_readme', constant_in_main('NAOTA_README')),
    ('wiki_index', meta_tools._WIKI_INDEX),
    ('wiki_log', meta_tools._WIKI_LOG),
    ('open_questions', meta_tools._OPEN_QUESTIONS),
    ('session_handoff', meta_tools._SESSION_HANDOFF),
)
for key, original in ORIGINALS:
    check(
        f"bản tiếng Việt của '{key}' giống từng ký tự hằng số gốc",
        SEEDS[key]['vi'] == original,
    )
for key, versions in SEEDS.items():
    both = versions['en'] + versions['vi']
    check(f"'{key}': bản tiếng Anh không lẫn chữ Việt", not VIETNAMESE_MARKS.search(versions['en']))
    check(f"'{key}': không em dash / en dash", '\u2014' not in both and '\u2013' not in both)

memory_slot = bs.GIU_CHO_BO_NHO
check('giữ chỗ bộ nhớ: nhận bản tiếng Việt', memory_slot.search(SEEDS['memory']['vi']))
check('giữ chỗ bộ nhớ: nhận bản tiếng Anh', memory_slot.search(SEEDS['memory']['en']))

# chon() picks the language of the device making the request.
dashboard_vi = SEEDS['dashboard']['vi']
check('chon(): không cookie -> tiếng Việt như cũ', bs.chon(dashboard_vi) == dashboard_vi)
language_token = localefmt.dat_ngon_ngu_yeu_cau('en')
check('chon(): cookie en -> tiếng Anh', bs.chon(dashboard_vi) == SEEDS['dashboard']['en'])
own_note = '# Ghi chú riêng\n'
check('chon(): chuỗi lạ trả nguyên văn', bs.chon(own_note) == own_note)
localefmt.bo_ngon_ngu_yeu_cau(language_token)

# doi_ngon_ngu() rewrites only the files nobody edited.
brain_root = Path(tempfile.mkdtemp(prefix='brain-'))
seed_paths = bs._vi_tri(brain_root)
for key, path in seed_paths.items():
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SEEDS[key]['vi'], encoding='utf-8')
seed_paths['wiki_log'].write_text(
    SEEDS['wiki_log']['vi'] + '## [2026-10-02] ingest | Sổ tay\n', encoding='utf-8'
)


def read_seed(key):
    return seed_paths[key].read_text(encoding='utf-8')


rewritten = bs.doi_ngon_ngu(brain_root, 'en')
check(
    'đổi sang en: mọi file còn nguyên được viết lại',
    set(rewritten) == set(SEEDS) - {'wiki_log'},
    rewritten,
)
check('đổi sang en: Dashboard ra tiếng Anh', read_seed('dashboard') == SEEDS['dashboard']['en'])
check('file người dùng đã sửa thì KHÔNG đụng', 'Sổ tay' in read_seed('wiki_log'))
check(
    'đổi lại sang vi được (người dùng đổi ý)',
    'dashboard' in bs.doi_ngon_ngu(brain_root, 'vi')
    and read_seed('dashboard') == SEEDS['dashboard']['vi'],
)
check('đã đúng ngôn ngữ thì không ghi gì', bs.doi_ngon_ngu(brain_root, 'vi') == [])
check(
    'mã rác thì không làm gì',
    bs.doi_ngon_ngu(brain_root, '') == [] and bs.doi_ngon_ngu(brain_root, 'xx') == [],
)

# Server wiring: files are created through chon(), saving the language triggers the rewrite, and
# learn.py understands the memory placeholder line.
for constant in ('MEMORY_SEED', 'NAOTA_README', 'DASHBOARD_SEED'):
    check(
        f'main.py ghi {constant} qua brain_seed_i18n.chon()',
        f'brain_seed_i18n.chon({constant})' in main_code,
    )
SAVE_THEN_SWITCH = r'locale\["ui_lang"\] = [^\n]*\n(?:[^\n]*\n){0,6}?\s*_doi_ngon_ngu_hat_giong\(locale\["ui_lang"\]\)'
check(
    'lưu ui_lang thì đổi ngôn ngữ file hạt giống của mọi brain',
    re.search(SAVE_THEN_SWITCH, main_code),
)
check(
    'meta_tools ghi file điều hướng wiki qua brain_seed_i18n.chon()',
    'brain_seed_i18n.chon(content)' in (SERVER / 'meta_tools.py').read_text(encoding='utf-8'),
)
learn_code = (SERVER / 'learn.py').read_text(encoding='utf-8')
check('learn.py thay dòng giữ chỗ bộ nhớ ở mọi ngôn ngữ', 'GIU_CHO_BO_NHO' in learn_code)
replaced = memory_slot.sub(lambda _m: r'- [a\1](facts/a.md)', SEEDS['memory']['en'], count=1)
check(
    'thay bằng hàm, không bằng chuỗi (ký ức có dấu \\ không vỡ)',
    replaced.count('a\\1') == 1,
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_brain_seed_ngon_ngu: tất cả pass')
