"""Git chỉ cất CHỮ, không cất media, và các luật phải nằm ĐÚNG THỨ TỰ.

    python tests/run.py git_chi_giu_chu      (KHÔNG cần mạng; nếu máy có git thì dựng một repo thật)

Đã chốt: chỉ lưu file dạng văn bản (text, html, .md), bỏ media, để git nhẹ.

Lý do nằm ở bản chất của git chứ không phải ý thích: git sinh ra để NHỚ MÃI. Mỗi file đã commit
thành một blob ở lại vĩnh viễn trong .git/objects. Xoá file về sau chỉ thêm một dòng "từ đây không
còn file này", blob vẫn phải giữ để còn quay về commit cũ, và `git gc` không dọn được vì blob vẫn có
chủ. Với CHỮ thì đây là điểm mạnh (git nén và lưu phần chênh, sửa trăm lượt vẫn nhẹ). Với MEDIA thì
ngược lại: mp4/jpg đã được codec nén sẵn nên git không nén thêm được, hai lần render là hai file
khác hẳn nhau, mỗi lần xuất lại là cộng thêm nguyên một cục, mãi mãi.

CÁI BẪY mà test này canh: luật allowlist CHỈ ĐÚNG KHI ĐÚNG THỨ TỰ, tức là chặn hết, mở lại cho chữ,
rồi chặn thêm lần nữa mấy thư mục cấm. Bản `_ensure_gitignore_lines` cũ chỉ NỐI dòng còn thiếu vào
cuối file, nên ở brain cũ các dòng "chặn lại" đứng TRƯỚC dòng "mở cho chữ" và git hiểu ngược:
`Naota/learn-log/*.json` bị mở ra. Log thô có thể chứa secret, nên đây không chỉ là chuyện đẹp xấu.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gitchu-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import git_brain as G  # noqa: E402

failures = []


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


# === 1. Nhận ra file chữ ===
TEXT_FILES = 'ghi-chu.md note.MD bang-gia.csv trang.html so-do.svg du-lieu.json script.py'.split()
TEXT_FILES += ['luat.yaml', 'bang.canvas', '.gitignore', 'LICENSE']
BINARY_FILES = 'anh.jpg anh.PNG clip.mp4 clip.MOV am-thanh.mp3 tai-lieu.pdf goi.zip'.split()
BINARY_FILES += ['font.woff2', 'khong-co-duoi', 'anh.webp', 'video.mkv']
for name in TEXT_FILES:
    check(f'giữ file chữ: {name}', G.la_file_chu(name))
for name in BINARY_FILES:
    check(f'bỏ file media/nhị phân: {name}', not G.la_file_chu(name))
check(
    'đường dẫn nhiều tầng thì chỉ xét phần tên file',
    G.la_file_chu('wiki/2026/ghi-chu.md') and not G.la_file_chu('wiki/2026/clip.mp4'),
)
check(
    'thư mục mang tên giống media không làm sai kết quả',
    not G.la_file_chu('video/clip.mp4') and G.la_file_chu('video/mo-ta.md'),
)


# === 2. Bước chép sang mirror dùng CHUNG luật với .gitignore ===
skip = G._backup_skip
check('mirror bỏ qua media', skip('wiki/anh.jpg') and skip('clip.mp4'))
check('mirror giữ file chữ', not skip('wiki/ghi-chu.md'))
check(
    'file nhạy cảm vẫn bị mirror bỏ qua dù là chữ',
    all(
        skip(rel)
        for rel in (
            'brain/Naota/learn-log/log.json',
            'brain/memory/conversations/2026-08-08.md',
            'brain/x.tmp',
        )
    ),
)
SOURCE = (SERVER / 'git_brain.py').read_text(encoding='utf-8')
check(
    '_backup_skip gọi hàm dùng chung, không tự chép lại danh sách đuôi',
    'if la_file_chu(name):' in SOURCE and 'sync_images and la_anh(name)' in SOURCE,
)
# Cả hai chiều lọc bằng cùng một hàm: mirror dọn media rồi đẩy lệnh xoá lên repo thì máy khác kéo
# về cũng KHÔNG xoá media thật trên đĩa của nó.
check(
    'chiều áp về cũng lọc bằng hàm đó (máy khác không mất media thật)',
    'if rel and not _backup_skip(rel, sync_images)' in SOURCE,
)


# === 3. .gitignore được sinh ra: đúng nội dung, ĐÚNG THỨ TỰ ===
def gitignore_after_ensure(folder):
    G._ensure_gitignore_lines(folder)
    return (Path(folder) / '.gitignore').read_text(encoding='utf-8')


def positions(text):
    return text.index('\n*\n'), text.index('\n!*.md\n'), text.index('Naota/learn-log/')


fresh_dir = tempfile.mkdtemp()
fresh = gitignore_after_ensure(fresh_dir)
check('brain mới: có khối Naota với mốc mở và mốc đóng', G._GI_MO in fresh and G._GI_DONG in fresh)
check('brain mới: chặn hết trước tiên', '\n*\n' in fresh)
check('brain mới: mở lại cho thư mục và cho .md', '\n!*/\n' in fresh and '\n!*.md\n' in fresh)
block_all, allow_md, reblock = positions(fresh)
check('THỨ TỰ: chặn hết → mở cho chữ → chặn lại thư mục cấm', block_all < allow_md < reblock)
check(
    'gọi lần nữa thì không ghi lại thừa (idempotent)', G._ensure_gitignore_lines(fresh_dir) is False
)


# === 4. Nâng cấp brain CŨ: giữ luật riêng của người dùng, dọn template cũ ===
old_dir = tempfile.mkdtemp()
old_template = (
    '# Naota brain - KHÔNG commit: khoá, log thô (có thể chứa secret), nhật ký nền.\n'
    '.naota-learn.lock\nNaota/learn-log/\nattachments/\ninbox/\n*.tmp\n\n'
    '# luat rieng cua toi\nbao-mat/\n'
)
(Path(old_dir) / '.gitignore').write_text(old_template, encoding='utf-8')
upgraded = gitignore_after_ensure(old_dir)
check('nâng cấp: luật riêng của người dùng còn nguyên', 'bao-mat/' in upgraded)
check('nâng cấp: cả dòng chú thích của người dùng cũng còn', '# luat rieng cua toi' in upgraded)
check(
    'nâng cấp: dòng template CŨ không còn lẫn bên ngoài khối',
    upgraded.count('Naota/learn-log/') == 1 and upgraded.count('inbox/') == 1,
)
check(
    'nâng cấp: luật riêng nằm SAU khối Naota (người dùng ghi đè được)',
    upgraded.index(G._GI_DONG) < upgraded.index('bao-mat/'),
)
block_all, allow_md, reblock = positions(upgraded)
check('nâng cấp: THỨ TỰ trong khối vẫn đúng', block_all < allow_md < reblock)


# === 5. Chạy trên git THẬT: điều ta nói phải khớp với việc git làm ===
def staged_files():
    repo = tempfile.mkdtemp()
    for sub in ('Naota/learn-log', 'attachments', 'wiki', 'bao-mat'):
        os.makedirs(os.path.join(repo, sub), exist_ok=True)
    subprocess.run(['git', 'init', '-q', '.'], cwd=repo, capture_output=True)
    G._ensure_gitignore_lines(repo)
    with open(os.path.join(repo, '.gitignore'), 'a', encoding='utf-8') as fh:
        fh.write('\nbao-mat/\n')
    files = dict.fromkeys(['wiki/anh.jpg', 'clip.mp4', 'am-thanh.mp3', 'attachments/note.md'], 'x')
    files.update(
        {
            'wiki/ghi-chu.md': 'tri thuc',
            'wiki/bang.csv': 'a,b',
            'Naota/learn-log/log.json': '{"secret":"abc"}',
            'attachments/anh.png': 'x',
            'bao-mat/key.md': 'x',
        }
    )
    for rel, body in files.items():
        target = Path(repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
    subprocess.run(['git', 'add', '-A'], cwd=repo, capture_output=True)
    out = subprocess.run(
        ['git', 'diff', '--cached', '--name-only'], cwd=repo, capture_output=True, text=True
    )
    return set((out.stdout or '').split())


if shutil.which('git'):
    tracked = staged_files()
    check('git THẬT: ghi chú .md được commit', 'wiki/ghi-chu.md' in tracked)
    check('git THẬT: bảng .csv được commit', 'wiki/bang.csv' in tracked)
    check('git THẬT: ảnh KHÔNG được commit', 'wiki/anh.jpg' not in tracked)
    check('git THẬT: video KHÔNG được commit', 'clip.mp4' not in tracked)
    check('git THẬT: âm thanh KHÔNG được commit', 'am-thanh.mp3' not in tracked)
    check(
        'git THẬT: log thô KHÔNG được commit dù là .json (bẫy thứ tự luật)',
        'Naota/learn-log/log.json' not in tracked,
    )
    check(
        'git THẬT: đồ trong attachments KHÔNG được commit dù là .md',
        'attachments/note.md' not in tracked,
    )
    check('git THẬT: luật riêng của người dùng vẫn chạy', 'bao-mat/key.md' not in tracked)
else:
    print('BỎ QUA phần git thật: không tìm thấy git trong PATH')


# === 6. Người dùng phải ĐƯỢC BÁO là media không lên, không im lặng ===
check(
    'báo cáo đồng bộ có ô đếm media bị bỏ qua',
    "'media_bo_qua': 0,\n        'media_bytes': 0," in SOURCE,
)
check(
    '_sync_mirror trả con số đó ra chứ không nuốt mất',
    "report = {'media_bo_qua': 0, 'media_bytes': 0, 'image_rels': []}" in SOURCE,
)
CONSOLE = read_repo('dashboard', 'console.js')
# Chữ tiếng Việt của dashboard đã dời sang từ điển i18n, console.js chỉ gọi window.t("khoa"). Vì
# thế mỗi khẳng định dưới đây xét ĐỦ HAI VẾ: giao diện gọi đúng khoá, VÀ khoá đó trong vi.json có
# đúng câu cần nói. Thiếu một vế là test có lỗ.
VI = json.loads(read_repo('dashboard', 'i18n', 'vi.json'))


def ui_says(key, phrase):
    return key in CONSOLE and phrase in VI.get(key, '')


check(
    'giao diện đồng bộ nói rõ chỉ lưu thông tin, không lưu media',
    ui_says('cs.bk_media_head', 'chỉ đồng bộ chữ (ghi chú, tài liệu), không đồng bộ ảnh và video'),
)
check(
    'giao diện nói media vẫn còn trên máy, không bị xoá',
    ui_says('cs.bk_media_c', 'vẫn nằm nguyên trên máy'),
)
check('giao diện chỉ chỗ khác để sao lưu media', ui_says('cs.bk_media_i', 'Drive'))
check(
    'mỗi lần đồng bộ xong có báo số file media bị bỏ qua',
    re.search(r"window\.t\('cs\.bk_skipped', \{ so: \w+\.media_bo_qua \}\)", CONSOLE) is not None,
)
DOC = read_repo('docs', '18-sao-luu-github.md')
check(
    'tài liệu có một mục riêng cho chuyện này',
    '## Chỉ đồng bộ THÔNG TIN, không đồng bộ media' in DOC,
)
check(
    'tài liệu giải thích vì sao xoá rồi vẫn không lấy lại dung lượng',
    'không đòi lại được dung lượng' in DOC,
)
check("tài liệu đã bỏ câu cũ 'ảnh vẫn lên repo'", 'Ảnh và file VẪN lên repo' not in DOC)


if failures:
    raise SystemExit(f'\nFAIL - test_git_chi_giu_chu: {len(failures)} lỗi: {failures}')
print('\nOK - test_git_chi_giu_chu: tất cả pass')
