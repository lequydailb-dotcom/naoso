"""Disposable engineering authority for one native qualification run, owning the preflight it starts.

A run gets a brand-new temporary folder and an encryption key of its own. The host's real accounts
and stores are never read or written while it lasts.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sys
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from cryptography.fernet import Fernet

import improvement_store as IM
from improvement_blobs import AssetUnavailable, RevisionBlobs, check_ancestry
from improvement_claude import _runtime_identity
from improvement_native_formats import NATIVE_PROFILE_VERSION
from improvement_native_protocol import _canonical, _digest, _fields, _parse
from improvement_native_release import _pin, observe_release
from improvement_qualification_environment import _endpoint, dummy_environment
from improvement_sandbox import _private_directory, worker_environment
from resonance_store import GoalStore, Principal

# Private capabilities: only this module can build a session, a preflight result or a binding.
_TOKEN = object()
_RESULT_TOKEN = object()
_BINDING_TOKEN = object()

_SESSION_EVENT = 'native_qualification_session'
_KEY_FILE = 'fixture-encryption.key'
_STORE_PARTS = ('state', 'resonance.sqlite3')
_PIN_RELEASE_FIELDS = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')
_RUNTIME_PINNED = ('cli_hash', 'sdk_version', 'profile_hash')
_PREFLIGHT_DIGESTS = (
    'run_hash',
    'pin_hash',
    'release_fingerprint',
    'review_hash',
    'launch_nonce',
    'environment_hash',
    'observation_hash',
    'trace_hash',
)
_PREFLIGHT_OPERATION = ('preflight', 0)

# Error codes raised from more than one place.
_CHANGED = 'qualification_session_changed'
_CLOSED = 'qualification_session_closed'
_EXPIRED = 'qualification_session_expired'
_UNREVIEWED = 'qualification_candidate_unreviewed'
_FOREIGN_OWNER = 'qualification_attempt_owner_foreign'
_FOREIGN_WORKSPACE = 'qualification_workspace_foreign'
_UNSETTLED = 'qualification_native_owners_unsettled'
_ATTEMPT_CHANGED = 'qualification_attempt_changed'
_MATERIALIZATION_CHANGED = 'qualification_materialization_changed'
_UNAVAILABLE = 'qualification_session_unavailable'
_RUNTIME_DRIFT = 'qualification_runtime_drift'
_SOURCE_DRIFT = 'qualification_source_drift'
_PARENT_REQUIRED = 'completed_qualification_parent_required'
_SESSION_RECORD = {'version', 'run_hash', 'blob_hash'}


def _refuse_after(deadline):
    if time.time() >= deadline:
        raise PermissionError(_EXPIRED)


def _require_token(given, expected, refusal):
    """Only holders of this module's private capability objects may build its result types."""
    if given is not expected:
        raise TypeError(refusal)


def _fill_frozen(instance, values):
    for field_name in instance.__dataclass_fields__:
        object.__setattr__(instance, field_name, values[field_name])


def _encrypted_blobs(root, key_bytes):
    """Revision blobs under `root/assets`, sealed with the session's own Fernet key."""
    fernet = Fernet(key_bytes)

    def seal(text):
        return 'enc:' + fernet.encrypt(text.encode()).decode()

    def unseal(text):
        return fernet.decrypt(text.removeprefix('enc:').encode()).decode()

    return RevisionBlobs(root / 'assets', encrypt=seal, decrypt=unseal)


def _candidate_key(pin, fingerprint):
    """The seven-part key REVIEWED_QUALIFICATION_CANDIDATES is indexed by."""
    return (sys.platform, *(pin[name] for name in _PIN_RELEASE_FIELDS), fingerprint)


def _reviewed(pin, fingerprint):
    """The review hash on record for this exact release, or None when it was never reviewed."""
    import improvement_native_qualifications as qualifications

    return qualifications.REVIEWED_QUALIFICATION_CANDIDATES.get(_candidate_key(pin, fingerprint))


def _scope_allowed(pin, lifetime_seconds, maximum_queries):
    if pin['profile_version'] != NATIVE_PROFILE_VERSION:
        return False
    lifetime_ok = type(lifetime_seconds) is int and 1 <= lifetime_seconds <= 3600
    return lifetime_ok and type(maximum_queries) is int and 1 <= maximum_queries <= 32


def _receipt_of(attempt):
    return _parse(attempt['workspace_json'].encode())


def _request_of(row):
    return _parse(row['request_json'].encode())


def _runtime_matches(runtime, pin):
    return (
        type(runtime) is dict
        and runtime.get('platform') == sys.platform
        and runtime.get('managed_policy') == 'absent'
        and all(runtime.get(name) == pin[name] for name in _RUNTIME_PINNED)
    )


@dataclass(frozen=True, slots=True, init=False)
class QualificationQueryBinding:
    version: int
    domain: str
    supported: bool
    account_ready: bool
    run_hash: str
    preflight_hash: str
    kind: str
    subject_id: str
    attempt: int
    request_hash: str
    workspace_hash: str
    materialization_hash: str
    engine_config_hash: str
    authority_hash: str

    def __init__(self, token, values):
        _require_token(token, _BINDING_TOKEN, 'retained_qualification_attempt_required')
        _fill_frozen(self, values)


@dataclass(frozen=True, slots=True, init=False)
class QualificationPreflight:
    version: int
    domain: str
    supported: bool
    account_ready: bool
    technical_ready: bool
    run_hash: str
    pin_hash: str
    release_fingerprint: str
    review_hash: str
    launch_nonce: str
    environment_hash: str
    observation_hash: str
    trace_hash: str
    decision_hashes: tuple
    cleanup: str

    def __init__(self, token, values):
        _require_token(token, _RESULT_TOKEN, _PARENT_REQUIRED)
        _fill_frozen(self, values)

    @classmethod
    def _from_parent(cls, boundary):
        from improvement_native_parent import NativeParentBoundary

        if type(boundary) is not NativeParentBoundary:
            raise TypeError(_PARENT_REQUIRED)
        session = boundary._qualification
        done = (
            session is not None
            and boundary._qualification_complete
            and boundary._guardian.closed is True
            and boundary._evidence_settled
        )
        if not done:
            raise TypeError(_PARENT_REQUIRED)
        fields = boundary._result_fields
        for digest_field in _PREFLIGHT_DIGESTS:
            _digest(fields[digest_field])
        pair = fields['decision_hashes']
        if type(pair) is not tuple or len(pair) != 2:
            raise ValueError('qualification_decisions_required')
        for decision_hash in pair:
            _digest(decision_hash)
        # The final check made off the loop may land before a revocation while its caller is
        # still waiting to resume, so it is repeated here in the issuing task with no await.
        session._assert_native_current()
        return cls(_RESULT_TOKEN, fields)


class QualificationSession:
    def __init__(self, token):
        _require_token(token, _TOKEN, 'host_qualification_factory_required')

    @classmethod
    def open(cls, *, pin, endpoint, expected_fingerprint, lifetime_seconds, maximum_queries):
        pinned = _pin(pin)
        address = _endpoint(endpoint)
        _digest(expected_fingerprint)
        if not _scope_allowed(pinned, lifetime_seconds, maximum_queries):
            raise ValueError('qualification_scope_invalid')
        review_hash = _reviewed(pinned, expected_fingerprint)
        if review_hash is None:
            raise PermissionError(_UNREVIEWED)
        _digest(review_hash)
        identity = _runtime_identity(pinned)
        if not _runtime_matches(identity, pinned):
            raise PermissionError(_RUNTIME_DRIFT)
        observed = observe_release(pinned)
        if observed['fingerprint'] != expected_fingerprint:
            raise PermissionError(_SOURCE_DRIFT)
        session = cls(_TOKEN)
        session._temporary = tempfile.TemporaryDirectory(prefix='jnqual-')
        session._root = Path(session._temporary.name).absolute()
        session._closed = False
        session._cleaned = False
        session._owners = set()
        session._native_boundaries = {}
        session._native_started = False
        session._native_parent = None
        session._completed_preflight = None
        session._preflight_task = None
        session._host_operations = {}
        session._queries = {}
        session._pending_proofs = {}
        session._attempt_resources = {}
        with ExitStack() as on_failure:
            on_failure.callback(session._temporary.cleanup)
            session._populate(
                pinned,
                endpoint=address,
                expected_fingerprint=expected_fingerprint,
                lifetime_seconds=lifetime_seconds,
                maximum_queries=maximum_queries,
                review=review_hash,
                runtime=identity,
                release=observed,
            )
            on_failure.pop_all()
        return session

    def _populate(
        self,
        pin,
        *,
        endpoint,
        expected_fingerprint,
        lifetime_seconds,
        maximum_queries,
        review,
        runtime,
        release,
    ):
        """Build the disposable store, key and scope record inside the fresh temporary root."""
        root = self.root
        _private_directory(root)
        brain_dir = root / 'brain'
        brain_dir.mkdir(mode=0o700)
        self.principal = Principal('owner', 'owner', str(brain_dir))
        # Fresh encryption material made for this run; host credentials are never copied in.
        secret = Fernet.generate_key()
        key_file = root / _KEY_FILE
        with key_file.open('xb') as out:
            out.write(secret)
        key_file.chmod(0o600)
        blobs = _encrypted_blobs(root, secret)
        opened_at = time.time()
        self._scope = {
            'version': 1,
            'domain': 'qualification',
            'account_ready': False,
            'run_nonce': secrets.token_hex(32),
            'root': str(root),
            'brain_id': self.principal.brain_id,
            'pin_hash': IM._hash(pin),
            'release_fingerprint': expected_fingerprint,
            'review_hash': review,
            'endpoint': endpoint,
            'maximum_queries': maximum_queries,
            'created_at': opened_at,
            'deadline_at': opened_at + lifetime_seconds,
        }
        self.run_hash = IM._hash(self._scope)
        goal_store = GoalStore(root.joinpath(*_STORE_PARTS))
        self.assets = IM.ImprovementStore(goal_store, blobs, qualification_anchor=self.run_hash)
        IM.ensure(self.assets.store)
        from agent_ledger import CallLedger

        self.ledger = CallLedger(self.assets.store)
        self._event_key = f'native-qualification:{self.run_hash}'
        self._pin = _parse(_canonical(pin))
        self._release = release
        self._native_authority = (
            self.assets,
            self.principal,
            root,
            self.run_hash,
            _canonical(self._pin),
            _canonical(release),
            _canonical(runtime),
            self.assets.store,
            self.assets.blobs,
        )
        scope_blob = self.assets.blobs.write(self.principal.brain_id, _canonical(self._scope))
        record = {'version': 1, 'run_hash': self.run_hash, 'blob_hash': scope_blob}
        with self._transaction() as connection:
            IM.ImprovementStore._event(
                connection,
                self.principal,
                self._event_key,
                _SESSION_EVENT,
                {'run_hash': self.run_hash},
                record,
            )

    def _transaction(self):
        return self.assets.store._Tx(self.assets.store)

    def _reader(self):
        return closing(self.assets.store._conn())

    def _refuse_if_closed(self):
        if self._closed or self._cleaned:
            raise PermissionError(_CLOSED)

    @property
    def root(self):
        return self._root

    def scope(self):
        return _parse(_canonical(self._scope))

    def read_scope(self):
        if self._cleaned:
            raise PermissionError(_UNAVAILABLE)
        brain_id = self.principal.brain_id
        with self._reader() as connection:
            stored = IM.ImprovementStore._replay(
                connection, brain_id, self._event_key, _SESSION_EVENT, {'run_hash': self.run_hash}
            )
        if stored is None:
            raise PermissionError(_UNAVAILABLE)
        _fields(stored, _SESSION_RECORD)
        version = stored['version']
        if type(version) is not int or version != 1 or stored['run_hash'] != self.run_hash:
            raise AssetUnavailable(_CHANGED)
        scope_blob = stored['blob_hash']
        _digest(scope_blob)
        scope_bytes = self.assets.blobs.read(brain_id, scope_blob)
        same_run = hashlib.sha256(scope_bytes).hexdigest() == self.run_hash
        if not (same_run and scope_bytes == _canonical(self._scope)):
            raise AssetUnavailable(_CHANGED)
        return _parse(scope_bytes)

    @staticmethod
    def open_forensic(root, *, expected_run_hash):
        """Reopen an archived run read only, anchored on its hash: no migration, launch or auth."""
        from improvement_qualification_records import read_run

        _digest(expected_run_hash)
        requested = Path(root)
        if '..' in requested.parts or not requested.is_absolute():
            raise PermissionError('qualification_archive_root_invalid')
        archive = requested.absolute()
        check_ancestry(archive)
        key_file = archive / _KEY_FILE
        check_ancestry(key_file)
        with key_file.open('rb') as source:
            secret = source.read(65)
        if len(secret) != 44:
            raise AssetUnavailable('qualification_archive_key_invalid')
        database = archive.joinpath(*_STORE_PARTS)
        sealed = _encrypted_blobs(archive, secret)
        check_ancestry(database)
        archived = IM.read_existing(database, sealed, qualification_anchor=expected_run_hash)
        reader = None
        if archived is not None:
            reader = Principal('owner', 'owner', str(archive / 'brain'))
        if reader is None or read_run(archived, reader) is None:
            raise AssetUnavailable('qualification_archive_unavailable')
        return archived, reader

    def _expected_manifest(self, kind, owner, connection, principal, identifier, row, manifest):
        """The materialization this attempt must carry, rebuilt from what is stored for it."""
        if kind == 'operation':
            return self._operation_manifest(owner, connection, principal, identifier, row)
        baseline = manifest['baseline_context']
        return owner._materialization(connection, row, baseline, principal=principal)

    def _operation_manifest(self, owner, connection, principal, identifier, row):
        snapshot = owner._current(connection, principal, row)[1]
        owner.host._snapshot_observe(principal, snapshot)
        from improvement_operation_protocol import operation_materialization
        from improvement_native_formats import input_version

        version = input_version(self._pin, 'operation')
        request = _request_of(row)
        config_hash = IM._hash(self._pin)
        stored_input = self.assets.blobs.read(principal.brain_id, row['input_blob_hash'])
        return operation_materialization(
            dict(
                version=version,
                brain_id=principal.brain_id,
                operation_id=identifier,
                request=request,
                engine_config_hash=config_hash,
                data=_parse(stored_input),
                learning_origin='compose',
            )
        )

    def _untouched(self, connection, row, attempt):
        """True while neither the attempt nor its reserved call has reached the engine."""
        call = connection.execute(
            'SELECT * FROM agent_calls WHERE id=?', (attempt['call_id'],)
        ).fetchone()
        if row['status'] != 'prepared' or attempt['status'] != 'prepared':
            return False
        if attempt['engine_at'] is not None or call is None:
            return False
        return call['status'] == 'reserved' and call['engine_at'] is None

    def bind_attempt(
        self, owner, principal, identifier, *, expected_generation, lease_token, capability_hash
    ):
        """Count and bind a prepared real attempt before its first query is launched.

        Replaying the same binding only confirms what already happened: it still needs a live
        pre-engine lease, and it never relaunches or revives a closed run.
        """
        from improvement_trials import TrialStore
        from improvement_operation_execution import OperationExecution
        from improvement_qualification_records import (
            _key,
            _ATTEMPT,
            actual_binding,
            read_attempt,
            read_run,
        )

        _digest(capability_hash)
        if type(owner) not in (TrialStore, OperationExecution):
            raise PermissionError(_FOREIGN_OWNER)
        if owner.assets is not self.assets or principal != self.principal:
            raise PermissionError(_FOREIGN_OWNER)
        kind = {TrialStore: 'trial', OperationExecution: 'operation'}[type(owner)]
        with self._transaction() as connection:
            self._refuse_if_closed()
            scope = read_run(self.assets, principal, connection=connection)
            if scope != self._scope:
                raise AssetUnavailable(_CHANGED)
            deadline = scope['deadline_at']
            _refuse_after(deadline)
            row, attempt = owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            if not self._untouched(connection, row, attempt):
                raise IM.ConflictError('qualification_attempt_already_started')
            receipt = _receipt_of(attempt)
            manifest = owner.workspace.validate(receipt)
            recorded = attempt['materialization_hash']
            consistent = (
                IM._hash(manifest) == recorded
                and recorded == receipt['input_hash']
                and manifest['brain_id'] == principal.brain_id
                and manifest['engine_config_hash'] == IM._hash(self._pin)
            )
            if not consistent:
                raise IM.ConflictError(_MATERIALIZATION_CHANGED)
            rebuilt = self._expected_manifest(
                kind, owner, connection, principal, identifier, row, manifest
            )
            if rebuilt != manifest:
                raise IM.ConflictError(_MATERIALIZATION_CHANGED)
            number = attempt['attempt']
            binding_link = actual_binding(
                self.assets,
                principal,
                kind=kind,
                subject_id=identifier,
                attempt=number,
                capability_hash=capability_hash,
                run_hash=self.run_hash,
                connection=connection,
            )
            event_key = _key(kind, identifier, number)
            run_filter = {'run_hash': self.run_hash}
            earlier = self.assets._replay(
                connection, principal.brain_id, event_key, _ATTEMPT, run_filter
            )
            link_hash = IM._hash(binding_link)
            if earlier is not None:
                if earlier.get('link_hash') != link_hash:
                    raise IM.ConflictError(_ATTEMPT_CHANGED)
                binding_link = read_attempt(
                    self.assets,
                    principal,
                    kind=kind,
                    subject_id=identifier,
                    attempt=number,
                    capability_hash=capability_hash,
                    connection=connection,
                )
            else:
                spent = connection.execute(
                    'SELECT COUNT(*) FROM improvement_events WHERE brain_id=? AND operation=?',
                    (principal.brain_id, _ATTEMPT),
                ).fetchone()[0]
                if spent >= scope['maximum_queries']:
                    raise PermissionError('qualification_query_budget_exhausted')
                link_blob = self.assets.blobs.write(principal.brain_id, _canonical(binding_link))
                entry = dict(
                    version=1, run_hash=self.run_hash, link_hash=link_hash, blob_hash=link_blob
                )
                self.assets._event(connection, principal, event_key, _ATTEMPT, run_filter, entry)
            # Encrypting the blob and the callbacks can take a while. An expired lease or run
            # must not publish a newly counted attempt just because its first check passed.
            if self._closed:
                raise PermissionError(_EXPIRED)
            _refuse_after(deadline)
            owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            return binding_link

    def environment(self, cwd):
        self._refuse_if_closed()
        current = self.read_scope()
        _refuse_after(current['deadline_at'])
        requested = Path(cwd)
        if '..' in requested.parts:
            raise PermissionError(_FOREIGN_WORKSPACE)
        workdir = requested.absolute()
        check_ancestry(workdir)
        if not (workdir.is_relative_to(self.root) and workdir.is_dir()):
            raise PermissionError(_FOREIGN_WORKSPACE)
        home_root = self.root / 'homes'
        home_root.mkdir(exist_ok=True, mode=0o700)
        check_ancestry(home_root)
        fresh_home = home_root / secrets.token_hex(16)
        fresh_home.mkdir(mode=0o700)
        check_ancestry(fresh_home)
        if next(fresh_home.iterdir(), None) is not None:
            raise PermissionError('qualification_home_not_empty')
        variables = worker_environment(workdir, auth_home=fresh_home)
        # The engineering wire shape stays fixed while the portable run is prepared. These
        # point inside a fresh empty HOME, never at the platform's own configuration.
        app_data = fresh_home / 'AppData'
        variables.update(APPDATA=str(app_data / 'Roaming'), LOCALAPPDATA=str(app_data / 'Local'))
        return dummy_environment(variables, endpoint=current['endpoint'])

    def _authority_intact(self):
        """True while every object and hash captured at open() is still the one in use."""
        assets, principal, root, run_hash, pin, release, _runtime, store, blobs = (
            self._native_authority
        )
        same_objects = (
            self.assets is assets
            and self.principal is principal
            and self.root == root
            and self.assets.store is store
            and self.assets.blobs is blobs
        )
        if not same_objects or self.run_hash != run_hash:
            return False
        same_places = (
            self.assets.qualification_anchor == run_hash
            and self.assets.store.path == root.joinpath(*_STORE_PARTS)
            and self.assets.blobs.root == root / 'assets'
            and self.principal.brain_id == str(root / 'brain')
        )
        if not same_places:
            return False
        return (
            _canonical(self._pin) == pin
            and _canonical(self._release) == release
            and IM._hash(self._scope) == run_hash
            and self._scope['pin_hash'] == IM._hash(self._pin)
        )

    def _assert_native_current(self, *, connection=None):
        from improvement_qualification_records import read_run

        if type(self) is not QualificationSession:
            raise TypeError('concrete_qualification_session_required')
        self._refuse_if_closed()
        if not self._authority_intact():
            raise AssetUnavailable(_CHANGED)
        authority = self._native_authority
        root, store, blobs = authority[2], authority[7], authority[8]
        for path in (root, store.path, blobs.root, root / 'brain'):
            check_ancestry(path)
        scope = self._scope
        if read_run(self.assets, self.principal, connection=connection) != scope:
            raise AssetUnavailable(_CHANGED)
        _refuse_after(scope['deadline_at'])
        fingerprint = scope['release_fingerprint']
        if _reviewed(self._pin, fingerprint) != scope['review_hash']:
            raise PermissionError(_UNREVIEWED)
        if _canonical(_runtime_identity(self._pin)) != authority[6]:
            raise PermissionError(_RUNTIME_DRIFT)
        # Reading runtime and source metadata and decrypting can be slow, so the revocable parts
        # are checked once more afterwards, including while the control send lock is held.
        self._refuse_if_closed()
        _refuse_after(scope['deadline_at'])
        if _reviewed(self._pin, fingerprint) != scope['review_hash']:
            raise PermissionError(_UNREVIEWED)

    def _preflight_launch(self, scratch):
        from improvement_fixed_worker_launch import _policy

        self._assert_native_current()
        folder = Path(scratch)
        check_ancestry(folder)
        if not (folder.is_absolute() and folder.is_relative_to(self.root) and folder.is_dir()):
            raise PermissionError(_FOREIGN_WORKSPACE)
        fresh = observe_release(self._pin)
        if _canonical(fresh) != self._native_authority[5]:
            raise PermissionError(_SOURCE_DRIFT)
        self._assert_native_current()
        manifests = fresh['manifests']
        bootstrap = dict(version=1, bootstrap=manifests['trial'], scratch=str(folder))
        guardian = manifests['guardian']
        policy = _policy(bootstrap)
        image = {'version': 1, 'path': self._pin['cli_path'], 'sha256': self._pin['cli_hash']}
        return dict(
            guardian_manifest=guardian,
            policy=policy,
            image_policy=image,
            release_fingerprint=fresh['fingerprint'],
            qualification_hash=self._scope['review_hash'],
        )

    def _query_launch(self, kind, scratch):
        if kind != 'trial':
            raise PermissionError('qualification_query_kind_unavailable')
        return self._preflight_launch(scratch)

    def _assert_trial_owner(self, admission, principal):
        from improvement_trial_admission import TrialAdmission

        if type(admission) is not TrialAdmission or principal is not self.principal:
            raise PermissionError(_FOREIGN_OWNER)
        shares_assets = (
            admission.assets is self.assets
            and admission.store is self.assets.store
            and admission.host.assets is self.assets
        )
        if not shares_assets:
            raise PermissionError(_FOREIGN_OWNER)
        if not admission.trials.workspace.root.absolute().is_relative_to(self.root):
            raise PermissionError(_FOREIGN_OWNER)
        self._assert_native_current()

    def _require_preflight(self):
        self._assert_native_current()
        preflight = self._completed_preflight
        parent = self._native_parent
        usable = (
            type(preflight) is QualificationPreflight
            and parent is not None
            and parent._qualification_complete
            and preflight.run_hash == self.run_hash
            and preflight.pin_hash == IM._hash(self._pin)
        )
        if not usable:
            raise PermissionError('qualification_preflight_required')
        return preflight

    def _query_binding(self, owner, principal, identifier, *, expected_generation, lease_token):
        from improvement_trials import TrialStore

        self._require_preflight()
        if type(owner) is not TrialStore:
            raise PermissionError(_FOREIGN_OWNER)
        if owner.assets is not self.assets or principal is not self.principal:
            raise PermissionError(_FOREIGN_OWNER)
        with self._transaction() as connection:
            row, attempt = owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            receipt = _receipt_of(attempt)
            materialized = owner.workspace.validate(receipt)
            request = _request_of(row)
            on_baseline5 = (
                materialized['version'] == 5
                and request['engine_config'] == self._pin
                and Path(receipt['path']).is_relative_to(self.root)
            )
            if not on_baseline5:
                raise PermissionError('qualification_baseline5_required')
            values = dict(
                version=1,
                domain='qualification',
                supported=False,
                account_ready=False,
                run_hash=self.run_hash,
                preflight_hash=IM._hash(asdict(self._require_preflight())),
                kind='trial',
                subject_id=identifier,
                attempt=attempt['attempt'],
                request_hash=row['request_hash'],
                workspace_hash=IM._hash(receipt),
                materialization_hash=IM._hash(materialized),
                engine_config_hash=IM._hash(self._pin),
            )
        sealed = QualificationQueryBinding(
            _BINDING_TOKEN, {**values, 'authority_hash': IM._hash(values)}
        )
        # bind_attempt stays the one atomic place where the query budget is spent.
        link = self.bind_attempt(
            owner,
            principal,
            identifier,
            expected_generation=expected_generation,
            lease_token=lease_token,
            capability_hash=sealed.authority_hash,
        )
        slot = (identifier, sealed.attempt)
        if slot in self._queries:
            raise PermissionError('qualification_query_already_bound')
        self._queries[slot] = dict(
            binding=sealed,
            owner=owner,
            principal=principal,
            identifier=identifier,
            expected_generation=expected_generation,
            lease_token=lease_token,
            request=request,
            receipt=receipt,
            manifest=materialized,
            link=link,
            boundary=None,
            completion=None,
            stage=None,
            cleanup=None,
        )
        self._query_current(sealed)
        return sealed

    def _query_context(self, binding):
        entry = None
        if type(binding) is QualificationQueryBinding:
            entry = self._queries.get((binding.subject_id, binding.attempt))
        if entry is None or entry['binding'] is not binding:
            raise PermissionError('qualification_binding_foreign')
        return entry

    def _query_current(self, binding, *, connection=None, workspace=True, leased=True):
        from improvement_qualification_records import read_attempt

        self._require_preflight()
        entry = self._query_context(binding)
        if connection is None:
            with self._reader() as opened:
                return self._query_current(
                    binding, connection=opened, workspace=workspace, leased=leased
                )
        self._assert_native_current(connection=connection)
        owner, principal = entry['owner'], entry['principal']
        subject = entry['identifier']
        current_row = owner._row(connection, principal.brain_id, subject)
        if leased:
            _leased_row, _leased_attempt = owner._leased(
                connection,
                principal,
                subject,
                current_row['generation'],
                entry['lease_token'],
                time.time(),
            )
        live_request = _request_of(current_row)
        if live_request != entry['request'] or current_row['attempt'] != binding.attempt:
            raise PermissionError(_ATTEMPT_CHANGED)
        owner._current(
            connection, principal.brain_id, live_request, trial_id=subject, principal=principal
        )
        owner._native_host.live_guard(principal, live_request)
        if workspace and owner.workspace.validate(entry['receipt']) != entry['manifest']:
            raise PermissionError(_MATERIALIZATION_CHANGED)
        stored_link = read_attempt(
            self.assets,
            principal,
            kind='trial',
            subject_id=subject,
            attempt=binding.attempt,
            capability_hash=binding.authority_hash,
            connection=connection,
        )
        if stored_link != entry['link']:
            raise PermissionError(_ATTEMPT_CHANGED)
        self._assert_native_current(connection=connection)
        return entry

    @contextmanager
    def _host_operation(self, task, marker):
        """Register `task` as a host operation for the block, unless it already is one."""
        newly_added = task not in self._host_operations
        if newly_added:
            self._host_operations[task] = marker
        try:
            yield
        finally:
            if newly_added:
                self._host_operations.pop(task, None)

    async def _ensure_preflight(self, drain):
        """Run, or join, the single native preflight; its failure is raised here."""
        if self._completed_preflight is not None:
            return
        preflight = self._preflight_task
        if preflight is None:
            preflight = asyncio.create_task(self.verify_native())
            self._preflight_task = preflight
        results, interrupted = await drain(asyncio.gather(preflight, return_exceptions=True))
        if interrupted is not None:
            raise interrupted
        failure = results[0]
        if isinstance(failure, BaseException):
            raise failure

    async def _release_cancelled_admission(self, admission, admitted, settled_call):
        """After a cancel, reject the admitted trial if nothing has claimed it yet."""
        trial_id = admitted.trial_id
        latest = await settled_call(admission.trials.get, self.principal, trial_id)
        if latest['status'] == 'reserved':
            await settled_call(
                admission.trials.reject_unclaimed,
                self.principal,
                trial_id,
                expected_generation=latest['generation'],
                reason='cancelled',
            )

    async def run_trial(self, admission, public_start_request):
        from improvement_trial_runner import TrialRunner, _drain, _settled_call

        self._assert_trial_owner(admission, self.principal)
        me = asyncio.current_task()
        if me in self._host_operations:
            raise PermissionError('qualification_facade_already_owned')
        # Claimed before the first await or reservation.
        with self._host_operation(me, None):
            await self._ensure_preflight(_drain)
            self._require_preflight()
            admit = asyncio.to_thread(
                admission.admit_qualification, self, self.principal, public_start_request
            )
            admitting = asyncio.create_task(admit)
            results, interrupted = await _drain(asyncio.gather(admitting, return_exceptions=True))
            admitted = results[0]
            if interrupted is not None:
                if not isinstance(admitted, BaseException):
                    await self._release_cancelled_admission(admission, admitted, _settled_call)
                raise interrupted
            if isinstance(admitted, BaseException):
                raise admitted
            self._host_operations[me] = (admitted.trial_id, 1)
            runner = TrialRunner.for_qualification(self, admission)
            report = await runner.run_qualification(self.principal, admitted.trial_id)
            # Last fence in the returning task, with no await after it.
            self._assert_native_current()
            return report

    async def aclose_queries(self):
        from improvement_trial_runner import _drain

        self.close()
        me = asyncio.current_task()
        others = [task for task in self._host_operations if task is not me]
        if others:
            await _drain(asyncio.gather(*others, return_exceptions=True))
        preflight = self._preflight_task
        if preflight is not None:
            await _drain(asyncio.gather(preflight, return_exceptions=True))
        await self.aclose_native()
        # Runner and lifetime owners kept from a failed facade may still be alive. Only their
        # known cleanup is retried; admission, settlement and queries never are.
        for attempt_key, held in tuple(self._attempt_resources.items()):
            await held['runner']._cleanup_qualification_attempt(attempt_key)
        from improvement_trial_runner import _settled_call
        from improvement_qualification_results import QualificationQueryResults

        for pending in tuple(self._pending_proofs.values()):
            results = QualificationQueryResults(self)
            await _settled_call(results._save_cleanup_diagnostic, pending)

    def _attach_native(self, guardian, boundary):
        from improvement_native_transport import GuardianSessionV2
        from improvement_native_parent import NativeParentBoundary

        self._assert_native_current()
        kinds_ok = type(guardian) is GuardianSessionV2 and type(boundary) is NativeParentBoundary
        fresh_pair = kinds_ok and (
            boundary._qualification is self
            and boundary._guardian is guardian
            and not guardian._used
            and not guardian.closed
        )
        if not (fresh_pair and guardian not in self._owners):
            raise PermissionError('qualification_native_owner_foreign')
        if boundary._owner_state != 'PREPARED':
            raise PermissionError('qualification_native_owner_foreign')
        self._owners.add(guardian)
        self._native_boundaries[guardian] = boundary
        guardian._qualification_boundary = boundary
        boundary._owner_state = 'ATTACHED'

    def _detach_native(self, guardian, boundary):
        tracked = self._native_boundaries.get(guardian) is boundary and guardian in self._owners
        if not (tracked and guardian.closed is True and boundary._evidence_settled):
            raise RuntimeError(_UNSETTLED)
        del self._native_boundaries[guardian]
        self._owners.remove(guardian)
        boundary._owner_state = 'DETACHED'

    async def verify_native(self):
        if self._native_started:
            raise PermissionError('qualification_preflight_already_used')
        # Reserved before the first await.
        self._native_started = True
        self._assert_native_current()
        from improvement_native_parent import NativeParentBoundary

        with self._host_operation(asyncio.current_task(), _PREFLIGHT_OPERATION):
            parent = NativeParentBoundary.for_qualification(self)
            proof = await parent.verify_qualification()
            self._assert_native_current()
            self._completed_preflight = proof
            return proof

    async def aclose_native(self):
        self.close()
        failure = None
        for boundary in tuple(self._native_boundaries.values()):
            try:
                await boundary._close_qualification()
            except BaseException as error:
                failure = error
        if failure is not None:
            raise failure

    @staticmethod
    def _stop_owner(owner):
        owner_loop = getattr(owner, '_loop', None)
        if owner_loop is None or not hasattr(owner, '_space') or owner_loop.is_closed():
            return
        # Stop directly on the owner's own loop; from anywhere else, or if that fails with a
        # RuntimeError (no running loop, for one), hand the stop to the owner's loop.
        try:
            on_own_loop = asyncio.get_running_loop() is owner_loop
            if on_own_loop:
                owner._stop()
        except RuntimeError:
            on_own_loop = False
        if not on_own_loop:
            owner_loop.call_soon_threadsafe(owner._stop)

    def close(self):
        self._closed = True
        self._temporary._finalizer.detach()
        for task, marker in tuple(self._host_operations.items()):
            if marker == _PREFLIGHT_OPERATION:
                continue
            task_loop = task.get_loop()
            if not (task_loop.is_closed() or task.done()):
                task_loop.call_soon_threadsafe(task.cancel)
        for guardian in tuple(self._owners):
            self._stop_owner(guardian)

    def _unsettled(self):
        if self._owners or self._host_operations or self._pending_proofs:
            return True
        if self._attempt_resources:
            return True
        return any(
            context['completion'] is not None and context['cleanup'] is None
            for context in self._queries.values()
        )

    def cleanup(self):
        self.close()
        if self._unsettled():
            raise RuntimeError(_UNSETTLED)
        if self._cleaned:
            return
        self._temporary.cleanup()
        self._cleaned = True
