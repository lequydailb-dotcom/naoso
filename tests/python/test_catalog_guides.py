"""Lint for how connector guides in system/mcp-catalog.json are laid out.

    python tests/run.py catalog_guides

No pytest, no network.

Why it exists: a guide is rendered inside <div class="conn-guide"> styled with
`white-space: pre-line`, so a newline in the JSON shows up as a line break on screen. All
23 guides used to be ONE unbroken paragraph, tiring to read in a narrow modal, with the
(1)(2)(3) steps landing mid-line. This test keeps that from coming back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import os
import re
import sys
from pathlib import Path

CATALOG = ROOT / 'system' / 'mcp-catalog.json'

# A guide longer than this must contain at least one newline.
NEEDS_LINE_BREAKS_ABOVE = 200
# And no single line of it may be longer than this.
MAX_LINE_LENGTH = 200

# A numbered step: "(1) " or "1. ", ignoring numbers glued to digits ("1.40", "2.3.110").
NUMBERED_STEP = re.compile(r'(?<![\d,.])(\(\d\)|\b\d\.)\s')

# The copy values console.js stepsHtml() knows how to render.
KNOWN_COPY_KINDS = {'redirect', 'domain'}
# Wording that promises the user a ready-made address to copy.
PROMISES_COPY_BOX = re.compile(r'Sao chép|(?:dán|thêm)\s+(?:địa chỉ|tên miền)')

_fails = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def summary(problems):
    return ', '.join(problems) or 'đạt'


def step_in_mid_line(text):
    """The first numbered step that does not start a line, or None."""
    for hit in NUMBERED_STEP.finditer(text):
        before = text[: hit.start()]
        if before and not before.endswith('\n'):
            return hit
    return None


raw_catalog = CATALOG.read_text(encoding='utf-8')
connectors = json.loads(raw_catalog)['connectors']
check(f'đọc được catalog ({len(connectors)} connector)', len(connectors) > 0)

# No em or en dash anywhere a user might read it.
check('cả file không có em dash (U+2014)', '\u2014' not in raw_catalog)
check('cả file không có en dash (U+2013)', '–' not in raw_catalog)

# Layout of each guide.
unbroken_guides = []
overlong_lines = []
mid_line_steps = []
missing_guides = []
for connector in connectors:
    connector_id = connector['id']
    guide = (connector.get('auth') or {}).get('guide') or ''
    if not guide.strip():
        missing_guides.append(connector_id)
        continue
    if len(guide) > NEEDS_LINE_BREAKS_ABOVE and '\n' not in guide:
        unbroken_guides.append(f'{connector_id}({len(guide)} ký tự, 0 xuống dòng)')
    longest = next((line for line in guide.split('\n') if len(line) > MAX_LINE_LENGTH), None)
    if longest is not None:
        overlong_lines.append(f'{connector_id}({len(longest)} ký tự)')
    misplaced = step_in_mid_line(guide)
    if misplaced:
        excerpt = guide[max(0, misplaced.start() - 25) : misplaced.end() + 12]
        mid_line_steps.append(f'{connector_id}(…{excerpt!r})')

check('mọi guide dài đều có xuống dòng: ' + summary(unbroken_guides), not unbroken_guides)
check('không dòng nào quá dài: ' + summary(overlong_lines), not overlong_lines)
check('bước đánh số luôn mở đầu một dòng: ' + summary(mid_line_steps), not mid_line_steps)
check('mọi connector đều có guide: ' + summary(missing_guides), not missing_guides)

# A step that promises an address or domain box below MUST declare `copy`, or the
# dashboard draws no box. This really happened: the Facebook step said to paste the https
# address below, forgot "copy": "redirect", VPS users had nothing to copy, guessed the
# callback path and got Facebook's "URL bị chặn". Triggers are the 'Sao chép' button or
# being told to paste/add an ADDRESS or DOMAIN (something only the UI can produce). "dán
# vào hai ô bên dưới" (the App ID/Secret form) is not an address and does not trigger.
promised_without_box = []
unknown_copy_kinds = []
for connector in connectors:
    for number, step in enumerate((connector.get('auth') or {}).get('steps') or []):
        copy_kind = step.get('copy', '')
        label = f"{connector['id']}[bước {number}]"
        if PROMISES_COPY_BOX.search(step.get('text', '')) and not copy_kind:
            promised_without_box.append(label)
        if copy_kind and copy_kind not in KNOWN_COPY_KINDS:
            unknown_copy_kinds.append(f'{label}={copy_kind!r}')
check(
    'step hứa ô địa chỉ/tên miền đều khai copy: ' + summary(promised_without_box),
    not promised_without_box,
)
check(
    'giá trị copy nằm trong bộ dashboard hiểu: ' + summary(unknown_copy_kinds),
    not unknown_copy_kinds,
)

# Line breaks only help if the CSS honours them.
css_lines = (ROOT / 'dashboard' / 'console.css').read_text(encoding='utf-8').split('\n')
guide_rule = ''
for position, line in enumerate(css_lines):
    if line.strip().startswith('.conn-guide'):
        guide_rule = '\n'.join(css_lines[position : position + 4])
        break
check('CSS .conn-guide giữ xuống dòng (white-space: pre-line)', 'pre-line' in guide_rule)
check(
    'CSS .conn-guide bẻ được chuỗi dài không khoảng trắng (overflow-wrap)',
    'overflow-wrap' in guide_rule or 'word-break' in guide_rule,
)

# Canary: the step rule must actually fire on the old inline style, so it is not always green.
check(
    "CANARY: chuỗi kiểu cũ 'Làm 1 lần: (1) ... (2) ...' PHẢI bị luật bắt "
    '-> tức luật có quyền lực thật',
    step_in_mid_line('Làm 1 lần: (1) mở trang (2) lấy key.') is not None,
)

if _fails:
    print(f'\nFAIL - test_catalog_guides: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_catalog_guides: tất cả pass')
