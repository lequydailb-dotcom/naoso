"""Đổi tên bộ não mà không làm gãy liên kết nào.

Chạy: python tests/run.py doi_ten_brain   (không dùng mạng)

Vì sao trước đây không đổi tên được: Naota nhận ra một bộ não qua THƯ MỤC của nó ("brain" là
Brain Default, các bộ não khác là `path:<thư mục>`), và địa chỉ ấy có mặt khắp nơi: trình duyệt,
bot, nhắc việc, vòng lặp, việc nền, sao lưu git, cả link `/brains/<thư mục>/...` trong ghi chú.
Đổi tên thư mục là đứt hết. Vì vậy đổi tên chỉ đổi TÊN HIỂN THỊ, cất ngay trong bộ não
(`Naota/brain.json`), còn thư mục vẫn giữ nguyên.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-doiten-'))
BRAINS_DIR = STATE / 'brains'
os.environ.update(
    NAOTA_STATE_DIR=str(STATE), BRAINS_DIR=str(BRAINS_DIR), NAOTA_ALLOWED_HOSTS='testserver'
)
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import brain_label  # noqa: E402
import git_brain  # noqa: E402

failures = []


def check(name, cond, extra=''):
    tail = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


def dashboard(name):
    return ROOT.joinpath('dashboard', name).read_text(encoding='utf-8')


# 1. Module brain_label, làm việc thẳng trên một thư mục.
folder = Path(tempfile.mkdtemp(prefix='brain-')) / 'Brain Default'
folder.mkdir()
label_file = folder / 'Naota' / 'brain.json'
check(
    'chưa đặt tên: hiện tên thư mục',
    (brain_label.display(folder), brain_label.read(folder)) == ('Brain Default', ''),
)
check('đặt tên: trả tên mới', brain_label.write(folder, '  Shopmau   Kho  ') == 'Shopmau Kho')
check('tên nằm TRONG brain, ở Naota/brain.json', label_file.is_file())
check('đọc lại đúng tên', brain_label.display(folder) == 'Shopmau Kho')
check('thư mục không đổi', folder.is_dir() and folder.name == 'Brain Default')
check(
    'file tên được sao lưu git như chữ',
    git_brain.la_file_chu('Brain Default/Naota/brain.json'),
)
long_name = 'a\nb' + 'x' * 100
check(
    'tên quá dài bị cắt, xuống dòng bị gộp',
    brain_label.clean(long_name) == long_name.replace('\n', ' ')[:60],
)
check(
    'để trống: về tên thư mục và dọn file',
    brain_label.write(folder, '') == 'Brain Default' and not label_file.exists(),
)
label_file.parent.mkdir(exist_ok=True)
label_file.write_text('{"khac": 1}', encoding='utf-8')
brain_label.write(folder, 'Tên mới')
check('giữ các khoá khác trong file', '"khac": 1' in label_file.read_text(encoding='utf-8'))
label_file.write_text('hỏng{', encoding='utf-8')
check('file hỏng: không vỡ, dùng tên thư mục', brain_label.display(folder) == 'Brain Default')

# 2. Qua các endpoint thật của server.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import mcp_hub  # noqa: E402

client = TestClient(main.app)


def default_brain():
    return next(row for row in client.get('/brains').json()['brains'] if row['is_default'])


def relabel(brain, label):
    return client.post('/brains/label', data={'brain': brain, 'label': label})


row = default_brain()
check(
    'danh sách brain có label (mặc định = tên thư mục)',
    row['label'] == row['name'] == 'Brain Default',
    row,
)
answer = relabel('brain', 'Kho Shopmau').json()
check(
    'đổi tên được Brain mặc định',
    answer.get('ok') and (answer['label'], answer['folder']) == ('Kho Shopmau', 'Brain Default'),
    answer,
)
row = default_brain()
check(
    'danh sách hiện tên mới, thư mục và đường dẫn giữ nguyên',
    (row['label'], row['name']) == ('Kho Shopmau', 'Brain Default')
    and row['path'].endswith('Brain Default'),
    row,
)
check('brain mặc định vẫn là thư mục cũ', Path(main._brain_root('brain')).name == 'Brain Default')

tasks_page = client.get('/viec/all').json()
shown = [item.get('name') for item in tasks_page.get('brains') or [] if item.get('is_default')]
check('trang Việc hiện tên mới của brain', shown == ['Kho Shopmau'], (shown, list(tasks_page)[:6]))
check(
    'ghi chú brain trong kết quả tool dùng tên mới',
    mcp_hub._ten_hien_brain(main._brain_root('brain')) == 'Kho Shopmau',
)
main_src = SERVER.joinpath('main.py').read_text(encoding='utf-8')
check(
    'Telegram /brain khớp cả tên mới lẫn tên thư mục',
    'return [name.lower() for name in (entry.get("label") or "", entry["name"]) if name]'
    in main_src,
)
check(
    'không còn chỗ hiện tên brain bằng Path(_brain_root(...)).name',
    not any(
        old in main_src
        for old in ('Path(_brain_root(brain)).name', 'Path(_brain_root(sess["brain"])).name')
    ),
)

client.post('/brains/new', data={'name': 'Marketing'})
clash = relabel('Marketing', 'kho shopmau')
check(
    'trùng tên một brain khác (không phân biệt hoa thường): từ chối',
    clash.status_code == 409,
    clash.text,
)
marketing = BRAINS_DIR / 'Marketing'
answer = relabel(f'path:{marketing}', 'Nhóm MKT').json()
check(
    'đổi tên brain thường bằng địa chỉ path:',
    answer.get('ok') and answer['label'] == 'Nhóm MKT',
    answer,
)
check(
    'thư mục brain thường không đổi',
    marketing.is_dir() and not marketing.with_name('Nhóm MKT').exists(),
)
outside = relabel(f'path:{tempfile.gettempdir()}', 'x')
check('thư mục ngoài BRAINS_DIR: không cho đặt tên', outside.status_code == 404)
answer = relabel('Marketing', '').json()
check('để trống: về tên thư mục', answer.get('ok') and answer['label'] == 'Marketing', answer)
answer = client.post('/brains/delete', data={'name': 'Marketing', 'confirm': 'Marketing'}).json()
check('xoá vẫn theo tên THƯ MỤC như cũ', answer.get('ok'), answer)

# 3. Giao diện.
brains_ui = dashboard('brains-ui.js')
check('ô chọn brain hiện label', 'const shown = brain.label || brain.name;' in brains_ui)
chat_commands = dashboard('chat-lenh.js')
old_name_fallback = (
    r'if \(!match\.hit && match\.nhieu\.length === 0\) \{\s*'
    r'match = khopTen\(brains, arg, function \(b\) \{\s*return b\.name;'
)
check(
    'lệnh /brain trong chat nhận cả tên thư mục cũ',
    bool(re.search(old_name_fallback, chat_commands)),
)
console = dashboard('console.js')
# Trang Việc cũ đã rời console.js; giờ trang Nhiệm vụ (tasks.js) có ô chọn brain để chuyển và sao
# chép việc.
tasks_js = dashboard('tasks.js')
settings_pickers = re.findall(r'name: (\w+)\.label \|\| \1\.name,\s*path: \1\.path', console)
check(
    'các ô chọn brain ở Cài đặt và trang Nhiệm vụ hiện label',
    len(settings_pickers) == 1
    and bool(re.search(r'name: x\.label \|\| x\.name,\s*path: x\.path', tasks_js)),
)
# Renaming moved off the button next to the picker and onto each brain's row in the picker panel.
check(
    'đổi tên gọi đúng endpoint với địa chỉ của chính dòng đó',
    "post('/brains/label', { brain: value" in brains_ui,
)
picker = dashboard('brain-picker.js')
check(
    'mỗi dòng trong khung chọn não có nút Đổi tên',
    "actBtn('rename', 'pencil'" in picker and 'api.rename(form.value, form.text)' in picker,
)

TEXT_KEYS = ('bpick.rename', 'bpick.rename_hint', 'brains.rename_failed', 'bpick.net_err')
for lang in ('vi', 'en'):
    strings = json.loads(dashboard(f'i18n/{lang}.json'))
    check(f'{lang}: đủ chữ', all(map(strings.get, TEXT_KEYS)))

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    raise SystemExit(1)
print('\nOK - test_doi_ten_brain: all pass')
