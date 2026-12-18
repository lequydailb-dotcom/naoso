"""Code names are English: no NEW Vietnamese function, class, variable, parameter or file name.

    python tests/python/test_english_identifiers.py            # check
    python tests/python/test_english_identifiers.py --update   # rewrite the baseline (only to DROP names, see below)

Naota is an international project, so every new function and variable is named in English. The
rule is written in `docs/quy-uoc-dev.md` ("Ngôn ngữ của commit, PR và code"); this test is what
enforces it.

How it works:
- Every name defined under `server/`, `tools/`, `cli/` (Python: functions, classes, parameters,
  assigned variables) and `dashboard/` (JS: functions, `var`/`let`/`const`, object methods),
  plus every file name there, is split into words (snake_case and camelCase). A name holding a
  word from `VI_WORDS` (Vietnamese syllables that are not also English words) is Vietnamese.
- Names already present on 2026-11-22 are listed in `english_identifiers_baseline.json`. They may
  stay until a PR touches their area (then rename them, callers and tests included). Any OTHER
  Vietnamese name fails.
- Renaming never needs the baseline: a name that is gone simply stops matching. Do NOT add a new
  name to the baseline to turn green; name it in English. `--update` exists to shrink the file
  after a large rename.

Not names, and left alone: text shown on screen (i18n), regexes matching what users type, keys
stored in settings or JSON that other machines read (contracts, renamed only with a migration
path), and content inside the brain.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name('english_identifiers_baseline.json')

PY_DIRS = ('server', 'tools', 'cli')
JS_DIRS = ('dashboard',)
SKIP_PARTS = {'__pycache__', 'vendor', 'node_modules', 'i18n', 'fonts', 'third_party', '.git'}

# Vietnamese syllables, written without diacritics as they appear in names, that are not English
# words or common abbreviations. Only unambiguous ones are listed: "tin", "doc", "so", "ten",
# "con", "co", "ban", "lay", "bang", "may" are English as well (so are "hang", "lan", "loc",
# "den", "doi", "bat", "hop", "lien", "thu", "du", "gan", "chi", "sang", "da", "tim", "mau",
# "dap"), so they stay out rather than risk flagging an English name.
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

# Detector self-test: these must be caught...
KNOWN_VIETNAMESE = (
    'ghi_tin_bot',
    'veTin',
    'renderTinKhach',
    '_su_kien_bot',
    'lop_nguoi',
    'don_ao_giac_stt',
    'chenTin',
)
# ...and these, including ones built from syllables shared with English, must not be.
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

_CAMEL_PARTS = re.compile(r'[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+')
_JS_DEFINITION = re.compile(
    r'\bfunction\s+([A-Za-z_$][\w$]*)'  # function name(
    r'|\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)'  # var name
    r'|^\s*([A-Za-z_$][\w$]*)\s*:\s*function\b',  # name: function
    re.M,
)
_JS_COMMENT = re.compile(r"/\*[\s\S]*?\*/|(?<![:\\\"'])//[^\n]*")


def words(name: str) -> list:
    """Lower-case words of a name, split on separators and on camelCase boundaries."""
    found = []
    for chunk in re.split(r'[_\-.\s]+', name):
        found.extend(word.lower() for word in _CAMEL_PARTS.findall(chunk))
    return found


def is_vietnamese(name: str) -> bool:
    return any(word in VI_WORDS for word in words(name))


def _skip(path: Path) -> bool:
    return any(part in SKIP_PARTS for part in path.relative_to(ROOT).parts)


def python_names(src: str) -> set:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()
    defined = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.arg):
            defined.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
    return defined


def js_names(src: str) -> set:
    without_comments = _JS_COMMENT.sub('', src)
    return {
        next(group for group in match.groups() if group)
        for match in _JS_DEFINITION.finditer(without_comments)
    }


def source_files():
    """(path, name reader) for every scanned file outside the skipped folders."""
    for folder in PY_DIRS:
        for path in (ROOT / folder).rglob('*.py'):
            yield path, python_names
    for folder in JS_DIRS:
        for path in (ROOT / folder).rglob('*.js'):
            yield path, js_names


def scan() -> dict:
    """Map each relative file to its sorted Vietnamese names; a Vietnamese file name is "<file>"."""
    by_file = {}
    for path, read_names in source_files():
        if _skip(path):
            continue
        text = path.read_text(encoding='utf-8', errors='replace')
        flagged = {name for name in read_names(text) if is_vietnamese(name)}
        if is_vietnamese(path.stem):
            flagged.add('<file>')
        if flagged:
            by_file[path.relative_to(ROOT).as_posix()] = sorted(flagged)
    return by_file


def name_count(by_file):
    return sum(len(names) for names in by_file.values())


def names_missing_from_baseline(by_file, baseline):
    unlisted = {}
    for path, names in by_file.items():
        allowed = set(baseline.get(path, []))
        fresh = [name for name in names if name not in allowed]
        if fresh:
            unlisted[path] = fresh
    return unlisted


def main() -> int:
    failures = []

    def expect(name, cond, detail=''):
        print(
            ('ok   ' if cond else 'FAIL ') + name + ('  ' + detail if detail and not cond else '')
        )
        if not cond:
            failures.append(name)

    for name in KNOWN_VIETNAMESE:
        expect(f"detector: '{name}' is Vietnamese", is_vietnamese(name))
    for name in KNOWN_ENGLISH:
        expect(f"detector: '{name}' is English", not is_vietnamese(name))

    by_file = scan()
    if '--update' in sys.argv:
        BASELINE.write_text(
            json.dumps(by_file, ensure_ascii=False, indent=0, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        print(f'baseline written: {name_count(by_file)} names in {len(by_file)} files')
        return 0

    baseline = json.loads(BASELINE.read_text(encoding='utf-8')) if BASELINE.exists() else {}
    expect('the baseline exists', bool(baseline))
    unlisted = names_missing_from_baseline(by_file, baseline)
    detail = '; '.join(
        f'{path}: {", ".join(names[:12])}' for path, names in sorted(unlisted.items())
    )
    expect(
        'no new Vietnamese names (write functions, variables, parameters and files in English)',
        not unlisted,
        detail + '  -> rename in English (docs/quy-uoc-dev.md). Never add them to the baseline.',
    )
    expect(
        'CANARY: the scan really sees the code (old names are still found)',
        name_count(by_file) > 50,
    )

    if failures:
        print(f'\nFAIL - test_english_identifiers: {len(failures)}')
        return 1
    print('\nOK - test_english_identifiers: all pass')
    return 0


if __name__ == '__main__':
    sys.exit(main())
