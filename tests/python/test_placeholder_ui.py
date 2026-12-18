"""Placeholder text in every input box starts with a capital letter and spells out "Ví dụ".

Placeholders live in many places at once: index.html, every dashboard/*.js file and the
per-connector field lists in system/mcp-catalog.json. Whoever adds a connector only looks at
the few lines around it, so without a guard the style drifts within weeks and "vd 123456789"
ends up next to "Ví dụ: 123456789".

The two rules enforced here:
1. The first character is an upper-case letter. A technical sample (key, URL, command) cannot
   be capitalised without changing its value, so it gets a "Ví dụ: " prefix instead.
2. The short form "vd"/"VD" is not allowed; write "Ví dụ" in full.

Known blind spot: a placeholder built inside a ternary (`placeholder="${a ? "x" : "y"}"`) is
skipped, because the regex only captures a fragment of the expression, not the shown text.
There are very few of these, so they have to be kept right by hand.
"""

import json
import re

from _paths import ROOT  # noqa: E402,F401

DASHBOARD_DIR = ROOT / 'dashboard'
VI_STRINGS = json.loads((DASHBOARD_DIR / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
I18N_KEY = re.compile(r'(?:window\.)?(?:t|tw|dich)\(\s*"([a-z0-9_.]+)"')

SCANNED_FILES = [
    DASHBOARD_DIR / 'index.html',
    *sorted(DASHBOARD_DIR.glob('*.js')),
    ROOT / 'system' / 'mcp-catalog.json',
]

# Every syntax a placeholder can be written in: HTML attribute (both quote styles), JSON field,
# and JS property assignment (plain string or template literal).
PLACEHOLDER_PATTERNS = [
    re.compile(r'placeholder\s*=\s*"([^"]*)"'),
    re.compile(r"placeholder\s*=\s*'([^']*)'"),
    re.compile(r'"placeholder"\s*:\s*"((?:[^"\\]|\\.)*)"'),
    re.compile(r'\.placeholder\s*=\s*"([^"]*)"'),
    re.compile(r'\.placeholder\s*=\s*`([^`]*)`'),
]

SHORT_FORM = re.compile(r'\bvd\b', re.I)

failures = []


def expect(label: str, passed: bool) -> None:
    print(('PASS: ' if passed else 'FAIL: ') + label)
    if not passed:
        failures.append(label)


def line_number(text, offset):
    return text.count('\n', 0, offset) + 1


def resolve_shown_text(text, match):
    """Return the text a user actually sees for this match, or None when it cannot be checked.

    A translated placeholder no longer holds words: the capture stops at the opening quote of
    the i18n key, leaving something like "' + esc(tw(". Skipping those would silently drop the
    rule exactly for the boxes that were just translated, so look a little further ahead for
    the key name and check the Vietnamese string it maps to.
    """
    captured = match.group(1)
    if not captured.strip():
        return None
    key_match = None
    if 'tw(' in captured or 't(' in captured or 'esc(' in captured:
        key_match = I18N_KEY.search(text, match.start(), match.start() + 400)
    if key_match:
        translated = VI_STRINGS.get(key_match.group(1), '')
        return translated if translated.strip() else None
    # Built at runtime: the capture is a piece of an expression, not display text.
    stripped = captured.lstrip()
    if '${' in captured or stripped.startswith("' +") or stripped.startswith('" +'):
        return None
    return captured


def scan_placeholders():
    """Return (all static placeholder strings, list of rule violations)."""
    found, violations = [], []
    for path in SCANNED_FILES:
        text = path.read_text(encoding='utf-8')
        for pattern in PLACEHOLDER_PATTERNS:
            for match in pattern.finditer(text):
                shown = resolve_shown_text(text, match)
                if shown is None:
                    continue
                found.append(shown)
                where = (path.name, line_number(text, match.start()))
                first_char = shown.lstrip()[:1]
                # A numeric box may show a bare default such as "3": nothing to capitalise.
                if not first_char.isupper() and not shown.strip().isdigit():
                    violations.append((*where, 'chữ đầu chưa viết hoa', shown))
                elif SHORT_FORM.search(shown):
                    violations.append((*where, "còn viết tắt 'vd'", shown))
    return found, violations


placeholders, violations = scan_placeholders()

expect(
    f'tìm thấy placeholder để soát (đang có {len(placeholders)} chuỗi)',
    len(placeholders) > 40,
)
expect(
    f'mọi placeholder viết hoa chữ đầu và không viết tắt (thấy {len(violations)} lỗi)',
    not violations,
)
for file_name, line_no, reason, shown in violations[:20]:
    print(f'      {file_name}:{line_no} - {reason} | {shown[:70]}')

# The prefix for technical samples must be the full word, never collapsing back to "VD:".
expect(
    'tiền tố ví dụ viết đủ chữ',
    all(not shown.startswith(('VD:', 'Vd:', 'vd:')) for shown in placeholders),
)

if failures:
    raise SystemExit(f'\nFAIL - test_placeholder_ui: {len(failures)} lỗi')
print('\nOK - test_placeholder_ui: tất cả pass')
