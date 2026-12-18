"""Rule: a long explanation on screen folds into the (i) button instead of filling the page.

docs/quy-uoc-dev.md states the rule ("Chữ giải thích gập vào nút (i)"); this file enforces it.

A dashboard string longer than LIMIT characters (in the Vietnamese text) that some page renders
must either
- live inside the (i) block: an argument of `NaotaInfo.body(...)` / `NaotaInfo.pair(...)`, or
  inside an element with class `info-body` in index.html, or
- be listed in ALLOW with the reason it is not an explanation (an error or confirmation shown
  after an action, a placeholder, content the user opened on purpose).

Strings sent by the server (plugin and channel descriptions) are checked where they are drawn.

    python tests/python/test_info_tip_rule.py            # check
    python tests/python/test_info_tip_rule.py --report   # every offending reference, by file
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DASH = ROOT / 'dashboard'
LIMIT = 100

# key -> why it may stay on screen. Keep the reason honest: "error", "confirm", "toast",
# "placeholder", "status" (a result shown after the user acts), "content" (text the user opened
# on purpose, such as a prompt or a dialog body).
ALLOW = json.loads((Path(__file__).with_name('info_tip_allow.json')).read_text(encoding='utf-8'))
ALLOWED_REASONS = {'error', 'confirm', 'toast', 'placeholder', 'status', 'content'}

# A reference to an i18n key, through a translate helper or a data-i18n attribute.
KEY_REFERENCE = re.compile(
    r'(?:\b(?:t|tw|tt|T|tr|L|dam)\(\s*|data-i18n(?:-html)?=)"([A-Za-z0-9_.]+)"'
)
INFO_BODY_TAGS = ('class="info-body"', "class='info-body'")
# The (i) helpers as modules call them: NaotaInfo.body/pair directly, a local alias (JI, J), or a
# module's own infoBody/infoPair wrapper (which draws the text open when info-tip.js is missing,
# as in the Node tests).
INFO_OPENERS = (
    'NaotaInfo.body(',
    'NaotaInfo.pair(',
    'JI.body(',
    'JI.pair(',
    'J.body(',
    'J.pair(',
    'infoBody(',
    'infoPair(',
) + INFO_BODY_TAGS
LOOK_BACK = 400

_fails = []


def check(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (f'  ({detail})' if detail and not passed else '')
    )
    if not passed:
        _fails.append(label)


vietnamese = json.loads((DASH / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
long_keys = {key for key, text in vietnamese.items() if len(text) > LIMIT}


def inside_info_block(source: str, position: int) -> bool:
    """Whether the reference at `position` is an argument of an (i) helper or sits inside an
    info-body element (judged from the nearest opener within LOOK_BACK characters)."""
    window = source[max(0, position - LOOK_BACK) : position]
    nearest = max(window.rfind(opener) for opener in INFO_OPENERS)
    if nearest < 0:
        return False
    since_opener = window[nearest:]
    if any(tag in since_opener[:20] for tag in INFO_BODY_TAGS):
        return '</div>' not in since_opener
    # The helper call must still be open: no statement end, no closed call in between.
    return ';\n' not in since_opener and '})' not in since_opener


def find_offenders():
    by_file = {}
    for path in sorted(DASH.glob('*.js')) + [DASH / 'index.html']:
        source = path.read_text(encoding='utf-8', errors='ignore')
        for match in KEY_REFERENCE.finditer(source):
            key = match.group(1)
            if key not in long_keys or key in ALLOW:
                continue
            if not inside_info_block(source, match.start()):
                by_file.setdefault(path.name, []).append(key)
    return by_file


offenders = find_offenders()

if '--report' in sys.argv:
    total = 0
    for file_name, keys in sorted(offenders.items(), key=lambda item: -len(item[1])):
        print(f'{file_name}: {len(keys)}')
        for key in keys:
            print(f'    {key}  ({len(vietnamese[key])})')
        total += len(keys)
    print(f'\n{total} references in {len(offenders)} files')
    sys.exit(0)

summary = '; '.join(
    f"{file_name}: {', '.join(sorted(set(keys)))}" for file_name, keys in offenders.items()
)
check(
    f'every dashboard string over {LIMIT} characters is folded into (i) or allowed with a reason',
    not offenders,
    summary[:1500],
)
check(
    'allowlist names only real long keys',
    all(key in long_keys for key in ALLOW),
    ', '.join(key for key in ALLOW if key not in long_keys),
)
check(
    'allowlist reasons are from the fixed set',
    all(reason.split(':')[0] in ALLOWED_REASONS for reason in ALLOW.values()),
)

# == The helper and its styles ==
helper_source = (DASH / 'info-tip.js').read_text(encoding='utf-8')
check(
    'NaotaInfo has btn, body and pair',
    all(f'{name}: {name}' in helper_source for name in ('btn', 'body', 'pair')),
)
stylesheet = (DASH / 'style.css').read_text(encoding='utf-8')
body_size = re.search(r'\.info-body \{[^}]*font-size: (\d+)px', stylesheet)
check(
    'the opened explanation is at least 16px',
    body_size is not None and int(body_size.group(1)) >= 16,
    body_size and body_size.group(1),
)
check(
    'no smaller size on phones',
    '@media (max-width: 600px) { .info-body { font-size: 14px; } }' not in stylesheet,
)

# == The rule is written down ==
dev_rules = (ROOT / 'docs' / 'quy-uoc-dev.md').read_text(encoding='utf-8')
check(
    'docs/quy-uoc-dev.md carries the rule',
    'Chữ giải thích gập vào nút (i)' in dev_rules and 'test_info_tip_rule.py' in dev_rules,
)

if _fails:
    print(f'\nFAIL {len(_fails)}: ' + ', '.join(_fails))
    sys.exit(1)
print('\nOK - test_info_tip_rule: all pass')
