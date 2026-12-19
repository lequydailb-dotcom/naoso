"""File tools for coding with the API engines: paged reads, targeted edits, code search.

Why this module exists
----------------------
The API engines (OpenRouter, OpenAI, Anthropic API, Gemini...) once had only three file tools:
read a whole file, overwrite a whole file, list a folder. Changing ONE line of a 2,000 line file
meant sending all 2,000 lines back: slow, expensive, and code the model was not looking at often
went missing. Claude Code, Codex and Hermes Agent all offer "replace this passage with that one",
which is the main reason their edits land precisely.

The ideas come from Hermes Agent (github.com/NousResearch/hermes-agent, MIT licence): a ladder of
fuzzy matching strategies (`tools/fuzzy_match.py`), numbered reads and errors the model can learn
from (`tools/file_tools.py`), reporting only the errors an edit introduced
(`tools/file_operations_lint.py`) and refusing to overwrite an unread file
(`tools/file_tools_write_guards.py`). The code here is Naota's own.

Nothing in here knows about the hub, permissions or safe paths: every path it receives has already
been approved by `mcp_hub._safe_path`. That keeps the module testable against a temp folder, with
no hub to build, and keeps the "what may be touched" decision in one place.

Standard library only.
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import winproc  # child processes run without a console window on Windows

Span = Tuple[int, int]

# ----- paged reading -----
# A page holds at most 2000 lines (as in Hermes) and 50,000 characters. Hermes allows 100,000, but
# Naota's tool loop trims every result of a Coding session to `engine.CAT_KET_QUA_CODING` (60,000)
# and would cut a longer page in its middle. A 50,000 page arrives whole; the model pages on with
# `offset`.
DOC_DONG_MAC_DINH = 2000
DOC_KY_TU_TOI_DA = 50_000

_NUMBERED_LINE = re.compile(r'^\s*\d+\|')


def _to_int(value, fallback: int) -> int:
    try:
        return int(value or fallback)
    except (TypeError, ValueError):
        return fallback


def doc_theo_dong(
    text: str, offset: int = 1, limit: int = DOC_DONG_MAC_DINH
) -> Tuple[str, int, int]:
    """(numbered text "N|line", last line read, total lines).

    When the character cap is reached the page ends on a LINE BOUNDARY, never inside a line: a
    half line is a line the model would copy wrongly into old_string on its next edit."""
    rows = text.split('\n')
    if text.endswith('\n'):
        rows.pop()  # the empty piece after the final newline is not a line
    total = len(rows)
    try:
        first = max(1, int(offset or 1))
    except (TypeError, ValueError):
        first = 1
    count = max(1, min(_to_int(limit, DOC_DONG_MAC_DINH), DOC_DONG_MAC_DINH))
    if total == 0:
        return '(file rỗng)', 0, 0
    if first > total:
        return f'(file chỉ có {total} dòng, offset {first} đã quá cuối file)', total, total
    stop = min(total, first - 1 + count)
    width = len(str(min(total, first + count - 1)))
    page: List[str] = []
    size = 0
    last = first - 1
    for number in range(first, stop + 1):
        numbered = str(number).rjust(width) + '|' + rows[number - 1]
        cost = len(numbered) + 1
        if page and size + cost > DOC_KY_TU_TOI_DA:
            break
        page.append(numbered)
        size += cost
        last = number
    body = '\n'.join(page)
    if last < total:
        body += (
            f'\n… [đã đọc dòng {first}-{last} trên tổng {total}. '
            f'Đọc tiếp: gọi lại với offset={last + 1}]'
        )
    return body, last, total


# ----- who read what, so unread files are not overwritten -----
# Keyed by (session, absolute path). Only Coding sessions consult it; the brain still writes its
# notes freely, since memories, reports and drafts never needed a read first.
_READS: Dict[Tuple[str, str], dict] = {}
_READS_LOCK = threading.Lock()
_READS_CAP = 4096  # plenty for a long day of work without growing for ever


def _modified_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _read_key(sid: str, path) -> Tuple[str, str]:
    return str(sid), str(Path(path).resolve())


def ghi_nhan_doc(sid: str, p: Path, den_dong: int, tong: int, offset: int = 1) -> None:
    """Record how far session `sid` has read `p`. Reading on from line 1 to the end without a gap
    counts as a full read."""
    if not sid:
        return
    key = _read_key(sid, p)
    with _READS_LOCK:
        entry = _READS.get(key) or {}
        stamp = _modified_ns(Path(p))
        if entry.get('mtime') != stamp:
            entry = {'mtime': stamp, 'toi': 0}  # the file changed: earlier reads no longer count
        reached = int(entry.get('toi') or 0)
        # Contiguous: this read starts no later than one line past what was already covered.
        if offset <= reached + 1:
            entry['toi'] = max(reached, int(den_dong))
        entry['tong'] = int(tong)
        _READS[key] = entry
        while len(_READS) > _READS_CAP:
            del _READS[next(iter(_READS))]


def ghi_nhan_ghi(sid: str, p: Path) -> None:
    """Just written or edited: the model knows the current content, so treat it as fully read."""
    if not sid:
        return
    key = _read_key(sid, p)
    with _READS_LOCK:
        _READS[key] = {'mtime': _modified_ns(Path(p)), 'toi': 10**9, 'tong': 0}


def chan_ghi_de(sid: str, p: Path) -> str:
    """Why overwriting `p` is refused, or '' when allowed. Call it BEFORE touching the disk."""
    target = Path(p)
    if not sid or not target.exists():
        return ''
    with _READS_LOCK:
        entry = dict(_READS.get((str(sid), str(target.resolve()))) or {})
    name = target.name
    if not entry:
        return (
            f"ERROR: chưa ghi đè '{name}' vì phiên này chưa đọc file đó. "
            'Ghi đè mù là cách nhanh nhất làm mất code người khác vừa viết. '
            'Sửa vài chỗ thì dùng naota_edit_file; thật sự cần viết lại cả file thì '
            'đọc trọn nó bằng naota_read_file trước rồi ghi.'
        )
    if entry.get('mtime') != _modified_ns(target):
        return (
            f"ERROR: chưa ghi đè '{name}' vì file đã đổi kể từ lần phiên này đọc nó "
            '(có thể người dùng vừa sửa tay, hoặc một lệnh vừa ghi vào). '
            'Đọc lại file rồi mới quyết định, hoặc dùng naota_edit_file để chỉ sửa đúng đoạn cần.'
        )
    if int(entry.get('toi') or 0) < int(entry.get('tong') or 0):
        return (
            f"ERROR: chưa ghi đè '{name}' vì phiên này mới đọc tới dòng {entry.get('toi')} "
            f"trên {entry.get('tong')}. "
            'Ghi đè cả file khi chưa thấy hết là xoá mất phần chưa đọc. '
            'Đọc nốt bằng offset, hoặc dùng naota_edit_file.'
        )
    return ''


def giong_output_doc(content: str) -> bool:
    """Is this text naota_read_file output ("N|...") pasted back?"""
    sample = [line for line in str(content or '').split('\n') if line.strip()][:8]
    if len(sample) < 3:
        return False
    numbered = sum(1 for line in sample if _NUMBERED_LINE.match(line))
    return numbered >= max(3, len(sample) - 1)


def _strip_line_numbers(text: str) -> str:
    """Drop the "N|" prefixes when EVERY non-blank line has one (copied straight from a read)."""
    rows = text.split('\n')
    filled = [row for row in rows if row.strip()]
    if not filled or not all(_NUMBERED_LINE.match(row) for row in filled):
        return text
    return '\n'.join(_NUMBERED_LINE.sub('', row, count=1) if row.strip() else row for row in rows)


# ----- fuzzy matching -----
# The model types old_string from memory or from a read, and slips where people do not look:
# indentation, trailing spaces, curly quotes, a "\n" escaped twice. A ladder of strategies from
# strict to loose recovers nearly all of these without guessing. The FIRST strategy with a result
# wins, so an exact match always takes precedence.
# (Written as escapes on purpose: the source itself must not contain these dash characters.)
_UNICODE_MAP = {
    '\u201c': '"',
    '\u201d': '"',
    '\u2018': "'",
    '\u2019': "'",
    '\u2014': '--',
    '\u2013': '-',
    '\u2026': '...',
    '\u00a0': ' ',
    '\u2212': '-',
    '\u2002': ' ',
    '\u2003': ' ',
    '\u2009': ' ',
    '\u202f': ' ',
    '\u3000': ' ',
}
_UNICODE_TABLE = str.maketrans(_UNICODE_MAP)

# The two similarity strategies run only on files of reasonable length: they compare every window
# of lines with SequenceMatcher, so the cost grows with file lines times old_string lines.
_FUZZY_MAX_LINES = 20_000


def _plain_unicode(text: str) -> str:
    return text.translate(_UNICODE_TABLE)


def _pattern_lines(pattern: str) -> List[str]:
    rows = pattern.split('\n')
    if len(rows) > 1 and not rows[-1]:
        rows.pop()
    return rows


def _line_starts(rows: List[str]) -> List[int]:
    """Character offset where each line starts, plus one past the end."""
    starts = [0]
    for row in rows:
        starts.append(starts[-1] + len(row) + 1)
    return starts


def _window_span(starts: List[int], first: int, count: int) -> Span:
    """Character span of lines [first, first+count), without the final newline."""
    begin = starts[first]
    return begin, max(begin, starts[first + count] - 1)


def _exact(content: str, pattern: str) -> List[Span]:
    spans: List[Span] = []
    if not pattern:
        return spans
    at = content.find(pattern)
    while at >= 0:
        end = at + len(pattern)
        spans.append((at, end))
        at = content.find(pattern, end)
    return spans


def _scan_windows(rows: List[str], width: int, fits: Callable[[int], bool]) -> List[Span]:
    """Slide a window of `width` lines; a matching window is taken and skipped over whole."""
    starts = _line_starts(rows)
    spans: List[Span] = []
    index = 0
    while index <= len(rows) - width:
        if fits(index):
            spans.append(_window_span(starts, index, width))
            index += width
        else:
            index += 1
    return spans


def _by_lines(content: str, pattern: str, normalize) -> List[Span]:
    rows = content.split('\n')
    wanted = [normalize(row) for row in _pattern_lines(pattern)]
    width = len(wanted)
    if not width or width > len(rows):
        return []
    seen = [normalize(row) for row in rows]
    return _scan_windows(rows, width, lambda i: seen[i : i + width] == wanted)


def _trimmed_lines(content, pattern):
    return _by_lines(content, pattern, str.strip)


def _collapsed_spaces(content, pattern):
    return _by_lines(content, pattern, lambda row: ' '.join(row.split()))


def _loose_indent(content, pattern):
    return _by_lines(content, pattern, str.lstrip)


def _double_escaped(content, pattern):
    # Only when old_string has NO real newline but does contain a literal "\n" or "\t": the sign of
    # a double escape. Real newlines plus a literal "\n" is genuine source code; leave it alone.
    if '\n' in pattern or ('\\n' not in pattern and '\\t' not in pattern):
        return []
    decoded = pattern
    for escaped, plain in (('\\n', '\n'), ('\\t', '\t'), ('\\"', '"'), ("\\'", "'")):
        decoded = decoded.replace(escaped, plain)
    return _exact(content, decoded) or _trimmed_lines(content, decoded)


def _outer_whitespace(content, pattern):
    core = pattern.strip()
    if not core or core == pattern:
        return []
    return _exact(content, core)


def _unicode_folded(content, pattern):
    if _plain_unicode(content) == content and _plain_unicode(pattern) == pattern:
        return []
    # Compared line by line after folding: a replacement may change the length ("…" becomes "..."),
    # so character offsets in the folded text are useless, while lines still pair up one to one.
    return _by_lines(content, pattern, lambda row: _plain_unicode(row).strip())


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _anchored_block(content, pattern):
    rows = content.split('\n')
    wanted = _pattern_lines(pattern)
    width = len(wanted)
    if width < 3 or width > len(rows) or len(rows) > _FUZZY_MAX_LINES:
        return []
    head, tail = wanted[0].strip(), wanted[-1].strip()
    if not head or not tail:
        return []
    middle = '\n'.join(row.strip() for row in wanted[1:-1])
    candidates = []
    for index in range(len(rows) - width + 1):
        if rows[index].strip() != head or rows[index + width - 1].strip() != tail:
            continue
        inner = '\n'.join(row.strip() for row in rows[index + 1 : index + width - 1])
        candidates.append((index, _similarity(middle, inner)))
    if not candidates:
        return []
    # A lone candidate only has to be half alike; among several, the bar is higher.
    bar = 0.50 if len(candidates) == 1 else 0.70
    starts = _line_starts(rows)
    return [_window_span(starts, index, width) for index, score in candidates if score >= bar]


def _close_context(content, pattern):
    rows = content.split('\n')
    wanted = [row.strip() for row in _pattern_lines(pattern)]
    width = len(wanted)
    if width < 2 or width > len(rows) or len(rows) > _FUZZY_MAX_LINES:
        return []

    def fits(index):
        for expected, actual in zip(wanted, rows[index : index + width]):
            if not expected:
                continue  # a blank line in old_string matches anything
            actual = actual.strip()
            if expected != actual and _similarity(expected, actual) < 0.80:
                return False
        return True

    return _scan_windows(rows, width, fits)


CHIEN_LUOC = (
    ('exact', _exact),
    ('line_trimmed', _trimmed_lines),
    ('whitespace_normalized', _collapsed_spaces),
    ('indentation_flexible', _loose_indent),
    ('escape_normalized', _double_escaped),
    ('trimmed_boundary', _outer_whitespace),
    ('unicode_normalized', _unicode_folded),
    ('block_anchor', _anchored_block),
    ('context_aware', _close_context),
)
# These two match on how ALIKE text is, not on a normalized form. They may be used, but never for
# replace_all (a 70% bar applied ten times is ten wrong edits) and always with a reminder to check
# the diff.
TUONG_TU = {'block_anchor', 'context_aware'}


def tim_khop(
    content: str, pattern: str, replace_all: bool = False
) -> Tuple[List[Tuple[int, int]], str]:
    """(match spans, strategy name), or ([], '') when no strategy matches."""
    for name, strategy in CHIEN_LUOC:
        if replace_all and name in TUONG_TU:
            continue
        try:
            found = strategy(content, pattern)
        except Exception:
            found = []
        if found:
            return found, name
    return [], ''


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _reindent(new: str, old: str, matched: str) -> str:
    """After a line-based fuzzy match the file's indentation may differ from old_string's; shift
    new_string the same way.

    The mapping is learned from the pairs (old_string line, matched file line), which line up since
    both have the same number of lines. If the model typed 2 spaces where the file uses 4 the map
    is {"": "", "  ": "    "} and every new line indented by 2 gets 4. An indent missing from the map
    is scaled when the whole map shares one ratio, and kept as it is otherwise."""
    mapping: Dict[str, str] = {}
    for typed, actual in zip(old.split('\n'), matched.split('\n')):
        if typed.strip() and actual.strip():
            mapping.setdefault(_indent_of(typed), _indent_of(actual))
    if all(typed == actual for typed, actual in mapping.items()):
        return new
    ratios = set()
    for typed, actual in mapping.items():
        if typed and not typed.strip(' ') and not actual.strip(' '):
            ratios.add(len(actual) / len(typed))
    ratio = next(iter(ratios)) if len(ratios) == 1 else None
    shifted = []
    for line in new.split('\n'):
        indent = _indent_of(line)
        rest = line[len(indent) :]
        if not line.strip():
            shifted.append(line)
        elif indent in mapping:
            shifted.append(mapping[indent] + rest)
        elif ratio and indent and not indent.strip(' '):
            shifted.append(' ' * int(round(len(indent) * ratio)) + rest)
        else:
            shifted.append(line)
    return '\n'.join(shifted)


def _line_number_at(content: str, position: int) -> int:
    return content.count('\n', 0, position) + 1


def _nearest_lines(content: str, pattern: str, wanted: int = 3) -> str:
    rows = content.split('\n')
    probe = ''
    for row in _pattern_lines(pattern):
        if row.strip():
            probe = row.strip()
            break
    if not probe or not rows:
        return ''
    stripped = [row.strip() for row in rows]
    close = difflib.get_close_matches(probe, stripped, n=wanted, cutoff=0.5)
    if not close:
        return ''
    used = set()
    hints = []
    for candidate in close:
        index = next(
            (i for i, row in enumerate(stripped) if row == candidate and i not in used), None
        )
        if index is not None:
            used.add(index)
            hints.append(f'  L{index + 1}: {rows[index].strip()[:160]}')
    return 'Dòng gần giống nhất trong file:\n' + '\n'.join(hints)


# Failed edits in a row on one file within one session; at the third the model is told to re-read.
_FAILED_EDITS: Dict[Tuple[str, str], int] = {}


def _count_failure(sid: str, p: Path, failed: bool) -> int:
    key = (str(sid or ''), str(p))
    if not failed:
        _FAILED_EDITS.pop(key, None)
        return 0
    _FAILED_EDITS[key] = _FAILED_EDITS.get(key, 0) + 1
    if len(_FAILED_EDITS) > 2048:
        _FAILED_EDITS.pop(next(iter(_FAILED_EDITS)))
    return _FAILED_EDITS[key]


def _unchanged(content: str) -> dict:
    """Result for an edit that is already in the file: success with nothing to write."""
    return {'ok': True, 'content': content, 'so_cho': 0, 'chien_luoc': '', 'khong_doi': True}


def _refusal(message: str) -> dict:
    return {'ok': False, 'loi': message}


def thay_the(content: str, old: str, new: str, replace_all: bool = False) -> dict:
    """Work out the new content without touching the disk.

    Returns a dict with: ok, content (the new text), so_cho, chien_luoc, loi, khong_doi (the edit
    was already applied)."""
    old = _strip_line_numbers(str(old or ''))
    new = _strip_line_numbers(str(new or ''))
    if not old.strip():
        return _refusal('old_string rỗng. Truyền đúng đoạn chữ đang có trong file cần thay.')
    if old == new:
        return _refusal(
            'old_string và new_string giống hệt nhau nên không có gì để sửa. '
            'old_string là đoạn đang có, new_string là đoạn muốn thay vào.'
        )
    spans, strategy = tim_khop(content, old, replace_all)
    if not spans:
        # The edit landed on an earlier turn and the model sent it again: new_string is already in
        # the file, so call it done.
        if new.strip() and new in content:
            return _unchanged(content)
        hint = _nearest_lines(content, old)
        message = (
            'Không tìm thấy old_string trong file. Kiểm tra lại từng ký tự '
            '(thụt lề, dấu nháy, khoảng trắng), hoặc đọc lại đúng đoạn đó bằng naota_read_file '
            'với offset rồi chép nguyên văn.'
        )
        return _refusal(message + ('\n' + hint if hint else ''))
    # old_string lies inside new_string and new_string already covers every match: the edit was
    # applied before (say, a line added after an existing one). Applying it again would duplicate
    # the added line.
    if strategy == 'exact' and old in new:
        covering = _exact(content, new)
        if covering and all(
            any(outer_start <= start and end <= outer_end for outer_start, outer_end in covering)
            for start, end in spans
        ):
            return _unchanged(content)
    if len(spans) > 1 and not replace_all:
        places = '\n'.join(
            f'  L{_line_number_at(content, start)}: '
            + content[start:end].split('\n')[0].strip()[:120]
            for start, end in spans[:5]
        )
        return _refusal(
            f'old_string khớp {len(spans)} chỗ nên không biết sửa chỗ nào. '
            'Thêm vài dòng xung quanh vào old_string cho nó chỉ khớp một chỗ, '
            f'hoặc truyền replace_all=true nếu muốn sửa tất cả.\n{places}'
        )
    pieces = []
    cursor = 0
    for start, end in spans:
        pieces.append(content[cursor:start])
        pieces.append(new if strategy == 'exact' else _reindent(new, old, content[start:end]))
        cursor = end
    pieces.append(content[cursor:])
    return {
        'ok': True,
        'content': ''.join(pieces),
        'so_cho': len(spans),
        'chien_luoc': strategy,
        'khong_doi': False,
    }


def diff_ngan(truoc: str, sau: str, ten: str, tran: int = 4000) -> str:
    lines = difflib.unified_diff(
        truoc.splitlines(True), sau.splitlines(True), fromfile='a/' + ten, tofile='b/' + ten, n=2
    )
    diff = ''.join(lines)
    if len(diff) <= tran:
        return diff
    return diff[:tran] + f'\n… [diff dài {len(diff):,} ký tự, đã cắt]'


# ----- syntax check after an edit -----


def _parser_for(suffix: str):
    """A function that raises on invalid text of this file type, or None when we cannot check it
    in process (unknown type, or the parser is not installed)."""
    if suffix == '.py':
        return ast.parse
    if suffix == '.json':
        return json.loads
    if suffix == '.toml':
        try:
            import tomllib
        except ImportError:  # Python older than 3.11
            return None
        return tomllib.loads
    if suffix in ('.yaml', '.yml'):
        # Through fastyaml like the rest of the server (the C loader when present). A file with
        # several documents (---) fails both before and after the edit, so kiem_loi_moi stays quiet.
        try:
            import fastyaml
        except ImportError:
            return None
        return fastyaml.safe_load
    return None


def _syntax_error(suffix: str, text: str, name: str) -> Optional[str]:
    """The syntax error of `text` for its file type, or None."""
    parse = _parser_for(suffix)
    if parse is None:
        return None
    try:
        if parse is ast.parse:
            ast.parse(text, filename=name)
        else:
            parse(text)
    except SyntaxError as exc:
        return f'dòng {exc.lineno}: {exc.msg}'
    except Exception as exc:
        return str(exc).split('\n')[0][:300]
    return None


def _node_error(text: str) -> Optional[str]:
    node = shutil.which('node')
    if not node:
        return None
    handle, scratch = tempfile.mkstemp(suffix='.js')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as sink:
            sink.write(text)
        checked = subprocess.run(
            [node, '--check', scratch],
            capture_output=True,
            text=True,
            timeout=15,
            encoding='utf-8',
            errors='replace',
            creationflags=winproc.no_window(),
        )
        if checked.returncode == 0:
            return None
        # Lines naming the scratch file only say where it lives; the message is elsewhere.
        useful = [
            line
            for line in (checked.stderr or '').splitlines()
            if line.strip() and scratch not in line
        ]
        return (useful[0] if useful else 'node --check báo lỗi')[:300]
    except Exception:
        return None
    finally:
        try:
            os.unlink(scratch)
        except OSError:
            pass


def kiem_loi_moi(p: Path, truoc: str, sau: str) -> str:
    """A warning when this edit INTRODUCED a syntax error, '' otherwise.

    An error that was already there is not reported: pointing at someone else's old mistake sends
    the model off fixing what nobody asked for and away from its actual task."""
    suffix = p.suffix.lower()
    if suffix in ('.js', '.mjs', '.cjs'):

        def check(text):
            return _node_error(text)
    else:

        def check(text):
            return _syntax_error(suffix, text, p.name)

    after = check(sau)
    if not after:
        return ''
    if truoc and check(truoc):
        return ''
    return (
        f'\nCẢNH BÁO: sau lần sửa này file có lỗi cú pháp ({after}). '
        'Trước khi sửa thì không có lỗi này, nên gần như chắc chắn do đoạn vừa thay. Sửa lại ngay.'
    )


# ----- searching code -----
# Folders never worth searching: installed dependencies, caches, git history. Going in floods the
# results with junk and takes tens of seconds on a Node repository.
BO_QUA_THU_MUC = {
    '.git',
    'node_modules',
    '__pycache__',
    '.venv',
    'venv',
    '.mypy_cache',
    '.pytest_cache',
    '.ruff_cache',
    '.tox',
    '.idea',
    '.next',
    '.nuxt',
    '.cache',
    '.gradle',
    'target',
    '.worktrees',
}
_SEARCH_MAX_BYTES = 2_000_000
TIM_MAC_DINH = 50
TIM_TOI_DA = 500
_GLOB_CHARS = '*?['


def _looks_binary(path: Path) -> bool:
    try:
        with open(path, 'rb') as handle:
            head = handle.read(8192)
    except OSError:
        return True
    return b'\0' in head


def _walk_files(root: Path):
    for folder, subfolders, names in os.walk(root):
        subfolders[:] = sorted(name for name in subfolders if name not in BO_QUA_THU_MUC)
        for name in sorted(names):
            yield Path(folder) / name


def _glob_matches(rel: str, glob: str) -> bool:
    if not glob:
        return True
    base = rel.rsplit('/', 1)[-1]
    return fnmatch.fnmatch(base, glob) or fnmatch.fnmatch(rel, glob)


def _compile_search(pattern: str):
    """The pattern as a regex; text that is not a valid regex is searched literally."""
    try:
        return re.compile(pattern)
    except re.error:
        return re.compile(re.escape(pattern))


def _name_matches(rel: str, pattern: str, regex) -> bool:
    """File-name search: a glob when the pattern has glob characters, a regex otherwise."""
    if any(char in pattern for char in _GLOB_CHARS):
        return _glob_matches(rel, pattern)
    return bool(regex.search(rel))


def _rg_command(rg: str, pattern: str, target: str, glob: str, context: int) -> List[str]:
    # rg skips node_modules by itself only inside a git repository with a .gitignore. Excluding the
    # same folders as the Python walk, explicitly, makes both paths give the same result.
    excluded = []
    for folder in sorted(BO_QUA_THU_MUC):
        excluded += ['--glob', '!' + folder]
    if target == 'files':
        return [rg, '--files', '--hidden', *excluded]
    command = [rg, '--line-number', '--no-heading', '--color', 'never', '--hidden']
    command += ['--max-filesize', '2M', *excluded]
    if context:
        command += ['-C', str(context)]
    if glob:
        command += ['--glob', glob]
    return command + ['-e', pattern]


def _tim_rg(
    rg: str, goc: Path, pattern: str, target: str, glob: str, context: int, hien_thi: Path
) -> Optional[List[str]]:
    """Search with ripgrep, run FROM `hien_thi` so rg prints relative paths itself. None when rg
    fails, so the caller falls back to the Python search."""
    try:
        where = os.path.relpath(goc, hien_thi)
    except ValueError:  # another drive on Windows
        where = str(goc)
    # ALWAYS pass a path, even ".": without one, and with stdin not a terminal, rg reads STDIN
    # instead of the folder and reports "nothing found" very convincingly.
    command = _rg_command(rg, pattern, target, glob, context) + ['--', where or '.']
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
            encoding='utf-8',
            errors='replace',
            cwd=str(hien_thi),
            stdin=subprocess.DEVNULL,
            creationflags=winproc.no_window(),
        )
    except Exception:
        return None
    if done.returncode not in (0, 1):
        # A regex rg does not understand: try once more as plain text.
        bad_regex = 'regex' in (done.stderr or '').lower()
        if target != 'files' and bad_regex and pattern != re.escape(pattern):
            return _tim_rg(rg, goc, re.escape(pattern), target, glob, context, hien_thi)
        return None
    results = []
    for line in (done.stdout or '').splitlines():
        if not line:
            continue
        if line.startswith('./'):
            line = line[2:]
        if os.sep == '\\':
            # Only the path part gets forward slashes; the matched text keeps its backslashes.
            if target == 'files':
                line = line.replace('\\', '/')
            else:
                path_part, colon, rest = line.partition(':')
                line = path_part.replace('\\', '/') + colon + rest
        results.append(line)
    if target == 'files':
        regex = None if any(char in pattern for char in _GLOB_CHARS) else _compile_search(pattern)
        results = [rel for rel in results if _name_matches(rel, pattern, regex)]
        if glob:
            results = [rel for rel in results if _glob_matches(rel, glob)]
    return results


def _bounded_int(value, fallback: int, low: int, high: Optional[int] = None) -> int:
    try:
        number = int(value or fallback)
    except (TypeError, ValueError):
        return fallback
    if high is not None:
        number = min(number, high)
    return max(low, number)


def _grep_file(path: Path, rel: str, regex, context: int) -> List[str]:
    """Matching lines of one file as `rel:N:line` (with context: grep's `-` / `:` markers and a
    `--` separator after each group). [] for big, binary or unreadable files."""
    try:
        if path.stat().st_size > _SEARCH_MAX_BYTES or _looks_binary(path):
            return []
        rows = path.read_text(encoding='utf-8', errors='replace').split('\n')
    except OSError:
        return []
    hits: List[str] = []
    for index, row in enumerate(rows):
        if not regex.search(row):
            continue
        if not context:
            hits.append(f'{rel}:{index + 1}:{row[:300]}')
            continue
        for near in range(max(0, index - context), min(len(rows), index + context + 1)):
            mark = ':' if near == index else '-'
            hits.append(f'{rel}{mark}{near + 1}{mark}{rows[near][:300]}')
        hits.append('--')
    return hits


def tim(
    goc: Path,
    pattern: str,
    target: str = 'content',
    file_glob: str = '',
    limit: int = TIM_MAC_DINH,
    offset: int = 0,
    context: int = 0,
    hien_thi: Optional[Path] = None,
    dung_rg: bool = True,
) -> str:
    """Search file contents (`content`) or file names (`files`); returns text for the model.

    `hien_thi`: the folder paths are printed relative to (paths the model can reuse with the other
    tools)."""
    pattern = str(pattern or '')
    if not pattern:
        return 'ERROR: thiếu pattern.'
    by_name = str(target or '').lower() in ('files', 'file', 'ten', 'name')
    target = 'files' if by_name else 'content'
    limit = _bounded_int(limit, TIM_MAC_DINH, 1, TIM_TOI_DA)
    offset = _bounded_int(offset, 0, 0)
    context = _bounded_int(context, 0, 0, 10)
    root = Path(goc)
    shown_from = Path(hien_thi or root)
    if root.is_file():
        single = [root]
    elif root.is_dir():
        single = None
    else:
        return f"ERROR: không có thư mục hay file '{root.name}'."

    found: Optional[List[str]] = None
    rg = shutil.which('rg') if dung_rg else None
    if rg and single is None:
        found = _tim_rg(rg, root, pattern, target, file_glob, context, shown_from)

    if found is None:
        found = []
        regex = _compile_search(pattern)
        # Enough rows for this page and one more (with context each hit takes several rows).
        enough = (offset + limit + 1) * (2 * context + 2 if context else 1)
        for path in single if single is not None else _walk_files(root):
            try:
                rel = os.path.relpath(path, shown_from).replace('\\', '/')
            except ValueError:
                rel = str(path)
            if not _glob_matches(rel, file_glob):
                continue
            if target == 'files':
                if _name_matches(rel, pattern, regex):
                    found.append(rel)
            else:
                found.extend(_grep_file(path, rel, regex, context))
            if len(found) >= enough:
                break

    total = len(found)
    page = found[offset : offset + limit]
    if not page:
        if offset == 0:
            return '(không tìm thấy gì)'
        return f'(hết kết quả, chỉ có {total} dòng)'
    text = '\n'.join(row[:400] for row in page)
    if total > offset + limit:
        text += f'\n… [còn kết quả. Xem tiếp: offset={offset + limit}]'
    return text


# ----- one complete edit: read, compute, write, report -----


def _write_atomically(path: Path, text: str) -> None:
    """Write through a temp file next to `path`, keep its permissions, then swap it in."""
    scratch = path.with_name(f'.{path.name}.naota-{os.getpid()}-{int(time.time() * 1000)}.tmp')
    try:
        with open(scratch, 'w', encoding='utf-8', newline='') as sink:
            sink.write(text)
        try:
            os.chmod(scratch, path.stat().st_mode)
        except OSError:
            pass
        os.replace(scratch, path)
    except OSError:
        try:
            scratch.unlink()
        except Exception:
            pass
        raise


def sua_file(
    p: Path, old: str, new: str, replace_all: bool = False, sid: str = '', ten_hien_thi: str = ''
) -> str:
    """Apply one edit to `p` (an approved path). Returns text for the model and never raises."""
    path = Path(p)
    label = ten_hien_thi or path.name
    if not path.is_file():
        return (
            f"ERROR: không có file '{label}'. "
            'Tạo file mới thì dùng naota_write_file, naota_edit_file chỉ sửa file đã có.'
        )
    try:
        if path.stat().st_size > 5_000_000:
            return f"ERROR: '{label}' lớn hơn 5 MB, không sửa bằng tool này."
        original = path.read_bytes().decode('utf-8')
    except UnicodeDecodeError:
        return f"ERROR: '{label}' không phải file chữ UTF-8 nên không sửa được bằng tool này."
    except OSError as exc:
        return f"ERROR: không đọc được '{label}': {exc}"
    # Keep the file's line endings: the model always sends "\n", Windows files use "\r\n".
    windows_endings = '\r\n' in original
    working = original.replace('\r\n', '\n') if windows_endings else original
    old_text = str(old or '').replace('\r\n', '\n')
    new_text = str(new or '').replace('\r\n', '\n')
    outcome = thay_the(working, old_text, new_text, bool(replace_all))
    if not outcome['ok']:
        streak = _count_failure(sid, path, True)
        tip = ''
        if streak >= 3:
            tip = (
                '\nĐã hỏng 3 lần liên tiếp trên file này: đọc lại file (naota_read_file) '
                'rồi chép old_string NGUYÊN VĂN từ output đó.'
            )
        return f"ERROR: {outcome['loi']}{tip}"
    _count_failure(sid, path, False)
    if outcome.get('khong_doi'):
        return f"'{label}' đã có sẵn nội dung này (lần sửa đã áp từ trước), không ghi gì thêm."
    updated = outcome['content']
    try:
        _write_atomically(path, updated.replace('\n', '\r\n') if windows_endings else updated)
    except OSError as exc:
        return f"ERROR: không ghi được '{label}': {exc}"
    ghi_nhan_ghi(sid, path)
    strategy = outcome['chien_luoc']
    report = [f"Đã sửa '{label}': {outcome['so_cho']} chỗ."]
    if strategy != 'exact':
        if strategy in TUONG_TU:
            caution = (
                ': XEM KỸ diff dưới đây, chỗ được sửa là chỗ GIỐNG NHẤT '
                'chứ không phải chắc chắn đúng chỗ.'
            )
        else:
            caution = '.'
        report.append(f"(Khớp kiểu '{strategy}', không phải khớp nguyên văn{caution})")
    report.append(diff_ngan(working, updated, label))
    report.append(kiem_loi_moi(path, working, updated))
    return '\n'.join(part for part in report if part)
