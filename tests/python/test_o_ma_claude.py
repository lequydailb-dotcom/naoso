"""The code field shown while signing in to Claude has to be wide enough to read.

Run alone:  python tests/run.py o_ma_claude

What went wrong: the field rendered 24px wide. Its row was a plain flex div, and the global
.gcard-btn rule (width: 100%, declared after the narrower one) let the button swallow the row.
Measured in Chromium, before the fix 24px on both a 1280px and a 390px screen; after it, 425px
and 328px. The checks below hold on to every piece that produces that result.
"""

from _paths import ROOT  # noqa: F401
import re
import sys

problems = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        problems.append(label)


DASHBOARD = ROOT / 'dashboard'
console_js = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
console_css = (DASHBOARD / 'console.css').read_text(encoding='utf-8')

# The Claude card's single sign-in path asks for a long-lived token (startClaudeToken). Look at
# the markup around its code field first.
field_at = console_js.find('id="cliTokCode"')
row_markup = console_js[console_js.rfind('<div', 0, field_at) : field_at]
after_field = console_js[field_at : field_at + 400]
check(
    'the code row is a .prov-action row (button sized to its text)',
    'class="prov-action prov-code"' in row_markup,
    row_markup,
)
check('no inline flex:1 that lets the button win', 'style="flex:1"' not in after_field[:300])
check(
    '.prov-action keeps buttons narrow',
    '.prov-action .gcard-btn { width: auto; flex: 0 0 auto;' in console_css,
)
input_rule_match = re.search(r'\.prov-code \.js-input \{([^}]*)\}', console_css)
input_rule = input_rule_match.group(1) if input_rule_match else ''
check(
    'the box grows, never shrinks below its text, wraps the button under on a phone',
    'flex: 1 1 240px' in input_rule and 'min-width: 0' in input_rule,
    input_rule,
)
check('16px text (no iOS zoom, readable)', 'font-size: 16px' in input_rule, input_rule)
check(
    'no autocorrect on a code',
    'autocapitalize="off"' in after_field and 'spellcheck="false"' in after_field,
)

# Then the script behind it. The variable names for the field and its send button are whatever
# the code chose, so read them from the querySelector line instead of assuming them.
QUOTE = r"""['"]"""
lookup = re.search(
    rf'const (\w+) = box\.querySelector\({QUOTE}#cliTokCode{QUOTE}\),'
    rf'\s*(\w+) = box\.querySelector\({QUOTE}#cliTokCodeBtn{QUOTE}\)',
    console_js,
)
handler_start = lookup.start() if lookup else len(console_js)
handler = console_js[handler_start : console_js.find('// ---- ChatGPT OAuth device-code')]
field_var, button_var = lookup.groups() if lookup else ('\0', '\0')
check('the code box is there', field_at > 0 and len(handler) > 200, field_at)
enter_listener = (
    rf'{field_var}\.addEventListener\({QUOTE}keydown{QUOTE}, \((\w+)\) => \{{'
    rf'\s*if \(\1\.key === {QUOTE}Enter{QUOTE}\)'
)
check('Enter sends', re.search(enter_listener, handler) is not None)
check(
    'stray spaces and line breaks are removed from the pasted code',
    re.search(rf'\.replace\(/\\s\+/g, {QUOTE}{QUOTE}\)', handler) is not None,
    handler[:400],
)
check('empty code: says what to do instead of sending', 'models.code_empty' in handler)
check(
    'button locked while confirming',
    f'{button_var}.disabled = true' in handler and f'{button_var}.disabled = false' in handler,
)

if problems:
    print(f'\n{len(problems)} FAIL')
    sys.exit(1)
print('\nPASS')
