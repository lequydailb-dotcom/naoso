"""Brain selection for Naota Gate: which brain an outside AI reads from and writes to.

Background
----------
claude.ai cannot send headers, so a call arriving through the Gate names no brain, and the hub
used to fall back to the "open brain", meaning the brain of the conversation updated most recently
(`sessions.brain_gan_nhat`). An owner whose last chat happened in a secondary brain then found
claude.ai's personal notes written into it. This module gives the Gate a proper brain choice:

- Each Gate tool that touches a brain accepts an optional `brain`: a brain's name (label or folder)
  or its path. It is matched ONLY against the registered brains (the folders in BRAINS_DIR), never
  taken as an arbitrary path, and names compare without regard to case or accents. Unknown names
  are refused together with the list of valid ones.
- `naota_brains` lists the brains, marks the default and the one used last.
- With no `brain`, the Gate takes the default the owner chose on the Connections page (settings key
  `gate_default_brain`, holding the brain's FOLDER name, which survives renames). An empty value
  means "Brain used last", which is how things worked before this module, so owners who never pick
  one see no change.
- Every brain-bound result says which brain it used.

Everything returned here is read by the outside AI, so it is in English (model-facing). The
dashboard reads `card_state`.
"""

from __future__ import annotations

import unicodedata
from contextlib import suppress
from pathlib import Path

SETTINGS_KEY = 'gate_default_brain'
MAX_VALUE = 500

_BRAIN_HELP = (
    "Optional. The brain (the owner's knowledge base) to use: a name or path from naota_brains. "
    'Leave out to use the default brain.'
)
# How the `brain` argument appears on every brain-bound tool in the Gate's tools/list.
BRAIN_PARAM = {'type': 'string', 'description': _BRAIN_HELP}

GATE_PACK = 'naota.gate'
GATE_PLUGIN = 'naota-gate'


def fold(value: object) -> str:
    """Comparable form of a name: lowercase, accents dropped ("Đ" becomes "d"), runs of spaces
    collapsed, so "Cá Nhân" equals "ca  nhan"."""
    text = str(value or '').replace('đ', 'd').replace('Đ', 'D')
    bare = ''.join(
        ch for ch in unicodedata.normalize('NFD', text) if unicodedata.category(ch) != 'Mn'
    )
    return ' '.join(bare.casefold().split())


def brains_dir() -> Path:
    import default_brain as defaults

    return defaults.brains_dir_from_env()


def _canonical(location) -> str:
    with suppress(OSError, RuntimeError, ValueError):
        return str(Path(location).expanduser().resolve())
    return str(location)


def _settings() -> dict:
    import config

    return config.read_settings() or {}


def _brain_folders(base: Path) -> list:
    """Visible sub-folders of `base`, sorted by name without case; [] when it cannot be read."""
    children = []
    with suppress(OSError):
        children = sorted(base.iterdir(), key=lambda child: child.name.lower())
    folders = []
    for child in children:
        visible = False
        with suppress(OSError):
            visible = child.is_dir() and not child.name.startswith('.')
        if visible:
            folders.append(child)
    return folders


def registered() -> list[dict]:
    """All brains of this Naota in the owner's order (as in the brain picker), as
    [{"folder", "name", "path"}].

    `folder` is the brain's permanent address; `name` is what the owner sees (brain_label, equal
    to the folder until renamed); `path` is the resolved folder."""
    import brain_label as labels
    import brain_order as ordering

    rows = [
        {'name': folder.name, 'label': labels.display(folder), 'path': _canonical(folder)}
        for folder in _brain_folders(brains_dir())
    ]
    if not rows:
        return []
    # Unreadable settings only cost the owner's ordering.
    preferred = []
    with suppress(Exception):
        preferred = _settings().get(ordering.SETTINGS_KEY) or []
    ordered = ordering.sort(rows, preferred)
    return [{'folder': row['name'], 'name': row['label'], 'path': row['path']} for row in ordered]


def _blocked(location: str) -> bool:
    """Extra safety: a registered brain must never be Naota's own state
    (mcp_hub.vault_header_refused)."""
    # If the check itself breaks, nothing gets opened.
    with suppress(Exception):
        import mcp_hub as hub

        return bool(hub.vault_header_refused(location))
    return True


def names_list(brains: list[dict]) -> str:
    quoted = [f'"{brain["name"]}"' for brain in brains]
    return ', '.join(quoted) or '(none)'


def _by_name(wanted: str, brains: list[dict]) -> list[dict]:
    """Brains whose label or folder equals `wanted`: exact match first, then folded; duplicates
    by path removed."""
    found = [brain for brain in brains if wanted in (brain['name'], brain['folder'])]
    if not found:
        key = fold(wanted)
        found = [brain for brain in brains if key in (fold(brain['name']), fold(brain['folder']))]
    unique = {}
    for brain in found:
        unique[brain['path']] = brain
    return list(unique.values())


def resolve(value: object, brains: list[dict] | None = None) -> tuple[dict | None, str]:
    """Turn a `brain` argument into (brain, error); (None, "") when the argument is empty.

    A path only counts when it IS a registered brain. A name is matched against labels and
    folders, exactly first and then without case or accents. A name that fits two brains is
    refused instead of guessed."""
    wanted = ' '.join(str(value or '').split())
    if not wanted:
        return None, ''
    if brains is None:
        brains = registered()
    valid = names_list(brains)
    if len(wanted) > MAX_VALUE:
        return None, f'brain is too long. Valid brains: {valid}.'
    if '/' in wanted or '\\' in wanted or wanted.startswith('~'):
        target = _canonical(wanted)
        match = next((brain for brain in brains if brain['path'] == target), None)
        if match is not None and not _blocked(match['path']):
            return match, ''
        return None, (
            f'"{wanted}" is not the path of a Naota brain. Pass a name or path from naota_brains. '
            f'Valid brains: {valid}.'
        )
    matches = _by_name(wanted, brains)
    if len(matches) > 1:
        return None, (
            f'"{wanted}" matches several brains ({names_list(matches)}). '
            'Pass the path from naota_brains instead.'
        )
    if matches and not _blocked(matches[0]['path']):
        return matches[0], ''
    return None, f'No brain is called "{wanted}". Valid brains: {valid}.'


def configured_folder() -> str:
    """Folder the owner chose as the Gate's default brain, or "" for "Brain used last". The brain
    may have been deleted since; `default_brain` checks that."""
    chosen = None
    with suppress(Exception):
        chosen = _settings().get(SETTINGS_KEY)
    return chosen.strip() if isinstance(chosen, str) else ''


def default_brain(brains: list[dict] | None = None) -> dict | None:
    """The Gate's fixed default brain, or None when none is chosen or the chosen one is gone, in
    which case the Gate keeps using the brain used last, as before."""
    folder = configured_folder()
    if not folder:
        return None
    pool = registered() if brains is None else brains
    for brain in pool:
        if brain['folder'] == folder:
            return None if _blocked(brain['path']) else brain
    return None


def set_default(folder: object) -> tuple[bool, str]:
    """Store the Gate's default brain: a registered folder, or "" for "Brain used last".
    Returns (ok, error shown on screen)."""
    import config
    import localefmt

    chosen = str(folder or '').strip()
    known = {brain['folder'] for brain in registered()} if chosen else set()
    if chosen and chosen not in known:
        return False, localefmt.chu(
            'Không có brain này trên máy.', 'This brain is not on this machine.'
        )
    config.update_settings({SETTINGS_KEY: chosen})
    return True, ''


def raw_to_path(raw: object) -> str:
    """Resolved folder for a brain as `sessions.brain` stores it ("brain" means the default brain,
    otherwise an absolute path), or "" when it is neither."""
    stored = str(raw or '').strip()
    if stored == 'brain':
        import default_brain as defaults

        return _canonical(defaults.path(brains_dir()))
    if not stored:
        return ''
    candidate = Path(stored).expanduser()
    return _canonical(candidate) if candidate.is_absolute() else ''


def same_brain(raw: object, path: str) -> bool:
    found = raw_to_path(raw)
    return found != '' and found == _canonical(path)


def label_of(raw: object) -> str:
    """Display name of the brain a session row or hub vault points at, used in results."""
    location = raw_to_path(raw)
    if not location:
        return str(raw or '')
    with suppress(Exception):
        import brain_label as labels

        return labels.display(location)
    return Path(location).name


# The reason a call's brain was picked, as the result line words it.
_HOW = dict(
    [
        ('argument', 'named in this call'),
        ('gate-default', 'the default brain for Naota Gate'),
        ('phien', 'the brain the owner used last (no default brain is set for Naota Gate)'),
        ('duy-nhat', 'the only brain on this Naota'),
        ('header', "set by the client's X-Naota-Vault header"),
    ]
)


def result_line(vault_root: object, how: str) -> str:
    """The line added under a brain-bound result: which brain was used and why."""
    if not vault_root:
        return no_brain_hint()
    reason = _HOW.get(how, '')
    suffix = f', {reason}' if reason else ''
    return f'[Naota brain: "{label_of(vault_root)}" ({vault_root}){suffix}]'


def no_brain_hint() -> str:
    return (
        '(Naota Gate could not tell which brain to use: this Naota has more than one brain and '
        'none was named. Call naota_brains, ask the owner which brain they mean, then pass it as '
        'brain. The owner can also pick a default brain for Naota Gate on the Connections page.)'
    )


def _listing_row(brain: dict, fixed: dict | None, last: str) -> dict:
    row = {'name': brain['name'], 'path': brain['path']}
    if brain['folder'] != brain['name']:
        row['folder'] = brain['folder']
    if fixed and brain['path'] == fixed['path']:
        row['default'] = True
    if last and brain['path'] == last:
        row['last_used'] = True
    return row


def listing(last_used_path: str = '') -> dict:
    """The answer of `naota_brains`."""
    brains = registered()
    fixed = default_brain(brains)
    last = _canonical(last_used_path) if last_used_path else ''
    rows = [_listing_row(brain, fixed, last) for brain in brains]
    answer = {'ok': True, 'brains': rows}
    if fixed is None:
        answer['default'] = None
        answer['default_rule'] = (
            'No default brain is set: without brain, Gate tools use the brain the owner used last '
            '(the one marked last_used).'
        )
    else:
        answer['default'] = fixed['name']
        answer['default_rule'] = 'Without brain, Gate tools use the default brain the owner picked.'
    if len(rows) > 1:
        answer['hint'] = (
            'More than one brain. Unless the owner already named one, ask which brain before you '
            'write, then pass its name as brain.'
        )
    return answer


def card_state() -> dict:
    """State of the Naota Gate card on the Connections page: whether the Gate package is
    installed, its page, the brains, and the chosen default ("" means Brain used last)."""
    installed, page = gate_installed()
    brains = registered()
    folder = configured_folder()
    folders = [brain['folder'] for brain in brains]
    return {
        'ok': True,
        'installed': installed,
        'page': page,
        'brains': [{'folder': brain['folder'], 'name': brain['name']} for brain in brains],
        'default': folder,
        'default_missing': bool(folder) and folder not in folders,
    }


def _plugin_page(slugs: set) -> str:
    with suppress(Exception):
        import plugins_host as hosted

        described = hosted.describe()
        return next(
            (
                str(item['page'])
                for item in described
                if item.get('slug') in slugs and item.get('page')
            ),
            '',
        )
    return ''


def gate_installed() -> tuple[bool, str]:
    """(installed and switched on, its page) for the Naota Gate package. Never raises: it only
    feeds a hint on the Connections page."""
    folders = None
    with suppress(Exception):
        import packs as store_packs

        folders = store_packs.plugin_dirs()
    if folders is None:
        return False, ''
    slugs = {
        folder.name for pack, folder in folders if pack == GATE_PACK or folder.name == GATE_PLUGIN
    }
    if not slugs:
        return False, ''
    return True, _plugin_page(slugs)
