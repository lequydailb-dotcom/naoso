"""Regression: in Quick settings an "input + button" row must not squeeze the input to nothing.

The real bug: the domain input shrank to a thin line and the user had nowhere to type.

How it happened (worth remembering, it can return in any horizontal row of quick-set):
  style.css used to give EVERY button inside `.quick-set-body` `width:100%`, which is right when
  buttons stack vertically. In a flex row, though, an item with `width:100%` keeps
  `flex-basis:auto`, so it asks for the WHOLE row. The input next to it declared `flex:1`
  (basis 0), so it asked for nothing. The total overflowed, the browser shrank items in
  proportion to their basis, all of the shrink landed on the button, and the input stayed at
  0 with only its border visible.

Later the `width:100%` rule was removed outright, at the same time as this block's buttons were
unified into a single family (.gcard-btn, the Settings page buttons; before that each card had
its own button style and every Save button had a different size). The root cause is gone but
the test STAYS: a horizontal row must size both its input and its button itself, so any future
full-width rule cannot kill the input again. It also watches the other way: the old rule must
not sneak back.

Run with:
    .venv/Scripts/python.exe tests/python/test_hang_nhap_ngang.py
"""

import re

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)

DASHBOARD = ROOT / 'dashboard'
STYLE = (DASHBOARD / 'style.css').read_text(encoding='utf-8')
BRANDING = (DASHBOARD / 'branding.js').read_text(encoding='utf-8')
INDEX = (DASHBOARD / 'index.html').read_text(encoding='utf-8')

failures = []


def check(label: str, passed: bool) -> None:
    print(('PASS: ' if passed else 'FAIL: ') + label)
    if not passed:
        failures.append(label)


def between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def injected_css():
    """The CSS branding.js injects at runtime, flattened into one string.

    The source builds it from an array of single-quoted string literals (DOMAIN_CSS) joined at
    runtime, so only the quoted pieces are kept and joined.
    """
    body = between(BRANDING, 'var DOMAIN_CSS = [', '];')
    return ''.join(re.findall(r"'((?:[^'\\]|\\.)*)'", body))


def css_has(pattern):
    return re.search(pattern, DOM_CSS) is not None


DOM_CSS = injected_css()
check('the domain CSS injected by branding.js can be read', '.dom-field{' in DOM_CSS)

# The input keeps its room.
check(
    'the input does NOT use flex:1 (basis 0 means it asks for 0 and loses everything on shrink)',
    not css_has(r'\.dom-field input\{[^}]*flex:1[^ ]'),
)
check('the input grows from basis auto', css_has(r'\.dom-field input\{[^}]*flex:1 1 auto'))
check(
    'the input can still shrink on narrow screens (min-width:0)',
    css_has(r'\.dom-field input\{[^}]*min-width:0'),
)
check(
    'the input styles itself (the popover has no shared input style, so it would fall back to '
    'the browser default)',
    css_has(r'\.dom-field input\{[^}]*background:var\(--field-bg\)')
    and css_has(r'\.dom-field input\{[^}]*border:1px solid var\(--border\)'),
)

# align-items:center turns "stretch across" into "shrink to content". Harmless in a row, but once
# a narrow screen turns the row into a COLUMN it reproduces the original bug.
check(
    'NO align-items:center on .dom-field (a narrow screen in column mode would shrink the input)',
    not css_has(r'\.dom-field\{[^}]*align-items:center'),
)

# The button does not claim the whole row.
check(
    'the Save button is width:auto inside the domain block',
    css_has(r'\.dom-field \.gcard-btn\{[^}]*width:auto'),
)
check(
    'the SSL row gives its buttons a flex size (one selector for solid and ghost buttons)',
    css_has(r'\.dom-ssl \.gcard-btn\{[^}]*flex:1 1 0'),
)

# The rule behind the old bug must not return: no quick-set button is forced full width blindly.
# (.gcard-btn is already width:auto by itself, see console.css.)
check(
    'style.css no longer forces every quick-set button to full width',
    re.search(r'\.quick-set-body \.s-btn[^{]*\{[^}]*width: 100%', STYLE) is None,
)

# Narrow screens still stack vertically.
check(
    'narrow screens turn both rows into columns',
    '@media(max-width:600px){.dom-field,.dom-ssl{flex-direction:column}' in DOM_CSS,
)

# The markup has to match, or the checks above would test nothing.
domain_row = between(INDEX, '<div class="dom-field">', '</div>')
check(
    'markup: the domain row is still an input plus a .gcard-btn button',
    'id="setDomain"' in domain_row and 'class="gcard-btn" id="saveDomain"' in domain_row,
)

# One button family for the WHOLE block. Seen before: one page mixed a full-width purple button
# (.s-btn), a full-width outline button (.s-btn-ghost), an accent outline button (.test-btn) and
# a plain one (.gcard-btn), a different style on every card.
first_card = between(INDEX, '<div class="quick-set-body">', '</details>')
check(
    'no stray .s-btn/.test-btn buttons inside quick-set',
    not re.search(r'class="[^"]*\b(s-btn|s-btn-ghost|test-btn)\b', first_card),
)
# The Voice card saves each field on its own, so it has no Save button; it also holds an
# Advanced <details>, so the slice must reach the end of quick-set, not the first </details>.
whole_quick_set = between(INDEX, '<div class="quick-set-body">', '\n        </details>')
check(
    "each card's Save button sits in a right-aligned action row",
    whole_quick_set.count('class="js-actions qs-foot"') >= 1
    and '.quick-set-body .js-actions.qs-foot { justify-content: flex-end;' in STYLE,
)

if failures:
    raise SystemExit(f'\nFAIL - test_hang_nhap_ngang: {len(failures)} lỗi')
print('\nOK - test_hang_nhap_ngang: tất cả pass')
