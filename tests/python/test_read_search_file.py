"""Engine API: đọc file theo từng đoạn và tìm trong mã.

    python tests/run.py read_search_file

Hai điều đã hứa:
  - Chat thường gọi `naota_read_file` mà không có offset/limit thì kết quả giữ y như trước, vì
    chatbot và luồng brain đang dựa vào nó. Chỉ khi file nằm trong thư mục làm việc của phiên
    Coding, hoặc khi có offset/limit, mới có đánh số "N|..." và lời chỉ chỗ đọc tiếp.
  - `naota_search_files` vẫn tìm được trên máy không cài ripgrep (máy Windows thường thiếu).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

scratch = Path(tempfile.mkdtemp(prefix='naota-readsearch-'))
os.environ['NAOTA_STATE_DIR'] = str(scratch)

import coding_files  # noqa: E402
import mcp_hub  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

failed_labels = []


def check(name, condition):
    print(('ok   ' if condition else 'FAIL ') + name)
    if not condition:
        failed_labels.append(name)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


vault = scratch / 'brain'
workspace = scratch / 'du-an'
short_note = 'dòng một\ndòng hai\n'
long_source = ''.join(f'dong {n}\n' for n in range(1, 3001))
write(vault / 'ghi-chu' / 'a.md', short_note)
write(workspace / 'src' / 'dai.py', long_source)
write(workspace / 'src' / 'con' / 'b.py', 'def tim_toi():\n    return 42\n')
write(workspace / 'node_modules' / 'rac' / 'x.js', 'tim_toi()\n')

# --- 1. Hàm thuần cắt file theo dòng -------------------------------------------------------------
text, last_line, total = coding_files.doc_theo_dong(long_source, 1, 2000)
check(
    'không chỉ định gì thì lấy 2000 dòng đầu',
    last_line == 2000 and total == 3000 and text.startswith('   1|dong 1'),
)
check('có ghi chỗ để đọc tiếp', 'offset=2001' in text)
text, last_line, total = coding_files.doc_theo_dong(long_source, 2995, 50)
check(
    'bắt đầu gần cuối thì đọc tới hết và không nhắc đọc tiếp',
    last_line == 3000 and 'offset=' not in text,
)
text, _, _ = coding_files.doc_theo_dong(long_source, 5000, 10)
check('offset vượt cuối file được nói rõ', 'quá cuối file' in text)
two_huge_lines = 'x' * 60_000 + '\n' + 'y' * 60_000 + '\n'
text, last_line, _ = coding_files.doc_theo_dong(two_huge_lines, 1, 2000)
check('đụng trần số ký tự thì cắt đúng chỗ hết dòng', last_line == 1 and 'offset=2' in text)


# --- 2. Qua hub, chat thường: đầu ra cũ giữ nguyên --------------------------------------------------
def call(routes, tool, args):
    return asyncio.run(routes[tool]['call'](args))


_tools, chat_routes = mcp_hub._builtin_tools('full', str(vault))
check(
    'chat thường đọc không offset thì nhận nguyên văn như trước',
    call(chat_routes, 'naota_read_file', {'path': 'ghi-chu/a.md'}) == short_note,
)
paged = call(chat_routes, 'naota_read_file', {'path': 'ghi-chu/a.md', 'offset': 2, 'limit': 1})
check('chat thường có offset/limit thì được đánh số dòng', paged.startswith('2|dòng hai'))
check(
    'chat thường cũng có naota_edit_file và naota_search_files',
    'naota_edit_file' in chat_routes and 'naota_search_files' in chat_routes,
)

# --- 3. Qua hub, phiên Coding: file trong repo có số dòng -------------------------------------------
coding_ctx = CodingToolContext(
    session_id='phien-1',
    workspace_root=str(workspace),
    workspace_roots=(str(workspace),),
    permission_mode='auto',
)
_tools, coding_routes = mcp_hub._builtin_tools(
    'auto', str(vault), workspace_root=[str(workspace)], coding_ctx_cua_phien=coding_ctx
)
repo_read = call(coding_routes, 'naota_read_file', {'path': 'src/dai.py'})
check(
    'phiên Coding đọc file trong repo thì có số dòng',
    repo_read.startswith('   1|dong 1') and 'offset=2001' in repo_read,
)
check(
    'phiên Coding đọc file brain vẫn theo kiểu cũ',
    call(coding_routes, 'naota_read_file', {'path': 'ghi-chu/a.md'}) == short_note,
)


# --- 4. Tìm kiếm ------------------------------------------------------------------------------------
def search(**args):
    return call(coding_routes, 'naota_search_files', args)


found = search(pattern='tim_toi')
check('tìm theo nội dung, đường dẫn tính từ gốc repo', 'src/con/b.py:1:def tim_toi' in found)
check('node_modules bị bỏ qua', 'node_modules' not in found)
found = search(pattern='*.py', target='files')
check('tìm tên file bằng glob', 'src/dai.py' in found and 'src/con/b.py' in found)
found = search(pattern='dong', file_glob='*.py', limit=5)
check('limit có tác dụng và có chỉ chỗ xem tiếp', found.count('\n') >= 4 and 'offset=5' in found)
found = search(pattern='return', path='src/con', context=1)
check('context đưa kèm các dòng lân cận', 'def tim_toi' in found and 'return 42' in found)
found = search(pattern='x', path='/etc')
check('đường dẫn nằm ngoài brain và repo bị chặn', found.startswith('ERROR'))

# Khi không có ripgrep, bản viết bằng Python phải cho cùng phần kết quả cốt lõi.
found = coding_files.tim(workspace, 'tim_toi', hien_thi=workspace, dung_rg=False)
check('thiếu rg vẫn tìm được nội dung', 'src/con/b.py:1:' in found and 'node_modules' not in found)
found = coding_files.tim(workspace, 'b.py', target='files', hien_thi=workspace, dung_rg=False)
check('thiếu rg vẫn tìm được theo tên file', found.strip() == 'src/con/b.py')
found = coding_files.tim(workspace, 'tim_toi(', hien_thi=workspace, dung_rg=False)
check('mẫu regex sai thì được tìm như chữ thường', 'src/con/b.py' in found)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_read_search_file: tất cả pass')
