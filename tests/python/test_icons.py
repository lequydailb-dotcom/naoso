"""Lucide icon set: stop invisible icons, and stop emoji from creeping back into the UI.

Every problem guarded here is the kind nobody spots by reading a code review:

1. A mistyped icon name: ic() returns a question mark and only warns in the console. That slips
   through easily on a real machine, so every name used in the source is checked against the
   vendored icon set.

2. Emoji coming back. The dashboard dropped emoji so icons follow the LIGHT/DARK theme colour
   and render the same on every machine. One quick "warning ..." with an emoji undoes that, so
   the source is scanned directly.

3. Putting icon markup into .textContent. An emoji survives textContent, but an icon is an
   <svg> tag, so the user reads raw markup on screen. This trap belongs to the migration:
   content switched to icons while the assignment stayed textContent instead of innerHTML. Hard
   for a reviewer to see, so a test scans for it.

4. Binding an icon value with Alpine's x-text. Same trap as (3), reached through HTML: x-text
   writes textContent, so the icon (an <svg> string or an icon NAME such as "brain") shows up as
   words in the title. That was the fourth leak of the migration: page titles read
   "brain Tự học" and "bot Agents" instead of drawing the icon. Icons in Alpine templates must
   bind with x-html (wrap icon names in ic()).
"""

import bisect
import json
import re

from _paths import ROOT  # noqa: E402,F401

DASH = ROOT / 'dashboard'
MANIFEST = json.loads((DASH / 'icons.manifest.json').read_text(encoding='utf-8'))
VENDOR = (DASH / 'vendor' / 'lucide-icons.js').read_text(encoding='utf-8')
VENDOR_CSS = (DASH / 'vendor' / 'lucide-icons.css').read_text(encoding='utf-8')
ICONS_JS = (DASH / 'icons.js').read_text(encoding='utf-8')
INDEX = (DASH / 'index.html').read_text(encoding='utf-8')
STYLE = (DASH / 'style.css').read_text(encoding='utf-8')

failures = []


def expect(name: str, condition: bool) -> None:
    print(('PASS: ' if condition else 'FAIL: ') + name)
    if not condition:
        failures.append(name)


# Files that make up the app UI. vendor/ is third-party code; docs/ and voice-test.html are
# standalone pages, not part of the Naota interface.
SCAN = sorted(p for p in DASH.glob('*.js')) + [INDEX and DASH / 'index.html']
SCAN += [DASH / 'style.css', DASH / 'console.css']
SCAN = [p for p in SCAN if p.is_file() and p.name != 'icons.js']

VARIATION_SELECTOR = '\ufe0f'
# Colour emoji plus symbols that act as icons. Plain arrows are left out on purpose: they appear
# in sentences ("Hostinger -> App terminal") and as list bullets.
EMOJI = re.compile(
    '['
    '\U0001f300-\U0001faff'  # colour emoji
    '\u2600-\u27bf'  # miscellaneous symbols and dingbats
    '\u2b00-\u2bff'  # supplemental arrows and shapes
    '\u2300-\u23ff'  # technical symbols
    '\ufe0f'  # colour variation selector
    ']'
)

# Exceptions, each with its reason. Keep this list SHORT: every entry is a spot where the UI
# renders differently from machine to machine.
#
# Only one kind of reason is accepted: the character is DATA FORMAT, not an icon.
# task-suggest.js writes these marks straight into .md files using the Obsidian Tasks syntax;
# change them and Obsidian can no longer read the file and test_dataview_tasks.py fails. The
# DISPLAY side of that same table already uses Lucide icons (the menuIcon field). The two are
# kept apart by design.
TASK_MARKS = (
    '\U0001f4c5',  # due date
    '\u23f3',  # scheduled date
    '\U0001f6eb',  # start date
    '\u23eb',  # high priority
    '\U0001f53c',  # medium priority
    '\U0001f53d',  # low priority
)
# The second reason, in the same "data, not icon" spirit: the six reactions of team chat (spec
# team-chat-design section 14, extended to private chat in T2). These six emoji were settled as
# the VALUE a user picks and are stored as they are; swapping them for icons changes the product.
# Only these six, and only inside the EMOJI table of reactions.js (the module shared by group and
# private chat, contract team-chat-t2-contract section 6). Section 5b below checks all six are
# still there and nowhere else. Every other file, teams.js included, stays emoji free.
REACTION_GLYPHS = (
    '\U0001f44d',  # like
    '\u2764',  # love
    VARIATION_SELECTOR,  # the selector that follows the heart
    '\U0001f602',  # haha
    '\U0001f62e',  # wow
    '\U0001f622',  # sad
    '\U0001f621',  # angry
)
ALLOW = {('task-suggest.js', glyph) for glyph in TASK_MARKS} | {
    ('reactions.js', glyph) for glyph in REACTION_GLYPHS
}
REACTION_EMOJI = [
    '\U0001f44d',
    '\u2764' + VARIATION_SELECTOR,
    '\U0001f602',
    '\U0001f62e',
    '\U0001f622',
    '\U0001f621',
]


# Strings produced by the icon layer: ic(...), Icons.msg/warn/ok, and the *_ICON constants built
# at the top of console.js. All of them are HTML.
ICON_EXPR = re.compile(r'\bic\(|\bIcons\.(?:msg|warn|ok)\(|\b[A-Z][A-Z0-9_]*_ICON\b')
ASSIGN_TEXT = re.compile(r'\.textContent\s*\+?=\s*')
# Spaces are required around "=" so HTML attributes inside strings (rel="noopener"), which are
# always written without spaces, are not picked up as assignments.
ASSIGN_ANY = re.compile(r'\b([A-Za-z_$][\w$]*)\s\+?=\s[^=]')
BARE_VAR = re.compile(r'^([A-Za-z_$][\w$]*)$')
IDENTIFIER = re.compile(r'[A-Za-z_$][\w$]*')
CLOSING = {'[': ']', '(': ')', '{': '}'}

# Array destructuring right in a callback parameter: BTNS.forEach(([label, title]) => ...).
# The "(" of .forEach is captured so the callback BODY can be bounded: names like label/title are
# reused all over a file and only count as icons inside that one loop. Not covered yet:
# for (const [label] of BTNS), which no file uses today.
DESTRUCTURING_LOOP = (
    r'\.(?:forEach|map|flatMap|filter|some|every)\s*(\()\s*(?:async\s*)?\(?\s*\[([^\]]*)\]'
)

# The two declaration styles the dashboard uses. Group 2 is the "(" opening the parameters.
FUNCTION_DECLARATIONS = [
    re.compile(r'\bfunction\s+([A-Za-z_$][\w$]*)\s*(\()'),
    re.compile(r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\s*)?(\()'),
]

# Sinks that only accept PLAIN TEXT, and break HTML in two different ways:
#   .textContent    -> the <svg> tag is printed on screen as is.
#   escape/render   -> markdownToHtml, escapeHtml, esc... escape the angle brackets, so the icon
#                      turns into text too, AND text that was already escaped is escaped twice
#                      (the user reads "&quot;" in the middle of a log line).
ESCAPING_CALL = re.compile(
    r'\b(?:markdownToHtml|mdToHtml|escapeHtml|esc|escapeAttr)\s*\(\s*([A-Za-z_$][\w$]*)'
)


def scan_chars(text, start=0):
    """Walk `text` from `start`, yielding (index, char, is_code).

    is_code is False for anything inside a string literal (quotes, escapes and contents), so
    callers can count brackets and commas without being fooled by strings.
    """
    quote = ''
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            # The character after a backslash belongs to the string; without this, \" would
            # look like the end of the string.
            escaped = False
            yield index, char, False
        elif quote:
            if char == '\\':
                escaped = True
            elif char == quote:
                quote = ''
            yield index, char, False
        elif char in '"\'`':
            quote = char
            yield index, char, False
        else:
            yield index, char, True


def statement_from(lines, index, start):
    """The statement starting at column `start` of line `index`, joining up to 3 more lines."""
    statement = lines[index][start:]
    for following in lines[index + 1 : index + 4]:
        if ';' in statement:
            break
        statement += ' ' + following
    return statement.split(';')[0]


def balanced_block(source, open_at):
    """Cut the bracket-balanced block opening at source[open_at] ([, ( or {).

    Brackets inside strings are ignored, because the real button table has a line like
    wrapTa("[", "](" + u + ")"); a naive count stops in the middle of that table.
    Returns (block text, index just after the closing bracket).
    """
    opener = source[open_at]
    closer = CLOSING[opener]
    depth = 0
    for index, char, is_code in scan_chars(source, open_at):
        if not is_code:
            continue
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return source[open_at : index + 1], index + 1
    return source[open_at:], len(source)


def line_of(line_starts, offset):
    """Character offset -> zero-based line number."""
    return bisect.bisect_right(line_starts, offset) - 1


def call_arguments(source, open_at):
    """Split the argument list of a call whose "(" sits at `open_at`.

    Only top-level commas split, so ic("check", {cls: "ic-ok"}) counts as two arguments and the
    object literal is not torn apart.
    """
    inner = balanced_block(source, open_at)[0][1:-1]
    arguments = []
    depth = 0
    current = ''
    for _, char, is_code in scan_chars(inner):
        if is_code:
            if char in '([{':
                depth += 1
            elif char in ')]}':
                depth -= 1
            if char == ',' and depth == 0:
                arguments.append(current)
                current = ''
                continue
        current += char
    if current.strip():
        arguments.append(current)
    return arguments


def plain_text_sinks(text):
    """Functions that pass one of their parameters into a PLAIN TEXT sink -> {name: param index}.

    Calling such a function with an icon string prints the icon as text, and the assignment sits
    in another file or hundreds of lines away, so reading the code rarely reveals it. Two real
    leaks went this way: showActivity() (textContent) and appendNaotaMessage() (markdownToHtml).
    """
    sinks = {}
    for declaration in FUNCTION_DECLARATIONS:
        for match in declaration.finditer(text):
            params_open = match.start(2)
            parameters = [
                names[0]
                for names in (IDENTIFIER.findall(arg) for arg in call_arguments(text, params_open))
                if names
            ]
            if not parameters:
                continue
            params_end = balanced_block(text, params_open)[1]
            body_open = text.find('{', params_end)
            # The body must follow right away, or this is some other brace.
            if body_open < 0 or body_open - params_end > 12:
                continue
            body = balanced_block(text, body_open)[0]
            for assignment in ASSIGN_TEXT.finditer(body):
                # A bare variable is not required: code often reads `= html || "Đang xử lý..."`.
                # Being loose here causes no false alarm, because a real call passing an icon
                # string into that very parameter is still required below.
                expression = body[assignment.end() :].split(';')[0].split('\n')[0]
                used = set(IDENTIFIER.findall(expression))
                for parameter in parameters:
                    if parameter in used:
                        sinks[match.group(1)] = parameters.index(parameter)
                        break
            for escaping in ESCAPING_CALL.finditer(body):
                if escaping.group(1) in parameters:
                    sinks[match.group(1)] = parameters.index(escaping.group(1))
                    break
    return sinks


def line_starts_of(lines):
    starts = [0]
    offset = 0
    for line in lines:
        offset += len(line) + 1
        starts.append(offset)
    return starts


def scan_text_content():
    """Find places where icon HTML reaches .textContent (it must be .innerHTML).

    Four ways in, all covered:
    - The icon sits right in the assignment. Scanned per STATEMENT, not per line, since many
      ternaries span 3 lines with the icon below the "=".
    - The icon is built into a VARIABLE first and assigned later (`line = ic(...)` ... then
      `st.textContent = line`). This is exactly the leak on the Telegram card.
    - The icon lives in a DATA TABLE that is destructured into variables (`const BTNS =
      [[ic(..), ...]]` then `BTNS.forEach(([label]) => b.textContent = label)`). That was the
      real leak in the .md editor toolbar: button labels became <svg> strings while the
      assignment stayed textContent, so markup showed up in the toolbar. Destructured names only
      count INSIDE that callback, because label/title are common names used elsewhere with plain
      text.
    - The icon goes through a PARAMETER of a helper that writes textContent (for example
      `showActivity(ic(..) + " Nhận data")` in app.js, with the assignment 300 lines away). That
      is the activity chip in the chat: every turn printed an <svg> block mid-screen.

    Not covered: a plain-text helper called from ANOTHER file. Files are scanned one at a time,
    so cross-file calls have to be kept in mind by hand.
    """
    hits = []
    for path in SCAN:
        if path.suffix != '.js':
            continue
        text = path.read_text(encoding='utf-8')
        lines = text.splitlines()
        line_starts = line_starts_of(lines)

        # Pass 1: variables that were ever assigned an icon string.
        icon_vars = set()
        for index, line in enumerate(lines):
            for match in ASSIGN_ANY.finditer(line):
                if ICON_EXPR.search(statement_from(lines, index, match.end() - 1)):
                    icon_vars.add(match.group(1))

        # Pass 1b: tables holding icons -> names destructured from them, valid inside the loop.
        loop_zones = []  # (first line, last line, {names})
        for table_decl in re.finditer(r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\[', text):
            table, _ = balanced_block(text, table_decl.end() - 1)
            if not ICON_EXPR.search(table):
                continue
            for loop in re.finditer(re.escape(table_decl.group(1)) + DESTRUCTURING_LOOP, text):
                _, loop_end = balanced_block(text, loop.start(1))
                loop_zones.append(
                    (
                        line_of(line_starts, loop.start(1)),
                        line_of(line_starts, loop_end - 1),
                        set(IDENTIFIER.findall(loop.group(2))),
                    )
                )

        # Pass 2: textContent assignments fed an icon directly or through the names above.
        for index, line in enumerate(lines):
            match = ASSIGN_TEXT.search(line)
            if not match:
                continue
            statement = statement_from(lines, index, match.end())
            bare = BARE_VAR.match(statement.strip())
            name = bare.group(1) if bare else None
            from_table = name and any(
                first <= index <= last and name in names for first, last, names in loop_zones
            )
            if ICON_EXPR.search(statement) or (name and name in icon_vars) or from_table:
                hits.append((path.name, index + 1, line.strip()[:90]))

        # Pass 3: helpers that pass a parameter into a plain text sink -> check every call.
        for function_name, position in plain_text_sinks(text).items():
            pattern = r'(?<![.\w$])' + re.escape(function_name) + r'\s*(\()'
            for call in re.finditer(pattern, text):
                if re.search(r'\bfunction\s+$', text[: call.start()]):
                    continue  # the declaration itself
                arguments = call_arguments(text, call.start(1))
                if len(arguments) > position and ICON_EXPR.search(arguments[position]):
                    line_number = line_of(line_starts, call.start())
                    hits.append((path.name, line_number + 1, lines[line_number].strip()[:90]))
    return hits


def numbered_lines(path):
    return enumerate(path.read_text(encoding='utf-8').splitlines(), 1)


def scan_x_text_icon():
    """Find x-text bindings whose expression touches an icon value (they must be x-html).

    x-text writes textContent, so binding meta.icon / it.icon / collapseIcon... shows the icon as
    TEXT: an <svg> string prints its markup, and a name like "brain" prints that word in the
    page title, which is the bug that reached cview-title. Both index.html and the .js files
    (Alpine templates built from strings) are scanned.
    """
    hits = []
    for path in SCAN:
        for line_number, line in numbered_lines(path):
            for binding in re.finditer(r'x-text="([^"]*)"', line):
                if re.search(r'icon', binding.group(1), re.I):
                    hits.append((path.name, line_number, line.strip()[:90]))
    return hits


def scan_emoji():
    hits = []
    for path in SCAN:
        for line_number, line in numbered_lines(path):
            for glyph in EMOJI.findall(line):
                if (path.name, glyph) not in ALLOW:
                    hits.append((path.name, line_number, glyph, line.strip()[:70]))
    return hits


# -- 1. The vendored icon set matches the manifest --
wanted = sorted({name for group in MANIFEST['groups'].values() for name in group})
have = sorted(set(re.findall(r'^\s*"([a-z0-9-]+)":\s*"', VENDOR, re.M)))

expect(f'the manifest lists icons ({len(wanted)} names)', len(wanted) > 50)
expect('vendor holds every icon in the manifest', set(wanted) <= set(have))
expect('vendor holds no icon beyond the manifest', set(have) <= set(wanted))
expect('vendor says it is a generated file', 'FILE TỰ SINH' in VENDOR)
expect('vendor names its source and licence', 'lucide-static' in VENDOR and 'ISC' in VENDOR)

# -- 2. Every icon name used in the source exists --
NAME_USES = (
    r'\bic\(\s*["\']([a-z0-9-]+)["\']',
    r'\bmsg\(\s*["\']([a-z0-9-]+)["\']',
    r'data-ic=["\']([a-z0-9-]+)["\']',
)
consumed = set()
for path in SCAN:
    source = path.read_text(encoding='utf-8')
    for pattern in NAME_USES:
        consumed |= set(re.findall(pattern, source))

unknown = sorted(consumed - set(have))
expect(f'every icon name used in the source is vendored ({len(consumed)} names used)', not unknown)
if unknown:
    print('      names that do not exist: ' + ', '.join(unknown))

# -- 3. The API layer --
expect('icons.js exposes ic globally', 'window.ic = ic' in ICONS_JS)
expect(
    'icons.js has Icons.msg to escape text from the server',
    'function msg(' in ICONS_JS and 'esc(text)' in ICONS_JS,
)
expect(
    'icons.js has render() to replace data-ic in static HTML',
    'function render(' in ICONS_JS and '[data-ic]' in ICONS_JS,
)
expect(
    'a missing icon warns in the console instead of failing silently', 'console.warn' in ICONS_JS
)
expect('icons are hidden from screen readers by default', 'aria-hidden="true"' in ICONS_JS)
expect('icons use currentColor to follow the theme', 'stroke="currentColor"' in ICONS_JS)

# -- 4. Load order in index.html --
pos_vendor = INDEX.find('vendor/lucide-icons.js')
pos_api = INDEX.find('static/icons.js')
pos_theme = INDEX.find('static/theme.js')
expect('index.html loads the icon set', pos_vendor > 0 and pos_api > 0)
expect('icon data loads before the API layer', 0 < pos_vendor < pos_api)
expect('the icon set loads before every file that uses it', 0 < pos_api < pos_theme)

# -- 5. Icon CSS --
expect('style.css has the .ic class', '.ic {' in STYLE)
expect(
    'icons scale with the font size, not fixed px',
    'width: 1em;' in STYLE and 'height: 1em;' in STYLE,
)
expect('icons sit on the text baseline', 'vertical-align: -0.14em;' in STYLE)
expect('there is a solid fill class for status lights', '.ic-fill { fill: currentColor; }' in STYLE)
expect(
    'spinning icons respect prefers-reduced-motion',
    'prefers-reduced-motion' in STYLE and '.ic-spin { animation: none; }' in STYLE,
)

# -- 5b. Icons only CSS can reach (content of ::before) --
# An <svg> tag cannot go into content:, so a mask plus a data-URI variable is used instead.
css_declared = set(re.findall(r'--ic-([a-z0-9-]+):', VENDOR_CSS))
# console.js also injects CSS at runtime and uses these variables, so scan every source file.
css_consumed = set()
for path in SCAN:
    css_consumed |= set(re.findall(r'var\(--ic-([a-z0-9-]+)\)', path.read_text(encoding='utf-8')))
expect('the CSS variable file is generated', 'FILE TỰ SINH' in VENDOR_CSS and css_declared)
expect(
    f'every --ic-* variable used in the source exists ({len(css_consumed)} used)',
    css_consumed <= css_declared,
)
if css_consumed - css_declared:
    print('      missing variables: ' + ', '.join(sorted(css_consumed - css_declared)))
expect(
    'the mask keeps currentColor instead of a fixed colour',
    'background-color: currentColor;' in STYLE,
)
expect(
    'mask has the -webkit- prefix too (Safari)',
    '-webkit-mask' in STYLE and STYLE.count('-webkit-mask') >= 2,
)
pos_vendor_css = INDEX.find('vendor/lucide-icons.css')
pos_style = INDEX.find('static/style.css')
expect(
    'the CSS variables load BEFORE style.css (which refers to them)',
    0 < pos_vendor_css < pos_style,
)

# -- 5b. The six reactions (group and private chat) are all there, only in reactions.js EMOJI --
REACT_JS = (DASH / 'reactions.js').read_text(encoding='utf-8')
reaction_table = re.search(r'var EMOJI = \[(.*?)\];', REACT_JS, re.S)
expect(
    'reactions.js keeps all six functional reactions (the emoji ban must not remove them)',
    bool(reaction_table) and all(emoji in reaction_table.group(1) for emoji in REACTION_EMOJI),
)
outside_table = REACT_JS.replace(reaction_table.group(0), '') if reaction_table else REACT_JS
stray_lines = [
    line
    for line in outside_table.splitlines()
    if any(emoji.rstrip(VARIATION_SELECTOR) in line for emoji in REACTION_EMOJI)
]
expect(
    'reaction emoji appear only in the EMOJI table, never as decoration elsewhere',
    not stray_lines,
)
for line in stray_lines:
    print('      ' + line.strip()[:90])
other_allowed_files = sorted(
    {name for name, glyph in ALLOW if glyph in ''.join(REACTION_EMOJI)} - {'reactions.js'}
)
expect(
    'the six-reaction exception covers only reactions.js (teams.js, app.js, mobile-chat.js use '
    'the module and hold no emoji themselves)',
    not other_allowed_files,
)
for name in other_allowed_files:
    print('      ' + name)

# -- 6. Emoji must not creep back --
emoji_hits = scan_emoji()
expect(f'no emoji left in the dashboard UI (found {len(emoji_hits)})', not emoji_hits)
if emoji_hits:
    hits_by_file = {}
    for filename, line_number, glyph, snippet in emoji_hits:
        hits_by_file.setdefault(filename, []).append((line_number, glyph, snippet))
    for filename in sorted(hits_by_file, key=lambda name: -len(hits_by_file[name])):
        file_hits = hits_by_file[filename]
        print(f'      {filename}: {len(file_hits)} places')
        for line_number, glyph, snippet in file_hits[:4]:
            print(f'        {line_number}: {glyph} | {snippet}')
        if len(file_hits) > 4:
            print(f'        ... {len(file_hits) - 4} more')

# -- 7. No icon HTML in places that only take plain text --
text_hits = scan_text_content()
expect(
    f'no icon <svg> goes into a plain text sink (found {len(text_hits)})',
    not text_hits,
)
for filename, line_number, snippet in text_hits:
    print(
        f'      {filename}:{line_number} - build it with .innerHTML, or for an escape/markdown '
        f'render helper attach the icon separately instead of passing it in | {snippet}'
    )

# -- 8. No icon values bound with x-text (Alpine) --
binding_hits = scan_x_text_icon()
expect(
    f'no icon bound with x-text, it must be x-html (found {len(binding_hits)})', not binding_hits
)
for filename, line_number, snippet in binding_hits:
    print(
        f'      {filename}:{line_number} - switch to x-html (wrap icon names in ic()) | {snippet}'
    )

if failures:
    raise SystemExit(f'\nFAIL - test_icons: {len(failures)} failed')
print('\nOK - test_icons: all pass')
