"""Look inside a stored tool result and do the arithmetic here, not in the model's head.

A result kept by `tool_result_store` can be read three ways. Every answer is size-capped and never
cuts a record in half:

  slice   picked fields from records `offset` up to `offset + limit`
  sql     a read-only SELECT over EVERY record, held in a throwaway in-memory SQLite database
  search  for plain text: the lines holding the words, or a numbered line range

The reason for SQL: one month of shop orders is far too big for any context window (ten orders
already run to about 99,000 characters), and a model summing a cut-off list by eye produces a wrong
report. Letting the database add up means a small model and a large one quote the same total.

What `sql` sees:
  records              a row per record, `_row` = its position counted from 1. Nested objects are
                       spread into `parent_child` columns; a list is kept as JSON text (query it with
                       json_each / json_extract) next to a `<name>_count` column.
  records_<name>       a row per element of a list-of-objects field, `_record` pointing at records._row.
When every record is itself a list (a spreadsheet range) the columns are c1, c2, ... or the names
from the header row.

Each call builds its own in-memory database and guards it with an authorizer: reading only, no
ATTACH, no PRAGMA, no extensions, and a wall-clock limit.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

import tool_result_shaper as shaper

OUTPUT_CHARS_DEFAULT = 7000
OUTPUT_CHARS_MAX = 30_000
MAX_COLUMNS = 300
MAX_CHILD_TABLES = 8
MAX_ROWS_OUT = 500
SQL_TIMEOUT_S = 8.0
MAX_SQL_CHARS = 8000
DATASET_KEY = 'naota_dataset'

_NOT_IDENTIFIER = re.compile(r'[^A-Za-z0-9_]+')
_QUOTED_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_SQL_REMARK = re.compile(r'--[^\n]*|/\*.*?\*/', re.S)
_NAKED_ISO_DATE = re.compile(r'(?<![\w.])20\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?![\w.])')
_STARTS_AS_SELECT = re.compile(r'(?is)^\s*(select|with)\b')
_HAS_FILTER = re.compile(r'(?i)\bwhere\b|\bhaving\b|\bjoin\b')


class QueryError(Exception):
    """The call itself was wrong in a way the model can correct; its text goes back verbatim."""


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str)


def clamp_chars(value, default: int = OUTPUT_CHARS_DEFAULT) -> int:
    try:
        wanted = int(value or default)
    except (TypeError, ValueError):
        return default
    return min(OUTPUT_CHARS_MAX, max(1000, wanted))


def _whole_number_window(offset, limit, default_limit: int, ceiling: int) -> tuple:
    """Parse paging arguments; a value that is not a number is the caller's mistake."""
    try:
        start = int(offset or 0)
        count = int(limit or default_limit)
    except (TypeError, ValueError):
        raise QueryError('offset and limit must be whole numbers.')
    return max(0, start), min(ceiling, max(1, count))


# ================================================================ reading a stored body


def _records_view(records, pointer, data, meta) -> dict:
    return {'kind': 'records', 'records': records, 'pointer': pointer, 'data': data, 'meta': meta}


def _is_root(pointer) -> bool:
    return pointer in (None, '', '/')


def load(text: str, pointer: Optional[str] = None) -> dict:
    """Classify a stored body as 'records', 'document' or 'text' and return the pieces to read."""
    parsed = shaper.parse_document(text)
    if parsed is None:
        return {'kind': 'text', 'text': text}
    data = parsed.data
    meta = {}
    is_dataset = (
        isinstance(data, dict)
        and isinstance(data.get(DATASET_KEY), dict)
        and isinstance(data.get('records'), list)
    )
    if is_dataset:
        meta = data[DATASET_KEY]
        if _is_root(pointer) or pointer == '/records':
            return _records_view(data['records'], '/records', data, meta)
    if _is_root(pointer):
        located = shaper.find_records(data)
        if located is None:
            return {'kind': 'document', 'data': data, 'meta': meta}
        where, rows = located
        return _records_view(rows, where or '/', data, meta)
    try:
        target = shaper.resolve_pointer(data, str(pointer))
    except (KeyError, IndexError, ValueError, TypeError):
        raise QueryError(
            f"path '{pointer}' does not exist in this result. Call without `path` to see where "
            'the records are.'
        )
    # The path can end at one long string (say a NotebookLM answer wrapped in a status object) or
    # at an object. Those are served like stored text or a stored document, not rejected.
    if isinstance(target, str):
        return {'kind': 'text', 'text': target}
    if isinstance(target, dict):
        return {'kind': 'document', 'data': target, 'meta': meta}
    if isinstance(target, list):
        return _records_view(target, str(pointer), data, meta)
    raise QueryError(
        f"path '{pointer}' holds a single {type(target).__name__} value: {str(target)[:200]}"
    )


# ================================================================ slice


_MISSING = object()


def _dig(record: dict, dotted: str):
    """Follow `a.b.c` through nested objects; _MISSING when any step is absent."""
    current = record
    for step in dotted.split('.'):
        if not isinstance(current, dict) or step not in current:
            return _MISSING
        current = current[step]
    return current


def _select_fields(record: Any, wanted: Optional[list]) -> Any:
    if not wanted or not isinstance(record, dict):
        return record
    picked = {}
    for field in wanted:
        value = record[field] if field in record else _dig(record, str(field))
        if value is not _MISSING:
            picked[field] = value
    return picked


def _shrink_oversized(item: Any, room: int) -> Any:
    """A single record bigger than the page: its outline, tightened once more if still too big."""
    sketch = shaper.outline(item)
    if len(_to_json(sketch)) + 1 > room:
        sketch = shaper.outline(sketch, 0, 0, 80)
    return sketch


def slice_records(
    loaded: dict,
    ref: str,
    fields=None,
    offset=0,
    limit=50,
    max_chars=OUTPUT_CHARS_DEFAULT,
    keep_empty: bool = False,
) -> str:
    """Return whole records only; the page stops before the first one that would not fit and
    tells the caller where to continue."""
    records = loaded['records']
    start, count = _whole_number_window(offset, limit, 50, 1000)
    if fields is not None:
        if not isinstance(fields, list) or any(not isinstance(name, str) for name in fields):
            raise QueryError('fields must be a list of field names.')
    known, unlisted = shaper.field_names(records)
    header = {
        'ref': ref,
        'records_at': loaded['pointer'],
        'total_records': len(records),
        'offset': start,
    }
    strangers = [name for name in fields or [] if known and name not in known and '.' not in name]
    if strangers:
        header['unknown_fields'] = strangers
        header['fields'] = known
    page = []
    budget = max_chars - 400
    for record in records[start : start + count]:
        item = _select_fields(record, fields)
        if not keep_empty:
            item = shaper.lean_copy(item, True)
        cost = len(_to_json(item)) + 1
        if cost <= budget:
            page.append(item)
            budget -= cost
            continue
        if not page:
            # Even the first record overflows the page: better an outline than an empty answer.
            page.append(_shrink_oversized(item, budget))
            header['shown_as'] = 'outline'
            header['hint'] = (
                'This record is too large to show whole. Pass `fields` to read the parts you need.'
            )
        break
    resume_at = start + len(page)
    header['returned'] = len(page)
    header['next_offset'] = resume_at if resume_at < len(records) else None
    if known and not fields:
        header['fields'] = known
        if unlisted:
            header['fields_not_listed'] = unlisted
    return _to_json({'naota_query': header, 'records': page})


# ================================================================ text


def _search_lines(lines: list, ref: str, search, budget: int) -> str:
    needle = str(search).lower()
    terms = [word for word in re.findall(r'\w+', needle) if len(word) > 1] or [needle]
    lowered = [line.lower() for line in lines]
    matches = [n for n, low in enumerate(lowered) if all(t in low for t in terms)]
    how = 'all words'
    if not matches:
        matches = [n for n, low in enumerate(lowered) if any(t in low for t in terms)]
        how = 'any word'

    def numbered(n):
        return n, f'{n + 1}: {lines[n]}'

    collected = []
    printed = 0
    end_of_last = -1
    for hit in matches:
        # The hit with one line of context on each side, minus lines already printed.
        window = [
            numbered(n) for n in (hit - 1, hit, hit + 1) if 0 <= n < len(lines) and n > end_of_last
        ]
        if sum(len(text) + 1 for _n, text in window) > budget:
            window = [numbered(hit)] if hit > end_of_last else []
        cost = sum(len(text) + 1 for _n, text in window)
        if window and cost <= budget:
            collected.extend(text for _n, text in window)
            end_of_last = window[-1][0]
            budget -= cost
            printed += 1
        elif hit > end_of_last:
            break
    banner = (
        f'[naota_query ref={ref} search={search!r} matched_lines={len(matches)} ({how}) '
        f'shown={printed} total_lines={len(lines)}]'
    )
    return banner + '\n' + '\n'.join(collected)


def text_view(
    text: str, ref: str, search: str = '', offset=0, limit=80, max_chars=OUTPUT_CHARS_DEFAULT
) -> str:
    """A text result by search or by line range. Lines longer than `shaper.SOFT_LINE_CHARS`
    (minified HTML, a document on one line) are split into several numbered lines so every
    character can still be reached."""
    lines = shaper.soft_lines(text)
    budget = max_chars - 300
    if search:
        return _search_lines(lines, ref, search, budget)
    start, count = _whole_number_window(offset, limit, 80, 5000)
    stop = min(len(lines), start + count)
    taken = []
    cursor = start
    while cursor < stop and len(lines[cursor]) + 1 <= budget:
        taken.append(lines[cursor])
        budget -= len(lines[cursor]) + 1
        cursor += 1
    following = cursor if cursor < len(lines) else None
    banner = f'[naota_query ref={ref} lines {start + 1}-{cursor} of {len(lines)} next_offset={following}]'
    return banner + '\n' + '\n'.join(taken)


# ================================================================ building the database


def _col(name: str, taken: set) -> str:
    """A safe SQL column name for `name`, unique (case-insensitively) within `taken`."""
    stem = _NOT_IDENTIFIER.sub('_', str(name)).strip('_') or 'col'
    if stem[0].isdigit():
        stem = f'c_{stem}'
    stem = stem[:60]
    candidate = stem
    suffix = 2
    while candidate.lower() in taken:
        candidate = f'{stem}_{suffix}'
        suffix += 1
    taken.add(candidate.lower())
    return candidate


# Marker parts of a flattened key; they cannot clash with a real field name.
_ROW_LINK = '\x00lead'  # this row's own number, or for a child row its parent's number
_LIST_SIZE = '\x00count'  # the synthetic `<list>_count` column


def _flatten(record: dict, prefix: tuple, depth: int, flat: dict, child_lists: dict) -> None:
    """Spread one record into `flat` keyed by tuples of path parts. Tuples keep `customer.name`
    apart from a genuine `customer_name` field, and a list `comments` apart from a genuine
    `comments_count`, until the column names are chosen."""
    for field, value in record.items():
        path = (*prefix, str(field))
        if isinstance(value, dict):
            if depth < 3:
                _flatten(value, path, depth + 1, flat, child_lists)
            else:
                flat[path] = _to_json(value)
        elif isinstance(value, list):
            flat[path] = _to_json(value) if value else None
            flat[(*path, _LIST_SIZE)] = len(value)
            if depth == 0 and value and all(isinstance(entry, dict) for entry in value):
                child_lists.setdefault(str(field), []).append(value)
        elif isinstance(value, bool):
            flat[path] = int(value)
        else:
            flat[path] = value


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _first_row_is_header(rows: list, first: list, width: int) -> bool:
    """Treat the first row as a header only with evidence: every cell is short distinct text and
    some column beneath it is mostly numeric. Swallowing a real data row would quietly break every
    count and sum, so an all-text range keeps all its rows."""
    if len(rows) < 2 or len(first) < 2 or len(first) < width * 0.6:
        return False
    for cell in first:
        if not (isinstance(cell, str) and cell.strip() and len(cell) <= 60):
            return False
    if len({str(cell).strip().lower() for cell in first}) != len(first):
        return False
    sample = [row for row in rows[1:200] if isinstance(row, list)]
    for column in range(len(first)):
        filled = [
            row[column] for row in sample if column < len(row) and row[column] not in ('', None)
        ]
        numeric = sum(1 for cell in filled if _is_number(cell))
        if filled and numeric >= len(filled) * 0.6:
            return True
    return False


def _row_records(records: list) -> tuple:
    """Turn list-shaped rows (a spreadsheet range) into dicts.

    Returns (dict rows, the header row that named the columns, or None)."""
    width = max((len(row) for row in records if isinstance(row, list)), default=0)
    first = []
    if records and isinstance(records[0], list):
        first = records[0]
    has_header = _first_row_is_header(records, first, width)
    labels = [str(cell).strip() for cell in first] if has_header else []
    labels.extend(f'c{n + 1}' for n in range(len(labels), width))
    converted = []
    for row in records[1:] if has_header else records:
        if isinstance(row, dict):
            converted.append(row)
        elif isinstance(row, list):
            converted.append(
                {labels[n]: (None if cell == '' else cell) for n, cell in enumerate(row[:width])}
            )
    return converted, (list(first) if has_header else None)


def _display(key) -> str:
    return '_'.join('count' if part == _LIST_SIZE else part for part in key)


def _sql_value(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        # SQLite stores 64-bit integers; anything wider goes in as text.
        return value if -(2**63) <= value < 2**63 else str(value)
    if value is None or isinstance(value, (float, str)):
        return value
    return _to_json(value)


def _create(db, table: str, rows: list, lead: str) -> list:
    """CREATE and fill `table` from flattened rows; returns [(column name, flat key)]."""
    ordered = list(dict.fromkeys(key for row in rows for key in row if key != _ROW_LINK))
    overflow = ordered[MAX_COLUMNS:]
    kept = ordered[:MAX_COLUMNS]
    used = {lead.lower(), '_extra'}
    # Real fields pick names first (shortest paths first); a generated `_count` or a flattened
    # path that collides with one is the one that gets a numeric suffix.
    chosen = {}
    for key in sorted(kept, key=lambda k: (_LIST_SIZE in k, len(k))):
        chosen[key] = _col(_display(key), used)
    columns = [(chosen[key], key) for key in kept]
    definitions = [f'"{lead}" INTEGER', *(f'"{name}"' for name, _key in columns)]
    if overflow:
        definitions.append('"_extra"')
    db.execute(f'CREATE TABLE "{table}" ({", ".join(definitions)})')

    def values_of(row):
        values = [row.get(_ROW_LINK)]
        values.extend(_sql_value(row.get(key)) for _name, key in columns)
        if overflow:
            leftover = {_display(key): row[key] for key in overflow if row.get(key) is not None}
            values.append(_to_json(leftover) if leftover else None)
        return values

    placeholders = ','.join('?' for _ in definitions)
    db.executemany(
        f'INSERT INTO "{table}" VALUES ({placeholders})', (values_of(row) for row in rows)
    )
    return columns


def _mostly_lists(records: list) -> bool:
    head = records[:50]
    return bool(records) and sum(1 for row in head if isinstance(row, list)) > len(head) / 2


def build_database(records: list) -> tuple:
    """Load records into a new in-memory database: (connection, {table: [columns]}, notes)."""
    db = sqlite3.connect(':memory:', check_same_thread=False)
    notes = {}
    if _mostly_lists(records):
        records, header = _row_records(records)
        if header is None:
            notes['columns'] = 'c1..cN by position; no row was taken as a header'
        else:
            notes['header_row_used'] = [str(cell)[:40] for cell in header[:60]]
    top_rows = []
    nested = {}
    for number, record in enumerate(records, 1):
        flat = {_ROW_LINK: number}
        lists_here = {}
        if isinstance(record, dict):
            _flatten(record, (), 0, flat, lists_here)
        else:
            flat[('value',)] = record
        for field, found in lists_here.items():
            nested.setdefault(field, []).extend((number, entry) for entry in found[0])
        top_rows.append(flat)
    schema = {
        'records': ['_row', *(name for name, _key in _create(db, 'records', top_rows, '_row'))]
    }
    reserved = {'records'}
    biggest_first = sorted(nested.items(), key=lambda pair: -len(pair[1]))
    for field, owned in biggest_first[:MAX_CHILD_TABLES]:
        child_rows = []
        for parent_number, entry in owned:
            flat = {_ROW_LINK: parent_number}
            _flatten(entry, (), 1, flat, {})
            child_rows.append(flat)
        table = 'records_' + _col(field, reserved)
        made = _create(db, table, child_rows, '_record')
        schema[table] = ['_record', *(name for name, _key in made)]
    db.commit()
    return db, schema, notes


# ================================================================ locking the database down

# Functions that touch the world outside the database, or that make one enormous value in a
# single VM step (the time limit only catches work spread over many steps).
_DENIED_FUNCTIONS = frozenset(
    {'load_extension', 'readfile', 'writefile', 'edit', 'fts3_tokenizer', 'zeroblob', 'randomblob'}
)
_PERMITTED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, 'SQLITE_RECURSIVE', 33),
    }
)
_VALUE_BYTES_MAX = 1_000_000  # the largest string or blob a query may build
# How many VM steps pass between deadline checks. A single step may be one expensive function on a
# big value, so keep it small: with 20,000 a crafted query ran 133 s past an 8 s limit
# (review, 2026-11-10).
_PROGRESS_STEPS = 200


def _limit(db) -> None:
    """Cap what a query can construct. An old Python or SQLite lacks this; the deadline remains."""
    caps = (
        ('SQLITE_LIMIT_LENGTH', _VALUE_BYTES_MAX),
        ('SQLITE_LIMIT_SQL_LENGTH', MAX_SQL_CHARS * 4),
        ('SQLITE_LIMIT_EXPR_DEPTH', 200),
        ('SQLITE_LIMIT_COMPOUND_SELECT', 50),
        ('SQLITE_LIMIT_ATTACHED', 0),
    )
    try:
        for constant, ceiling in caps:
            db.setlimit(getattr(sqlite3, constant), ceiling)
    except (AttributeError, sqlite3.Error):
        pass


def _authorizer(action, arg1, arg2, dbname, source):
    if action == sqlite3.SQLITE_FUNCTION and str(arg2 or '').lower() in _DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    if action in _PERMITTED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def describe(schema: dict, db, max_chars: int = 2500) -> dict:
    """Row count and column names per table, listing columns until the character budget runs out."""
    summary = {}
    budget = max_chars
    for table, columns in schema.items():
        (row_count,) = db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
        listed = []
        info = {'rows': row_count, 'columns': listed}
        for column in columns:
            if budget <= 0:
                info['columns_not_listed'] = len(columns) - len(listed)
                break
            listed.append(column)
            budget -= len(column) + 3
        summary[table] = info
    return summary


# ================================================================ reusing a database between calls

# A second question about the same stored result reuses the database rather than loading, say,
# 40,000 records again (about 1.1 s to build against 15 ms to query). Kept tiny and short-lived on
# purpose: it speeds up the next question, it is not another store.
DB_CACHE_ITEMS = 2
DB_CACHE_TTL_S = 180
DB_CACHE_MIN_RECORDS = 1000  # smaller sets build faster than they are worth keeping
DB_CACHE_MAX_RECORDS = 80_000  # summed over every cached database
_db_cache: 'OrderedDict[str, dict]' = OrderedDict()
_db_cache_lock = threading.Lock()


def _discard_if_idle(key: str) -> bool:
    """Close and drop a cached database unless a query holds it. Caller holds the cache lock."""
    entry = _db_cache[key]
    if not entry['lock'].acquire(False):
        return False
    del _db_cache[key]
    entry['db'].close()
    entry['lock'].release()
    return True


def _cache_too_big() -> bool:
    total = sum(entry['n'] for entry in _db_cache.values())
    return len(_db_cache) > DB_CACHE_ITEMS or total > DB_CACHE_MAX_RECORDS


def _cached_database(cache_key: str, record_count: int, now: float):
    with _db_cache_lock:
        stale = [key for key, entry in _db_cache.items() if now - entry['ts'] > DB_CACHE_TTL_S]
        for key in stale:
            _discard_if_idle(key)
        entry = _db_cache.get(cache_key)
        if entry is None or entry['n'] != record_count:
            return None
        entry['ts'] = now
        _db_cache.move_to_end(cache_key)
        return entry


def _remember_database(cache_key: str, entry: dict) -> None:
    with _db_cache_lock:
        _db_cache[cache_key] = entry
        entry['cached'] = True
        # Oldest first, while a limit is exceeded; never the new one, never one mid-query.
        for key in list(_db_cache):
            if key != cache_key and _cache_too_big():
                _discard_if_idle(key)


def _open_database(records: list, cache_key: str = '') -> dict:
    """A read-only locked-down database for these records, from the cache when possible.

    The entry carries 'db', 'schema', 'notes', 'lock' and 'cached'."""
    opened_at = time.time()
    if cache_key:
        reused = _cached_database(cache_key, len(records), opened_at)
        if reused is not None:
            return reused
    db, schema, notes = build_database(records)
    _limit(db)
    db.set_authorizer(_authorizer)
    entry = {
        'db': db,
        'schema': schema,
        'notes': notes,
        'lock': threading.Lock(),
        'ts': opened_at,
        'n': len(records),
        'cached': False,
    }
    if cache_key and DB_CACHE_MIN_RECORDS <= len(records) <= DB_CACHE_MAX_RECORDS:
        _remember_database(cache_key, entry)
    return entry


def clear_database_cache() -> None:
    with _db_cache_lock:
        for entry in _db_cache.values():
            try:
                entry['db'].close()
            except sqlite3.Error:
                pass
        _db_cache.clear()


# ================================================================ sql


def _checked_sql(sql) -> str:
    statement = str(sql or '').strip().rstrip(';').strip()
    if not statement:
        raise QueryError('sql is empty.')
    if len(statement) > MAX_SQL_CHARS:
        raise QueryError('sql is too long.')
    if ';' in statement:
        raise QueryError("one statement only (no ';').")
    if not _STARTS_AS_SELECT.match(statement):
        raise QueryError('only SELECT (or WITH ... SELECT) is allowed.')
    code_only = _SQL_REMARK.sub(' ', _QUOTED_LITERAL.sub("''", statement))
    naked = _NAKED_ISO_DATE.search(code_only)
    if naked:
        # A real model wrote `WHERE day = 2026-10-15`. SQL computes 2026 - 10 - 15 = 2001, nothing
        # matches, and the model told the owner there were no orders on a day that had ten.
        day = naked.group(0)
        raise QueryError(
            f'the date {day} is not in quotes, so SQL reads it as a subtraction. '
            f"Write it as a text value: '{day}'."
        )
    return statement


def _explain_failure(error: sqlite3.Error, schema: dict, db) -> QueryError:
    reason = str(error)
    low = reason.lower()
    if 'interrupted' in low:
        return QueryError(
            f'the query ran longer than {int(SQL_TIMEOUT_S)} seconds; make it simpler.'
        )
    if 'too big' in low or 'too large' in low:
        return QueryError(
            'the query builds a value that is too large; select fewer or shorter columns.'
        )
    tables = _to_json({'tables': describe(schema, db)})
    if 'not authorized' in low or 'prohibited' in low:
        return QueryError('only reading is allowed here (SELECT over the tables below). ' + tables)
    return QueryError(f'SQL error: {reason}. ' + tables)


def _collect_rows(cursor, labels: list, max_chars: int) -> tuple:
    budget = max_chars - 500 - sum(len(label) + 3 for label in labels)
    gathered = []
    cut_short = False
    for row in cursor:
        values = list(row)
        cost = len(_to_json(values)) + 1
        if cost > budget or len(gathered) >= MAX_ROWS_OUT:
            cut_short = True
            break
        gathered.append(values)
        budget -= cost
    return gathered, cut_short


def run_sql(
    loaded: dict, ref: str, sql: str, max_chars: int = OUTPUT_CHARS_DEFAULT, cache_key: str = ''
) -> str:
    statement = _checked_sql(sql)
    entry = _open_database(loaded['records'], cache_key)
    db = entry['db']
    with entry['lock']:  # a database answers one query at a time
        try:
            give_up_at = time.time() + SQL_TIMEOUT_S
            db.set_progress_handler(lambda: 1 if time.time() > give_up_at else 0, _PROGRESS_STEPS)
            try:
                cursor = db.execute(statement)
                labels = [column[0] for column in cursor.description or []]
                rows, cut_short = _collect_rows(cursor, labels, max_chars)
                cursor.close()
            except sqlite3.Error as error:
                # The deadline may be spent; the table listing in the message must still run.
                db.set_progress_handler(None, 0)
                raise _explain_failure(error, entry['schema'], db)
            header = {'ref': ref, 'total_records': len(loaded['records']), 'row_count': len(rows)}
            header.update(entry['notes'])
            if not rows and _HAS_FILTER.search(statement):
                header['warning'] = (
                    'No row matched the filter. That is not yet proof that nothing exists: check the '
                    "filter's values and their format against the data first, e.g. SELECT DISTINCT "
                    '<column> FROM records LIMIT 20, before reporting zero.'
                )
            if cut_short:
                header['truncated'] = True
                header['hint'] = (
                    'More rows exist than fit. Aggregate (GROUP BY), select fewer columns, '
                    'or add LIMIT/OFFSET.'
                )
            return _to_json({'naota_query': header, 'columns': labels, 'rows': rows})
        finally:
            db.set_progress_handler(None, 0)
            if not entry['cached']:
                db.close()


def schema_view(
    loaded: dict, ref: str, max_chars: int = OUTPUT_CHARS_DEFAULT, cache_key: str = ''
) -> str:
    entry = _open_database(loaded['records'], cache_key)
    with entry['lock']:
        try:
            header = {
                'ref': ref,
                'total_records': len(loaded['records']),
                'records_at': loaded['pointer'],
            }
            header.update(entry['notes'])
            tables = describe(entry['schema'], entry['db'], max_chars - 400)
            return _to_json({'naota_query': header, 'tables': tables})
        finally:
            if not entry['cached']:
                entry['db'].close()


# ================================================================ datasets (many pages kept as one)


def records_of_page(text: str, pointer: Optional[str] = None) -> tuple:
    """One raw page as (records, envelope, pointer); records is [] when the page has no list."""
    parsed = shaper.parse_document(text)
    if parsed is None:
        return [], None, pointer
    envelope = parsed.data
    if _is_root(pointer):
        located = shaper.find_records(envelope)
        if located is None:
            return [], envelope, pointer
        return located[1], envelope, located[0] or '/'
    try:
        target = shaper.resolve_pointer(envelope, pointer)
    except (KeyError, IndexError, ValueError, TypeError):
        return [], envelope, pointer
    return (target if isinstance(target, list) else []), envelope, pointer


# Spellings an API may use for each paging marker, compared lower-case with '-' read as '_'.
_PAGING_SPELLINGS = {
    'total_pages': ('total_pages', 'totalpages', 'pages'),
    'page': ('page_number', 'page', 'current_page', 'pagenumber'),
    'total': ('total_entries', 'total', 'total_count', 'totalcount'),
    'next_cursor': ('next_cursor', 'nextcursor', 'next_page_token', 'nextpagetoken'),
    'has_more': ('has_more', 'hasmore', 'has_next'),
}
_PAGING_MARKER = {
    spelling: marker for marker, spellings in _PAGING_SPELLINGS.items() for spelling in spellings
}


def page_info(envelope: Any) -> dict:
    """Paging hints in a page envelope: any of total_pages, page, total, next_cursor, has_more."""
    markers = {}
    if not isinstance(envelope, dict):
        return markers
    pending = [(envelope, 0)]
    while pending:
        node, level = pending.pop()
        for field, value in node.items():
            marker = _PAGING_MARKER.get(str(field).lower().replace('-', '_'))
            if marker and marker not in markers and isinstance(value, (int, str)):
                markers[marker] = value
            if isinstance(value, dict) and level < 2:
                pending.append((value, level + 1))
    return markers


def make_dataset(records: list, meta: dict) -> str:
    return _to_json({DATASET_KEY: meta, 'records': records})
