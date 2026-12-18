"""Coding sessions may not overwrite a file they have not read, and a restore point
is taken before the first write.

    python tests/run.py rao_ghi_de

Overwriting blind is the fastest way to wipe out code someone just wrote. Inside a
Coding session's working folder, `naota_write_file` only overwrites an EXISTING
file when the session has read all of it and it has not changed since. The guard
must refuse BEFORE touching the disk, and it does NOT apply to the brain (writing
notes, memories and reports has never required reading first)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

tmp_root = tempfile.mkdtemp(prefix='naota-raoghide-')
os.environ['NAOTA_STATE_DIR'] = tmp_root

import coding_checkpoint  # noqa: E402
import mcp_hub  # noqa: E402
from coding_ctx import CodingToolContext  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


VAULT = Path(tmp_root) / 'brain'
WORKSPACE = Path(tmp_root) / 'du-an'
VAULT.mkdir(parents=True)
WORKSPACE.mkdir(parents=True)
(VAULT / 'note.md').write_text('cũ', encoding='utf-8')
APP_FILE = WORKSPACE / 'app.py'
APP_FILE.write_text('print(1)\n' * 5, encoding='utf-8')

SESSION = 'phien-ghi'


def session_tools(session_id, permission):
    """The hub routes a Coding session at `permission` gets."""
    context = CodingToolContext(
        session_id=session_id,
        workspace_root=str(WORKSPACE),
        workspace_roots=(str(WORKSPACE),),
        permission_mode=permission,
    )
    _specs, routes = mcp_hub._builtin_tools(
        permission, str(VAULT), workspace_root=[str(WORKSPACE)], coding_ctx_cua_phien=context
    )
    return routes


def make_caller(routes):
    def call(tool, args):
        return asyncio.run(routes[tool]['call'](args))

    return call


call = make_caller(session_tools(SESSION, 'auto'))


def write(path, content):
    return call('naota_write_file', {'path': path, 'content': content})


def checkpoints():
    return coding_checkpoint.danh_sach(SESSION)


# ---- 1. Not read yet: no overwrite ----
output = write('app.py', 'xoa het')
expect(
    'ghi đè file chưa đọc bị từ chối',
    output.startswith('ERROR') and 'naota_edit_file' in output,
)
expect('từ chối TRƯỚC khi chạm đĩa', APP_FILE.read_text(encoding='utf-8') == 'print(1)\n' * 5)

# ---- 2. Read in full: the write goes through ----
call('naota_read_file', {'path': 'app.py'})
output = write('app.py', 'print(2)\n')
expect(
    'đọc trọn rồi thì ghi đè được',
    output.startswith('Đã ghi') and APP_FILE.read_text() == 'print(2)\n',
)
expect(
    'vừa ghi xong thì ghi tiếp được (nội dung model đã biết)',
    write('app.py', 'print(3)\n').startswith('Đã ghi'),
)

# ---- 3. Changed on disk after the read: no overwrite ----
time.sleep(0.02)
APP_FILE.write_text('nguoi dung sua tay\n', encoding='utf-8')
later = time.time() + 5
os.utime(APP_FILE, (later, later))
output = write('app.py', 'print(4)\n')
expect('file đổi sau khi đọc thì từ chối', output.startswith('ERROR') and 'đã đổi' in output)
expect('nội dung người dùng còn nguyên', APP_FILE.read_text() == 'nguoi dung sua tay\n')

# ---- 4. Only part of it read: no overwrite ----
(WORKSPACE / 'dai.py').write_text('\n'.join(f'x{n}' for n in range(3000)), encoding='utf-8')
call('naota_read_file', {'path': 'dai.py', 'limit': 100})
output = write('dai.py', 'ngan')
expect(
    'mới đọc một phần thì từ chối',
    output.startswith('ERROR') and 'mới đọc tới dòng' in output,
)

# ---- 5. New files and the brain are not guarded ----
expect(
    'tạo file mới trong repo thì ghi bình thường',
    write('moi.py', 'x = 1\n').startswith('Đã ghi'),
)
expect(
    'brain không bị rào: ghi đè note chưa đọc vẫn được',
    write('note.md', 'mới').startswith('Đã ghi'),
)
output = write('moi2.py', '1|a\n2|b\n3|c\n4|d\n')
expect(
    'từ chối nội dung dán nguyên output có số dòng',
    output.startswith('ERROR') and 'số|' in output,
)

# ---- 6. A restore point before a change ----
points = checkpoints()
expect(
    'lần ghi đầu tiên trong repo có tạo mốc',
    len(points) >= 1 and points[-1]['ws'] == str(WORKSPACE.resolve()),
)
points_before = len(points)
write('moi3.py', 'y = 2\n')
expect('cùng một lượt thì không tạo thêm mốc', len(checkpoints()) == points_before)
coding_checkpoint.luot_moi(SESSION)
write('moi4.py', 'z = 3\n')
expect('lượt mới thì có mốc mới', len(checkpoints()) == points_before + 1)

# ---- 7. Plan level: nothing can be written ----
plan_call = make_caller(session_tools('phien-plan', 'suggest'))
expect(
    'mức Plan: ghi file bị chặn',
    plan_call('naota_write_file', {'path': 'x.py', 'content': '1'}).startswith('ERROR'),
)
expect(
    'mức Plan: sửa file bị chặn',
    plan_call(
        'naota_edit_file', {'path': 'moi.py', 'old_string': 'x = 1', 'new_string': 'x = 2'}
    ).startswith('ERROR'),
)
expect('mức Plan: file không đổi', (WORKSPACE / 'moi.py').read_text() == 'x = 1\n')

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_rao_ghi_de: tất cả pass')
