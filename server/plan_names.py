"""Plan names as vendors sell them today, from a catalog kept in naota-store.

Claude Code is the only engine that reports a plan's selling name (`planDisplayName`, read by
`plan_limits.ten_goi_claude`). Codex reports a code that has drifted from the name (`prolite` is the
$100 tier, `pro` the renamed $200 one), and Grok and Antigravity say little or nothing. Hard-coding
a table would mean a NAOTA release every time a vendor renames a plan, so the table is the
`plan-names.json` file beside `index.json` in naota-store: the store owner edits it, every machine
picks it up here.

Cost: one file of about 2 KB every 6 hours, downloaded on a background thread. A read never waits
for the network. It answers from the cached copy (or with nothing) and, when that copy is stale,
starts a single refresh for next time. A failed download keeps the old copy and backs off for 30
minutes.

Callers (`plan_limits.ten_goi`) prefer the vendor's own name, then this catalog, then a tidied
version of the code."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
import urllib.parse

import config

CACHE = config.STATE_DIR / 'plan-names-cache.json'
TTL = 6 * 3600  # a cached catalog older than this is refreshed
_BACKOFF = 30 * 60  # wait this long after a failed download
_FORMAT_TAG = 'naota-plan-names'
_NEWEST_FORMAT = 1
_PROVIDERS = ('claude', 'codex', 'grok', 'agy')
_SIZE_CAP = 64 * 1024
_CODES_PER_PROVIDER = 200
_NAME_CHARS = ' .+-'

_LOCK = threading.Lock()
# mem: the catalog document in memory; running: a refresh thread is alive; fail_at: last failure.
_STATE = {'mem': None, 'running': False, 'fail_at': 0.0}


def ten_hop_le(name) -> bool:
    """Whether `name` is an acceptable plan name, the rule Claude Code uses for
    `plan_display_name` and naota-store's checker uses too: 1 to 40 letters, digits, spaces or
    `.+-`, starting with a letter or digit and ending with one (or with `+`)."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= 40
        and name[0].isalnum()
        and (len(name) == 1 or name[-1].isalnum() or name[-1] == '+')
        and all(ch.isalnum() or ch in _NAME_CHARS for ch in name)
    )


def _valid_code(code: str) -> bool:
    return 0 < len(code) <= 64 and all(ch == '_' or ch.isalnum() for ch in code)


def _clean_table(table: dict) -> dict:
    """The valid `{code: name}` pairs of one provider (first 200 entries only)."""
    kept = {}
    for raw_code, name in list(table.items())[:_CODES_PER_PROVIDER]:
        code = str(raw_code or '').strip().lower()
        if _valid_code(code) and ten_hop_le(name):
            kept[code] = name.strip()
    return kept


def lam_sach(doc) -> dict:
    """Keep only well formed `{provider: {code: name}}` entries; anything else is dropped unseen."""
    readable = (
        isinstance(doc, dict)
        and doc.get('format') == _FORMAT_TAG
        and int(doc.get('format_version') or 0) <= _NEWEST_FORMAT
    )
    providers = doc.get('providers') if readable else None
    if not isinstance(providers, dict):
        providers = {}
    catalog = {}
    for provider in _PROVIDERS:
        table = providers.get(provider)
        cleaned = _clean_table(table) if isinstance(table, dict) else {}
        if cleaned:
            catalog[provider] = cleaned
    return catalog


def url_danh_ba() -> str:
    """Where `plan-names.json` lives: beside the pack catalog this machine uses."""
    # `NAOTA_PLAN_NAMES_URL` overrides it, and setting it empty switches the catalog off.
    override = os.environ.get('NAOTA_PLAN_NAMES_URL')
    if override is not None:
        return override.strip()
    try:
        from packs_store import url_kho

        return urllib.parse.urljoin(url_kho(), 'plan-names.json')
    except Exception:  # noqa: BLE001 - no store configured means no catalog
        return ''


def _read_cache() -> dict:
    """The saved catalog document, {} when missing or unreadable."""
    try:
        doc = json.loads(CACHE.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001 - a missing or broken cache simply means no copy yet
        doc = None
    return doc if isinstance(doc, dict) else {}


def _ghi_cache(doc: dict) -> None:
    """Save the catalog document atomically; a disk error just leaves the old file."""
    staging = CACHE.with_suffix('.json.tmp')
    with contextlib.suppress(OSError):
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        staging.replace(CACHE)


def _download(url: str) -> dict | None:
    """Fetch and clean the catalog at `url`; None (and a back-off mark) when that fails."""
    try:
        from packs_fetch import tai

        body = asyncio.run(tai(url, tran=_SIZE_CAP))
        providers = lam_sach(json.loads(body.decode('utf-8')))
    except Exception:  # noqa: BLE001 - keep the old copy, retry after the back-off
        _STATE['fail_at'] = time.time()
        return None
    return {'fetched_at': time.time(), 'url': url, 'providers': providers}


def lam_moi(u: str = '') -> bool:
    """Download the catalog right now (blocking). True when a valid copy was saved."""
    url = u or url_danh_ba()
    doc = _download(url) if url else None
    if doc is not None:
        _ghi_cache(doc)
        _STATE['mem'] = doc
    return doc is not None


def _refresh_worker(url: str) -> None:
    try:
        lam_moi(url)
    finally:
        _STATE['running'] = False


def _lam_moi_nen(url: str) -> None:
    """Start one background refresh unless one is already running."""
    with _LOCK:
        busy = _STATE['running']
        _STATE['running'] = True
    if not busy:
        worker = threading.Thread(
            target=_refresh_worker, args=(url,), name='plan-names', daemon=True
        )
        worker.start()


def _document_for(url: str) -> dict:
    """The in-memory catalog for `url`, loading the saved copy when memory holds another URL."""
    doc = _STATE['mem']
    if doc is not None and doc.get('url') == url:
        return doc
    saved = _read_cache()
    doc = saved if saved.get('url') == url else {}
    _STATE['mem'] = doc
    return doc


def bang(now: float | None = None) -> dict:
    """The cached `{provider: {code: name}}`, answered without waiting for the network."""
    # A stale or missing copy starts one background refresh; this call still answers with what
    # it has.
    moment = time.time() if now is None else now
    url = url_danh_ba()
    doc = _document_for(url) if url else {}
    stale = moment - float(doc.get('fetched_at') or 0) >= TTL
    if url and stale and moment - _STATE['fail_at'] >= _BACKOFF:
        _lam_moi_nen(url)
    return doc.get('providers') or {}


def ten(provider: str, code: str) -> str:
    """The catalog name of one provider's plan code, or ''."""
    key = str(code or '').strip().lower()
    if key and provider in _PROVIDERS:
        return (bang().get(provider) or {}).get(key, '')
    return ''
