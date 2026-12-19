"""The shape a ``NAOTA_LESSON`` line needs before Naota stores it: every lesson carries its evidence.

Borrowed from Harness2 (github.com/google-research/harness2, ``core/library.py`` and the experience prompt in
``core/prompts.py``). A lesson exists so a LATER run can apply it, which means it must name three things: the
situation it covers, the step to take, and what this run actually observed in its support. A lesson without
evidence is a guess, and a guess kept in memory pushes every later run the wrong way. So the model only proposes and
the code decides: a line missing any of the three parts is removed from the answer and never stored.

Line format (labels are matched without regard to case or accents, and Vietnamese labels work as well, since the
model writes in the owner's language):

    NAOTA_LESSON: when: <situation> | do: <what to do> | evidence: <what this run showed>

Two lessons with the same situation and action count as one lesson whatever their evidence (``dedup_text``), so a
lesson that a new run confirms again does not accumulate near copies.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, List, Optional

# same cap as a stored lesson (agent_lessons.TEXT_MAX), labels included
TEXT_MAX = 300
# a situation or action shorter than this carries no meaning
_SHORTEST_PART = 3
# words like "ok", "yes" or "seen" are nothing a later reader could check
_SHORTEST_EVIDENCE = 6
# trimming never takes a part below this length
_TRIM_FLOOR = 40

_FIELDS = ('cue', 'action', 'evidence')
# accepted labels per field, written in folded form (lower case, no accents, single spaces)
_FIELD_LABELS = {
    'cue': ('when', 'cue', 'situation', 'khi', 'tinh huong', 'luc'),
    'action': ('do', 'action', 'lesson', 'lam', 'hay lam', 'can lam', 'nen'),
    'evidence': ('evidence', 'proof', 'bang chung', 'can cu'),
}
_FIELD_BY_LABEL = {label: field for field in _FIELDS for label in _FIELD_LABELS[field]}
_LABELLED = re.compile(r'^\s*([^:]{1,24}?)\s*:\s*(.*)$', re.DOTALL)
_NON_WORD = re.compile(r'[^\w\s]')
_SPACES = re.compile(r'\s+')
# placeholders a model writes when it has nothing to show; they do not count as evidence
_PLACEHOLDER_EVIDENCE = frozenset(
    (
        'none',
        'n a',
        'na',
        'nil',
        'null',
        'unknown',
        'nothing',
        'no',
        'not yet',
        'tbd',
        'todo',
        'khong',
        'khong co',
        'chua co',
        'chua ro',
        'khong ro',
        'chua',
    )
)
# the fixed characters of the stored form, without any of the three parts
_FRAME_LENGTH = len('when:  | do:  | evidence: ')


def _fold(text: str) -> str:
    """Lower case without accents (đ becomes d), with punctuation and repeated spaces turned into single spaces."""
    decomposed = unicodedata.normalize('NFD', str(text or '')).lower().replace('đ', 'd')
    bare = ''.join(char for char in decomposed if unicodedata.category(char) != 'Mn')
    return _SPACES.sub(' ', _NON_WORD.sub(' ', bare)).strip()


def _tidy(text: str) -> str:
    return _SPACES.sub(' ', str(text or '')).strip().strip('|').strip()


def _split_fields(raw: str) -> Optional[dict]:
    """Raw text per field, or None when text comes before the first label. A ``|`` that is not followed by a new
    label stays inside the current part."""
    found: dict = {}
    open_field = None
    for piece in str(raw or '').split('|'):
        match = _LABELLED.match(piece)
        field = _FIELD_BY_LABEL.get(_fold(match.group(1))) if match else None
        if field is not None and field not in found:
            open_field = field
            found[field] = match.group(2)
        elif open_field is None:
            return None
        else:
            found[open_field] = f'{found[open_field]} | {piece}'
    return found


def parse(raw: str) -> Optional[dict]:
    """The three parts of one lesson line (marker ``NAOTA_LESSON:`` already removed), or None if any is missing,
    too short or only a placeholder."""
    found = _split_fields(raw)
    if found is None:
        return None
    cue, action, evidence = (_tidy(found.get(field, '')) for field in _FIELDS)
    if min(len(cue), len(action)) < _SHORTEST_PART:
        return None
    if len(evidence) < _SHORTEST_EVIDENCE or _fold(evidence) in _PLACEHOLDER_EVIDENCE:
        return None
    return {'cue': cue, 'action': action, 'evidence': evidence}


def _shorten(text: str, size: int) -> str:
    if len(text) <= size:
        return text
    return text[: max(size - 1, 1)].rstrip() + '…'


def _render(parts: dict) -> str:
    return f'when: {parts["cue"]} | do: {parts["action"]} | evidence: {parts["evidence"]}'


def canonical(parts: dict, limit: int = TEXT_MAX) -> str:
    """The stored form ``when: … | do: … | evidence: …``, no longer than ``limit``.

    When it is too long, situation and action share a budget that always leaves ``_TRIM_FLOOR`` characters for the
    evidence, whatever the evidence says. That keeps a lesson seen again with different evidence on the same
    situation and action, which is its dedupe key (``dedup_text``). Within the budget the situation gives way first,
    so the action survives longest; the evidence then fills what remains. No part drops below ``_TRIM_FLOOR``."""
    shaped = dict(parts)
    budget = limit - _FRAME_LENGTH - _TRIM_FLOOR
    for field in ('cue', 'action'):
        excess = len(shaped['cue']) + len(shaped['action']) - budget
        if excess <= 0:
            break
        shaped[field] = _shorten(shaped[field], max(len(shaped[field]) - excess, _TRIM_FLOOR))
    excess = len(_render(shaped)) - limit
    if excess > 0:
        evidence = shaped['evidence']
        shaped['evidence'] = _shorten(evidence, max(len(evidence) - excess, _TRIM_FLOOR))
    return _render(shaped)[:limit]


def accept(raw_lessons: Iterable[str]) -> List[str]:
    """Stored forms of the lessons worth keeping; any line lacking evidence is left out."""
    parsed = (parse(raw) for raw in raw_lessons or [])
    return [canonical(parts) for parts in parsed if parts is not None]


def dedup_text(text: str) -> str:
    """The identity of a lesson: its situation and action, evidence left out. Text not in this shape (a lesson the
    owner wrote, an older one-line lesson) is compared as a whole."""
    parts = parse(text)
    if parts is None:
        return str(text or '')
    return f'when: {parts["cue"]} | do: {parts["action"]}'
