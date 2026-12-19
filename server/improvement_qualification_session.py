"""A throwaway engineering authority that owns the native preflight it starts.

Everything lives in a fresh temporary folder with its own encryption key, so nothing from the
host's real accounts or stores is ever read or written by a qualification run.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sys
import tempfile
import time
from contextlib import closing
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


def _refuse_after(deadline):
    if time.time() >= deadline:
        raise PermissionError(_EXPIRED)


def _assign_fields(instance, values):
    for name in instance.__dataclass_fields__:
        object.__setattr__(instance, name, values[name])


def _encrypted_blobs(root, key_bytes):
    """Revision blobs under `root/assets`, sealed with the session's own Fernet key."""
    codec = Fernet(key_bytes)
    return RevisionBlobs(
        root / 'assets',
        encrypt=lambda text: 'enc:' + codec.encrypt(text.encode()).decode(),
        decrypt=lambda text: codec.decrypt(text.removeprefix('enc:').encode()).decode(),
    )


def _candidate_key(pin, fingerprint):
    """The seven-part key REVIEWED_QUALIFICATION_CANDIDATES is indexed by."""
    return (sys.platform, *(pin[name] for name in _PIN_RELEASE_FIELDS), fingerprint)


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
        if token is not _BINDING_TOKEN:
            raise TypeError('retained_qualification_attempt_required')
        _assign_fields(self, values)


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
        if token is not _RESULT_TOKEN:
            raise TypeError('completed_qualification_parent_required')
        _assign_fields(self, values)

    @classmethod
    def _from_parent(cls, boundary):
        from improvement_native_parent import NativeParentBoundary

        finished = (
            type(boundary) is NativeParentBoundary
            and boundary._qualification is not None
            and boundary._qualification_complete
            and boundary._guardian.closed is True
            and boundary._evidence_settled
        )
        if not finished:
            raise TypeError('completed_qualification_parent_required')
        values = boundary._result_fields
        for name in _PREFLIGHT_DIGESTS:
            _digest(values[name])
        decisions = values['decision_hashes']
        if type(decisions) is not tuple or len(decisions) != 2:
            raise ValueError('qualification_decisions_required')
        for decision in decisions:
            _digest(decision)
        # The final check made off the loop may land before a revocation while its caller is
        # still waiting to resume, so it is repeated here in the issuing task with no await.
        boundary._qualification._assert_native_current()
        return cls(_RESULT_TOKEN, values)


class QualificationSession:
    def __init__(self, token):
        if token is not _TOKEN:
            raise TypeError('host_qualification_factory_required')

    @classmethod
    def open(cls, *, pin, endpoint, expected_fingerprint, lifetime_seconds, maximum_queries):
        pin = _pin(pin)
        endpoint = _endpoint(endpoint)
        _digest(expected_fingerprint)
        in_scope = (
            pin['profile_version'] == NATIVE_PROFILE_VERSION
            and type(lifetime_seconds) is int
            and 1 <= lifetime_seconds <= 3600
            and type(maximum_queries) is int
            and 1 <= maximum_queries <= 32
        )
        if not in_scope:
            raise ValueError('qualification_scope_invalid')
        from improvement_native_qualifications import REVIEWED_QUALIFICATION_CANDIDATES

        review = REVIEWED_QUALIFICATION_CANDIDATES.get(_candidate_key(pin, expected_fingerprint))
        if review is None:
            raise PermissionError(_UNREVIEWED)
        _digest(review)
        runtime = _runtime_identity(pin)
        if not _runtime_matches(runtime, pin):
            raise PermissionError('qualification_runtime_drift')
        release = observe_release(pin)
        if release['fingerprint'] != expected_fingerprint:
            raise PermissionError('qualification_source_drift')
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
        try:
            session._populate(
                pin,
                endpoint=endpoint,
                expected_fingerprint=expected_fingerprint,
                lifetime_seconds=lifetime_seconds,
                maximum_queries=maximum_queries,
                review=review,
                runtime=runtime,
                release=release,
            )
            return session
        except BaseException:
            session._temporary.cleanup()
            raise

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
        _private_directory(self.root)
        brain = self.root / 'brain'
        brain.mkdir(mode=0o700)
        self.principal = Principal('owner', 'owner', str(brain))
        key_bytes = Fernet.generate_key()
        # Fresh encryption material made for this run; host credentials are never copied in.
        key_path = self.root / _KEY_FILE
        with key_path.open('xb') as handle:
            handle.write(key_bytes)
        key_path.chmod(0o600)
        blobs = _encrypted_blobs(self.root, key_bytes)
        created = time.time()
        self._scope = {
            'version': 1,
            'domain': 'qualification',
            'account_ready': False,
            'run_nonce': secrets.token_hex(32),
            'root': str(self.root),
            'brain_id': self.principal.brain_id,
            'pin_hash': IM._hash(pin),
            'release_fingerprint': expected_fingerprint,
            'review_hash': review,
            'endpoint': endpoint,
            'maximum_queries': maximum_queries,
            'created_at': created,
            'deadline_at': created + lifetime_seconds,
        }
        self.run_hash = IM._hash(self._scope)
        self.assets = IM.ImprovementStore(
            GoalStore(self.root.joinpath(*_STORE_PARTS)),
            blobs,
            qualification_anchor=self.run_hash,
        )
        IM.ensure(self.assets.store)
        from agent_ledger import CallLedger

        self.ledger = CallLedger(self.assets.store)
        self._event_key = 'native-qualification:' + self.run_hash
        self._pin = _parse(_canonical(pin))
        self._release = release
        self._native_authority = (
            self.assets,
            self.principal,
            self.root,
            self.run_hash,
            _canonical(self._pin),
            _canonical(release),
            _canonical(runtime),
            self.assets.store,
            self.assets.blobs,
        )
        blob = self.assets.blobs.write(self.principal.brain_id, _canonical(self._scope))
        run_filter = {'run_hash': self.run_hash}
        payload = {'version': 1, 'run_hash': self.run_hash, 'blob_hash': blob}
        with self.assets.store._Tx(self.assets.store) as connection:
            IM.ImprovementStore._event(
                connection, self.principal, self._event_key, _SESSION_EVENT, run_filter, payload
            )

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
            raise PermissionError('qualification_session_unavailable')
        with closing(self.assets.store._conn()) as connection:
            record = IM.ImprovementStore._replay(
                connection,
                self.principal.brain_id,
                self._event_key,
                _SESSION_EVENT,
                {'run_hash': self.run_hash},
            )
        if record is None:
            raise PermissionError('qualification_session_unavailable')
        _fields(record, {'version', 'run_hash', 'blob_hash'})
        intact = (
            type(record['version']) is int
            and record['version'] == 1
            and record['run_hash'] == self.run_hash
        )
        if not intact:
            raise AssetUnavailable(_CHANGED)
        _digest(record['blob_hash'])
        raw = self.assets.blobs.read(self.principal.brain_id, record['blob_hash'])
        if hashlib.sha256(raw).hexdigest() != self.run_hash or raw != _canonical(self._scope):
            raise AssetUnavailable(_CHANGED)
        return _parse(raw)

    @staticmethod
    def open_forensic(root, *, expected_run_hash):
        """Reopen an archived run read only, anchored on its hash: no migration, launch or auth."""
        from improvement_qualification_records import read_run

        _digest(expected_run_hash)
        given = Path(root)
        if not given.is_absolute() or '..' in given.parts:
            raise PermissionError('qualification_archive_root_invalid')
        archive = given.absolute()
        check_ancestry(archive)
        key_path = archive / _KEY_FILE
        check_ancestry(key_path)
        with key_path.open('rb') as handle:
            key_bytes = handle.read(65)
        if len(key_bytes) != 44:
            raise AssetUnavailable('qualification_archive_key_invalid')
        blobs = _encrypted_blobs(archive, key_bytes)
        database = archive.joinpath(*_STORE_PARTS)
        check_ancestry(database)
        assets = IM.read_existing(database, blobs, qualification_anchor=expected_run_hash)
        if assets is None:
            raise AssetUnavailable('qualification_archive_unavailable')
        principal = Principal('owner', 'owner', str(archive / 'brain'))
        if read_run(assets, principal) is None:
            raise AssetUnavailable('qualification_archive_unavailable')
        return assets, principal

    def _expected_operation_manifest(self, owner, connection, principal, identifier, row):
        """The materialization an operation attempt must carry, rebuilt from its stored input."""
        prepared = owner._current(connection, principal, row)
        owner.host._snapshot_observe(principal, prepared[1])
        from improvement_operation_protocol import operation_materialization
        from improvement_native_formats import input_version

        return operation_materialization(
            {
                'version': input_version(self._pin, 'operation'),
                'brain_id': principal.brain_id,
                'operation_id': identifier,
                'request': _parse(row['request_json'].encode()),
                'engine_config_hash': IM._hash(self._pin),
                'data': _parse(self.assets.blobs.read(principal.brain_id, row['input_blob_hash'])),
                'learning_origin': 'compose',
            }
        )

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
        ours = (
            type(owner) in (TrialStore, OperationExecution)
            and owner.assets is self.assets
            and principal == self.principal
        )
        if not ours:
            raise PermissionError(_FOREIGN_OWNER)
        kind = 'trial' if type(owner) is TrialStore else 'operation'
        with self.assets.store._Tx(self.assets.store) as connection:
            self._refuse_if_closed()
            scope = read_run(self.assets, principal, connection=connection)
            if scope != self._scope:
                raise AssetUnavailable(_CHANGED)
            _refuse_after(scope['deadline_at'])
            row, attempt = owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            call = connection.execute(
                'SELECT * FROM agent_calls WHERE id=?', (attempt['call_id'],)
            ).fetchone()
            untouched = (
                row['status'] == 'prepared'
                and attempt['status'] == 'prepared'
                and attempt['engine_at'] is None
                and call is not None
                and call['status'] == 'reserved'
                and call['engine_at'] is None
            )
            if not untouched:
                raise IM.ConflictError('qualification_attempt_already_started')
            workspace = _parse(attempt['workspace_json'].encode())
            manifest = owner.workspace.validate(workspace)
            materialized = (
                IM._hash(manifest) == attempt['materialization_hash']
                and attempt['materialization_hash'] == workspace['input_hash']
                and manifest['brain_id'] == principal.brain_id
                and manifest['engine_config_hash'] == IM._hash(self._pin)
            )
            if not materialized:
                raise IM.ConflictError(_MATERIALIZATION_CHANGED)
            if kind == 'trial':
                expected = owner._materialization(
                    connection, row, manifest['baseline_context'], principal=principal
                )
            else:
                expected = self._expected_operation_manifest(
                    owner, connection, principal, identifier, row
                )
            if expected != manifest:
                raise IM.ConflictError(_MATERIALIZATION_CHANGED)
            number = attempt['attempt']
            link = actual_binding(
                self.assets,
                principal,
                kind=kind,
                subject_id=identifier,
                attempt=number,
                capability_hash=capability_hash,
                run_hash=self.run_hash,
                connection=connection,
            )
            key = _key(kind, identifier, number)
            run_filter = {'run_hash': self.run_hash}
            previous = self.assets._replay(
                connection, principal.brain_id, key, _ATTEMPT, run_filter
            )
            if previous is None:
                counted = connection.execute(
                    'SELECT COUNT(*) FROM improvement_events WHERE brain_id=? AND operation=?',
                    (principal.brain_id, _ATTEMPT),
                ).fetchone()[0]
                if counted >= scope['maximum_queries']:
                    raise PermissionError('qualification_query_budget_exhausted')
                blob = self.assets.blobs.write(principal.brain_id, _canonical(link))
                record = {
                    'version': 1,
                    'run_hash': self.run_hash,
                    'link_hash': IM._hash(link),
                    'blob_hash': blob,
                }
                self.assets._event(connection, principal, key, _ATTEMPT, run_filter, record)
            else:
                if previous.get('link_hash') != IM._hash(link):
                    raise IM.ConflictError(_ATTEMPT_CHANGED)
                link = read_attempt(
                    self.assets,
                    principal,
                    kind=kind,
                    subject_id=identifier,
                    attempt=number,
                    capability_hash=capability_hash,
                    connection=connection,
                )
            # Encrypting the blob and the callbacks can take a while. An expired lease or run
            # must not publish a newly counted attempt just because its first check passed.
            if self._closed or time.time() >= scope['deadline_at']:
                raise PermissionError(_EXPIRED)
            owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            return link

    def environment(self, cwd):
        self._refuse_if_closed()
        scope = self.read_scope()
        _refuse_after(scope['deadline_at'])
        given = Path(cwd)
        if '..' in given.parts:
            raise PermissionError(_FOREIGN_WORKSPACE)
        workdir = given.absolute()
        check_ancestry(workdir)
        if not (workdir.is_relative_to(self.root) and workdir.is_dir()):
            raise PermissionError(_FOREIGN_WORKSPACE)
        homes = self.root / 'homes'
        homes.mkdir(exist_ok=True, mode=0o700)
        check_ancestry(homes)
        home = homes / secrets.token_hex(16)
        home.mkdir(mode=0o700)
        check_ancestry(home)
        if tuple(home.iterdir()):
            raise PermissionError('qualification_home_not_empty')
        variables = worker_environment(workdir, auth_home=home)
        # The engineering wire shape stays fixed while the portable run is prepared. These
        # point inside a fresh empty HOME, never at the platform's own configuration.
        variables.update(
            APPDATA=str(home / 'AppData' / 'Roaming'),
            LOCALAPPDATA=str(home / 'AppData' / 'Local'),
        )
        return dummy_environment(variables, endpoint=scope['endpoint'])

    def _authority_intact(self):
        """True while every object and hash captured at open() is still the one in use."""
        assets, principal, root, run_hash, pin, release, _runtime, store, blobs = (
            self._native_authority
        )
        return (
            self.assets is assets
            and self.principal is principal
            and self.root == root
            and self.assets.store is store
            and self.assets.blobs is blobs
            and self.run_hash == run_hash
            and self.assets.qualification_anchor == run_hash
            and self.assets.store.path == root.joinpath(*_STORE_PARTS)
            and self.assets.blobs.root == root / 'assets'
            and self.principal.brain_id == str(root / 'brain')
            and _canonical(self._pin) == pin
            and _canonical(self._release) == release
            and IM._hash(self._scope) == run_hash
            and self._scope['pin_hash'] == IM._hash(self._pin)
        )

    def _assert_native_current(self, *, connection=None):
        import improvement_native_qualifications as qualifications
        from improvement_qualification_records import read_run

        if type(self) is not QualificationSession:
            raise TypeError('concrete_qualification_session_required')
        self._refuse_if_closed()
        if not self._authority_intact():
            raise AssetUnavailable(_CHANGED)
        root, store, blobs = (self._native_authority[index] for index in (2, 7, 8))
        for path in (root, store.path, blobs.root, root / 'brain'):
            check_ancestry(path)
        if read_run(self.assets, self.principal, connection=connection) != self._scope:
            raise AssetUnavailable(_CHANGED)
        _refuse_after(self._scope['deadline_at'])
        key = _candidate_key(self._pin, self._scope['release_fingerprint'])
        if qualifications.REVIEWED_QUALIFICATION_CANDIDATES.get(key) != self._scope['review_hash']:
            raise PermissionError(_UNREVIEWED)
        if _canonical(_runtime_identity(self._pin)) != self._native_authority[6]:
            raise PermissionError('qualification_runtime_drift')
        # Reading runtime and source metadata and decrypting can be slow, so the revocable parts
        # are checked once more afterwards, including while the control send lock is held.
        self._refuse_if_closed()
        _refuse_after(self._scope['deadline_at'])
        if qualifications.REVIEWED_QUALIFICATION_CANDIDATES.get(key) != self._scope['review_hash']:
            raise PermissionError(_UNREVIEWED)

    def _preflight_launch(self, scratch):
        from improvement_fixed_worker_launch import _policy

        self._assert_native_current()
        scratch = Path(scratch)
        check_ancestry(scratch)
        inside = scratch.is_absolute() and scratch.is_relative_to(self.root) and scratch.is_dir()
        if not inside:
            raise PermissionError(_FOREIGN_WORKSPACE)
        observed = observe_release(self._pin)
        if _canonical(observed) != self._native_authority[5]:
            raise PermissionError('qualification_source_drift')
        self._assert_native_current()
        manifests = observed['manifests']
        bootstrap = {'version': 1, 'bootstrap': manifests['trial'], 'scratch': str(scratch)}
        return {
            'guardian_manifest': manifests['guardian'],
            'policy': _policy(bootstrap),
            'image_policy': {
                'version': 1,
                'path': self._pin['cli_path'],
                'sha256': self._pin['cli_hash'],
            },
            'release_fingerprint': observed['fingerprint'],
            'qualification_hash': self._scope['review_hash'],
        }

    def _query_launch(self, kind, scratch):
        if kind == 'trial':
            return self._preflight_launch(scratch)
        raise PermissionError('qualification_query_kind_unavailable')

    def _assert_trial_owner(self, admission, principal):
        from improvement_trial_admission import TrialAdmission

        ours = (
            type(admission) is TrialAdmission
            and principal is self.principal
            and admission.assets is self.assets
            and admission.store is self.assets.store
            and admission.host.assets is self.assets
            and admission.trials.workspace.root.absolute().is_relative_to(self.root)
        )
        if not ours:
            raise PermissionError(_FOREIGN_OWNER)
        self._assert_native_current()

    def _require_preflight(self):
        self._assert_native_current()
        proof = self._completed_preflight
        valid = (
            type(proof) is QualificationPreflight
            and self._native_parent is not None
            and self._native_parent._qualification_complete
            and proof.run_hash == self.run_hash
            and proof.pin_hash == IM._hash(self._pin)
        )
        if not valid:
            raise PermissionError('qualification_preflight_required')
        return proof

    def _query_binding(self, owner, principal, identifier, *, expected_generation, lease_token):
        from improvement_trials import TrialStore

        self._require_preflight()
        ours = (
            type(owner) is TrialStore
            and owner.assets is self.assets
            and principal is self.principal
        )
        if not ours:
            raise PermissionError(_FOREIGN_OWNER)
        with self.assets.store._Tx(self.assets.store) as connection:
            row, attempt = owner._leased(
                connection, principal, identifier, expected_generation, lease_token, time.time()
            )
            receipt = _parse(attempt['workspace_json'].encode())
            manifest = owner.workspace.validate(receipt)
            request = _parse(row['request_json'].encode())
            baseline5 = (
                manifest['version'] == 5
                and request['engine_config'] == self._pin
                and Path(receipt['path']).is_relative_to(self.root)
            )
            if not baseline5:
                raise PermissionError('qualification_baseline5_required')
            values = {
                'version': 1,
                'domain': 'qualification',
                'supported': False,
                'account_ready': False,
                'run_hash': self.run_hash,
                'preflight_hash': IM._hash(asdict(self._require_preflight())),
                'kind': 'trial',
                'subject_id': identifier,
                'attempt': attempt['attempt'],
                'request_hash': row['request_hash'],
                'workspace_hash': IM._hash(receipt),
                'materialization_hash': IM._hash(manifest),
                'engine_config_hash': IM._hash(self._pin),
            }
        binding = QualificationQueryBinding(
            _BINDING_TOKEN, {**values, 'authority_hash': IM._hash(values)}
        )
        # bind_attempt stays the one atomic place where the query budget is spent.
        link = self.bind_attempt(
            owner,
            principal,
            identifier,
            expected_generation=expected_generation,
            lease_token=lease_token,
            capability_hash=binding.authority_hash,
        )
        slot = (identifier, binding.attempt)
        if slot in self._queries:
            raise PermissionError('qualification_query_already_bound')
        self._queries[slot] = {
            'binding': binding,
            'owner': owner,
            'principal': principal,
            'identifier': identifier,
            'expected_generation': expected_generation,
            'lease_token': lease_token,
            'request': request,
            'receipt': receipt,
            'manifest': manifest,
            'link': link,
            'boundary': None,
            'completion': None,
            'stage': None,
            'cleanup': None,
        }
        self._query_current(binding)
        return binding

    def _query_context(self, binding):
        if type(binding) is not QualificationQueryBinding:
            raise PermissionError('qualification_binding_foreign')
        context = self._queries.get((binding.subject_id, binding.attempt))
        if context is not None and context['binding'] is binding:
            return context
        raise PermissionError('qualification_binding_foreign')

    def _query_current(self, binding, *, connection=None, workspace=True, leased=True):
        from improvement_qualification_records import read_attempt

        self._require_preflight()
        context = self._query_context(binding)
        if connection is None:
            with closing(self.assets.store._conn()) as opened:
                return self._query_current(
                    binding, connection=opened, workspace=workspace, leased=leased
                )
        self._assert_native_current(connection=connection)
        owner = context['owner']
        principal = context['principal']
        identifier = context['identifier']
        row = owner._row(connection, principal.brain_id, identifier)
        if leased:
            _row, _attempt = owner._leased(
                connection,
                principal,
                identifier,
                row['generation'],
                context['lease_token'],
                time.time(),
            )
        request = _parse(row['request_json'].encode())
        if request != context['request'] or row['attempt'] != binding.attempt:
            raise PermissionError(_ATTEMPT_CHANGED)
        owner._current(
            connection, principal.brain_id, request, trial_id=identifier, principal=principal
        )
        owner._native_host.live_guard(principal, request)
        if workspace and owner.workspace.validate(context['receipt']) != context['manifest']:
            raise PermissionError(_MATERIALIZATION_CHANGED)
        stored = read_attempt(
            self.assets,
            principal,
            kind='trial',
            subject_id=identifier,
            attempt=binding.attempt,
            capability_hash=binding.authority_hash,
            connection=connection,
        )
        if stored != context['link']:
            raise PermissionError(_ATTEMPT_CHANGED)
        self._assert_native_current(connection=connection)
        return context

    async def _ensure_preflight(self, drain):
        """Run, or join, the single native preflight; its failure is raised here."""
        if self._completed_preflight is not None:
            return
        if self._preflight_task is None:
            self._preflight_task = asyncio.create_task(self.verify_native())
        outcome, cancelled = await drain(
            asyncio.gather(self._preflight_task, return_exceptions=True)
        )
        if cancelled is not None:
            raise cancelled
        if isinstance(outcome[0], BaseException):
            raise outcome[0]

    async def _release_cancelled_admission(self, admission, admitted, settled_call):
        """After a cancel, reject the admitted trial if nothing has claimed it yet."""
        latest = await settled_call(admission.trials.get, self.principal, admitted.trial_id)
        if latest['status'] != 'reserved':
            return
        await settled_call(
            admission.trials.reject_unclaimed,
            self.principal,
            admitted.trial_id,
            expected_generation=latest['generation'],
            reason='cancelled',
        )

    async def run_trial(self, admission, public_start_request):
        from improvement_trial_runner import TrialRunner, _drain, _settled_call

        self._assert_trial_owner(admission, self.principal)
        task = asyncio.current_task()
        if task in self._host_operations:
            raise PermissionError('qualification_facade_already_owned')
        # Claimed before the first await or reservation.
        self._host_operations[task] = None
        try:
            await self._ensure_preflight(_drain)
            self._require_preflight()
            admit = asyncio.to_thread(
                admission.admit_qualification, self, self.principal, public_start_request
            )
            operation = asyncio.create_task(admit)
            outcome, cancelled = await _drain(asyncio.gather(operation, return_exceptions=True))
            admitted = outcome[0]
            if cancelled is not None:
                if not isinstance(admitted, BaseException):
                    await self._release_cancelled_admission(admission, admitted, _settled_call)
                raise cancelled
            if isinstance(admitted, BaseException):
                raise admitted
            self._host_operations[task] = (admitted.trial_id, 1)
            runner = TrialRunner.for_qualification(self, admission)
            result = await runner.run_qualification(self.principal, admitted.trial_id)
            # Last fence in the returning task, with no await after it.
            self._assert_native_current()
            return result
        finally:
            self._host_operations.pop(task, None)

    async def aclose_queries(self):
        from improvement_trial_runner import _drain

        self.close()
        current = asyncio.current_task()
        others = tuple(task for task in self._host_operations if task is not current)
        if others:
            await _drain(asyncio.gather(*others, return_exceptions=True))
        if self._preflight_task is not None:
            await _drain(asyncio.gather(self._preflight_task, return_exceptions=True))
        await self.aclose_native()
        # Runner and lifetime owners kept from a failed facade may still be alive. Only their
        # known cleanup is retried; admission, settlement and queries never are.
        for key, resource in tuple(self._attempt_resources.items()):
            await resource['runner']._cleanup_qualification_attempt(key)
        from improvement_trial_runner import _settled_call
        from improvement_qualification_results import QualificationQueryResults

        for context in tuple(self._pending_proofs.values()):
            await _settled_call(QualificationQueryResults(self)._save_cleanup_diagnostic, context)

    def _attach_native(self, guardian, boundary):
        from improvement_native_transport import GuardianSessionV2
        from improvement_native_parent import NativeParentBoundary

        self._assert_native_current()
        attachable = (
            type(guardian) is GuardianSessionV2
            and type(boundary) is NativeParentBoundary
            and boundary._qualification is self
            and boundary._guardian is guardian
            and not guardian._used
            and not guardian.closed
            and guardian not in self._owners
            and boundary._owner_state == 'PREPARED'
        )
        if not attachable:
            raise PermissionError('qualification_native_owner_foreign')
        self._owners.add(guardian)
        self._native_boundaries[guardian] = boundary
        guardian._qualification_boundary = boundary
        boundary._owner_state = 'ATTACHED'

    def _detach_native(self, guardian, boundary):
        settled = (
            self._native_boundaries.get(guardian) is boundary
            and guardian in self._owners
            and guardian.closed is True
            and boundary._evidence_settled
        )
        if not settled:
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

        task = asyncio.current_task()
        registered_here = task not in self._host_operations
        if registered_here:
            self._host_operations[task] = _PREFLIGHT_OPERATION
        try:
            boundary = NativeParentBoundary.for_qualification(self)
            result = await boundary.verify_qualification()
            self._assert_native_current()
            self._completed_preflight = result
            return result
        finally:
            if registered_here:
                self._host_operations.pop(task, None)

    async def aclose_native(self):
        self.close()
        last_error = None
        for boundary in tuple(self._native_boundaries.values()):
            try:
                await boundary._close_qualification()
            except BaseException as caught:
                last_error = caught
        if last_error is not None:
            raise last_error

    @staticmethod
    def _stop_owner(owner):
        loop = getattr(owner, '_loop', None)
        if loop is None or not hasattr(owner, '_space') or loop.is_closed():
            return
        # Stop directly on the owner's own loop; from anywhere else, or if that fails with a
        # RuntimeError (no running loop, for one), hand the stop to the owner's loop.
        try:
            if asyncio.get_running_loop() is not loop:
                loop.call_soon_threadsafe(owner._stop)
            else:
                owner._stop()
        except RuntimeError:
            loop.call_soon_threadsafe(owner._stop)

    def close(self):
        self._closed = True
        self._temporary._finalizer.detach()
        for task, operation in tuple(self._host_operations.items()):
            if operation == _PREFLIGHT_OPERATION:
                continue
            loop = task.get_loop()
            if not loop.is_closed() and not task.done():
                loop.call_soon_threadsafe(task.cancel)
        for owner in tuple(self._owners):
            self._stop_owner(owner)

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
        if not self._cleaned:
            self._temporary.cleanup()
            self._cleaned = True
