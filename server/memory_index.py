"""A searchable copy of a brain's memory files (Adaptive Context Runtime, Phase 8).

The Markdown files stay the truth. The database built here only keeps short excerpts and the
relative path and lines they came from, so it can be thrown away and rebuilt at any time; removing
it never touches a memory file.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import sqlite_tune
from capability_registry import brain_scope
from context_compiler import ContextItem, HeuristicTokenizer

# Bumping the schema version makes every brain rebuild its index even if no file changed, which is
# what a change in chunking or scoring needs. History:
#   v2  line references point at the real line numbers of the file
#   v3  record ids hash the scope too, so ids built without it must be replaced
#   v4  agents/*/runs/ is skipped; template labels ("Vì sao:", "Áp dụng:") stop being subjects;
#       always_on looks at path segments that begin with the word, not at any substring
#   v5  only a specific label of two or more words makes a subject (never a tag or a heading)
#   v6  incremental rebuild; the full-text table stores the folded text ("đ" as "d") so a query
#       typed without marks still matches; the keyword stage asks the full-text index instead of
#       scanning everything with LIKE '%term%'
INDEX_SCHEMA_VERSION = 'memory-index-v6'
INDEX_POLICY_VERSION = 'memory-retrieval-cascade-v1'

_WORDS = re.compile(r'[^\W_]{2,}', re.UNICODE)
_WIKILINK_TARGET = re.compile(r'\[\[([^\]|#]+)')
_INLINE_CODE = re.compile(r'`([^`]{2,80})`')
_MARKDOWN_HEADING = re.compile(r'^(#{1,6})\s+(.+?)\s*$')
_SPACES = re.compile(r'\s+')
# Words that show the person is asking about something said or decided before.
_ASKS_ABOUT_THE_PAST = re.compile(
    r'\b('
    + '|'.join(
        (
            'nhớ',
            'memory',
            'trước đây',
            'lần trước',
            'đã nói',
            'hôm trước',
            'của anh',
            'của tôi',
            'remember',
            'previously',
            'last time',
            'my preference',
            'we decided',
        )
    )
    + r')\b',
    re.IGNORECASE,
)

_CHUNK_CHARS = 1400  # largest excerpt kept per record
_DETAIL_CHARS = 1800  # largest passage re-read from the source file
_BATCH = 400  # ids per IN (...) clause, under SQLite's parameter limit


def _digest(value: str) -> str:
    return hashlib.sha256(str(value or '').encode('utf-8', errors='replace')).hexdigest()


def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _fold_words(value: str) -> str:
    """Lowercase words without diacritics, separated by single spaces.

    NFKD does not split "đ", so it is mapped by hand; the index and the query must fold the same.
    """
    text = str(value or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFKD', text.casefold())
    bare = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(_WORDS.findall(bare))


# Labels the facts template writes into many files ("**Vì sao:**", "**Áp dụng:**"), plus section
# names also written as labels. Taken as subjects, they made any two recalled facts that share one
# look like a conflict whatever they said (147 files of one brain shared "vi sao").
_TEMPLATE_LABELS = frozenset(
    (
        # Vietnamese, folded
        'ap dung',
        'boi canh',
        'cach ap dung',
        'cap nhat',
        'chi tiet',
        'ghi chu',
        'ket luan',
        'ket qua',
        'ly do',
        'luu y',
        'mo ta',
        'ngay',
        'noi dung',
        'nguon',
        'tom tat',
        'vi du',
        'vi sao',
        # English
        'apply',
        'context',
        'date',
        'description',
        'details',
        'example',
        'how to apply',
        'note',
        'notes',
        'reason',
        'result',
        'source',
        'summary',
        'task',
        'updated',
        'why',
        # section names ("**Quyết định đã chốt:** ...")
        'bai hoc tu hoc',
        'lien quan',
        'luat chu dao',
        'quyet dinh da chot',
        'related',
    )
)
_LEADING_LABEL = re.compile(r'^[-*]?\s*([^:\n=]{2,100})\s*[:=]')


def _label_subject(text: str, tag: str = '') -> str:
    """What one paragraph is specifically about, taken from its leading label, or "".

    "Giá gói Pro: 500k" gives "gia goi pro". retrieve() reports two records from different files
    with the same subject as a conflict, so a subject has to name one precise thing. Rejected:
    - template labels (_TEMPLATE_LABELS);
    - a one-word label, which is a tag or brand prefix ("GROUP: ...", "SOHO: ..."; 57 unrelated
      files of one brain began with "GROUP:"). A real label straight after such a tag is still a
      subject, prefixed by the tag, so "GROUP: Giá gói Pro: 500k" and "GROUP: Giá gói Pro: 700k"
      still conflict as "group gia goi pro". Only one tag level is looked through.
    The price: a genuine one-word attribute ("Hotline: ...") no longer pairs across files.
    """
    found = _LEADING_LABEL.match(text)
    label = _fold_words(found.group(1)) if found else ''
    if not label or label in _TEMPLATE_LABELS:
        return ''
    if ' ' in label:
        subject = f'{tag} {label}' if tag else label
        return subject[:160]
    if tag:
        return ''
    return _label_subject(text[found.end() :].strip(), label)


# A path segment that BEGINS with one of these words is a core memory (identity.md, profile/,
# core-facts-x.md). Matching any substring used to let reference-...-google-business-profile.md
# take recall slots on every turn. `always_on: true` in the frontmatter works for any file.
_CORE_FILE_WORDS = ('identity', 'profile', 'core-facts')


def _always_on_path(relative: str) -> bool:
    def names_core(segment: str) -> bool:
        name = segment.removesuffix('.md')
        return any(
            name == word or (name.startswith(word) and name[len(word)] in '-_. ')
            for word in _CORE_FILE_WORDS
        )

    return any(names_core(segment) for segment in str(relative or '').casefold().split('/'))


def _is_agent_run_log(relative_mem: str) -> bool:
    """True for agents/<slug>/runs/*.md, the raw log of every agent run.

    Those logs repeat the task and old answers, so indexing them fed past chats back into recall.
    An agent's lessons and the owner's rules for it are in agents/<slug>/MEMORY.md instead.
    """
    segments = str(relative_mem or '').casefold().split('/')
    return len(segments) > 3 and segments[0] == 'agents' and segments[2] == 'runs'


_FILLER_TERMS = frozenset(
    'cua cho voi nhung mot nay kia the anh toi co khong la gi nho and for that what does'.split()
)


def _query_terms(value: str) -> list[str]:
    """Distinct folded words of a text, in order, without filler words."""
    unique = dict.fromkeys(_fold_words(value).split())
    return [term for term in unique if term not in _FILLER_TERMS]


def _memory_folder(brain: Path) -> Path:
    """brain/memory, or the older brain/Memory when only that one exists."""
    lowercase, capitalized = brain / 'memory', brain / 'Memory'
    if lowercase.is_dir() or not capitalized.is_dir():
        return lowercase
    return capitalized


def _read_frontmatter(lines: list[str]) -> tuple[dict, int]:
    """(key -> value, index of the first body line) for a leading "---" block; ({}, 0) if none.

    Only the first 200 lines are searched for the closing "---".
    """
    if not lines or lines[0].strip() != '---':
        return {}, 0
    closing = -1
    for position in range(1, min(len(lines), 200)):
        if lines[position].strip() == '---':
            closing = position
            break
    if closing < 0:
        return {}, 0
    fields = {}
    for line in lines[1:closing]:
        key, colon, value = line.partition(':')
        key = key.strip().casefold()
        if colon and key:
            fields[key] = value.strip().strip('\'"')
    return fields, closing + 1


def _number(raw, default: float) -> float:
    """A frontmatter number like "0.9" or "1", or `default` for anything else."""
    text = str(raw or '')
    return float(text) if text.replace('.', '', 1).isdigit() else default


def _excerpts(lines: list[str], first_line: int, default_title: str) -> list[tuple]:
    """[(section title, first line, last line, text)] for the body of a memory file.

    Line numbers are the real 1-based lines of the file, so a reference "file:#Lx-Ly" points at
    the right place. An older version counted newlines after dropping blank lines, so every chunk
    after the first drifted and the detail read later could come from another fact.
    Paragraphs (split by blank lines) are cut into pieces of at most _CHUNK_CHARS; a single line
    longer than that is cut by characters and keeps its line number.
    """
    pieces: list[tuple] = []
    title = default_title
    pending: list[tuple[int, str]] = []

    def pack(paragraph: list[tuple[int, str]]) -> None:
        group: list[tuple[int, str]] = []
        used = 0

        def close_group() -> None:
            joined = '\n'.join(content for _line, content in group).strip()
            if joined:
                pieces.append((title, group[0][0], group[-1][0], joined))

        for line_no, content in paragraph:
            if group and used + len(content) + 1 > _CHUNK_CHARS:
                close_group()
                group, used = [], 0
            if len(content) > _CHUNK_CHARS:
                for offset in range(0, len(content), _CHUNK_CHARS):
                    cut = content[offset : offset + _CHUNK_CHARS].strip()
                    if cut:
                        pieces.append((title, line_no, line_no, cut))
                continue
            group.append((line_no, content))
            used += len(content) + 1
        if group:
            close_group()

    def end_section() -> None:
        paragraph: list[tuple[int, str]] = []
        for line_no, content in pending:
            if content.strip():
                paragraph.append((line_no, content))
            elif paragraph:
                pack(paragraph)
                paragraph = []
        if paragraph:
            pack(paragraph)
        pending.clear()

    for position in range(first_line, len(lines)):
        heading = _MARKDOWN_HEADING.match(lines[position])
        if heading is None:
            pending.append((position + 1, lines[position]))
            continue
        end_section()
        title = heading.group(2).strip()[:240]
    end_section()
    return pieces


def _build_records(text: str, relative: str, source_hash: str, scope: str) -> list[dict]:
    """Index records for one memory file."""
    lines = text.splitlines()
    meta, body_start = _read_frontmatter(lines)
    default_title = str(meta.get('title') or Path(relative).stem)
    pieces = _excerpts(lines, body_start, default_title)
    if not pieces and text.strip():
        pieces = [(default_title, 1, 1, text.strip()[:_CHUNK_CHARS])]

    always_on = str(meta.get('always_on') or '').casefold() in ('1', 'true', 'yes', 'on')
    always_on = always_on or _always_on_path(relative)
    confidence = _number(meta.get('confidence'), 0.8)
    importance = _number(meta.get('importance'), 1.0 if always_on else 0.7)
    tag_text = str(meta.get('topics') or meta.get('tags') or '')

    records = []
    for title, line_start, line_end, excerpt in pieces:
        flat = _SPACES.sub(' ', excerpt).strip()
        if len(flat) < 8:
            continue
        mentioned = _WIKILINK_TARGET.findall(excerpt) + _INLINE_CODE.findall(excerpt)
        entities = list(dict.fromkeys(name.strip() for name in mentioned if name.strip()))[:20]
        # record_id is the global primary key of memory_records, which every brain shares. Without
        # the scope in the hash, two brains holding the same memory file (same relative path, line
        # and text) produced one id, and rebuilding the second brain failed on a UNIQUE constraint
        # because it only clears its own old records.
        record_id = 'mem_' + _digest(f'{scope}|{relative}|{line_start}|{flat}')[:24]
        records.append(
            {
                'record_id': record_id,
                'title': title,
                'content_ref': relative,
                'excerpt': flat,
                'normalized': _fold_words(title + ' ' + flat),
                'topics': _query_terms(tag_text + ' ' + title)[:20],
                'entities': entities,
                'valid_from': meta.get('valid_from') or None,
                'valid_to': meta.get('valid_to') or None,
                'confidence': confidence,
                'importance': importance,
                'source_refs': [f'file:{relative}#L{line_start}-L{line_end}'],
                'source_hash': source_hash,
                # No fallback to the heading: many files share section names ("## Bài học (tự
                # học)" in every assistant's MEMORY.md, "Liên quan", "Quyết định đã chốt"), and
                # records of one file are never paired, so a heading subject could only pair two
                # files that merely share a section name, which is no contradiction.
                'subject': _label_subject(flat),
                'always_on': int(always_on),
                'line_start': line_start,
                'line_end': line_end,
            }
        )
    return records


def _memory_files(brain: Path) -> list[tuple[str, Path, int, int]]:
    """[(path relative to the brain, path, mtime_ns, size)] of the indexable memory files, sorted.

    Raw conversation logs and agent run logs are left out.
    """
    folder = _memory_folder(brain)
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.rglob('*.md')):
        try:
            inside = path.relative_to(folder).as_posix()
            if inside.casefold().startswith('conversations/') or _is_agent_run_log(inside):
                continue
            info = path.stat()
            found.append((path.relative_to(brain).as_posix(), path, info.st_mtime_ns, info.st_size))
        except (OSError, ValueError):
            continue
    return found


def _placeholders(count: int) -> str:
    return ','.join('?' * count)


def _in_batches(ids: list):
    for offset in range(0, len(ids), _BATCH):
        yield ids[offset : offset + _BATCH]


def _ranking_key(record: dict) -> tuple:
    return (
        -float(record.get('retrieval_score') or 0),
        -float(record.get('importance') or 0),
        record['record_id'],
    )


def _coverage(wanted: list[str], records: list[dict]) -> float:
    """Share of the wanted terms that appear somewhere in the records' folded text."""
    if not wanted:
        return 1.0
    present = set(' '.join(r.get('normalized') or '' for r in records).split())
    distinct = set(wanted)
    return len(distinct & present) / max(1, len(distinct))


def _term_overlap(terms: list[str], record: dict) -> float:
    return len(set(terms) & set(record['normalized'].split())) / max(1, len(terms))


def _prefix_query(term: str) -> str:
    return '"' + term.replace('"', '') + '"*'


def _conflicting_pairs(records: list[dict]) -> list[tuple[str, str]]:
    """Pairs of records from different files that say different things about one subject.

    What counts as a subject is settled when indexing, see _label_subject.
    """
    by_subject: dict[str, list[dict]] = {}
    for record in records:
        if record.get('subject'):
            by_subject.setdefault(record['subject'], []).append(record)
    pairs = []
    for same_subject in by_subject.values():
        for position, first in enumerate(same_subject):
            for second in same_subject[position + 1 :]:
                other_file = first['source_hash'] != second['source_hash']
                if other_file and first['normalized'] != second['normalized']:
                    pairs.append((first['record_id'], second['record_id']))
    return pairs


_TABLES = (
    """CREATE TABLE IF NOT EXISTS index_meta(
        scope TEXT PRIMARY KEY, schema_version TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
        source_count INTEGER NOT NULL, record_count INTEGER NOT NULL,
        rebuilt_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS memory_sources(
        scope TEXT NOT NULL, source_path TEXT NOT NULL, source_hash TEXT NOT NULL,
        record_count INTEGER NOT NULL, PRIMARY KEY(scope,source_path))""",
    """CREATE TABLE IF NOT EXISTS memory_records(
        record_id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL,
        content_ref TEXT NOT NULL, excerpt TEXT NOT NULL, normalized TEXT NOT NULL,
        topics_json TEXT NOT NULL, entities_json TEXT NOT NULL,
        valid_from TEXT, valid_to TEXT, confidence REAL NOT NULL,
        importance REAL NOT NULL, source_refs_json TEXT NOT NULL,
        source_hash TEXT NOT NULL, subject TEXT NOT NULL, always_on INTEGER NOT NULL,
        line_start INTEGER NOT NULL, line_end INTEGER NOT NULL)""",
    'CREATE INDEX IF NOT EXISTS idx_memory_records_scope ON memory_records(scope,always_on,subject)',
    """CREATE TABLE IF NOT EXISTS memory_source_stats(
        scope TEXT NOT NULL, source_path TEXT NOT NULL, stat TEXT NOT NULL,
        PRIMARY KEY(scope,source_path))""",
    'CREATE INDEX IF NOT EXISTS idx_memory_records_content ON memory_records(scope,content_ref)',
    """CREATE TABLE IF NOT EXISTS memory_links(
        scope TEXT NOT NULL, left_id TEXT NOT NULL, right_id TEXT NOT NULL,
        relation TEXT NOT NULL, weight REAL NOT NULL,
        PRIMARY KEY(scope,left_id,right_id))""",
)
_FULLTEXT_TABLE = (
    'CREATE VIRTUAL TABLE IF NOT EXISTS memory_records_fts USING fts5('
    "record_id UNINDEXED,title,excerpt,topics,entities,tokenize='unicode61 remove_diacritics 2')"
)
# Full-text hits joined back to their record (same rowid) inside one brain.
_FULLTEXT_JOIN = (
    'FROM memory_records_fts JOIN memory_records r ON r.rowid=memory_records_fts.rowid '
    'WHERE memory_records_fts MATCH ? AND r.scope=? AND memory_records_fts.record_id=r.record_id '
)
_RECORD_COLUMNS = 18


@dataclass(frozen=True)
class MemoryRetrieval:
    records: tuple[dict, ...]
    confidence: float
    coverage: float
    stages: tuple[str, ...]
    widened: bool
    fallback_required: bool
    fallback_reason: str
    conflicts: tuple[tuple[str, str], ...]
    index_revision: str

    def context_items(self, chars_per_token: float = 3.0) -> tuple[ContextItem, ...]:
        """The recalled records as context items, best first, with their conflicts attached."""
        counter = HeuristicTokenizer('memory', 'derived', chars_per_token)
        rivals: dict[str, list[str]] = {}
        for first, second in self.conflicts:
            rivals.setdefault(first, []).append(second)
            rivals.setdefault(second, []).append(first)
        built = []
        for position, record in enumerate(self.records):
            record_id = str(record['record_id'])
            refs = record.get('source_refs') or []
            origin = refs[0] if refs else 'memory:unknown'
            body = record.get('detail') or record.get('excerpt') or ''
            content = f'Memory fact (source: {origin}):\n{body}'
            built.append(
                ContextItem(
                    id=record_id,
                    kind='retrieved_memory',
                    content=content,
                    source_ref=origin,
                    token_cost=counter.count_text(content),
                    relevance=max(0.2, 1.0 - position * 0.08),
                    confidence=float(record.get('retrieval_score') or self.confidence or 0.5),
                    authority=float(record.get('importance') or 0.7),
                    freshness=1.0,
                    required=False,
                    trust='memory_source',
                    conflicts_with=tuple(rivals.get(record_id, [])),
                    metadata={
                        'index_revision': self.index_revision,
                        'source_hash': record.get('source_hash') or '',
                    },
                )
            )
        return tuple(built)


class MemoryIndex:
    """One SQLite file under the state folder, holding the memory index of every brain by scope."""

    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / 'memory_index.db'
        self._connection: sqlite3.Connection | None = None
        self._guard = threading.RLock()
        self._fts = True  # False when this SQLite has no FTS5

    def _open(self) -> sqlite3.Connection:
        with self._guard:
            if self._connection is None:
                self._connection = self._create_connection()
            return self._connection

    def _create_connection(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        sqlite_tune.normal_if_wal(db)  # no fsync on every commit (2026-11-10), see sqlite_tune.py
        for statement in _TABLES:
            db.execute(statement)
        try:
            db.execute(_FULLTEXT_TABLE)
            self._fts = True
        except sqlite3.OperationalError:
            self._fts = False
        db.commit()
        return db

    def close(self) -> None:
        with self._guard:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    # ---- Building ------------------------------------------------------------------------------
    def rebuild(self, brain: str | Path, force: bool = False) -> dict:
        """Make the brain's index match its memory files.

        Since v6 this is incremental: a file with the same size and mtime is not even opened, a
        file whose text is unchanged keeps its records, and only records of changed or deleted
        files are replaced. Before, one new memory file meant re-reading and re-chunking every file
        and relinking everything, so a turn after a memory write got slower as memory grew. A new
        schema version, or `force`, still rebuilds from scratch.
        """
        brain = Path(brain).resolve()
        scope = brain_scope(brain)
        files = _memory_files(brain)
        # Only stat data: an unchanged memory costs no file reads on a turn.
        fingerprint = _digest(
            _canonical_json([(rel, mtime, size) for rel, _p, mtime, size in files])
        )
        db = self._open()
        with self._guard:
            meta = db.execute('SELECT * FROM index_meta WHERE scope=?', (scope,)).fetchone()
            # The fingerprint only notices changed files. A code update that changes chunking or
            # scoring changes no file, so the schema version is compared too; otherwise a stale
            # index would be served long after the fix shipped.
            same_schema = bool(meta) and meta['schema_version'] == INDEX_SCHEMA_VERSION
            if same_schema and not force and meta['source_fingerprint'] == fingerprint:
                return {
                    'rebuilt': False,
                    'revision': meta['revision'],
                    'source_count': meta['source_count'],
                    'record_count': meta['record_count'],
                }
            full = bool(force or not same_schema)
            stored_hash, stored_stat = ({}, {}) if full else self._stored_sources(db, scope)
            on_disk = {rel: (path, f'{mtime}:{size}') for rel, path, mtime, size in files}
            removed = [rel for rel in stored_hash if rel not in on_disk]
            changed: list[tuple[str, str, str]] = []  # (relative path, text, hash)
            touched: list[tuple[str, str]] = []  # (relative path, stat): new stat, same text
            for relative, (path, stat) in on_disk.items():
                known = relative in stored_hash
                if known and stored_stat.get(relative) == stat:
                    continue
                try:
                    text = path.read_text(encoding='utf-8', errors='replace')
                except OSError:
                    if known:
                        removed.append(relative)
                    continue
                text_hash = _digest(text)
                if known and stored_hash[relative] == text_hash:
                    touched.append((relative, stat))
                else:
                    changed.append((relative, text, text_hash))
            fresh = [
                record
                for relative, text, text_hash in changed
                for record in _build_records(text, relative, text_hash, scope)
            ]
            with db:
                if full:
                    self._clear_scope(db, scope)
                else:
                    for relative in removed + [entry[0] for entry in changed]:
                        self._forget_source(db, scope, relative)
                self._store_sources(db, scope, changed, fresh, touched, on_disk)
                self._insert_records(db, scope, fresh)
                self._link(db, scope, fresh)
                revision, source_count, record_count = self._stamp(db, scope, fingerprint)
            return {
                'rebuilt': True,
                'revision': revision,
                'source_count': source_count,
                'record_count': record_count,
                'changed_sources': len(changed),
                'removed_sources': len(removed),
                'full': full,
            }

    @staticmethod
    def _stored_sources(db: sqlite3.Connection, scope: str) -> tuple[dict, dict]:
        """(path -> text hash, path -> "mtime:size") as recorded by the last build."""
        hashes = {
            row['source_path']: row['source_hash']
            for row in db.execute(
                'SELECT source_path, source_hash FROM memory_sources WHERE scope=?', (scope,)
            )
        }
        stats = {
            row['source_path']: row['stat']
            for row in db.execute(
                'SELECT source_path, stat FROM memory_source_stats WHERE scope=?', (scope,)
            )
        }
        return hashes, stats

    def _clear_scope(self, db: sqlite3.Connection, scope: str) -> None:
        ids = [
            row[0]
            for row in db.execute('SELECT record_id FROM memory_records WHERE scope=?', (scope,))
        ]
        if self._fts:
            # Full-text rows written before v6 do not share their record's rowid, so they are
            # found by id here, once.
            for batch in _in_batches(ids):
                db.execute(
                    'DELETE FROM memory_records_fts WHERE record_id IN '
                    f'({_placeholders(len(batch))})',
                    batch,
                )
        self._delete_records(db, scope, ids)
        for table in ('memory_links', 'memory_sources', 'memory_source_stats'):
            db.execute(f'DELETE FROM {table} WHERE scope=?', (scope,))

    def _forget_source(self, db: sqlite3.Connection, scope: str, relative: str) -> None:
        ids = [
            row[0]
            for row in db.execute(
                'SELECT record_id FROM memory_records WHERE scope=? AND content_ref=?',
                (scope, relative),
            )
        ]
        self._delete_records(db, scope, ids)
        for table in ('memory_sources', 'memory_source_stats'):
            db.execute(f'DELETE FROM {table} WHERE scope=? AND source_path=?', (scope, relative))

    @staticmethod
    def _store_sources(db, scope: str, changed: list, fresh: list, touched: list, on_disk: dict):
        for relative, _text, text_hash in changed:
            count = sum(1 for record in fresh if record['content_ref'] == relative)
            db.execute(
                'INSERT OR REPLACE INTO memory_sources VALUES(?,?,?,?)',
                (scope, relative, text_hash, count),
            )
        stats = touched + [(entry[0], on_disk[entry[0]][1]) for entry in changed]
        for relative, stat in stats:
            db.execute(
                'INSERT OR REPLACE INTO memory_source_stats VALUES(?,?,?)', (scope, relative, stat)
            )

    def _insert_records(self, db: sqlite3.Connection, scope: str, fresh: list) -> None:
        insert = f'INSERT INTO memory_records VALUES({_placeholders(_RECORD_COLUMNS)})'
        for record in fresh:
            row = (
                record['record_id'],
                scope,
                record['title'],
                record['content_ref'],
                record['excerpt'],
                record['normalized'],
                _canonical_json(record['topics']),
                _canonical_json(record['entities']),
                record['valid_from'],
                record['valid_to'],
                record['confidence'],
                record['importance'],
                _canonical_json(record['source_refs']),
                record['source_hash'],
                record['subject'],
                record['always_on'],
                record['line_start'],
                record['line_end'],
            )
            cursor = db.execute(insert, row)
            if not self._fts:
                continue
            # The full-text row reuses the record's rowid, so deletes and joins never scan it.
            searchable = (
                _fold_words(record['title']),
                _fold_words(record['excerpt']),
                ' '.join(record['topics']),
                _fold_words(' '.join(record['entities'])),
            )
            db.execute(
                'INSERT INTO memory_records_fts(rowid,record_id,title,excerpt,topics,entities) '
                'VALUES(?,?,?,?,?,?)',
                (cursor.lastrowid, record['record_id'], *searchable),
            )

    @staticmethod
    def _stamp(db: sqlite3.Connection, scope: str, fingerprint: str) -> tuple[str, int, int]:
        """Record the finished build in index_meta; returns (revision, sources, records)."""
        rows = db.execute(
            'SELECT record_id, source_hash FROM memory_records WHERE scope=? '
            'ORDER BY content_ref, line_start, record_id',
            (scope,),
        ).fetchall()
        revision = 'memory_' + _digest(_canonical_json([(r[0], r[1]) for r in rows]))[:24]
        sources = db.execute(
            'SELECT COUNT(*) FROM memory_sources WHERE scope=?', (scope,)
        ).fetchone()[0]
        db.execute(
            'INSERT INTO index_meta VALUES(?,?,?,?,?,?,?) ON CONFLICT(scope) DO UPDATE SET '
            + ','.join(
                f'{column}=excluded.{column}'
                for column in (
                    'schema_version',
                    'source_fingerprint',
                    'revision',
                    'source_count',
                    'record_count',
                    'rebuilt_at',
                )
            ),
            (scope, INDEX_SCHEMA_VERSION, fingerprint, revision, sources, len(rows), time.time()),
        )
        return revision, sources, len(rows)

    def _delete_records(self, db: sqlite3.Connection, scope: str, record_ids: list) -> None:
        for batch in _in_batches(record_ids):
            marks = _placeholders(len(batch))
            if self._fts:
                db.execute(
                    'DELETE FROM memory_records_fts WHERE rowid IN (SELECT rowid FROM '
                    f'memory_records WHERE scope=? AND record_id IN ({marks}))',
                    (scope, *batch),
                )
            db.execute(
                f'DELETE FROM memory_links WHERE scope=? AND '
                f'(left_id IN ({marks}) OR right_id IN ({marks}))',
                (scope, *batch, *batch),
            )
            db.execute(
                f'DELETE FROM memory_records WHERE scope=? AND record_id IN ({marks})',
                (scope, *batch),
            )

    def _link(self, db: sqlite3.Connection, scope: str, new_records: list) -> None:
        """Connect each NEW record, both ways, to records sharing an entity or a topic with it.

        The graph stays small: a key held by too many records says nothing and is skipped, and a
        record keeps at most 12 neighbours.
        """
        if not new_records:
            return
        holders: dict[tuple[str, str], list[str]] = {}
        for row in db.execute(
            'SELECT record_id, topics_json, entities_json FROM memory_records WHERE scope=?',
            (scope,),
        ).fetchall():
            entities = {_fold_words(e) for e in json.loads(row['entities_json'] or '[]')}
            entities.discard('')
            for entity in entities:
                holders.setdefault(('entity', entity), []).append(row['record_id'])
            for topic in set(json.loads(row['topics_json'] or '[]')):
                holders.setdefault(('topic', topic), []).append(row['record_id'])

        limits = {'entity': (200, 0.75), 'topic': (80, 0.2)}
        for record in new_records:
            own_id = record['record_id']
            keys = [('entity', _fold_words(e)) for e in record['entities'] if _fold_words(e)]
            keys += [('topic', topic) for topic in set(record['topics'])]
            weights: dict[str, tuple[float, str]] = {}
            for relation, key in keys:
                sharing = holders.get((relation, key), [])
                most, step = limits[relation]
                if len(sharing) > most:
                    continue
                for other_id in sharing:
                    if other_id == own_id:
                        continue
                    weight, kind = weights.get(other_id, (0.0, relation))
                    # an entity link wins over a topic link for the label
                    weights[other_id] = (
                        min(1.0, weight + step),
                        'entity' if relation == 'entity' else kind,
                    )
            closest = sorted(weights.items(), key=lambda pair: (-pair[1][0], pair[0]))[:12]
            for other_id, (weight, kind) in closest:
                for left, right in ((own_id, other_id), (other_id, own_id)):
                    db.execute(
                        'INSERT OR IGNORE INTO memory_links VALUES(?,?,?,?,?)',
                        (scope, left, right, kind, weight),
                    )

    # ---- Reading -------------------------------------------------------------------------------
    @staticmethod
    def _as_record(row: sqlite3.Row) -> dict:
        record = dict(row)
        for column, name in (
            ('topics_json', 'topics'),
            ('entities_json', 'entities'),
            ('source_refs_json', 'source_refs'),
        ):
            record[name] = json.loads(record.pop(column) or '[]')
        record['always_on'] = bool(record.get('always_on'))
        return record

    def _source_passage(self, brain: Path, record: dict) -> str:
        """The record's lines read again from its file, or "" if the file changed or is outside
        the brain."""
        try:
            path = (brain / record['content_ref']).resolve()
            path.relative_to(brain.resolve())
            text = path.read_text(encoding='utf-8', errors='replace')
            if _digest(text) != record['source_hash']:
                return ''
            lines = text.splitlines()
            first = max(0, int(record['line_start']) - 1)
            last = min(len(lines), int(record['line_end']))
            return _SPACES.sub(' ', '\n'.join(lines[first:last])).strip()[:_DETAIL_CHARS]
        except (OSError, ValueError, KeyError):
            return ''

    def _keyword_rows(self, db: sqlite3.Connection, scope: str, term: str) -> list:
        """Records holding a word that starts with `term` (up to 20).

        v6 asks the full-text index; LIKE '%term%' scanned the whole table and also matched inside
        unrelated words, so it is only the fallback when full text is missing or refuses the term.
        """
        if self._fts:
            try:
                return db.execute(
                    'SELECT r.* ' + _FULLTEXT_JOIN + 'LIMIT 20', (_prefix_query(term), scope)
                ).fetchall()
            except sqlite3.OperationalError:
                pass
        pattern = f'%{term}%'
        return db.execute(
            'SELECT * FROM memory_records WHERE scope=? AND '
            '(normalized LIKE ? OR lower(entities_json) LIKE ?) LIMIT 20',
            (scope, pattern, pattern),
        ).fetchall()

    def _neighbours(self, db: sqlite3.Connection, scope: str, chosen: dict, ranked: list) -> bool:
        """Add records linked to the best four; True when any link was found."""
        seeds = [record['record_id'] for record in ranked[:4]]
        if not seeds:
            return False
        links = db.execute(
            'SELECT right_id,MAX(weight) weight FROM memory_links WHERE scope=? '
            f'AND left_id IN ({_placeholders(len(seeds))}) '
            'GROUP BY right_id ORDER BY weight DESC LIMIT 12',
            (scope, *seeds),
        ).fetchall()
        for link in links:
            if link['right_id'] in chosen:
                continue
            row = db.execute(
                'SELECT * FROM memory_records WHERE record_id=? AND scope=?',
                (link['right_id'], scope),
            ).fetchone()
            if row:
                record = self._as_record(row)
                record['retrieval_score'] = 0.28 + 0.25 * float(link['weight'])
                chosen[record['record_id']] = record
        return bool(links)

    def retrieve(
        self,
        brain: str | Path,
        query: str,
        active_state: Iterable[str] = (),
        limit: int = 6,
        min_confidence: float = 0.38,
    ) -> MemoryRetrieval:
        """Recall memory for a request in stages: core files, keywords and entities, full text,
        links between records, and finally a re-read of the source lines."""
        brain = Path(brain).resolve()
        built = self.rebuild(brain)
        scope = brain_scope(brain)
        db = self._open()
        asked = str(query or '')
        state_text = [str(entry) for entry in active_state or []]
        own_terms = _query_terms(asked)[:16]
        terms = list(dict.fromkeys(own_terms + _query_terms(' '.join([asked] + state_text))))[:24]
        coverage_terms = own_terms or terms
        stages = ['active_task_state'] if list(active_state or []) else []
        chosen: dict[str, dict] = {}
        widened = False

        with self._guard:
            core = db.execute(
                'SELECT * FROM memory_records WHERE scope=? AND always_on=1 '
                'ORDER BY importance DESC,record_id LIMIT 3',
                (scope,),
            ).fetchall()
            for row in core:
                record = self._as_record(row)
                record['retrieval_score'] = 0.92
                chosen[record['record_id']] = record
            if core:
                stages.append('identity_core')

            term_set = set(terms)
            keyword_hits = set()
            for term in terms[:8]:
                for row in self._keyword_rows(db, scope, term):
                    record = self._as_record(row)
                    if record['record_id'] in keyword_hits:
                        continue
                    keyword_hits.add(record['record_id'])
                    names_entity = any(
                        _fold_words(entity) in term_set for entity in record.get('entities') or []
                    )
                    score = (
                        0.22 + _term_overlap(terms, record) * 0.72 + (0.14 if names_entity else 0)
                    )
                    record['retrieval_score'] = min(0.98, score)
                    chosen[record['record_id']] = record
            if keyword_hits:
                stages.append('exact_keyword_entity')

            if self._fts and terms:
                try:
                    hits = db.execute(
                        'SELECT r.*,bm25(memory_records_fts) AS fts_rank '
                        + _FULLTEXT_JOIN
                        + 'ORDER BY fts_rank LIMIT 20',
                        (' OR '.join(_prefix_query(t) for t in terms), scope),
                    ).fetchall()
                except sqlite3.OperationalError:
                    hits = []
                for position, row in enumerate(hits):
                    record = self._as_record(row)
                    earlier = chosen.get(record['record_id'], {}).get('retrieval_score') or 0
                    text_score = 0.20 + _term_overlap(terms, record) * 0.72 - position * 0.01
                    record['retrieval_score'] = max(float(earlier), max(0.18, text_score))
                    chosen[record['record_id']] = record
                if hits:
                    stages.append('fts_semantic')

            ranked = sorted(chosen.values(), key=_ranking_key)
            if ranked and _coverage(coverage_terms, ranked) < 0.65:
                if self._neighbours(db, scope, chosen, ranked):
                    widened = True
                    stages.append('graph_widening')

        ranked = sorted(chosen.values(), key=_ranking_key)[: max(1, min(int(limit or 6), 12))]
        coverage = _coverage(coverage_terms, ranked)
        conflicts = _conflicting_pairs(ranked)

        # Re-reading the source is the last stage: it checks excerpts that may be stale or that
        # disagree with each other.
        passages_read = False
        for record in ranked:
            if conflicts or float(record.get('retrieval_score') or 0) >= 0.55:
                passage = self._source_passage(brain, record)
                if passage:
                    record['detail'] = passage
                    passages_read = True
        if passages_read:
            stages.append('source_file_read')

        return self._verdict(
            asked, ranked, coverage, conflicts, stages, widened, built, min_confidence
        )

    @staticmethod
    def _verdict(asked, ranked, coverage, conflicts, stages, widened, built, min_confidence):
        recalled = [record for record in ranked if not record.get('always_on')]
        if recalled:
            best = max(float(record.get('retrieval_score') or 0) for record in recalled)
            confidence = min(1.0, best * 0.65 + coverage * 0.35)
        else:
            confidence = 0.9 if ranked else 0.0
        # The person refers to something from before but recall found nothing solid: the caller
        # should fall back to reading memory another way.
        fallback = bool(_ASKS_ABOUT_THE_PAST.search(asked)) and (
            not recalled or confidence < min_confidence
        )
        if not fallback:
            reason = ''
        elif recalled:
            reason = 'low_confidence'
        else:
            reason = 'no_relevant_memory'
        return MemoryRetrieval(
            records=tuple(ranked),
            confidence=round(confidence, 6),
            coverage=round(coverage, 6),
            stages=tuple(dict.fromkeys(stages)),
            widened=widened,
            fallback_required=fallback,
            fallback_reason=reason,
            conflicts=tuple(conflicts),
            index_revision=str(built.get('revision') or ''),
        )

    def integrity_check(self, brain: str | Path) -> dict:
        scope = brain_scope(Path(brain).resolve())
        db = self._open()
        meta = db.execute('SELECT * FROM index_meta WHERE scope=?', (scope,)).fetchone()
        quick = db.execute('PRAGMA quick_check').fetchone()[0]
        stored = db.execute(
            'SELECT COUNT(*) FROM memory_records WHERE scope=?', (scope,)
        ).fetchone()[0]
        expected = meta['record_count'] if meta else -1
        return {
            'ok': quick == 'ok' and bool(meta) and stored == expected,
            'quick_check': quick,
            'record_count': stored,
            'revision': meta['revision'] if meta else '',
            'schema_version': INDEX_SCHEMA_VERSION,
        }
