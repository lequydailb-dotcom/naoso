"""Shrink the dashboard's JS and CSS at serve time, with no build step: the files on disk stay readable.

Why bother
The dashboard is hand-written JS with dense comments (that is where this repo records why each choice
was made). Measured once: the 118 scripts a first page load fetches weigh 1.19 MB gzipped, and the
browser downloads and parses every comment. Dropping comments and indentation removes close to half of
that, exactly when the user waits most: the first visit and the first visit after each update.

Why not rjsmin
rjsmin 1.3.0 was tried on these very files and compared token by token with acorn: three files came
out wrong, because it removed spaces inside template literals (`" target="_blank"` turned into
`"target="_blank"`) and silently broke the HTML they build. This minifier is deliberately cautious:
- the inside of a string, template or regex literal is never touched;
- only comments and the whitespace between tokens are removed;
- a gap that contained line breaks keeps exactly that many line breaks, so automatic semicolon
  insertion behaves the same and every token stays on its source line. Error reports from browsers
  (loi-may-khach.js) and devtools therefore point at the right line; the extra byte per line costs
  almost nothing after gzip;
- a gap disappears entirely only when one neighbour is a character that can never fuse with the other.
`tests/js/test_tinh_gon.mjs` runs this on every dashboard script and compares acorn tokens with the
original.

Failure is safe: any error (odd file, a wrong regex guess, an exception) serves the original bytes.
NAOTA_MINIFY=0 switches the whole thing off.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import threading
import zlib
from pathlib import Path

# After one of these keywords a "/" opens a regular expression, never a division.
_KEYWORDS_BEFORE_REGEX = frozenset(
    (
        'return',
        'typeof',
        'instanceof',
        'in',
        'of',
        'new',
        'delete',
        'void',
        'throw',
        'case',
        'do',
        'else',
        'yield',
        'await',
    )
)
# A space can be dropped when either neighbour is one of these: they never merge with what sits next
# to them into a different token. Left out on purpose: + - . / (they form ++, --, decimals, comments),
# < > ! (HTML-style comments `<!--` and `-->`) and every quote character.
_NON_FUSING = frozenset('{}()[];,:=?&|*%^~')
_ASCII_WORD = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$\\')
_JS_SPACE = frozenset(' \t\r\n\f\v\u00a0\ufeff\u2028\u2029')
_JS_LINE_BREAK = frozenset('\n\r\u2028\u2029')
_CLOSERS = frozenset(')]}')
_VALUE_KINDS = frozenset(('number', 'string', 'template', 'regex'))


def _line_breaks(chunk: str) -> int:
    """How many line terminators `chunk` holds; a CRLF pair counts once."""
    lone_cr = chunk.replace('\r\n', '\n').count('\r')
    return chunk.count('\n') + chunk.count('\u2028') + chunk.count('\u2029') + lone_cr


def _word_char(ch: str) -> bool:
    return ord(ch) > 127 or ch in _ASCII_WORD


class _JsShrinker:
    """One pass over a script. Tokens go to `parts`; dropped whitespace waits in `gap`."""

    def __init__(self, source: str) -> None:
        self.src = source
        self.size = len(source)
        self.parts: list[str] = []
        # Either '', a single space, or one '\n' per line break swallowed since the last token.
        self.gap = ''
        # Kind and text of the last real token, used to tell a regex from a division.
        self.last_kind = ''
        self.last_text = ''
        # One counter per open `${`: how many plain braces are open inside it.
        self.template_braces: list[int] = []

    # output

    def _separator(self, first_char: str) -> str:
        """What the pending gap turns into in front of a token starting with `first_char`."""
        if not self.gap:
            return ''
        if not self.parts:
            # Whitespace or comments at the very top survive only as line breaks.
            return self.gap if self.gap[0] == '\n' else ''
        if self.gap[0] == '\n':
            return self.gap
        previous_char = self.parts[-1][-1]
        if '/' in (previous_char, first_char):
            return ' '
        if previous_char in _NON_FUSING or first_char in _NON_FUSING:
            return ''
        return ' '

    def emit(self, token: str, kind: str) -> None:
        joiner = self._separator(token[0])
        if joiner:
            self.parts.append(joiner)
        self.gap = ''
        self.parts.append(token)
        self.last_kind = kind
        self.last_text = token

    def swallow(self, chunk: str) -> None:
        """Fold a dropped chunk into the gap, keeping its line breaks."""
        breaks = _line_breaks(chunk)
        if breaks:
            carried = self.gap if self.gap.startswith('\n') else ''
            self.gap = carried + '\n' * breaks
        elif not self.gap:
            self.gap = ' '

    def regex_may_start(self) -> bool:
        kind = self.last_kind
        if not kind:
            return True
        if kind == 'word':
            return self.last_text in _KEYWORDS_BEFORE_REGEX
        if kind in _VALUE_KINDS:
            return False
        return self.last_text not in _CLOSERS

    # scanners: each takes the start index and returns the index just past what it consumed

    def _template_chunk(self, pos: int) -> int:
        """Scan template text from `pos` up to and including a closing backtick or a `${`."""
        src, size = self.src, self.size
        while pos < size:
            ch = src[pos]
            if ch == '\\':
                pos += 2
            elif ch == '`':
                return pos + 1
            elif ch == '$' and pos + 1 < size and src[pos + 1] == '{':
                return pos + 2
            else:
                pos += 1
        raise ValueError('template không đóng')

    def _emit_template(self, start: int, body_from: int) -> int:
        end = self._template_chunk(body_from)
        self.emit(self.src[start:end], 'template')
        if self.src[end - 2 : end] == '${':
            # A substitution opens: what follows behaves like code after `{`.
            self.template_braces.append(0)
            self.last_kind, self.last_text = 'punct', '{'
        return end

    def _quoted_end(self, start: int) -> int:
        src, size = self.src, self.size
        quote = src[start]
        pos = start + 1
        while pos < size and src[pos] != quote:
            if src[pos] == '\\':
                pos += 1
            elif src[pos] in '\n\r':
                raise ValueError('chuỗi không đóng')
            pos += 1
        if pos >= size:
            raise ValueError('chuỗi không đóng')
        return pos + 1

    def _regex_end(self, start: int) -> int:
        src, size = self.src, self.size
        pos = start + 1
        in_class = False
        while pos < size:
            ch = src[pos]
            if ch == '\\':
                pos += 2
                continue
            if ch in '\n\r':
                raise ValueError('regex không đóng')
            if ch == '/' and not in_class:
                break
            if ch == '[':
                in_class = True
            elif ch == ']':
                in_class = False
            pos += 1
        if pos >= size:
            raise ValueError('regex không đóng')
        pos += 1
        while pos < size and _word_char(src[pos]):
            pos += 1
        return pos

    def _word_end(self, start: int) -> int:
        """End of an identifier or a number that starts with a digit (with `.` and exponent signs)."""
        src, size = self.src, self.size
        numeric = src[start].isdigit()
        pos = start
        while pos < size:
            ch = src[pos]
            if _word_char(ch):
                pos += 1
            elif numeric and ch == '.':
                pos += 1
            elif (
                numeric
                and ch in '+-'
                and src[pos - 1] in 'eE'
                and not src[start:pos].lower().startswith('0x')
            ):
                pos += 1
            else:
                break
        return pos

    def _comment_end(self, start: int) -> int | None:
        """End of a comment starting at `start`, after feeding it to the gap; None when there is none."""
        src = self.src
        follower = src[start + 1] if start + 1 < self.size else ''
        if follower == '/':
            pos = start + 2
            while pos < self.size and src[pos] not in _JS_LINE_BREAK:
                pos += 1
            self.swallow(' ')
            return pos
        if follower == '*':
            close = src.find('*/', start + 2)
            if close < 0:
                raise ValueError('chú thích khối không đóng')
            self.swallow(src[start:close] + ' ')
            return close + 2
        return None

    def _step(self, pos: int) -> int:
        src = self.src
        ch = src[pos]
        if ch in _JS_SPACE:
            end = pos
            while end < self.size and src[end] in _JS_SPACE:
                end += 1
            self.swallow(src[pos:end])
            return end
        if ch == '/':
            after_comment = self._comment_end(pos)
            if after_comment is not None:
                return after_comment
        if ch in '\'"':
            end = self._quoted_end(pos)
            self.emit(src[pos:end], 'string')
            return end
        if ch == '`':
            return self._emit_template(pos, pos + 1)
        if ch == '}' and self.template_braces and self.template_braces[-1] == 0:
            self.template_braces.pop()
            return self._emit_template(pos, pos + 1)
        if ch == '/' and self.regex_may_start():
            end = self._regex_end(pos)
            self.emit(src[pos:end], 'regex')
            return end
        if _word_char(ch):
            end = self._word_end(pos)
            self.emit(src[pos:end], 'number' if ch.isdigit() else 'word')
            return end
        if ch == '.' and pos + 1 < self.size and src[pos + 1].isdigit():
            end = pos + 1
            while end < self.size and (src[end] == '.' or _word_char(src[end])):
                end += 1
            self.emit(src[pos:end], 'number')
            return end
        # Any other character is a punctuator of its own; nothing is ever inserted inside a run of
        # them, so emitting them one at a time is enough.
        if self.template_braces:
            if ch == '{':
                self.template_braces[-1] += 1
            elif ch == '}':
                self.template_braces[-1] -= 1
        self.emit(ch, 'punct')
        return pos + 1

    def run(self) -> str:
        pos = 0
        while pos < self.size:
            pos = self._step(pos)
        if self.template_braces:
            raise ValueError('template không đóng')
        return ''.join(self.parts).rstrip() + '\n'


def nen_js(src: str) -> str:
    """Minify a script; raises ValueError on anything it cannot read for sure (an unclosed string...)."""
    return _JsShrinker(src).run()


def _css_quoted_end(src: str, start: int) -> int:
    quote = src[start]
    pos = start + 1
    while pos < len(src) and src[pos] != quote:
        pos += 2 if src[pos] == '\\' else 1
    if pos >= len(src):
        raise ValueError('chuỗi không đóng')
    return pos + 1


def nen_css(src: str) -> str:
    """Drop comments, collapse whitespace and remove it around `{ } ;`, leaving strings alone.

    The space after a comma stays: browsers keep a custom property's value verbatim
    (`--x: rgba(1, 2, 3)`), so removing it would change the value.
    """
    pieces: list[str] = []
    size = len(src)
    pos = 0
    pending_space = False
    while pos < size:
        ch = src[pos]
        if ch == '/' and src[pos + 1 : pos + 2] == '*':
            close = src.find('*/', pos + 2)
            if close < 0:
                raise ValueError('chú thích không đóng')
            pos = close + 2
            pending_space = True
            continue
        if ch in ' \t\r\n\f':
            pending_space = True
            pos += 1
            continue
        if ch in '\'"':
            end = _css_quoted_end(src, pos)
        else:
            end = pos + 1
        token = src[pos:end]
        pos = end
        if pending_space and pieces and pieces[-1][-1] not in '{};' and token[0] not in '{};':
            pieces.append(' ')
        pending_space = False
        pieces.append(token)
    return ''.join(pieces).strip() + '\n'


def bat() -> bool:
    flag = os.environ.get('NAOTA_MINIFY', '1').strip().lower()
    return flag not in ('0', 'false', 'no', 'off')


def nen_duoc(rel: str) -> bool:
    """Whether a dashboard path is minified: .js and .css only, never a vendored `*.min.*` file."""
    normalized = rel.replace('\\', '/')
    if not normalized.endswith(('.js', '.css')):
        return False
    return '.min.' not in normalized.rsplit('/', 1)[-1]


# absolute path -> ((mtime_ns, size, enabled), served bytes, crc of those bytes)
_NHO: dict = {}

# Minified output also persists on disk. On the VPS the first page after a restart was slow: this
# minifier is pure Python and holds the GIL, so while it chewed through ~150 files every other request
# (static files, the Partners page lists) queued behind it. The output is a function of the file bytes
# and of this module's code only, so both form the cache key: a restart reads results back within
# milliseconds and an update re-minifies just the files that changed. main.py points this at
# STATE_DIR/cache/static-min; None keeps everything in memory (tests, the CLI below).
_DISK_DIR: Path | None = None
# Cache file names this process has read or written; pruning spares them.
_DISK_USED: set = set()
# absolute path -> (crc of the served bytes, their gzip)
_GZ: dict = {}
# One lock per absolute path, so a given file is never minified by two threads at once.
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()
# Each file version is compressed once, so the strongest level adds nothing per request.
GZIP_LEVEL = 9


def _crc_hex(data: bytes) -> str:
    return f'{zlib.crc32(data) & 0xFFFFFFFF:08x}'


def _code_tag() -> str:
    """Checksum of this module's source: editing the minifier invalidates every cached result."""
    try:
        own_source = Path(__file__).read_bytes()
    except OSError:
        return '0'
    return _crc_hex(own_source)


_CODE_TAG = _code_tag()


def set_cache_dir(path) -> None:
    """Directory that keeps minified results across runs; if it cannot be created, memory only."""
    global _DISK_DIR
    try:
        folder = Path(path)
        folder.mkdir(parents=True, exist_ok=True)
    except (OSError, TypeError):
        _DISK_DIR = None
        return
    _DISK_DIR = folder


def _disk_name(rel: str, raw: bytes) -> str:
    digest = hashlib.sha1(_CODE_TAG.encode())
    for piece in (rel.replace('\\', '/').encode('utf-8', 'surrogatepass'), b'\0', raw):
        digest.update(piece)
    suffix = '.js' if rel.endswith('.js') else '.css'
    return digest.hexdigest()[:32] + suffix


def _disk_read(name: str) -> bytes | None:
    folder = _DISK_DIR
    if folder is None:
        return None
    try:
        cached = (folder / name).read_bytes()
    except OSError:
        return None
    _DISK_USED.add(name)
    return cached


def _disk_write(name: str, data: bytes) -> None:
    folder = _DISK_DIR
    if folder is None:
        return
    scratch = folder / f'{name}.{os.getpid()}.{threading.get_ident()}.tmp'
    try:
        scratch.write_bytes(data)
        os.replace(scratch, folder / name)
    except OSError:
        # A full or read-only disk only means the next restart minifies this file again.
        return
    _DISK_USED.add(name)


def _lock_for(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _minified(rel: str, original: bytes) -> bytes:
    name = _disk_name(rel, original)
    cached = _disk_read(name)
    if cached is not None:
        return cached
    shrink = nen_js if rel.endswith('.js') else nen_css
    try:
        result = shrink(original.decode('utf-8')).encode('utf-8')
    except Exception:  # noqa: BLE001 - whatever breaks, the page still gets the untouched file
        return original
    _disk_write(name, result)
    return result


def ban_phuc_vu(path: Path, rel: str) -> tuple[bytes, str]:
    """The bytes sent to the browser (minified when possible, else the original) and their crc32.

    That crc feeds the `?v=` key and the naota-fresh block, so freshness.js compares exactly what the
    browser received.
    """
    key = str(path)
    info = path.stat()
    enabled = bat()
    version = (info.st_mtime_ns, info.st_size, enabled)
    known = _NHO.get(key)
    if known and known[0] == version:
        return known[1], known[2]
    with _lock_for(key):
        known = _NHO.get(key)
        if known and known[0] == version:
            return known[1], known[2]
        original = path.read_bytes()
        served = _minified(rel, original) if enabled and nen_duoc(rel) else original
        checksum = _crc_hex(served)
        _NHO[key] = (version, served, checksum)
    return served, checksum


def gzip_of(path: Path, rel: str) -> tuple[bytes, bytes, str]:
    """(served bytes, gzip of them, crc), compressing once per file version.

    Starlette's GZipMiddleware used to compress on the event loop for each of the ~150 files that a
    page load requests.
    """
    served, checksum = ban_phuc_vu(path, rel)
    key = str(path)
    known = _GZ.get(key)
    if known and known[0] == checksum:
        return served, known[1], checksum
    packed = gzip.compress(served, GZIP_LEVEL, mtime=0)
    _GZ[key] = (checksum, packed)
    return served, packed, checksum


def prune_disk_cache() -> int:
    """Remove cache files this process never touched (sources changed or deleted by an update).

    Call it only once every current file has been served or warmed, otherwise the cache of a file
    nobody asked for yet is thrown away. Returns how many files were removed.
    """
    folder = _DISK_DIR
    if folder is None:
        return 0
    removed = 0
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.name in _DISK_USED:
            continue
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def _shrink_text(path: Path, text: str) -> str:
    return nen_js(text) if path.suffix == '.js' else nen_css(text)


def _shrink_tree(source_root: Path, target_root: Path) -> None:
    for item in sorted(source_root.rglob('*')):
        rel = item.relative_to(source_root).as_posix()
        if not item.is_file() or not nen_duoc(rel):
            continue
        destination = target_root / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = _shrink_text(item, item.read_text(encoding='utf-8'))
        destination.write_text(content, encoding='utf-8')


if __name__ == '__main__':
    # python server/tinh_gon.py <file>                  print the minified file to stdout
    # python server/tinh_gon.py --all <source> <target>  minify every eligible file (used by tests)
    import sys

    if sys.argv[1] == '--all':
        _shrink_tree(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        single = Path(sys.argv[1])
        sys.stdout.write(_shrink_text(single, single.read_text(encoding='utf-8')))
