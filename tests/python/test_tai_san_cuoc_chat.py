"""Files created and links mentioned within ONE conversation.

    python tests/run.py tai_san_cuoc_chat

The problem: a long chat produces dozens of documents (plans, landing pages, ad copy), and
finding one again meant reading the whole conversation backwards.

The design choice guarded here is to DERIVE the list from the stored messages instead of
recording a table when each file is created. A table would only be right from the update
onward, while the pain is in OLD chats: the ones that are already long, already produced their
documents, and only now need searching.

The two rules for keeping a candidate DIFFER because their reliability differs, and that is the
easiest part to get wrong: a markdown link is a deliberate "here is your file", so it is kept
even after the file moved; a bare path in prose must prove itself by existing, since a
hypothetical path in an explanation looks exactly like a real one.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-taisan-'))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from sessions import get_store  # noqa: E402

fails = []
SID = 'cuoc-dai'
PRICE_LIST = 'https://noi-that-mau.vn/bang-gia'
RIVAL_SITE = 'https://doi-thu-mau.vn/'
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'0' * 32


def check(name, cond, them=''):
    detail = f'  [{them}]' if not cond and them else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


# A PRIVATE brain in a temp folder, not the default one. `_brain_root` returns the given string
# as-is when it is an existing folder, so this is an isolation path the API already offers.
# Writing into the default brain would scatter real files into `brains/` on every developer
# machine and in CI, and any later test inspecting the default brain could go red depending on
# run order, the hardest kind of flaky failure to trace.
BRAIN = tempfile.mkdtemp(prefix='naota-brain-taisan-')
brain_dir = Path(BRAIN)
projects = brain_dir / '05 - Projects'
projects.mkdir(parents=True, exist_ok=True)
(brain_dir / 'attachments').mkdir(parents=True, exist_ok=True)
(projects / 'ke-hoach.md').write_text('# Kế hoạch', encoding='utf-8')
(brain_dir / 'attachments' / 'banner.png').write_bytes(PNG_BYTES)
(projects / 'co-that.md').write_text('co that', encoding='utf-8')

chat_store = get_store()
chat_store.get_or_create(SID, brain=BRAIN, engine='cli', model='x')
chat_store.append_message(SID, 'user', f'Tham khảo giúp mình {PRICE_LIST} nhé')
assistant_reply = '\n'.join(
    [
        'Xong rồi anh:',
        '- [Kế hoạch quý 4](05 - Projects/ke-hoach.md)',
        '- [Bài quảng cáo](05 - Projects/da-doi-ten.md)',
        '- ![banner](attachments/banner.png)',
        f'Trong nháy: `{projects / "co-that.md"}`',
        f'Ví dụ minh hoạ: `{brain_dir / "khong-ton-tai.md"}`',
        'Ngoài brain: /etc/passwd',
        f'Tham khảo {RIVAL_SITE} và lại {PRICE_LIST}.',
    ]
)
chat_store.append_message(SID, 'assistant', assistant_reply)

client = TestClient(main.app, base_url='http://127.0.0.1')
assets = client.get(f'/sessions/{SID}/assets').json()
files = {entry['name']: entry for entry in assets.get('files', [])}
link_rows = assets.get('links', [])
links = [row['url'] for row in link_rows]


def file_field(name, field):
    return files.get(name, {}).get(field)


# ---- 1. Which candidates are kept ----
check('file nhắc bằng link markdown và CÓ THẬT thì có', 'ke-hoach.md' in files)
check('ảnh nhúng cũng tính là tài liệu', 'banner.png' in files)
check('ảnh được đánh dấu là ảnh', file_field('banner.png', 'image') is True)
# The core point: if a renamed or moved file silently vanished, the user would think the list
# was broken, while in truth the file still exists under another name.
check('file nhắc bằng link markdown nhưng ĐÃ DỜI vẫn hiện', 'da-doi-ten.md' in files)
check('và được đánh dấu là không còn', file_field('da-doi-ten.md', 'exists') is False)
check('file còn thì đánh dấu là còn', file_field('ke-hoach.md', 'exists') is True)
check('đường dẫn tuyệt đối trong backtick, CÓ THẬT, thì giữ', 'co-that.md' in files)
# A hypothetical path in an explanation looks exactly like a real one, so it must exist to be
# listed; otherwise every explanation would add a junk row.
check('đường dẫn tuyệt đối KHÔNG có thật thì bỏ', 'khong-ton-tai.md' not in files)
check('đường dẫn ngoài brain bị bỏ', 'passwd' not in files)
# A REAL limitation, written down so nobody mistakes it for a bug: an absolute path with no
# quotes or backticks that contains a SPACE is cut at the first space, because channel_context's
# bare-path regex forbids spaces (otherwise it would swallow the rest of the sentence). That bites
# almost always in practice: the default brain is called "Brain Default", a space already. So
# the bare-path branch only helps brains on space-free paths (a VPS like /opt/naota/brain); the
# main route remains the markdown link, which CLAUDE.md tells Naota to embed whenever it hands
# over a file, and which catches names with spaces too.
check(
    'CANARY: brain mặc định có khoảng trắng nên nhánh đường dẫn trần khó ăn',
    ' ' in str(main._default_brain_dir()),
    main._default_brain_dir(),
)

# ---- 2. Labels and paths ----
check(
    'giữ nhãn người dùng đọc được, không chỉ tên file',
    file_field('ke-hoach.md', 'label') == 'Kế hoạch quý 4',
)
check(
    'có đường dẫn theo GỐC BRAIN để hiện cho người đọc',
    file_field('ke-hoach.md', 'brain_path') == '05 - Projects/ke-hoach.md',
)
# `path` is relative to the BROWSE CEILING because the UI hands it straight to NaotaOpenNoteAt,
# which takes a ceiling path. The ceiling can sit above the brain root, so the two paths are
# NOT always the same.
browse_ceiling = main._files_root(BRAIN)
check(
    'và đường dẫn theo TRẦN để giao diện mở thẳng được',
    file_field('ke-hoach.md', 'path') == main._files_rel(browse_ceiling, projects / 'ke-hoach.md'),
)

# ---- 3. Links ----
check('link của Naota có', RIVAL_SITE in links)
check('link người dùng gửi cũng có', PRICE_LIST in links)
check('link nhắc hai lần chỉ hiện một dòng', links.count(PRICE_LIST) == 1)
sender_of = {row['url']: row['vai'] for row in link_rows}
check(
    'ghi rõ ai gửi link',
    sender_of.get(PRICE_LIST) == 'user' and sender_of.get(RIVAL_SITE) == 'assistant',
)
# The full stop ending a sentence is not part of the address.
check('cắt dấu câu dính đuôi URL', all(not url.endswith('.') for url in links), links)

# ---- 4. Edge cases ----
check(
    'phiên không tồn tại trả 404',
    client.get('/sessions/khong-co-that/assets').status_code == 404,
)
chat_store.get_or_create('cuoc-trong', brain=BRAIN, engine='cli', model='x')
empty_chat = client.get('/sessions/cuoc-trong/assets').json()
check(
    'cuộc chưa có tin nhắn thì hai danh sách rỗng, không lỗi',
    empty_chat.get('ok') and empty_chat.get('files') == [] and empty_chat.get('links') == [],
)

print('')
if fails:
    print(f'ĐỎ {len(fails)} mục')
    sys.exit(1)
print('Tất cả xanh.')
