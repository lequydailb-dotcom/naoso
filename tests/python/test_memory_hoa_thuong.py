"""A brain ends up with both `memory` and `Memory` side by side, and whatever lands in
the capitalised one is LOST.

    python tests/run.py memory_hoa_thuong

THE REAL INCIDENT
On a Linux VPS the brain "Brain Default" had `memory/` and `Memory/` at the same
time. At 11:37 the assistant saved a memory about the `lam-tho` skill into
`Memory/facts/`, and Naota never saw it again.

How it got lost, step by step:

1. Linux is case-sensitive, so those are two genuinely different folders. A Mac is
   not, which is why a dev machine never showed the bug.
2. Naota's own docs pointed the wrong way: `CLAUDE.md` and `SCHEMA_SEED` (written
   as AGENTS.md into EVERY brain) both said `Memory/`, while every reader opened
   `memory/`. A model following the docs wrote exactly where nobody reads.
3. `_brain_memory_dir` prefers the lowercase folder, so the index loaded into the
   prompt each turn lacked that line, and `memory_index` missed it as well.
4. `/brain/migrate` refused to merge with "memory already exists, skipping", so the
   one broken case was the only case it would not repair.
5. The Structure table matched folder names case-insensitively: it said "memory
   present" and pointed at whichever copy `os.listdir` listed first, possibly the
   forgotten one.

Net effect: written, gone, no error anywhere. A test has to catch this kind of bug;
nobody can be expected to remember it.

A related bug from the same root: `learn._brain_last_active` hard-coded
`Memory/conversations` in capitals, so a modern brain always gave 0.0 and the
curator's "skip cold brains" filter never fired, silently failing at the one job
its comment says it exists for.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-memcase-')
os.environ.setdefault('NAOTA_STATE_DIR', _TMP)

import main  # noqa: E402
import learn  # noqa: E402

failed_checks = []
WORK = Path(_TMP)


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def modern_brain(name):
    """A brain laid out the current way: lowercase memory/ with facts and conversations."""
    root = WORK / name
    for sub in ('facts', 'conversations'):
        (root / 'memory' / sub).mkdir(parents=True, exist_ok=True)
    return root


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def read_or_empty(path):
    return path.read_text(encoding='utf-8') if path.exists() else ''


def fact_files(memory_dir):
    return list((memory_dir / 'facts').glob('*.md'))


# Is this file system case-sensitive? On macOS and Windows it is not and the bug
# cannot happen there, so the sections below skip themselves instead of failing.
case_probe = WORK / '_probe'
(case_probe / 'memory').mkdir(parents=True, exist_ok=True)
CASE_SENSITIVE = not (case_probe / 'Memory').is_dir()
print(f"(hệ thống file {'PHÂN BIỆT' if CASE_SENSITIVE else 'KHÔNG phân biệt'} hoa thường)")


# -- 1. The original case: a memory written under Memory/ comes back word for word --
if CASE_SENSITIVE:
    root = modern_brain('brain-ca-goc')
    put(root / 'memory' / 'MEMORY.md', '- [Xưng hô](memory/facts/xung-ho.md) - dùng bạn/mình\n')
    put(root / 'memory' / 'facts' / 'xung-ho.md', 'bạn/mình\n')
    # The copy that went to the wrong folder at 11:37.
    put(root / 'Memory' / 'facts' / 'skill-lam-tho.md', 'skill viết thơ lục bát\n')
    put(
        root / 'Memory' / 'MEMORY.md',
        '- [Skill sáng tác thơ](Memory/facts/skill-lam-tho.md) - lục bát\n',
    )

    memory_dir = main._brain_memory_dir(str(root))
    index_text = read_or_empty(memory_dir / 'MEMORY.md')

    check(
        'CANARY ca gốc: ký ức ghi vào Memory/ hoa quay lại được chỉ mục nạp vào prompt',
        'lam-tho' in index_text,
    )
    check(
        'nội dung fact còn nguyên, không phải chỉ có cái tên',
        'lục bát' in read_or_empty(memory_dir / 'facts' / 'skill-lam-tho.md'),
    )
    check(
        'ký ức cũ trong memory/ thường không bị bản đến đè mất',
        'xung-ho.md' in index_text
        and read_or_empty(memory_dir / 'facts' / 'xung-ho.md').strip() == 'bạn/mình',
    )
    check(
        'link trong chỉ mục đổi Memory/ -> memory/ cho khớp chỗ file vừa dời tới',
        '(memory/facts/skill-lam-tho.md)' in index_text and '(Memory/' not in index_text,
    )
    check(
        'thư mục Memory/ hoa được dọn đi, không để lại vỏ rỗng gây hiểu nhầm',
        not (root / 'Memory').exists(),
    )
    check('bộ nhớ sau khi gộp vẫn là bản thường', memory_dir.name == 'memory')

    # Every chat turn calls this, so a second call must change nothing.
    again = main._brain_memory_dir(str(root))
    check(
        'gọi lại lần nữa không nhân bản dòng chỉ mục',
        read_or_empty(again / 'MEMORY.md').count('lam-tho') == 1,
    )


# -- 2. Same file name in both: never overwrite; losing a memory beats having a spare --
if CASE_SENSITIVE:
    root = modern_brain('brain-trung-ten')
    put(root / 'memory' / 'facts' / 'cach-lam-viec.md', 'BẢN THƯỜNG\n')
    put(root / 'Memory' / 'facts' / 'cach-lam-viec.md', 'BẢN HOA\n')

    memory_dir = main._brain_memory_dir(str(root))
    kept_names = sorted(p.name for p in fact_files(memory_dir))
    kept_texts = {read_or_empty(p).strip() for p in fact_files(memory_dir)}

    check('trùng tên nhưng nội dung KHÁC thì giữ cả hai bản', len(kept_names) == 2)
    check('CANARY: không bản nào bị đè mất', kept_texts == {'BẢN THƯỜNG', 'BẢN HOA'})
    check('bản đến được đổi tên có ghi rõ nó từ đâu tới', any('Memory' in n for n in kept_names))

    # Byte-identical copies must not leave junk behind.
    root = modern_brain('brain-trung-khit')
    put(root / 'memory' / 'facts' / 'a.md', 'y hệt\n')
    put(root / 'Memory' / 'facts' / 'a.md', 'y hệt\n')
    memory_dir = main._brain_memory_dir(str(root))
    check(
        'nội dung trùng khít từng byte thì bỏ bản thừa, không sinh file rác',
        [p.name for p in fact_files(memory_dir)] == ['a.md'] and not (root / 'Memory').exists(),
    )


# -- 3. An OLD brain with only Memory/ is a valid layout and must be left as it is --
root = WORK / 'brain-cu'
put(root / 'Memory' / 'facts' / 'cu.md', 'ký ức cũ\n')
put(root / 'Memory' / 'MEMORY.md', '- [Cũ](Memory/facts/cu.md)\n')
memory_dir = main._brain_memory_dir(str(root))
check(
    'brain cũ chỉ có Memory/ hoa vẫn dùng đúng thư mục đó, không bị ép đổi',
    memory_dir.name == 'Memory' and memory_dir.is_dir(),
)
check(
    'brain cũ không mất ký ức nào',
    read_or_empty(memory_dir / 'facts' / 'cu.md').strip() == 'ký ức cũ',
)
check(
    'brain cũ không bị đẻ thêm memory/ thường trống bên cạnh',
    not (root / 'memory').is_dir() or not CASE_SENSITIVE,
)


# -- 4. Both names lead to ONE folder (macOS, or a symlink): merging would eat itself --
root = modern_brain('brain-symlink')
put(root / 'memory' / 'facts' / 'x.md', 'một bản duy nhất\n')
try:
    (root / 'Memory').symlink_to(root / 'memory', target_is_directory=True)
    symlink_made = True
except (OSError, NotImplementedError):
    symlink_made = False
if symlink_made:
    memory_dir = main._brain_memory_dir(str(root))
    check(
        'CANARY: hai tên trỏ cùng một thư mục thì KHÔNG gộp, file không bốc hơi',
        read_or_empty(memory_dir / 'facts' / 'x.md').strip() == 'một bản duy nhất',
    )


# -- 5. The Structure table must name the folder the app ACTUALLY reads --
def memory_row(brain_root):
    return next(row for row in main._check_structure(brain_root) if row['key'] == 'memory')


if CASE_SENSITIVE:
    root = modern_brain('brain-bang-cau-truc')
    (root / 'Memory').mkdir(parents=True, exist_ok=True)
    row = memory_row(root)
    check(
        'bảng Cấu trúc chỉ vào bản chuẩn chữ thường, không vào bản đang bị bỏ quên',
        row['present'] and row['where'] == 'memory',
    )
    # It has to agree with _thu_muc_bo_nho: two places with two answers is how this began.
    check(
        'CANARY: bảng Cấu trúc và _thu_muc_bo_nho nói cùng một thư mục',
        row['where'] == main._thu_muc_bo_nho(root).name,
    )

# A vault in the old capitalised style (only Memory/) still counts as having memory.
old_style_root = WORK / 'brain-bang-cu'
(old_style_root / 'Memory').mkdir(parents=True)
check(
    'vault chỉ có Memory/ hoa vẫn được tính là có bộ nhớ (không báo thiếu oan)',
    memory_row(old_style_root)['present'],
)


# -- 6. Nothing the product ships still teaches the capitalised path --
claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
check(
    'CANARY: CLAUDE.md không còn dạy đường brain/Memory/ chữ hoa', 'brain/Memory/' not in claude_md
)
check(
    'CLAUDE.md có nói thẳng rằng tên thư mục là chữ thường',
    'memory' in claude_md and 'lowercase' in claude_md,
)
check(
    'CANARY: AGENTS.md seed vào mọi brain không còn ghi `Memory/`',
    '`Memory/`' not in main.SCHEMA_SEED and '`memory/`' in main.SCHEMA_SEED,
)

# A trimmed memory index ends with a hint on where to read more; that hint must be right.
long_index = '\n'.join(
    f"- [Ký ức {n}](memory/facts/k{n}.md) - {'mô tả dài ' * 40}" for n in range(400)
)
trimmed_index = main._fit_memory_index(long_index, cap=20000)
check(
    'CANARY: lời chỉ đường trong chỉ mục rút gọn trỏ memory/ thường, không phải Memory/',
    'Memory/' not in trimmed_index,
)


# -- 7. The related bug: the curator's cold-brain filter hard-coded capitals and never fired --
class _FixedRoot:
    """Stand-in for LearnFeature deps that always answers with one brain folder."""

    def __init__(self, root):
        self._root = root

    def brain_root(self, brain):
        return str(self._root)


def last_active(brain_root):
    feature = learn.LearnFeature.__new__(learn.LearnFeature)
    feature.deps = _FixedRoot(brain_root)
    return learn.LearnFeature._brain_last_active(feature, 'brain')


root = modern_brain('brain-curator')
put(root / 'memory' / 'conversations' / '2026-09-06.md', 'hội thoại\n')
check(
    'CANARY: brain hiện đại (memory/ thường) đo được lần cuối trò chuyện, không trả 0.0',
    last_active(root) > 0,
)

old_curator_root = WORK / 'brain-curator-cu'
put(old_curator_root / 'Memory' / 'conversations' / '2026-09-06.md', 'hội thoại\n')
check(
    'brain cũ (Memory/ hoa) vẫn đo được như trước, không phá bản cũ',
    last_active(old_curator_root) > 0,
)

check(
    'brain không có thư mục hội thoại vẫn trả 0.0 chứ không nổ',
    last_active(WORK / 'brain-khong-ton-tai') == 0.0,
)


shutil.rmtree(_TMP, ignore_errors=True)
print(('FAILED: ' + ', '.join(failed_checks)) if failed_checks else 'ALL OK')
sys.exit(1 if failed_checks else 0)
