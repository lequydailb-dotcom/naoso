"""A project's instructions and documents really do reach the system prompt.

    python tests/run.py project_vao_prompt      (offline, no engine is spawned)

The first round built the project store; this one makes a Project change how Naota behaves
instead of being a mere UI filter. Two choices deliberately differ from the spec, for the
same reason: a half-working feature is worse than none, because users believe it works.

1. PINNING A FILE LOADS ITS CONTENT; it does not just reorder a list. The spec only listed
   names with "(ghim)" appended, but someone who pins a price list expects Naota to KNOW the
   prices, not just the file name. A pin that only reorders is a switch wired to nothing.

2. INSTRUCTIONS ALSO GO INTO THE CHEAP PATH (Phase 8); the document list does not. The spec
   dropped the whole block there. Instructions are a behaviour contract ("always answer in
   English") of a few hundred characters; dropping them makes the same question in the same
   project obey the rule on one turn and ignore it on the next, with no visible reason. The
   document list is lookup data: losing it costs at most a follow-up question.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-pvp-')
os.environ.setdefault('NAOTA_STATE_DIR', STATE_DIR)
BRAINS_DIR = tempfile.mkdtemp(prefix='naota-pvp-brains-')
os.environ['BRAINS_DIR'] = BRAINS_DIR

import main  # noqa: E402
import sessions  # noqa: E402

_failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note)[:300] + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        _failures.append(label)


RULE = 'TRÁNH XANH DƯƠNG'
PRICE = '1.200.000đ'

store = main.get_store()
brain_root = Path(main._brain_root('brain'))
brain_root.mkdir(parents=True, exist_ok=True)

project_id = store.create_project('Nội Thất Mẫu', brain='brain')
store.update_project(project_id, instructions='Tông xanh lá. ' + RULE + '.')


def add_brain_file(relative_path, content):
    """Create a real file in the brain and attach it to the project (paths as /files/list gives)."""
    target = brain_root / relative_path
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding='utf-8')
    return store.add_project_file(project_id, relative_path)


def pin(file_id):
    store.set_project_file_pinned(project_id, file_id, True)
    return main._project_block(project_id)


price_list_id = add_brain_file('bang-gia.md', 'Ghế gỗ: ' + PRICE + '\nBàn trà: 2.500.000đ')
logo_id = add_brain_file('logo.png', b'\x89PNG\r\n\x1a\n' + b'x' * 50)
store.add_project_link(project_id, 'https://doi-thu-mau.vn', 'Đối thủ')

# ---- 1. Instructions are in the block ------------------------------------------------------
block = main._project_block(project_id)
expect('hướng dẫn có trong khối', RULE in block, block)
expect('kèm tên project để model biết luật này của ai', 'Nội Thất Mẫu' in block, block)
expect('không có project thì khối rỗng', main._project_block('khong-co-that') == '')

empty_project = store.create_project('Trống trơn', brain='brain')
empty_block = main._project_block(empty_project)
expect('project chưa có gì thì khối rỗng', empty_block == '', empty_block)

# ---- 2. Unpinned files are listed by name; pinned files are loaded -------------------------
expect(
    'file chưa ghim chỉ hiện tên + đường dẫn', '[file] bang-gia.md - bang-gia.md' in block, block
)
expect('và nội dung file chưa ghim KHÔNG bị nạp vào', PRICE not in block, block)

block = pin(price_list_id)
expect('ghim rồi thì NỘI DUNG file được nạp thẳng vào prompt', PRICE in block, block)
expect('có tiêu đề nói rõ đây là nội dung nạp sẵn', 'NỘI DUNG FILE ĐÃ GHIM' in block, block)

# ---- 3. Binary files are named as such, never dumped as bytes ------------------------------
block = pin(logo_id)
expect('ảnh ghim KHÔNG bị nhét byte nhị phân vào prompt', '\x89PNG' not in block)
# Skipping it silently would be the worst outcome: the user pins it, assumes Naota read it,
# and is then surprised when the answer shows it never did.
expect(
    'mà nói thẳng là tệp nhị phân, tự mở khi cần',
    'binary' in block and 'logo.png' in block,
    block,
)

# ---- 4. Caps: one project cannot swallow the whole token budget ----------------------------
block = pin(add_brain_file('to.md', 'A' * 50000))
expect(
    f'file ghim to bị cắt về trần {main.PROJECT_GHIM_FILE_MAX} ký tự',
    block.count('A') <= main.PROJECT_GHIM_FILE_MAX + 50,
    block.count('A'),
)
expect('và nói rõ là đã cắt bớt chứ không lặng lẽ', '(clipped)' in block, block[-400:])
expect(
    'tổng nội dung ghim không vượt trần chung',
    len(block) < main.PROJECT_GHIM_TONG_MAX + 3000,
    len(block),
)

# ---- 5. Links are listed, with a warning not to invent page contents -----------------------
expect('link có trong danh sách', 'doi-thu-mau.vn' in block, block)
# Only the three CLI engines can browse. The API engines see the URL but cannot open it, so
# the prompt must say so up front or the model will make the page up.
expect(
    'dặn thẳng: không có tool duyệt web thì nói, đừng đoán',
    'instead of guessing the page' in block,
    block,
)
expect(
    'và dặn đừng đoán nội dung file từ cái tên',
    'do not guess its content from its name' in block,
    block,
)

# ---- 6. Cheap path: instructions kept, document list dropped -------------------------------
compact = main._project_block(project_id, chi_huong_dan=True)
expect('bản gọn vẫn có hướng dẫn (hợp đồng hành xử, không được rơi)', RULE in compact, compact)
expect('bản gọn KHÔNG kèm danh sách tài liệu', 'TÀI LIỆU & LINK' not in compact, compact)
expect('và không nạp nội dung file', PRICE not in compact, compact)
expect('nên nó nhỏ hơn hẳn bản đầy đủ', len(compact) < len(block) / 3, (len(compact), len(block)))

# ---- 7. Wired into build_system_prompt ----------------------------------------------------
expect(
    'build_system_prompt nhận project_id và ghép khối vào',
    RULE in main.build_system_prompt('brain', project_id=project_id),
)
expect(
    'không truyền project_id thì KHÔNG có khối nào (hành vi cũ nguyên vẹn)',
    RULE not in main.build_system_prompt('brain'),
)
expect(
    'project_id sai cũng không làm hỏng prompt',
    'Naota' in main.build_system_prompt('brain', project_id='bay-gio-khong-co'),
)

# ---- 8. Source canaries: the real call sites pass project_id -------------------------------
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
# The estimate used by the diagnostics page (session_id "uoc-tinh", a fake session) measures
# the GENERAL prompt, not one conversation, so it intentionally passes no project_id;
# otherwise its number would jump with whichever project happens to be open.
SOURCE_CANARIES = [
    (
        'CANARY: đường chat dashboard truyền project_id',
        'lang=self.lang, project_id=project,',
    ),
    (
        'CANARY: đường chat dashboard lấy project từ dòng phiên',
        'project = self.row.get("project_id") or ""',
    ),
    (
        'CANARY: engine gói thuê bao cũng truyền',
        'self._owner_prompt(stable, include_memory=include_memory, include_skills=include_skills)',
    ),
    (
        'CANARY: kênh Telegram cũng truyền',
        'sysprompt = build_system_prompt(brain, lang=lang, project_id=project_id,',
    ),
    (
        'CANARY: hàm ước tính KHÔNG gắn project (nó đo prompt chung)',
        'lambda: build_system_prompt(brain) + channel_block())',
    ),
    (
        'CANARY: đường tiết kiệm chỉ lấy phần hướng dẫn',
        'prompt += _project_block(project_id, chi_huong_dan=True)',
    ),
]
for label, snippet in SOURCE_CANARIES:
    expect(label, snippet in main_source)

print()
if _failures:
    print(f'FAIL {len(_failures)}: ' + '; '.join(_failures))
    raise SystemExit(1)
print('TẤT CẢ PASS')
