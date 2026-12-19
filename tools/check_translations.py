"""List machine translations whose English source has moved on since they were made.

Every translated file in docs/i18n/<code>/ (except the Vietnamese one, which is kept by hand)
opens with a marker that names its source file and a hash of that source as it was when
translated:

    <!-- translated-from: QUICKSTART.en.md sha256:0123456789ab -->

Once the source is edited the hash stops matching, and the file is reported as stale. The build
is never failed for it: an older translation still helps readers, and holding up every README
edit until three translations are redone would just discourage editing the README.

    python tools/check_translations.py           # readable list
    python tools/check_translations.py --github  # plus ::warning annotations and a job summary
    python tools/check_translations.py --stamp docs/i18n/es/README.md   # mark one as current
    python tools/check_translations.py --bars    # regenerate every language bar from LANGS

To add a language: add a row to the language table, put its files in docs/i18n/<code>/ and run
--bars. A bar only links languages whose file exists, so a language that is half added never
produces a broken link.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
I18N = ROOT / 'docs' / 'i18n'
# Vietnamese is written by hand next to the English original rather than machine translated.
HAND_KEPT = {'vi'}

# One row per language, in the order the bars list them:
# code, emoji flag, native name, flag image (docs/assets/flags/<file>.svg), flag-row caption.
# The images exist because Windows renders emoji flags as two plain letters. English and
# Vietnamese files sit outside docs/i18n for historical reasons, see target().
_LANGUAGE_TABLE = (
    ('en', '🇬🇧', 'English', 'gb', 'Available in {n} languages'),
    ('vi', '🇻🇳', 'Tiếng Việt', 'vn', 'Có {n} thứ tiếng'),
    ('zh', '🇨🇳', '简体中文', 'cn', '提供 {n} 种语言'),
    ('es', '🇪🇸', 'Español', 'es', 'Disponible en {n} idiomas'),
    ('ja', '🇯🇵', '日本語', 'jp', '{n} 言語で読めます'),
    ('hi', '🇮🇳', 'हिन्दी', 'in', '{n} भाषाओं में उपलब्ध'),
    ('pt-BR', '🇧🇷', 'Português', 'br', 'Disponível em {n} idiomas'),
    ('ko', '🇰🇷', '한국어', 'kr', '{n}개 언어로 제공'),
    ('ru', '🇷🇺', 'Русский', 'ru', 'Доступно на {n} языках'),
    ('de', '🇩🇪', 'Deutsch', 'de', 'In {n} Sprachen verfügbar'),
    ('fr', '🇫🇷', 'Français', 'fr', 'Disponible en {n} langues'),
    ('id', '🇮🇩', 'Bahasa Indonesia', 'id', 'Tersedia dalam {n} bahasa'),
)
LANGS = [(code, flag, name) for code, flag, name, _image, _caption in _LANGUAGE_TABLE]
FLAG_FILE = {row[0]: row[3] for row in _LANGUAGE_TABLE}
FLAG_LABEL = {row[0]: row[4] for row in _LANGUAGE_TABLE}

FLAGS_START = '<!-- flags:start -->'
FLAGS_END = '<!-- flags:end -->'
FLAGS_BLOCK = re.compile(re.escape(FLAGS_START) + r'.*?' + re.escape(FLAGS_END), re.S)
MARKER = re.compile(r'<!--\s*translated-from:\s*(\S+)\s+sha256:([0-9a-f]{6,64})\s*-->')
# The flag row plus the blank line that follows it, dropped before hashing.
_FLAG_ROW_AND_GAP = re.compile(FLAGS_BLOCK.pattern + r'\n\n', re.S)
_HASH_LEN = 12
_SEPARATOR = ' · '
_HELP_LINK = ' · [🌍'
_DOCS = ('README', 'QUICKSTART')


def lists_languages(line) -> bool:
    """True for a language bar or the README's language table row.

    Those lines change every time a language is added, which says nothing about whether a
    translation's text is up to date.
    """
    names_both = 'English' in line and 'Tiếng Việt' in line
    return names_both and line.count(_SEPARATOR) >= 2


def source_hash(path) -> str:
    """Short sha256 of a source file, ignoring the lines that only list languages."""
    # Drop the flag row and its blank line so the file hashes the same as before the row existed.
    body = _FLAG_ROW_AND_GAP.sub('', path.read_text(encoding='utf-8'))
    content_lines = [line for line in body.split('\n') if not lists_languages(line)]
    digest = hashlib.sha256('\n'.join(content_lines).encode('utf-8'))
    return digest.hexdigest()[:_HASH_LEN]


def translations() -> list:
    """Machine-translated files under docs/i18n, sorted."""
    candidates = I18N.glob('*/*.md') if I18N.is_dir() else ()
    return sorted(path for path in candidates if path.parent.name not in HAND_KEPT)


def _first_line(path: Path) -> str:
    return path.read_text(encoding='utf-8').split('\n', 1)[0]


def check(path) -> tuple:
    """(status, detail), where status is one of ok, stale, unmarked, missing-source."""
    marker = MARKER.search(_first_line(path))
    if marker is None:
        return 'unmarked', 'first line has no translated-from marker'
    source_name, recorded = marker.group(1), marker.group(2)[:_HASH_LEN]
    source = ROOT / source_name
    if not source.is_file():
        return 'missing-source', f'source {source_name} does not exist'
    current = source_hash(source)
    if recorded == current:
        return 'ok', source_name
    return 'stale', f'{source_name} changed since translation ({recorded} -> {current})'


def stamp(path) -> None:
    """Rewrite the marker on the first line with the source's current hash."""
    head, _newline, body = path.read_text(encoding='utf-8').partition('\n')
    marker = MARKER.search(head)
    if marker is None:
        sys.exit(f'{path}: no translated-from marker on the first line')
    source_name = marker.group(1)
    fresh = f'<!-- translated-from: {source_name} sha256:{source_hash(ROOT / source_name)} -->'
    path.write_text(MARKER.sub(fresh, head) + '\n' + body, encoding='utf-8')


def target(code, doc) -> Path:
    """The file holding `doc` ("README" or "QUICKSTART") in language `code`."""
    # README.md at the root is the short Vietnamese front page; the full English one is
    # README.en.md. QUICKSTART.md at the root is the Vietnamese quick start.
    at_root = {('README', 'en'): 'README.en.md', ('QUICKSTART', 'en'): 'QUICKSTART.en.md'}
    at_root[('QUICKSTART', 'vi')] = 'QUICKSTART.md'
    if doc != 'README':
        doc = 'QUICKSTART'
    special = at_root.get((doc, code))
    if special is not None:
        return ROOT / special
    return I18N / code / f'{doc}.md'


def _link_from(here: Path, dest: Path) -> str:
    return os.path.relpath(dest, here.parent).replace(os.sep, '/')


def _bar_entry(code: str, flag: str, name: str, current: str, doc: str, page: Path):
    dest = target(code, doc)
    if not dest.is_file():
        return None
    with_flags = doc == 'README'
    if code == current:
        return f'{flag} **{name}**' if with_flags else f'**{name}**'
    shown = f'{flag} {name}' if with_flags else name
    return f'[{shown}]({_link_from(page, dest)})'


def bar(current, doc, here) -> str:
    """The language bar for `doc` as seen from the file `here`, `current` shown in bold."""
    entries = (_bar_entry(code, flag, name, current, doc, here) for code, flag, name in LANGS)
    return _SEPARATOR.join(entry for entry in entries if entry is not None)


def is_bar(line, doc) -> bool:
    """True for the language bar line of a README (has the globe) or a quick start (italic)."""
    if line.startswith('|') or not lists_languages(line):
        return False
    return '🌍' in line if doc == 'README' else line.startswith('*')


def flag_row(current, here) -> str:
    available = [(code, name) for code, _flag, name in LANGS if target(code, 'README').is_file()]
    caption = FLAG_LABEL.get(current, FLAG_LABEL['en']).format(n=len(available))
    flags_dir = ROOT / 'docs' / 'assets' / 'flags'
    parts = [FLAGS_START, '<p align="center">', f'<b>🌐 {caption}</b><br><br>']
    for code, name in available:
        image = _link_from(here, flags_dir / f'{FLAG_FILE[code]}.svg')
        tag = f'<img src="{image}" width="30" alt="{name}" title="{name}">'
        if code != current:
            tag = f'<a href="{_link_from(here, target(code, "README"))}">{tag}</a>'
        parts.append(tag)
    parts.extend(['</p>', FLAGS_END])
    return '\n'.join(parts)


def _refreshed_bar(line: str, code: str, doc: str, path: Path) -> str:
    if doc != 'README':
        return '*' + bar(code, doc, path) + '*'
    # Keep the trailing "help translate" link that follows the README bar.
    tail = line[line.rindex(_HELP_LINK) :] if _HELP_LINK in line else ''
    return bar(code, doc, path) + tail


def _with_flag_row(text: str, lines: list[str], code: str, path: Path) -> str:
    fresh_row = flag_row(code, path)
    if FLAGS_BLOCK.search(text) is not None:
        return FLAGS_BLOCK.sub(lambda _match: fresh_row, text, count=1)
    # First run: put the row just above the text language bar.
    spot = next((i for i, line in enumerate(lines) if is_bar(line, 'README')), None)
    if spot is None:
        return text
    return '\n'.join(lines[:spot] + [fresh_row, ''] + lines[spot:])


def _existing_documents() -> Iterator[tuple[str, str, Path]]:
    """(language code, doc, file) for every README and quick start that exists, in LANGS order."""
    for code, _flag, _name in LANGS:
        for doc in _DOCS:
            located = target(code, doc)
            if located.is_file():
                yield code, doc, located


def rewrite_bars(write=True) -> list:
    """Make every language bar match LANGS; with write=False only report what would change."""
    touched: list[str] = []
    for code, doc, path in _existing_documents():
        relative = path.relative_to(ROOT).as_posix()
        lines = path.read_text(encoding='utf-8').split('\n')
        spot = next((i for i, line in enumerate(lines) if is_bar(line, doc)), None)
        if spot is not None:
            fresh = _refreshed_bar(lines[spot], code, doc, path)
            if fresh != lines[spot]:
                lines[spot] = fresh
                touched.append(relative)
        text = '\n'.join(lines)
        if doc == 'README':
            updated = _with_flag_row(text, lines, code, path)
            if updated != text:
                text = updated
                if touched[-1:] != [relative]:
                    touched.append(relative)
        if write and touched[-1:] == [relative]:
            path.write_text(text, encoding='utf-8')
    return touched


def _write_summary(file_name: str, rows: list, behind: list) -> None:
    with open(file_name, 'a', encoding='utf-8') as out:
        out.write('### Translations\n\n')
        if behind:
            out.write(f'{len(behind)} of {len(rows)} translations need updating:\n\n')
            out.writelines(f'- `{rel}`: {detail}\n' for rel, _status, detail in behind)
        else:
            out.write(f'All {len(rows)} machine translations match their source.\n')


def _report(github: bool) -> None:
    results = []
    for path in translations():
        status, detail = check(path)
        rel = path.relative_to(ROOT).as_posix()
        results.append((rel, status, detail))
        note = '' if status == 'ok' else detail
        print(f'{status:15} {rel}  {note}'.rstrip())
        if github and status != 'ok':
            print(f'::warning file={rel},line=1::Translation {status}: {detail}')
    behind = [row for row in results if row[1] != 'ok']
    summary_file = os.environ.get('GITHUB_STEP_SUMMARY')
    if github and summary_file:
        _write_summary(summary_file, results, behind)
    print(f'\n{len(results) - len(behind)}/{len(results)} translations up to date')


def main(argv) -> int:
    command, *rest = argv or ['']
    if command == '--bars':
        for updated in rewrite_bars():
            print('updated', updated)
    elif command == '--stamp':
        for file_name in rest:
            stamp(Path(file_name).resolve())
    else:
        _report('--github' in argv)
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
