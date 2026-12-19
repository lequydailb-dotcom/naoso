"""Documents, links and a working folder for a team chat.

Underneath, a team is an ordinary conversation (a `sessions` row with channel `team:<id>`), so
the team's documents ARE that conversation's documents (`session_files`, `session_links`) and
its working folder IS that conversation's pinned folder (`coding_store`). Nothing new is stored:
the main chat's machinery is reused.

Team turns are text only (team chat T1 decision R3: no file tools, no MCP), so a member cannot
open a file; it reads only what the server puts in its prompt. Attached text files are pinned
(their content is loaded, within the same token caps as a chat's pinned files); a PDF or Word
file gets a text copy beside it that is pinned instead; a pinned working folder is shown as a
short tree.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Callable, Iterable, List, Optional

MAX_PER_SEND = 10
TREE_DEPTH = 2
TREE_MAX = 120
HIDDEN = ('.', 'node_modules', '__pycache__')
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.gif', '.webp')

_FORBIDDEN_IN_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
# A picture description as `save_description` names it ("x - mo ta anh.txt", "x - mo ta anh (2).txt").
_DESCRIPTION_RE = re.compile(r' - mo ta anh( \(\d+\))?\.txt$', re.I)

_DOCS_HEADING = '\n\n# === TÀI LIỆU VÀ LINK CỦA NHÓM ===\n'
_LOADED_HEADING = '\n\n# === NỘI DUNG TÀI LIỆU CỦA NHÓM (nạp sẵn) ==='
_FOLDER_HEADING = '\n\n# === THƯ MỤC LÀM VIỆC CỦA NHÓM ===\n'
# How a member may use the documents: a Work/Help turn has tools, an ordinary team turn does not.
# PDF, Word and Excel go through the hub reader (doc_text), never through shell commands a gated
# team would have to approve one by one (seen in practice).
_DOCS_HOW_WITH_TOOLS = (
    'Lượt làm việc này có công cụ: mở thẳng file theo đường dẫn khi cần đọc hết hay sửa; '
    'phần nạp sẵn bên dưới chỉ là bản đọc nhanh. File PDF, Word (.docx), Excel (.xlsx): đọc '
    'bằng tool naota_read_file (Naota bóc sẵn chữ, mọi sheet, giá trị công thức và ô lỗi), '
    'ĐỪNG viết lệnh shell để giải nén hay chuyển đổi file. Trang PDF scan không có lớp chữ thì '
    'nói rõ trang nào chưa đọc được. Ảnh thì đọc tài liệu "mô tả ảnh" đi kèm hay mở ảnh nếu '
    'engine của bạn xem được ảnh.'
)
_DOCS_HOW_TEXT_ONLY = (
    'Lượt nhóm chỉ chữ: bạn KHÔNG mở được file hay link; chỉ đọc được phần nội dung đã nạp sẵn '
    'bên dưới. Ảnh thì đọc tài liệu "mô tả ảnh" đi kèm (một bộ não khác đã xem hộ); ảnh hay tài '
    'liệu chưa nạp thì nói rõ là chưa đọc được, đừng đoán nội dung từ cái tên.'
)
_FOLDER_HOW_WITH_TOOLS = (
    'Lượt làm việc này chạy ngay trong thư mục đó: đọc, sửa file và chạy lệnh ở đây khi bước '
    'của bạn cần.\n'
)
_FOLDER_HOW_TEXT_ONLY = (
    'Đây là cây thư mục để cả nhóm biết dự án gồm gì. Lượt nhóm không mở được file trong đó; '
    'cần đọc file nào thì nhờ chủ nhóm gắn file đó vào tài liệu của nhóm.\n'
)


def _safe_name(name: str) -> str:
    cleaned = _FORBIDDEN_IN_NAME.sub('_', str(name or '').strip()).strip(' .')
    return cleaned[:120] or 'file'


def _unique(dest_dir: Path, name: str) -> Path:
    """`dest_dir/name`, or "name (2)", "name (3)"... when taken."""
    candidate = dest_dir / name
    if not candidate.exists():
        return candidate
    base = Path(name)
    for number in range(2, 1000):
        candidate = dest_dir / f'{base.stem} ({number}){base.suffix}'
        if not candidate.exists():
            return candidate
    count = len(list(dest_dir.iterdir()))
    return dest_dir / f'{base.stem} ({count}){base.suffix}'


def _inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def _slashed(value) -> str:
    return str(value or '').replace('\\', '/')


def rows_to_drop(rows: Iterable[dict], team_dir_rel: str, need: int = 1) -> List[str]:
    """Ids of the document rows that must leave a full team list to make room for `need` new ones:
    the OLDEST pictures sent in the team and the oldest descriptions written for them, nothing
    else.

    Why (customer, 2026-11-12: "up hình tới một lúc nó không cho up nữa"): a conversation holds a
    fixed number of documents. Each picture sent in a team takes two places (the picture, and the
    text another brain wrote about it so text-only turns can read it), so about 25 picture
    messages filled the list and every file after that was dropped silently. Pictures are what
    fills the list and what ages: the newest stay, the oldest leave the list (the file stays on
    disk and its message stays in the chat). A document the owner attached (a price list, a brief,
    a PDF and its text copy) never leaves on its own.

    `rows` are `list_session_files` rows; `team_dir_rel` is the team's own upload folder as it
    appears in `path`.
    """
    team_prefix = _slashed(team_dir_rel).rstrip('/') + '/'
    candidates = []
    for row in rows or []:
        stored = _slashed(row.get('path'))
        if not stored.startswith(team_prefix):
            continue  # a file of the brain itself: the owner put it there
        is_picture = Path(stored).suffix.lower() in IMAGE_SUFFIXES
        if is_picture or _DESCRIPTION_RE.search(stored):
            candidates.append((float(row.get('added_at') or 0), str(row.get('id') or '')))
    candidates.sort()
    oldest = candidates[: max(0, int(need))]
    return [row_id for _, row_id in oldest if row_id]


def _keep_folder(entry, source, brain_root, to_rel, add, pin):
    """A brain folder joins as ONE document (path ending in "/"), pinned so its tree is loaded."""
    # 2026-11-12 (owner: "chọn được cả thư mục"). A text-only team turn cannot list a folder, so
    # the tree is all it reads of it. Staged folders do not exist, and the brain root itself is
    # not something to attach.
    if source == brain_root or not _inside(source, brain_root):
        return None
    label = _safe_name(entry.get('name') or source.name)
    relative = to_rel(source).rstrip('/') + '/'
    doc_id = add(relative, label)
    if not doc_id:
        return None
    pin(doc_id)
    return {'name': label, 'path': relative, 'image': False, 'dir': True}


def _pin_text_copy(text, dest, label, folder, to_rel, add, pin) -> None:
    """Write the extracted text next to the document and pin that copy."""
    copy = _unique(folder, dest.stem + '.txt')
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(text, encoding='utf-8')
    copy_id = add(to_rel(copy), f'{label} (chữ)')
    if copy_id:
        pin(copy_id)


def save(
    attachments: Iterable[dict],
    *,
    staging: Path,
    brain_root: Path,
    dest_dir: Path,
    to_rel: Callable[[Path], str],
    add: Callable[[str, str], Optional[str]],
    pin: Callable[[str], object],
    readable: Iterable[str],
    extract: Optional[Callable[[Path], str]] = None,
    extract_suffixes: Iterable[str] = (),
) -> List[dict]:
    """Keep files attached in a team (from the upload staging area, or already in the brain) as
    team documents.

    A staged upload is copied into `dest_dir` (inside the brain: staging is swept after a few
    days); a file already in the brain stays where it is. Each file becomes a document row of the
    team's conversation; text files are pinned so team turns read them; a PDF or Word file gets a
    pinned `.txt` copy. Anything outside staging and the brain is refused. A brain folder becomes
    one pinned row (its tree is what turns read). Returns [{name, path, image}] for what was kept.
    """
    staging = Path(staging).resolve()
    brain_root = Path(brain_root).resolve()
    text_suffixes = {suffix.lower() for suffix in readable}
    convertible = {suffix.lower() for suffix in extract_suffixes}
    kept = []
    for entry in list(attachments or [])[:MAX_PER_SEND]:
        if not isinstance(entry, dict):
            continue
        try:
            source = Path(str(entry.get('path') or '')).resolve()
        except (OSError, RuntimeError):
            continue
        if source.is_dir():
            folder_doc = _keep_folder(entry, source, brain_root, to_rel, add, pin)
            if folder_doc is not None:
                kept.append(folder_doc)
            continue
        if not source.is_file():
            continue
        from_staging = _inside(source, staging)
        if not from_staging and not _inside(source, brain_root):
            continue  # never pull a file from elsewhere on the machine into a team
        label = _safe_name(entry.get('name') or source.name)
        if from_staging:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique(dest_dir, label)
            shutil.copy2(source, dest)
        else:
            dest = source
        suffix = dest.suffix.lower()
        doc_id = add(to_rel(dest), label)
        if not doc_id:
            continue  # the team already holds as many documents as a conversation may
        if suffix in text_suffixes:
            pin(doc_id)
        elif extract is not None and suffix in convertible:
            text = extract(dest) or ''
            if text and not text.startswith('ERROR'):
                copy_folder = dest.parent if from_staging else dest_dir
                _pin_text_copy(text, dest, label, copy_folder, to_rel, add, pin)
        kept.append({'name': label, 'path': to_rel(dest), 'image': suffix in IMAGE_SUFFIXES})
    return kept


def save_description(
    names: List[str],
    text: str,
    who: str,
    *,
    dest_dir: Path,
    to_rel: Callable[[Path], str],
    add: Callable[[str, str], Optional[str]],
    pin: Callable[[str], object],
) -> Optional[str]:
    """Keep what another brain saw in the pictures of a team message as a pinned text document.

    Team turns are text only, so a member cannot look at a picture; this description is what it
    reads instead. One file per message, named after the first picture. Returns the document
    path, or None when nothing was kept.
    """
    description = str(text or '').strip()
    if not description or not names:
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    joined = ', '.join(names)
    target = _unique(dest_dir, f'{Path(_safe_name(names[0])).stem} - mo ta anh.txt')
    seen_by = f' (do {who} xem hộ)' if who else ''
    target.write_text(f'Mô tả ảnh {joined}{seen_by}:\n\n{description}\n', encoding='utf-8')
    doc_id = add(to_rel(target), f'{joined} (mô tả ảnh)')
    if not doc_id:
        return None
    pin(doc_id)
    return to_rel(target)


def _hidden(entry: Path) -> bool:
    return entry.name.startswith(HIDDEN[0]) or entry.name in HIDDEN[1:]


def tree(folder: str, depth: int = TREE_DEPTH, cap: int = TREE_MAX) -> List[str]:
    """A short indented listing of a folder (folders first), at most `cap` lines, hidden entries
    left out."""
    if not folder or not Path(folder).is_dir():
        return []
    listing: List[str] = []

    def visit(directory: Path, level: int) -> None:
        try:
            children = sorted(
                directory.iterdir(), key=lambda child: (not child.is_dir(), child.name.lower())
            )
        except OSError:
            return
        for child in children:
            if len(listing) >= cap:
                return
            if _hidden(child):
                continue
            is_folder = child.is_dir()
            listing.append(f'{"  " * level}- {child.name}{"/" if is_folder else ""}')
            if is_folder and level + 1 < depth:
                visit(child, level + 1)

    visit(Path(folder), 0)
    if len(listing) >= cap:
        listing.append('  ... (còn nữa, đã cắt)')
    return listing


def block(listed: List[str], loaded: List[str], folder: str, tools: bool = False) -> str:
    """The team documents block of a member's prompt; "" when the team has nothing attached and no
    folder. `tools=True` uses the wording of a Work/Help turn, which can open files and the folder
    itself."""
    parts = []
    if listed:
        usage = _DOCS_HOW_WITH_TOOLS if tools else _DOCS_HOW_TEXT_ONLY
        parts.append(
            f'{_DOCS_HEADING}Chủ nhóm gắn các tài liệu và link này cho cả nhóm. {usage}\n'
            + '\n'.join(listed)
        )
    if loaded:
        parts.append(_LOADED_HEADING + ''.join(loaded))
    tree_lines = tree(folder)
    if folder:
        usage = _FOLDER_HOW_WITH_TOOLS if tools else _FOLDER_HOW_TEXT_ONLY
        parts.append(
            f'{_FOLDER_HEADING}Chủ nhóm ghim thư mục: {folder}\n{usage}' + '\n'.join(tree_lines)
        )
    return ''.join(parts)
