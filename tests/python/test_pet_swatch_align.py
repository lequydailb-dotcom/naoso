"""Wherever the look editor is drawn, the custom colour dot lines up with the
other swatches.

    python tests/run.py pet_swatch_align      (no network)

The rainbow dot used to sit below the black and white swatches. The look editor
(pet.js editorHtml) is rendered inside forms that style every <label>: the agent
editor's .editor-box (block, 12px top margin, 13px), .ws-form (8px) and .cb-form
(12px). The custom swatch, the colour-code row and the tab-icon switch are all
<label>s, so they picked up those margins and the code row lost its flex layout.
Measured in Chromium before the fix: 12px low in .editor-box, 8px in .ws-form;
0px after.

This test keeps the scoped reset in place and checks that it beats each form rule
that would otherwise move it."""

import re

from _paths import ROOT  # noqa: E402,F401

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


DASHBOARD = ROOT / 'dashboard'
ALL_CSS = '\n'.join(
    (DASHBOARD / name).read_text(encoding='utf-8') for name in ('style.css', 'console.css')
)
PET_JS = (DASHBOARD / 'pet.js').read_text(encoding='utf-8')

CUSTOM_SWATCH = '.pet-editor .pet-swatch-custom'
CODE_ROW = '.pet-editor .pet-hex'
FORM_LABEL_RULES = ('.editor-box label', '.ws-form label', '.cb-form label')


def declarations(selector):
    """All declaration blocks whose selector list includes `selector`, joined together."""
    pattern = r'(?:^|\n|,\s*)' + re.escape(selector) + r'\s*(?:,[^{]*)?\{([^}]*)\}'
    return ' '.join(re.findall(pattern, ALL_CSS))


def specificity(selector):
    """(class-like count, element count): enough to compare these simple selectors."""
    class_like = len(re.findall(r'\.[\w-]+', selector)) + len(re.findall(r'\[[^]]+\]', selector))
    element_count = len(re.findall(r'(?:^|[\s>+~])([a-z][a-z0-9]*)', selector))
    return (class_like, element_count)


expect(
    'the custom swatch and the code row are still <label>s (the reason for this reset)',
    '<label class="pet-swatch pet-swatch-custom"' in PET_JS and '<label class="pet-hex">' in PET_JS,
)

expect('custom swatch inside the editor has no margin', 'margin: 0' in declarations(CUSTOM_SWATCH))
code_row = declarations(CODE_ROW)
expect(
    'colour-code row inside the editor stays a flex row with its own margin and 16px text',
    all(rule in code_row for rule in ('display: flex', 'margin: 10px 0 0', 'font-size: 16px')),
)
expect('the swatch row centres its items', 'align-items: center' in declarations('.pet-picker'))

for form_rule in FORM_LABEL_RULES:
    for scoped in (CUSTOM_SWATCH, CODE_ROW):
        expect(
            f"'{scoped}' outranks '{form_rule}'",
            specificity(scoped) > specificity(form_rule),
        )

if failed_labels:
    raise SystemExit(f'\nFAIL - test_pet_swatch_align: {len(failed_labels)}: {failed_labels}')
print('\nOK - test_pet_swatch_align: all pass')
