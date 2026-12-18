"""Machine-translated README and quick start (docs/i18n/<code>/).

    python tests/run.py machine_translations

The Chinese, Spanish and Japanese pages are generated from the
English originals and nobody on the team reads them closely, so
whatever breaks in them breaks silently. This test checks what a
reader would hit first: dead relative links (the files sit three
folders deep), in-page anchors that no longer match the
translated headings, a missing way back to the other languages,
and the translated-from marker that tools/check_translations.py
uses to spot stale copies. Staleness itself is NOT a failure
here; that is a warning in the Translations workflow."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import importlib.util
import os
import re
import sys
import unicodedata
from pathlib import Path

R = Path(ROOT)
_fails = []


def verify(label, ok, detail=''):
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + ('' if ok else f'  [{detail}]'))
    if not ok:
        _fails.append(label)


_spec = importlib.util.spec_from_file_location(
    'check_translations', R / 'tools' / 'check_translations.py'
)
ct = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ct)

LINK = re.compile(r'\]\(([^)\s]+)\)|<img[^>]*\bsrc=\"([^\"]+)\"')
CODE = re.compile(r'```.*?```|`[^`\n]*`', re.DOTALL)
HEADING = re.compile(r'^#{1,6}\s+(.+?)\s*#*\s*$', re.M)
PAIRS = {'README.md': 'README.en.md', 'QUICKSTART.md': 'QUICKSTART.en.md'}


def slug(h: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation and emoji, spaces to
    hyphens."""
    h = re.sub(r'<[^>]+>', '', h)
    h = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', h).replace('`', '').replace('*', '')
    h = ''.join(
        ch for ch in h.strip().lower() if ch in '-_ ' or unicodedata.category(ch)[0] in 'LMN'
    )
    return h.replace(' ', '-')


def anchors(text: str) -> set:
    observed, output = {}, set()
    for h in HEADING.findall(CODE.sub('', text)):
        s = slug(h)
        num = observed.get(s, 0)
        output.add(s if num == 0 else f'{s}-{num}')
        observed[s] = num + 1
    return output


langs = sorted(
    p.name for p in (R / 'docs' / 'i18n').iterdir() if p.is_dir() and p.name not in ct.HAND_KEPT
)
verify('there are machine-translated languages', len(langs) >= 3, str(langs))

readme_en = (R / 'README.en.md').read_text(encoding='utf-8')
quick_en = (R / 'QUICKSTART.en.md').read_text(encoding='utf-8')

_bad_en = [
    a
    for a in re.findall(r'\]\(#([^)]+)\)', CODE.sub(' ', readme_en))
    if a not in anchors(readme_en)
]
verify("slug() reproduces the English README's own anchors", not _bad_en, ', '.join(_bad_en[:5]))

for code in langs:
    for label, source in PAIRS.items():
        p = R / 'docs' / 'i18n' / code / label
        rel = p.relative_to(R).as_posix()
        verify(f'{rel} exists', p.is_file())
        if not p.is_file():
            continue
        text = p.read_text(encoding='utf-8')
        body = CODE.sub(' ', text)

        status, detail = ct.check(p)
        verify(
            f'{rel}: translated-from marker names {source}',
            status in ('ok', 'stale') and f'translated-from: {source} ' in text.split('\n', 1)[0],
            detail,
        )

        dead = []
        for m in LINK.finditer(body):
            target = (m.group(1) or m.group(2)).split('#')[0]
            if not target or target.startswith(('http://', 'https://', 'mailto:')):
                continue
            if not (p.parent / target).exists():
                dead.append(target)
        verify(f'{rel}: every relative link resolves', not dead, ', '.join(dead[:5]))

        known = anchors(text)
        bad = [a for a in re.findall(r'\]\(#([^)]+)\)', body) if a not in known]
        verify(f'{rel}: every in-page anchor matches a heading', not bad, ', '.join(bad[:5]))

        verify(
            f'{rel}: links back to the English original',
            f"({os.path.relpath(R / source, p.parent).replace(os.sep, '/')})" in text,
        )
        dashes = text.count('\u2014') + text.count('–') + text.count('―')
        verify(f'{rel}: no em or en dash', dashes == 0, f'{dashes} found')

        src_sections = len(
            re.findall(r'^## ', CODE.sub('', (R / source).read_text(encoding='utf-8')), re.M)
        )
        own_sections = len(re.findall(r'^## ', CODE.sub('', text), re.M))
        verify(
            f'{rel}: same number of sections as {source}',
            src_sections == own_sections,
            f'{own_sections} vs {src_sections}',
        )

    verify(
        f'README.en.md language bar links docs/i18n/{code}/README.md',
        f'(docs/i18n/{code}/README.md)' in readme_en,
    )
    verify(
        f'QUICKSTART.en.md links docs/i18n/{code}/QUICKSTART.md',
        f'(docs/i18n/{code}/QUICKSTART.md)' in quick_en,
    )

import tempfile

with tempfile.TemporaryDirectory() as _d:
    _a, _b = Path(_d) / 'a.md', Path(_d) / 'b.md'
    _a.write_text(
        '# T\n[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🌍 Help](z)\nBody\n', encoding='utf-8'
    )
    _b.write_text(
        '# T\n[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🇫🇷 Français](f) · [🌍 Help](z)\nBody\n',
        encoding='utf-8',
    )
    verify('source hash ignores language bars', ct.source_hash(_a) == ct.source_hash(_b))
    _b.write_text(
        '# T\n<!-- flags:start -->\n<p>flags</p>\n<!-- flags:end -->\n\n'
        '[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🌍 Help](z)\nBody\n',
        encoding='utf-8',
    )
    _a.write_text(
        '# T\n[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🌍 Help](z)\nBody\n', encoding='utf-8'
    )
    verify('source hash ignores the flag row', ct.source_hash(_a) == ct.source_hash(_b))
    _b.write_text(
        '# T\n[🇬🇧 English](x) · [🇻🇳 Tiếng Việt](y) · [🌍 Help](z)\nBody changed\n', encoding='utf-8'
    )
    verify('source hash still sees a content change', ct.source_hash(_a) != ct.source_hash(_b))

_stale_bars = ct.rewrite_bars(write=False)
verify(
    'language bars are complete and consistent (tools/check_translations.py --bars)',
    not _stale_bars,
    ', '.join(_stale_bars[:5]),
)

for code in re.findall(r'\(docs/i18n/([A-Za-z-]+)/README\.md\)', readme_en):
    verify(
        f'README.en.md links an existing docs/i18n/{code}/README.md',
        (R / 'docs' / 'i18n' / code / 'README.md').is_file(),
    )

if _fails:
    print(f'\nFAIL - {len(_fails)} check(s) failed')
    sys.exit(1)
print('\nOK - test_machine_translations: all pass')
