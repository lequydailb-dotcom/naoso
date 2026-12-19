"""Agent tags: an agent carries several tags, and the old single group becomes one tag.

Pure helpers with no file access, so the server, the index and the dashboard all agree on what a
tag is and the rules can be tested in isolation. The full contract is the agent-tags spec.

- When the `tags` key is present in the frontmatter it is the source of truth, even if empty.
- An older file without `tags` turns a real `group` (a non-empty string) into exactly one tag.
  The "Chung" label the old API filled in for files without a group is not a tag.
- Only agents use this. Workflows and skills keep their `group`."""

from __future__ import annotations

import json
import unicodedata
from typing import Iterable

_TAG_CHARS = 40  # longest tag a user may add
_TAG_COUNT = 20  # most tags an agent may reach by adding

_KEPT_CONTROLS = frozenset('\t\n\r')


class TagError(ValueError):
    """Carries a machine code (`tag_too_long`, `too_many_tags`, `bad_tags`, ...) for the UI to word."""


def _printable(text: str) -> str:
    """Drop Unicode control/format characters, keeping tab and newlines for the space collapse."""
    return ''.join(ch for ch in text if ch in _KEPT_CONTROLS or unicodedata.category(ch)[0] != 'C')


def clean_tag(text: object) -> str:
    """The canonical spelling of a tag ('' for a non-tag): NFC, no control characters, single
    spaces. No length limit: this is for reading stored data and for comparing keys."""
    if not isinstance(text, str):
        return ''
    composed = unicodedata.normalize('NFC', text)
    return ' '.join(_printable(composed).split())


def normalize_tag(text: object) -> str:
    """`clean_tag` plus the length limit, for tags a user adds or renames to."""
    tag = clean_tag(text)
    if len(tag) <= _TAG_CHARS:
        return tag
    raise TagError('tag_too_long')


def tag_key(tag: object) -> str:
    """The identity of a tag, shared by server and dashboard (the API sends `tag_keys`, the UI
    never computes them): the canonical spelling, Unicode casefolded, so "Straße" equals
    "STRASSE". Diacritics count ("Viết" is not "Viet"). No length limit, so long old tags can
    still be removed or renamed."""
    return clean_tag(tag).casefold()


def _unique(values) -> list:
    """Clean every value and keep the first spelling of each key, dropping empties."""
    kept = {}
    for value in values:
        tag = clean_tag(value)
        if tag:
            kept.setdefault(tag.casefold(), tag)
    return list(kept.values())


def read_tags(values: Iterable | None) -> list:
    """Tags that already exist (in a file or an imported pack): cleaned, de-duplicated by key,
    first spelling kept, non-strings and empties dropped. Nothing is cut for length or count:
    limits only guard new input, so that pinning or saving a form never loses a classification."""
    return _unique(value for value in values or [] if isinstance(value, str))


def normalize_tags(values: Iterable | None) -> list:
    """A whole new tag set sent by the user: cleaned, de-duplicated, every limit enforced."""
    tags = _unique(normalize_tag(value) for value in values or [])
    if len(tags) <= _TAG_COUNT:
        return tags
    raise TagError('too_many_tags')


def tags_of(meta: object) -> list:
    """An agent's tags from its frontmatter, by the compatible read rule (stored data never cut)."""
    info = meta if isinstance(meta, dict) else {}
    if 'tags' not in info:
        group = info.get('group')
        has_group = isinstance(group, str) and bool(group.strip())
        return read_tags([group]) if has_group else []
    stored = info.get('tags')
    if isinstance(stored, str):
        return read_tags([stored])
    return read_tags(stored if isinstance(stored, (list, tuple)) else [])


def write_tags(meta: dict, tags: Iterable | None) -> dict:
    """Store `tags` in `meta` in canonical form (in place, and returned).

    `group` mirrors the first tag so an older NAOTA still shows a label, and is removed when no
    tag is left so old code shows "Chung" instead of a dropped tag. The given set is written as
    it is (the caller already read or validated it), with no second cut.
    """
    canonical = read_tags(tags)
    meta['tags'] = list(canonical)
    if not canonical:
        meta.pop('group', None)
        return meta
    meta['group'] = canonical[0]
    return meta


def _json_list(text: str) -> list:
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise TagError('bad_tags') from exc
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return parsed
    raise TagError('bad_tags')


def parse_list(raw) -> list | None:
    """A list parameter from a form. None means it was not sent; otherwise a JSON list of strings
    or one plain string."""
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith('['):
            return _json_list(text)
        return [text] if text else []
    if raw is not None:
        raise TagError('bad_tags')
    return None


def _with_added(tags: list, additions) -> list:
    """Append valid new tags not already present; refuse when that would pass the count limit."""
    if not additions:
        return tags
    present = {tag.casefold() for tag in tags}
    fresh = [tag for tag in _unique(map(normalize_tag, additions)) if tag.casefold() not in present]
    if fresh and len(tags) + len(fresh) > _TAG_COUNT:
        raise TagError('too_many_tags')
    return [*tags, *fresh]


def _without(tags: list, removals) -> list:
    """Drop every tag whose key matches one of `removals` (always allowed)."""
    if not removals:
        return tags
    dropped = set(filter(None, map(tag_key, removals)))
    return [tag for tag in tags if tag.casefold() not in dropped]


def apply_ops(current: list | None, *, replace=None, add=None, remove=None) -> list:
    """The new tag set: replace the whole set (when given), then add, then remove by key.

    Limits only apply to what is new: a replacement set and added tags must be valid, while tags
    already there stay even if longer or more numerous than allowed (old data). An addition that
    would pass the count limit is refused; removing always works. Nothing sent keeps the set.
    """
    base = read_tags(current) if replace is None else normalize_tags(replace)
    return _without(_with_added(base, add), remove)


def from_old_group(current: list | None, group: str | None) -> list:
    """Compatibility for an old client that only sends `group` (a single group).

    An agent that already has two or more tags is refused (`stale_client`), since turning many
    tags into one would lose data. Otherwise a non-empty group becomes exactly one tag, and an
    empty one clears the tags (the old meaning of "back to Ungrouped").
    """
    if len(current or []) >= 2:
        raise TagError('stale_client')
    tag = normalize_tag(group or '')
    return [tag] if tag else []


def rename(current: list | None, src: str, dst: str) -> tuple[list, bool]:
    """Rename tag `src` to `dst` on one agent, keeping the other tags and their order.

    Returns (new set, changed). `src` is matched by key, so long old tags can be renamed; `dst` is
    a new name and must be valid. When `dst` matches another tag of the agent the two merge.
    """
    old_key = tag_key(src)
    new_tag = normalize_tag(dst)
    if not (old_key and new_tag):
        raise TagError('bad_tags')
    tags = read_tags(current)
    if old_key not in {tag.casefold() for tag in tags}:
        return tags, False
    renamed = _unique(new_tag if tag.casefold() == old_key else tag for tag in tags)
    return renamed, renamed != tags
