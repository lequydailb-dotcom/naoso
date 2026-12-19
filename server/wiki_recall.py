"""Answer questions about a brain's wiki/ and sources/ notes by search, not by reading whole files.

The problem it solves: query-wiki used to open `wiki/index.md` and then full pages. The index alone runs to about
97 characters per page (learn.py `_read_index` measures it), so roughly 20,000 characters for a 203-page wiki before
a single page is opened, and an API engine drags all of that through every later tool round. Memory
(memory_index.py) and assistant memory (agent_recall.py) could already be searched; the knowledge notes could not.

One hub tool, `naota_wiki`, with three operations:

    op=map     a compact overview (1,500 characters by default): how many pages, which are linked the most,
               the folders, orphan pages and broken links. Used instead of reading wiki/index.md to see what exists.
    op=search  the best matching passages within a character budget, followed by the pages that those hits
               link to or are linked from.
    op=read    one passage (`id`), one section of a page (`page` + `section`), or a whole page; a page too big
               for the budget comes back as an outline so the model can open only the part it wants.

Some ideas were borrowed from Graphify (Apache-2.0, https://github.com/Graphify-Labs/graphify), none of its code:
- [[wikilinks]] are treated as a graph, which is how neighbours of a hit get suggested;
- on a budget cut the top hit is still shown in full, and a notice lists what was left out and the budget that
  would have fitted it;
- a section is cut out of the file at read time (until the next heading of equal or higher rank), so there are no
  stored boundaries to go stale.

`STATE_DIR/wiki_recall.db` holds nothing but derived data: the Markdown files are the source of truth and a
deleted database is simply rebuilt. Passages are kept in agent_recall.RecallIndex (FTS5, refreshed per file
fingerprint); the page and link tables are added here. A note is read again only when its mtime or size moves.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Optional

import agent_recall as ar
import graph_builder

ENV_SWITCH = 'NAOTA_WIKI_RECALL'
LINKS_SCHEMA = 'wiki-links-v1'
DB_NAME = 'wiki_recall.db'

# Sizes are in characters unless stated otherwise.
MAX_FILES = 5000  # notes indexed per brain (the wiki folder is walked first)
SEARCH_MAX = 6000  # op=search answer when max_chars is not given
READ_MAX = 8000  # same for op=read
MAP_MAX = 1500  # same for op=map
MAP_NAMES = 12  # names on one map line at the default map size
BUDGET_MIN = 1500
BUDGET_MAX = 24000
SEARCH_LIMIT = 8  # passages per search unless `limit` says otherwise
RELATED_MAX = 6  # neighbouring pages offered under the hits
LINKS_SHOWN = 10  # names on one "Links to" or "Linked from" line
CUT_NAMED = 6  # dropped items named in a budget notice
OPENING_MAX = 600  # intro text kept above the outline of a long page

# A distilled wiki page ranks above the raw source it came from.
KIND_WEIGHT = {'wiki': 1.0, 'source': 0.85}

_WIKI_DIR_RE = re.compile(r'^(\d+\s*[-_.]\s*)?wiki$', re.IGNORECASE)
_SOURCES_DIR_RE = re.compile(r'^(\d+\s*[-_.]\s*)?sources$', re.IGNORECASE)
_FENCE_RE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.+?)\s*#*\s*$')

_LAYERS = (('wiki', _WIKI_DIR_RE), ('source', _SOURCES_DIR_RE))
_WIKI_NAVIGATION = ('index', 'log')  # wiki/ catalogue files: navigation, not knowledge
_FRONTMATTER_SCAN = 200  # how far down to look for the closing frontmatter fence
_OFF_VALUES = ('0', 'false', 'no', 'off')

NO_NOTES = (
    'This brain has no notes in wiki/ or sources/ yet, so there is nothing to search. Say so, or ingest a '
    'source first.'
)


def enabled() -> bool:
    return str(os.getenv(ENV_SWITCH, '1')).strip().lower() not in _OFF_VALUES


# ---- which notes exist ----


@dataclass(frozen=True)
class PageFile:
    rel: str  # brain-relative path with "/" separators, ".md" included
    path: Path
    kind: str  # 'wiki' or 'source'
    fingerprint: str  # "<mtime_ns>:<size>"


def page_name(rel: str) -> str:
    """The name the model sees for a note: "wiki/ai/Pareto.md" -> "wiki/ai/Pareto"."""
    name = str(rel or '')
    return name[:-3] if name.lower().endswith('.md') else name


def page_key(rel_or_name: str) -> str:
    """What a [[wikilink]] resolves by: the last path segment, lower-cased (graph_builder uses the same rule).

    The result is NFC-normalised because macOS can return a decomposed file name while the link written in
    the note is composed."""
    tail = page_name(rel_or_name).replace('\\', '/').rsplit('/', 1)[-1]
    return unicodedata.normalize('NFC', tail.strip().lower())


def _first_dir_matching(root: Path, names: list, pattern) -> Optional[Path]:
    for entry in names:
        if pattern.match(entry.strip()) and (root / entry).is_dir():
            return root / entry
    return None


def layer_dirs(root: Path) -> list:
    """(kind, folder) pairs for the wiki and sources folders, however they are spelled ("wiki", "07 - Wiki",
    "Sources"). Nothing is created: a search must not change the brain."""
    try:
        listing = sorted(os.listdir(root))
    except OSError:
        return []
    pairs = []
    for kind, pattern in _LAYERS:
        folder = _first_dir_matching(root, listing, pattern)
        if folder is not None:
            pairs.append((kind, folder))
    return pairs


def _indexable(kind: str, filename: str) -> bool:
    """A Markdown note carrying knowledge. Hidden files never qualify; inside wiki/ the catalogue (index.md,
    log.md) and files starting with "_" are navigation."""
    if filename.startswith('.') or not filename.lower().endswith('.md'):
        return False
    stem = filename[:-3]
    return kind != 'wiki' or not (stem.startswith('_') or stem.lower() in _WIKI_NAVIGATION)


def _page_file(root: Path, brain: Path, note: Path, kind: str) -> Optional[PageFile]:
    """The PageFile for one note, or None when it must be skipped."""
    try:
        # Same rule as naota_read_file: a note whose real location is outside the brain (a symlink to
        # ~/.ssh/id_rsa.md, for one) is neither indexed nor read.
        if not note.resolve().is_relative_to(brain):
            return None
        st = note.stat()
        rel = note.relative_to(root).as_posix()
        # A name in a legacy encoding cannot go into SQLite; only that file is left out.
        rel.encode('utf-8')
    except (OSError, ValueError, RuntimeError):  # RuntimeError: Python 3.12's symlink-loop error
        return None
    return PageFile(rel, note, kind, f'{st.st_mtime_ns}:{st.st_size}')


def scan(root: Path, max_files: int = MAX_FILES) -> tuple:
    """([PageFile], truncated) over the wiki and sources folders. Hidden folders are not entered and a file
    resolving outside the brain is ignored."""
    notes: list = []
    try:
        brain = Path(root).resolve()
    except OSError:
        return notes, False
    for kind, folder in layer_dirs(root):
        for here, subfolders, filenames in os.walk(folder):
            subfolders[:] = sorted(name for name in subfolders if not name.startswith('.'))
            for filename in sorted(filenames):
                if not _indexable(kind, filename):
                    continue
                if len(notes) >= max_files:
                    return notes, True
                entry = _page_file(root, brain, Path(here) / filename, kind)
                if entry is not None:
                    notes.append(entry)
    return notes, False


def brain_note_keys(root: Path, max_files: int = 50000) -> frozenset:
    """Link keys for every file in the whole brain, from file names only (nothing is stat'ed or opened). With
    them a [[link]] from the wiki to a daily log or memory fact, or an embed like `![[photo.jpg]]` or
    `[[report.pdf]]`, does not count as broken. Notes drop ".md"; other files keep their extension, as their
    links do."""
    seen = set()
    for _here, subfolders, filenames in os.walk(root):
        subfolders[:] = [name for name in subfolders if not name.startswith('.')]
        for filename in filenames:
            if filename.startswith('.'):
                continue
            seen.add(page_key(filename))
            if len(seen) >= max_files:
                return frozenset(seen)
    return frozenset(seen)


def _frontmatter_end(lines: list) -> int:
    """Line index just past a YAML frontmatter block; 0 if the note has none."""
    if not lines or lines[0].strip() != '---':
        return 0
    closing = next(
        (
            i
            for i in range(1, min(len(lines), _FRONTMATTER_SCAN))
            if lines[i].strip() in ('---', '...')
        ),
        None,
    )
    return 0 if closing is None else closing + 1


def blank_frontmatter(text: str) -> str:
    """The text with its frontmatter turned into blank lines, so passage line numbers still match the file."""
    body = str(text or '')
    rows = body.split('\n')
    skip = _frontmatter_end(rows)
    return '\n'.join([''] * skip + rows[skip:]) if skip else body


def passages_of(f: PageFile, text: str) -> list:
    pieces = ar.document_passages(page_name(f.rel), blank_frontmatter(text))
    return [replace(piece, kind=f.kind) for piece in pieces]


# ---- sections, cut out of the file at read time ----


@dataclass(frozen=True)
class Heading:
    line: int  # 0-based line index
    level: int
    title: str


def headings(lines: list) -> list:
    """Every ATX heading outside the frontmatter and outside fenced code."""
    heads_found = []
    fence_char = None  # the fence character ("`" or "~") while inside a code block
    for row in range(_frontmatter_end(lines), len(lines)):
        fence = _FENCE_RE.match(lines[row])
        if fence is not None:
            char = fence.group(1)[0]
            if fence_char is None:
                fence_char = char
            elif char == fence_char:
                fence_char = None
        elif fence_char is None:
            found = _HEADING_RE.match(lines[row])
            if found:
                heads_found.append(Heading(row, len(found.group(1)), found.group(2).strip()))
    return heads_found


def section_range(lines: list, heads: list, index: int) -> tuple:
    """(start, end) of the section that heads[index] opens, `end` exclusive. It stops at the next heading of
    the same or a higher rank, so its subsections belong to it."""
    top = heads[index]
    stop = len(lines)
    for later in heads[index + 1 :]:
        if later.level <= top.level:
            stop = later.line
            break
    return top.line, stop


def match_heading(heads: list, wanted: str) -> tuple:
    """(index, '') of the heading meant by `wanted`, or (None, reason). An exact title (ignoring case and
    diacritics) wins, else the one heading whose title contains the words."""
    needle = ar.normalize(str(wanted or '').lstrip('#').strip())
    if not needle:
        return None, 'the section name is empty.'
    titles = [ar.normalize(h.title) for h in heads]
    if needle in titles:
        return titles.index(needle), ''
    containing = [i for i, title in enumerate(titles) if needle in title]
    if len(containing) == 1:
        return containing[0], ''
    if containing:
        candidates = '; '.join(heads[i].title for i in containing[:8])
        return None, (
            f'section "{wanted}" matches {len(containing)} headings: {candidates}. Pass the full heading.'
        )
    if heads:
        every = few([h.title for h in heads], 20, sep='; ')
        return None, f'no heading "{wanted}". Headings: {every}'
    return None, 'this note has no headings. Read it without `section`.'


def few(names: list, n: int = LINKS_SHOWN, sep: str = ', ') -> str:
    pool = list(names)
    joined = sep.join(pool[:n])
    extra = len(pool) - n
    if extra > 0:
        joined += f' (+{extra} more)'
    return joined


# ---- answers that keep to a character budget ----


def _cut_notice(head, items, kept, max_chars, tail_cost, unit, hint) -> str:
    left_out = items[kept:]
    full_size = len(head) + tail_cost + 300 + sum(len(body) + 2 for _label, body in items)
    labels = '; '.join(label for label, _body in left_out[:CUT_NAMED])
    if len(left_out) > CUT_NAMED:
        labels += '; ...'
    if full_size > BUDGET_MAX:
        remedy = (
            f'all of them need about {full_size:,} characters, over the {BUDGET_MAX:,} limit, '
            'so narrow the request'
        )
    else:
        remedy = f'call again with max_chars={full_size} to get them all'
    return (
        f'[{len(left_out)} more {unit} did not fit the {max_chars:,}-character budget: '
        f'{labels}. To see them, {hint}, or {remedy}.]'
    )


def render_budget(
    head: str,
    items: list,
    max_chars: int,
    tail: str = '',
    unit: str = 'passages',
    hint: str = 'open one with op=read id=...',
) -> str:
    """`head`, then the item texts, then `tail`, inside `max_chars`.

    `items` are (short label, text) pairs, best first. The first one is always printed whole, even past the
    budget: it is the best answer and trimming it would hide precisely that. Further items are added while
    they still leave room for `tail`. Anything left out is counted and named, with the budget that would fit
    everything, so nothing vanishes without a word."""
    tail_room = len(tail) + 2 if tail else 0
    parts = [head]
    size = len(head)
    for _label, body in items:
        step = len(body) + 2
        if len(parts) > 1 and size + step + tail_room > max_chars:
            break
        parts.append(body)
        size += step
    shown = len(parts) - 1
    if shown < len(items):
        parts.append(_cut_notice(head, items, shown, max_chars, tail_room, unit, hint))
    if tail:
        parts.append(tail)
    return '\n\n'.join(parts)


def fit_lines(head: str, lines: list, first_line: int, max_chars: int, rel: str) -> str:
    """`head` and as many of `lines` as `max_chars` allows, cut on a line boundary. `first_line` is the 1-based
    number of lines[0]. If anything is left out, the text says where it stopped and how to go on."""
    taken = []
    size = len(head) + 1
    partial = False
    for row in lines:
        if size + len(row) + 1 <= max_chars:
            taken.append(row)
            size += len(row) + 1
            continue
        if not taken:
            # One line longer than the whole budget (a raw transcript, say): show its start, not nothing.
            taken.append(row[: max(0, max_chars - size - 4)].rstrip() + ' ...')
            partial = True
        break
    text = head + '\n' + '\n'.join(taken).rstrip()
    whole = len(taken) - int(partial)
    remaining = len(lines) - whole
    if remaining <= 0:
        return text
    next_line = first_line + whole  # first line that was not shown in full
    where = f'inside line {next_line}' if partial else f'at line {next_line - 1}'
    return text + (
        f'\n\n[Cut {where}: {remaining} more lines. Open a smaller section, raise max_chars, '
        f'or read on with naota_read_file path={rel} offset={next_line}.]'
    )


# ---- the index and the queries on it ----


@dataclass
class State:
    root: Path
    scope_key: str
    files: list
    truncated: bool

    def by_rel(self) -> dict:
        return {note.rel: note for note in self.files}

    @cached_property
    def _display_names(self) -> dict:
        per_key = Counter(page_key(note.rel) for note in self.files)
        display = {}
        for note in self.files:
            full = page_name(note.rel)
            clash = per_key[page_key(note.rel)] > 1
            display[note.rel] = full if clash else full.rsplit('/', 1)[-1]
        return display

    def names(self) -> dict:
        """rel -> display name: what a [[link]] would say ("Pareto"), or the path minus ".md" when two notes
        share that name. Either form can be passed back as op=read page=... Worked out once per state."""
        return self._display_names

    def name(self, rel: str) -> str:
        return self.names().get(rel) or page_name(rel)


@dataclass
class Graph:
    out: dict  # rel -> rels it links to
    inn: dict  # rel -> rels that link to it
    broken: Counter  # target key -> links that reach no note

    def degree(self, rel: str) -> int:
        return sum(len(side.get(rel, ())) for side in (self.out, self.inn))


def scope_key_for(root: Path) -> str:
    return 'wiki::' + str(Path(root).resolve())


_PAGE_TABLES = """
    CREATE TABLE IF NOT EXISTS pages(
        scope TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL, page_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, chars INTEGER NOT NULL, PRIMARY KEY(scope, source));
    CREATE TABLE IF NOT EXISTS page_links(
        scope TEXT NOT NULL, source TEXT NOT NULL, target_key TEXT NOT NULL,
        PRIMARY KEY(scope, source, target_key));
"""
_TABLES = ('pages', 'page_links')
_SCHEMA_META_KEY = 'wiki_links_schema'


def _read_note(f: PageFile) -> str:
    try:
        return f.path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def _rank_by_count(pair):
    return -pair[1], pair[0]


class WikiRecall:
    def __init__(self, state_dir):
        self.index = ar.RecallIndex(Path(state_dir) / DB_NAME)
        self._lock = threading.RLock()
        self._tables = False

    def close(self):
        self.index.close()
        self._tables = False

    def _ensure_tables(self, conn) -> None:
        with self.index._lock:
            row = conn.execute('SELECT value FROM meta WHERE key=?', (_SCHEMA_META_KEY,)).fetchone()
            if row is None or row[0] != LINKS_SCHEMA:
                for table in _TABLES:
                    conn.execute(f'DROP TABLE IF EXISTS {table}')
            conn.executescript(_PAGE_TABLES)
            conn.execute(
                'INSERT OR REPLACE INTO meta VALUES(?, ?)', (_SCHEMA_META_KEY, LINKS_SCHEMA)
            )
            conn.commit()

    def _db(self) -> sqlite3.Connection:
        """The shared connection, with the page and link tables present; both are recreated from nothing
        whenever their schema version changes."""
        conn = self.index._conn()
        if not self._tables:
            self._ensure_tables(conn)
            self._tables = True
        return conn

    # ---- keeping the index in step with the files ----

    @staticmethod
    def _store_page(conn, scope, f: PageFile, text: str) -> None:
        self_key = page_key(f.rel)
        conn.execute(
            'INSERT INTO pages VALUES(?,?,?,?,?,?)',
            (scope, f.rel, f.kind, self_key, f.fingerprint, len(text)),
        )
        targets = {page_key(link) for link in graph_builder.doc_wikilink(text)}
        for target in targets - {'', self_key}:
            conn.execute(
                'INSERT OR IGNORE INTO page_links VALUES(?,?,?)', (scope, f.rel, target[:200])
            )

    def _refresh_pages(self, conn, scope: str, files: list, text_of) -> None:
        with self.index._lock:
            known = dict(
                conn.execute('SELECT source, fingerprint FROM pages WHERE scope=?', (scope,))
            )
        stale = [note for note in files if known.get(note.rel) != note.fingerprint]
        gone = set(known).difference(note.rel for note in files)
        if not (stale or gone):
            return
        with self.index._lock, conn:
            for rel in [*gone, *(note.rel for note in stale)]:
                for table in _TABLES:
                    conn.execute(f'DELETE FROM {table} WHERE scope=? AND source=?', (scope, rel))
            for note in stale:
                self._store_page(conn, scope, note, text_of(note))

    def sync(self, root) -> State:
        """Bring one brain's index up to date, opening only notes whose fingerprint moved."""
        brain = Path(root).resolve()
        files, truncated = scan(brain)
        key = scope_key_for(brain)
        read_cache: dict = {}

        def text_of(note: PageFile) -> str:
            if note.rel not in read_cache:
                read_cache[note.rel] = _read_note(note)
            return read_cache[note.rel]

        def passages_later(note: PageFile):
            return lambda: passages_of(note, text_of(note))

        with self._lock:
            self._refresh_pages(self._db(), ar.scope_token(key), files, text_of)
            # Passages carry their own fingerprints, so the recall index re-chunks exactly the notes it
            # sees as changed.
            self.index.sync(
                key, [ar.Source(n.rel, n.fingerprint, passages_later(n)) for n in files]
            )
        return State(brain, key, files, truncated)

    def graph(self, state: State, elsewhere: frozenset = frozenset()) -> Graph:
        """The links among indexed notes. A link that reaches none of them is broken, unless its target is in
        `elsewhere` (notes found in the rest of the brain, such as a daily log or a memory fact)."""
        rels_for_key: dict = {}
        for note in state.files:
            rels_for_key.setdefault(page_key(note.rel), []).append(note.rel)
        present = {note.rel for note in state.files}
        conn = self._db()
        with self.index._lock:
            edges = conn.execute(
                'SELECT source, target_key FROM page_links WHERE scope=?',
                (ar.scope_token(state.scope_key),),
            ).fetchall()
        net = Graph({}, {}, Counter())
        for origin, key in edges:
            if origin not in present:
                continue
            ends = rels_for_key.get(key)
            if not ends:
                if key not in elsewhere:
                    net.broken[key] += 1
                continue
            for end in ends:
                if end != origin:
                    net.out.setdefault(origin, set()).add(end)
                    net.inn.setdefault(end, set()).add(origin)
        return net

    def _synced(self, root) -> Optional[State]:
        """The synced state, or None when the brain has no notes to work with."""
        state = self.sync(root)
        return state if state.files else None

    # ---- op=map ----

    @staticmethod
    def _map_sections(state: State, links: Graph) -> list:
        sections = []
        connected = sorted(
            (note.rel for note in state.files if links.degree(note.rel)),
            key=lambda rel: (-links.degree(rel), rel),
        )
        if connected:
            ranked = [f'{state.name(rel)} ({links.degree(rel)})' for rel in connected]
            sections.append(('Most linked', ranked))
        per_folder = Counter(_folder_of(note.rel) for note in state.files)
        ordered = sorted(per_folder.items(), key=_rank_by_count)
        sections.append(('Folders', [f'{folder} {n}' for folder, n in ordered]))
        lonely = sorted(
            note.rel for note in state.files if note.kind == 'wiki' and not links.inn.get(note.rel)
        )
        if lonely:
            heading = (
                f'Orphans, {len(lonely)} wiki pages no other note links to (index.md not counted)'
            )
            sections.append((heading, [state.name(rel) for rel in lonely]))
        if links.broken:
            heading = f'Broken links, {sum(links.broken.values())} [[links]] to no note'
            listed = []
            for target, n in sorted(links.broken.items(), key=_rank_by_count):
                listed.append(f'[[{target}]]' + (f' x{n}' if n > 1 else ''))
            sections.append((heading, listed))
        return sections

    def map_text(self, root, max_chars: int = MAP_MAX) -> str:
        state = self._synced(root)
        if state is None:
            return NO_NOTES
        links = self.graph(state, brain_note_keys(state.root))
        wiki_count = sum(note.kind == 'wiki' for note in state.files)
        edge_count = sum(map(len, links.out.values()))
        overview = (
            f'Knowledge map: {wiki_count} wiki pages, {len(state.files) - wiki_count} sources, '
            f'{edge_count} links between them. Find passages with op=search; open a page or one '
            'section with op=read.'
        )
        if state.truncated:
            overview += f' Only the first {MAX_FILES:,} notes are indexed.'
        sections = self._map_sections(state, links)
        width = max(200, (max_chars - len(overview)) // max(1, len(sections)))
        # A map is for orientation: 12 names per line normally, more when a caller such as lint-wiki asks
        # for a larger map.
        per_line = MAP_NAMES * max(1, max_chars // MAP_MAX)
        lines = [overview]
        lines.extend(_name_line(label, names, width, per_line) for label, names in sections)
        return '\n'.join(lines)

    # ---- op=search ----

    def _no_hits(self, state: State, query: str) -> str:
        close = self.names_like(state, query)
        hint = f' Notes with a similar name: {", ".join(close)}.' if close else ''
        return (
            f'Nothing in wiki/ or sources/ matches "{query[:120]}". Try other words, or op=map '
            'to see what is there. If it is not there, say the wiki does not cover it yet.' + hint
        )

    def search_text(
        self, root, query, max_chars: int = SEARCH_MAX, limit: int = SEARCH_LIMIT
    ) -> str:
        query = str(query or '').strip()
        if not query:
            return 'ERROR: op=search needs a query.'
        state = self._synced(root)
        if state is None:
            return NO_NOTES
        found = self.index.search(state.scope_key, query, limit=limit, weights=KIND_WEIGHT)
        if not found:
            return self._no_hits(state, query)
        with contextlib.suppress(sqlite3.Error):  # usage counts are optional
            self.index.record(state.scope_key, [hit.chunk_hash for hit in found])
        neighbours = self._related_line(state, [hit.source for hit in found])
        blocks = []
        for hit in found:
            body = hit.body
            if len(body) > ar.CHUNK_MAX:
                body = body[: ar.CHUNK_MAX].rstrip() + ' ...'
            tag = f'[{hit.id}] {hit.title}'
            blocks.append((tag, f'{tag} (lines {hit.line_start}-{hit.line_end})\n{body}'))
        intro = f'{len(found)} passages from wiki/ and sources/ for "{query[:120]}", best first:'
        return render_budget(intro, blocks, max_chars, neighbours)

    def _related_line(self, state: State, hit_sources: list) -> str:
        """Pages one link away from the leading hit pages, best connected first."""
        net = self.graph(state)
        hit_pages = list(dict.fromkeys(hit_sources))
        tally: Counter = Counter()
        for rel in hit_pages[:4]:
            around = net.out.get(rel, set()) | net.inn.get(rel, set())
            tally.update(other for other in around if other not in hit_pages)
        picked = sorted(tally, key=lambda rel: (-tally[rel], -net.degree(rel), rel))[:RELATED_MAX]
        if not picked:
            return ''
        return 'Linked to these notes (open with op=read page=...): ' + ', '.join(
            state.name(rel) for rel in picked
        )

    def names_like(self, state: State, text: str, n: int = 5) -> list:
        """On a miss: notes whose file name shares words with `text`, wiki pages ahead of sources."""
        terms = ar.terms(text)
        if not terms:
            return []

        def hit(term, words):
            return any(w == term or (len(term) >= 3 and w.startswith(term)) for w in words)

        ranking = []
        for note in state.files:
            words = ar.normalize(page_key(note.rel)).split()
            overlap = sum(1 for term in terms if hit(term, words))
            if overlap:
                ranking.append((-overlap, note.kind != 'wiki', note.rel))
        return [state.name(rel) for _o, _k, rel in sorted(ranking)[:n]]

    # ---- op=read ----

    def resolve(self, state: State, ref: str) -> tuple:
        """(PageFile, remark) for a page name, [[link]] or path, else (None, reason). A name shared by
        several notes is refused with the candidates listed, unless exactly one of them is a wiki page: that
        distilled page is used and the remark names the rest."""
        needle = str(ref or '').strip().casefold()
        if not needle:
            return None, 'the page name is empty.'
        file_form = needle if needle.endswith('.md') else needle + '.md'
        for note in state.files:
            if note.rel.casefold() == file_form:
                return note, ''
        matches = [note for note in state.files if note.rel.casefold().endswith('/' + file_form)]
        if not matches:
            wanted_key = page_key(needle)
            matches = [note for note in state.files if page_key(note.rel) == wanted_key]
        if len(matches) == 1:
            return matches[0], ''
        if not matches:
            close = self.names_like(state, ref)
            advice = f' Similar names: {", ".join(close)}.' if close else ' Find it with op=search.'
            return None, f'no note "{ref}" in wiki/ or sources/.' + advice
        distilled = [note for note in matches if note.kind == 'wiki']
        if len(distilled) != 1:
            listed = ', '.join(page_name(note.rel) for note in matches[:8])
            return None, (
                f'"{ref}" matches {len(matches)} notes: {listed}. Pass the path of the one you mean.'
            )
        best = distilled[0]
        rest = [page_name(note.rel) for note in matches if note is not best][:6]
        return best, f'Other notes with this name: {", ".join(rest)}.'

    def links_text(self, state: State, rel: str, g: Optional[Graph] = None) -> str:
        links = g or self.graph(state)
        link_lines = []
        for label, side in (('Links to', links.out), ('Linked from', links.inn)):
            names = sorted(map(state.name, side.get(rel, ())))
            if names:
                link_lines.append(f'{label}: {few(names)}')
        return '\n\n' + '\n'.join(link_lines) if link_lines else ''

    def _read_page(self, state: State, note: PageFile, remark: str, section: str, max_chars: int):
        try:
            text = note.path.read_text(encoding='utf-8', errors='replace')
        except OSError as exc:
            return f'ERROR: {note.rel} could not be read ({type(exc).__name__}).'
        rows = text.split('\n')
        label = page_name(note.rel)
        footer = self.links_text(state, note.rel)
        if remark:
            footer += f'\n\n{remark}'
        heads = headings(rows)
        if section:
            pos, why = match_heading(heads, section)
            if pos is None:
                return f'ERROR: {label}: {why}'
            start, end = section_range(rows, heads, pos)
            title = (
                f'{label} › {heads[pos].title} (lines {start + 1}-{end} of {len(rows)}, {note.rel})'
            )
            return fit_lines(title, rows[start:end], start + 1, max_chars, note.rel) + footer
        if heads and len(text) > max_chars:
            return self._outline(note, rows, heads, max_chars) + footer
        title = f'{label} ({len(rows)} lines, {note.rel})'
        return fit_lines(title, rows, 1, max_chars, note.rel) + footer

    def read_text(
        self, root, cid=None, page: str = '', section: str = '', max_chars: int = READ_MAX
    ) -> str:
        state = self._synced(root)
        if state is None:
            return NO_NOTES
        if cid is not None:
            return self._read_passage(state, cid, max_chars)
        ref, section_from_ref = parse_ref(page)
        if not ref:
            return 'ERROR: op=read needs `id` (a passage from op=search) or `page` (a note name, [[link]] or path).'
        note, remark = self.resolve(state, ref)
        if note is None:
            return f'ERROR: {remark}'
        wanted = str(section or '').strip() or section_from_ref
        return self._read_page(state, note, remark, wanted, max_chars)

    def _read_passage(self, state: State, cid, max_chars: int) -> str:
        number = _as_int(cid)
        if number is None:
            return 'ERROR: `id` must be the number of a passage from op=search.'
        nearby = self.index.get(state.scope_key, number, around=1)
        if not nearby:
            return f'ERROR: no passage {number} in wiki/ or sources/. Ids change when a note is edited: search again.'
        exact = [row for row in nearby if row['id'] == number]
        with contextlib.suppress(sqlite3.Error):  # usage counts are optional
            self.index.record(state.scope_key, [row['chunk_hash'] for row in exact], used=True)
        anchor = (exact or nearby)[0]
        blocks = []
        for row in sorted(nearby, key=lambda r: (r['id'] != number, r['id'])):
            tag = f"[{row['id']}] {row['title']}"
            span = f"(lines {row['line_start']}-{row['line_end']}, {row['source']})"
            blocks.append((tag, f"{tag} {span}\n{row['body']}"))
        text = render_budget(
            f'Passage {number} and the text around it:',
            blocks,
            max_chars,
            unit='passages',
            hint='open one with op=read id=...',
        )
        return text + self.links_text(state, anchor['source'])

    @staticmethod
    def _opening(lines: list, heads: list) -> str:
        """Text before the first heading, or, when the page starts with its own H1 title, the text between
        that title and the first subheading."""
        lead = heads[0]
        prefix = blank_frontmatter('\n'.join(lines[: lead.line])).strip()
        titled_page = lead.level == 1 and len(heads) >= 2
        if prefix or not titled_page:
            return prefix
        return '\n'.join(lines[lead.line + 1 : heads[1].line]).strip()

    def _outline(self, f: PageFile, lines: list, heads: list, max_chars: int) -> str:
        total = sum(len(row) + 1 for row in lines)
        intro = (
            f'{page_name(f.rel)} ({total:,} characters, {len(lines)} lines, {f.rel}) is longer '
            f'than max_chars={max_chars:,}, so here is its outline. Open one part with '
            'section=<heading>.'
        )
        opening = self._opening(lines, heads)
        if len(opening) > OPENING_MAX:
            opening = opening[:OPENING_MAX].rstrip() + ' ...'
        if opening:
            intro += '\n\nOpening:\n' + opening
        entries = []
        for pos, h in enumerate(heads):
            start, end = section_range(lines, heads, pos)
            size = sum(len(row) + 1 for row in lines[start:end])
            bullet = '  ' * (h.level - 1) + '- ' + '#' * h.level
            entries.append(
                (h.title, f'{bullet} {h.title} (lines {start + 1}-{end}, {size:,} characters)')
            )
        return render_budget(
            intro + '\n\nSections:',
            entries,
            max_chars,
            unit='headings',
            hint='open the part above them with section=<heading>',
        )


def _folder_of(rel: str) -> str:
    """A note's folder, two levels at most: "wiki/marketing", "wiki", "sources/books"."""
    segments = str(rel).split('/')
    return '/'.join(segments[:2]) if len(segments) > 2 else segments[0]


def _name_line(label: str, names: list, room: int, most: int = 0) -> str:
    """ "Label: a, b, c (+N more)" in no more than `room` characters and `most` names (0: no name limit).
    The first name is always there."""
    text = f'{label}: '
    placed = 0
    for name in names:
        if placed:
            piece = ', ' + name
            if len(text) + len(piece) + 14 > room or (most and placed >= most):
                break
        else:
            piece = name
        text += piece
        placed += 1
    hidden = len(names) - placed
    return text + f' (+{hidden} more)' if hidden > 0 else text


def parse_ref(ref: str) -> tuple:
    """(page, section) from "Pareto", "[[Pareto#Áp dụng|alias]]", "wiki/Pareto.md" and similar."""
    text = str(ref or '').strip()
    if text.startswith('[[') and text.endswith(']]'):
        text = text[2:-2]
    page, _sep, section = text.split('|', 1)[0].partition('#')
    page = page.strip().replace('\\', '/')
    while page.startswith('./'):
        page = page[2:]
    return page.strip('/ '), section.strip()


# ---- the `naota_wiki` hub tool ----

TOOL = 'naota_wiki'
DESCRIPTION = (
    "Search the brain's knowledge (the wiki/ and sources/ notes) instead of reading wiki/index.md and whole pages. "
    'op=map: a short overview (page counts, most linked pages, folders, orphans, broken links). op=search with '
    '`query`: matching passages, best first, each with an id, plus linked pages. op=read: `id` for one passage with '
    'the text around it, or `page` (name, [[link]] or path) with an optional `section` heading for only that part. '
    'Read-only. `max_chars` caps the answer.'
)


def _text_property(description: str) -> dict:
    return {'type': 'string', 'description': description}


def _int_property(description: str, low: Optional[int] = None, high: Optional[int] = None) -> dict:
    prop = {'type': 'integer'}
    if low is not None:
        prop.update(minimum=low, maximum=high)
    prop['description'] = description
    return prop


SCHEMA = {
    'type': 'object',
    'properties': {
        'op': {
            'type': 'string',
            'enum': ['search', 'read', 'map'],
            'description': 'search (default), read or map',
        },
        'query': _text_property('What to look for (op=search)'),
        'id': _int_property('Passage id from op=search (op=read)'),
        'page': _text_property('Note name, [[link]] or path (op=read)'),
        'section': _text_property('A heading of that note: only that part is returned (op=read)'),
        'max_chars': _int_property('Answer size cap in characters', BUDGET_MIN, BUDGET_MAX),
        'limit': _int_property('Passages per search', 1, 20),
    },
}

# One engine per state folder, shared by all chats using that folder.
_engines: dict = {}
_engines_lock = threading.Lock()


def engine(state_dir) -> WikiRecall:
    folder = str(Path(state_dir).resolve())
    with _engines_lock:
        shared = _engines.get(folder)
        if shared is None:
            shared = _engines[folder] = WikiRecall(state_dir)
        return shared


def tool_available() -> bool:
    return enabled()


def _as_int(value) -> Optional[int]:
    """int(value), or None when it does not convert."""
    with contextlib.suppress(TypeError, ValueError):
        return int(value)
    return None


def _clamped_budget(value, default: int) -> int:
    asked = None if value in (None, '') else _as_int(value)
    return default if asked is None else max(BUDGET_MIN, min(BUDGET_MAX, asked))


def _search_limit(value) -> int:
    asked = _as_int(value or SEARCH_LIMIT)
    return SEARCH_LIMIT if asked is None else max(1, min(20, asked))


def _dispatch(recall: WikiRecall, root: str, op: str, args: dict) -> str:
    if op == 'map':
        return recall.map_text(root, _clamped_budget(args.get('max_chars'), MAP_MAX))
    if op == 'search':
        return recall.search_text(
            root,
            args.get('query'),
            _clamped_budget(args.get('max_chars'), SEARCH_MAX),
            _search_limit(args.get('limit')),
        )
    if op != 'read':
        return 'ERROR: op must be search, read or map.'
    passage = args.get('id')
    return recall.read_text(
        root,
        passage if passage not in (None, '') else None,
        str(args.get('page') or ''),
        str(args.get('section') or ''),
        _clamped_budget(args.get('max_chars'), READ_MAX),
    )


def run_tool(vault_root: str, args: dict, state_dir) -> str:
    args = args if isinstance(args, dict) else {}
    root = str(vault_root or '').strip()
    if not (root and Path(root).is_dir()):
        return 'ERROR: this chat has no brain folder to search.'
    op = str(args.get('op') or 'search').strip().lower()
    recall = engine(state_dir)
    try:
        return _dispatch(recall, root, op, args)
    except (sqlite3.Error, OSError, UnicodeError, RuntimeError) as exc:
        # The index is only derived data; when it fails the notes can still be read directly.
        return (
            f'ERROR: the wiki index could not be used ({type(exc).__name__}). Read the notes '
            'with naota_read_file and naota_search_files instead.'
        )


def build(vault_root, state_dir) -> tuple:
    """(tool spec, route entry). Not a core tool: its description costs tokens only where tool search shows
    it, and the query-wiki skill points to it for wiki questions."""
    import asyncio

    root = str(vault_root or '')

    async def call(args):
        return await asyncio.to_thread(
            run_tool, root, args if isinstance(args, dict) else {}, state_dir
        )

    tool_spec = {
        'fn': TOOL,
        'server': 'naota',
        'name': TOOL,
        'namespace': 'naota',
        'description': DESCRIPTION,
        'schema': SCHEMA,
    }
    route = {
        'call': call,
        'source_type': 'builtin',
        'source_id': 'naota',
        'effect': 'read',
        'required_mode': 'readonly',
        'health': 'healthy',
    }
    return tool_spec, route
