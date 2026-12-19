"""Decide the order in which brains are listed.

A phone once showed the list as "1-..., 3-..., 4-..., 2-..." with no way to fix it: GET /brains
sorted by folder while the picker displayed each brain's label, so a brain relabelled
"2-PSC Advisor" stayed where its folder name put it.

The rules now:
- The owner may arrange brains by hand (Reorder mode in the brain picker). The arrangement is
  saved in settings.json under "brain_order" as folder names, so all devices agree.
- Brains missing from that list (new or never arranged) follow the arranged ones, ordered by
  label the way people read: numbers by value ("2-..." before "10-..."), ignoring case and
  accents.

Folder names are the key because a folder is the brain's address and does not change when the
brain is relabelled, so a saved order survives renames."""

import re
import unicodedata

SETTINGS_KEY = 'brain_order'
MAX_ITEMS = 500  # names kept in a saved order
MAX_NAME = 255  # longest folder name accepted

_NUMBER_RUNS = re.compile(r'(\d+)')
_FORBIDDEN_NAMES = frozenset({'.', '..'})


def _fold(text: str) -> str:
    """Lower-case and accent-free ("Đ" becomes "d"), so "Ảnh" sorts next to "anh"."""
    decomposed = unicodedata.normalize('NFD', str(text or ''))
    decomposed = decomposed.replace('Đ', 'd').replace('đ', 'd')
    bare = ''.join(c for c in decomposed if unicodedata.category(c) != 'Mn')
    return bare.lower()


def natural_key(label: str) -> list[tuple[int, int, str]]:
    """Key that compares embedded numbers by value, so "2-x" sorts before "10-x"."""
    key = []
    for chunk in _NUMBER_RUNS.split(_fold(label)):
        if chunk.isdigit():
            key.append((0, int(chunk), ''))
        elif chunk:
            key.append((1, 0, chunk))
    return key


def _usable(name: str) -> bool:
    return (
        0 < len(name) <= MAX_NAME
        and '/' not in name
        and '\\' not in name
        and name not in _FORBIDDEN_NAMES
    )


def clean(order: object) -> list[str]:
    """Distinct plain folder names (no path separators) from `order`, capped at MAX_ITEMS."""
    if not isinstance(order, list | tuple):
        return []
    names = (str(raw or '').strip() for raw in order)
    distinct = dict.fromkeys(filter(_usable, names))
    return list(distinct)[:MAX_ITEMS]


def _label_key(brain: dict):
    shown = brain.get('label') or brain.get('name') or ''
    return natural_key(shown), str(brain.get('name') or '')


def sort(brains: list[dict], order: object) -> list[dict]:
    """Brains (dicts with "name" as folder and "label") in saved order, then the rest by label."""
    rank = {folder: place for place, folder in enumerate(clean(order))}
    arranged, others = [], []
    for brain in brains:
        (arranged if brain.get('name') in rank else others).append(brain)
    arranged.sort(key=lambda brain: rank[brain.get('name')])
    others.sort(key=_label_key)
    return arranged + others
