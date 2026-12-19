"""Static regression checks for the phone layout of the cockpit.

Run:
    .venv/Scripts/python.exe tests/python/test_mobile_layout.py
"""

import re

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path, see tests/python/_paths.py)

DASHBOARD = ROOT / 'dashboard'


def source(name):
    return (DASHBOARD / name).read_text(encoding='utf-8')


INDEX = source('index.html')
APP = source('app.js')
CSS = source('console.css')
STYLE = source('style.css')
BRAIN_VIEW = source('brain-view.js')
MOBILE_CHAT = source('mobile-chat.js')
PICKER = source('model-picker.js')

failures = []


def check(label: str, passed: bool) -> None:
    print(f'{"PASS" if passed else "FAIL"}: {label}')
    if not passed:
        failures.append(label)


def all_in(text, *snippets):
    return all(snippet in text for snippet in snippets)


def numbers(pattern, text):
    """The integer groups of the first match, or None when the pattern is absent."""
    found = re.search(pattern, text)
    return [int(group) for group in found.groups()] if found else None


def css_block(pattern):
    found = re.search(pattern, CSS)
    return found.group(0) if found else None


check('the viewport allows the safe area', 'viewport-fit=cover' in INDEX)

# A FLOOR, not a pinned number: pinning would turn every unrelated CSS edit red, and people would
# learn to "fix the test". Going down is the real bug (browsers keep the old CSS in cache).
console_version = numbers(r'console\.css\?v=(\d+)', INDEX)
check(
    'console.css cache bust never drops below v40',
    console_version is not None and console_version[0] >= 40,
)
check('the phone layout uses the dynamic viewport', CSS.count('100dvh') >= 3)
check('the phone graph has a smaller fallback than before', 'height: 30vh;' in CSS)

# Same idea: a floor, so making the brain pane bigger stays allowed. What must not happen is the
# pane shrinking below what it once was, which turned the graph back into a tiny blob.
clamp = numbers(r'height: clamp\((\d+)px,\s*(\d+)dvh,\s*(\d+)px\);', CSS)
check('the phone graph has a floor and a ceiling tied to the height', clamp is not None)
check(
    'the phone brain pane stays at or above 190px / 27dvh / 260px',
    clamp is not None
    and all(value >= least for value, least in zip(clamp, (190, 27, 260), strict=True)),
)
check(
    'the phone transcript may shrink inside the viewport',
    all_in(CSS, '.hud-right .transcript {', 'min-height: 0;'),
)
check('the phone capability bar splits three items evenly', '.bstat { flex: 1 1 0;' in CSS)
check(
    'the composer leaves room for the bottom safe area', 'env(safe-area-inset-bottom, 0px)' in CSS
)
check(
    'the desktop graph keeps its original size',
    '.hud-center {\n  position: relative; overflow: hidden;' in STYLE,
)
check('the 3D renderer is removed', not (DASHBOARD / 'graph3d.js').exists())
check(
    'the dashboard neither loads nor builds a 3D graph',
    'graph3d' not in INDEX.lower()
    and not any(name in APP.lower() for name in ('forcegraph3d', 'three.min.js')),
)
check(
    'an eye button controls the brain overlay',
    all_in(INDEX, 'id="brainOverlayToggle"', 'brain-view.js?v=1'),
)
check(
    'the eye button hides the labels and the capability bar',
    all_in(
        STYLE,
        '.hud-center.brain-overlays-hidden .concept-labels',
        '.hud-center.brain-overlays-hidden .brain-stats',
    ),
)
check('the eye button state is remembered', 'localStorage.setItem(STORAGE_KEY' in BRAIN_VIEW)

# On-screen keyboard: the composer sits right on the keyboard, with no Home-bar margin once that
# bar is under the keyboard. mobile-chat.js sets a class from visualViewport and the CSS uses it.
check(
    'mobile-chat measures visualViewport and sets the kb-open class',
    all_in(MOBILE_CHAT, 'visualViewport', "'kb-open'", '--vv-h'),
)
check(
    'with the keyboard open the chat frame follows the visible area',
    all_in(CSS, 'body.kb-open .hud {', 'var(--vv-h', 'body.kb-open .cview {'),
)
# Every bottom margin also keeps the height of the row under the composer card (--cp-under-h).
check(
    'with the keyboard open the composer drops the safe-area margin',
    'body.kb-open .hud-voice { margin-bottom: calc(6px + var(--cp-under-h, 0px)); }' in CSS,
)

# In the iPhone home-screen app, 100dvh can disagree with the visible area while nobody types (top
# cut off, extra space at the bottom). At rest the chat frame takes exactly the visualViewport
# height, with no offset added, and when the keyboard goes down the page scrolls back to the top.
sync_match = re.search(
    r'function syncKeyboard\(\) \{([\s\S]*?)\n\t\t\}\n\t\tfunction scheduleKeyboardSync',
    MOBILE_CHAT,
)
sync_body = sync_match.group(1) if sync_match else ''
check(
    'at rest the chat frame uses the visible height (--app-h)',
    all_in(
        sync_body,
        "rootStyle.setProperty('--app-h', px(viewport.height));",
        'phone.matches && !typing',
    ),
)
check(
    '--app-h is only the height, with no offsetTop or pageTop added',
    sync_body.count('--app-h') >= 1
    and 'viewport.offsetTop' not in sync_body.split("'--app-h'")[1].split('wasTyping = typing')[0],
)
check(
    'when the keyboard has just gone down and the page slid, it scrolls back to the top',
    'if (wasTyping && pageSlid()) window.scrollTo(0, 0);' in sync_body,
)
check(
    'the phone main frame follows --app-h, falling back to 100dvh',
    CSS.count('height: 100vh; height: var(--app-h, 100dvh);') == 2,
)

# A see-through status bar lets the page draw under the clock, and iOS 26/27 blurs that band in a
# home-screen app whatever the CSS does (the fixed opaque header did not help). A solid "default"
# bar puts the page below it, so nothing is left to blur. Do not bring black-translucent back.
index_without_comments = re.sub(r'<!--[\s\S]*?-->', '', INDEX)
check(
    'iOS status bar is solid (default), so iOS 26/27 has no page under it to blur',
    'name="apple-mobile-web-app-status-bar-style" content="default"' in INDEX
    and 'black-translucent' not in index_without_comments,
)
check(
    'the admin pages do not stack two bottom margins under the composer',
    '.cview .hud-voice { margin-bottom: var(--cp-under-h, 0px); }' in CSS,
)
check(
    'the phone keeps the safe area plus the room of the row under the card',
    'margin: 5px 8px calc(max(7px, env(safe-area-inset-bottom, 0px)) + var(--cp-under-h, 0px));'
    in CSS,
)
check('Android resizes the page for the keyboard', 'interactive-widget=resizes-content' in INDEX)
coding_menu = css_block(r'\.cd-menu \{[^}]*\}')
check(
    'the Coding chip menu has a solid background, not a see-through overlay',
    coding_menu is not None
    and 'var(--surface-1)' not in coding_menu
    and 'var(--bg2)' in coding_menu,
)

# .hud must NOT be fixed while the keyboard is open: fixed creates a new stacking context and
# pushes the model picker (a child of the header) under .cview, stuck behind the chat frame.
keyboard_hud = css_block(r'body\.kb-open \.hud \{[^}]*\}')
check(
    'with the keyboard open the main frame creates no stacking context (not fixed)',
    keyboard_hud is not None
    and 'position: fixed' not in keyboard_hud
    and 'position: relative' in keyboard_hud,
)
check(
    'the model picker does not pop the keyboard on a touch screen',
    all_in(PICKER, 'pointer: coarse', 'isTouchScreen()'),
)
check(
    'the model picker opens at once, without waiting for the network',
    all_in(PICKER, 'noWait: true', 'listOptions.cho'),
)
check(
    'tapping the open provider again folds its list',
    "openProvider = openProvider === pid ? '' : pid;" in PICKER,
)

if failures:
    raise SystemExit(f'\nFAIL - test_mobile_layout: {len(failures)} lỗi')
print('\nOK - test_mobile_layout: tất cả pass')
