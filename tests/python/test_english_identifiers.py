"""Names in the code are English: no NEW Vietnamese function, class, variable, parameter or file.

Usage:
    python tests/python/test_english_identifiers.py             check the code
    python tests/python/test_english_identifiers.py --update    rewrite the baseline (only ever to
                                                                 DROP names, see below)

Naota is an international project, so every new function and variable gets an English name. The
rule lives in `docs/quy-uoc-dev.md` ("Ngôn ngữ của commit, PR và code"); this file enforces it.

The mechanics:
- Every name defined under `server/`, `tools/` and `cli/` (Python: functions, classes, parameters,
  assigned variables) and under `dashboard/` (JS: functions, `var`/`let`/`const`, object methods),
  plus every file name in those folders, is cut into words (snake_case and camelCase). A name with
  a word from `VI_WORDS` (Vietnamese syllables that are not English words too) counts as
  Vietnamese.
- Names that already existed on 2026-11-22 sit in `english_identifiers_baseline.json`. They may
  stay until a PR works in their area (then they get renamed, along with callers and tests). Any
  OTHER Vietnamese name fails the test.
- A rename never needs the baseline: a name that no longer exists simply stops matching. Do NOT
  add a new name to the baseline to get green; give it an English name. `--update` is there to
  shrink the file after a big rename.

Out of scope, on purpose: text shown on screen (i18n), regexes for what users type, keys saved in
settings or JSON that other machines read (those are contracts, renamed only with a migration
path), and anything inside the brain.
"""

from __future__ import annotations

import ast
import contextlib
import json
import re
import sys
from itertools import chain
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
BASELINE = HERE.with_name('english_identifiers_baseline.json')

SCANNED = {'*.py': ('server', 'tools', 'cli'), '*.js': ('dashboard',)}
SKIP_PARTS = {'__pycache__', 'vendor', 'node_modules', 'i18n', 'fonts', 'third_party', '.git'}

# Vietnamese syllables, spelled without diacritics the way they show up in names, that are neither
# English words nor common abbreviations. Only the unambiguous ones are here. "tin", "doc", "so",
# "ten", "con", "co", "ban", "lay", "bang" and "may" are English too, and so are "hang", "lan",
# "loc", "den", "doi", "bat", "hop", "lien", "thu", "du", "gan", "chi", "sang", "da", "tim", "mau"
# and "dap", so they are left out rather than risk flagging an English name.
VI_WORDS = frozenset(
    """
    anh bao bien binh bo buoc giac kien cach canh cau chay chen chieu chinh cho chon chu chua chuan chuyen cua cuoc cuoi dang
    danh dau dich dien dinh doan dong dua duoc duong ghep ghi gia giao gio giong goc goi gom gui hien hieu hinh hoa
    hoc hoi huong kenh khach khi khoa khoi khong khung kiem ket lai lam loai loi luat luc luot luu moi mot muc nang
    ngay nghe ngoai ngu nguoi nguon nhac nhan nhanh nhat nhieu nhom nhung noi nua nut phai phan phien phong quyen
    sach sau sua tach tai tam tao thanh thay them theo thiet thoai thoi thong thuc tien tieng tiep toi trang tre trong
    truoc tu tuoi tuong uu vao ve viec viet voi xem xoa xong xuat
""".split()
)

# Self-test of the detector. Every one of these has to be caught...
KNOWN_VIETNAMESE = (
    'ghi_tin_bot',
    'veTin',
    'renderTinKhach',
    '_su_kien_bot',
    'lop_nguoi',
    'don_ao_giac_stt',
    'chenTin',
)
# ...and none of these, even those made of syllables Vietnamese shares with English.
KNOWN_ENGLISH = (
    'record_bot_message',
    'renderMessage',
    'senderName',
    'isGenericName',
    'conversation_id',
    'doc_text',
    'tin_can',
    'so_far',
    'ten_items',
    'bot_icon',
    'zalo_delivery',
    'lay_out',
    'contentType',
    'maxRetries',
)

_SEPARATORS = re.compile(r'[_\-.\s]+')
_CAMEL_PARTS = re.compile(r'[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+')
_JS_DEFINITION = re.compile(
    r'\bfunction\s+([A-Za-z_$][\w$]*)'  # function name(
    r'|\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)'  # var name
    r'|^\s*([A-Za-z_$][\w$]*)\s*:\s*function\b',  # name: function
    re.M,
)
_JS_COMMENT = re.compile(r"/\*[\s\S]*?\*/|(?<![:\\\"'])//[^\n]*")


def words(name: str) -> list[str]:
    """The lower-case words in a name, cut at separators and at camelCase boundaries."""
    pieces = (_CAMEL_PARTS.findall(chunk) for chunk in _SEPARATORS.split(name))
    return [word.lower() for word in chain.from_iterable(pieces)]


def is_vietnamese(name: str) -> bool:
    return not VI_WORDS.isdisjoint(words(name))


def _skip(path: Path) -> bool:
    return not SKIP_PARTS.isdisjoint(path.relative_to(ROOT).parts)


_NAMED_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _defined_name(node):
    """The name a node defines, or None when it defines nothing."""
    if isinstance(node, _NAMED_DEFINITIONS):
        return node.name
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return node.id
    return None


def python_names(src: str) -> set[str]:
    """Function, class, parameter and assigned names in Python source; empty if it will not parse."""
    tree = None
    with contextlib.suppress(SyntaxError):
        tree = ast.parse(src)
    if tree is None:
        return set()
    return {name for name in map(_defined_name, ast.walk(tree)) if name is not None}


def js_names(src: str) -> set[str]:
    """Names that JS source defines with function, var/let/const or `name: function`."""
    code = _JS_COMMENT.sub('', src)
    return {next(filter(None, hit.groups())) for hit in _JS_DEFINITION.finditer(code)}


READERS = {'*.py': python_names, '*.js': js_names}


def source_files():
    """(path, name reader) for every scanned file that is not inside a skipped folder."""
    for pattern, folders in SCANNED.items():
        for folder in folders:
            kept = (path for path in (ROOT / folder).rglob(pattern) if not _skip(path))
            yield from ((path, READERS[pattern]) for path in kept)


def scan() -> dict[str, list[str]]:
    """Relative path -> sorted Vietnamese names in it; a Vietnamese file name shows as "<file>"."""
    report = {}
    for path, read_names in source_files():
        source = path.read_text(encoding='utf-8', errors='replace')
        flagged = set(filter(is_vietnamese, read_names(source)))
        flagged |= {'<file>'} if is_vietnamese(path.stem) else set()
        if flagged:
            report[path.relative_to(ROOT).as_posix()] = sorted(flagged)
    return report


def name_count(by_file):
    return sum(map(len, by_file.values()))


def names_missing_from_baseline(by_file, baseline):
    """Per file, the flagged names the baseline does not list."""
    missing = {}
    for path, names in by_file.items():
        listed = frozenset(baseline.get(path, ()))
        extra = [name for name in names if name not in listed]
        if extra:
            missing[path] = extra
    return missing


def write_baseline(by_file):
    text = json.dumps(by_file, ensure_ascii=False, indent=0, sort_keys=True)
    BASELINE.write_text(text + '\n', encoding='utf-8')
    print(f'baseline written: {name_count(by_file)} names in {len(by_file)} files')


def main() -> int:
    failures = []

    def expect(name, cond, detail=''):
        extra = f'  {detail}' if detail and not cond else ''
        print(f"{'ok  ' if cond else 'FAIL'} {name}{extra}")
        if not cond:
            failures.append(name)

    for name in KNOWN_VIETNAMESE:
        expect(f"detector: '{name}' is Vietnamese", is_vietnamese(name))
    for name in KNOWN_ENGLISH:
        expect(f"detector: '{name}' is English", not is_vietnamese(name))

    by_file = scan()
    if '--update' in sys.argv:
        write_baseline(by_file)
        return 0

    baseline = json.loads(BASELINE.read_text(encoding='utf-8')) if BASELINE.exists() else {}
    expect('the baseline exists', bool(baseline))
    unlisted = names_missing_from_baseline(by_file, baseline)
    listing = '; '.join(f'{path}: {", ".join(unlisted[path][:12])}' for path in sorted(unlisted))
    expect(
        'no new Vietnamese names (write functions, variables, parameters and files in English)',
        not unlisted,
        listing + '  -> rename in English (docs/quy-uoc-dev.md). Never add them to the baseline.',
    )
    expect(
        'CANARY: the scan really sees the code (old names are still found)',
        name_count(by_file) > 50,
    )

    print(
        f'\nFAIL - test_english_identifiers: {len(failures)}'
        if failures
        else '\nOK - test_english_identifiers: all pass'
    )
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
