"""Repairing .md notes that the old WYSIWYG save loop damaged.

    python tests/python/test_sua_md_hong.py

Saving a note through the old visual editor broke two things (see server/md_repair.py): the
`---` frontmatter fence turned into `* * *`, and backslashes doubled up on every save. The save
path is fixed; notes already damaged need repairing.

The strictest part here is not "can it repair" but "it must NEVER repair the wrong thing": this
code rewrites the user's own notes, so an over-eager match is worse than leaving a broken file.
Every rule therefore has a negative case aimed at exactly that rule.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-suamd-'))

import main  # noqa: E402
import md_repair  # noqa: E402

DASHBOARD = ROOT / 'dashboard'
console_js = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def issues(text):
    return md_repair.tim_van_de(text)


def repaired(text):
    return md_repair.sua(text)[0]


BOTH_PROBLEMS = [md_repair.FRONTMATTER, md_repair.DAU_THOAT]

# ---- 1. detection: the damage is recognised ----
DAMAGED = (
    '* * *\n\nstatus: active  \npriority: high  \n\n* * *\n\n'
    '# Kế Hoạch\n\n## 1\\\\. Tóm tắt\n\n-   Mục A\n'
)
check('thấy cả hai vấn đề trong file hỏng thật', issues(DAMAGED) == BOTH_PROBLEMS)

fixed_text, changes = md_repair.sua(DAMAGED)
check(
    'dựng lại đúng khối frontmatter',
    fixed_text.startswith('---\nstatus: active\npriority: high\n---\n\n# Kế Hoạch'),
)
trailing_spaces = ('active  \n', 'high  \n')
check(
    'bỏ dấu cách thừa cuối dòng frontmatter (vết <br> của turndown)',
    all(leftover not in fixed_text for leftover in trailing_spaces),
)
check("gỡ dấu gạch chéo dồn: '1\\\\.' về '1.'", '## 1. Tóm tắt' in fixed_text)
check('báo đúng những gì đã sửa', changes == BOTH_PROBLEMS)
check('CANARY: chữa xong thì sạch, chạy lại không còn gì để sửa', issues(fixed_text) == [])
check('chữa hai lần cho ra y hệt (không tự phá tiếp)', repaired(fixed_text) == fixed_text)

# turndown escaped the YAML list items to "\- x".
ESCAPED_LIST = '* * *\n\ntype: wiki  \ntags:  \n\\- một  \n\\- hai  \n\n* * *\n\n# Note\n'
list_result = repaired(ESCAPED_LIST)
check(
    'khôi phục cả mục danh sách trong frontmatter',
    list_result.startswith('---\ntype: wiki\ntags:\n- một\n- hai\n---\n'),
)
check('giữ nguyên phần thân sau frontmatter', '# Note\n' in repaired(ESCAPED_LIST))

# ---- 2. never repair the wrong thing (the part that matters most) ----
HEALTHY = '---\nstatus: ok\n---\n\n# Note\n'
RULE_MID_POST = '# Bài\n\n* * *\n\nĐoạn sau.\n'
check('file frontmatter còn LÀNH: không đụng vào', issues(HEALTHY) == [])
check('đường kẻ ngang GIỮA bài: không phải frontmatter', issues(RULE_MID_POST) == [])
prose_between_rules = '* * *\n\nĐây là một câu văn bình thường.\n\n* * *\n\n# Bài\n'
check('`* * *` ở đầu nhưng bên trong KHÔNG giống YAML: để yên', issues(prose_between_rules) == [])
check(
    '`* * *` mở mà không có dòng đóng: để yên',
    issues('* * *\n\nstatus: active\n\n# Bài\n') == [],
)
single_escape = 'Gõ \\* để in sao\n'
check(
    'CANARY: MỘT dấu gạch chéo là hợp lệ, KHÔNG được gỡ',
    issues('## 1\\. Tóm tắt\n') == [] and repaired(single_escape) == single_escape,
)
windows_path = 'C:\\\\Users\\\\note.md\n'
check(
    'gạch chéo trước chữ thường (đường dẫn Windows) không bị đụng',
    repaired(windows_path) == windows_path,
)
check(
    'file rỗng / chỉ có chữ: không nhận nhầm',
    issues('') == [] and issues('Xin chào.\n') == [],
)

# ---- 3. endpoints: scanning never writes, repairing writes the right files ----
scratch = Path(tempfile.mkdtemp(prefix='naota-suamd-brain-')).resolve()
brain_dir = scratch / 'brains' / 'Bộ Não'
sources_dir = brain_dir / '06 - Sources'
sources_dir.mkdir(parents=True)
broken_note = sources_dir / 'ke-hoach.md'
healthy_note = brain_dir / 'note-lanh.md'
rule_note = brain_dir / 'hr-giua-bai.md'
broken_note.write_text(DAMAGED, encoding='utf-8')
healthy_note.write_text('---\nstatus: ok\n---\n\n# Lành\n', encoding='utf-8')
rule_note.write_text(RULE_MID_POST, encoding='utf-8')

main._brain_root = lambda brain: str(brain_dir)
main.BRAINS_DIR = str(scratch / 'brains')
os.environ['NAOTA_HOST'] = '0.0.0.0'  # a public host caps file access at the brain root
for name in ('NAOTA_FILES_ROOT', 'NAOTA_REQUIRE_LOGIN'):
    os.environ.pop(name, None)


def read(path):
    return path.read_text(encoding='utf-8')


scan = asyncio.run(main.files_md_hong(brain='brain'))
check(
    'soi: chỉ liệt file thật sự hỏng', [item['name'] for item in scan['items']] == ['ke-hoach.md']
)
check(
    'soi: nói bằng tiếng người, không phải mã lỗi', 'khối thuộc tính' in scan['items'][0]['mo_ta']
)
check('CANARY: soi KHÔNG ghi gì lên đĩa', read(broken_note) == DAMAGED)

untouched_before = (read(healthy_note), read(rule_note))
repair_all = asyncio.run(main.files_md_hong_sua(brain='brain', paths=''))
check(
    'chữa: báo đúng số file đã sửa',
    repair_all.get('ok') and len(repair_all['da_sua']) == 1 and not repair_all['loi'],
)
check('chữa: file trên đĩa đã đúng', read(broken_note).startswith('---\nstatus: active'))
check(
    'CANARY: file lành không bị đụng tới',
    (read(healthy_note), read(rule_note)) == untouched_before,
)

rescan = asyncio.run(main.files_md_hong(brain='brain'))
check('chữa xong thì soi lại sạch trơn', rescan['items'] == [])

# Selective repair: only the listed path is touched.
broken_note.write_text(DAMAGED, encoding='utf-8')
second_note = sources_dir / 'note-2.md'
second_note.write_text(DAMAGED, encoding='utf-8')
second_rel = main._files_rel(main._files_root('brain'), second_note)
picked = asyncio.run(main.files_md_hong_sua(brain='brain', paths=json.dumps([second_rel])))
check(
    'chữa theo danh sách: đúng một file được chọn',
    len(picked['da_sua']) == 1 and picked['da_sua'][0]['name'] == 'note-2.md',
)
check('CANARY: file KHÔNG nằm trong danh sách vẫn nguyên trạng', read(broken_note) == DAMAGED)


# ---- 4. the Files page scans on entry and stays silent when all is well ----
def console_has(*snippets):
    return all(snippet in console_js for snippet in snippets)


check(
    'trang Tệp tin tự soi khi vào (không bắt người dùng đi tìm nút)',
    console_has('async function soiMdHong()', 'soiMdHong();'),
)
check(
    'CANARY: không có file hỏng thì KHÔNG vẽ gì cả',
    console_has('if (!list.length || !fixEl.isConnected) return;'),
)
check(
    'server cũ chưa có endpoint thì im lặng, không hiện lỗi', console_has('if (!resp.ok) return;')
)
check('có nút chữa hết và nút để sau', console_has('id="fmFixGo"', 'id="fmFixNo"'))
check('chữa xong thì nạp lại danh sách file', console_has('if (fixedCount) load(cur);'))
# Dashboard wording now lives in the i18n dictionary and the .js only calls window.t("key"),
# so both halves are checked: console.js counts data.loi and uses the key, and vi.json still
# holds the sentence about files that could not be written.
vietnamese = json.loads((DASHBOARD / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
check(
    'báo cả số file chữa hỏng chứ không nuốt đi',
    console_has('data.loi || []', 'cs.fm_fix_done_c')
    and 'không ghi được' in vietnamese.get('cs.fm_fix_done_c', ''),
)

print()
if failures:
    print(f'FAIL - test_sua_md_hong: {len(failures)} lỗi: ' + ', '.join(failures))
    raise SystemExit(1)
print('OK - test_sua_md_hong: tất cả pass')
