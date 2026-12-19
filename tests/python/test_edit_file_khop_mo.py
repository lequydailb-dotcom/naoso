"""`naota_edit_file`: sửa từng đoạn, khớp mờ, báo lỗi để model tự sửa, kiểm lỗi sau khi sửa.

Chạy: python tests/run.py edit_file_khop_mo

Nhờ công cụ này mà engine API của Naota sửa được code mà không phải viết lại cả file. Ba điều
phải giữ nguyên:
  - **Khớp đúng từng chữ luôn được ưu tiên.** Khớp mờ chỉ để đỡ các lệch nhỏ: thụt lề, khoảng
    trắng, dấu nháy cong, "\\n" bị escape hai lần. Khi khớp mờ, thụt lề của đoạn mới đi theo file
    chứ không theo model.
  - **Không đoán mò.** Khớp nhiều chỗ mà không có replace_all thì từ chối và chỉ ra từng vị trí;
    hai chiến lược "tương tự" không bao giờ được chạy cùng replace_all.
  - **Gửi lại một lần sửa đã áp thì không áp thêm lần nữa.**
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
from pathlib import Path
from tempfile import mkdtemp
import os

os.environ.setdefault('NAOTA_STATE_DIR', mkdtemp(prefix='naota-edit-'))

import coding_files  # noqa: E402

replace = coding_files.thay_the
edit_on_disk = coding_files.sua_file
failures = []


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def used(result, strategy):
    return bool(result['ok']) and result['chien_luoc'] == strategy


TWO_FUNCS = 'def a():\n    x = 1\n    return x\n\ndef b():\n    x = 1\n    return 2\n'
FIVE_LINES = 'def f():\n    a = 1\n    b = 2\n    c = 3\n    return a\n'
NEAR_MISS = 'def f():\n    a = 1\n    b = 22\n    c = 3\n    return a'

# 1. Mỗi chiến lược khớp.
res = replace(TWO_FUNCS, 'return 2', 'return 3')
check('khớp chính xác', used(res, 'exact') and 'return 3' in res['content'])

res = replace(TWO_FUNCS, 'def a():\n  x = 1\n  return x', 'def a():\n  x = 5\n  return x')
check('line_trimmed khi model thụt 2 dấu cách', used(res, 'line_trimmed'))
check('thụt lề của đoạn mới theo file (4 dấu cách)', '\n    x = 5\n    return x' in res['content'])

res = replace('if ok:\n    goi(a,   b)\n', 'goi(a, b)', 'goi(a, c)')
check('whitespace_normalized gộp khoảng trắng', used(res, 'whitespace_normalized'))

res = replace('x = 1\ny = 2\n', 'x = 1\\ny = 2', 'x = 1\ny = 3')
check(
    "escape_normalized khi '\\n' bị escape hai lần",
    used(res, 'escape_normalized') and 'y = 3' in res['content'],
)

curly = 'print(\u201cxin chào\u201d)'
res = replace('print("xin chào")\n', curly, 'print("chào")')
check('unicode_normalized cho dấu nháy cong', used(res, 'unicode_normalized'))

res = replace(FIVE_LINES, NEAR_MISS, 'def f():\n    return 0')
check(
    'chiến lược tương tự khi lệch nhẹ ở giữa',
    res['ok'] and res['chien_luoc'] in coding_files.TUONG_TU,
)

# 2. Lỗi trả về phải đủ rõ để model tự sửa lần sau.
res = replace(TWO_FUNCS, 'x = 1', 'x = 2')
check('khớp nhiều chỗ thì từ chối', not res['ok'] and '2 chỗ' in res['loi'])
check('kèm vị trí từng chỗ', all(spot in res['loi'] for spot in ('L2:', 'L6:')))
res = replace(TWO_FUNCS, 'x = 1', 'x = 2', replace_all=True)
check(
    'replace_all sửa hết',
    res['ok'] and res['so_cho'] == 2 and res['content'].count('x = 2') == 2,
)
res = replace(TWO_FUNCS, 'return 99', 'return 3')
check('không khớp thì có gợi ý dòng gần giống', not res['ok'] and 'L3:' in res['loi'])
check('old_string rỗng bị từ chối', not replace(TWO_FUNCS, '  ', 'x')['ok'])
check('old == new bị từ chối', not replace(TWO_FUNCS, 'return 2', 'return 2')['ok'])
res = replace(FIVE_LINES, NEAR_MISS, 'x', replace_all=True)
check('chiến lược tương tự KHÔNG chạy với replace_all', not res['ok'])

# 3. Một lần sửa đã áp rồi thì gửi lại không áp nữa.
grown = replace(TWO_FUNCS, 'def a():', 'def a():\n    pass')
again = replace(grown['content'], 'def a():', 'def a():\n    pass')
check(
    'gửi lại sửa đã áp (new chứa old) là không đổi',
    again['ok'] and again.get('khong_doi') and again['content'] == grown['content'],
)
patched = replace(TWO_FUNCS, 'return 2', 'return 7')['content']
again = replace(patched, 'return 2', 'return 7')
check('gửi lại sửa đã áp (old không còn) là không đổi', again['ok'] and again.get('khong_doi'))

# 4. Model chép cả số dòng từ kết quả của lệnh đọc file.
res = replace(TWO_FUNCS, '7|    return 2', '7|    return 9')
check(
    "bỏ tiền tố 'N|' khi mọi dòng đều có",
    res['ok'] and 'return 9' in res['content'] and '7|' not in res['content'],
)

# 5. Sửa file trên đĩa: giữ CRLF, trả diff, kiểm lỗi chỉ báo lỗi mới sinh ra.
workdir = Path(mkdtemp())
module = workdir / 'm.py'
module.write_bytes(TWO_FUNCS.replace('\n', '\r\n').encode())
report = edit_on_disk(module, 'return 2', 'return 3', sid='s1')
raw = module.read_bytes()
check('sửa được file CRLF', report.startswith('Đã sửa') and b'return 3\r\n' in raw)
check('giữ CRLF, không trộn LF', raw.replace(b'\r\n', b'').find(b'\n') == -1)
check('trả unified diff', '-    return 2' in report and '+    return 3' in report)
report = edit_on_disk(module, 'return 3', 'return (', sid='s1')
check('lỗi cú pháp do lần sửa sinh ra thì cảnh báo', 'CẢNH BÁO' in report)
report = edit_on_disk(module, 'return x', 'return y', sid='s1')
check('lỗi có từ trước thì im', 'CẢNH BÁO' not in report)
data_file = workdir / 'c.json'
data_file.write_text('{"a": 1}', encoding='utf-8')
check(
    'json hỏng sau khi sửa thì cảnh báo',
    'CẢNH BÁO' in edit_on_disk(data_file, '"a": 1', '"a": 1,', sid='s1'),
)
check(
    'file không có thì báo dùng write_file',
    'naota_write_file' in edit_on_disk(workdir / 'khong.py', 'a', 'b'),
)
attempts = [edit_on_disk(data_file, 'khong-co-dau', 'x', sid='s2') for _ in range(3)]
check('hỏng 3 lần liên tiếp thì bảo đọc lại file', 'Đã hỏng 3 lần' in attempts[-1])

# 6. Module này phải đứng riêng, không kéo phần còn lại của server vào.
source = SERVER.joinpath('coding_files.py').read_text(encoding='utf-8')
for banned in ('import main', 'from main', 'fastapi', 'import mcp_hub'):
    check(f"module thuần, không '{banned}'", banned not in source)
check(
    'không có ký tự em dash trong mã',
    not any(dash in source for dash in ('\u2014', '\u2013')),
)

if failures:
    print(f'\nTHẤT BẠI {len(failures)}: {failures}')
    raise SystemExit(1)
print('\nOK - test_edit_file_khop_mo: tất cả pass')
