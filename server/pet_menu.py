"""The mascot menu the owner arranges (dashboard/pet-menu.js): which Naota features the pet
opens, and in what order.

History of the owner's asks, all on one day:
- "Chỉ cần thêm và sắp xếp vị trí thôi là ok rồi. Và cho phần này vào trong phần cài đặt linh
  vật." At first a save could only add and reorder; renaming, new icons or actions and
  "restore defaults" stay out of scope.
- "phải có cả nút ẩn hiện nữa, để có thể ẩn bớt đi." Items could be hidden for a while.
- "phần này thêm thì có nút x để xóa chứ không phải ẩn", then "tắt luôn cả các chức năng mặc
  định ... bỏ luôn cái nút mắt đi và tất cả đều là nút X, có thể tắt hết sạch được luôn". So now
  every item, the six defaults too, is removed with an X and the menu may be EMPTY (the pet then
  opens no menu). Hiding is gone: an item an older save marked "hidden" reads as removed, which
  is what the pet showed anyway. Anything removed returns through Add feature.

Kept in settings.json under "pet_menu", separate from dashboard.pet: the pet's look is written on
every drag, and a stale window resending an old menu there would silently undo a newer one. Each
save names the revision it was edited from; a save from an older revision is a conflict.

    {"schemaVersion": 1, "rev": 3, "items": [{"actionId": "chat"}, {"actionId": "mic", "hidden": true}, ...]}

List order is menu order. Labels and icons live in the pet-menu.js catalog, not here.
"""

from __future__ import annotations

import re

SETTINGS_KEY = 'pet_menu'
SCHEMA_VERSION = 1
MAX_ITEMS = 60

# What the pet showed before this setting existed, in that order; kept until the first save.
DEFAULT_ITEMS = ('chat', 'agent', 'workflow', 'mic', 'pet', 'teams')
# Every action a save may ADD. It must equal CATALOG in dashboard/pet-menu.js (a test compares
# them). Page ids are what NaotaNav.go() opens; "agent" and "workflow" open a Partners tab and
# "mic" presses the mic.
_EXTRA_ACTIONS = (
    'home',
    'files',
    'learn',
    'conversations',
    'skills',
    'plugins',
    'terminal',
    'tasks',
    'webhooks',
    'mcp',
    'packs',
    'channels',
    'logins',
    'models',
    'settings',
    'share',
    'account',
    'usage',
    'logs',
)
KNOWN_ACTIONS = DEFAULT_ITEMS + _EXTRA_ACTIONS
# An id from an older Naota may be unknown now. It is kept, never lost, so it only needs the
# shape of an id.
_ACTION_ID = re.compile(r'^[a-z][a-z0-9_.-]{0,47}$')


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _too_long(value) -> bool:
    return not isinstance(value, list) or len(value) > MAX_ITEMS


def _split_saved(entries):
    """(ids in order, ids flagged hidden) of a stored list; None if malformed or repeated."""
    if _too_long(entries):
        return None
    order: list = []
    flagged: list = []
    for entry in entries:
        action = entry.get('actionId') if isinstance(entry, dict) else None
        if not isinstance(action, str) or _ACTION_ID.match(action) is None:
            return None
        if action in order:
            return None
        is_hidden = entry.get('hidden', False)
        if not isinstance(is_hidden, bool):
            return None
        order.append(action)
        if is_hidden:
            flagged.append(action)
    return order, flagged


def _view(state: str, rev: int, items, reason: str = '') -> dict:
    view = {'state': state, 'rev': rev, 'items': list(items), 'hidden': []}
    if reason:
        view['reason'] = reason
    return view


def read(settings: dict) -> dict:
    """The stored menu in the shape the dashboard reads.

    state "default": never customised, `items` is DEFAULT_ITEMS.
    state "custom": the owner's own menu.
    state "invalid": the stored value is broken or from a newer schema. `items` falls back to
    DEFAULT_ITEMS meanwhile and the stored value is untouched; saving over it is refused (see
    check_save)."""
    stored = (settings or {}).get(SETTINGS_KEY)
    if stored is None:
        return _view('default', 0, DEFAULT_ITEMS)
    if not isinstance(stored, dict):
        return _view('invalid', 0, DEFAULT_ITEMS, 'schema')
    rev = stored.get('rev')
    if not (_is_count(rev) and rev >= 0):
        rev = 0
    if stored.get('schemaVersion') != SCHEMA_VERSION:
        return _view('invalid', rev, DEFAULT_ITEMS, 'schema')
    split = _split_saved(stored.get('items'))
    if split is None:
        return _view('invalid', rev, DEFAULT_ITEMS, 'items')
    order, flagged = split
    # A hidden item now counts as removed: the pet never showed it and the card drops it.
    return _view('custom', rev, [action for action in order if action not in flagged])


def check_save(settings: dict, items, base_rev, hidden=None) -> tuple[str, dict | None]:
    """("", value to store) when `items` may replace the stored menu, else (error code, None).

    `items` may be empty (everything removed). `hidden` is still accepted from older dashboards;
    those ids are dropped, as removed.
    Codes: "invalid_saved" (the stored value is broken, so nothing is saved over it), "conflict"
    (edited from an older revision), "bad" (not a list of distinct known ids)."""
    current = read(settings)
    if current['state'] == 'invalid':
        return 'invalid_saved', None
    if not _is_count(base_rev) or base_rev != current['rev']:
        return 'conflict', None
    if _too_long(items):
        return 'bad', None
    if not all(isinstance(action, str) for action in items):
        return 'bad', None
    if len(set(items)) < len(items):
        return 'bad', None
    # Only a known id may be ADDED; one already saved stays even if this Naota forgot it.
    already = set(current['items'])
    for action in items:
        if action not in already and action not in KNOWN_ACTIONS:
            return 'bad', None
    dropped = hidden if hidden is not None else []
    if not isinstance(dropped, list):
        return 'bad', None
    for action in dropped:
        if not isinstance(action, str) or action not in items:
            return 'bad', None
    skip = set(dropped)
    kept = [{'actionId': action} for action in items if action not in skip]
    return '', {'schemaVersion': SCHEMA_VERSION, 'rev': current['rev'] + 1, 'items': kept}
