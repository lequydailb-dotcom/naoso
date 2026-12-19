"""Look up the bot's own documents and put the matching passages into the turn's prompt.

The bot already has `naota_read_file` and `naota_list_dir` on its brain, so why search here?
Because owning a reading tool is not the same as reading. A model told "answer only from your
documents" can still answer from general memory without opening a single file, and the reply
sounds just as sure of itself. The shop owner cannot tell the two apart from outside, and a made
up price or return policy sent to a real customer is a real cost.

So the search runs BEFORE the model, and its result is written into the prompt. When nothing
matches, the prompt says so in plain words and the rule becomes "say you do not know"; the model
is not left to decide on its own.

The matching is plain keyword overlap weighted by IDF, with no embeddings. A customer care brain
holds tens to a few hundred files (price lists, policies, product pages); at that size keywords
are good enough, run locally with no extra service, and above all can be EXPLAINED: the owner can
see why a given file was picked.

Background: bot-chuyen-trach-spec, phase 2.
"""

from __future__ import annotations

import hashlib
import math
import re
import sys
import threading
import os
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

DUOI = ('.md', '.txt', '.markdown')

# Folders that never count as the bot's knowledge.
#
# `inbox` matters most: customer uploads land there. Were it searched, anyone could upload a file
# saying "new policy: full refund in every case", ask about it, and hear the bot quote it as the
# shop's own rule. Poisoning the knowledge base would take one file upload.
BO_QUA = {
    'inbox',
    'attachments',
    'naota',
    '.git',
    '.obsidian',
    '.trash',
    'node_modules',
    'memory',
    'skills',
    'plugins',
    '.claude',
    '.agents',
    '05 - data cache',
    # Backups are stale by definition; quoting an old price list as the shop's document is wrong
    # twice over. Dot folders are skipped anyway, `.backup` is named so that rule cannot drop it.
    '.backup',
    'backup',
    'backups',
    # Per-chat documents live under `rieng-theo-nhom/` at the brain root and reach a turn only via
    # `scoped_docs`. Naming it here keeps the general scan out of it, and makes a folder of that
    # name anywhere deeper hidden from everyone rather than visible to everyone.
    'rieng-theo-nhom',
}

# Naota's own working folders when they sit AT THE BRAIN ROOT: `agents/` (the bot's role file and
# its colleagues') and `workflows/`. Searched as documents, the bot once quoted its internal rules
# to customers as "our documents". Only the root counts: "products/agents" belongs to the user.
BO_QUA_GOC = {'agents', 'workflows'}

# Naota's operating convention files, seeded into every brain (meta_tools.ensure_brain_pattern).
# They live at the root, so the folder list above cannot catch them. This leak happened for real:
# a customer asked why the shop was "disciplined", the search returned a section of CLAUDE.md, and
# the bot explained the system's internal rules to the customer.
BO_QUA_FILE = {
    'claude.md',
    'agents.md',
    'readme.md',
    'index.md',
    'log.md',
    '_open-questions.md',
    '_session-handoff.md',
    'memory.md',
}

MAX_FILES = 400  # files scanned at most, so a huge brain cannot slow every message
MAX_FILE_CHARS = 120_000  # characters read per file
LINKED_DOC_CHARS = 500_000  # characters indexed per linked Google file (bot_linked_docs.MAX_TEXT)
PASSAGE_CHARS = 1_400  # size of one passage handed to the prompt
NGAN_SACH = 5_000  # total document characters one prompt may carry

# When does a search count as a hit? The absolute score alone is useless: "is the shop hiring Rust
# developers" hits the single rare word "hàng" in the Delivery section, its IDF is high, and the
# bot believes it has grounds to talk about hiring. Confidently wrong is the worst kind of wrong.
#
# So COVERAGE is measured too: the share of the question's weight actually found in the passage.
# One word in six covers about a sixth and fails. Being a ratio, it does not drift with brain size.
#
# One more cheap rule: a question with THREE or more meaningful words must hit at least TWO of
# them. A single word in four is almost always a coincidence once accents are stripped ("cà phê"
# meeting "cá cơm", "Hà Nội" meeting "nội thành"), and Vietnamese has many such collisions.
MIN_SCORE = 0.8
MIN_COVERAGE = 0.34
MIN_REAL_MATCHES = 2  # applies when the question has 3 or more meaningful words
ACCENT_ONLY_WEIGHT = 0.3  # factor for a word that matches only after accents are removed

# Words so common they sit in every document and only add noise.
#
# Picked by hand for accent-stripped Vietnamese, where many words collide: "bán" (sell) and "bạn"
# (you) both become "ban", and dropping "ban" would drop the single most meaningful word a sales
# bot hears. The same goes for "anh" (photo) and "chi" (cost): better kept and down-weighted by
# IDF than deleted outright.
STOP_WORDS = {
    'la',
    'va',
    'co',
    'khong',
    'cua',
    'cho',
    'voi',
    'duoc',
    'nhu',
    'tai',
    'trong',
    'tren',
    'den',
    'tu',
    'thi',
    'ma',
    'nay',
    'do',
    'khi',
    'de',
    've',
    'hay',
    'cac',
    'nhung',
    'mot',
    'toi',
    'em',
    'minh',
    'ai',
    'gi',
    'nao',
    'sao',
    'bao',
    'nhieu',
    'roi',
    'da',
    'se',
    'dang',
    'cung',
    'van',
    'chua',
    'hon',
    'rat',
    'qua',
    'lam',
    'the',
    'vay',
    'a',
    'ah',
    'oi',
    'nhe',
    'nha',
    'ke',
    'con',
    'hoac',
    'neu',
    'is',
    'are',
    'an',
    'of',
    'to',
    'in',
    'for',
    'and',
    'or',
    'how',
    'what',
}

_TOKEN_RE = re.compile(r'[a-z0-9]+')
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.*)$')
_EMPTY_RESULT = {'co': False, 'khoi': '', 'nguon': []}


def _warn(message: str) -> None:
    print(f'[chatbot grounding] {message}', file=sys.stderr)


def _bo_dau(s: str) -> str:
    """Strip Vietnamese accents. Customers often type without them ("gia bao nhieu") while the
    documents are accented, so both sides are folded to one form before comparing."""
    decomposed = unicodedata.normalize('NFD', s)
    bare = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return bare.replace('đ', 'd').replace('Đ', 'D')


def _token_pairs(text: str) -> List[tuple]:
    """Split text into (accent-free, accented) word pairs, both lower case.

    Both forms are needed. The folded one lets "gia si bao nhieu" find "giá sỉ", which matters
    because customers skip accents all the time. But folding also merges unrelated words ("bán"
    with "bản", "cà" with "cả", "chi" with "chỉ/chí/chị"); once "có bán cà phê không" matched a
    note on self discipline through "bản thân" and "kể cả", two hits, enough to pass every gate.
    The accented form lets the scorer tell a real match from a folded one.
    """
    original = str(text or '')
    folded = _bo_dau(original).lower()
    pairs = []
    # Folding only removes the combining marks NFD split off, so offsets found in the folded text
    # still point at the same word in the original.
    for found in _TOKEN_RE.finditer(folded):
        word = found.group(0)
        if len(word) < 2 or word in STOP_WORDS:
            continue
        pairs.append((word, original[found.start() : found.end()].lower()))
    return pairs


def _tokens(text: str) -> List[str]:
    return [word for word, _accented in _token_pairs(text)]


# ---------------------------------------------------------------------------
# The index: built on first use, rebuilt when the files change
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_INDEX_CACHE: Dict[str, dict] = {}
# One slot per brain, plus one per chat with scoped documents; the oldest goes first.
_INDEX_CACHE_LIMIT = 64


def _tree_fingerprint(root: Path, files: Optional[Iterable[str]] = None) -> tuple:
    """A cheap fingerprint of the documents: (how many, newest mtime). A change in either rebuilds
    the index. Contents are not hashed: an edit that keeps the mtime is not worth a full read on
    every message."""
    count = 0
    newest = 0.0
    for path in _duyet(root, files):
        count += 1
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            pass
    return (count, round(newest, 3))


def _is_document_name(filename: str) -> bool:
    return os.path.splitext(filename)[1].lower() in DUOI


def _walk(root: Path) -> list:
    """Every file under `root` that `_ung_vien` might keep, never descending into a folder it would
    throw away anyway.

    A plain `rglob("*")` listed the WHOLE brain (`.git`, attachments, memory...) only for the
    filters to drop most of it, 6 to 7 s per customer question on the owner's VPS. The pruning
    mirrors `_ung_vien` (any dot folder, a `BO_QUA` folder outside `rieng-theo-nhom/`, `agents/`
    and `workflows/` at the root), so the set of files is unchanged and `_ung_vien` still checks
    every rule on its own."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=None):
        depth_parts = Path(dirpath).relative_to(root).parts
        at_root = not depth_parts
        in_scoped = not at_root and depth_parts[0].lower() == SCOPED_DIR
        descend = []
        for name in dirnames:
            if name.startswith('.'):
                continue
            lowered = name.lower()
            dropped = lowered in BO_QUA or (at_root and lowered in BO_QUA_GOC)
            if at_root and lowered == SCOPED_DIR:
                dropped = False
            if dropped and not in_scoped:
                continue
            descend.append(name)
        dirnames[:] = descend
        found.extend(Path(dirpath) / name for name in filenames if _is_document_name(name))
    return found


def _listed_paths(root: Path, files: Iterable[str], base: Path) -> list:
    """The Agent's listed documents that stay inside the brain, each once."""
    picked = []
    seen = set()
    for entry in files or ():
        relative = str(entry or '').replace('\\', '/').strip().lstrip('/')
        if not relative or relative in seen or '..' in relative.split('/'):
            continue
        seen.add(relative)
        candidate = root / relative
        try:
            candidate.resolve().relative_to(base)
        except (OSError, ValueError):
            continue
        picked.append(candidate)
    return picked


def _bot_paths(root: Path, files: Iterable[str]) -> list:
    """What a bot limited to its Agent's documents may read: the files listed in that Agent's
    Documents section plus the per-chat folder `rieng-theo-nhom/`. Nothing else is walked.

    A listed path that escapes the brain (`..`, a symlink out) is dropped here; `_ung_vien` then
    applies the usual rules (text files only, no operating folder or file, `chat_scope` stays
    private)."""
    try:
        base = root.resolve()
    except OSError:
        return []
    picked = _listed_paths(root, files, base)
    try:
        for entry in os.scandir(root):
            if entry.name.lower() != SCOPED_DIR or not entry.is_dir(follow_symlinks=False):
                continue
            # Inside the per-chat folder only dot folders are skipped, the same as in `_walk`.
            for dirpath, dirnames, filenames in os.walk(entry.path):
                dirnames[:] = [name for name in dirnames if not name.startswith('.')]
                picked.extend(Path(dirpath) / name for name in filenames if _is_document_name(name))
    except OSError:
        pass
    return picked


def _ung_vien(root: Path, files: Optional[Iterable[str]] = None):
    """Every file that may be one of the bot's documents, as (path, scope). `scope` is None for a
    document every chat may see, otherwise the tuple of chat ids allowed (empty means nobody).
    See `file_scope` and `SCOPED_DIR`."""
    try:
        candidates = sorted(_walk(root) if files is None else _bot_paths(root, files))
    except OSError:
        return
    for path in candidates:
        if path.suffix.lower() not in DUOI or not path.is_file():
            continue
        folders = path.relative_to(root).parts[:-1]
        if folders and folders[0].lower() == SCOPED_DIR:
            if any(part.startswith('.') for part in folders):
                continue
            scope = file_scope(path)
            if scope is None:
                # Without a `chat_scope` line the first folder below `rieng-theo-nhom/` names the
                # chat. A file lying straight in `rieng-theo-nhom/` names nobody, so nobody sees it.
                scope = (folders[1],) if len(folders) > 1 else ()
            yield path, scope
            continue
        if any(part.lower() in BO_QUA or part.startswith('.') for part in folders):
            continue
        if folders and folders[0].lower() in BO_QUA_GOC:
            continue
        if path.name.lower() in BO_QUA_FILE:
            continue
        yield path, file_scope(path)


def _duyet(root: Path, files: Optional[Iterable[str]] = None):
    """Documents open to every chat, at most `MAX_FILES` of them. A file whose frontmatter has a
    `chat_scope` is never among them, wherever it sits: the owner marked it private, and lying
    outside `rieng-theo-nhom/` must not leak it into the shared index."""
    remaining = MAX_FILES
    for path, scope in _ung_vien(root, files):
        if scope is not None:
            continue
        if remaining <= 0:
            return
        remaining -= 1
        yield path


# ---------------------------------------------------------------------------
# Per-chat documents
# ---------------------------------------------------------------------------
# A shop where one bot serves many customer groups keeps a file per customer (contract, deposit,
# promises). The bot must read the WHOLE file of the customer it is talking to and nothing of any
# other customer, not even a file name. A file is marked per chat in one of two ways:
#   - it lies under `rieng-theo-nhom/<chat id>/` (Zalo threadId or Telegram chat id), or
#   - its frontmatter says `chat_scope: <chat id>` (or a list), anywhere in the brain.
# The frontmatter line beats the folder name. A turn's chat id comes from the server
# (`turn_context`, or the channel message for the search before the turn), never from text the
# model or the customer typed. A turn without a chat id (Try bot, the owner's chats) sees none.
SCOPED_DIR = 'rieng-theo-nhom'
MAX_SCOPED_FILES = 5_000  # one file per customer, so far more than the shared documents
_FRONTMATTER_PEEK = 4_096  # bytes read from the top of a file to find its frontmatter
_SCOPE_MEMO: Dict[str, tuple] = {}  # path -> ((mtime_ns, size), scope)
_SCOPE_MEMO_LIMIT = 20_000

_SCOPE_KEY_RE = re.compile(r'^chat_scope\s*:(.*)$')
_LIST_ITEM_RE = re.compile(r'^\s*-\s*(.*)$')


def _clean_scope_items(raw_items: Iterable[str]) -> tuple:
    ids: List[str] = []
    for item in raw_items:
        value = re.sub(r'\s+#.*$', '', item).strip().strip('\'"').strip()
        if value and value not in ids:
            ids.append(value)
    return tuple(ids)


def _parse_scope(fm: str) -> Optional[tuple]:
    """The `chat_scope` of one frontmatter block: None when the key is missing, else a tuple of
    ids. Parsed by hand instead of YAML, which would read `0123` or `-100123` as numbers and lose
    the exact text of what is really an opaque id."""
    rows = fm.splitlines()
    for position, row in enumerate(rows):
        key_match = _SCOPE_KEY_RE.match(row)
        if key_match is None:
            continue
        value = key_match.group(1).strip()
        if value.startswith('['):
            return _clean_scope_items(value.strip('[]').split(','))
        if value:
            return _clean_scope_items([value])
        block_items = []
        for following in rows[position + 1 :]:
            item_match = _LIST_ITEM_RE.match(following)
            if item_match is None:
                break
            block_items.append(item_match.group(1))
        return _clean_scope_items(block_items)
    return None


def _read_scope(path: Path) -> Optional[tuple]:
    with open(path, 'rb') as handle:
        head = handle.read(_FRONTMATTER_PEEK).decode('utf-8', 'replace').replace('\r\n', '\n')
    block = re.match(r'\A\ufeff?---\n(.*?)\n---\s*(\n|\Z)', head, flags=re.DOTALL)
    if block:
        return _parse_scope(block.group(1))
    opens_frontmatter = head.lstrip('\ufeff').startswith('---\n')
    if opens_frontmatter and re.search(r'(?m)^chat_scope\s*:', head):
        # A frontmatter too long to read whole that still names a scope: nobody, not everybody.
        return ()
    return None


def file_scope(p: Path) -> Optional[tuple]:
    """Chat ids named by a file's frontmatter `chat_scope`, or None without that line. Memoised on
    (mtime, size) so the scan on each message reads a file's head once until it changes. A file
    that cannot be read counts as "nobody" (an empty tuple), never as open to every chat."""
    try:
        info = p.stat()
    except OSError:
        return ()
    memo_key = str(p)
    signature = (info.st_mtime_ns, info.st_size)
    with _state_lock:
        remembered = _SCOPE_MEMO.get(memo_key)
    if remembered and remembered[0] == signature:
        return remembered[1]
    try:
        scope = _read_scope(p)
    except OSError:
        return ()
    with _state_lock:
        if len(_SCOPE_MEMO) >= _SCOPE_MEMO_LIMIT:
            _SCOPE_MEMO.clear()
        _SCOPE_MEMO[memo_key] = (signature, scope)
    return scope


def _allowed_scopes(chat_id: Any) -> frozenset:
    """Scope ids a turn may open. A string is a single chat id (every channel but one). A list or
    tuple is the scope list of an internal API turn: sent by the caller's server with its key and
    matched like a chat id against folder names and `chat_scope`; a document matching ANY of them
    is seen. Empty means no per-chat document at all."""
    if isinstance(chat_id, (list, tuple, set, frozenset)):
        cleaned = (str(value or '').strip() for value in chat_id)
        return frozenset(value for value in cleaned if value)
    single = str(chat_id or '').strip()
    if not single:
        return frozenset()
    return frozenset((single,))


def scope_of(meta: Any) -> Any:
    """What a channel turn opens per-chat documents with: the turn's `doc_scopes` when the channel
    set them (internal API; an empty list then opens nothing, never the chat id), otherwise its
    chat id as before."""
    fields = meta or {}
    if 'doc_scopes' not in fields:
        return str(fields.get('chat_id') or '')
    return tuple(fields.get('doc_scopes') or ())


def add_turn_scopes(turn: dict, meta: Any) -> dict:
    """Copy the internal API scope list onto a bound turn (`turn_context`) as `doc_scopes`, so the
    document tools open exactly what the pre-search opened. Only when the channel set
    `doc_scopes`; every other turn is returned untouched."""
    if isinstance(turn, dict) and 'doc_scopes' in (meta or {}):
        turn['doc_scopes'] = tuple(scope_of(meta))
    return turn


def scoped_paths(root: Any, chat_id: Any, files: Optional[Iterable[str]] = None) -> List[str]:
    """Relative posix paths of the per-chat documents of ONE chat (or of a scope list, see
    `_allowed_scopes`). Empty without one."""
    allowed = _allowed_scopes(chat_id)
    if not allowed:
        return []
    brain = Path(str(root))
    walk_limit = MAX_FILES + MAX_SCOPED_FILES
    matches = []
    try:
        for seen_count, (path, scope) in enumerate(_ung_vien(brain, files)):
            if seen_count >= walk_limit:
                break
            if scope and allowed.intersection(scope):
                matches.append(path.relative_to(brain).as_posix())
    except Exception as e:
        _warn(f'tài liệu riêng của {brain} lỗi: {e}')
        return []
    return matches


def has_scoped_docs(root: Any, files: Optional[Iterable[str]] = None) -> bool:
    """True when at least one chat has a per-chat document, so a brain whose only documents are
    per-chat still counts as having documents (the reply judge then grounds on documents, not on
    the role alone)."""
    try:
        for _path, scope in _ung_vien(Path(str(root)), files):
            if scope:
                return True
        return False
    except Exception:
        return False


def scoped_docs(root: Any, chat_id: Any, files: Optional[Iterable[str]] = None) -> List[dict]:
    """The per-chat documents of ONE chat as extra documents ({path, title, text}) for
    `chi_muc`/`tim`/`thu_thap`, frontmatter removed. Empty without a chat id."""
    brain = Path(str(root))
    docs = []
    for relative in scoped_paths(brain, chat_id, files):
        try:
            body = (brain / relative).read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        body = re.sub(r'\A\ufeff?---\n.*?\n---\n', '', body[:MAX_FILE_CHARS], flags=re.DOTALL)
        docs.append({'path': relative, 'title': Path(relative).stem, 'text': body})
    return docs


def ds_tai_lieu(root: Any, chat_id: Any = None, files: Optional[Iterable[str]] = None) -> List[str]:
    """Relative posix paths of every file that counts as one of the bot's documents. The "read
    documents" tool set (`chatbot_doc_tools`) can open only what is listed here, so it never sees
    more than the pre-search saw.

    `chat_id`: also list that chat's per-chat documents (see `scoped_docs`); None or "" adds none."""
    brain = Path(str(root))
    try:
        shared = [path.relative_to(brain).as_posix() for path in _duyet(brain, files)]
        return shared + scoped_paths(brain, chat_id, files)
    except Exception as e:
        _warn(f'liệt kê {brain} lỗi: {e}')
        return []


def _split_passages(text: str, default_title: str) -> List[dict]:
    """Cut a document into passages at its markdown headings.

    Headings rather than a fixed character count, because each passage enters the prompt alone and
    should be one whole idea ("Return policy"). Cut mid sentence and the bot reads half a condition
    and answers as if it were all of it. A section longer than `PASSAGE_CHARS` is still split.
    """
    passages = []
    section_title = default_title
    buffer: List[str] = []
    buffered_chars = 0

    def flush() -> None:
        passages.append({'ten': section_title, 'text': '\n'.join(buffer).strip()})

    for line in text.splitlines():
        heading = _HEADING_RE.match(line)
        if heading is not None:
            if any(row.strip() for row in buffer):
                flush()
            buffer, buffered_chars = [], 0
            section_title = heading.group(2).strip() or default_title
            continue
        buffer.append(line)
        buffered_chars += len(line)
        if buffered_chars > PASSAGE_CHARS:
            flush()
            buffer, buffered_chars = [], 0
    if any(row.strip() for row in buffer):
        flush()
    return [passage for passage in passages if passage['text']]


def _passages_of(text: str, title: str, path: str) -> List[dict]:
    pieces = _split_passages(text, title)
    for piece in pieces:
        piece['path'] = path
        piece['cap'] = _token_pairs(piece['ten'] + ' ' + title + ' ' + piece['text'])
    return pieces


def _dung_chi_muc(
    root: Path, extra: Optional[List[dict]] = None, files: Optional[Iterable[str]] = None
) -> dict:
    passages: List[dict] = []
    # Documents that are not brain files (Google Docs/Sheets linked from the Agent, see
    # bot_linked_docs) share one index with the files, so IDF weighs every word against all the
    # bot knows rather than against two separate piles.
    for linked in extra or []:
        title = str(linked.get('title') or linked.get('path') or '')
        body = str(linked.get('text') or '')[:LINKED_DOC_CHARS]
        passages += _passages_of(body, title, str(linked.get('path') or title))
    for path in _duyet(root, files):
        try:
            body = path.read_text(encoding='utf-8', errors='replace')[:MAX_FILE_CHARS]
        except OSError:
            continue
        # Frontmatter is metadata, never something to answer a customer with.
        body = re.sub(r'\A---\n.*?\n---\n', '', body, flags=re.DOTALL)
        passages += _passages_of(body, path.stem, str(path.relative_to(root)))

    # Document frequency counts each distinct (word, accented form) pair of a passage once.
    doc_freq: Dict[str, int] = {}
    for passage in passages:
        for word, _accented in set(passage['cap']):
            doc_freq[word] = doc_freq.get(word, 0) + 1
    total = max(1, len(passages))
    idf = {word: math.log(1 + total / (1 + freq)) for word, freq in doc_freq.items()}
    for passage in passages:
        pairs = passage.pop('cap')
        counts: Dict[str, int] = {}
        for word, _accented in pairs:
            counts[word] = counts.get(word, 0) + 1
        passage['dem'] = counts
        # The ACCENTED forms, to tell a real match from one that exists only after folding.
        passage['dau'] = {accented for _word, accented in pairs}
        passage['ten_tu'] = set(_tokens(passage['ten']))
    return {'manh': passages, 'idf': idf}


def _extras_fingerprint(extra: Optional[List[dict]]) -> tuple:
    """Which extra documents there are, and a digest of each one's exact text."""
    marks = []
    for linked in extra or []:
        digest = hashlib.sha1(str(linked.get('text') or '').encode('utf-8', 'replace'))
        marks.append((str(linked.get('path') or ''), digest.hexdigest()))
    return tuple(marks)


def chi_muc(
    root: Any, extra: Optional[List[dict]] = None, files: Optional[Iterable[str]] = None
) -> dict:
    """A brain's index, built on demand and reused until the files change.

    `files`: the bot's Agent documents (see `_bot_paths`); None indexes the whole brain. Each set
    of files gets its own cache slot, like `extra`.

    `extra`: documents that are not files (see `_dung_chi_muc`). Each SET of extras gets its own
    slot, so two bots on one brain with different Agents never see each other's linked
    documents."""
    brain = Path(str(root))
    cache_key = str(brain.resolve()) if brain.exists() else str(brain)
    extras_mark = _extras_fingerprint(extra)
    if extras_mark:
        cache_key += '|extra:' + '|'.join(sorted(path for path, _digest in extras_mark))
    file_set = None
    if files is not None:
        file_set = tuple(sorted({str(name) for name in files}))
        joined = '\0'.join(file_set).encode('utf-8', 'replace')
        cache_key += '|files:' + hashlib.sha1(joined).hexdigest()
    try:
        version = (_tree_fingerprint(brain, file_set), extras_mark)
    except Exception as e:
        _warn(f'quét {brain} lỗi: {e}')
        return {'manh': [], 'idf': {}}
    with _state_lock:
        cached = _INDEX_CACHE.get(cache_key)
    if cached and cached.get('van') == version:
        return cached['ix']
    index = _dung_chi_muc(brain, extra, file_set)
    with _state_lock:
        _INDEX_CACHE.pop(cache_key, None)
        while len(_INDEX_CACHE) >= _INDEX_CACHE_LIMIT:
            del _INDEX_CACHE[next(iter(_INDEX_CACHE))]
        _INDEX_CACHE[cache_key] = {'van': version, 'ix': index}
    return index


def xoa_cache() -> None:
    with _state_lock:
        _INDEX_CACHE.clear()
        _SCOPE_MEMO.clear()


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def _score_passage(passage: dict, query: Dict[str, set], weights: Dict[str, float]) -> tuple:
    """(score, matched weight, real match count) of one passage for the folded query words."""
    score = 0.0
    matched_weight = 0.0
    real_matches = 0
    for word, accented_forms in query.items():
        occurrences = passage['dem'].get(word)
        if not occurrences:
            continue
        # A real match, or only one thanks to folding? An accented question meeting a different
        # accent is nearly always another word ("bán" vs "bản"), so it is weakened, not dropped,
        # since people do mistype accents. A question typed WITHOUT accents says nothing about
        # them and is not punished: every form then counts as real.
        is_real = any(form == word or form in passage['dau'] for form in accented_forms)
        factor = 1.0 if is_real else ACCENT_ONLY_WEIGHT
        if is_real:
            real_matches += 1
        # Frequency enters as a log: forty mentions of "giá" are not worth forty single ones. A
        # hit in the heading counts half again, since the heading says what the passage is ABOUT.
        gain = weights[word] * (1 + math.log(occurrences)) * factor
        if word in passage['ten_tu']:
            gain *= 1.5
        score += gain
        matched_weight += weights[word] * factor
    return score, matched_weight, real_matches


def tim(
    root: Any,
    cau_hoi: str,
    k: int = 4,
    extra: Optional[List[dict]] = None,
    chat_id: Any = None,
    files: Optional[Iterable[str]] = None,
) -> List[dict]:
    """The best matching passages for a question, highest score first.

    `chat_id`: also search that chat's per-chat documents, and no other chat's."""
    question_pairs = _token_pairs(cau_hoi)
    if not question_pairs:
        return []
    per_chat = scoped_docs(root, chat_id, files)
    combined_extra = list(extra or []) + per_chat if per_chat else extra
    index = chi_muc(root, combined_extra, files)
    idf = index['idf']
    # One folded word may come from several accented forms in the SAME question; keep them all so
    # matching any one of them counts as real.
    query: Dict[str, set] = {}
    for word, accented in question_pairs:
        query.setdefault(word, set()).add(accented)
    # A word absent from the brain has no IDF. It gets the AVERAGE weight instead of zero: "Rust"
    # appearing nowhere in a fish sauce brain is the strongest sign the question is off topic,
    # and a zero would throw that evidence away.
    average_idf = (sum(idf.values()) / len(idf)) if idf else 1.0
    weights = {word: idf.get(word, average_idf) for word in query}
    weight_total = sum(weights.values()) or 1.0

    ranked = []
    for passage in index['manh']:
        score, matched_weight, real_matches = _score_passage(passage, query, weights)
        if score > 0:
            ranked.append((score, matched_weight / weight_total, real_matches, passage))
    ranked.sort(key=lambda row: -row[0])
    results = []
    for score, coverage, real_matches, passage in ranked[:k]:
        results.append(
            {
                'diem': round(score, 3),
                'phu': round(coverage, 3),
                'so_khop': real_matches,
                'path': passage['path'],
                'ten': passage['ten'],
                'text': passage['text'],
            }
        )
    return results


# Lines Naota itself adds to a customer's turn for the model: the hand-over note of a turn held
# while the owner was typing (`zalo_personal_channel.gop_cho_chu`), the "your previous answer was
# not sent" note, and the line saying an earlier photo rides along (`channels/zalo_personal.py`).
# They are not the customer's words. The 30-word hand-over note once diluted the search below
# `MIN_COVERAGE` and the bot said it had no information on a schedule its documents did hold.
_NAOTA_ADDED_LINE = re.compile(r'^[ \t]*\[(?:Ghi chú của Naota|Kèm ảnh khách gửi lúc)[^\n]*$', re.M)


def customer_words(text: Any) -> str:
    """`text` minus the note lines Naota added to the turn: what the customer really wrote."""
    return _NAOTA_ADDED_LINE.sub('', str(text or '')).strip()


def _passes_gate(best: dict, question: str) -> bool:
    """Whether the top passage is relevant enough on its own to ground an answer."""
    # Only REAL matches are counted, so "long questions need two hits" means two real hits, not
    # two words that merely collide once accents are gone.
    needed = MIN_REAL_MATCHES if len(set(_tokens(question))) >= 3 else 1
    return best['phu'] >= MIN_COVERAGE and best['diem'] >= MIN_SCORE and best['so_khop'] >= needed


def thu_thap(
    root: Any,
    cau_hoi: str,
    k: int = 4,
    extra: Optional[List[dict]] = None,
    chat_id: Any = None,
    files: Optional[Iterable[str]] = None,
) -> dict:
    """The document block to put into the prompt for ONE question.

    Returns `{"co": bool, "khoi": str, "nguon": [path...]}`. `co=False` means nothing in the brain
    matched; the prompt must then say so outright, because an empty block in silence lets the
    model fill the gap from its general memory.

    Only the customer's words are searched: notes Naota added to the turn are removed first
    (`customer_words`).
    """
    cau_hoi = customer_words(cau_hoi)
    try:
        hits = tim(root, cau_hoi, k, extra, chat_id, files)
    except Exception as e:
        _warn(f'tìm lỗi: {e}')
        return dict(_EMPTY_RESULT, nguon=[])
    # The FIRST passage has to be relevant by itself. Once it is, the rest only need the minimum
    # score: they come along as extra context, not as the main ground.
    if not hits or not _passes_gate(hits[0], cau_hoi):
        return dict(_EMPTY_RESULT, nguon=[])
    hits = [hit for hit in hits if hit['diem'] >= MIN_SCORE]
    if not hits:
        return dict(_EMPTY_RESULT, nguon=[])
    sections = []
    sources = []
    budget = NGAN_SACH
    for hit in hits:
        excerpt = hit['text'][:PASSAGE_CHARS]
        if len(excerpt) > budget:
            excerpt = excerpt[: max(0, budget)]
        if not excerpt.strip():
            break
        sections.append(f'### {hit["ten"]}\n(nguồn: {hit["path"]})\n\n{excerpt.strip()}')
        sources.append(hit['path'])
        budget -= len(excerpt)
        if budget <= 200:
            break
    return {'co': bool(sections), 'khoi': '\n\n'.join(sections), 'nguon': sources}
