"""The pack store: one public index file, fetched, cached, and failing gracefully.

What "the store" means in Naota
-------------------------------
A single JSON file hosted somewhere public (by default the publisher's GitHub repo). There is
no server to run, no database, no account: editing that file changes the store.

That is enough because the store does exactly ONE job, helping people FIND packs. The hard
part (opening, inspecting, asking, installing, removing cleanly) is `pack_install`, which does
not care where a pack came from.

Fetched on the SERVER, not in the browser
-----------------------------------------
In order of importance: the SSRF guard lives on the server, so downloads must go through it;
the browser would hit CORS on most hosts; and a private store needing a token later must never
put that token into JavaScript.

The index is UNTRUSTED DATA
---------------------------
`name` and `description` go straight into the UI, and a pack's tool descriptions go straight
into the tool list of engines holding Bash. So lengths are capped, types forced, and no unknown
field ever reaches anywhere meaningful. `_lam_sach` is the only place deciding which fields
survive.

Failing gracefully
------------------
Three outcomes, none of them an error dumped on the user: with a cache the grid still draws,
with a line saying the data is old; with no cache an empty state says packs can still be
installed from a file; an unknown `format_version` says plainly that a newer Naota is needed
instead of half-reading and showing wrong data.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urljoin, urlparse

from config import STATE_DIR
import localefmt

CACHE = STATE_DIR / 'packs-store-cache.json'
TTL = 6 * 60 * 60
FORMAT = 'naota-pack-index'
FORMAT_VERSION = 1

# Default store; the owner can point Settings at another one.
#
# It lives in its OWN repo, not in the NAOTA repo, and that is the point of this layer: adding a
# pack never needs an app release. The publisher pushes to `naota-store` and every running Naota
# sees it on its next catalog refresh. A separate repo also lets strangers contribute through a
# Pull Request that the store owner reviews, without write access to Naota's source.
STORE_MAC_DINH = 'https://raw.githubusercontent.com/vuongtex/naota-store/main/index.json'

# What a store entry provides; this splits the grid into the Assistants / Skills / Workflows /
# Tools tabs. Like `tier` it is only the publisher's CLAIM, used for filtering and labels: the
# truth comes from `pack_install.soi` on the downloaded files, and the confirm screen follows
# that. Unknown values fall back to "bundle" instead of being dropped: a card under the wrong
# filter beats a card that vanishes from the store with no explanation.
KINDS = ('agent', 'skill', 'workflow', 'tool', 'connector', 'bundle')

MAX_MO_TA = 300  # description length
MAX_TEN = 120  # default cap for short text fields
MAX_GOI = 500  # packs read from one index

_INDEX_BYTES = 4 * 1024 * 1024
_REPO_RE = re.compile(r'^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$')
_REF_RE = re.compile(r'^[A-Za-z0-9._/-]{1,100}$')
_COMMIT_RE = re.compile(r'^[0-9a-f]{7,40}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_ICON_SUFFIXES = ('.png', '.webp', '.jpg', '.jpeg', '.gif')
_ABSOLUTE_PREFIXES = ('http:', 'https:', '//', '/', 'data:')


def _text(value, limit=MAX_TEN) -> str:
    return ('' if value is None else str(value))[:limit]


def _localized(value, limit=MAX_TEN) -> dict:
    """`name`/`description` may be a plain string or a {language: text} map; normalise and cap."""
    if not isinstance(value, dict):
        single = _text(value, limit)
        return {'en': single} if single else {}
    pairs = list(value.items())[:12]
    return {_text(lang, 8): _text(text, limit) for lang, text in pairs if text}


def _matched(pattern, value: str) -> str:
    return value if pattern.match(value) else ''


def _upstream(v) -> dict:
    """The `upstream` block of an entry that tracks its author's GitHub repo.

    The store shows it as a "Follows the source repo" line linking to github.com/<repo>, so the
    repo must be a plain owner/name before it becomes a link; anything else drops the whole field
    and the card looks like an ordinary pack. The store refreshes these packs from the source
    daily (naota-store `tools/theo-goc.py`); updating still goes through the confirm screen.
    """
    if not isinstance(v, dict):
        return {}
    repo = _text(v.get('repo'), 201)
    if '..' in repo or not _REPO_RE.match(repo):
        return {}
    return {
        'repo': repo,
        'ref': _matched(_REF_RE, _text(v.get('ref'), 100)),
        'commit': _matched(_COMMIT_RE, _text(v.get('commit'), 40).lower()),
        'synced': _matched(_DATE_RE, _text(v.get('synced'), 10)),
    }


def _short_list(values, count: int) -> list:
    """Up to `count` non-empty ids (64 chars each) from a list written by a stranger."""
    return [_text(item, 64) for item in values[:count] if _text(item, 64)]


def _download_block(raw: dict) -> dict:
    size_text = str(raw.get('size') or '0')
    return {
        'url': _text(raw.get('url'), 500),
        'sha256': _text(raw.get('sha256'), 64),
        'size': int(raw.get('size') or 0) if size_text.isdigit() else 0,
    }


def _lam_sach(m: dict) -> dict:
    """Keep only the fields Naota knows how to use; anything else is dropped here for good.

    This is the boundary between "data someone else wrote" and "what Naota shows".
    """
    kind = _text(m.get('kind'), 16)
    replaces = m.get('replaces')
    # Slice before the type check, as the original reader did: a non-sequence still fails loudly.
    replaced_ids = (replaces or [])[:10]
    listing = m.get('listing') or {}
    return {
        'id': _text(m.get('id'), 64),
        'name': _localized(m.get('name')),
        'description': _localized(m.get('description'), MAX_MO_TA),
        'version': _text(m.get('version'), 32),
        'author': {'name': _text((m.get('author') or {}).get('name'), 64)},
        'kind': kind if kind in KINDS else 'bundle',
        # Connector ids this pack supplies, so the store can avoid showing TWO cards for one
        # service while the app still ships its own. Capped in count and length like the rest.
        'provides': {
            'connectors': _short_list((m.get('provides') or {}).get('connectors') or [], 50)
        },
        # Old pack ids this one replaces (a renamed pack): machines with the old id see an update.
        'replaces': _short_list(replaced_ids, 10) if isinstance(replaces, list) else [],
        'category': _text(m.get('category'), 32),
        'category_label': _localized(m.get('category_label'), 40),
        # `tier` is DECLARED by the publisher, for filters and labels only. The installer works
        # out the real tier from the downloaded files (`pack_install.soi`), so a pack declaring
        # one thing and shipping another still gets a truthful confirm screen.
        'tier': 'code' if str(m.get('tier')) == 'code' else 'data',
        'verified': bool(m.get('verified')),
        'updated': _text(m.get('updated'), 32),
        'homepage': _text(m.get('homepage'), 300),
        'upstream': _upstream(m.get('upstream')),
        # Card logo: a path RELATIVE to the index (like `download.url`), resolved in `lay()`.
        # Absolute URLs are refused so a store entry cannot become a beacon to a third-party host
        # every time the grid draws. `veAvatar` (packs.js) draws an <img> for https: values and
        # falls back to a letter tile otherwise.
        'icon': _text(m.get('icon'), 300),
        'download': _download_block(m.get('download') or {}),
        # Reserved for paid packs later: present since v1 so that becomes a button, not a
        # format break.
        'listing': {
            'price': listing.get('price') or {},
            'purchase_url': _text(listing.get('purchase_url'), 300),
        },
    }


def _doc_cache() -> dict:
    try:
        data = json.loads(CACHE.read_text(encoding='utf-8'))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(data: dict) -> None:
    staging = CACHE.with_suffix('.json.tmp')
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        staging.replace(CACHE)
    except OSError:
        pass


def url_kho() -> str:
    """The store index URL from Settings, or the default store."""
    try:
        import config as cfgmod

        packs_settings = cfgmod.read_settings().get('packs') or {}
        chosen = (packs_settings.get('store_url') or '').strip()
    except Exception:
        return STORE_MAC_DINH
    return chosen or STORE_MAC_DINH


def _resolve_icon(icon: str, index_url: str) -> str:
    """Only a relative image path that resolves onto the index's own host survives.

    Anything else is cleared and the card shows its letter tile: never an image from a strange host.
    """
    if not icon or icon.startswith(_ABSOLUTE_PREFIXES):
        return ''
    if not icon.lower().endswith(_ICON_SUFFIXES):
        return ''
    absolute = urljoin(index_url, icon)
    return absolute if urlparse(absolute).netloc == urlparse(index_url).netloc else ''


def _parse_index(raw: bytes, index_url: str) -> tuple:
    """Validate a downloaded index and return (packs, store block); raise ValueError if unusable."""
    document = json.loads(raw.decode('utf-8'))
    if not isinstance(document, dict):
        raise ValueError(localefmt.chu('gốc phải là object', 'the root must be an object'))
    if str(document.get('format')) != FORMAT:
        raise ValueError(
            localefmt.chu(
                'tệp này không phải danh mục gói của Naota', 'this file is not a Naota pack catalog'
            )
        )
    version = int(document.get('format_version') or 0)
    if version > FORMAT_VERSION:
        # Half-reading a newer format is a sure way to show wrong data, so say it plainly.
        raise ValueError(
            localefmt.chu(
                f'kho này cần bản Naota mới hơn (định dạng v{version})',
                f'this store needs a newer Naota (format v{version})',
            )
        )
    entries = (document.get('packs') or [])[:MAX_GOI]
    cleaned = [_lam_sach(entry) for entry in entries if isinstance(entry, dict)]
    # Entries without an id or a download are dropped: a card that cannot install is worse than
    # no card.
    usable = [pack for pack in cleaned if pack['id'] and pack['download']['url']]
    for pack in usable:
        link = pack['download']['url']
        if not link.startswith('https://'):
            pack['download']['url'] = urljoin(index_url, link)
        pack['icon'] = _resolve_icon(pack.get('icon') or '', index_url)
    store_block = document.get('store') or {}
    store = {
        'name': _text(store_block.get('name'), 80),
        'url': _text(store_block.get('url'), 300),
    }
    return usable, store


async def lay(lam_moi: bool = False) -> dict:
    """The store's pack list: {ok, packs, store, stale, error, fetched_at, url}.

    `stale=True` means the grid is drawn from old data because a fresh fetch failed. That must be
    said, not hidden: the owner needs to know what they are looking at.
    """
    cache = _doc_cache()
    fresh_enough = time.time() - float(cache.get('fetched_at') or 0) < TTL
    if cache.get('packs') and fresh_enough and not lam_moi:
        return {
            'ok': True,
            'packs': cache['packs'],
            'store': cache.get('store') or {},
            'stale': False,
            'fetched_at': cache.get('fetched_at'),
            'url': url_kho(),
        }

    import packs_fetch

    index_url = url_kho()
    try:
        raw = await packs_fetch.tai(index_url, tran=_INDEX_BYTES)
        packs, store = _parse_index(raw, index_url)
        _write_cache({'fetched_at': time.time(), 'packs': packs, 'store': store, 'url': index_url})
        return {
            'ok': True,
            'packs': packs,
            'store': store,
            'stale': False,
            'fetched_at': time.time(),
            'url': index_url,
        }
    except Exception as error:
        reason = str(error) or type(error).__name__
        if not cache.get('packs'):
            return {
                'ok': False,
                'packs': [],
                'store': {},
                'stale': False,
                'error': reason,
                'url': index_url,
            }
        return {
            'ok': True,
            'packs': cache['packs'],
            'store': cache.get('store') or {},
            'stale': True,
            'error': reason,
            'fetched_at': cache.get('fetched_at'),
            'url': index_url,
        }
