"""Owner-chosen order for lists that have no table of their own: the tags on the Partners page and
on the Teams page.

Projects and pinned chats store their order in the session store (sort_order, pin_order). Tags,
though, live inside each agent file and each team row, so their order is kept as a list of tag KEYS
per page in settings.json under "ui_order", the same way brain_order.py keeps the brain order: every
device opening this Naota sees one order. Tags missing from the list follow the ordered ones, by
name."""

SETTINGS_KEY: str = 'ui_order'
SCOPES: tuple[str, ...] = ('tags_agents', 'tags_teams')
MAX_ITEMS: int = 500
MAX_KEY: int = 120


def clean(order: object) -> list[str]:
    """Distinct non-blank strings of at most MAX_KEY characters each, no more than MAX_ITEMS."""
    candidates = order if isinstance(order, list) else []
    kept: dict[str, None] = {}
    for entry in candidates:
        if len(kept) >= MAX_ITEMS:
            break
        key = entry.strip()[:MAX_KEY] if isinstance(entry, str) else ''
        if key:
            kept.setdefault(key)
    return list(kept)


def read(settings: dict | None) -> dict:
    """{scope: [keys]} for every known scope; a scope never ordered maps to []."""
    stored = (settings or {}).get(SETTINGS_KEY)
    by_scope = stored if isinstance(stored, dict) else {}
    return {scope: clean(by_scope.get(scope)) for scope in SCOPES}


def updated(settings: dict | None, scope: str, order) -> dict:
    """The full "ui_order" value with `scope` swapped in. An unknown scope raises ValueError."""
    if scope in SCOPES:
        merged = read(settings)
        merged[scope] = clean(order)
        return merged
    raise ValueError(scope)
