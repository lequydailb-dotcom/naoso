"""Frozen view of the ordinary skills one owner task may use.

A scope is built only from inside a live dashboard turn whose runtime task and step are both
RUNNING. It lists the skills under the brain by reading a bounded header of each SKILL.md, checks
that no file moved or changed while being read, and stores that list (and later each skill body
the task opens) as encrypted M0 blobs and events. The snapshot grants nothing: it is not a
revision, an improvement grant or an activation, and native/HTTP resume paths stay separate.
Lazy skill loading and the MCP hub consult it through `current()`."""

from __future__ import annotations

from contextlib import closing
import contextvars
import json
import os
from pathlib import Path
import stat
import threading

import context_runtime as CR
import improvement_store as IM
from improvement_blobs import AssetUnavailable, RevisionBlobs, check_ancestry
from resonance_store import GoalStore, Principal
from skill_asset_io import open_skill_source
import skill_router as SR
import turn_context as TC

_FACTORY_KEY = object()  # only TaskSkillScope.open may build an instance
_BOUND = contextvars.ContextVar('naota_owned_task_skill_scope', default=None)

_SCOPE_EVENT = 'ordinary_task_skill_scope'
_ASSET_EVENT = 'ordinary_task_skill_asset'
_HEADER_READ_LIMIT = 16384  # bytes of a SKILL.md read to learn its frontmatter
_SKILL_LIMIT = 1000  # more skill folders than this and the scope refuses to open

_SCOPE_ENVELOPE = frozenset({'version', 'scope_hash', 'inventory_hash', 'blob_hash'})
_PIN_ENVELOPE = frozenset({'version', 'scope_hash', 'blob_hash'})
_RECEIPT_FIELDS = frozenset(
    {
        'version',
        'scope_hash',
        'brain_id',
        'task_id',
        'slug',
        'relative_path',
        'frontmatter_hash',
        'content_hash',
    }
)
_ROUTED_FIELDS = ('name', 'description', 'group')


class ScopeUnavailable(PermissionError):
    """Raised instead of quietly falling back to reading the mutable skill files."""


def _deny():
    raise ScopeUnavailable('task_skill_scope_unavailable')


def _detached(value):
    """A deep copy through the store's canonical JSON."""
    return json.loads(IM._json(value))


def _brain_root(assets, principal) -> Path:
    """The canonical brain folder of `principal`, after checking every collaborator's exact type."""
    trusted = (
        type(assets) is IM.ImprovementStore
        and type(assets.store) is GoalStore
        and type(assets.blobs) is RevisionBlobs
        and type(principal) is Principal
    )
    if not trusted:
        _deny()
    try:
        brain = IM._brain(principal)
        folder = Path(brain)
        well_formed = folder.is_absolute() and '..' not in folder.parts and folder.is_dir()
        if not well_formed:
            _deny()
        check_ancestry(folder)
        if str(folder.resolve(strict=True)) != brain:
            _deny()
    except (OSError, ValueError, AssetUnavailable):
        _deny()
    return folder


def _mode_owner(info) -> list:
    return [stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid]


def _steady(before, opened, finished, after) -> bool:
    """The four stat snapshots taken around one read describe the same, untouched file."""
    stamps = [SR._skill_stamp(info) for info in (before, opened, finished, after)]
    if any(stamps[i] != stamps[i + 1] for i in range(3)):
        return False
    return before.st_ctime_ns == after.st_ctime_ns and opened.st_ctime_ns == finished.st_ctime_ns


def _routing_fields(metadata) -> dict:
    """The string fields the ordinary router reads, every language variant kept as captured."""
    kept = {}
    for key, value in metadata.items():
        if type(key) is not str or type(value) is not str:
            continue
        if key in _ROUTED_FIELDS or SR._KHOA_NGON_NGU_RE.fullmatch(key):
            kept[key] = value
    return kept


def _header(root, slug):
    """Describe one skill from a single bounded read; no part of the body is kept or parsed."""
    try:
        chosen = SR.resolve_skill_file(root, slug)
        if chosen is None:
            _deny()
        target = chosen.resolve(strict=True)
        relative = target.relative_to(root).as_posix()
        before = target.stat()
        with open_skill_source(root, target, SR.SKILL_ASSET_MAX_BYTES) as handle:
            opened = os.fstat(handle.fileno())
            head = handle.read(_HEADER_READ_LIMIT)
            finished = os.fstat(handle.fileno())
        after = target.stat()
        if (
            not _steady(before, opened, finished, after)
            or chosen.resolve(strict=True) != target
            or SR.resolve_skill_file(root, slug) != chosen
        ):
            _deny()
        metadata, frontmatter_hash = SR._frontmatter_header(head)
        return {
            'slug': slug,
            'relative_path': relative,
            'frontmatter_hash': frontmatter_hash,
            'permission': _mode_owner(after),
            'metadata': _routing_fields(metadata),
        }
    except (OSError, ValueError, RuntimeError):
        _deny()


def _skill_folders(root) -> set:
    found = set()
    for base_name in SR._READ_BASES:
        base = root / base_name
        if not base.exists():
            continue
        with os.scandir(base) as listing:
            for entry in listing:
                if not (SR._SLUG_RE.fullmatch(entry.name) and entry.is_dir()):
                    continue
                found.add(entry.name)
                if len(found) > _SKILL_LIMIT:
                    _deny()
    return found


def _inventory(root):
    try:
        return [
            _header(root, slug)
            for slug in sorted(_skill_folders(root))
            if SR.resolve_skill_file(root, slug) is not None
        ]
    except (OSError, ValueError, RuntimeError):
        _deny()


def _manifest(row, lang):
    """What a consumer sees of one captured skill, in the turn's language."""
    fields = row['metadata']
    slug = row['slug']
    summary = SR.theo_ngon_ngu(fields, 'description', lang)
    return {
        'slug': slug,
        'name': SR.theo_ngon_ngu(fields, 'name', lang) or slug,
        'description': summary[: SR.SKILL_DESC_MAX],
        'group': fields.get('group') or 'Chung',
        'relative_path': row['relative_path'],
        'frontmatter_hash': row['frontmatter_hash'],
    }


def _event_key(scope_hash, slug=None):
    prefix = 'task-skills:' if slug is None else 'task-skill:'
    return prefix + IM._hash([scope_hash, slug])


def _open_blob(assets, principal, envelope, fields):
    """Decode the JSON blob an event envelope points at, refusing any envelope or byte drift."""
    shape_ok = (
        type(envelope) is dict
        and set(envelope) == fields
        and type(envelope.get('version')) is int
        and envelope['version'] == 1
    )
    if not shape_ok:
        raise AssetUnavailable('task_skill_record_changed')
    stored = assets.blobs.read(principal.brain_id, envelope['blob_hash'])
    try:
        decoded = json.loads(stored)
    except (ValueError, UnicodeError):
        raise AssetUnavailable('task_skill_record_changed') from None
    if IM._json(decoded).encode() != stored:
        raise AssetUnavailable('task_skill_record_changed')
    return decoded


class TaskSkillScope:
    def __init__(self, token):
        if token is not _FACTORY_KEY:
            raise TypeError('host_task_skill_scope_factory_required')

    @classmethod
    def open(cls, assets, principal, *, turn_token, runtime, trace):
        root = _brain_root(assets, principal)
        wired = (
            type(turn_token) is TC.Token
            and type(runtime) is CR.ObserveRuntime
            and type(trace) is CR.TurnTrace
            and runtime._db is not None
        )
        if not wired:
            _deny()
        scope = cls(_FACTORY_KEY)
        scope._bind_parts(assets, principal, root, turn_token, runtime, trace)
        scope._require_live()
        IM.ensure(assets.store)
        scope._load_rows()
        return scope

    def _bind_parts(self, assets, principal, root, turn_token, runtime, trace):
        self._improvements = assets
        self._owner = principal
        self._brain_dir = root
        self._turn_handle = turn_token
        self._observer = runtime
        self._turn_trace = trace
        self._db_at_open = runtime._db
        self._closed = False
        self._mutex = threading.RLock()
        self._hub_cache = {}
        self._opened_turn = TC.current()
        self._trace_key = (trace.task_id, trace.step_id, trace.session_id, trace.channel)
        turn = self._opened_turn or {}
        self._snapshot_identity = {
            'version': 1,
            'kind': 'ordinary_task_skill_snapshot',
            'brain_id': principal.brain_id,
            'actor': principal.by,
            'task_id': trace.task_id,
            'step_id': trace.step_id,
            'session_id': trace.session_id,
            'channel': trace.channel,
            'message_id': turn.get('message_id'),
            'agent': turn.get('agent'),
            'runtime_path': str(runtime.path.absolute()),
            'store_path': str(assets.store.path.absolute()),
        }
        self._scope_digest = IM._hash(self._snapshot_identity)

    def _load_rows(self):
        """Capture the skill list once per scope (replayed if this scope already stored it)."""
        assets, principal = self._improvements, self._owner
        request = {'scope_hash': self.scope_hash}
        key = _event_key(self.scope_hash)
        with assets.store._Tx(assets.store) as connection:
            envelope = assets._replay(connection, principal.brain_id, key, _SCOPE_EVENT, request)
            if envelope is None:
                envelope = self._capture(connection, key, request)
            record = _open_blob(assets, principal, envelope, _SCOPE_ENVELOPE)
            intact = (
                record.get('version') == 1
                and record.get('identity') == self._snapshot_identity
                and envelope['scope_hash'] == self.scope_hash
                and IM._hash(record.get('inventory')) == envelope['inventory_hash']
            )
            if not intact:
                raise AssetUnavailable('task_skill_scope_changed')
            self._rows = _detached(record['inventory'])
            self._inventory_digest = envelope['inventory_hash']
            self._require_live()

    def _capture(self, connection, key, request):
        assets, principal = self._improvements, self._owner
        listed = _inventory(self.root)
        # Read every header a second time: a file edited mid-capture must not yield a mixed list.
        for row in listed:
            if _header(self.root, row['slug']) != row:
                _deny()
        record = {'version': 1, 'identity': self._snapshot_identity, 'inventory': listed}
        stored = assets.blobs.write(principal.brain_id, IM._json(record).encode())
        envelope = {
            'version': 1,
            'scope_hash': self.scope_hash,
            'inventory_hash': IM._hash(listed),
            'blob_hash': stored,
        }
        self._require_live()
        assets._event(connection, principal, key, _SCOPE_EVENT, request, envelope)
        return envelope

    @property
    def root(self):
        return self._brain_dir

    @property
    def scope_id(self):
        return self._scope_digest

    @property
    def scope_hash(self):
        return self._scope_digest

    @property
    def inventory_hash(self):
        return self._inventory_digest

    @property
    def registry_revision(self):
        return f'task-skill-source-v1:{self.scope_hash}:{self.inventory_hash}'

    def _turn_matches(self) -> bool:
        """The turn that opened this scope is still the one running, in this context."""
        binding = self._turn_handle._binding
        if self._closed or binding is None or binding is not TC._CURRENT.get():
            return False
        if not binding.alive or getattr(self._turn_handle._cv, 'var', None) is not TC._CURRENT:
            return False
        trace = self._turn_trace
        if CR.current_trace() is not trace:
            return False
        turn = self._opened_turn
        if TC.current() != turn or turn is None:
            return False
        message_id = turn.get('message_id')
        owner_dashboard = turn.get('kenh') == 'dashboard' and turn.get('la_chu') is True
        if not owner_dashboard or type(message_id) is not int or turn['message_id'] <= 0:
            return False
        return (
            turn.get('session_id') == trace.session_id and turn.get('chat_id') == trace.session_id
        )

    def _stores_unmoved(self) -> bool:
        trace, runtime = self._turn_trace, self._observer
        now = (trace.task_id, trace.step_id, trace.session_id, trace.channel)
        return (
            now == self._trace_key
            and runtime._db is self._db_at_open
            and str(runtime.path.absolute()) == self._snapshot_identity['runtime_path']
            and str(self._improvements.store.path.absolute())
            == self._snapshot_identity['store_path']
        )

    def _rows_running(self) -> bool:
        trace, runtime = self._turn_trace, self._observer
        with runtime._lock:
            db = runtime._db
            task = db.execute('SELECT * FROM runtime_tasks WHERE id=?', (trace.task_id,)).fetchone()
            step = db.execute('SELECT * FROM runtime_steps WHERE id=?', (trace.step_id,)).fetchone()
            if task is None or step is None:
                return False
            return (
                task['status'] == 'RUNNING'
                and step['status'] == 'RUNNING'
                and step['task_id'] == task['id']
                and task['brain'] == self._owner.brain_id
                and task['session_id'] == trace.session_id
                and task['channel'] == trace.channel
                and task['version'] == trace.expected_version
            )

    def _require_live(self):
        """Refuse unless the turn, the stores, the brain folder and the runtime rows still hold."""
        if not (self._turn_matches() and self._stores_unmoved()):
            _deny()
        if _brain_root(self._improvements, self._owner) != self.root:
            _deny()
        if not self._rows_running():
            _deny()

    def manifests(self, lang=''):
        with self._mutex:
            self._require_live()
            for row in self._rows:
                self._require_source(row, require_header=False)
            self._require_live()
            return [_manifest(row, lang) for row in self._rows]

    def _require_source(self, item, *, require_header=True):
        """The skill file still sits where it was captured, with the same mode (and header)."""
        seen = _header(self.root, item['slug'])
        same_file = (
            seen['relative_path'] == item['relative_path']
            and seen['permission'] == item['permission']
        )
        if not same_file:
            _deny()
        if require_header and seen['frontmatter_hash'] != item['frontmatter_hash']:
            _deny()

    def _row_for(self, slug, expected_manifest):
        row = None
        if type(slug) is str:
            row = next((entry for entry in self._rows if entry['slug'] == slug), None)
        if row is None:
            _deny()
        if expected_manifest is None:
            return row
        agrees = (
            type(expected_manifest) is dict
            and expected_manifest.get('slug') == slug
            and expected_manifest.get('relative_path') == row['relative_path']
            and expected_manifest.get('frontmatter_hash') == row['frontmatter_hash']
        )
        if not agrees:
            _deny()
        return row

    def read(self, slug, expected_manifest=None):
        with self._mutex:
            self._require_live()
            row = self._row_for(slug, expected_manifest)
            self._require_source(row)
            assets, principal = self._improvements, self._owner
            request = {'scope_hash': self.scope_hash, 'slug': slug}
            key = _event_key(self.scope_hash, slug)
            with assets.store._Tx(assets.store) as connection:
                pinned = assets._replay(connection, principal.brain_id, key, _ASSET_EVENT, request)
                if pinned is None:
                    self._pin(connection, row, slug, key, request)
                receipt, body = self._read_receipt(
                    assets, principal, self.scope_hash, slug, connection
                )
                self._require_source(row)
                self._require_live()
            return SR.SkillAsset(
                slug,
                receipt['relative_path'],
                body,
                receipt['content_hash'],
                receipt['frontmatter_hash'],
            )

    def _pin(self, connection, row, slug, key, request):
        """Store the body this turn should see (owner-applied overlay included) on first read."""
        import improvement_activation

        assets, principal = self._improvements, self._owner
        asset = improvement_activation.effective_skill_asset(self.root, slug, connection=connection)
        if (
            asset is None
            or asset.relative_path != row['relative_path']
            or asset.frontmatter_hash != row['frontmatter_hash']
        ):
            _deny()
        content_hash = assets.blobs.write(principal.brain_id, asset.content)
        receipt = {
            'version': 1,
            'scope_hash': self.scope_hash,
            'brain_id': principal.brain_id,
            'task_id': self._turn_trace.task_id,
            'slug': slug,
            'relative_path': asset.relative_path,
            'frontmatter_hash': asset.frontmatter_hash,
            'content_hash': content_hash,
        }
        stored = assets.blobs.write(principal.brain_id, IM._json(receipt).encode())
        envelope = {'version': 1, 'scope_hash': self.scope_hash, 'blob_hash': stored}
        self._require_source(row)
        self._require_live()
        assets._event(connection, principal, key, _ASSET_EVENT, request, envelope)

    @staticmethod
    def _read_receipt(assets, principal, scope_hash, slug, connection):
        brain_id = principal.brain_id
        scope_env = assets._replay(
            connection, brain_id, _event_key(scope_hash), _SCOPE_EVENT, {'scope_hash': scope_hash}
        )
        if scope_env is None:
            raise AssetUnavailable('task_skill_scope_missing')
        record = _open_blob(assets, principal, scope_env, _SCOPE_ENVELOPE)
        identity_ok = (
            scope_env['scope_hash'] == scope_hash
            and IM._hash(record.get('identity')) == scope_hash
            and record['identity']['brain_id'] == brain_id
            and record['identity']['actor'] == principal.by
            and IM._hash(record.get('inventory')) == scope_env['inventory_hash']
        )
        if not identity_ok:
            raise AssetUnavailable('task_skill_scope_changed')
        row = next((entry for entry in record['inventory'] if entry['slug'] == slug), None)
        pin_env = assets._replay(
            connection,
            brain_id,
            _event_key(scope_hash, slug),
            _ASSET_EVENT,
            {'scope_hash': scope_hash, 'slug': slug},
        )
        if row is None or pin_env is None:
            raise AssetUnavailable('task_skill_pin_missing')
        receipt = _open_blob(assets, principal, pin_env, _PIN_ENVELOPE)
        receipt_ok = (
            set(receipt) == _RECEIPT_FIELDS
            and type(receipt['version']) is int
            and receipt['version'] == 1
            and pin_env['scope_hash'] == scope_hash
            and receipt['scope_hash'] == scope_hash
            and receipt['brain_id'] == brain_id
            and receipt['task_id'] == record['identity']['task_id']
            and receipt['slug'] == slug
            and receipt['relative_path'] == row['relative_path']
            and receipt['frontmatter_hash'] == row['frontmatter_hash']
        )
        if not receipt_ok:
            raise AssetUnavailable('task_skill_pin_changed')
        body = assets.blobs.read(brain_id, receipt['content_hash'])
        if SR._frontmatter_header(body[:_HEADER_READ_LIMIT])[1] != receipt['frontmatter_hash']:
            raise AssetUnavailable('task_skill_pin_changed')
        return receipt, body

    @classmethod
    def read_receipt(cls, assets, principal, scope_hash, slug):
        """Look up what a past task pinned. Read-only: it opens no scope and grants nothing."""
        _brain_root(assets, principal)
        with closing(assets.store._conn()) as connection:
            receipt = cls._read_receipt(assets, principal, scope_hash, slug, connection)[0]
        return _detached(receipt)

    def close(self):
        with self._mutex:
            self._closed = True
            self._hub_cache.clear()


def _checked(scope):
    if type(scope) is not TaskSkillScope:
        _deny()
    return scope


def current(root):
    """The scope bound to this context when it still serves `root`; None when nothing is bound."""
    bound = _BOUND.get()
    if bound is None:
        return None
    scope = _checked(bound)
    with scope._mutex:
        scope._require_live()
        try:
            same_root = Path(root).resolve(strict=True) == scope.root
        except (OSError, ValueError):
            same_root = False
        if not same_root:
            _deny()
    return scope


def has_binding():
    """Whether any scope (even a dead one) is bound here; a hint for suppressing work, not a grant."""
    return _BOUND.get() is not None


def bind(scope):
    checked = _checked(scope)
    with checked._mutex:
        checked._require_live()
    return _BOUND.set(checked)


def reset(token):
    _BOUND.reset(token)
