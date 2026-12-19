"""Regression: the interface must switch cleanly between the dark and the light theme.

Two real bugs, both from the same root cause, a hard-coded value where a token belonged:

1. The CSS injected at runtime for the Chat tab (`_injectChatCss` in console.js) hard-coded
   `rgba(24,24,34,.6)` as the composer background. On the dark theme it passed unnoticed; on the
   light theme it showed up as a dark grey band across the white page.

2. Five secondary buttons on the Models page carried `style="background:transparent"` on the tag.
   An inline style beats every `:hover` rule, so hovering only half worked: the background stayed
   transparent while the text switched to `var(--on-accent)`, a colour meant for text sitting ON a
   solid orange fill. On the dark theme `--on-accent` is near black on a dark background, on the
   light theme it is white on white: either way the label disappears.

Run with `.venv/Scripts/python.exe tests/python/test_theme_tokens.py`.
"""

import re

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path

DASHBOARD = ROOT / 'dashboard'
CONSOLE_JS = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
CONSOLE_CSS = (DASHBOARD / 'console.css').read_text(encoding='utf-8')
STYLE = (DASHBOARD / 'style.css').read_text(encoding='utf-8')
COMMENT = re.compile(r'/\*[\s\S]*?\*/')
FULLY_CLEAR = re.compile(r'rgba?\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)')

fails = []


def check(name: str, condition: bool) -> None:
    print(('PASS: ' if condition else 'FAIL: ') + name)
    if not condition:
        fails.append(name)


def strip_comments(css: str) -> str:
    # A comment may quote an old value to explain why it was wrong; that is not a live colour.
    return COMMENT.sub('', css)


def chat_tab_css_cases():
    """1. The CSS block the Chat tab injects at runtime."""
    found = re.search(r'function _injectChatCss\(\)[\s\S]*?const \w+ = `([\s\S]*?)`;', CONSOLE_JS)
    check('tìm được khối cp-css trong console.js', found is not None)
    injected = found.group(1) if found else ''
    # A hard-coded colour (#abc, #aabbcc, rgb(), rgba()) does not follow the theme. This block may
    # only use var(--...) or a fully transparent colour.
    hard_coded = [
        colour
        for colour in re.findall(r'#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)', strip_comments(injected))
        if not FULLY_CLEAR.fullmatch(colour)
    ]
    check(f'cp-css không gõ cứng màu (còn: {hard_coded})', not hard_coded)
    check(
        'khung nhập ở tab Trò chuyện dùng đúng nền của thanh nhập màn Naota',
        '.chatpage-slot .hud-voice{ background:var(--bg2);' in injected,
    )
    # The owner approved a rounder composer (18px -> 24px).
    check(
        'the Chat page composer has the same corners as the original (24px)',
        re.search(r'\.chatpage-slot \.hud-voice\{[^}]*border-radius:24px', injected) is not None,
    )
    # Both places that host the chat must look the same, or a theme switch exposes the mismatch.
    # There used to be three: the cockpit, the Chat tab and a "zoom" overlay. The overlay is gone;
    # zooming now moves to the Chat tab (see tests/js/test_chat_zoom_sang_trang.js).
    cockpit = r'\.hud-voice \{[^}]*border-radius: 24px;[^}]*background: var\(--bg2\)'
    check(
        'the cockpit composer is still --bg2 with 24px corners',
        re.search(cockpit, STYLE) is not None,
    )
    check('không còn bộ mặt thứ ba đi lạc (lớp nổi đã bỏ)', '.chat-stage-body' not in STYLE)


def button_cases():
    """2. Buttons: an inline style must not block the hover effect.

    An inline `background` beats `:hover`, so the button keeps its old fill while the text still
    changes colour on hover, and the label vanishes. Secondary buttons must use the .ghost class,
    which has its own hover rule. Only <button> tags are scanned: a div or iframe with an inline
    background has no hover, so it is harmless.
    """
    inline_bg = re.findall(r'<button[^>]*style="[^"]*background\s*:[^"]*"', CONSOLE_JS)
    check(f'không nút nào gõ background inline (còn: {inline_bg})', not inline_bg)
    check(
        'class .ghost có rule hover riêng, đủ đè lên .gcard-btn:hover',
        '.gcard-btn.ghost:hover' in CONSOLE_CSS,
    )
    resting = re.search(r'\.gcard-btn\.ghost \{[^}]*color: var\(--text2\)', CONSOLE_CSS)
    hovered = re.search(r'\.gcard-btn\.ghost:hover \{[^}]*color: var\(--text\)', CONSOLE_CSS)
    check(
        'class .ghost để chữ ở màu đọc được, không mượn --on-accent',
        resting is not None and hovered is not None,
    )
    # The buttons that had the bug: pin them to the .ghost path.
    button_lines = [line for line in CONSOLE_JS.splitlines() if '<button' in line]
    for marker in (
        'data-oauth-browser="1"',
        'data-oauth-disc="1"',
        'id="cliLogout"',
        'id="cliRecheck"',
    ):
        line = next((candidate for candidate in button_lines if marker in candidate), '')
        check(f'nút {marker} dùng class ghost', 'gcard-btn ghost' in line)
    check(
        'nút "Ngắt" của provider dùng key cũng dùng class ghost',
        'class="gcard-btn ghost" data-disc=' in CONSOLE_JS,
    )
    # A disabled button must not turn orange on hover: the text changes colour while the opacity
    # is lowered, and it becomes unreadable.
    check('nút disabled giữ nguyên bộ mặt khi rê chuột', '.gcard-btn:disabled:hover' in CONSOLE_CSS)


def declared_token_cases():
    """3. Every token used must EXIST in the palette.

    The real bug ("the permission label looks faded"): the Full access chip used
    `color: var(--warn)`, but the palette only defines --warn-ink, --warn-line and --warn-wash, no
    bare --warn. A browser that cannot resolve a value DROPS the whole declaration, so the most
    dangerous chip looked exactly like an ordinary one, failing silently with no error. The same
    went for `var(--danger)`.

    The scan covers the Coding page and the folder picker (code written by the team that made
    this bug). The wider CSS still has a few undeclared tokens, but most carry a fallback
    `var(--x, #abc)` and still render; cleaning those up is separate work.
    """
    declared = set(re.findall(r'(--[a-zA-Z0-9_-]+)\s*:', STYLE + CONSOLE_CSS))
    all_rules = strip_comments(CONSOLE_CSS + STYLE)
    for area, rule_pattern in (
        ('chip trang Coding', r'\.cd-[a-z-]+[^{}]*\{[^}]*\}'),
        ('hộp chọn thư mục', r'\.(?:fm|fp)-[a-z-]+[^{}]*\{[^}]*\}'),
    ):
        used = set()
        for rule in re.findall(rule_pattern, all_rules):
            # var() with a fallback (var(--x, #abc)) is skipped: a missing token still renders.
            used.update(re.findall(r'var\((--[a-zA-Z0-9_-]+)\s*\)', rule))
        missing = sorted(used - declared)
        check(f'{area}: mọi token màu đều có thật trong bảng màu (thiếu: {missing})', not missing)
        check(f'{area}: vòng quét THẬT SỰ thấy token (regex chưa hỏng)', len(used) > 5)


def alpha_below_one(alpha: str) -> bool:
    """An alpha written as 0.97, .97 or 97%. Anything that is not a plain number (var(), calc())
    counts as see-through: the check cannot prove it solid, so it fails loudly rather than passing
    quietly."""
    text = alpha.strip()
    try:
        value = float(text[:-1]) / 100 if text.endswith('%') else float(text)
    except ValueError:
        return True
    return value < 1


def see_through(value: str) -> bool:
    colour = value.strip().lower()
    if colour == 'transparent':
        return True
    if colour.startswith('color-mix('):
        # Mixing with transparent lets the page show through.
        return 'transparent' in colour
    func = re.match(r'(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(([^)]*)\)', colour)
    if func:
        args = func.group(1)
        if '/' in args:  # modern syntax: rgb(10 14 26 / .97)
            return alpha_below_one(args.split('/', 1)[1])
        channels = [part.strip() for part in args.split(',') if part.strip()]
        return len(channels) == 4 and alpha_below_one(channels[3])
    if re.fullmatch(r'#[0-9a-f]{8}', colour):
        return colour[-2:] != 'ff'
    if re.fullmatch(r'#[0-9a-f]{4}', colour):
        return colour[-1] != 'f'
    return False


def solid_panel_cases():
    """--panel-solid on the dark theme was rgba(..., 0.97), so the page underneath showed through
    every popup, drawer and bottom sheet. A "solid" panel must be solid on BOTH themes: no
    rgba/hsla with alpha under 1, no #RGBA/#RRGGBBAA short of full, no `transparent`."""
    solid_values = re.findall(r'--panel-solid:\s*([^;]+);', strip_comments(STYLE))
    check(
        f'--panel-solid is declared on the dark and the light theme (found {len(solid_values)})',
        len(solid_values) >= 2,
    )
    check(
        f'--panel-solid is really solid on every theme (values: {solid_values})',
        bool(solid_values) and not any(see_through(v) for v in solid_values),
    )
    clear_samples = (
        'rgba(10, 14, 26, 0.97)',
        'rgb(10 14 26 / .97)',
        'rgba(10 14 26 / 97%)',
        'hsl(225 44% 7% / 0.9)',
        'color-mix(in srgb, #0a0e1a 97%, transparent)',
        'rgba(10, 14, 26, var(--a))',
        '#0a0e1a7f',
        '#0a08',
        'transparent',
    )
    solid_samples = (
        '#0a0e1a',
        '#ffffff',
        '#0a0e1aff',
        '#fff',
        'rgb(10, 14, 26)',
        'rgb(10 14 26 / 1)',
        'rgba(10, 14, 26, 100%)',
        'color-mix(in srgb, #0a0e1a 90%, #ffffff)',
    )
    check(
        'CANARY: the opacity check catches every way of writing a see-through colour and lets solid ones pass',
        all(see_through(s) for s in clear_samples)
        and not any(see_through(s) for s in solid_samples),
    )


chat_tab_css_cases()
button_cases()
declared_token_cases()
solid_panel_cases()

if fails:
    raise SystemExit(f'\nFAIL - test_theme_tokens: {len(fails)} lỗi')
print('\nOK - test_theme_tokens: tất cả pass')
