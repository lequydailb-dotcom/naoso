"""Owner-only, append-only history of improvable assets (M0), kept in the resonance database.

Nothing here runs an engine, edits a canonical file or activates a revision. Reading never
creates the improvement tables and never writes a default policy.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import improvement_blobs
from improvement_blobs import MAX_ASSET_BYTES, RevisionBlobs

# Re-exported: callers catch it as improvement_store.AssetUnavailable.
AssetUnavailable = improvement_blobs.AssetUnavailable

SCHEMA_VERSION = 17
# Every schema number this build knows how to read or upgrade from.
_KNOWN_VERSIONS = frozenset(range(1, SCHEMA_VERSION + 1))

_SOURCE = re.compile(r'(?:skills/[a-z0-9][a-z0-9_-]*/SKILL\.md|agents/[a-z0-9][a-z0-9_-]*\.md)')

# The original M0 definitions. Their text is stored by SQLite and compared byte for byte by
# improvement_compose_schema.historical_statements, so not one character may change.
_SCHEMA = (
    'CREATE TABLE improvement_schema(id INTEGER PRIMARY KEY CHECK(id=1), '
    'version INTEGER NOT NULL)',
    'CREATE TABLE improvement_policies(brain_id TEXT PRIMARY KEY, mode TEXT NOT NULL '
    "CHECK(mode IN ('off','suggest')), version INTEGER NOT NULL)",
    'CREATE TABLE improvement_targets(id TEXT PRIMARY KEY, brain_id TEXT NOT NULL, '
    'kind TEXT NOT NULL, canonical_ref TEXT NOT NULL, identity TEXT NOT NULL, '
    'source_hash TEXT NOT NULL, protected_hash TEXT NOT NULL, ownership TEXT NOT NULL, '
    "status TEXT NOT NULL CHECK(status IN ('live','retired')), generation INTEGER NOT NULL, "
    'created_at REAL NOT NULL, updated_at REAL NOT NULL, current_revision_id TEXT, '
    'UNIQUE(id,brain_id), FOREIGN KEY(current_revision_id,brain_id) '
    'REFERENCES improvement_revisions(id,brain_id))',
    'CREATE UNIQUE INDEX improvement_target_live ON '
    "improvement_targets(brain_id,kind,canonical_ref) WHERE status='live'",
    'CREATE TABLE improvement_revisions(id TEXT PRIMARY KEY, target_id TEXT NOT NULL, '
    'brain_id TEXT NOT NULL, parent_id TEXT, manifest_hash TEXT NOT NULL, '
    'manifest_json TEXT NOT NULL, content_hash TEXT NOT NULL, created_at REAL NOT NULL, '
    'UNIQUE(target_id,manifest_hash), UNIQUE(id,brain_id), FOREIGN KEY(target_id,brain_id) '
    'REFERENCES improvement_targets(id,brain_id), FOREIGN KEY(parent_id) '
    'REFERENCES improvement_revisions(id))',
    'CREATE TABLE improvement_bundles(id TEXT PRIMARY KEY, brain_id TEXT NOT NULL, '
    'manifest_hash TEXT NOT NULL, manifest_json TEXT NOT NULL, created_at REAL NOT NULL, '
    'UNIQUE(brain_id,manifest_hash), UNIQUE(id,brain_id))',
    'CREATE TABLE improvement_bundle_assets(bundle_id TEXT NOT NULL, '
    'revision_id TEXT NOT NULL, brain_id TEXT NOT NULL, PRIMARY KEY(bundle_id,revision_id), '
    'FOREIGN KEY(bundle_id,brain_id) REFERENCES improvement_bundles(id,brain_id), '
    'FOREIGN KEY(revision_id,brain_id) REFERENCES improvement_revisions(id,brain_id))',
    'CREATE TABLE improvement_events(id INTEGER PRIMARY KEY AUTOINCREMENT, '
    'brain_id TEXT NOT NULL, event_key TEXT NOT NULL, operation TEXT NOT NULL, '
    'request_hash TEXT NOT NULL, result_json TEXT NOT NULL, actor TEXT NOT NULL, '
    'created_at REAL NOT NULL, UNIQUE(brain_id,event_key))',
    'CREATE TRIGGER improvement_revision_parent BEFORE INSERT ON improvement_revisions '
    'WHEN NEW.parent_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM improvement_revisions '
    'WHERE id=NEW.parent_id AND target_id=NEW.target_id AND brain_id=NEW.brain_id) '
    "BEGIN SELECT RAISE(ABORT,'revision_parent_mismatch'); END",
)
_M0_HISTORY_TABLES = (
    'improvement_revisions',
    'improvement_bundles',
    'improvement_bundle_assets',
    'improvement_events',
)

_SET_VERSION_SQL = 'UPDATE improvement_schema SET version=? WHERE id=1'
_FIND_SCHEMA_TABLE_SQL = "SELECT name FROM sqlite_master WHERE name='improvement_schema'"
_READ_VERSION_SQL = 'SELECT version FROM improvement_schema WHERE id=1'
_DEFAULT_POLICY = {'mode': 'suggest', 'version': 0}


class ConflictError(ValueError):
    """The expected generation/version, or a replayed idempotent payload, no longer matches."""


class SchemaError(RuntimeError):
    """The improvement schema on disk is not one this build can interpret safely."""


@dataclass(frozen=True)
class SourceSnapshot:
    kind: str
    canonical_ref: str
    source_hash: str
    protected_hash: str
    enabled: bool
    ownership: str
    identity: str
    agent_key: str = ''


def _json(value) -> str:
    """Canonical JSON: sorted keys, no spaces, no NaN, real Unicode."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode('utf-8')).hexdigest()


def _brain(principal) -> str:
    is_owner = principal.kind == 'owner' and principal.brain_id and principal.id
    if not is_owner:
        raise PermissionError('owner_required')
    return str(principal.brain_id)


def _schema_version(store) -> int:
    with closing(store._conn()) as db:
        if db.execute(_FIND_SCHEMA_TABLE_SQL).fetchone() is None:
            return 0
        row = db.execute(_READ_VERSION_SQL).fetchone()
        if not row or row['version'] not in _KNOWN_VERSIONS:
            raise SchemaError('unsupported_improvement_schema')
        return row['version']


def has_schema(store) -> bool:
    return bool(_schema_version(store))


class _ReadDatabase:
    """Read-only handle on the shared file that skips GoalStore's own initialization."""

    def __init__(self, path: Path):
        self.path = path.absolute()
        self.uri = f'{path.resolve().as_uri()}?mode=ro'

    def _conn(self):
        handle = sqlite3.connect(self.uri, uri=True, timeout=10)
        handle.row_factory = sqlite3.Row
        return handle


def read_existing(path: Path, blobs: RevisionBlobs, *, qualification_anchor=None):
    """A metadata reader, or None unless a compatible schema is already installed."""
    if not path.is_file():
        return None
    database = _ReadDatabase(path)
    if not has_schema(database):
        return None
    return ImprovementStore(database, blobs, qualification_anchor=qualification_anchor)


# ---------------------------------------------------------------------------
# Schema installation and upgrades
# ---------------------------------------------------------------------------
# From version 9 on every upgrade adds one feature module. Each entry: the version it produces,
# its schema module, and the (marker table, backup suffix) for a backup taken right before it
# when an existing database starts its climb at that step.
_LADDER = (
    (10, 'recipe_view', 'improvement_recipe_view_scope', '.pre-improvement-m2-recipe-views.bak'),
    (11, 'activation', 'improvement_activations', '.pre-improvement-m2-activations.bak'),
    (12, 'canary', 'improvement_canaries', '.pre-improvement-m3-canaries.bak'),
    (13, 'routing', 'improvement_routing_candidates', '.pre-improvement-m4-routing.bak'),
    (14, 'agent', 'improvement_agent_procedures', '.pre-improvement-m5-agents.bak'),
    (15, 'bundle', 'improvement_bundle_activations', '.pre-improvement-m6-bundles.bak'),
    (16, 'team', 'improvement_team_pins', '.pre-improvement-m7-team.bak'),
    (17, 'library', 'improvement_refinements', '.pre-improvement-m8-library.bak'),
)
# Schema blocks created one by one for databases older than version 8, keyed by the version
# that introduced them.
_LEGACY_BLOCKS = (
    (2, 'case'),
    (3, 'trial'),
    (4, 'candidate'),
    (5, 'experiment'),
    (6, 'operation'),
    (7, 'view'),
)


def _schema_module(name: str):
    return importlib.import_module(f'improvement_{name}_schema')


def _verify_installed(db, version: int, modules: dict) -> None:
    """Re-check every feature that `version` is supposed to contain, oldest first."""
    modules['compose'].assert_installed(db)
    if version == 9:
        modules['recipe'].assert_installed(db)
        return
    for produced, name, _marker, _suffix in _LADDER:
        if produced <= version:
            modules[name].assert_installed(db)


def _climb(db, start: int, modules: dict) -> None:
    """Apply every ladder step above `start`, recording the version after each."""
    for produced, name, _marker, _suffix in _LADDER:
        if produced > start:
            modules[name].migrate(db)
            db.execute(_SET_VERSION_SQL, (produced,))


def _build_from_scratch_or_legacy(store, db, exists: bool, installed, modules) -> None:
    """Bring a database without the schema, or with a version below 9, up to version 9."""
    compose = modules['compose']
    version = installed['version'] if installed else None
    modules['recipe']._assert_absent(db)
    if version == 8:
        compose.assert_installed(db)
    if version == 7:
        # A same-numbered draft of unknown shape must be refused before even the backup.
        compose.assert_historical(db)
    # The backup runs inside the migration so two first writers cannot race on its .tmp file.
    if version == 8:
        store._backup_before('improvement_recipes', '.pre-improvement-m2-recipes.bak')
    elif exists:
        store._backup_before('improvement_compositions', '.pre-improvement-m2-compose.bak')
        if version < 5:
            store._backup_before('improvement_experiments', '.pre-improvement-m2-experiments.bak')
        if version < 6:
            store._backup_before('improvement_preparations', '.pre-improvement-m2-generated.bak')
        store._backup_before('improvement_effective_views', '.pre-improvement-m2-views.bak')
    else:
        store._backup_before('improvement_schema', '.pre-improvement-m0.bak')
    if not exists:
        for statement in _SCHEMA:
            db.execute(statement)
        _immutable_triggers(db, _M0_HISTORY_TABLES)
    for introduced_in, block_name in _LEGACY_BLOCKS:
        if installed and version >= introduced_in:
            continue
        block = _schema_module(block_name)
        for statement in block.SCHEMA:
            db.execute(statement)
        _immutable_triggers(db, block.IMMUTABLE)
    if not installed or version < 8:
        compose.migrate(db)
    modules['recipe'].migrate(db)
    if exists:
        db.execute('UPDATE improvement_schema SET version=9 WHERE id=1')
    else:
        db.execute('INSERT INTO improvement_schema(id,version) VALUES(1,9)')


def ensure(store) -> None:
    current = _schema_version(store)
    modules = {'compose': _schema_module('compose'), 'recipe': _schema_module('recipe')}
    for _produced, name, _marker, _suffix in _LADDER:
        modules[name] = _schema_module(name)
    if current == SCHEMA_VERSION:
        with closing(store._conn()) as db:
            _verify_installed(db, SCHEMA_VERSION, modules)
        return
    with modules['compose'].migration_transaction(store) as db:
        exists = db.execute(_FIND_SCHEMA_TABLE_SQL).fetchone()
        installed = db.execute(_READ_VERSION_SQL).fetchone() if exists else None
        if exists and (not installed or installed['version'] not in _KNOWN_VERSIONS):
            raise SchemaError('unsupported_improvement_schema')
        start = installed['version'] if installed else 0
        if start >= 9:
            _verify_installed(db, start, modules)
            if start == SCHEMA_VERSION:
                return
            for produced, _name, marker, suffix in _LADDER:
                if produced == start + 1:
                    # The exact authenticated namespace reserves this marker; for a step that
                    # only adds triggers no authority table backs it up.
                    store._backup_before(marker, suffix)
            _climb(db, start, modules)
            return
        _build_from_scratch_or_legacy(store, db, bool(exists), installed, modules)
        _climb(db, 9, modules)


def _immutable_triggers(db, tables):
    """Forbid UPDATE and DELETE on each table: history is append-only."""
    for table in tables:
        for verb in ('UPDATE', 'DELETE'):
            trigger = f'{table}_{verb.lower()}'
            db.execute(
                f'CREATE TRIGGER {trigger} BEFORE {verb} ON {table} '
                "BEGIN SELECT RAISE(ABORT,'immutable_improvement_history'); END"
            )


def _snapshot_is_valid(source, content, expected_generation) -> bool:
    """All the shape rules a captured asset must pass, checked in a fixed order."""
    if not isinstance(source, SourceSnapshot) or not isinstance(content, bytes):
        return False
    if len(content) > MAX_ASSET_BYTES or source.kind not in ('skill', 'agent'):
        return False
    if not _SOURCE.fullmatch(source.canonical_ref) or not source.enabled or not source.identity:
        return False
    is_skill = source.kind == 'skill'
    if not source.canonical_ref.startswith('skills/' if is_skill else 'agents/'):
        return False
    if (not is_skill and not source.agent_key) or (is_skill and source.agent_key):
        return False
    if source.ownership not in ('user_protected', 'user_managed'):
        return False
    if source.source_hash != hashlib.sha256(content).hexdigest():
        return False
    if not re.fullmatch(r'[0-9a-f]{64}', source.protected_hash):
        return False
    if expected_generation is None:
        return True
    return type(expected_generation) is int and expected_generation >= 1


def _checked_anchor(anchor):
    """Reject a malformed qualification anchor before a store is built around it."""
    if anchor is not None:
        from improvement_native_protocol import _digest

        _digest(anchor)
    return anchor


class ImprovementStore:
    def __init__(self, goal_store, blobs: RevisionBlobs, *, qualification_anchor=None):
        self._qualification_anchor = _checked_anchor(qualification_anchor)
        self.store, self.blobs = goal_store, blobs

    @property
    def qualification_anchor(self):
        """The engineering run identity its trusted factory said to expect."""
        return self._qualification_anchor

    # -- helpers shared by every operation -------------------------------------------------
    @contextmanager
    def _owner_reader(self, principal):
        """Yield (brain id, read connection); the connection is None while no schema exists."""
        brain_id = _brain(principal)
        if not has_schema(self.store):
            yield brain_id, None
            return
        with closing(self.store._conn()) as db:
            yield brain_id, db

    def _once(self, principal, brain_id, event_key, operation, payload, apply):
        """Run `apply(tx)` inside one transaction exactly once per event key, logging the result.

        A repeat of the same key with the same payload returns the first result unchanged.
        """
        with self.store._Tx(self.store) as tx:
            earlier = self._replay(tx, brain_id, event_key, operation, payload)
            if earlier is not None:
                return earlier
            outcome = apply(tx)
            self._event(tx, principal, event_key, operation, payload, outcome)
            return outcome

    @staticmethod
    def _replay(connection, brain: str, key: str, operation: str, payload):
        """Earlier result of the same idempotent request, None when it is new."""
        if not isinstance(key, str) or not 8 <= len(key) <= 160:
            raise ValueError('invalid_event_key')
        earlier = connection.execute(
            'SELECT * FROM improvement_events WHERE brain_id=? AND event_key=?', (brain, key)
        ).fetchone()
        if not earlier:
            return None
        if earlier['operation'] != operation or earlier['request_hash'] != _hash(payload):
            raise ConflictError('event_payload_conflict')
        return json.loads(earlier['result_json'])

    @staticmethod
    def _event(connection, principal, key: str, operation: str, payload, result):
        row = (
            _brain(principal),
            key,
            operation,
            _hash(payload),
            _json(result),
            principal.by,
            time.time(),
        )
        connection.execute(
            'INSERT INTO improvement_events(brain_id,event_key,operation,request_hash,'
            'result_json,actor,created_at) VALUES(?,?,?,?,?,?,?)',
            row,
        )

    @staticmethod
    def _policy(connection, brain: str) -> dict:
        stored = connection.execute(
            'SELECT mode,version FROM improvement_policies WHERE brain_id=?', (brain,)
        ).fetchone()
        return dict(stored) if stored else dict(_DEFAULT_POLICY)

    @staticmethod
    def _target(connection, brain, target_id):
        found = connection.execute(
            'SELECT * FROM improvement_targets WHERE id=? AND brain_id=?', (target_id, brain)
        ).fetchone()
        if not found:
            raise PermissionError('target_unavailable')
        return found

    def _require_enabled(self, db, brain_id) -> None:
        if self._policy(db, brain_id)['mode'] == 'off':
            raise PermissionError('improvement_disabled')

    # -- policy ---------------------------------------------------------------------------
    def get_policy(self, principal) -> dict:
        with self._owner_reader(principal) as (brain_id, db):
            return dict(_DEFAULT_POLICY) if db is None else self._policy(db, brain_id)

    def set_policy(self, principal, mode: str, *, expected_version: int, event_key: str) -> dict:
        brain_id = _brain(principal)
        version_ok = type(expected_version) is int and expected_version >= 0
        if mode not in ('off', 'suggest') or not version_ok:
            raise ValueError('unsupported_improvement_policy')
        # Switching off has to work even if a later guard drifted. A database already at the
        # current version skips the full definition audit; policy rows touch no guarded table.
        if _schema_version(self.store) != SCHEMA_VERSION:
            ensure(self.store)

        def apply(tx):
            if self._policy(tx, brain_id)['version'] != expected_version:
                raise ConflictError('stale_policy')
            new_version = expected_version + 1
            tx.execute(
                'INSERT INTO improvement_policies(brain_id,mode,version) VALUES(?,?,?) '
                'ON CONFLICT(brain_id) DO UPDATE SET mode=excluded.mode,version=excluded.version',
                (brain_id, mode, new_version),
            )
            return {'mode': mode, 'version': new_version}

        request = {'mode': mode, 'expected_version': expected_version}
        return self._once(principal, brain_id, event_key, 'policy', request, apply)

    # -- targets and revisions ------------------------------------------------------------
    def targets(self, principal) -> list:
        with self._owner_reader(principal) as (brain_id, db):
            if db is None:
                return []
            cursor = db.execute(
                "SELECT * FROM improvement_targets WHERE brain_id=? AND status='live' "
                'ORDER BY created_at,id',
                (brain_id,),
            )
            return [dict(row) for row in cursor]

    def capture(
        self,
        principal,
        source: SourceSnapshot,
        content: bytes,
        *,
        event_key: str,
        expected_generation: int | None = None,
    ) -> dict:
        brain_id = _brain(principal)
        if not _snapshot_is_valid(source, content, expected_generation):
            raise ValueError('invalid_source_snapshot')
        ensure(self.store)
        manifest = asdict(source)

        def apply(tx):
            self._require_enabled(tx, brain_id)
            live = tx.execute(
                'SELECT * FROM improvement_targets WHERE brain_id=? AND kind=? '
                "AND canonical_ref=? AND status='live'",
                (brain_id, source.kind, source.canonical_ref),
            ).fetchone()
            pinned = expected_generation is not None
            if live and pinned and live['generation'] != expected_generation:
                raise ConflictError('stale_target')
            compared = ('source_hash', 'protected_hash', 'ownership', 'identity')
            changed = bool(
                live and any(live[field] != getattr(source, field) for field in compared)
            )
            if changed and not pinned:
                raise ConflictError('source_changed')
            if not live and pinned:
                raise ConflictError('target_missing')
            stamp = time.time()
            if live and live['identity'] != source.identity:
                # A different asset now lives at this path: retire the old target, start anew.
                tx.execute(
                    "UPDATE improvement_targets SET status='retired',generation=generation+1,"
                    'updated_at=? WHERE id=?',
                    (stamp, live['id']),
                )
                live = None
            if live is None:
                target_id, generation = 'it_' + secrets.token_hex(12), 1
                tx.execute(
                    'INSERT INTO improvement_targets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        target_id,
                        brain_id,
                        source.kind,
                        source.canonical_ref,
                        source.identity,
                        source.source_hash,
                        source.protected_hash,
                        source.ownership,
                        'live',
                        1,
                        stamp,
                        stamp,
                        None,
                    ),
                )
            else:
                target_id, generation = live['id'], live['generation'] + int(changed)
                if changed:
                    tx.execute(
                        'UPDATE improvement_targets SET source_hash=?,protected_hash=?,'
                        'ownership=?,generation=?,updated_at=? WHERE id=?',
                        (
                            source.source_hash,
                            source.protected_hash,
                            source.ownership,
                            generation,
                            stamp,
                            target_id,
                        ),
                    )
            content_digest = self.blobs.write(brain_id, content)
            manifest_digest = _hash(manifest)
            same_manifest = tx.execute(
                'SELECT id FROM improvement_revisions WHERE target_id=? AND manifest_hash=?',
                (target_id, manifest_digest),
            ).fetchone()
            if same_manifest:
                revision_id = same_manifest['id']
            else:
                revision_id = 'ir_' + secrets.token_hex(12)
                tx.execute(
                    'INSERT INTO improvement_revisions VALUES(?,?,?,?,?,?,?,?)',
                    (
                        revision_id,
                        target_id,
                        brain_id,
                        live['current_revision_id'] if live else None,
                        manifest_digest,
                        _json(manifest),
                        content_digest,
                        stamp,
                    ),
                )
            tx.execute(
                'UPDATE improvement_targets SET current_revision_id=? WHERE id=?',
                (revision_id, target_id),
            )
            return {
                'target_id': target_id,
                'revision_id': revision_id,
                'generation': generation,
                'source_hash': content_digest,
                'manifest_hash': manifest_digest,
            }

        request = {'manifest': manifest, 'expected_generation': expected_generation}
        return self._once(principal, brain_id, event_key, 'capture', request, apply)

    def revisions(self, principal, target_id: str) -> list:
        with self._owner_reader(principal) as (brain_id, db):
            if db is None:
                raise PermissionError('target_unavailable')
            self._target(db, brain_id, target_id)
            cursor = db.execute(
                'SELECT id,target_id,manifest_hash,content_hash,parent_id,created_at '
                'FROM improvement_revisions WHERE target_id=? AND brain_id=? ORDER BY rowid',
                (target_id, brain_id),
            )
            return [dict(row) for row in cursor]

    def read_revision(self, principal, revision_id: str) -> bytes:
        with self._owner_reader(principal) as (brain_id, db):
            stored = None
            if db is not None:
                stored = db.execute(
                    'SELECT content_hash FROM improvement_revisions WHERE id=? AND brain_id=?',
                    (revision_id, brain_id),
                ).fetchone()
        if not stored:
            raise PermissionError('revision_unavailable')
        return self.blobs.read(brain_id, stored['content_hash'])

    def retire(
        self, principal, target_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        brain_id = _brain(principal)
        if not (type(expected_generation) is int and expected_generation >= 1):
            raise ValueError('invalid_generation')
        ensure(self.store)

        def apply(tx):
            current = self._target(tx, brain_id, target_id)
            if current['generation'] != expected_generation or current['status'] != 'live':
                raise ConflictError('stale_target')
            tx.execute(
                "UPDATE improvement_targets SET status='retired',generation=generation+1,"
                'updated_at=? WHERE id=?',
                (time.time(), target_id),
            )
            return {
                'target_id': target_id,
                'generation': expected_generation + 1,
                'status': 'retired',
            }

        request = {'target_id': target_id, 'expected_generation': expected_generation}
        return self._once(principal, brain_id, event_key, 'retire', request, apply)

    # -- bundles and the event log ---------------------------------------------------------
    def create_bundle(self, principal, revision_ids: list[str], *, event_key: str) -> dict:
        brain_id = _brain(principal)
        well_formed = bool(revision_ids) and len(revision_ids) <= 100
        if not well_formed or len(set(revision_ids)) != len(revision_ids):
            raise ValueError('invalid_bundle_assets')
        ensure(self.store)
        members = sorted(revision_ids)

        def apply(tx):
            self._require_enabled(tx, brain_id)
            manifest = []
            for member_id in members:
                member = tx.execute(
                    'SELECT id,target_id,manifest_hash,content_hash FROM improvement_revisions '
                    'WHERE id=? AND brain_id=?',
                    (member_id, brain_id),
                ).fetchone()
                if not member:
                    raise PermissionError('revision_unavailable')
                # Proves the content is still present and intact before it joins a bundle.
                self.blobs.read(brain_id, member['content_hash'])
                manifest.append(dict(member))
            if len({entry['target_id'] for entry in manifest}) != len(manifest):
                raise ValueError('multiple_revisions_of_target')
            manifest_digest = _hash(manifest)
            known = tx.execute(
                'SELECT id FROM improvement_bundles WHERE brain_id=? AND manifest_hash=?',
                (brain_id, manifest_digest),
            ).fetchone()
            if known:
                bundle_id = known['id']
            else:
                bundle_id = 'ib_' + secrets.token_hex(12)
                tx.execute(
                    'INSERT INTO improvement_bundles VALUES(?,?,?,?,?)',
                    (bundle_id, brain_id, manifest_digest, _json(manifest), time.time()),
                )
                for member_id in members:
                    tx.execute(
                        'INSERT INTO improvement_bundle_assets VALUES(?,?,?)',
                        (bundle_id, member_id, brain_id),
                    )
            return {
                'bundle_id': bundle_id,
                'manifest_hash': manifest_digest,
                'revision_ids': members,
            }

        return self._once(principal, brain_id, event_key, 'bundle', members, apply)

    def events(self, principal) -> list:
        with self._owner_reader(principal) as (brain_id, db):
            if db is None:
                return []
            cursor = db.execute(
                'SELECT * FROM improvement_events WHERE brain_id=? ORDER BY id', (brain_id,)
            )
            return [dict(row) for row in cursor]
