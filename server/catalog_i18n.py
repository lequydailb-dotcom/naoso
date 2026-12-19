"""Translations of the Connections catalog's DISPLAY text, laid over it when the UI asks.

`system/mcp-catalog.json` is written in Vietnamese and is the source of truth. Each other language
lives in `system/mcp-catalog.<code>.json`, keyed by connector id and holding display text only:
name, description, group line, permission warning, guide, input labels and placeholders, wizard
steps, setup link labels. A new language is one more data file, no code change.

Why an overlay rather than turning the catalog's own fields into {"vi": ..., "en": ...} maps: other
code reads those fields as plain strings (the description goes into the model's prompt, `category`
is a filter key). Overlaying in ONE place, while the UI copy is built (`mcp_catalog.public_catalog`),
means nothing else has to know translations exist.

Steps and setup links pair with the source by POSITION. When the counts differ (a step added to the
source but not to a translation), the unmatched step keeps its source text and never borrows the
meaning of a neighbouring one; `test_catalog_ban_dich.py` watches the counts."""

import copy
import json
from contextlib import suppress
from pathlib import Path

import lang_registry
import localefmt

_SYSTEM_DIR = Path(__file__).resolve().parent.parent / 'system'
_overlays: dict = {}  # language code -> (mtime, connectors map)

_TEXT_KEYS = ('name', 'description', 'group_line', 'guide', 'risk')
_FIELD_KEYS = ('label', 'placeholder')
_STEP_KEYS = ('text', 'link_label')


def _doc_lop_phu(ma: str) -> dict:
    """The connectors map of `mcp-catalog.<ma>.json`, reread only when the file changes."""
    source = _SYSTEM_DIR / f'mcp-catalog.{ma}.json'
    stamp = None
    with suppress(OSError):
        stamp = source.stat().st_mtime
    if stamp is None:
        return {}  # no translation file for this language
    cached = _overlays.get(ma)
    if cached is None or cached[0] != stamp:
        _overlays[ma] = cached = (stamp, _read_connectors(source))
    return cached[1]


def _read_connectors(source: Path) -> dict:
    # A broken translation file shows the source text instead of taking the page down.
    connectors: dict = {}
    with suppress(Exception):
        connectors = (json.loads(source.read_text(encoding='utf-8')) or {}).get('connectors') or {}
    return connectors


def lop_phu(ma: str) -> dict:
    """The translation overlay for language `ma`. The catalog's own language needs none. A language
    without a file of its own uses DU_PHONG_GIAO_DIEN's, the same fallback the dashboard text uses."""
    code = lang_registry.chuan_hoa(ma) or lang_registry.MAC_DINH
    if code == lang_registry.MAC_DINH:
        return {}  # the catalog is already written in this language
    fallback_code = lang_registry.DU_PHONG_GIAO_DIEN
    fallback = {} if fallback_code == lang_registry.MAC_DINH else _doc_lop_phu(fallback_code)
    own = _doc_lop_phu(code)
    if own and own is not fallback:
        # Fall back PER connector: a half-done Thai file shows the English text for what it has
        # not translated yet, not the Vietnamese source.
        return {**fallback, **own}
    return fallback


def _take(translated: dict, target: dict, key: str) -> None:
    """Copy `key` from the translation onto `target` when it holds non-empty text."""
    text = translated.get(key)
    if text and isinstance(text, str):
        target[key] = text


def _take_all(translated, target: dict, keys) -> None:
    for key in keys:
        _take(translated, target, key)


def _overlay_links(entry: dict, links: list) -> None:
    setup = entry.get('setup')
    if not (links and isinstance(setup, dict) and setup.get('links')):
        return
    # `setup` points straight into the cached source catalog: copy it before writing, or the
    # English text sticks to the catalog and the next Vietnamese request comes out in English.
    entry['setup'] = copy.deepcopy(setup)
    for link, translated in zip(entry['setup']['links'], links):
        if isinstance(link, dict) and isinstance(translated, dict):
            _take(translated, link, 'label')


def _overlay_entry(entry: dict, translated: dict) -> None:
    _take_all(translated, entry, _TEXT_KEYS)
    by_field = translated.get('fields') or {}
    for field in entry.get('fields') or []:
        _take_all(by_field.get(field.get('key')) or {}, field, _FIELD_KEYS)
    for step, step_text in zip(entry.get('steps') or [], translated.get('steps') or []):
        if isinstance(step_text, dict):
            _take_all(step_text, step, _STEP_KEYS)
    _overlay_links(entry, ((translated.get('setup') or {}).get('links')) or [])


def phu(muc: list, ma: str | None = None) -> list:
    """Lay the translation over the connector list built for the UI. The source data is untouched."""
    overlay = lop_phu(localefmt.ngon_ngu_giao_dien() if ma is None else ma)
    for entry in muc if overlay else ():
        translated = overlay.get(entry.get('id'))
        if isinstance(translated, dict):
            _overlay_entry(entry, translated)
    return muc  # the same list, entries rewritten in place
