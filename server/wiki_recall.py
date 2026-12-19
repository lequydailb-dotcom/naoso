"""Search a brain's wiki/ and sources/ notes instead of reading them whole.

Why: the query-wiki skill used to open `wiki/index.md` and then entire pages.
The index alone costs roughly 97 characters per page (measured in learn.py
`_read_index`), about 20,000 characters for a 203-page wiki before any page is
read, and an API engine carries everything it read into every later tool
round. Memory (memory_index.py) and assistant memory (agent_recall.py) were
already searchable; the wiki and sources were not.

The single tool `naota_wiki` answers three kinds of request:

    op=map     a short overview, 1,500 characters unless asked otherwise: page
               counts, the most linked pages, folders, orphans, broken links.
               It replaces reading wiki/index.md just to learn what exists.
    op=search  matching passages, best first, within a character budget, plus
               the pages the hits link to or are linked from.
    op=read    a passage (`id`), a section of a page (`page` + `section`), or a
               page: in full when it fits the budget, otherwise its outline so
               the model can open just the part it needs.

A few ideas come from Graphify (Apache-2.0,
https://github.com/Graphify-Labs/graphify); none of its code does:
- [[wikilinks]] form a graph, so pages one link away from a hit are suggested;
- when the budget runs out the best hit is still shown whole, and the notice
  names what was dropped and which budget would include it;
- a section is cut from the file as it is at read time (up to the next heading
  of the same or a higher level), so it never goes stale and needs no stored
  boundaries.

`STATE_DIR/wiki_recall.db` only holds derived data. The Markdown files remain
the truth, and deleting the database just means a rebuild. Passages live in
agent_recall.RecallIndex (FTS5, updated per file fingerprint); this module adds
tables for pages and links. A note is re-read only when its modification time
or size changes.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

import agent_recall as ar
import graph_builder

ENV_SWITCH = 'NAOTA_WIKI_RECALL'
LINKS_SCHEMA = 'wiki-links-v1'
DB_NAME = 'wiki_recall.db'

MAX_FILES = 5000  # notes indexed per brain, wiki first
SEARCH_MAX = 6000  # default op=search answer size, characters
READ_MAX = 8000  # default op=read answer size
MAP_MAX = 1500  # default op=map answer size
MAP_NAMES = 12  # names listed per map line at the default size
BUDGET_MIN = 1500
BUDGET_MAX = 24000
SEARCH_LIMIT = 8  # most passages a search returns
RELATED_MAX = 6  # linked pages suggested under the hits
LINKS_SHOWN = 10  # names on a "Links to" / "Linked from" line
CUT_NAMED = 6  # passages named when a budget cut drops some
OPENING_MAX = 600  # opening text shown above a long page's outline

# A distilled wiki page outranks the raw source it was written from.
KIND_WEIGHT = {'wiki': 1.0, 'source': 0.85}

_WIKI_DIR_RE = re.compile(r'^(\d+\s*[-_.]\s*)?wiki$', re.IGNORECASE)
_SOURCES_DIR_RE = re.compile(r'^(\d+\s*[-_.]\s*)?sources$', re.IGNORECASE)
_FENCE_RE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.+?)\s*#*\s*$')

_LAYERS = (('wiki', _WIKI_DIR_RE), ('source', _SOURCES_DIR_RE))
_WIKI_NAVIGATION = ('index', 'log')  # catalogue files in wiki/, not knowledge
_FRONTMATTER_SCAN = 200  # lines searched for the closing frontmatter fence
_OFF_VALUES = ('0', 'false', 'no', 'off')

NO_NOTES = (
    'This brain has no notes in wiki/ or sources/ yet, so there is nothing to search. Say so, or ingest a '
    'source first.'
)


def enabled() -> bool:
    switch = str(os.getenv(ENV_SWITCH, '1'))
    return switch.strip().lower() not in _OFF_VALUES


# ---- finding the notes ----


@dataclass(frozen=True)
class PageFile:
    rel: str  # path from the brain root, "/"-separated, with ".md"
    path: Path
    kind: str  # wiki | source
    fingerprint: str  # "<mtime_ns>:<size>"


def page_name(rel: str) -> str:
    """How a note is named to the model: "wiki/ai/Pareto.md" becomes "wiki/ai/Pareto"."""
    text = str(rel or '')
    if text.lower().endswith('.md'):
        return text[:-3]
    return text


def page_key(rel_or_name: str) -> str:
    """Lower-cased last path segment, which is what a [[wikilink]] resolves by
    (same rule as graph_builder)."""
    last_segment = page_name(rel_or_name).replace('\\', '/').split('/')[-1]
    # NFC, because macOS may hand us a decomposed file name while the link
    # typed inside a note is composed.
    return unicodedata.normalize('NFC', last_segment.strip().lower())


def layer_dirs(root: Path) -> list:
    """(kind, folder) for the brain's wiki and sources folders, whatever their
    exact spelling ("wiki", "07 - Wiki", "Sources"). Never creates a folder:
    searching must leave the brain untouched."""
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    found = []
    for kind, pattern in _LAYERS:
        for entry in entries:
            candidate = root / entry
            if pattern.match(entry.strip()) and candidate.is_dir():
                found.append((kind, candidate))
                break
    return found


def _indexable(kind: str, filename: str) -> bool:
    """Markdown files that hold knowledge. Hidden files never do; in wiki/ the
    catalogue (index.md, log.md) and "_" files are navigation."""
    if filename.startswith('.') or not filename.lower().endswith('.md'):
        return False
    if kind != 'wiki':
        return True
    stem = filename[:-3]
    return not stem.startswith('_') and stem.lower() not in _WIKI_NAVIGATION


def scan(root: Path, max_files: int = MAX_FILES) -> tuple:
    """([PageFile], truncated) for the wiki and sources folders. Hidden folders
    are skipped, as is any file that resolves to somewhere outside the brain."""
    collected: list = []
    try:
        brain = Path(root).resolve()
    except OSError:
        return collected, False
    for kind, folder in layer_dirs(root):
        for current, subdirs, filenames in os.walk(folder):
            subdirs[:] = sorted(sub for sub in subdirs if not sub.startswith('.'))
            for filename in sorted(filenames):
                if not _indexable(kind, filename):
                    continue
                if len(collected) >= max_files:
                    return collected, True
                note = Path(current) / filename
                try:
                    # As in naota_read_file: a note that really lives outside
                    # the brain (say a symlink to ~/.ssh/id_rsa.md) is never
                    # indexed or read.
                    if not note.resolve().is_relative_to(brain):
                        continue
                    info = note.stat()
                    rel = note.relative_to(root).as_posix()
                    # SQLite cannot store a name in a legacy encoding: skip that file alone.
                    rel.encode('utf-8')
                except (OSError, ValueError, RuntimeError):
                    # RuntimeError is how Python 3.12 reports a symlink loop.
                    continue
                stamp = f'{info.st_mtime_ns}:{info.st_size}'
                collected.append(PageFile(rel, note, kind, stamp))
    return collected, False


def brain_note_keys(root: Path, max_files: int = 50000) -> frozenset:
    """Link keys of every file anywhere in the brain, from names alone (no stat,
    no read). With these, a [[link]] from the wiki to a daily log or a memory
    fact, or an embed such as `![[photo.jpg]]` or `[[report.pdf]]`, is not
    counted as broken. Notes lose ".md"; other files keep their extension, just
    as their links do."""
    keys = set()
    for _current, subdirs, filenames in os.walk(root):
        subdirs[:] = [sub for sub in subdirs if not sub.startswith('.')]
        for filename in filenames:
            if filename.startswith('.'):
                continue
            keys.add(page_key(filename))
            if len(keys) >= max_files:
                return frozenset(keys)
    return frozenset(keys)


def _frontmatter_end(lines: list) -> int:
    """Index of the first line after a YAML frontmatter block, or 0 when there is none."""
    if not lines or lines[0].strip() != '---':
        return 0
    for number in range(1, min(len(lines), _FRONTMATTER_SCAN)):
        if lines[number].strip() in ('---', '...'):
            return number + 1
    return 0


def blank_frontmatter(text: str) -> str:
    """Replace the YAML frontmatter with empty lines, so passage line numbers
    still match the file."""
    source = str(text or '')
    lines = source.split('\n')
    end = _frontmatter_end(lines)
    if not end:
        return source
    return '\n'.join([''] * end + lines[end:])


def passages_of(f: PageFile, text: str) -> list:
    chunks = ar.document_passages(page_name(f.rel), blank_frontmatter(text))
    return [replace(chunk, kind=f.kind) for chunk in chunks]


# ---- sections, cut from the file when it is read ----


@dataclass(frozen=True)
class Heading:
    line: int  # index of the line, from 0
    level: int
    title: str


def headings(lines: list) -> list:
    """All ATX headings, ignoring the frontmatter and anything inside a code fence."""
    found = []
    open_fence = None  # "`" or "~" while inside a fenced block
    for number in range(_frontmatter_end(lines), len(lines)):
        text = lines[number]
        fence = _FENCE_RE.match(text)
        if fence:
            marker = fence.group(1)[0]
            if open_fence is None:
                open_fence = marker
            elif marker == open_fence:
                open_fence = None
            continue
        if open_fence is not None:
            continue
        heading = _HEADING_RE.match(text)
        if heading:
            found.append(Heading(number, len(heading.group(1)), heading.group(2).strip()))
    return found


def section_range(lines: list, heads: list, index: int) -> tuple:
    """(start, end) line indexes of the section heads[index] opens, end not
    included. It runs to the next heading of the same or a higher level, so
    subsections stay inside it."""
    opener = heads[index]
    end = next(
        (later.line for later in heads[index + 1 :] if later.level <= opener.level), len(lines)
    )
    return opener.line, end


def match_heading(heads: list, wanted: str) -> tuple:
    """(index, "") for the heading `wanted` refers to, or (None, reason). An
    exact match (case and diacritics ignored) wins; otherwise a single heading
    containing the words."""
    target = ar.normalize(str(wanted or '').lstrip('#').strip())
    if not target:
        return None, 'the section name is empty.'
    normalized = [ar.normalize(head.title) for head in heads]
    if target in normalized:
        return normalized.index(target), ''
    partial = [index for index, title in enumerate(normalized) if target in title]
    if len(partial) == 1:
        return partial[0], ''
    if partial:
        listed = '; '.join(heads[index].title for index in partial[:8])
        return None, (
            f'section "{wanted}" matches {len(partial)} headings: {listed}. Pass the full heading.'
        )
    if not heads:
        return None, 'this note has no headings. Read it without `section`.'
    titles = few([head.title for head in heads], 20, sep='; ')
    return None, f'no heading "{wanted}". Headings: {titles}'


def few(names: list, n: int = LINKS_SHOWN, sep: str = ', ') -> str:
    everything = list(names)
    shown = sep.join(everything[:n])
    hidden = len(everything) - n
    return f'{shown} (+{hidden} more)' if hidden > 0 else shown


# ---- output that respects a character budget ----


def render_budget(
    head: str,
    items: list,
    max_chars: int,
    tail: str = '',
    unit: str = 'passages',
    hint: str = 'open one with op=read id=...',
) -> str:
    """Join `head`, the item texts and `tail` within `max_chars`.

    `items` holds (short label, text) pairs, best first. The first item is
    always included in full, even past the budget, because it is the best
    answer and cutting it would hide exactly that. Later items follow while
    they still fit next to `tail`. Whatever is dropped is counted and named,
    together with the budget that would fit it all, so nothing disappears
    silently.
    """
    tail_cost = len(tail) + 2 if tail else 0
    blocks = [head]
    used = len(head)
    kept = 0
    for _label, text in items:
        cost = len(text) + 2
        if kept and used + cost + tail_cost > max_chars:
            break
        blocks.append(text)
        used += cost
        kept += 1
    dropped = items[kept:]
    if dropped:
        needed = len(head) + sum(len(text) + 2 for _label, text in items) + tail_cost + 300
        named = '; '.join(label for label, _text in dropped[:CUT_NAMED])
        if len(dropped) > CUT_NAMED:
            named += '; ...'
        if needed <= BUDGET_MAX:
            remedy = f'call again with max_chars={needed} to get them all'
        else:
            remedy = (
                f'all of them need about {needed:,} characters, over the {BUDGET_MAX:,} limit, '
                'so narrow the request'
            )
        blocks.append(
            f'[{len(dropped)} more {unit} did not fit the {max_chars:,}-character budget: '
            f'{named}. To see them, {hint}, or {remedy}.]'
        )
    if tail:
        blocks.append(tail)
    return '\n\n'.join(blocks)


def fit_lines(head: str, lines: list, first_line: int, max_chars: int, rel: str) -> str:
    """`head` plus as many of `lines` as fit in `max_chars`, cut between lines.
    `first_line` is the 1-based number of lines[0]. When something is left out
    the text says where it stopped and how to continue."""
    kept = []
    used = len(head) + 1
    split_a_line = False
    for line in lines:
        cost = len(line) + 1
        if used + cost > max_chars:
            if not kept:
                # A single line bigger than the budget (a raw transcript, say):
                # show its beginning instead of nothing.
                room = max(0, max_chars - used - 4)
                kept.append(line[:room].rstrip() + ' ...')
                split_a_line = True
            break
        kept.append(line)
        used += cost
    result = head + '\n' + '\n'.join(kept).rstrip()
    complete = len(kept) - (1 if split_a_line else 0)
    left = len(lines) - complete
    if left > 0:
        resume_at = first_line + complete  # first line not shown in full
        if split_a_line:
            where = f'inside line {resume_at}'
        else:
            where = f'at line {resume_at - 1}'
        result += (
            f'\n\n[Cut {where}: {left} more lines. Open a smaller section, raise max_chars, '
            f'or read on with naota_read_file path={rel} offset={resume_at}.]'
        )
    return result


# ---- the index and its queries ----


@dataclass
class State:
    root: Path
    scope_key: str
    files: list
    truncated: bool
    _names: Optional[dict] = field(default=None, repr=False)

    def by_rel(self) -> dict:
        return {f.rel: f for f in self.files}

    def names(self) -> dict:
        """rel -> the name to show: what a [[link]] would say ("Pareto"), or the
        path without ".md" when two notes share that name. Either way it can be
        passed straight back as op=read page=..."""
        if self._names is None:
            key_counts = Counter(page_key(f.rel) for f in self.files)
            shown = {}
            for f in self.files:
                full = page_name(f.rel)
                unique = key_counts[page_key(f.rel)] == 1
                shown[f.rel] = full.rsplit('/', 1)[-1] if unique else full
            self._names = shown
        return self._names

    def name(self, rel: str) -> str:
        return self.names().get(rel) or page_name(rel)


@dataclass
class Graph:
    out: dict  # rel -> rels it links to
    inn: dict  # rel -> rels linking to it
    broken: Counter  # target key -> number of links pointing at no note

    def degree(self, rel: str) -> int:
        return len(self.out.get(rel, ())) + len(self.inn.get(rel, ()))


def scope_key_for(root: Path) -> str:
    return f'wiki::{Path(root).resolve()}'


_PAGE_TABLES = """
    CREATE TABLE IF NOT EXISTS pages(
        scope TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL, page_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, chars INTEGER NOT NULL, PRIMARY KEY(scope, source));
    CREATE TABLE IF NOT EXISTS page_links(
        scope TEXT NOT NULL, source TEXT NOT NULL, target_key TEXT NOT NULL,
        PRIMARY KEY(scope, source, target_key));
"""


class WikiRecall:
    def __init__(self, state_dir):
        self.index = ar.RecallIndex(Path(state_dir) / DB_NAME)
        self._lock = threading.RLock()
        self._tables = False

    def close(self):
        self.index.close()
        self._tables = False

    def _db(self) -> sqlite3.Connection:
        """The shared connection, with the page and link tables in place. They
        are rebuilt from scratch when their schema version changed."""
        conn = self.index._conn()
        if not self._tables:
            with self.index._lock:
                stored = conn.execute(
                    "SELECT value FROM meta WHERE key='wiki_links_schema'"
                ).fetchone()
                if stored is None or stored[0] != LINKS_SCHEMA:
                    for table in ('pages', 'page_links'):
                        conn.execute(f'DROP TABLE IF EXISTS {table}')
                conn.executescript(_PAGE_TABLES)
                conn.execute(
                    "INSERT OR REPLACE INTO meta VALUES('wiki_links_schema', ?)", (LINKS_SCHEMA,)
                )
                conn.commit()
            self._tables = True
        return conn

    # ---- keeping the index current ----

    @staticmethod
    def _store_page(conn, scope, f: PageFile, text: str) -> None:
        own_key = page_key(f.rel)
        conn.execute(
            'INSERT INTO pages VALUES(?,?,?,?,?,?)',
            (scope, f.rel, f.kind, own_key, f.fingerprint, len(text)),
        )
        for link in set(graph_builder.doc_wikilink(text)):
            target = page_key(link)
            if not target or target == own_key:
                continue
            conn.execute(
                'INSERT OR IGNORE INTO page_links VALUES(?,?,?)', (scope, f.rel, target[:200])
            )

    def sync(self, root) -> State:
        """Update one brain's index from its files, reading only the notes
        whose fingerprint changed."""
        root = Path(root).resolve()
        files, truncated = scan(root)
        scope_key = scope_key_for(root)
        scope = ar.scope_token(scope_key)
        cache: dict = {}

        def read(f: PageFile) -> str:
            if f.rel not in cache:
                try:
                    cache[f.rel] = f.path.read_text(encoding='utf-8', errors='replace')
                except OSError:
                    cache[f.rel] = ''
            return cache[f.rel]

        def chunker(f: PageFile):
            return lambda: passages_of(f, read(f))

        with self._lock:
            conn = self._db()
            with self.index._lock:
                indexed = dict(
                    conn.execute('SELECT source, fingerprint FROM pages WHERE scope=?', (scope,))
                )
            changed = [f for f in files if indexed.get(f.rel) != f.fingerprint]
            removed = set(indexed) - {f.rel for f in files}
            if changed or removed:
                with self.index._lock, conn:
                    for rel in [*removed, *(f.rel for f in changed)]:
                        for table in ('pages', 'page_links'):
                            conn.execute(
                                f'DELETE FROM {table} WHERE scope=? AND source=?', (scope, rel)
                            )
                    for f in changed:
                        self._store_page(conn, scope, f, read(f))
            # Passages have fingerprints of their own, so the recall index
            # re-chunks exactly the notes that changed from its point of view.
            sources = [ar.Source(f.rel, f.fingerprint, chunker(f)) for f in files]
            self.index.sync(scope_key, sources)
        return State(root, scope_key, files, truncated)

    def graph(self, state: State, elsewhere: frozenset = frozenset()) -> Graph:
        """Links between the indexed notes. A link that reaches no indexed note
        counts as broken, unless its target is named in `elsewhere` (notes from
        the rest of the brain, such as a daily log or a memory fact)."""
        rels_by_key: dict = {}
        for f in state.files:
            rels_by_key.setdefault(page_key(f.rel), []).append(f.rel)
        indexed = {f.rel for f in state.files}
        conn = self._db()
        with self.index._lock:
            links = conn.execute(
                'SELECT source, target_key FROM page_links WHERE scope=?',
                (ar.scope_token(state.scope_key),),
            ).fetchall()
        result = Graph({}, {}, Counter())
        for source, target_key in links:
            if source not in indexed:
                continue
            targets = rels_by_key.get(target_key)
            if targets:
                for target in targets:
                    if target == source:
                        continue
                    result.out.setdefault(source, set()).add(target)
                    result.inn.setdefault(target, set()).add(source)
            elif target_key not in elsewhere:
                result.broken[target_key] += 1
        return result

    # ---- op=map ----

    def map_text(self, root, max_chars: int = MAP_MAX) -> str:
        state = self.sync(root)
        if not state.files:
            return NO_NOTES
        links = self.graph(state, brain_note_keys(state.root))
        wiki_pages = sum(f.kind == 'wiki' for f in state.files)
        link_count = sum(len(targets) for targets in links.out.values())
        summary = (
            f'Knowledge map: {wiki_pages} wiki pages, {len(state.files) - wiki_pages} sources, '
            f'{link_count} links between them. Find passages with op=search; open a page or one '
            'section with op=read.'
        )
        if state.truncated:
            summary += f' Only the first {MAX_FILES:,} notes are indexed.'

        def by_count(pair):
            return -pair[1], pair[0]

        sections = []
        linked = [f.rel for f in state.files if links.degree(f.rel)]
        if linked:
            linked.sort(key=lambda rel: (-links.degree(rel), rel))
            sections.append(
                ('Most linked', [f'{state.name(rel)} ({links.degree(rel)})' for rel in linked])
            )
        folders = Counter(_folder_of(f.rel) for f in state.files)
        sections.append(
            (
                'Folders',
                [f'{folder} {count}' for folder, count in sorted(folders.items(), key=by_count)],
            )
        )
        orphans = sorted(
            f.rel for f in state.files if f.kind == 'wiki' and not links.inn.get(f.rel)
        )
        if orphans:
            label = (
                f'Orphans, {len(orphans)} wiki pages no other note links to (index.md not counted)'
            )
            sections.append((label, [state.name(rel) for rel in orphans]))
        if links.broken:
            label = f'Broken links, {sum(links.broken.values())} [[links]] to no note'
            shown = [
                f'[[{target}]] x{count}' if count > 1 else f'[[{target}]]'
                for target, count in sorted(links.broken.items(), key=by_count)
            ]
            sections.append((label, shown))
        room = max(200, (max_chars - len(summary)) // max(1, len(sections)))
        # A map is for getting one's bearings: 12 names per line normally, more
        # when a caller such as lint-wiki asks for a bigger map.
        names_per_line = MAP_NAMES * max(1, max_chars // MAP_MAX)
        rows = [_name_line(label, names, room, names_per_line) for label, names in sections]
        return '\n'.join([summary, *rows])

    # ---- op=search ----

    def search_text(
        self, root, query, max_chars: int = SEARCH_MAX, limit: int = SEARCH_LIMIT
    ) -> str:
        query = str(query or '').strip()
        if not query:
            return 'ERROR: op=search needs a query.'
        state = self.sync(root)
        if not state.files:
            return NO_NOTES
        hits = self.index.search(state.scope_key, query, limit=limit, weights=KIND_WEIGHT)
        if not hits:
            similar = self.names_like(state, query)
            suggestion = f' Notes with a similar name: {", ".join(similar)}.' if similar else ''
            return (
                f'Nothing in wiki/ or sources/ matches "{query[:120]}". Try other words, or op=map '
                'to see what is there. If it is not there, say the wiki does not cover it yet.'
                + suggestion
            )
        try:
            self.index.record(state.scope_key, [hit.chunk_hash for hit in hits])
        except sqlite3.Error:
            pass
        tail = self._related_line(state, [hit.source for hit in hits])
        items = []
        for hit in hits:
            body = hit.body
            if len(body) > ar.CHUNK_MAX:
                body = body[: ar.CHUNK_MAX].rstrip() + ' ...'
            label = f'[{hit.id}] {hit.title}'
            items.append((label, f'{label} (lines {hit.line_start}-{hit.line_end})\n{body}'))
        head = f'{len(hits)} passages from wiki/ and sources/ for "{query[:120]}", best first:'
        return render_budget(head, items, max_chars, tail)

    def _related_line(self, state: State, hit_sources: list) -> str:
        """Pages one link away from the top hit pages, most connected first."""
        links = self.graph(state)
        hit_pages = list(dict.fromkeys(hit_sources))
        votes: Counter = Counter()
        for rel in hit_pages[:4]:
            for neighbour in links.out.get(rel, set()) | links.inn.get(rel, set()):
                if neighbour not in hit_pages:
                    votes[neighbour] += 1
        ranked = sorted(votes, key=lambda rel: (-votes[rel], -links.degree(rel), rel))
        related = ranked[:RELATED_MAX]
        if not related:
            return ''
        listed = ', '.join(state.name(rel) for rel in related)
        return f'Linked to these notes (open with op=read page=...): {listed}'

    def names_like(self, state: State, text: str, n: int = 5) -> list:
        """For a miss: notes whose file name shares words with `text`, wiki pages first."""
        wanted = ar.terms(text)
        if not wanted:
            return []

        def matches(term, words):
            return any(word == term or (len(term) >= 3 and word.startswith(term)) for word in words)

        ranked = []
        for f in state.files:
            words = ar.normalize(page_key(f.rel)).split()
            shared = sum(1 for term in wanted if matches(term, words))
            if shared:
                ranked.append((-shared, f.kind != 'wiki', f.rel))
        ranked.sort()
        return [state.name(rel) for _shared, _not_wiki, rel in ranked[:n]]

    # ---- op=read ----

    def resolve(self, state: State, ref: str) -> tuple:
        """(PageFile, note) for a page name, [[link]] or path, or (None, reason).
        A name shared by several notes is refused with the candidates listed,
        unless exactly one of them is a wiki page: the distilled page is chosen
        and the note mentions the others."""
        wanted = str(ref or '').strip().casefold()
        if not wanted:
            return None, 'the page name is empty.'
        as_file = wanted if wanted.endswith('.md') else f'{wanted}.md'
        exact = next((f for f in state.files if f.rel.casefold() == as_file), None)
        if exact is not None:
            return exact, ''
        candidates = [f for f in state.files if f.rel.casefold().endswith('/' + as_file)]
        if not candidates:
            key = page_key(wanted)
            candidates = [f for f in state.files if page_key(f.rel) == key]
        if len(candidates) == 1:
            return candidates[0], ''
        if not candidates:
            similar = self.names_like(state, ref)
            if similar:
                advice = f' Similar names: {", ".join(similar)}.'
            else:
                advice = ' Find it with op=search.'
            return None, f'no note "{ref}" in wiki/ or sources/.' + advice
        wiki_pages = [f for f in candidates if f.kind == 'wiki']
        if len(wiki_pages) == 1:
            chosen = wiki_pages[0]
            others = [page_name(f.rel) for f in candidates if f is not chosen]
            return chosen, f'Other notes with this name: {", ".join(others[:6])}.'
        listed = ', '.join(page_name(f.rel) for f in candidates[:8])
        return None, (
            f'"{ref}" matches {len(candidates)} notes: {listed}. Pass the path of the one you mean.'
        )

    def links_text(self, state: State, rel: str, g: Optional[Graph] = None) -> str:
        links = g or self.graph(state)
        lines = []
        for label, related in (('Links to', links.out), ('Linked from', links.inn)):
            names = sorted(state.name(other) for other in related.get(rel, ()))
            if names:
                lines.append(f'{label}: {few(names)}')
        if not lines:
            return ''
        return '\n\n' + '\n'.join(lines)

    def read_text(
        self, root, cid=None, page: str = '', section: str = '', max_chars: int = READ_MAX
    ) -> str:
        state = self.sync(root)
        if not state.files:
            return NO_NOTES
        if cid is not None:
            return self._read_passage(state, cid, max_chars)
        ref, section_in_ref = parse_ref(page)
        if not ref:
            return 'ERROR: op=read needs `id` (a passage from op=search) or `page` (a note name, [[link]] or path).'
        note_file, remark = self.resolve(state, ref)
        if note_file is None:
            return f'ERROR: {remark}'
        try:
            text = note_file.path.read_text(encoding='utf-8', errors='replace')
        except OSError as exc:
            return f'ERROR: {note_file.rel} could not be read ({type(exc).__name__}).'
        rel = note_file.rel
        name = page_name(rel)
        lines = text.split('\n')
        footer = self.links_text(state, rel) + (f'\n\n{remark}' if remark else '')
        wanted_section = str(section or '').strip() or section_in_ref
        heads = headings(lines)
        if wanted_section:
            index, why = match_heading(heads, wanted_section)
            if index is None:
                return f'ERROR: {name}: {why}'
            start, end = section_range(lines, heads, index)
            title = (
                f'{name} › {heads[index].title} (lines {start + 1}-{end} of {len(lines)}, {rel})'
            )
            return fit_lines(title, lines[start:end], start + 1, max_chars, rel) + footer
        if heads and len(text) > max_chars:
            return self._outline(note_file, lines, heads, max_chars) + footer
        title = f'{name} ({len(lines)} lines, {rel})'
        return fit_lines(title, lines, 1, max_chars, rel) + footer

    def _read_passage(self, state: State, cid, max_chars: int) -> str:
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            return 'ERROR: `id` must be the number of a passage from op=search.'
        rows = self.index.get(state.scope_key, cid, around=1)
        if not rows:
            return f'ERROR: no passage {cid} in wiki/ or sources/. Ids change when a note is edited: search again.'
        asked = [row for row in rows if row['id'] == cid]
        try:
            self.index.record(state.scope_key, [row['chunk_hash'] for row in asked], used=True)
        except sqlite3.Error:
            pass
        centre = asked[0] if asked else rows[0]
        items = []
        for row in sorted(rows, key=lambda row: (row['id'] != cid, row['id'])):
            label = f"[{row['id']}] {row['title']}"
            where = f"(lines {row['line_start']}-{row['line_end']}, {row['source']})"
            items.append((label, f"{label} {where}\n{row['body']}"))
        rendered = render_budget(
            f'Passage {cid} and the text around it:',
            items,
            max_chars,
            unit='passages',
            hint='open one with op=read id=...',
        )
        return rendered + self.links_text(state, centre['source'])

    @staticmethod
    def _opening(lines: list, heads: list) -> str:
        """Text before the first heading; when the page opens with its own H1
        title, the text between that title and the first sub-heading."""
        first = heads[0]
        before = blank_frontmatter('\n'.join(lines[: first.line])).strip()
        if before or first.level != 1 or len(heads) < 2:
            return before
        return '\n'.join(lines[first.line + 1 : heads[1].line]).strip()

    def _outline(self, f: PageFile, lines: list, heads: list, max_chars: int) -> str:
        size_total = sum(len(line) + 1 for line in lines)
        intro = (
            f'{page_name(f.rel)} ({size_total:,} characters, {len(lines)} lines, {f.rel}) is longer '
            f'than max_chars={max_chars:,}, so here is its outline. Open one part with '
            'section=<heading>.'
        )
        opening = self._opening(lines, heads)
        if opening:
            if len(opening) > OPENING_MAX:
                opening = opening[:OPENING_MAX].rstrip() + ' ...'
            intro += f'\n\nOpening:\n{opening}'
        rows = []
        for index, head in enumerate(heads):
            start, end = section_range(lines, heads, index)
            chars = sum(len(line) + 1 for line in lines[start:end])
            indent = '  ' * (head.level - 1)
            marks = '#' * head.level
            rows.append(
                (
                    head.title,
                    f'{indent}- {marks} {head.title} (lines {start + 1}-{end}, {chars:,} characters)',
                )
            )
        return render_budget(
            intro + '\n\nSections:',
            rows,
            max_chars,
            unit='headings',
            hint='open the part above them with section=<heading>',
        )


def _folder_of(rel: str) -> str:
    """A note's folder, at most two levels deep: "wiki/marketing", "wiki", "sources/books"."""
    segments = str(rel).split('/')
    if len(segments) > 2:
        return '/'.join(segments[:2])
    return segments[0]


def _name_line(label: str, names: list, room: int, most: int = 0) -> str:
    """ "Label: a, b, c (+N more)" in at most `room` characters and `most` names
    (0 means no name limit). The first name is always shown."""
    line = f'{label}: '
    count = 0
    for name in names:
        if count:
            addition = ', ' + name
            too_long = len(line) + len(addition) + 14 > room
            if too_long or (most and count >= most):
                break
        else:
            addition = name
        line += addition
        count += 1
    if count < len(names):
        line += f' (+{len(names) - count} more)'
    return line


def parse_ref(ref: str) -> tuple:
    """(page, section) out of "Pareto", "[[Pareto#Áp dụng|alias]]", "wiki/Pareto.md" and the like."""
    target = str(ref or '').strip()
    if target.startswith('[[') and target.endswith(']]'):
        target = target[2:-2]
    target = target.split('|', 1)[0]
    target, _hash, section = target.partition('#')
    target = target.strip().replace('\\', '/')
    while target.startswith('./'):
        target = target[2:]
    return target.strip('/ '), section.strip()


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


SCHEMA = {
    'type': 'object',
    'properties': {
        'op': {
            'type': 'string',
            'enum': ['search', 'read', 'map'],
            'description': 'search (default), read or map',
        },
        'query': _text_property('What to look for (op=search)'),
        'id': {'type': 'integer', 'description': 'Passage id from op=search (op=read)'},
        'page': _text_property('Note name, [[link]] or path (op=read)'),
        'section': _text_property('A heading of that note: only that part is returned (op=read)'),
        'max_chars': {
            'type': 'integer',
            'minimum': BUDGET_MIN,
            'maximum': BUDGET_MAX,
            'description': 'Answer size cap in characters',
        },
        'limit': {
            'type': 'integer',
            'minimum': 1,
            'maximum': 20,
            'description': 'Passages per search',
        },
    },
}

# One engine per state folder, shared by every chat that uses it.
_engines: dict = {}
_engines_lock = threading.Lock()


def engine(state_dir) -> WikiRecall:
    key = str(Path(state_dir).resolve())
    with _engines_lock:
        if key not in _engines:
            _engines[key] = WikiRecall(state_dir)
        return _engines[key]


def tool_available() -> bool:
    return enabled()


def _clamped_budget(value, default: int) -> int:
    if value is None or value == '':
        return default
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return default
    return min(BUDGET_MAX, max(BUDGET_MIN, requested))


def _search_limit(value) -> int:
    try:
        return min(20, max(1, int(value or SEARCH_LIMIT)))
    except (TypeError, ValueError):
        return SEARCH_LIMIT


def run_tool(vault_root: str, args: dict, state_dir) -> str:
    if not isinstance(args, dict):
        args = {}
    root = str(vault_root or '').strip()
    if not root or not Path(root).is_dir():
        return 'ERROR: this chat has no brain folder to search.'
    op = str(args.get('op') or 'search').strip().lower()
    recall = engine(state_dir)
    try:
        if op == 'search':
            return recall.search_text(
                root,
                args.get('query'),
                _clamped_budget(args.get('max_chars'), SEARCH_MAX),
                _search_limit(args.get('limit')),
            )
        if op == 'read':
            passage = args.get('id')
            return recall.read_text(
                root,
                None if passage in (None, '') else passage,
                str(args.get('page') or ''),
                str(args.get('section') or ''),
                _clamped_budget(args.get('max_chars'), READ_MAX),
            )
        if op == 'map':
            return recall.map_text(root, _clamped_budget(args.get('max_chars'), MAP_MAX))
        return 'ERROR: op must be search, read or map.'
    except (sqlite3.Error, OSError, UnicodeError, RuntimeError) as exc:
        # The index is derived data; if it breaks, the notes themselves are still readable.
        return (
            f'ERROR: the wiki index could not be used ({type(exc).__name__}). Read the notes '
            'with naota_read_file and naota_search_files instead.'
        )


def build(vault_root, state_dir) -> tuple:
    """(tool spec, route entry). Not a core tool: its description is only paid
    for where tool search surfaces it, and the query-wiki skill names it for
    questions about the wiki."""
    import asyncio

    root = str(vault_root or '')

    async def call(args):
        payload = args if isinstance(args, dict) else {}
        return await asyncio.to_thread(run_tool, root, payload, state_dir)

    spec = dict(
        fn=TOOL,
        server='naota',
        name=TOOL,
        namespace='naota',
        description=DESCRIPTION,
        schema=SCHEMA,
    )
    entry = dict(
        call=call,
        source_type='builtin',
        source_id='naota',
        effect='read',
        required_mode='readonly',
        health='healthy',
    )
    return spec, entry
