"""Encrypted, short-lived copies of whole tool results.

A connected source often returns far more than a model should read (ten shop orders came
to 99,000 to 183,000 characters). Cutting the text used to drop the middle without a word.
Now the hub keeps the full answer here and gives the model a small view plus a reference
(`tool_result_shaper`); `naota_query` reads more through that reference, so nothing is lost
and the tool is never called twice.

Guarantees:
  - No usable encryption key, no storage: `put` returns "" and the caller carries on as
    before. Business data is never written to disk in clear text.
  - Every result belongs to one scope (the brain it was read for). Asking from another
    scope gets None, the same answer as an unknown reference.
  - Everything is bounded: each row expires, a single row has a size limit and the whole
    file has a ceiling, oldest rows evicted first. This is a cache, never a source of truth.

Storage is one SQLite file in NAOTA_STATE_DIR. Bodies are zlib-compressed before they are
encrypted (JSON shrinks five to ten times), so a heavy day stays in the tens of megabytes."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import zlib
from contextlib import suppress
from pathlib import Path
from typing import Optional

_MEGABYTE = 1024 * 1024
REF_PREFIX = 'tr_'
DEFAULT_TTL_S = 86_400  # one day
MAX_ITEM_CHARS = 24_000_000  # a single stored result; a paged dataset can be big
DEFAULT_TOTAL_BYTES = 256 * _MEGABYTE
_SWEEP_EVERY_S = 10 * 60
_MAX_REF_LENGTH = 64
# After evicting for size, stop once the store is back under this share of its ceiling.
_EVICT_TARGET = 0.8

# Column definitions, in table order. The INSERT in `put` relies on the same order.
_COLUMNS = (
    ('ref', 'TEXT PRIMARY KEY'),
    ('scope', "TEXT NOT NULL DEFAULT ''"),
    ('tool', "TEXT NOT NULL DEFAULT ''"),
    ('conn_id', "TEXT NOT NULL DEFAULT ''"),
    ('kind', "TEXT NOT NULL DEFAULT 'result'"),
    ('created', 'REAL NOT NULL'),
    ('expires', 'REAL NOT NULL'),
    ('chars', 'INTEGER NOT NULL'),
    ('stored_bytes', 'INTEGER NOT NULL'),
    ('sha256', 'TEXT NOT NULL'),
    ('meta', "TEXT NOT NULL DEFAULT '{}'"),
    ('body', 'TEXT NOT NULL'),
)
_INDEXED = ('expires', 'created')


def _schema_script() -> str:
    columns = ', '.join(f'{name} {kind}' for name, kind in _COLUMNS)
    statements = [f'CREATE TABLE IF NOT EXISTS results ({columns})']
    statements += [
        f'CREATE INDEX IF NOT EXISTS idx_results_{name} ON results({name})' for name in _INDEXED
    ]
    return ';\n'.join(statements) + ';'


_guard = threading.RLock()
_connection: Optional[sqlite3.Connection] = None
_file: Optional[Path] = None
_swept_at = 0.0
# Tests may inject (encrypt, decrypt, available) instead of the real secrets store.
_codec_override = None


def configure(path: str | Path | None = None, crypto: tuple | None = None) -> None:
    """Use another file and/or codec (for tests). Any open connection is closed first."""
    global _connection, _file, _codec_override, _swept_at
    with _guard:
        previous = _connection
        _connection = None
        if previous is not None:
            with suppress(sqlite3.Error):
                previous.close()
        _file = Path(path) if path else None
        _codec_override = crypto
        _swept_at = 0.0


def _bounded_env(name: str, fallback: int, low: int, high: int) -> int:
    """Integer setting from the environment, clamped to [low, high]; junk means `fallback`."""
    raw = os.getenv(name, '') or fallback
    with suppress(TypeError, ValueError):
        return min(high, max(low, int(raw)))
    return fallback


def ttl_seconds() -> int:
    hours = _bounded_env('NAOTA_TOOL_RESULT_TTL_HOURS', DEFAULT_TTL_S // 3600, 1, 24 * 14)
    return hours * 3600


def total_bytes_cap() -> int:
    megabytes = _bounded_env(
        'NAOTA_TOOL_RESULT_STORE_MB', DEFAULT_TOTAL_BYTES // _MEGABYTE, 8, 8192
    )
    return megabytes * _MEGABYTE


def _open_database(target: Path) -> sqlite3.Connection:
    target.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(str(target), check_same_thread=False)
    database.execute('PRAGMA journal_mode=WAL')
    database.execute('PRAGMA busy_timeout=5000')
    database.executescript(_schema_script())
    database.commit()
    # Owner-only permissions where the platform supports them.
    with suppress(OSError):
        os.chmod(target, 0o600)
    return database


def _database() -> sqlite3.Connection:
    global _connection, _file
    if _connection is not None:
        return _connection
    if _file is None:
        import config

        _file = Path(config.STATE_DIR) / 'tool_results.sqlite3'
    _connection = _open_database(_file)
    return _connection


def _codec() -> tuple:
    """(encrypt, decrypt, available) callables."""
    if _codec_override is not None:
        return _codec_override
    import secrets_store as vault

    return vault.encrypt_required, vault.decrypt, vault.encryption_available


def available() -> bool:
    """Whether a result could be stored right now, that is whether a key is usable."""
    try:
        is_ready = _codec()[2]
        return bool(is_ready())
    except Exception:  # noqa: BLE001 - an unusable key just means nothing is stored
        return False


def norm_scope(scope: object) -> str:
    """Canonical spelling of a brain folder.

    The hub, a scout and a recipe replay each learn the folder differently (request header,
    open brain, a reminder's brain), so it may arrive through a symlink, with a trailing
    slash or in another letter case. A result stored under one spelling must be readable
    under any other."""
    text = str(scope or '').strip()
    if not text:
        return ''
    try:
        return os.path.normcase(os.path.realpath(text))
    except (OSError, ValueError):
        return text


def _seal(text: str) -> str:
    compressed = zlib.compress(text.encode('utf-8', errors='replace'), 6)
    encrypt = _codec()[0]
    return encrypt(base64.b64encode(compressed).decode('ascii'))


def _open_sealed(sealed: str) -> str:
    decrypt = _codec()[1]
    encoded = decrypt(sealed)
    if not encoded:
        raise ValueError('tool_result_undecryptable')
    return zlib.decompress(base64.b64decode(encoded)).decode('utf-8', errors='replace')


def _clip(value, limit: int, fallback: str = '') -> str:
    return str(value or fallback)[:limit]


def put(
    text: str,
    *,
    scope: str = '',
    tool: str = '',
    conn_id: str = '',
    kind: str = 'result',
    meta: Optional[dict] = None,
    ttl: Optional[int] = None,
) -> str:
    """Keep one full result and return its reference, or "" when nothing was kept.

    "" is not an error for the caller: a missing key, an oversized body or a full disk all
    mean "go on without a stored copy"."""
    storable = isinstance(text, str) and 0 < len(text) <= MAX_ITEM_CHARS
    if not storable or not available():
        return ''
    try:
        body = _seal(text)
        created = time.time()
        reference = REF_PREFIX + secrets.token_hex(12)
        lifetime = max(60, int(ttl or ttl_seconds()))
        meta_json = json.dumps(meta or {}, ensure_ascii=False, default=str)[:20_000]
        record = {
            'ref': reference,
            'scope': norm_scope(scope),
            'tool': _clip(tool, 200),
            'conn_id': _clip(conn_id, 200),
            'kind': _clip(kind, 40, 'result'),
            'created': created,
            'expires': created + lifetime,
            'chars': len(text),
            'stored_bytes': len(body),
            'sha256': hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest(),
            'meta': meta_json,
            'body': body,
        }
        columns = ', '.join(record)
        marks = ','.join('?' * len(record))
        with _guard:
            database = _database()
            database.execute(
                f'INSERT INTO results({columns}) VALUES ({marks})', tuple(record.values())
            )
            database.commit()
        _sweep_if_due()
        return reference
    except Exception as error:  # noqa: BLE001 - a stored copy is an optimisation, never fatal
        print(f'[tool results] not stored: {type(error).__name__}: {error}', file=sys.stderr)
        return ''


_READ_COLUMNS = ('scope', 'tool', 'conn_id', 'kind', 'created', 'expires', 'chars', 'meta', 'body')


def _decode_meta(raw) -> dict:
    value = None
    with suppress(ValueError):
        value = json.loads(raw or '{}')
    return value if isinstance(value, dict) else {}


def _visible_row(reference: str, scope: str) -> Optional[dict]:
    """The stored row if it exists, belongs to `scope` and has not expired."""
    query = f'SELECT {", ".join(_READ_COLUMNS)} FROM results WHERE ref=?'
    with _guard:
        found = _database().execute(query, (reference,)).fetchone()
    stored = dict(zip(_READ_COLUMNS, found)) if found else {}
    visible = bool(stored) and stored['scope'] == norm_scope(scope)
    return stored if visible and stored['expires'] > time.time() else None


def get(ref: str, scope: str = '') -> Optional[dict]:
    """The stored result as {'ref', 'text', 'tool', 'conn_id', 'kind', 'created',
    'expires', 'chars', 'meta'}, or None.

    Every refusal (unknown, expired, other brain, undecryptable) is the same None, so the
    answer cannot be used to discover which references exist."""
    reference = str(ref or '').strip()
    well_formed = len(reference) <= _MAX_REF_LENGTH and reference.startswith(REF_PREFIX)
    # Any failure while reading or decrypting is reported as "not there".
    with suppress(Exception):
        stored = _visible_row(reference, scope) if well_formed else None
        if stored is not None:
            meta = _decode_meta(stored['meta'])
            result = {'ref': reference, 'text': _open_sealed(stored['body'])}
            for column in ('tool', 'conn_id', 'kind', 'created', 'expires', 'chars'):
                result[column] = stored[column]
            result['meta'] = meta
            return result
    return None


def delete(ref: str) -> None:
    with suppress(sqlite3.Error), _guard:
        database = _database()
        database.execute('DELETE FROM results WHERE ref=?', (str(ref or ''),))
        database.commit()


def _evict_oldest(database, total: int, ceiling: int, counts: dict) -> None:
    """Delete the oldest rows until the store is back under the eviction target, counting
    each one in `counts` as it goes."""
    target = ceiling * _EVICT_TARGET
    remaining = total
    rows = database.execute('SELECT ref, stored_bytes FROM results ORDER BY created').fetchall()
    for reference, size in rows:
        if remaining <= target:
            return
        database.execute('DELETE FROM results WHERE ref=?', (reference,))
        remaining = remaining - size
        counts['evicted'] += 1


def sweep(now: Optional[float] = None) -> dict:
    """Remove expired rows, then the oldest ones while the store is above its ceiling."""
    global _swept_at
    counts = {'expired': 0, 'evicted': 0}
    cutoff = float(now or time.time())
    with suppress(sqlite3.Error), _guard:
        database = _database()
        expired = database.execute('DELETE FROM results WHERE expires<=?', (cutoff,))
        counts['expired'] = expired.rowcount or 0
        ceiling = total_bytes_cap()
        used = database.execute('SELECT COALESCE(SUM(stored_bytes),0) FROM results')
        total = used.fetchone()[0] or 0
        if total > ceiling:
            _evict_oldest(database, total, ceiling, counts)
        database.commit()
        _swept_at = time.time()
    return counts


def _sweep_if_due() -> None:
    if time.time() - _swept_at > _SWEEP_EVERY_S:
        sweep()


def stats() -> dict:
    query = 'SELECT COUNT(*), COALESCE(SUM(chars),0), COALESCE(SUM(stored_bytes),0) FROM results'
    totals = (0, 0, 0)
    with suppress(sqlite3.Error), _guard:
        totals = _database().execute(query).fetchone()
    items, chars, stored = totals
    return {'items': int(items or 0), 'chars': int(chars or 0), 'stored_bytes': int(stored or 0)}
