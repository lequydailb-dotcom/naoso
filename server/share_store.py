"""Public share links for files in a brain (and for whole conversations).

A link is a random token that points at (brain, file path). Anyone holding it can open the file
WITHOUT signing in; that is the whole point: the owner builds an .html page or writes an .md note
and sends it for someone to read right away.

Three decisions shape this store:

1. THE TOKEN IS THE ONLY THING KEEPING STRANGERS OUT, so it must be unguessable.
   `secrets.token_urlsafe(18)` gives 144 random bits. Not uuid4 (122 bits, partly predictable),
   not a hash of the file name (guess the name, guess the link).
2. A LINK POINTS AT THE LIVE FILE, never at a copy. Edit the file and a reload shows the new
   version. So only the PATH is kept, and every check on reading the file still goes through the
   server's shared traversal guard when the link is served, not when it is created.
3. ONE FILE, ONE LINK. Pressing Share again on the same file returns the existing token instead of
   a new one: the link may already be out there, and minting another on each press would leave
   the old ones alive with no way to take them all back."""

import json
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import suppress

import config
import localefmt

_STORE_LOCK = threading.RLock()
STORE = config.STATE_DIR / 'share_links.json'

# Upper bound on links. The store is one JSON file read and written whole, on the path of EVERY
# public link visit, so it cannot be allowed to grow without limit.
MAX_LINKS = 2000

# ---- Custom address (slug) -----------------------------------------------------------------
# The owner asked to be able to change the part after /s/ as well as the name, so a link can
# carry a readable address such as /s/vibecode-naota beside its random token. Rules:
# 1. The random token KEEPS working. Links already sent must not break, and the token is the
#    unguessable one, so keeping it exposes nothing new. Revoking removes both together.
# 2. One slug per link. Changing it releases the old slug (which then answers 404); clearing it
#    leaves only the token.
# 3. A slug can be guessed by design. The dashboard says so next to the field; anyone who wants a
#    private link keeps the random token.
SLUG_MIN, SLUG_MAX = 3, 64
SLUG_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$')

# ---- Conversation links --------------------------------------------------------------------
# A whole conversation can be shared for someone else to read, like a file link and listed on
# the same Share links page: same store, same tokens, told apart by `loai: "hoi_thoai"`.
# One deliberate difference: a conversation link is a SNAPSHOT up to the moment Share was
# pressed, not a live view. A file is edited on purpose; a conversation just keeps growing, and
# a private question typed AFTER the link went out must not leak. Sharing the same conversation
# again moves the cut-off to now and KEEPS the token, so whoever has the link sees the new part
# without a new link being sent. The cut-off is the (ts, id) pair of the last message, matching
# the session store's `ORDER BY ts, id`.
KIND_CONVERSATION = 'hoi_thoai'

_NAME_LIMIT = 120
_MISSING = (None, None)


def _read_raw() -> dict:
    stored = None
    with suppress(Exception):
        stored = json.loads(STORE.read_text(encoding='utf-8'))
    return stored if isinstance(stored, dict) else {}


def _write_raw(links: dict) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    staging = STORE.with_suffix('.json.tmp')
    staging.write_text(json.dumps(links, ensure_ascii=False, indent=2), encoding='utf-8')
    # Swapped in whole, so a reader running at the same time never sees half a file.
    os.replace(staging, STORE)


def _norm_path(raw: str) -> str:
    """Normalise a path for COMPARISON, so two spellings of one file find the same link.

    This is NOT the security fence: traversal is stopped by the server's `_safe_serve_path`
    when the link is served."""
    return str(raw or '').strip().replace('\\', '/').lstrip('/')


def _public(record: dict, token: str) -> dict:
    return {**record, 'token': token}


def _limit_error() -> ValueError:
    return ValueError(
        localefmt.chu(
            f'Đã đạt trần {MAX_LINKS} link chia sẻ, gỡ bớt link cũ trước',
            f'Reached the limit of {MAX_LINKS} share links, remove some old links first',
        )
    )


def _clean_name(nhan) -> str:
    return ' '.join(str(nhan or '').split())[:_NAME_LIMIT]


def _file_link(links: dict, brain: str, path: str):
    """(token, record) of the existing link for this file, or (None, None)."""
    for token, record in links.items():
        is_file = isinstance(record, dict) and not is_conversation(record)
        if is_file and record.get('brain') == brain and _norm_path(record.get('path')) == path:
            return token, record
    return _MISSING


def _conversation_link(links: dict, session: str):
    for token, record in links.items():
        if is_conversation(record) and record.get('session_id') == session:
            return token, record
    return _MISSING


def _add(links: dict, record: dict) -> dict:
    if len(links) >= MAX_LINKS:
        raise _limit_error()
    token = secrets.token_urlsafe(18)
    links[token] = record
    _write_raw(links)
    return _public(record, token)


def create(brain: str, path: str, nhan: str = '') -> dict:
    """Create the link of a file, or return the one it already has. The record carries `token`."""
    owner = str(brain or 'brain')
    target = _norm_path(path)
    if not target:
        raise ValueError(localefmt.chu('Thiếu đường dẫn file', 'Missing file path'))
    with _STORE_LOCK:
        links = _read_raw()
        token, existing = _file_link(links, owner, target)
        if existing is not None:
            return _public(existing, token)
        record = {'brain': owner, 'path': target, 'nhan': str(nhan or ''), 'tao_luc': time.time()}
        return _add(links, record)


def _find(links: dict, address: str):
    """(token, record) for an address: either the random token itself or a custom slug, in any
    letter case."""
    direct = links.get(address)
    if address in links and isinstance(direct, dict):
        return address, direct
    wanted = address.lower()
    if SLUG_RE.match(wanted):
        for token, record in links.items():
            if isinstance(record, dict) and record.get('slug') == wanted:
                return token, record
    return _MISSING


def get(token: str) -> dict | None:
    """The record behind an address, or None. This is the ONLY way in for the public route.

    `token` is what the URL holds: the random token, or the custom slug set on the Share links
    page. The record always carries the random `token`, the internal id stats and the dashboard
    use."""
    address = str(token or '').strip()
    found, record = _find(_read_raw(), address) if address else _MISSING
    usable = False
    if isinstance(record, dict):
        usable = record.get('session_id') if is_conversation(record) else record.get('path')
    return _public(record, found) if usable else None


def remove(token: str) -> bool:
    """Revoke a link: from now on it answers 404 for everyone."""
    key = str(token or '').strip()
    with _STORE_LOCK:
        links = _read_raw()
        present = key in links
        if present:
            del links[key]
            _write_raw(links)
    return present


def rename(token: str, nhan: str) -> dict | None:
    """Change a link's display name. Empty drops the custom name and the page falls back to the
    file's own title. Returns the updated record, or None for an unknown token. Token and path
    stay the same, so links already sent keep working."""
    key = str(token or '').strip()
    name = _clean_name(nhan)
    with _STORE_LOCK:
        links = _read_raw()
        record = links.get(key)
        if not isinstance(record, dict):
            return None
        record['nhan'] = name
        _write_raw(links)
        return _public(record, key)


def slugify(text: str) -> str:
    """'Vibecode Naota GitHub!' -> 'vibecode-naota-github', with Vietnamese marks removed
    (đ -> d)."""
    decomposed = unicodedata.normalize('NFD', str(text or ''))
    decomposed = decomposed.replace('đ', 'd').replace('Đ', 'D')
    plain = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn').lower()
    dashed = re.sub(r'[^a-z0-9]+', '-', plain).strip('-')
    return re.sub(r'-{2,}', '-', dashed)[:SLUG_MAX].strip('-')


def _slug_taken(links: dict, own_token: str, slug: str) -> bool:
    for token, record in links.items():
        if token == own_token:
            continue
        if token.lower() == slug or (isinstance(record, dict) and record.get('slug') == slug):
            return True
    return False


def set_slug(token: str, slug: str) -> dict | None:
    """Set a link's custom address, or clear it when `slug` is empty. Returns the updated record,
    None for an unknown token; raises ValueError when the slug is too short or already used."""
    key = str(token or '').strip()
    typed = str(slug or '').strip()
    wanted = slugify(typed)
    if typed and len(wanted) < SLUG_MIN:
        raise ValueError(
            localefmt.chu(
                f'Đường dẫn cần ít nhất {SLUG_MIN} chữ hoặc số',
                f'The address needs at least {SLUG_MIN} letters or digits',
            )
        )
    with _STORE_LOCK:
        links = _read_raw()
        record = links.get(key)
        if not isinstance(record, dict):
            return None
        if not wanted:
            record.pop('slug', None)
        elif _slug_taken(links, key, wanted):
            raise ValueError(
                localefmt.chu(
                    'Đường dẫn này đã có link khác dùng',
                    'Another link already uses this address',
                )
            )
        else:
            record['slug'] = wanted
        _write_raw(links)
        return _public(record, key)


def public_path(ban) -> str:
    """The address to give out: /s/<slug> when the link has one, otherwise /s/<token>."""
    address = str(ban.get('slug') or '') or str(ban.get('token') or '')
    return f'/s/{address}'


def list_links(brain: str = '') -> list:
    """All live links, newest first; only that brain's when `brain` is given."""
    wanted = [
        _public(record, token)
        for token, record in _read_raw().items()
        if isinstance(record, dict) and (not brain or record.get('brain') == brain)
    ]
    return sorted(wanted, key=lambda link: link.get('tao_luc') or 0, reverse=True)


def for_file(brain: str, path: str) -> dict | None:
    """The existing link of exactly this file, or None, so the Share button knows its state."""
    token, record = _file_link(_read_raw(), str(brain or 'brain'), _norm_path(path))
    return None if record is None else _public(record, token)


def is_conversation(ban) -> bool:
    return isinstance(ban, dict) and ban.get('loai') == KIND_CONVERSATION


def create_conversation(session_id: str, brain: str = '', nhan: str = '', moc=None) -> dict:
    """Create the link of a conversation, or MOVE the cut-off of its existing link to `moc`
    (the token stays)."""
    session = str(session_id or '').strip()
    if not session:
        raise ValueError(localefmt.chu('Thiếu mã hội thoại', 'Missing conversation id'))
    cutoff = list(moc) if moc else None
    with _STORE_LOCK:
        links = _read_raw()
        token, existing = _conversation_link(links, session)
        if existing is not None:
            existing['moc'] = cutoff
            existing['cap_nhat_luc'] = time.time()
            _write_raw(links)
            return _public(existing, token)
        record = {
            'loai': KIND_CONVERSATION,
            'session_id': session,
            'brain': str(brain or ''),
            'path': '',
            'nhan': _clean_name(nhan),
            'moc': cutoff,
            'tao_luc': time.time(),
        }
        return _add(links, record)


def for_conversation(session_id: str) -> dict | None:
    """The existing link of this conversation, or None."""
    token, record = _conversation_link(_read_raw(), str(session_id or '').strip())
    return None if record is None else _public(record, token)
