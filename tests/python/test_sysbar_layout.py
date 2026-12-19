"""The model-picker row must not widen the cockpit, and the "VỪA GỌI" strip is gone for good.

The anti-widening part guards an old regression (the strip beside the model picker once pushed
the chat column off screen). The content part: the two "HỆ THỐNG" lights were replaced by the
three most recent tools, and then that strip went too, because every tool step already shows
inside the chat panel and the green strip only repeated it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import re

DASH = ROOT / 'dashboard'


def _read(name):
    return (DASH / name).read_text(encoding='utf-8')


STYLE = _read('style.css')
CONSOLE_CSS = _read('console.css')
APP = _read('app.js')
INDEX = _read('index.html')
# Vietnamese UI sentences moved into the i18n dictionary, so the .js only calls
# window.t("key"). Keeping a guarantee therefore means looking at BOTH halves: the .js calls the
# right key, and that key in vi.json holds the right sentence.
_VI = json.loads(_read('i18n/vi.json'))

fails = []


def check(name: str, condition: bool) -> None:
    status = 'PASS' if condition else 'FAIL'
    print(f'{status}: {name}')
    if not condition:
        fails.append(name)


def absent(haystack, *needles):
    return not any(n in haystack for n in needles)


def css_block(css, selector):
    """The body of the first `<selector> {` rule, or '' when the rule is missing."""
    opener = selector + ' {'
    if opener not in css:
        return ''
    return css.split(opener, 1)[1].split('}', 1)[0]


# Both side columns can be dragged (CSS vars, 260px / 320px by default); what must stay is the
# middle column's minmax(0, 1fr).
GRID = 'grid-template-columns: var(--hud-left-w, 260px) minmax(0, 1fr) var(--hud-right-w, 320px);'
check('cột graph được phép co dưới min-content của canvas', GRID in STYLE)
check('mọi hàng trực tiếp của HUD không ép rộng grid', '.hud > * { min-width: 0; }' in STYLE)
check(
    'model bar tự chặn tràn ngang',
    all(
        rule in STYLE
        for rule in (
            '.model-bar {',
            'width: 100%; max-width: 100%; min-width: 0;',
            'padding: 8px 18px 6px;',
        )
    ),
)
# Clipping overflow on the model row is FORBIDDEN: the model menu (.mb-pop) is an absolutely
# positioned child sitting entirely above the row, and the row is its containing block. Clip
# here and the menu vanishes, so clicking the chip does nothing (a real bug, already fixed).
# The anti-widening belongs on .mb-chip instead, which the next check covers.
check(
    'model bar KHÔNG cắt tràn (cắt là mất menu đổi model)',
    'overflow' not in css_block(STYLE, '.model-bar'),
)
CHIP = 'flex: 0 1 auto; min-width: 0; max-width: 100%; white-space: nowrap; overflow: hidden;'
check(
    'chip model tự chặn bề ngang thay cho việc cắt tràn ở hàng',
    '.mb-chip {' in STYLE and CHIP in STYLE,
)
check(
    'nhãn Terminal cho câu lệnh shell vẫn còn (orb dùng)', "label: 'Terminal', cat: 'Local'" in APP
)
# The VỪA GỌI strip is gone. Tool steps already appear in the chat panel (the step block plus
# the running chip), so the green strip beside the model picker only repeated them.
check('dải VỪA GỌI đã bỏ khỏi HTML', absent(INDEX, 'id="sysBar"', 'id="mcpList"', 'VỪA GỌI'))
check('JS không còn vẽ dải tool gần nhất', absent(APP, 'trackMCP', 'veToolGanNhat', 'mcpList'))
check('CSS của dải đã dọn', absent(STYLE + '\n' + CONSOLE_CSS, '.sysbar'))
check('khoá i18n của dải đã dọn', not {'mb.recent', 'mb.no_tools', 'app.no_tool_yet'} & set(_VI))
check(
    'hai đèn HỆ THỐNG vẫn không quay lại',
    absent(INDEX, 'id="claudeStatus"', 'id="ttsStatus"') and 'updateSysStatus' not in APP,
)
# Pinning an EXACT number would turn this red on every unrelated CSS edit, and people would
# learn to "fix the test until green", which is exactly how tests lose their value. Only the
# FLOOR is locked: once a version got this high it must not drop (a drop means users' browsers
# keep the old cached copy).
FLOORS = {'style.css': 91, 'console.css': 68, 'app.js': 111}
for asset, floor in FLOORS.items():
    hit = re.search(re.escape(asset) + r'\?v=(\d+)', INDEX)
    check(f'cache bust {asset} không tụt dưới v{floor}', bool(hit) and int(hit.group(1)) >= floor)

if fails:
    raise SystemExit(f'\nFAIL - test_sysbar_layout: {len(fails)} lỗi')
print('\nOK - test_sysbar_layout: tất cả pass')
