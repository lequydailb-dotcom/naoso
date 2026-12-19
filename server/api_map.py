"""Endpoint map of a custom API connection, kept as one JSON file per connection.

Connections built from the `http-api` card expose a single tool, `api_request`. To help the model
pick the right call, this module stores every endpoint the API documents (api_spec.py turns its
OpenAPI, Swagger or Postman file into rows), lets `api_search` look them up, and flags each
endpoint that a real call has answered with a 2xx as "verified".

Location: STATE_DIR/api_maps/<conn_id>.json. Top-level keys: version (1), title, kind, sources
(each with kind, source, url, fetched_at), truncated, auth (style, note, apply), operations and
updated_at.

Guarantees (checked by tests/python/test_api_map.py, section B):
- For one "METHOD path", a preset row beats an openapi row, which beats a learned row. Refreshing a
  source swaps out that source's rows only, and the verified flag survives the refresh.
- Secrets never land here: only paths, names and descriptions, no key and no header value.
- Writes go to a temp file then os.replace, all under one lock, so a refresh racing with
  verifications cannot lose or half-write the file. Imports of one connection are serialized.
- The key format guessed from the docs is switched on only for a NEW connection whose owner left
  the format blank. A refresh never switches it on, and keeps it on only while the guess is the same.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import re
import threading
import time
import unicodedata
import weakref
from urllib.parse import urlsplit

import api_spec
import config
import http_api_mcp
import localefmt

MAP_DIR = config.STATE_DIR / 'api_maps'
MAX_MAP_BYTES = 8_000_000
VERSION = 1

_CONN_ID_SHAPE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_SOURCE_RANK = {'preset': 3, 'openapi': 2, 'learned': 1}
_CACHED_MAPS = 8
# Pauses between attempts to swap the temp file in (Windows readers may hold the target briefly).
_REPLACE_PAUSES = (0.05, 0.1, 0.15, 0.2)

_store_lock = threading.Lock()
# conn_id -> ((mtime_ns, size), map, lookup or None). The lookup tables (_make_lookup) are built
# lazily, the first time a search or a match needs them.
_memo: collections.OrderedDict[str, tuple] = collections.OrderedDict()
# event loop -> {conn_id: asyncio.Lock}
_loop_import_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _map_file(conn_id):
    valid = isinstance(conn_id, str) and _CONN_ID_SHAPE.match(conn_id)
    return MAP_DIR / (conn_id + '.json') if valid else None


def _locked(conn_id, work, fallback):
    """Run `work(map file)` holding the store lock; `fallback` straight away for a malformed id."""
    map_file = _map_file(conn_id)
    if map_file is None:
        return fallback
    with _store_lock:
        return work(map_file)


def _dict_ops(api_map) -> list:
    """The operations of a map that are real dicts, in file order."""
    return [entry for entry in (api_map or {}).get('operations') or [] if isinstance(entry, dict)]


def _to_json(api_map) -> str:
    return json.dumps(api_map, ensure_ascii=False)


# Disk and memo (every caller already holds _store_lock) ----------------------------------------


def _read_map(map_file):
    """A freshly parsed map, or None when the file is missing, broken or the wrong shape."""
    try:
        loaded = json.loads(map_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        loaded = None
    usable = isinstance(loaded, dict) and isinstance(loaded.get('operations'), list)
    return loaded if usable else None


def _memo_put(conn_id, stamp, api_map, lookup=None):
    _memo[conn_id] = (stamp, api_map, lookup)
    _memo.move_to_end(conn_id)
    while len(_memo) > _CACHED_MAPS:
        _memo.popitem(last=False)


def _file_stamp(map_file):
    info = map_file.stat()
    return (info.st_mtime_ns, info.st_size)


def _shared_map(conn_id):
    """Parsed map shared between callers; treat it as read-only.

    Each API call checks the map, so re-parsing a big file every time would be wasteful: the copy
    is reused while the file's mtime and size stay the same.
    """
    map_file = _map_file(conn_id)
    try:
        stamp = _file_stamp(map_file) if map_file is not None else None
    except OSError:
        _memo.pop(conn_id, None)
        stamp = None
    if stamp is None:
        return None
    remembered = _memo.get(conn_id)
    if remembered and remembered[0] == stamp:
        _memo.move_to_end(conn_id)
        return remembered[1]
    fresh = _read_map(map_file)
    if fresh is not None:
        _memo_put(conn_id, stamp, fresh)
    return fresh


def _utf8_len(serialized: str) -> int:
    return len(serialized.encode('utf-8'))


def _shrink_to_limit(api_map):
    """(JSON, map) within MAX_MAP_BYTES: bodies go first, then operations from the tail."""
    serialized = _to_json(api_map)
    if _utf8_len(serialized) <= MAX_MAP_BYTES:
        return serialized, api_map
    rows = [dict(entry, body=None) for entry in api_map.get('operations') or []]
    smaller = dict(api_map, truncated=True, operations=rows)
    serialized = _to_json(smaller)
    while rows and _utf8_len(serialized) > MAX_MAP_BYTES:
        share = int(len(rows) * MAX_MAP_BYTES / _utf8_len(serialized) * 0.97)
        rows = rows[: max(0, min(len(rows) - 1, share))]
        smaller = dict(smaller, operations=rows)
        serialized = _to_json(smaller)
    return serialized, smaller


def _swap_in(staged, final):
    for pause in _REPLACE_PAUSES:
        try:
            os.replace(staged, final)
        except PermissionError:
            time.sleep(pause)
        else:
            return
    try:
        os.replace(staged, final)
    except PermissionError:
        staged.unlink(missing_ok=True)
        raise


def _store(conn_id, api_map, carry=None):
    """Write the map of one connection to disk and refresh the memo.

    `carry` is the lookup of the version being re-flagged (mark_verified). It is reused when the
    operation list kept its length, which saves rebuilding it after a flag flip.
    """
    final = _map_file(conn_id)
    if final is None:
        raise ValueError('bad connection id')
    serialized, written = _shrink_to_limit(api_map)
    final.parent.mkdir(parents=True, exist_ok=True)
    staged = final.with_name(final.name + '.tmp')
    staged.write_text(serialized, encoding='utf-8', newline='\n')
    _swap_in(staged, final)
    reused = None
    if carry:
        rows = _dict_ops(written)
        reused = dict(carry, ops=rows) if len(rows) == len(carry['ops']) else None
    _memo_put(conn_id, _file_stamp(final), written, reused)


def _lookup_for(conn_id):
    """Lookup tables of the memoized map, built once per file version; None without a map."""
    api_map = _shared_map(conn_id)
    if api_map is None:
        return None
    stamp, _same, lookup = _memo[conn_id]
    if lookup is None:
        lookup = _make_lookup(api_map)
        _memo[conn_id] = (stamp, api_map, lookup)
    return lookup


# Public store ----------------------------------------------------------------------------------


def load(conn_id: str) -> dict | None:
    """A private copy of the map that callers may edit; None for no map or a malformed id."""
    return _locked(conn_id, _read_map, None)


def save(conn_id: str, data: dict) -> None:
    with _store_lock:
        _store(conn_id, data)


def _remove_files(conn_id, map_file) -> bool:
    _memo.pop(conn_id, None)
    map_file.with_name(map_file.name + '.tmp').unlink(missing_ok=True)
    with contextlib.suppress(FileNotFoundError):
        map_file.unlink()
        return True
    return False


def delete(conn_id: str) -> bool:
    return _locked(conn_id, lambda map_file: _remove_files(conn_id, map_file), False)


# Merge -----------------------------------------------------------------------------------------


def _op_key(entry) -> str:
    verb = str(entry.get('method') or 'GET').upper()
    return verb + ' ' + str(entry.get('path') or '/')


def _blank_map() -> dict:
    return dict(
        version=VERSION,
        title='',
        kind='',
        sources=[],
        truncated=False,
        auth={'style': '', 'note': '', 'apply': False},
        operations=[],
        updated_at=0,
    )


def _incoming_row(entry: dict, source: str) -> dict:
    row = dict(entry, method=str(entry.get('method') or 'GET').upper(), source=source)
    for list_field in ('params', 'tags'):
        row.setdefault(list_field, [])
    # Immutable blanks, so sharing them between rows is safe.
    for field, blank in (('summary', ''), ('operation_id', ''), ('body', None)):
        row.setdefault(field, blank)
    return row


def merge(
    current: dict | None, operations: list, source: str, *, spec_truncated: bool | None = None
) -> dict:
    """Build a new map: `current` minus its `source` rows, plus `operations` unless outranked.

    `spec_truncated` tells whether the description just read was cut short. An import passes it
    and it replaces the previous mark; None leaves the mark alone (merging learned rows does not
    re-read the description).
    """
    previous = current or {}
    merged = {**_blank_map(), **previous}
    if spec_truncated is not None:
        merged['spec_truncated'] = bool(spec_truncated)
    earlier = _dict_ops(previous)
    already_verified = {_op_key(entry) for entry in earlier if entry.get('verified')}
    incoming_rank = _SOURCE_RANK.get(source, 0)
    by_key = {_op_key(entry): dict(entry) for entry in earlier if entry.get('source') != source}
    for entry in (item for item in operations or [] if isinstance(item, dict)):
        row = _incoming_row(entry, source)
        row_key = _op_key(row)
        row['verified'] = bool(row.get('verified')) or row_key in already_verified
        holder = by_key.get(row_key)
        if holder is None or incoming_rank > _SOURCE_RANK.get(holder.get('source'), 0):
            by_key[row_key] = row
    rows = list(by_key.values())
    over_cap = len(rows) > api_spec.MAX_OPERATIONS
    if over_cap:
        rows.sort(key=lambda row: -_SOURCE_RANK.get(row.get('source'), 0))
        rows = rows[: api_spec.MAX_OPERATIONS]
    # Never carried over: "truncated" is the description's own cut or this cap, fresh each time.
    merged.update(
        truncated=over_cap or bool(merged.get('spec_truncated')),
        operations=rows,
        version=VERSION,
        updated_at=time.time(),
    )
    return merged


# Search ----------------------------------------------------------------------------------------


def _strip_marks(raw) -> str:
    """Strip Vietnamese marks so "đơn hàng" and "don hang" compare equal."""
    plain = str(raw).replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFD', plain)
    return ''.join(ch for ch in decomposed if not unicodedata.combining(ch))


def _words(raw) -> list:
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', str(raw or ''))
    pieces = re.split(r'[\W_]+', _strip_marks(spaced).lower())
    return [piece for piece in pieces if piece]


def _word_set(values) -> set:
    found = set()
    for value in values:
        found.update(_words(value))
    return found


def _fields(op):
    """(weight, word set) for each searchable part of one operation."""
    bare_path = re.sub(r'\{[^{}]*\}', ' ', str(op.get('path') or ''))
    param_names = [p.get('name') for p in op.get('params') or [] if isinstance(p, dict)]
    weighted = [
        (3, [bare_path]),
        (2, [op.get('operation_id')]),
        (2, [op.get('summary')]),
        (2, op.get('tags') or []),
        (1, [op.get('method')]),
        (1, param_names),
    ]
    return tuple((weight, _word_set(values)) for weight, values in weighted)


def _near(word: str, vocabulary) -> bool:
    """Prefix match for longer words, so "order" also finds "orders"."""
    return len(word) >= 4 and any(
        len(t) >= 4 and (t.startswith(word) or word.startswith(t)) for t in vocabulary
    )


def _points(words, entry, fields=None) -> float:
    groups = _fields(entry) if fields is None else fields
    score_sum = 0.0
    for weight, vocabulary in groups:
        for word in words:
            if word in vocabulary:
                score_sum += weight
            elif _near(word, vocabulary):
                score_sum += weight / 2
    return score_sum


def _required_inputs(entry) -> list:
    names = [
        p.get('name')
        for p in entry.get('params') or []
        if isinstance(p, dict) and p.get('required')
    ]
    body = entry.get('body')
    if isinstance(body, dict) and body.get('required'):
        names.append('body')
    return [str(name) for name in names if name]


def _result_row(entry) -> dict:
    return dict(
        op=_op_key(entry),
        summary=entry.get('summary') or '',
        required=_required_inputs(entry),
        source=entry.get('source') or '',
        verified=bool(entry.get('verified')),
    )


def _ranked(entries, field_sets, query, limit) -> list:
    cap = max(1, int(limit or 10))
    words = list(dict.fromkeys(_words(query)))
    if not words:
        return [_result_row(entry) for entry in entries[:cap]]
    hits = []
    for position, (entry, entry_fields) in enumerate(zip(entries, field_sets)):
        gained = _points(words, entry, entry_fields)
        if gained > 0:
            hits.append((-gained, len(str(entry.get('path') or '')), position, entry))
    hits.sort(key=lambda hit: hit[:3])
    return [_result_row(hit[3]) for hit in hits[:cap]]


def search(data: dict | None, query: str, limit: int = 10) -> list[dict]:
    """Compact rows ranked best first; with no query words, the first endpoints in order."""
    entries = _dict_ops(data)
    return _ranked(entries, [_fields(entry) for entry in entries], query, limit)


def search_conn(conn_id: str, query: str, limit: int = 10) -> list[dict]:
    """search() over a connection's stored map, via the memoized lookup.

    The words of each endpoint are extracted once per file version instead of once per query.
    Blocking: run it in a thread.
    """
    lookup = _locked(conn_id, lambda _file: _lookup_for(conn_id), None)
    return _ranked(lookup['ops'], lookup['fields'], query, limit) if lookup else []


# Matching a request to an endpoint -------------------------------------------------------------


def _normal_path(path) -> str:
    cleaned = str(path or '').split('#', 1)[0].split('?', 1)[0].strip()
    absolute_url = re.match(r'^[A-Za-z][A-Za-z0-9+.-]*://', cleaned)
    if not absolute_url and not cleaned.startswith('/'):
        cleaned = '/' + cleaned
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip('/') or '/'
    return cleaned


def _template_re(path):
    pattern = []
    for piece in re.split(r'(\{[^{}/]+\})', _normal_path(path)):
        is_variable = piece.startswith('{') and piece.endswith('}')
        pattern.append('[^/]+' if is_variable else re.escape(piece))
    return re.compile(''.join(pattern))


def _make_lookup(api_map) -> dict:
    """Search words per endpoint, plus tables for matching requests.

    Exact paths go in a dict. Templates are compiled and grouped by (method, number of "/"): a
    variable never contains "/", so only templates with the request's segment count can match.
    """
    entries = _dict_ops(api_map)
    exact = {}
    templates = collections.defaultdict(list)
    for position, entry in enumerate(entries):
        verb = str(entry.get('method') or '').upper()
        clean = _normal_path(entry.get('path'))
        exact.setdefault((verb, clean), position)
        variables = clean.count('{')
        if variables:
            group_key = (verb, clean.count('/'))
            templates[group_key].append((variables, position, _template_re(clean)))
    # Fewest variables first, then file order: the same preference as _best_match.
    for candidates in templates.values():
        candidates.sort(key=lambda candidate: candidate[:2])
    return {
        'ops': entries,
        'fields': [_fields(entry) for entry in entries],
        'exact': exact,
        'templates': dict(templates),
    }


def _request_verb(method) -> str:
    return str(method or 'GET').strip().upper() or 'GET'


def _lookup_position(lookup, method, path):
    """Position in lookup["ops"] of the endpoint a request hits, or None; agrees with _best_match."""
    verb, wanted = _request_verb(method), _normal_path(path)
    position = lookup['exact'].get((verb, wanted))
    if position is not None:
        return position
    candidates = lookup['templates'].get((verb, wanted.count('/')), ())
    return next((pos for _vars, pos, rx in candidates if rx.fullmatch(wanted)), None)


def _best_match(api_map, method, path):
    verb, wanted = _request_verb(method), _normal_path(path)
    chosen, chosen_vars = None, None
    same_verb = (
        entry
        for entry in (api_map or {}).get('operations') or []
        if isinstance(entry, dict) and str(entry.get('method') or '').upper() == verb
    )
    for entry in same_verb:
        clean = _normal_path(entry.get('path'))
        if clean == wanted:
            return entry
        variables = clean.count('{')
        fewer = chosen_vars is None or variables < chosen_vars
        if variables and fewer and _template_re(clean).fullmatch(wanted):
            chosen, chosen_vars = entry, variables
    return chosen


def match(data: dict | None, method: str, path: str) -> dict | None:
    """Endpoint a real request hits: the exact path, else the template with fewest variables."""
    found = _best_match(data, method, path)
    return dict(found) if found else None


def _verb_and_path(op):
    head, _sep, tail = str(op or '').strip().partition(' ')
    if tail:
        return head, tail.strip()
    return 'GET', head.strip()


def detail(data: dict | None, op: str) -> dict | None:
    """The full row for "METHOD path"; a concrete path resolves to its template."""
    verb, path = _verb_and_path(op)
    return match(data, verb, path)


def detail_conn(conn_id: str, op: str) -> dict | None:
    """detail() over a connection's stored map, via its lookup. Blocking: run it in a thread."""
    lookup = _locked(conn_id, lambda _file: _lookup_for(conn_id), None)
    position = _lookup_position(lookup, *_verb_and_path(op)) if lookup else None
    return None if position is None else dict(lookup['ops'][position])


def operation_count(conn_id: str) -> int | None:
    """How many endpoints the stored map has; None when there is no map."""
    stored = _locked(conn_id, lambda _file: _shared_map(conn_id), None)
    return len(_dict_ops(stored)) if stored is not None else None


def _flag_verified(conn_id, map_file, method, path) -> bool:
    lookup = _lookup_for(conn_id)
    position = _lookup_position(lookup, method, path) if lookup else None
    if position is None or lookup['ops'][position].get('verified'):
        return False
    # Edit a private copy from disk; the memoized one is shared with readers.
    private = _read_map(map_file)
    rows = _dict_ops(private)
    target = rows[position] if position < len(rows) else None
    # The file may have changed since the lookup was built: flip only the very same endpoint.
    flips = (
        target is not None
        and not target.get('verified')
        and _op_key(target) == _op_key(lookup['ops'][position])
    )
    if flips:
        target['verified'] = True
        # Only a flag changed, so the current lookup stays valid.
        _store(conn_id, private, carry=lookup)
    return flips


def mark_verified(conn_id: str, method: str, path: str) -> bool:
    """Flag the endpoint a 2xx call just reached. True only when this call set the flag."""
    return _locked(conn_id, lambda map_file: _flag_verified(conn_id, map_file, method, path), False)


def _switch_off_guess(conn_id, map_file) -> bool:
    stored = _read_map(map_file)
    applied = bool(stored) and bool((stored.get('auth') or {}).get('apply'))
    if applied:
        stored['auth'] = {**stored['auth'], 'apply': False}
        _store(conn_id, stored)
    return applied


def stop_applying(conn_id: str) -> bool:
    """The connection now points at another host: stop using the key format guessed for the old one."""
    return _locked(conn_id, lambda map_file: _switch_off_guess(conn_id, map_file), False)


def applied_auth_style(conn_id: str) -> str:
    """The guessed key format if it is switched on for this connection, otherwise ""."""
    stored = _locked(conn_id, lambda _file: _shared_map(conn_id), None)
    auth = (stored or {}).get('auth') or {}
    return str((auth.get('style') if auth.get('apply') else '') or '')


# Status and import -----------------------------------------------------------------------------


def _ask_connection_store(question, fallback):
    """`question(mcp_store)`, or `fallback` when the store raises."""
    import mcp_store

    try:
        return question(mcp_store)
    except Exception:  # noqa: BLE001 - the store being unreadable must not break the map
        return fallback


def _credentials(conn_id) -> dict:
    return _ask_connection_store(lambda store: store.connection_secrets(conn_id), {}) or {}


def _connection_exists(conn_id) -> bool:
    # Unknown (the store failed) counts as present: write, as before this check was added.
    found = _ask_connection_store(lambda store: store.get_connection(conn_id), True)
    return found is not None


# Reason codes for a missing key format; the dashboard card words them in the owner's language.
_REASONS = {
    api_spec.NOTE_SEVERAL: 'several',
    api_spec.NOTE_PACK: 'pack',
    api_spec.NOTE_UNSUPPORTED: 'unsupported',
}


def _host_of(base_url) -> str:
    try:
        host = urlsplit(str(base_url or '')).hostname
    except ValueError:
        host = None
    return (host or '').lower()


def status(conn_id: str) -> dict:
    """Summary for the connection card. Holds no secret: only counts, names and the target host."""
    stored = _locked(conn_id, lambda _file: _shared_map(conn_id), None) or {}
    creds = _credentials(conn_id) if _map_file(conn_id) is not None else {}
    entries = _dict_ops(stored)
    auth = stored.get('auth') or {}
    sources = [entry for entry in stored.get('sources') or [] if isinstance(entry, dict)]
    last_url = sources[-1].get('url') if sources else ''
    note = str(auth.get('note') or '')
    per_source = collections.Counter(str(entry.get('source') or '') for entry in entries)
    return {
        'exists': bool(stored),
        'operations': len(entries),
        'by_source': dict(per_source),
        'verified': len([entry for entry in entries if entry.get('verified')]),
        'kind': stored.get('kind') or '',
        'title': stored.get('title') or '',
        'source_url': last_url or '',
        'truncated': bool(stored.get('truncated')),
        'auth_style': str(auth.get('style') or ''),
        'auth_applied': bool(auth.get('apply')),
        'auth_note': note,
        'auth_reason': _REASONS.get(note, ''),
        'auth_owner': bool(str(creds.get('auth_style') or '').strip()),
        'host': _host_of(creds.get('base_url')),
        'updated_at': stored.get('updated_at') or 0,
    }


def _connection_import_lock(conn_id):
    per_loop = _loop_import_locks.setdefault(asyncio.get_running_loop(), {})
    if conn_id not in per_loop:
        per_loop[conn_id] = asyncio.Lock()
    return per_loop[conn_id]


def _failure(message: str) -> dict:
    return {'ok': False, 'error': message}


def _unreadable(why: str) -> dict:
    return _failure(
        localefmt.chu(
            'Không đọc được file mô tả API ({why}).',
            'Could not read the API description ({why}).',
            why=why,
        )
    )


def _apply_guess(style: str, old_auth: dict, *, new: bool, owner_style: bool) -> bool:
    """Whether the key format read from the docs should be used for calls."""
    kept = bool(old_auth.get('apply')) and old_auth.get('style') == style
    return bool(style) and not owner_style and (new or kept)


def _save_import(conn_id, described, spec_url, *, new, owner_style) -> bool:
    """Merge a parsed description into the stored map. False when the connection is gone."""
    with _store_lock:
        # Reading the description can take ~90 s, and the connection may be deleted meanwhile. The
        # check runs under the lock: deletion removes the connection before its map (purge.py),
        # so a map written before this point is cleaned by that deletion and none comes after.
        if not _connection_exists(conn_id):
            return False
        before = _read_map(_map_file(conn_id))
        updated = merge(
            before, described['operations'], 'openapi', spec_truncated=described['truncated']
        )
        previous = before or {}
        updated['title'] = described['title']
        updated['kind'] = described['kind']
        kept_sources = [
            entry
            for entry in previous.get('sources') or []
            if isinstance(entry, dict) and entry.get('source') != 'openapi'
        ]
        kept_sources.append(
            dict(kind=described['kind'], source='openapi', url=spec_url, fetched_at=time.time())
        )
        updated['sources'] = kept_sources
        guess = described['auth']
        use = _apply_guess(
            guess['style'], previous.get('auth') or {}, new=new, owner_style=owner_style
        )
        updated['auth'] = {'style': guess['style'], 'note': guess['note'], 'apply': use}
        _store(conn_id, updated)
        return True


async def import_for_connection(conn_id: str, *, new: bool) -> dict:
    """Fetch the API's own description and save it as this connection's map."""
    if _map_file(conn_id) is None:
        return _failure(localefmt.chu('Mã kết nối không hợp lệ.', 'Invalid connection id.'))
    async with _connection_import_lock(conn_id):
        if new:
            # New connection, or the host changed: it is a different API. Nothing from an old map
            # survives (endpoints, verified flags, learned rows), and a failed import leaves no map
            # behind instead of the stale one.
            await asyncio.to_thread(delete, conn_id)
        creds = _credentials(conn_id)
        spec_doc, spec_url, problem = await api_spec.fetch_spec(creds)
        if spec_doc is None:
            return _failure(problem)
        hidden = http_api_mcp._secret_values(creds)
        base_url = str(creds.get('base_url') or '')
        try:
            described = await asyncio.to_thread(_parse_scrubbed, spec_doc, base_url, hidden)
        except (api_spec.SpecError, RecursionError) as exc:
            return _unreadable(str(exc)[:120])
        except Exception as exc:  # noqa: BLE001 - someone else's file: an odd shape must not 500
            return _unreadable(type(exc).__name__)
        owner_style = bool(str(creds.get('auth_style') or '').strip())
        saved = await asyncio.to_thread(
            _save_import, conn_id, described, spec_url, new=new, owner_style=owner_style
        )
        if not saved:
            return _failure(localefmt.chu('Kết nối này đã bị xoá.', 'This connection was deleted.'))
    summary = await asyncio.to_thread(status, conn_id)
    return {'ok': True, **summary}


def _blank_secrets(node, values):
    if isinstance(node, str):
        return http_api_mcp._scrub(node, values)
    if isinstance(node, list):
        return [_blank_secrets(item, values) for item in node]
    if not isinstance(node, dict):
        return node
    cleaned = {}
    for name, value in node.items():
        new_name = _blank_secrets(name, values) if isinstance(name, str) else name
        cleaned[new_name] = _blank_secrets(value, values)
    return cleaned


def _parse_scrubbed(spec_doc, base_url, values):
    """Parse a description and blank every secret quoted in it.

    Exported collections often embed the real key in an example, and the map is stored in plain
    text and shown to the model.
    """
    described = api_spec.parse_document(spec_doc, base_url)
    return _blank_secrets(described, values) if any(values) else described
