"""Files, links and GitHub repos attached to one assistant (agent).

The project and chat document lists live in SQLite (server/sessions.py). An assistant is a
`.md` file inside the brain, so its documents are stored in that same file instead: exporting
the assistant, copying the brain to another machine or editing the file by hand all keep the
list. Kept in a database, an assistant handed to someone else would arrive empty.

Everything sits under the `assets` frontmatter key, one list per kind:

    assets:
      files:   [{id, path, name, pinned, added_at, description?}, ...]
      links:   [{id, url, label, pinned, added_at, description?}, ...]
      repos:   [{full_name, added_at}, ...]

Each function takes a meta dict and returns a NEW one; the input is never changed. Reading
and writing the file is main.py's job (_read_md/_write_md), so this module needs neither
FastAPI nor a real brain to be tested.

Paths are not validated here: this module does not know which brain the assistant belongs
to. Callers run the brain path guard (main._safe_path) first, as they do for project
documents in sessions.py.
"""

import time
import uuid

# Per-kind limit. The list is injected into the assistant's system prompt on every turn and
# sits in a frontmatter people read by eye, so it must stay short.
TRAN_MOI_LOAI = 50
_NAME_LIMIT = 160
_URL_LIMIT = 2000
# Same cap as a project document note (sessions.PROJECT_ASSET_NOTE_MAX).
DESCRIPTION_MAX = 200
# GitHub repos per assistant. The caller checks and clones each repo (github_repos) before
# it is stored; every private chat with the assistant picks the list up on its next turn.
REPOS_MAX = 10

# kind -> the field that identifies a row of that kind
_KEY_FIELD = {'files': 'path', 'links': 'url'}


def _refuse(vi_text, en_text):
    import localefmt

    raise ValueError(localefmt.chu(vi_text, en_text))


def _basename(path_text):
    return path_text.replace('\\', '/').split('/')[-1]


def _one_line(text):
    return ' '.join(str(text or '').split())[:DESCRIPTION_MAX]


def _as_time(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_row(raw, key_field):
    """Normalise one stored row, or return None for junk (broken hand edit, missing key)."""
    key_value = str(raw.get(key_field) or '').strip() if isinstance(raw, dict) else ''
    if not key_value:
        return None
    added = _as_time(raw.get('added_at'))
    # yaml.safe_dump keeps dict order (sort_keys=False), so the keys are inserted in the
    # order a reader of the frontmatter expects to see them.
    row = {'id': str(raw.get('id') or '').strip() or uuid.uuid4().hex, key_field: key_value}
    if key_field == 'path':
        row['name'] = str(raw.get('name') or '').strip() or _basename(key_value)
    if key_field == 'url':
        row['label'] = str(raw.get('label') or '').strip()
    row['pinned'] = bool(raw.get('pinned'))
    row['added_at'] = added
    # Optional one-line summary of the document (written by Naota, editable by the owner).
    # Left out when empty so files without one read exactly as before.
    note = _one_line(raw.get('description'))
    if note:
        row['description'] = note
    return row


def _rows(meta, kind):
    store = (meta or {}).get('assets')
    stored = store.get(kind) if isinstance(store, dict) else None
    cleaned = (_clean_row(item, _KEY_FIELD[kind]) for item in (stored or []))
    return [row for row in cleaned if row]


def _ordered(rows):
    """Pinned rows first, then newest first: the same order as the project list
    (ORDER BY pinned, added_at), so both lists in one drawer agree."""

    def rank(row):
        return (0 if row.get('pinned') else 1, -float(row.get('added_at') or 0))

    return sorted(rows, key=rank)


def doc(meta) -> dict:
    """The cleaned, ordered {"files": [...], "links": [...]} of an assistant."""
    return {'files': _ordered(_rows(meta, 'files')), 'links': _ordered(_rows(meta, 'links'))}


def _with_assets(meta, files, links, repo_rows=None) -> dict:
    """A new meta carrying the given lists. When all are empty the `assets` key is removed
    rather than left behind as an empty shell in a file people read.

    `repo_rows=None` keeps the assistant's current repos (file and link edits pass through)."""
    result = dict(meta or {})
    if repo_rows is None:
        repo_rows = repos(meta)
    if not (files or links or repo_rows):
        result.pop('assets', None)
        return result
    store = {'files': files, 'links': links}
    if repo_rows:
        store['repos'] = repo_rows
    result['assets'] = store
    return result


def repos(meta) -> list:
    """[{"full_name", "added_at"}] of an assistant, oldest first. Rows a hand edit broke and
    repeated names (case-insensitive) are dropped."""
    store = (meta or {}).get('assets')
    stored = store.get('repos') if isinstance(store, dict) else None
    found = []
    known = set()
    for item in stored or []:
        is_row = isinstance(item, dict)
        full_name = str((item.get('full_name') if is_row else item) or '').strip().strip('/')
        lowered = full_name.lower()
        if '/' not in full_name or lowered in known:
            continue
        known.add(lowered)
        added = _as_time(item.get('added_at')) if is_row else 0.0
        found.append({'full_name': full_name[:_NAME_LIMIT], 'added_at': added})
    return found[:REPOS_MAX]


def repo_names(meta) -> list:
    return [row['full_name'] for row in repos(meta)]


def set_repos(meta, names) -> tuple:
    """Set the assistant's repos to exactly `names` (case-insensitive); a repo already there
    keeps its `added_at`. Returns (new meta, {"added": [...], "removed": [...]}).
    Raises ValueError when more than REPOS_MAX names remain."""
    requested = []
    requested_low = set()
    for item in names or []:
        full_name = str(item or '').strip()
        if full_name and full_name.lower() not in requested_low:
            requested.append(full_name)
            requested_low.add(full_name.lower())
    if len(requested) > REPOS_MAX:
        _refuse(
            f'Mỗi trợ lý chỉ gắn được tối đa {REPOS_MAX} repository',
            f'Each assistant can have at most {REPOS_MAX} repositories',
        )
    current = repos(meta)
    current_by_low = {row['full_name'].lower(): row for row in current}
    started = time.time()
    new_rows = []
    for position, full_name in enumerate(requested):
        kept = current_by_low.get(full_name.lower())
        # A tiny offset keeps a batch of new repos in the order they were given.
        new_rows.append(kept or {'full_name': full_name, 'added_at': started + position * 1e-6})
    new_rows.sort(key=lambda row: row['added_at'])
    change = {
        'added': [n for n in requested if n.lower() not in current_by_low],
        'removed': [r['full_name'] for r in current if r['full_name'].lower() not in requested_low],
    }
    lists = doc(meta)
    return _with_assets(meta, lists['files'], lists['links'], new_rows), change


def _full_error(kind):
    unit = 'file' if kind == 'files' else 'link'
    _refuse(
        f'Mỗi trợ lý chỉ gắn được tối đa {TRAN_MOI_LOAI} {unit}',
        f'Each assistant can have at most {TRAN_MOI_LOAI} {unit}s',
    )


def them_file(meta, path, name='') -> tuple:
    """Attach a file that already exists in the brain. The same path twice returns the id it
    already has instead of a second row.

    Returns (new meta, id). Raises ValueError on an empty path or when the list is full."""
    stored_path = str(path or '').strip()
    if not stored_path:
        _refuse('thiếu đường dẫn', 'missing path')
    lists = doc(meta)
    files = lists['files']
    match = next((row for row in files if row['path'] == stored_path), None)
    if match is not None:
        return _with_assets(meta, files, lists['links']), match['id']
    if len(files) >= TRAN_MOI_LOAI:
        _full_error('files')
    new_id = uuid.uuid4().hex
    shown = str(name or '').strip() or _basename(stored_path)
    files.append(
        {
            'id': new_id,
            'path': stored_path,
            'name': shown[:_NAME_LIMIT],
            'pinned': False,
            'added_at': time.time(),
        }
    )
    return _with_assets(meta, _ordered(files), lists['links']), new_id


def them_link(meta, url, label='') -> tuple:
    """Like them_file, for a link. Callers allow only http/https before calling."""
    address = str(url or '').strip()
    if not address:
        _refuse('thiếu URL', 'missing URL')
    lists = doc(meta)
    links = lists['links']
    match = next((row for row in links if row['url'] == address), None)
    if match is not None:
        return _with_assets(meta, lists['files'], links), match['id']
    if len(links) >= TRAN_MOI_LOAI:
        _full_error('links')
    new_id = uuid.uuid4().hex
    links.append(
        {
            'id': new_id,
            'url': address[:_URL_LIMIT],
            'label': str(label or '').strip()[:_NAME_LIMIT],
            'pinned': False,
            'added_at': time.time(),
        }
    )
    return _with_assets(meta, lists['files'], _ordered(links)), new_id


def _detach(meta, kind, row_id) -> tuple:
    lists = doc(meta)
    remaining = [row for row in lists[kind] if row['id'] != row_id]
    if len(remaining) == len(lists[kind]):
        return meta, False
    lists[kind] = remaining
    return _with_assets(meta, lists['files'], lists['links']), True


def go_file(meta, fid) -> tuple:
    """Detach a file from the assistant. The file itself stays on disk: it belongs to the
    brain, not to the assistant."""
    return _detach(meta, 'files', str(fid or ''))


def go_link(meta, lid) -> tuple:
    return _detach(meta, 'links', str(lid or ''))


def _set_pin(meta, kind, row_id, on) -> tuple:
    lists = doc(meta)
    hits = [row for row in lists[kind] if row['id'] == row_id]
    if not hits:
        return meta, False
    for row in hits:
        row['pinned'] = bool(on)
    return _with_assets(meta, _ordered(lists['files']), _ordered(lists['links'])), True


def ghim_file(meta, fid, on) -> tuple:
    """Pinning preloads the file's content into the assistant's prompt (see
    main._liet_ke_tai_lieu), not only a reorder. Same meaning as the project pin button."""
    return _set_pin(meta, 'files', str(fid or ''), on)


def ghim_link(meta, lid, on) -> tuple:
    return _set_pin(meta, 'links', str(lid or ''), on)


def describe(meta, kind, ref, text) -> tuple:
    """Set the one-line description of an attached file (`kind="file"`, `ref` its path or id)
    or link (`kind="link"`, `ref` its URL or id). Empty text clears it. Returns
    (new meta, True), or (meta, False) when no single document matches."""
    plural = {'file': 'files', 'link': 'links'}.get(kind)
    wanted = str(ref or '').strip()
    lists = doc(meta)
    hits = []
    if plural and wanted:
        key_field = _KEY_FIELD[plural]
        hits = [row for row in lists[plural] if wanted in (row['id'], row[key_field])]
    if len(hits) != 1:
        return meta, False
    note = _one_line(text)
    hits[0].pop('description', None)
    if note:
        hits[0]['description'] = note
    return _with_assets(meta, lists['files'], lists['links']), True
