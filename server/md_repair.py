"""Repair .md notes damaged by the old WYSIWYG save round trip.

Older builds opened a note in the visual editor and saved it through

    markdown --mdToHtml--> HTML --turndown--> markdown

That trip leaked in two places, and each leak leaves a mark no human writes by hand:

1. The `---...---` frontmatter was read as a horizontal rule, written back as `* * *`, and the
   metadata lines collapsed into a paragraph with two trailing spaces per line. The note lost its
   frontmatter, so Naota, dataview and Obsidian all misread it from then on.

2. Turndown escapes a leading `1.` as `1\\.`; the old mdToHtml did not understand the escape, so
   the next save escaped the backslash itself: `1\\\\.`, then `1\\\\\\.`, one layer per edit.

Current builds close both leaks; this module cleans up the files already hurt.

Ground rule: change only what that bug alone could have produced.
- A `* * *` block at the very TOP whose lines all look like YAML is a broken frontmatter for sure.
  (A `---` at the top is a healthy frontmatter and stays untouched.)
- TWO or more backslashes before a punctuation mark only come from the escaping loop. A SINGLE one
  (`\\.`) is left alone: someone may have typed it on purpose and every markdown reader shows it
  correctly.

Pure functions, no I/O and no dependencies, so tests call them directly."""

import re

# Rules turndown writes. Dash rules (`---`, `- - -`) are deliberately NOT matched: at the top of a
# note `---` is an intact frontmatter, and mistaking it would wreck a good file.
_RULE_RE = re.compile(r'^[ \t]*(?:\*[ \t]*){3,}$|^[ \t]*_{3,}[ \t]*$|^[ \t]*(?:_[ \t]){2,}_[ \t]*$')

# A YAML-looking line: `key: value`, or a list item (turndown turns `- x` into `\- x`).
_YAML_LINE_RE = re.compile(r'^[ \t]*(?:\\?[-*][ \t]+\S.*|[A-Za-z_][\w .\-/]*[ \t]*:.*)$')

# Punctuation turndown escapes; two or more backslashes in front of one is the bug's footprint.
_PILED_ESCAPES_RE = re.compile(r'\\{2,}([.\-+#>*_`\[\]()!~|])')

_LIST_ESCAPE_RE = re.compile(r'^([ \t]*)\\([-*+])')

FRONTMATTER = 'frontmatter'  # the top --- block that became * * *
DAU_THOAT = 'dau-thoat'  # backslashes that piled up over repeated saves

# A real frontmatter is never longer than this many lines.
_FRONTMATTER_MAX_LINES = 80


def _restore_yaml_line(line: str) -> str:
    """Undo turndown on one metadata line: drop the trailing spaces (its <br>) and the backslash it
    put in front of a list dash."""
    return _LIST_ESCAPE_RE.sub(r'\1\2', line.rstrip())


def _broken_frontmatter(text: str) -> tuple[list[str] | None, int]:
    """Look for a wrecked frontmatter at the top of `text`.

    Returns (yaml lines, number of lines it occupies) when found, otherwise (None, 0)."""
    nothing = (None, 0)
    lines = text.split('\n')
    total = len(lines)
    start = next((n for n, line in enumerate(lines) if line.strip()), total)
    if start == total or not _RULE_RE.match(lines[start]):
        return nothing
    yaml_lines: list[str] = []
    stop = min(total, start + _FRONTMATTER_MAX_LINES + 1)
    for pos in range(start + 1, stop):
        line = lines[pos]
        if _RULE_RE.match(line):
            return (yaml_lines, pos + 1) if yaml_lines else nothing
        if not line.strip():
            continue
        if not _YAML_LINE_RE.match(line):
            # Something that is not YAML sits inside: this is an ordinary rule, not frontmatter.
            return nothing
        yaml_lines.append(_restore_yaml_line(line))
    return nothing


def tim_van_de(text: str) -> list[str]:
    """Names of the kinds of damage present in `text`; an empty list means the note is fine."""
    found = []
    if _broken_frontmatter(text)[0] is not None:
        found.append(FRONTMATTER)
    if _PILED_ESCAPES_RE.search(text):
        found.append(DAU_THOAT)
    return found


def sua(text: str) -> tuple[str, list[str]]:
    """Repair `text`; returns the fixed content and the list of damage kinds that were fixed."""
    fixed = []
    yaml_lines, used = _broken_frontmatter(text)
    if yaml_lines is not None:
        body = '\n'.join(text.split('\n')[used:]).lstrip('\n')
        header = '---\n%s\n---\n' % '\n'.join(yaml_lines)
        text = header + ('\n' + body if body else '')
        fixed.append(FRONTMATTER)
    if _PILED_ESCAPES_RE.search(text):
        text = _PILED_ESCAPES_RE.sub(r'\1', text)
        fixed.append(DAU_THOAT)
    return text, fixed


# Damage kind -> (Vietnamese wording, English wording).
_WORDING = {
    FRONTMATTER: (
        'khối thuộc tính đầu note bị biến thành đường kẻ ngang',
        "the note's property block at the top was turned into a horizontal rule",
    ),
    DAU_THOAT: ('dấu gạch chéo dồn lên trong chữ', 'backslashes piled up in the text'),
}
MO_TA = {kind: pair[0] for kind, pair in _WORDING.items()}
MO_TA_EN = {kind: pair[1] for kind, pair in _WORDING.items()}


def mo_ta_van_de(kinds) -> str:
    """Human wording for a list of damage kinds (never the raw codes)."""
    import localefmt  # kept local: at module level this file needs the standard library only

    phrases = [localefmt.chu(MO_TA.get(kind, kind), MO_TA_EN.get(kind, kind)) for kind in kinds]
    return ' · '.join(phrases)
