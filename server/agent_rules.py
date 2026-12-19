"""Sections Naota manages inside an agent's files, plus the guard that protects the owner's lines.

Self-learning once dropped rules the owner had given an agent ("messages sent on Zalo must not
use markdown" disappeared after a few learning rounds). Two things caused it:

1. The learn engine rewrote an agent by swapping its whole body for a new system prompt, written
   by a model that had seen nothing but the agent's slug and a 100-character role.
2. A rule given in chat could only be saved as a `NAOTA_LESSON`, and the lesson section keeps
   its 15 newest lines, so the rule fell out 15 lessons later.

Both paths now share these helpers:

- `merge_bullets` adds bullets to ONE `## ` section, removes duplicates and can keep just the
  newest N; everything outside that section is copied through as is.
- `extract_rules` takes the `NAOTA_RULE: ...` lines (the owner-rule twin of `NAOTA_LESSON`) out
  of an agent's output. The model proposes, the code writes.
- `missing_owner_lines` is the guard: each line the owner wrote (anything outside the sections
  Naota manages) must survive a write, otherwise the write is refused.

The section titles are Vietnamese on purpose: they are content in the user's brain, read by
people and models, not identifiers."""

from __future__ import annotations

import re
from collections import Counter
from typing import Callable, Iterable, Sequence

# Rules from the owner: self-learning never evicts or rewrites them. They live in the agent's
# memory file (memory/agents/<slug>/MEMORY.md), which every run of the agent loads.
OWNER_RULES_HEADER = '## Luật chủ dặn'
# What the learn engine adds to an agent body: managed by Naota and capped.
LEARNED_ADDITIONS_HEADER = '## Bổ sung (tự học)'
LEARNED_ADDITIONS_MAX = 20

RULE_MARKER_RE = re.compile(r'^[ \t]*NAOTA_RULE:[ \t]*(.+?)[ \t]*$', re.MULTILINE)
RULES_PER_TURN = 3
RULE_MAX_CHARS = 300

_BULLET = '- '
_NON_WORD = re.compile(r'\W+')
_EXTRA_BLANK_LINES = re.compile(r'\n{3,}')


def normalize(line: str) -> str:
    """Key used to spot duplicates: letters and digits only, case folded."""
    return _NON_WORD.sub('', line or '').casefold()


def _managed_span_end(lines: list[str], header_at: int) -> int:
    """Index right after the managed section whose header sits at `lines[header_at]`.

    The section is its header, optional blank lines under it, and then ONE unbroken run of `- `
    bullets, which is exactly what Naota writes. The first other line ends it, a blank line after
    the bullets included.

    It used to stretch to the next `## ` heading and keep only its bullets, so an owner paragraph,
    numbered rule or `### ` subsection placed after it was wiped on the next rewrite, unseen by
    the guard (which skipped the same span). Four rule sections the owner had added under
    "## Lịch sử (tự học)" in a Zalo bot were lost that way."""
    cursor = header_at + 1
    bullets_started = False
    for raw in lines[header_at + 1 :]:
        stripped = raw.strip()
        if stripped.startswith(_BULLET):
            bullets_started = True
        elif stripped or bullets_started:
            break
        cursor += 1
    return cursor


def _drop_leading_blanks(lines: list[str]) -> list[str]:
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    return lines[start:]


def split_section(text: str, header: str) -> tuple[list[str], list[str], list[str]]:
    """Split into (lines before the section, its bullet lines, lines after it).

    `_managed_span_end` decides where the section stops. All later lines return untouched in the
    third part (leading blank lines removed), so nothing the owner wrote there goes missing."""
    lines = (text or '').splitlines()
    position = next((i for i, line in enumerate(lines) if line.strip() == header), -1)
    if position < 0:
        return lines, [], []
    end = _managed_span_end(lines, position)
    bullets = [
        line.rstrip() for line in lines[position + 1 : end] if line.strip().startswith(_BULLET)
    ]
    return lines[:position], bullets, _drop_leading_blanks(lines[end:])


def merge_bullets(
    text: str,
    header: str,
    items: Iterable[str],
    cap: int | None = None,
    key: Callable[[str], str] | None = None,
    refresh: bool = False,
) -> str:
    """Add `items` as bullets under `header`, creating that section at the end when missing.

    Items that duplicate an existing bullet (compared with `normalize`) are skipped. `cap=None`
    keeps every bullet, a number keeps only that many of the newest. Lines outside the section
    are returned exactly as they were.

    `key` turns a bullet's text into what makes two bullets "the same" (the whole text by
    default). With `refresh`, a repeated item moves to the newest position with its new wording
    instead of being skipped, so a lesson confirmed again later outlives the cap rather than
    being pushed out by newer, unconfirmed ones."""
    head, bullets, tail = split_section(text, header)

    def identity(line: str) -> str:
        body = line[len(_BULLET) :] if line.startswith(_BULLET) else line
        return normalize(key(body)) if key else normalize(body)

    known = set(map(identity, bullets))
    for wording in filter(None, ((raw or '').strip() for raw in items)):
        bullet = _BULLET + wording
        ident = identity(bullet)
        if ident in known and refresh:
            bullets = [old for old in bullets if identity(old) != ident]
        if ident not in known or refresh:
            bullets.append(bullet)
            known.add(ident)
    kept = bullets if cap is None else bullets[-cap:]

    while head and not head[-1].strip():
        head.pop()
    parts = [*head, ''] if head else []
    parts += [header, *kept]
    if tail:
        parts += ['', *tail]
    return '\n'.join(parts).strip()


def extract_rules(out: str) -> tuple[list[str], str]:
    """Take the `NAOTA_RULE:` lines out of an agent's output: (rules, output without them).

    The marker must not stay in the output, which goes on into the next workflow step's
    `{{prev}}`, into the chat bubble and into the voice."""
    if not out or 'NAOTA_RULE' not in out:
        return [], out
    found = (match.group(1).strip()[:RULE_MAX_CHARS] for match in RULE_MARKER_RE.finditer(out))
    rules = [rule for rule in found if rule][:RULES_PER_TURN]
    remaining = _EXTRA_BLANK_LINES.sub('\n\n', RULE_MARKER_RE.sub('', out))
    return rules, remaining.strip()


def owner_lines(text: str, managed_headers: Sequence[str]) -> list[str]:
    """Every non-blank line outside the Naota-managed sections, i.e. what the owner wrote.

    A managed section ends where `split_section` says (see `_managed_span_end`), so text the owner
    put after its bullets is theirs and the guard notices if it disappears."""
    managed = {header.strip() for header in managed_headers}
    lines = (text or '').splitlines()
    kept = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith('## ') and line.strip() in managed:
            index = _managed_span_end(lines, index)
        else:
            if line.strip():
                kept.append(line.strip())
            index += 1
    return kept


def missing_owner_lines(old: str, new: str, managed_headers: Sequence[str]) -> list[str]:
    """Owner lines of `old` that `new` lacks; an empty list means the write is safe.

    Lines are compared as a multiset of normalized text: moving a line or touching up its
    punctuation is fine, losing one (or one of two identical ones) is not."""
    available = Counter(normalize(line) for line in owner_lines(new, managed_headers))
    lost = []
    for written in owner_lines(old, managed_headers):
        ident = normalize(written)
        if ident and available[ident] > 0:
            available[ident] -= 1
        elif ident:
            lost.append(written)
    return lost
