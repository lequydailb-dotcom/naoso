"""Note graph: walk the markdown files, read their [[wikilinks]] and build the link graph the
dashboard draws, the way Obsidian's graph view shows a vault."""

from __future__ import annotations

import contextlib
import json
import os
import re
from hashlib import sha1
from pathlib import Path
from threading import Lock
from time import monotonic

# [[Note]], [[folder/Note|alias]] and [[Note#heading]]: group 1 is the note part.
WIKILINK_RE = re.compile(r'\[\[([^\]\|#]+)(?:[#\|][^\]]*)?\]\]')

# Code must be REMOVED before looking for wikilinks. Bash uses `[[ ... ]]` as its test syntax, so
# a skill holding the line `[[ ! "$f" =~ \.md$ ]]` produced a "wikilink" named ! "$f" =~ \.md$,
# and the graph in the browser threw "node not found" on every frame until it died. This really
# happened right after a programming skill pack was installed into a brain. `build_graph` escaped by luck, since it only links names that match a REAL note; the live
# update path (routes/graph.py::_node_payload) sends the name straight on, so it blew up. The
# fix lives here, in one place both paths share.
_CODE_BLOCK_RE = re.compile(r'```[\s\S]*?```|~~~[\s\S]*?~~~')
_INLINE_CODE_RE = re.compile(r'`[^`\n]*`')

_DEFAULT_COLOR = '#fccb1d'  # the brand yellow
_NO_FOLDER = 'root'


def bo_khoi_ma(text: str) -> str:
    """`text` with fenced blocks and inline code replaced by a space (line lengths roughly kept)."""
    without_blocks = _CODE_BLOCK_RE.sub(' ', text or '')
    return _INLINE_CODE_RE.sub(' ', without_blocks)


def doc_wikilink(text: str):
    """Names of the notes a markdown file points at: lower-cased, with code left out."""
    for found in WIKILINK_RE.finditer(bo_khoi_ma(text)):
        last_segment = found.group(1).strip().split('/')[-1]
        name = last_segment.strip().lower()
        if name:
            yield name


# Default colour per top folder (the UI repaints by category): the NAOTA yellow and blue plus a
# few accents.
FOLDER_COLORS = {
    '00': '#fccb1d',
    '01': '#33b5f0',
    '02': '#3fdc9a',
    '03': '#f0a24a',
    '04': '#ff7a9c',
    '05': '#e07ad1',
    '06': '#5ad1c4',
    '07': '#7ed957',
    '08': '#ff9f6b',
    'brain': '#fccb1d',
    'wiki': '#33b5f0',
}


def _color_for(rel_path: str) -> str:
    first = rel_path.split('/')[0].lower()
    matches = (color for prefix, color in FOLDER_COLORS.items() if first.startswith(prefix))
    return next(matches, _DEFAULT_COLOR)


def _top_folder(rel_path: str) -> str:
    head, slash, _rest = rel_path.partition('/')
    return head if slash else _NO_FOLDER


def _note_stem(rel: str) -> str:
    """File name without the folders and the `.md` ending, case kept."""
    return rel.rsplit('/', 1)[-1][:-3]


# ----- caches -----
# The problem this solves: loading a new brain, or switching to another one, was very slow. On a
# 2000-note brain every switch re-read ALL 2000 files (20 MB) to find wikilinks, though none had
# changed, then sent almost 1 MB of uncompressed JSON. Now a file is only read again when its
# mtime or size changes; the parsed links are stored under `<NAOTA_STATE_DIR>/cache/graph/`, so a
# server restart does not read everything again either; and the whole result is remembered by
# the vault's signature (the ETag), so a browser asking about an unchanged vault gets an empty 304.
_CACHE_FORMAT = 1
_registry_lock = Lock()
_root_locks: dict[str, Lock] = {}
# root -> {rel: [mtime_ns, size, born, [targets]]}
_file_cache: dict[str, dict[str, list]] = {}
# (roots, orphans, max_files) -> (etag, result)
_result_cache: dict[tuple, tuple[str, dict]] = {}
_RESULTS_KEPT = 16
_COUNTS_MAX = 64


def _encoded(text: str) -> bytes:
    """UTF-8 that does not choke on the lone surrogates a strange file name can carry."""
    return text.encode('utf-8', 'surrogatepass')


def _cache_folder() -> Path:
    state = os.getenv('NAOTA_STATE_DIR', str(Path(__file__).parent))
    return Path(state, 'cache', 'graph')


def _cache_path_for(root: str) -> Path:
    digest = sha1(_encoded(root)).hexdigest()
    return _cache_folder() / f'{digest[:20]}.json'


def _lock_for(root: str) -> Lock:
    with _registry_lock:
        return _root_locks.setdefault(root, Lock())


def _read_saved(root: str) -> dict[str, list]:
    """The per-file entries saved on disk for `root`; {} when missing, unreadable or foreign."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        saved = json.loads(_cache_path_for(root).read_text(encoding='utf-8'))
        if (
            saved.get('v') == _CACHE_FORMAT
            and saved.get('root') == root
            and isinstance(saved.get('files'), dict)
        ):
            return saved['files']
    return {}


def _load_cache(root: str) -> dict[str, list]:
    cached = _file_cache.get(root)
    if cached is None:
        cached = _file_cache[root] = _read_saved(root)
    return cached


def _save_cache(root: str, files: dict[str, list]) -> None:
    """Replace the file atomically. A failure (full disk, no permission) is ignored: the cache
    is only there for speed, never for correctness."""
    payload = {'v': _CACHE_FORMAT, 'root': root, 'files': files}
    with contextlib.suppress(OSError):
        target = _cache_path_for(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(target.name + '.tmp')
        text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        staging.write_text(text, encoding='utf-8')
        os.replace(staging, target)


def _list_dir(folder: str, visited: set):
    """The entries of `folder` sorted by name, or None when it was seen already (a link loop)
    or cannot be opened."""
    try:
        real = os.path.realpath(folder)
        if real in visited:
            return None
        visited.add(real)
        with os.scandir(folder) as listing:
            return sorted(listing, key=lambda entry: entry.name)
    except OSError:
        return None


def _walk_markdown(root: str):
    """Every .md file below `root` as (rel, fullpath, stat), in a fixed order. Like the old
    `glob("**/*.md")`: hidden folders and files (.git, .obsidian, .trash) are left out and folder
    links are followed. Hidden folders are pruned during the walk, and the stat comes from
    scandir."""
    found = []
    visited = set()
    pending = ['']
    while pending:
        rel_dir = pending.pop()
        entries = _list_dir(os.path.join(root, rel_dir) if rel_dir else root, visited) or ()
        children = []
        for entry in (item for item in entries if not item.name.startswith('.')):
            rel = f'{rel_dir}/{entry.name}' if rel_dir else entry.name
            # A file that vanishes or cannot be stat'ed mid-walk is simply skipped.
            with contextlib.suppress(OSError):
                if entry.is_dir():
                    children.append(rel)
                elif entry.name.endswith('.md') and entry.is_file():
                    found.append((rel, entry.path, entry.stat()))
        # Reversed onto the stack, so the walk still visits folders in name order.
        pending.extend(children[::-1])
    return found


def _parse_file(fpath: str, st) -> list:
    # When the note was "born", for the timelapse: birthtime (macOS), else ctime (creation time
    # on Windows), never later than mtime.
    created = getattr(st, 'st_birthtime', st.st_ctime)
    targets = []
    with contextlib.suppress(OSError), open(fpath, encoding='utf-8', errors='replace') as fh:
        targets = list(dict.fromkeys(doc_wikilink(fh.read())))
    return [st.st_mtime_ns, st.st_size, int(min(created, st.st_mtime)), targets]


def _still_valid(entry, st) -> bool:
    """A cached entry is reused only when its shape is right and mtime and size are unchanged."""
    return (
        isinstance(entry, list)
        and len(entry) == 4
        and entry[0] == st.st_mtime_ns
        and entry[1] == st.st_size
    )


def _rows_for(root: str, budget: int):
    """[(rel, fullpath, mtime_ns, size, born, targets)] for one root, at most `budget` files.
    Only new or changed files are read."""
    with _lock_for(root):
        previous = _load_cache(root)
        current: dict[str, list] = {}
        dirty = False
        rows = []
        # Every file adds exactly one row, so the budget is a plain cut of the walk.
        for rel, fpath, st in _walk_markdown(root)[: max(budget, 0)]:
            entry = previous.get(rel)
            if not _still_valid(entry, st):
                entry = _parse_file(fpath, st)
                dirty = True
            current[rel] = entry
            mtime_ns, size, born, targets = entry
            rows.append((rel, fpath, mtime_ns, size, born, targets))
        # A different count means files were deleted (or the budget cut the list).
        dirty = dirty or len(current) != len(previous)
        _file_cache[root] = current
        if dirty:
            _save_cache(root, current)
        return rows


def _collect_roots(roots, max_files: int):
    """[(root, rows)] for every existing root, sharing one budget of `max_files` files, plus the
    budget left over."""
    gathered = []
    remaining = max_files
    for folder in roots:
        if folder and os.path.isdir(folder) and remaining > 0:
            rows = _rows_for(folder, remaining)
            remaining -= len(rows)
            gathered.append((folder, rows))
    return gathered, remaining


def _remember(store: dict, limit: int, key, value) -> None:
    """Keep `value` under `key`, dropping the oldest entry first when `store` is full."""
    if len(store) >= limit:
        del store[next(iter(store))]
    store[key] = value


def graph_with_etag(
    roots: list[str], max_files: int = 2000, include_orphans: bool = False
) -> tuple[str, dict]:
    """Like `build_graph`, plus an ETag from the vault's content signature: while every .md
    file keeps its mtime and size the ETag stays the same, and the result comes back from memory
    without being rebuilt."""
    per_root, _remaining = _collect_roots(roots, max_files)
    signature = sha1(f'{_CACHE_FORMAT}|{max_files}|{int(include_orphans)}'.encode())
    for root, rows in per_root:
        signature.update(b'\0R' + _encoded(root))
        for rel, _fpath, mtime_ns, size, _born, _targets in rows:
            signature.update(_encoded(f'\0{rel}\1{mtime_ns}\1{size}'))
    etag = signature.hexdigest()[:24]
    cache_key = (tuple(roots), bool(include_orphans), max_files)
    remembered = _result_cache.get(cache_key)
    if remembered and remembered[0] == etag:
        return remembered
    graph = _build_from(per_root, include_orphans)
    _remember(_result_cache, _RESULTS_KEPT, cache_key, (etag, graph))
    return etag, graph


_COUNTS: dict[tuple, tuple[float, dict]] = {}  # (roots, max_files) -> (when, counts)
COUNTS_TTL_S = 60.0


def graph_counts(roots: list[str], max_files: int = 2000) -> dict:
    """{nodes, links, capped}: the numbers the graph screen shows with orphans on
    (`stats.total_notes`, `stats.total_links`), without building the graph (the brain picker's
    counts).

    It reads the same per-file wikilink cache as `graph_with_etag` (only new or changed files
    are read), counts notes by lower-cased file name as the graph does, and counts links as
    unique pairs of existing notes. `capped` means the brain has at least `max_files` notes, the
    graph's own limit, so the count is a floor. The answer is kept COUNTS_TTL_S seconds: the
    picker may open often, and a new count only has to walk the folders again after that."""
    cache_key = (tuple(roots), int(max_files))
    remembered = _COUNTS.get(cache_key)
    if remembered and monotonic() - remembered[0] < COUNTS_TTL_S:
        return dict(remembered[1])
    per_root, remaining = _collect_roots(roots, max_files)
    links_of: dict[str, list] = {}  # first file per lower-cased name wins, insertion ordered
    for _root, rows in per_root:
        for rel, _fpath, _mtime_ns, _size, _born, targets in rows:
            links_of.setdefault(_note_stem(rel).lower(), targets)
    pairs = {
        tuple(sorted((node_id, target)))
        for node_id, targets in links_of.items()
        for target in targets
        if target in links_of and target != node_id
    }
    result = {'nodes': len(links_of), 'links': len(pairs), 'capped': remaining <= 0}
    _remember(_COUNTS, _COUNTS_MAX, cache_key, (monotonic(), result))
    return dict(result)


def build_graph(roots: list[str], max_files: int = 2000, include_orphans: bool = False) -> dict:
    """Walk several root folders and build the graph.

    roots: the folders that hold the .md files.
    Returns {nodes: [...], edges: [...], categories: [...], stats: {...}}."""
    _etag, data = graph_with_etag(roots, max_files=max_files, include_orphans=include_orphans)
    return data


def _category(path: str) -> str:
    """The note's direct parent folder, without a numbering prefix such as "07 - "."""
    segments = path.split('/')
    parent = segments[-2] if len(segments) >= 2 else _NO_FOLDER
    return re.sub(r'^\d+\s*[-_.]\s*', '', parent).strip()


def _node(note_id: str, stem: str, rel: str, path: str, born) -> dict:
    """One graph node. `t` is when the note was born, for the timelapse."""
    return dict(
        id=note_id,
        label=stem,
        folder=_top_folder(rel),
        color=_color_for(rel),
        path=path,
        links=0,
        t=born,
    )


def _build_from(per_root, include_orphans: bool) -> dict:
    # Pass 1: one node per file; when two names match (ignoring case) the first one met wins.
    # The server's absolute path is NOT sent (there used to be a `fullpath` field): the browser
    # never used it, yet it took almost a fifth of the payload and exposed the machine's folders.
    nodes: dict[str, dict] = {}  # lower-cased stem -> node
    outgoing = []
    for root, rows in per_root:
        vault_name = Path(root).name
        for rel, _fpath, _mtime_ns, _size, born, targets in rows:
            stem = _note_stem(rel)
            note_id = stem.lower()
            if note_id not in nodes:
                nodes[note_id] = _node(note_id, stem, rel, f'{vault_name}/{rel}', born)
                outgoing.append((note_id, targets))

    # Pass 2: each wikilink to a note that REALLY exists becomes an edge; both ends count it.
    links = []
    for source, targets in outgoing:
        for target in (name for name in targets if name != source and name in nodes):
            links.append({'source': source, 'target': target})
            nodes[source]['links'] += 1
            nodes[target]['links'] += 1

    # The same pair linked both ways (or twice) is drawn once, in first-seen order.
    by_pair: dict[tuple, dict] = {}
    for edge in links:
        by_pair.setdefault(tuple(sorted((edge['source'], edge['target']))), edge)
    unique_edges = list(by_pair.values())

    orphan_count = sum(1 for node in nodes.values() if node['links'] == 0)

    # Orphans (no links) are hidden by default; include_orphans=True keeps EVERY note, like
    # Obsidian. A vault with no links at all still shows its notes.
    linked = {node_id for node_id, node in nodes.items() if node['links'] > 0}
    keep = set(nodes) if include_orphans or not linked else linked
    node_list = [node for node_id, node in nodes.items() if node_id in keep]
    edge_list = [edge for edge in unique_edges if edge['source'] in keep and edge['target'] in keep]

    # Notes per group (the file's direct parent folder), for the HUD labels.
    per_category: dict[str, int] = {}
    for name in filter(None, (_category(node['path']) for node in node_list)):
        per_category[name] = per_category.get(name, 0) + 1
    # Biggest first; a stable sort keeps first-seen order among equal counts.
    biggest = sorted(per_category.items(), key=lambda pair: pair[1], reverse=True)[:8]
    categories = [{'name': name, 'count': count} for name, count in biggest]

    stats = dict(
        total_notes=len(node_list),
        total_links=len(edge_list),
        orphans=orphan_count,
        hidden=len(nodes) - len(node_list),
    )
    return {'nodes': node_list, 'edges': edge_list, 'categories': categories, 'stats': stats}
