"""Checks on the machine-translated README and quick start pages under docs/i18n/<code>/.

    python tests/run.py machine_translations

The Chinese, Spanish and Japanese copies are produced from the English originals and no one on
the team proofreads them, so anything that breaks there breaks without notice. This test looks
at what a reader runs into first: relative links that point nowhere (the pages live three
folders down), in-page anchors that drifted away from the translated headings, a missing link
back to the other languages, and the translated-from marker that tools/check_translations.py
relies on to find stale copies. Being stale is NOT a failure here; the Translations workflow
reports that as a warning.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import importlib.util
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

REPO = Path(ROOT)
I18N_DIR = REPO / 'docs' / 'i18n'
failed_checks = []


def check(label, passed, detail=''):
    marker = 'ok  ' if passed else 'FAIL'
    print(f'{marker} {label}' + ('' if passed else f'  [{detail}]'))
    if not passed:
        failed_checks.append(label)


def load_translation_tool():
    spec = importlib.util.spec_from_file_location(
        'check_translations', REPO / 'tools' / 'check_translations.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


translations = load_translation_tool()

LINK_TARGET = re.compile(r'\]\(([^)\s]+)\)|<img[^>]*\bsrc=\"([^\"]+)\"')
CODE_SPAN = re.compile(r'```.*?```|`[^`\n]*`', re.DOTALL)
HEADING_LINE = re.compile(r'^#{1,6}\s+(.+?)\s*#*\s*$', re.M)
ANCHOR_LINK = r'\]\(#([^)]+)\)'
SECTION_LINE = r'^## '
# Each translated page and the English original it is generated from.
ORIGIN_OF = {'README.md': 'README.en.md', 'QUICKSTART.md': 'QUICKSTART.en.md'}
EXTERNAL_PREFIXES = ('http://', 'https://', 'mailto:')
# Em dash, en dash and horizontal bar.
LONG_DASHES = ('\u2014', '\u2013', '\u2015')


def heading_anchor(heading: str) -> str:
    """Rebuild GitHub's anchor for a heading: lowercase, no punctuation or emoji, hyphens."""
    plain = re.sub(r'<[^>]+>', '', heading)
    plain = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', plain).replace('`', '').replace('*', '')
    # Letters, digits and combining marks survive. Marks matter: Devanagari vowel signs are
    # marks, and \w would drop them.
    kept = [
        char
        for char in plain.strip().lower()
        if char in '-_ ' or unicodedata.category(char)[0] in 'LMN'
    ]
    return ''.join(kept).replace(' ', '-')


def page_anchors(markdown: str) -> set:
    """Every anchor GitHub gives the page, numbering repeats as -1, -2 and so on."""
    times_seen = {}
    found = set()
    for heading in HEADING_LINE.findall(CODE_SPAN.sub('', markdown)):
        anchor = heading_anchor(heading)
        repeat = times_seen.get(anchor, 0)
        found.add(anchor if repeat == 0 else f'{anchor}-{repeat}')
        times_seen[anchor] = repeat + 1
    return found


def unknown_anchors(markdown: str, prose: str) -> list:
    known = page_anchors(markdown)
    return [anchor for anchor in re.findall(ANCHOR_LINK, prose) if anchor not in known]


def broken_relative_links(page: Path, prose: str) -> list:
    broken = []
    for match in LINK_TARGET.finditer(prose):
        target = (match.group(1) or match.group(2)).split('#')[0]
        if not target or target.startswith(EXTERNAL_PREFIXES):
            continue
        if not (page.parent / target).exists():
            broken.append(target)
    return broken


def section_count(markdown: str) -> int:
    return len(re.findall(SECTION_LINE, CODE_SPAN.sub('', markdown), re.M))


def check_translated_page(page: Path, origin_name: str):
    shown = page.relative_to(REPO).as_posix()
    check(f'{shown} exists', page.is_file())
    if not page.is_file():
        return
    markdown = page.read_text(encoding='utf-8')
    prose = CODE_SPAN.sub(' ', markdown)

    status, detail = translations.check(page)
    first_line = markdown.split('\n', 1)[0]
    check(
        f'{shown}: translated-from marker names {origin_name}',
        status in ('ok', 'stale') and f'translated-from: {origin_name} ' in first_line,
        detail,
    )

    broken = broken_relative_links(page, prose)
    check(f'{shown}: all relative links resolve', not broken, ', '.join(broken[:5]))

    stray = unknown_anchors(markdown, prose)
    check(f'{shown}: all in-page anchors match a heading', not stray, ', '.join(stray[:5]))

    back_link = os.path.relpath(REPO / origin_name, page.parent).replace(os.sep, '/')
    check(f'{shown}: links back to the English original', f'({back_link})' in markdown)

    dash_count = sum(markdown.count(dash) for dash in LONG_DASHES)
    check(f'{shown}: no em or en dash', dash_count == 0, f'{dash_count} found')

    origin_sections = section_count((REPO / origin_name).read_text(encoding='utf-8'))
    page_sections = section_count(markdown)
    check(
        f'{shown}: section count matches {origin_name}',
        origin_sections == page_sections,
        f'{page_sections} vs {origin_sections}',
    )


languages = sorted(
    entry.name
    for entry in I18N_DIR.iterdir()
    if entry.is_dir() and entry.name not in translations.HAND_KEPT
)
check('machine-translated languages exist', len(languages) >= 3, str(languages))

english_readme = (REPO / 'README.en.md').read_text(encoding='utf-8')
english_quickstart = (REPO / 'QUICKSTART.en.md').read_text(encoding='utf-8')

# The English README is rendered by GitHub already, so it calibrates heading_anchor().
english_misses = unknown_anchors(english_readme, CODE_SPAN.sub(' ', english_readme))
check(
    'heading_anchor() reproduces the English README anchors',
    not english_misses,
    ', '.join(english_misses[:5]),
)

for code in languages:
    for page_name, origin_name in ORIGIN_OF.items():
        check_translated_page(I18N_DIR / code / page_name, origin_name)
    check(
        f'README.en.md language bar links docs/i18n/{code}/README.md',
        f'(docs/i18n/{code}/README.md)' in english_readme,
    )
    check(
        f'QUICKSTART.en.md links docs/i18n/{code}/QUICKSTART.md',
        f'(docs/i18n/{code}/QUICKSTART.md)' in english_quickstart,
    )

# A new language rewrites every bar, and that alone must not flag all translations as stale.
BASE_BAR = '[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🌍 Help](z)'
BAR_WITH_FRENCH = '[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🇫🇷 Français](f) · [🌍 Help](z)'
FLAG_ROW = '<!-- flags:start -->\n<p>flags</p>\n<!-- flags:end -->\n\n'
with tempfile.TemporaryDirectory() as scratch:
    first_doc = Path(scratch) / 'a.md'
    second_doc = Path(scratch) / 'b.md'

    def hashes_match(first_text, second_text):
        first_doc.write_text(first_text, encoding='utf-8')
        second_doc.write_text(second_text, encoding='utf-8')
        return translations.source_hash(first_doc) == translations.source_hash(second_doc)

    base_doc = f'# T\n{BASE_BAR}\nBody\n'
    check(
        'source hash ignores the language bar',
        hashes_match(base_doc, f'# T\n{BAR_WITH_FRENCH}\nBody\n'),
    )
    check(
        'source hash ignores the flag row',
        hashes_match(base_doc, f'# T\n{FLAG_ROW}{BASE_BAR}\nBody\n'),
    )
    check(
        'source hash notices changed content',
        not hashes_match(base_doc, f'# T\n{BASE_BAR}\nBody changed\n'),
    )

# Every bar must list every language in one shared order (repair with --bars).
outdated_bars = translations.rewrite_bars(write=False)
check(
    'language bars complete and consistent (tools/check_translations.py --bars)',
    not outdated_bars,
    ', '.join(outdated_bars[:5]),
)

# And the English README may only point at translations that really exist.
for code in re.findall(r'\(docs/i18n/([A-Za-z-]+)/README\.md\)', english_readme):
    check(
        f'README.en.md points at an existing docs/i18n/{code}/README.md',
        (I18N_DIR / code / 'README.md').is_file(),
    )

if failed_checks:
    print(f'\nFAIL - {len(failed_checks)} check(s) failed')
    sys.exit(1)
print('\nOK - test_machine_translations: all pass')
