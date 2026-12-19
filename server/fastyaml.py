"""Drop-in `yaml.safe_load` that prefers the libyaml C parser.

Every frontmatter Naota reads (SKILL.md, agents, workflows, plugin.yaml, notes) goes through
safe_load, and PyYAML's default SafeLoader is pure Python. On a real 130-byte SKILL.md header
the C parser took 0.072 ms against 0.446 ms, about six times faster, and YAML was 64% of the
cost of build_system_prompt, which blocks the event loop for ~150 ms on every chat turn, Kanban
task, fired reminder and loop tick. Swapping the parser is the cheapest big win available.

PyYAML wheels ship the C extension on every platform Naota targets; when it is missing the
module quietly falls back to the Python parser.

Use `fastyaml.safe_load(text)` wherever `yaml.safe_load(text)` was used."""

import re

import yaml

# Absent when PyYAML was built without libyaml.
_CLoader = getattr(yaml, 'CSafeLoader', None)

HAS_C = _CLoader is not None
_PURE_LOADER = yaml.SafeLoader


def safe_load(document):
    """Parse like yaml.safe_load; whatever the C parser rejects is retried in pure Python.

    The two parsers disagree on a few rare corners (duplicate keys, some Unicode line breaks,
    error wording). Retrying guarantees that anything the Python parser accepts is accepted
    here too, so this can never be a regression; the extra cost lands only on the error path."""
    fast = _CLoader
    if fast is not None:
        try:
            return yaml.load(document, Loader=fast)
        except yaml.YAMLError:
            pass
    return yaml.load(document, Loader=_PURE_LOADER)


# The fences must sit on lines of their own. Cutting at the first "---" anywhere once split a
# workflow whose task text mentioned "giữa hai dòng --- gồm" and lost its later steps.
_OPENING_FENCE = re.compile(r'---[ \t]*\r?\n')
_CLOSING_FENCE = re.compile(r'^---[ \t]*\r?$', re.MULTILINE)
_FENCE_LEN = len('---')


def split_frontmatter(text: str) -> tuple[str, str] | None:
    """Split Markdown into (header, body) around a YAML frontmatter block; None without one.

    Each fence is a line holding only `---` (trailing blanks and CRLF are fine); dashes inside
    a sentence are ordinary content. On well-formed input this returns exactly what
    `text.split("---", 2)[1:]` used to: the header is the text between the fences, newlines
    included, and the body begins right after the closing dashes."""
    opening = _OPENING_FENCE.match(text) if text else None
    closing = _CLOSING_FENCE.search(text, opening.end()) if opening else None
    if closing is None:
        return None
    cut = closing.start()
    return text[_FENCE_LEN:cut], text[cut + _FENCE_LEN :]
