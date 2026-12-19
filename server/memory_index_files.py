"""File nào trong thư mục memory/ của một bộ não là mục lục ký ức.

MEMORY.md là mục lục lõi, được nạp sẵn trước mỗi lượt chat, nên bộ não nhiều ký ức có thể tách nó ra:
các dòng lõi ở lại MEMORY.md, phần còn lại sang các file mục lục phụ trong memory/. Trước khi có
module này Naota chỉ biết MEMORY.md, nên vòng học và người tuyển chọn thấy mọi ký ức ghi ở chỗ khác
là "thiếu" và chèn thêm một dòng trùng vào MEMORY.md, đẩy nó vượt NAOTA_MEMORY_INDEX_MAX trở lại.

Mục lục phụ là một file Markdown nằm thẳng trong memory/, hoặc khai `type: index` ở frontmatter, hoặc
mang tên `muc-luc-*.md` (quy ước một bộ não thật đã dùng sẵn). Các dòng trong đó theo đúng dạng của
MEMORY.md: `- [Tiêu đề](facts/<slug>.md) - gợi nhớ`. Chỉ MEMORY.md được nạp sẵn; các file kia đọc
khi cần."""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

CORE = 'MEMORY.md'
_TYPE_INDEX = re.compile(r"^type:\s*['\"]?index['\"]?\s*$", re.M | re.I)
_NAME_PREFIXES = ('muc-luc',)
# Frontmatter chỉ cần đọc phần đầu file là đủ.
_HEAD_CHARS = 800


def _declares_index(path: Path) -> bool:
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            opening = handle.read(_HEAD_CHARS)
    except OSError:
        return False
    if not opening.startswith('---'):
        return False
    closing_at = opening.find('\n---', 3)
    if closing_at <= 0:
        return False
    return _TYPE_INDEX.search(opening[3:closing_at]) is not None


def _is_secondary(path: Path) -> bool:
    if path.name == CORE:
        return False
    return path.stem.casefold().startswith(_NAME_PREFIXES) or _declares_index(path)


def secondary_indexes(mem_dir) -> List[Path]:
    """Các file mục lục phụ, xếp theo tên. Không bao giờ ném lỗi."""
    folder = Path(mem_dir)
    try:
        candidates = sorted(folder.glob('*.md')) if folder.is_dir() else []
    except OSError:
        return []
    return [path for path in candidates if _is_secondary(path)]


def index_files(mem_dir) -> List[Path]:
    """MEMORY.md đứng đầu (khi có), rồi tới các mục lục phụ."""
    core = Path(mem_dir) / CORE
    leading = [core] if core.is_file() else []
    return leading + secondary_indexes(mem_dir)


def all_index_text(mem_dir) -> str:
    """Chữ của mọi file mục lục nối lại, MEMORY.md trước. Dùng để hỏi "ký ức này có được ghi ở đâu không"."""
    texts = []
    for path in index_files(mem_dir):
        try:
            texts.append(path.read_text(encoding='utf-8', errors='replace'))
        except OSError:
            continue
    return '\n'.join(texts)


def listed(mem_dir, slug: str, text: str | None = None) -> bool:
    """True khi facts/<slug>.md có trong MEMORY.md hay một mục lục phụ nào đó."""
    haystack = all_index_text(mem_dir) if text is None else text
    return f'facts/{slug}.md' in haystack
