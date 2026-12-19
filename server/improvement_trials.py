"""Trial records and their leases, stored durably in the shared execution database.

A trial is one isolated run of a case under a pinned bundle. It is reserved (a ledger call is
held for it), claimed by a host under a lease, materialized, prepared, started and in the end
stopped. Each step checks again that everything the request pinned is still current, because the
owner may change the policy, the sources or the targets while a trial is waiting.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
from contextlib import closing

from agent_ledger import CallLedger
import improvement_cases as IC
import improvement_store as IM

TERMINAL = frozenset({'completed', 'failed', 'unknown', 'interrupted', 'cancelled', 'not_run'})
FAILURE_REASONS = frozenset(
    {
        'unsupported_configuration',
        'authority_changed',
        'worker_failed',
        'evidence_failed',
        'telemetry_failed',
        'evaluation_failed',
        'timeout',
        'cancelled',
        'runner_failed',
        'capacity_unavailable',
    }
)

# Fields of a version 1 (original shape) request; the qualification id is optional.
V1_REQUIRED_FIELDS = frozenset(
    {
        'version',
        'pins',
        'case_set_id',
        'case_id',
        'variant',
        'repeat',
        'engine_config',
        'baseline_context_hash',
        'target_generations',
        'deadline_at',
    }
)
V1_OPTIONAL_FIELDS = frozenset({'qualification_id'})

# From version 2 on a request belongs to some lineage: an experiment, a preparation or a view.
LINKED_VERSIONS = (2, 3, 4)

BUSY_STATUSES_SQL = "('running','evaluating')"
ACTIVE_STATUSES_SQL = "('reserved','prepared','running','evaluating')"
TERMINAL_STATUSES_SQL = "('completed','failed','unknown','interrupted','cancelled','not_run')"
ATTEMPT_SQL = 'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND attempt=?'


def _trial_adapter(engine_config):
    """Check an engine config against the Claude adapter schema; no binary is ever started."""
    from improvement_claude import ClaudeTrialAdapter

    ClaudeTrialAdapter(engine_config)


def _lineage_request(value, version):
    """Validate a version 2, 3 or 4 request with the protocol module that owns it."""
    if version == 2:
        from improvement_experiment_protocol import validate_request_v2 as validate
    elif version == 3:
        from improvement_preparation_protocol import validate_preparation_request_v3 as validate
    else:
        from improvement_view_trial_protocol import validate_request_v4 as validate
    checked = validate(value)
    # These versions carry the real adapter schema, never a query or the version 1 projection.
    _trial_adapter(checked['engine_config'])
    return checked


def _check_execution_identity(checked):
    import turn_context

    probe = {
        'experiment_id': checked['pins']['experiment_id'],
        'trial_id': 'pending',
        'case_id': checked['case_id'],
        'variant': checked['variant'],
        'repeat': checked['repeat'],
        'attempt': 1,
        'execution_id': 'improvement_trial:pending',
        'role': 'solver',
        'purpose': 'improve_probe',
        'learning_origin': 'trial',
    }
    if turn_context.execution_metadata(probe) is None:
        raise ValueError('invalid_trial_execution_identity')


def _v1_request(value):
    """Validate a version 1 request, the original trial shape."""
    checked = IC._frozen(value)
    IC._fields(checked, V1_REQUIRED_FIELDS, V1_OPTIONAL_FIELDS)
    repeat = checked['repeat']
    shaped = (
        type(checked['version']) is int
        and checked['version'] == 1
        and checked['variant'] in {'baseline', 'candidate'}
        and type(repeat) is int
        and 1 <= repeat <= 1_000_000
    )
    if not shaped:
        raise ValueError('invalid_trial_request')
    for field in ('case_set_id', 'case_id'):
        if not (isinstance(checked[field], str) and IC._ID.fullmatch(checked[field])):
            raise ValueError('invalid_trial_identity')
    IC.CaseStore._pin_shape(checked['pins'])
    _check_execution_identity(checked)
    IC._digest(checked['baseline_context_hash'])
    engine = checked['engine_config']
    _trial_adapter(engine)
    if engine['provider'] != 'anthropic-cli' or engine['engine_id'] != 'claude-sdk':
        raise ValueError('unsupported_trial_configuration')
    if checked['pins']['engine_config_hash'] != IM._hash(engine):
        raise IM.ConflictError('trial_configuration_drift')
    targets = checked['target_generations']
    if not isinstance(targets, dict) or not targets:
        raise ValueError('invalid_trial_target_generations')
    for name, wanted in targets.items():
        if not isinstance(name, str) or type(wanted) is not int or wanted < 1:
            raise ValueError('invalid_trial_target_generations')
    deadline = checked['deadline_at']
    if not (type(deadline) in (int, float) and math.isfinite(deadline) and deadline > 0):
        raise ValueError('invalid_trial_deadline')
    return checked


def _request(value):
    """The validated, frozen form of a trial request of any supported version."""
    version = value.get('version') if type(value) is dict else None
    if type(version) is int and version in LINKED_VERSIONS:
        return _lineage_request(value, version)
    return _v1_request(value)


def _logical_key(checked):
    """The identity under which a repeated reservation finds the trial reserved before."""
    # The version 1 key is built for every request (all versions carry its fields); newer
    # versions then replace it with the key of their own protocol.
    v1_key = IM._hash(
        [
            checked['pins']['experiment_id'],
            checked['variant'],
            checked['case_set_id'],
            checked['case_id'],
            checked['repeat'],
        ]
    )
    version = checked['version']
    if version == 2:
        from improvement_experiment_protocol import logical_key_v2

        return logical_key_v2(checked)
    if version == 3:
        from improvement_preparation_protocol import logical_key_v3

        return logical_key_v3(checked)
    if version == 4:
        from improvement_view_trial_protocol import logical_key_v4

        return logical_key_v4(checked)
    return v1_key


def _require_lease_length(lease_seconds):
    if not (type(lease_seconds) in (int, float) and 1 <= lease_seconds <= 3600):
        raise ValueError('invalid_trial_lease')


def _require_reason(reason):
    if not (isinstance(reason, str) and reason in FAILURE_REASONS):
        raise ValueError('invalid_trial_failure_reason')


def _clock(now):
    """The caller's fixed time when it gave one, otherwise the wall clock."""
    return time.time() if now is None else now


def _fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


class TrialStore:
    def __init__(self, improvement_store, *, native_host=None):
        from improvement_sandbox import TrialWorkspace

        self.assets = improvement_store
        self.store = improvement_store.store
        self.blobs = improvement_store.blobs
        self.cases = IC.CaseStore(improvement_store)
        self.ledger = CallLedger(self.store)
        self.workspace = TrialWorkspace(self.blobs.root.parent / 'trials')
        self._views = None
        if native_host is not None:
            from improvement_trial_host import HostContextStore

            usable = (
                type(native_host) is HostContextStore
                and native_host.assets is self.assets
                and native_host.store is self.store
            )
            if not usable:
                raise TypeError('concrete_same_store_native_host_required')
        self._native_host = native_host

    def bind_views(self, views):
        from improvement_views import EffectiveViews, _retired

        usable = (
            type(views) is EffectiveViews
            and views.assets is self.assets
            and views.store is self.store
            and views.plans.admission.trials.workspace.root == self.workspace.root
        )
        if not usable:
            raise TypeError('concrete_same_store_views_required')
        earlier = self._views
        if earlier is not None and earlier is not views and not _retired(earlier):
            raise IM.ConflictError('view_resolver_already_bound')
        self._views = views

    # ----- small helpers -----

    def _reader(self):
        """A short read connection that closes itself."""
        return closing(self.store._conn())

    def _writer(self):
        """The store's single write transaction."""
        return self.store._Tx(self.store)

    @staticmethod
    def _row(db, brain_id, trial_id):
        found = db.execute(
            'SELECT * FROM improvement_trials WHERE id=? AND brain_id=?', (trial_id, brain_id)
        ).fetchone()
        if not found:
            raise PermissionError('trial_record_unavailable')
        return found

    @staticmethod
    def _attempt_row(db, trial_id, number):
        return db.execute(ATTEMPT_SQL, (trial_id, number)).fetchone()

    @staticmethod
    def _public(db, trial):
        history = db.execute(
            'SELECT attempt,status,call_id,engine_at,failure_reason,created_at,updated_at '
            'FROM improvement_trial_attempts WHERE trial_id=? ORDER BY attempt',
            (trial['id'],),
        )
        return {
            'trial_id': trial['id'],
            'brain_id': trial['brain_id'],
            'status': trial['status'],
            'generation': trial['generation'],
            'attempt': trial['attempt'],
            'request': json.loads(trial['request_json']),
            'attempts': [dict(entry) for entry in history],
        }

    def _reread(self, db, brain_id, trial_id):
        """The public form of the trial as it is stored right now."""
        return self._public(db, self._row(db, brain_id, trial_id))

    @staticmethod
    def _move_to(db, trial_id, status, at):
        db.execute(
            'UPDATE improvement_trials SET status=?,generation=generation+1,updated_at=? WHERE id=?',
            (status, at, trial_id),
        )

    # ----- is the request still current? -----

    def _view_of(self, db, brain_id, checked, owner, trial_id, allow_unlinked):
        from improvement_trial_records import _brain

        if self._views is None:
            raise PermissionError('view_resolver_unavailable')
        if _brain(owner) != brain_id:
            raise PermissionError('view_principal_unavailable')
        resolved, _ = self._views.resolve_request(
            owner, checked, connection=db, require_link=not allow_unlinked, trial_id=trial_id
        )
        return resolved

    def _check_preparation(self, db, brain_id, checked, trial_id, allow_unlinked):
        from improvement_preparation_lineage import load_preparation_lineage

        load_preparation_lineage(
            db,
            brain_id,
            checked,
            blobs=self.blobs,
            current=True,
            require_link=not allow_unlinked,
            trial_id=trial_id,
        )

    def _check_experiment(self, db, brain_id, checked, trial_id, allow_unlinked):
        from improvement_experiment_lineage import load_lineage
        from improvement_experiment_qualification import require_tuning_families

        require_tuning_families(db, brain_id, checked['case_set_id'])
        if checked['variant'] == 'candidate':
            raise PermissionError('experiment_candidate_execution_unavailable')
        lineage = load_lineage(
            db,
            brain_id,
            checked,
            blobs=self.blobs,
            current=True,
            require_link=not allow_unlinked,
            trial_id=trial_id,
        )
        if lineage['comparison']['kind'] != 'tuning' or checked.get('qualification_id'):
            raise PermissionError('experiment_final_execution_unavailable')

    def _check_sources(self, db, brain_id, checked):
        """Policy, case set, contract and snapshots must still match the pins. Gives the case."""
        pins = checked['pins']
        self.cases._enabled(db, brain_id)
        if IM.ImprovementStore._policy(db, brain_id)['version'] != pins['policy_version']:
            raise IM.ConflictError('stale_trial_policy')
        case_set_id = checked['case_set_id']
        case_set = self.cases._row(db, 'improvement_case_sets', brain_id, case_set_id)
        if case_set['manifest_hash'] != pins['case_set_hash']:
            raise IM.ConflictError('stale_trial_case_set')
        has_contract = db.execute(
            'SELECT 1 FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?',
            (brain_id, pins['contract_hash']),
        ).fetchone()
        if not has_contract:
            raise PermissionError('trial_record_unavailable')
        case = self.cases._case(db, brain_id, case_set_id, checked['case_id'])
        for snapshot_id in case['snapshot_ids']:
            snapshot = self.cases._row(db, 'improvement_snapshots', brain_id, snapshot_id)
            if snapshot['status'] != 'sufficient':
                raise IM.ConflictError('stale_trial_source')
            if json.loads(snapshot['manifest_json'])['grant_hash'] != pins['grant_hash']:
                raise IM.ConflictError('stale_trial_source')
        return case

    @staticmethod
    def _pinned_bundle(db, brain_id, checked, lineage_bound):
        """Both pinned bundles must be installed; gives the manifest of the one this variant uses.

        For lineage-bound requests the candidate pin is a typed A envelope pin, so it is never
        looked up as an installed bundle (and nothing is given for a candidate run)."""
        pins = checked['pins']
        pairs = [('baseline', 'base_bundle_hash')]
        if not lineage_bound:
            pairs.append(('candidate', 'candidate_bundle_hash'))
        in_use = None
        for variant, pin in pairs:
            installed = db.execute(
                'SELECT * FROM improvement_bundles WHERE brain_id=? AND manifest_hash=?',
                (brain_id, pins[pin]),
            ).fetchone()
            if not installed:
                raise PermissionError('trial_record_unavailable')
            if checked['variant'] == variant:
                in_use = json.loads(installed['manifest_json'])
        return in_use

    @staticmethod
    def _check_targets(db, brain_id, wanted, expected_ids):
        if set(wanted) != expected_ids:
            raise IM.ConflictError('stale_trial_targets')
        for target_id, generation in wanted.items():
            live = IM.ImprovementStore._target(db, brain_id, target_id)
            if live['status'] != 'live' or live['generation'] != generation:
                raise IM.ConflictError('stale_trial_target')

    def _check_qualification(self, db, brain_id, checked, case):
        claim_id = checked.get('qualification_id')
        if case['split'] != 'qualification':
            if claim_id:
                raise ValueError('unexpected_qualification_claim')
            return
        claim = self.cases._row(db, 'improvement_qualification', brain_id, claim_id)
        if claim['case_set_id'] != checked['case_set_id']:
            raise IM.ConflictError('stale_qualification_pin')
        if claim['pins_hash'] != IM._hash(checked['pins']):
            raise IM.ConflictError('stale_qualification_pin')

    def _current(
        self, db, brain_id, checked, *, trial_id=None, allow_unlinked=False, principal=None
    ):
        """Raise unless everything the request pinned is still current; gives the case."""
        from improvement_experiment_lineage import require_experiment_version

        require_experiment_version(db, brain_id, checked)
        version = checked.get('version')
        resolved_view = None
        if version == 4:
            resolved_view = self._view_of(
                db, brain_id, checked, principal, trial_id, allow_unlinked
            )
        elif version == 3:
            self._check_preparation(db, brain_id, checked, trial_id, allow_unlinked)
        elif version == 2:
            self._check_experiment(db, brain_id, checked, trial_id, allow_unlinked)
        case = self._check_sources(db, brain_id, checked)
        bundle = self._pinned_bundle(db, brain_id, checked, version in LINKED_VERSIONS)
        if version == 4:
            expected_ids = {resolved_view.manifest['target']['target_id']}
        else:
            expected_ids = {asset['target_id'] for asset in bundle}
        self._check_targets(db, brain_id, checked['target_generations'], expected_ids)
        self._check_qualification(db, brain_id, checked, case)
        return case

    # ----- reserving -----

    def get(self, principal, identifier):
        brain_id = IM._brain(principal)
        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_record_unavailable')
        with self._reader() as db:
            return self._reread(db, brain_id, identifier)

    def reserve(self, principal, request, *, event_key):
        IM._brain(principal)
        checked = _request(request)
        IM.ensure(self.store)
        with self._writer() as db:
            return self._reserve_in(db, principal, checked, event_key=event_key)

    @staticmethod
    def _link(db, brain_id, checked, trial_id, request_hash, at):
        """Record the experiment, preparation or view a fresh trial belongs to."""
        experiment_id = checked['pins']['experiment_id']
        version = checked['version']
        if version == 3:
            prep = checked['preparation']
            db.execute(
                'INSERT INTO improvement_preparation_trial_links VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    prep['preparation_id'],
                    brain_id,
                    experiment_id,
                    prep['cell_position'],
                    trial_id,
                    request_hash,
                    checked['case_id'],
                    checked['repeat'],
                    at,
                ),
            )
            return
        cell = checked['lineage']
        shared = (
            cell['comparison_id'],
            brain_id,
            experiment_id,
            cell['cell_position'],
            trial_id,
            request_hash,
            cell['pair_id'],
            checked['case_id'],
            checked['repeat'],
            checked['variant'],
        )
        if version == 2:
            db.execute(
                'INSERT INTO improvement_experiment_trial_links VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (*shared, at),
            )
            return
        bound_view = checked['view']
        db.execute(
            'INSERT INTO improvement_view_trial_links VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                *shared,
                bound_view['view_id'],
                bound_view['view_hash'],
                bound_view['binding_hash'],
                at,
            ),
        )

    def _insert_trial(self, db, owner, brain_id, checked, logical):
        """Write a brand new trial with its first attempt and held ledger call; gives its id."""
        at = time.time()
        if checked['deadline_at'] <= at:
            raise ValueError('trial_deadline_expired')
        trial_id = f'it_{secrets.token_hex(12)}'
        request_hash = IM._hash(checked)
        db.execute(
            'INSERT INTO improvement_trials VALUES(?,?,?,?,?,?,?,?,?,?)',
            (
                trial_id,
                brain_id,
                logical,
                request_hash,
                IM._json(checked),
                'reserved',
                1,
                1,
                at,
                at,
            ),
        )
        call_id = self.ledger.reserve(
            purpose='improve_probe',
            reason_ref=f'improvement_trial:{trial_id}:attempt:1',
            brain_id=brain_id,
            context_ref=f"improvement:{checked['pins']['experiment_id']}",
            obligation=True,
            mirror_ref=f'improvement_trial:{trial_id}',
            attempt=1,
            now=at,
            c=db,
        )
        if call_id is None:
            raise IM.ConflictError('trial_call_capacity_unavailable')
        db.execute(
            'INSERT INTO improvement_trial_attempts'
            '(trial_id,brain_id,attempt,status,call_id,created_at,updated_at) '
            "VALUES(?,?,1,'reserved',?,?,?)",
            (trial_id, brain_id, call_id, at, at),
        )
        if checked['version'] in LINKED_VERSIONS:
            self._link(db, brain_id, checked, trial_id, request_hash, at)
            self._current(db, brain_id, checked, trial_id=trial_id, principal=owner)
        return trial_id

    def _reserve_in(self, db, principal, request, *, event_key):
        self.cases._own_transaction(db)
        brain_id = IM._brain(principal)
        checked = _request(request)
        logical = _logical_key(checked)
        earlier = self.assets._replay(db, brain_id, event_key, 'trial_reserve', checked)
        if earlier is not None:
            return earlier
        linked = checked['version'] in LINKED_VERSIONS
        self._current(db, brain_id, checked, allow_unlinked=linked, principal=principal)
        existing = db.execute(
            'SELECT * FROM improvement_trials WHERE brain_id=? AND logical_key=?',
            (brain_id, logical),
        ).fetchone()
        if not existing:
            trial_id = self._insert_trial(db, principal, brain_id, checked, logical)
            reserved = self._reread(db, brain_id, trial_id)
        else:
            if existing['request_hash'] != IM._hash(checked):
                raise IM.ConflictError('trial_identity_conflict')
            if linked:
                self._current(db, brain_id, checked, trial_id=existing['id'], principal=principal)
            reserved = self._public(db, existing)
        self.assets._event(db, principal, event_key, 'trial_reserve', checked, reserved)
        return reserved

    # ----- leases -----

    def claim(self, principal, identifier, *, expected_generation, now=None, lease_seconds=60):
        brain_id = IM._brain(principal)
        _require_lease_length(lease_seconds)
        with self._writer() as db:
            trial = self._row(db, brain_id, identifier)
            checked = json.loads(trial['request_json'])
            self._current(db, brain_id, checked, trial_id=trial['id'], principal=principal)
            at = _clock(now)
            current_attempt = self._attempt_row(db, identifier, trial['attempt'])
            free = (
                type(expected_generation) is int
                and trial['generation'] == expected_generation
                and trial['status'] == 'reserved'
                and not current_attempt['lease_token']
                and checked['deadline_at'] > at
            )
            if not free:
                raise IM.ConflictError('trial_claim_stale')
            lease_token = secrets.token_urlsafe(32)
            lease_until = min(at + lease_seconds, checked['deadline_at'])
            db.execute(
                'UPDATE improvement_trial_attempts '
                'SET lease_token=?,lease_until=?,writer_hash=?,updated_at=? '
                'WHERE trial_id=? AND attempt=?',
                (
                    lease_token,
                    lease_until,
                    _fingerprint(lease_token),
                    at,
                    identifier,
                    trial['attempt'],
                ),
            )
            db.execute(
                'UPDATE improvement_trials SET generation=generation+1,updated_at=? WHERE id=?',
                (at, identifier),
            )
            claimed = self._reread(db, brain_id, identifier)
            claimed['lease_token'] = lease_token
            return claimed

    def _leased(self, db, principal, identifier, expected_generation, lease_token, now):
        """The trial row and its attempt, as long as the caller still holds a live lease."""
        trial = self._row(db, IM._brain(principal), identifier)
        current_attempt = self._attempt_row(db, identifier, trial['attempt'])
        expiry = current_attempt['lease_until']
        held = (
            type(expected_generation) is int
            and trial['generation'] == expected_generation
            and trial['status'] not in TERMINAL
            and bool(lease_token)
            and current_attempt['lease_token'] == lease_token
            and expiry is not None
            and expiry > now
        )
        if not held:
            raise IM.ConflictError('trial_lease_stale')
        return trial, current_attempt

    def heartbeat(
        self, principal, identifier, *, expected_generation, lease_token, now=None, lease_seconds=60
    ):
        _require_lease_length(lease_seconds)
        with self._writer() as db:
            lease = (db, principal, identifier, expected_generation, lease_token)
            trial, _ = self._leased(*lease, _clock(now))
            checked = json.loads(trial['request_json'])
            self._current(db, trial['brain_id'], checked, trial_id=trial['id'], principal=principal)
            # The currency checks take time: read the clock again and recheck the lease.
            seen_at = _clock(now)
            self._leased(*lease, seen_at)
            lease_until = min(seen_at + lease_seconds, checked['deadline_at'])
            db.execute(
                'UPDATE improvement_trial_attempts SET lease_until=?,updated_at=? '
                'WHERE trial_id=? AND attempt=?',
                (lease_until, seen_at, identifier, trial['attempt']),
            )
            return {
                'trial_id': identifier,
                'generation': trial['generation'],
                'lease_until': lease_until,
            }

    # ----- work handed to companion modules -----

    def _evidence(self):
        from improvement_trial_evidence import TrialEvidence

        return TrialEvidence(self)

    def _products(self):
        from improvement_trial_products import TrialProducts

        return TrialProducts(self)

    def _results(self):
        from improvement_trial_results import TrialResults

        return TrialResults(self)

    def append_observation(self, principal, identifier, packet, **options):
        return self._evidence().append(principal, identifier, packet, **options)

    def read_observation(self, principal, identifier, attempt, sequence):
        return self._evidence().read(principal, identifier, attempt, sequence)

    def stage_evaluation(self, principal, identifier, **options):
        return self._products().stage(principal, identifier, **options)

    def read_artifact(self, principal, identifier, attempt):
        return self._products().artifact(principal, identifier, attempt)

    def read_receipt(self, principal, identifier, attempt):
        return self._products().receipt(principal, identifier, attempt)

    def finish(self, principal, identifier, **options):
        return self._results().finish(principal, identifier, **options)

    def read_result(self, principal, identifier, attempt, **options):
        return self._results().read(principal, identifier, attempt, **options)

    def reevaluate(self, principal, identifier, attempt, **options):
        return self._results().reevaluate(principal, identifier, attempt, **options)

    def record_owner_decision(
        self, principal, identifier, attempt, criterion_id, verdict, **options
    ):
        from improvement_trial_decisions import OwnerDecisionStore

        decisions = OwnerDecisionStore(self)
        return decisions.record(principal, identifier, attempt, criterion_id, verdict, **options)

    def finish_qualification(
        self, session, principal, identifier, *, expected_generation, lease_token, evidence
    ):
        from improvement_native_protocol import _parse
        from improvement_qualification_results import (
            _EVIDENCE,
            _StagedEvidence,
            _authenticate,
            _key,
        )
        from improvement_qualification_session import QualificationSession

        staged_here = (
            type(session) is QualificationSession
            and type(evidence) is _StagedEvidence
            and evidence.session is session
        )
        context = evidence.context if staged_here else None
        staged_here = (
            staged_here
            and context['stage'] is evidence
            and context['owner'] is self
            and principal is session.principal
            and context['identifier'] == identifier
            and context['lease_token'] == lease_token
        )
        if not staged_here:
            raise PermissionError('qualification_staged_evidence_foreign')
        parsed = _parse(evidence.raw)
        query_binding = context['binding']
        with self._writer() as db:
            lease = (db, principal, identifier, expected_generation, lease_token)
            session._query_current(query_binding, connection=db)
            trial, current_attempt = self._leased(*lease, time.time())
            if trial['status'] != 'running' or current_attempt['engine_at'] is None:
                raise IM.ConflictError('qualification_settlement_stale')
            _authenticate(self.assets, principal, db, parsed, terminal=False)
            identity = parsed['identity']
            self.assets._event(
                db,
                principal,
                _key(_EVIDENCE, identity),
                _EVIDENCE,
                identity,
                _parse(evidence.envelope),
            )
            # Settle only while the session, the evidence and the lease all still hold.
            session._query_current(query_binding, connection=db)
            _authenticate(self.assets, principal, db, parsed, terminal=False)
            at = time.time()
            self._leased(*lease, at)
            outcome = parsed['execution_status']
            call_status = 'error' if outcome == 'failed' else 'ok'
            call_id = current_attempt['call_id']
            if not self.ledger._settle_in(db, call_id, call_status, None, None, None, at):
                raise IM.ConflictError('trial_call_state_stale')
            db.execute(
                'UPDATE improvement_trial_attempts '
                'SET status=?,lease_token=NULL,lease_until=NULL,updated_at=? '
                'WHERE trial_id=? AND attempt=? AND lease_token=?',
                (outcome, at, identifier, query_binding.attempt, lease_token),
            )
            db.execute(
                'UPDATE improvement_trials SET status=?,generation=generation+1,updated_at=? '
                'WHERE id=? AND generation=?',
                (outcome, at, identifier, expected_generation),
            )
            session._assert_native_current(connection=db)
            return self._reread(db, principal.brain_id, identifier)

    # ----- building the solver input -----

    def _observe_native(self, db, owner, checked):
        """Bind the native host to the request, observe its snapshot, then bind again."""
        host = self._native_host
        _, binding = host._bound(db, owner, checked)
        host._snapshot_observe(owner, binding)
        host._bound(db, owner, checked)

    def _bundle_assets(self, db, brain_id, bundle_hash):
        """Every asset of a pinned bundle with its canonical path and decoded content."""
        manifest_json = db.execute(
            'SELECT manifest_json FROM improvement_bundles WHERE brain_id=? AND manifest_hash=?',
            (brain_id, bundle_hash),
        ).fetchone()[0]
        collected = []
        for entry in json.loads(manifest_json):
            revision = db.execute(
                'SELECT * FROM improvement_revisions WHERE id=? AND brain_id=?',
                (entry['id'], brain_id),
            ).fetchone()
            content_hash = revision['content_hash']
            collected.append(
                {
                    'id': entry['id'],
                    'path': json.loads(revision['manifest_json'])['canonical_ref'],
                    'hash': content_hash,
                    'content': self.blobs.read(brain_id, content_hash).decode('utf-8'),
                }
            )
        return collected

    def _materialization(self, db, trial, baseline_context, *, principal=None):
        checked = json.loads(trial['request_json'])
        if checked.get('version') == 4:
            from improvement_view_materialization import materialize_view

            return materialize_view(self, db, trial, baseline_context, principal)
        from improvement_native_formats import input_version
        from improvement_sandbox import _manifest

        input_format = input_version(checked['engine_config'], 'baseline')
        native = input_format == 5
        if native:
            if checked['variant'] != 'baseline':
                raise ValueError('native_unpaired_candidate_unsupported')
            if self._native_host is None:
                raise PermissionError('trial_native_host_unbound')
            self._observe_native(db, principal, checked)
        if IM._hash(baseline_context) != checked['baseline_context_hash']:
            raise IM.ConflictError('trial_context_drift')
        brain_id = trial['brain_id']
        case = self._current(db, brain_id, checked, trial_id=trial['id'], principal=principal)
        pins = checked['pins']
        if checked['variant'] == 'baseline':
            bundle_hash = pins['base_bundle_hash']
        else:
            bundle_hash = pins['candidate_bundle_hash']
        contract_json = db.execute(
            'SELECT contract_json FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?',
            (brain_id, pins['contract_hash']),
        ).fetchone()[0]
        public_contract = IC.public_contract(json.loads(contract_json))
        held_out = case['split'] == 'qualification'
        manifest = _manifest(
            {
                'version': input_format,
                'brain_id': brain_id,
                'bundle_hash': bundle_hash,
                'engine_config_hash': pins['engine_config_hash'],
                'contract_hash': pins['contract_hash'],
                'grant_hash': pins['grant_hash'],
                'baseline_context': baseline_context,
                'public_contract': {
                    'content': public_contract,
                    'hash': IM._hash(public_contract),
                },
                'assets': self._bundle_assets(db, brain_id, bundle_hash),
                'case': self.cases._solver(db, brain_id, case),
                'learning_origin': 'qualification' if held_out else 'trial',
            }
        )
        if native:
            # The decrypted solver input can race a real edit by the principal or of a source; the
            # caller commits the exposure only after this second, fresh check.
            self._observe_native(db, principal, checked)
            self._current(db, brain_id, checked, trial_id=trial['id'], principal=principal)
        return manifest

    def _consume_claim(self, db, owner, trial, checked, at):
        """Mark the qualification holdout of this request as consumed."""
        if checked.get('version') == 4:
            from improvement_view_qualification import ViewQualification

            views = self._views
            ViewQualification(views.plans, views).consume_in(db, owner, checked)
            return
        # A bare legacy pin may not consume a holdout that B later owns.
        from improvement_experiment_qualification import require_legacy_qualification

        brain_id = trial['brain_id']
        require_legacy_qualification(db, brain_id, checked['case_set_id'], checked['pins'])
        db.execute(
            "UPDATE improvement_qualification SET status='consumed',consumed_at=? "
            "WHERE id=? AND brain_id=? AND status='reserved'",
            (at, checked['qualification_id'], brain_id),
        )

    def _record_exposures(self, db, trial, checked, at):
        """Note each family of the case as seen; a qualification family needs a consumed claim."""
        brain_id = trial['brain_id']
        case_set_id = checked['case_set_id']
        case = self.cases._case(db, brain_id, case_set_id, checked['case_id'])
        for fingerprint in case['fingerprints']:
            held_out = db.execute(
                'SELECT 1 FROM improvement_case_families WHERE brain_id=? '
                "AND fingerprint=? AND split='qualification' LIMIT 1",
                (brain_id, fingerprint),
            ).fetchone()
            claim = db.execute(
                'SELECT q.status FROM improvement_qualification_claims c '
                'JOIN improvement_qualification q ON q.id=c.reservation_id AND q.brain_id=c.brain_id '
                'WHERE c.brain_id=? AND c.fingerprint=?',
                (brain_id, fingerprint),
            ).fetchone()
            if held_out and not (claim and claim['status'] == 'consumed'):
                raise IM.ConflictError('qualification_exposure_denied')
            db.execute(
                'INSERT OR IGNORE INTO improvement_case_exposures VALUES(?,?,?,?)',
                (brain_id, fingerprint, case_set_id, at),
            )

    def materialize(
        self, principal, identifier, *, expected_generation, lease_token, baseline_context
    ):
        frozen_context = IC._frozen(baseline_context)
        with self._writer() as db:
            lease = (db, principal, identifier, expected_generation, lease_token)
            trial, _ = self._leased(*lease, time.time())
            if trial['status'] != 'reserved':
                raise IM.ConflictError('trial_materialization_stale')
            # Every public byte is checked before a holdout is consumed or any input handed out.
            built = self._materialization(db, trial, frozen_context, principal=principal)
            at = time.time()
            self._leased(*lease, at)
            checked = json.loads(trial['request_json'])
            if checked.get('qualification_id'):
                self._consume_claim(db, principal, trial, checked, at)
            else:
                self._record_exposures(db, trial, checked, at)
            db.execute(
                'UPDATE improvement_trial_attempts SET materialization_hash=?,updated_at=? '
                'WHERE trial_id=? AND attempt=?',
                (IM._hash(built), at, identifier, trial['attempt']),
            )
            return built

    def prepared(self, principal, identifier, *, expected_generation, lease_token, receipt):
        frozen_receipt = IC._frozen(receipt)
        built = self.workspace.validate(frozen_receipt)
        with self._writer() as db:
            lease = (db, principal, identifier, expected_generation, lease_token)
            trial, current_attempt = self._leased(*lease, time.time())
            matches = (
                trial['status'] == 'reserved'
                and frozen_receipt['trial_id'] == identifier
                and frozen_receipt['attempt'] == trial['attempt']
            )
            if not matches:
                raise IM.ConflictError('trial_preparation_stale')
            built_hash = IM._hash(built)
            if current_attempt['materialization_hash'] != built_hash:
                raise IM.ConflictError('trial_exposure_not_committed')
            rebuilt = self._materialization(
                db, trial, built['baseline_context'], principal=principal
            )
            if IM._hash(rebuilt) != built_hash:
                raise IM.ConflictError('trial_materialization_drift')
            checked = json.loads(trial['request_json'])
            claim_id = checked.get('qualification_id')
            if claim_id:
                claim = self.cases._row(
                    db, 'improvement_qualification', trial['brain_id'], claim_id
                )
                if claim['status'] != 'consumed':
                    raise IM.ConflictError('qualification_not_consumed')
            at = time.time()
            self._leased(*lease, at)
            db.execute(
                "UPDATE improvement_trial_attempts SET status='prepared',workspace_json=?,"
                'updated_at=? WHERE trial_id=? AND attempt=?',
                (IM._json(frozen_receipt), at, identifier, trial['attempt']),
            )
            self._move_to(db, identifier, 'prepared', at)
            return self._reread(db, trial['brain_id'], identifier)

    def start_engine(self, principal, identifier, *, expected_generation, lease_token, now=None):
        with self._writer() as db:
            lease = (db, principal, identifier, expected_generation, lease_token)
            trial, current_attempt = self._leased(*lease, _clock(now))
            if trial['status'] != 'prepared':
                raise IM.ConflictError('trial_not_prepared')
            brain_id = trial['brain_id']
            checked = json.loads(trial['request_json'])
            self._current(db, brain_id, checked, trial_id=trial['id'], principal=principal)
            engine = checked['engine_config']
            started_at = _clock(now)
            self._leased(*lease, started_at)
            # A brain runs (or evaluates) one trial at a time.
            other_running = db.execute(
                'SELECT 1 FROM improvement_trials WHERE brain_id=? AND id<>? '
                f'AND status IN {BUSY_STATUSES_SQL} LIMIT 1',
                (brain_id, identifier),
            ).fetchone()
            if other_running:
                raise IM.ConflictError('trial_brain_capacity_unavailable')
            call_id = current_attempt['call_id']
            provider, model = engine['provider'], engine['model']
            if not self.ledger._mark_engine_in(db, call_id, provider, model, started_at):
                raise IM.ConflictError('trial_engine_marker_stale')
            db.execute(
                "UPDATE improvement_trial_attempts SET status='running',engine_at=?,updated_at=? "
                'WHERE trial_id=? AND attempt=?',
                (started_at, started_at, identifier, trial['attempt']),
            )
            self._move_to(db, identifier, 'running', started_at)
            return self._reread(db, brain_id, identifier)

    # ----- stopping -----

    def _stop(self, db, trial, status, now, reason=None):
        """Close the current attempt: refund a call that never reached the engine, otherwise
        settle it as interrupted."""
        call_id = self._attempt_row(db, trial['id'], trial['attempt'])['call_id']
        call = db.execute('SELECT * FROM agent_calls WHERE id=?', (call_id,)).fetchone()
        if call['engine_at'] is not None:
            self.ledger._settle_in(db, call['id'], 'interrupted', None, None, None, now)
        elif not self.ledger._refund_in(db, call['id'], now):
            raise IM.ConflictError('trial_call_state_stale')
        db.execute(
            'UPDATE improvement_trial_attempts '
            'SET status=?,lease_token=NULL,lease_until=NULL,failure_reason=?,updated_at=? '
            'WHERE trial_id=? AND attempt=?',
            (status, reason, now, trial['id'], trial['attempt']),
        )
        self._move_to(db, trial['id'], status, now)
        return self._reread(db, trial['brain_id'], trial['id'])

    def _log_stop(self, db, owner, kind, trial_id, number, reason, outcome):
        """Record an abort or a reject as an event keyed by the trial attempt."""
        label = 'abort' if kind == 'trial_abort' else 'reject'
        self.assets._event(
            db,
            owner,
            f'trial-{label}:{trial_id}:{number}',
            kind,
            {'trial_id': trial_id, 'attempt': number, 'reason': reason},
            outcome,
        )

    def abort(self, principal, identifier, *, expected_generation, lease_token, reason):
        """End the host's own attempt without a retry, even after its lease has expired."""
        brain_id = IM._brain(principal)
        _require_reason(reason)
        if not (isinstance(lease_token, str) and 1 <= len(lease_token) <= 256):
            raise IM.ConflictError('trial_abort_writer_unbound')
        with self._writer() as db:
            trial = self._row(db, brain_id, identifier)
            current_attempt = self._attempt_row(db, identifier, trial['attempt'])
            # The writer hash proves who owns the attempt; the lease itself may have run out.
            recorded = current_attempt['writer_hash']
            if not recorded or not secrets.compare_digest(_fingerprint(lease_token), recorded):
                raise IM.ConflictError('trial_abort_writer_unbound')
            if trial['status'] in TERMINAL:
                outcome = self._public(db, trial)
            else:
                still_owned = (
                    type(expected_generation) is int
                    and trial['generation'] == expected_generation
                    and current_attempt['lease_token'] == lease_token
                )
                if not still_owned:
                    raise IM.ConflictError('trial_abort_stale')
                reached = current_attempt['engine_at'] is not None
                ended_as = 'unknown' if reached else 'not_run'
                outcome = self._stop(db, trial, ended_as, time.time(), reason)
                number = trial['attempt']
                self._log_stop(db, principal, 'trial_abort', identifier, number, reason, outcome)
        self.cleanup_terminal(principal, identifier)
        return outcome

    def reject_unclaimed(self, principal, identifier, *, expected_generation, reason):
        """Give back a stale reservation, but only when no host ever took its lease."""
        brain_id = IM._brain(principal)
        _require_reason(reason)
        with self._writer() as db:
            trial = self._row(db, brain_id, identifier)
            if trial['status'] in TERMINAL:
                return self._public(db, trial)
            current_attempt = self._attempt_row(db, identifier, trial['attempt'])
            untouched = (
                type(expected_generation) is int
                and trial['generation'] == expected_generation
                and trial['status'] == 'reserved'
                and current_attempt['status'] == 'reserved'
                and current_attempt['lease_token'] is None
                and current_attempt['writer_hash'] is None
                and current_attempt['engine_at'] is None
            )
            if not untouched:
                raise IM.ConflictError('trial_reservation_owned')
            outcome = self._stop(db, trial, 'not_run', time.time(), reason)
            number = trial['attempt']
            self._log_stop(db, principal, 'trial_reject', identifier, number, reason, outcome)
            return outcome

    def cancel(self, principal, identifier, *, expected_generation, event_key):
        brain_id = IM._brain(principal)
        payload = {'trial_id': identifier, 'expected_generation': expected_generation}
        with self._writer() as db:
            outcome = self.assets._replay(db, brain_id, event_key, 'trial_cancel', payload)
            if outcome is None:
                trial = self._row(db, brain_id, identifier)
                stoppable = (
                    type(expected_generation) is int
                    and trial['generation'] == expected_generation
                    and trial['status'] not in TERMINAL
                )
                if not stoppable:
                    raise IM.ConflictError('trial_cancel_stale')
                outcome = self._stop(db, trial, 'cancelled', time.time())
                self.assets._event(db, principal, event_key, 'trial_cancel', payload, outcome)
        self.cleanup_terminal(principal, identifier)
        return outcome

    def cleanup_terminal(self, principal, identifier=None):
        """Retry the cleanup of this brain's finished attempts, outside any write transaction.

        The proof that no live runner still needs the bytes is the lifetime lock, not an expired
        database lease. Untracked paths and other brains are never touched.
        """
        brain_id = IM._brain(principal)
        query = (
            'SELECT a.trial_id,a.attempt FROM improvement_trial_attempts a '
            'JOIN improvement_trials t ON t.id=a.trial_id WHERE a.brain_id=? AND t.brain_id=? '
            f'AND a.status IN {TERMINAL_STATUSES_SQL} '
        )
        params = [brain_id, brain_id]
        with self._reader() as db:
            if identifier is not None:
                self._row(db, brain_id, identifier)
                query += 'AND t.id=? '
                params.append(identifier)
            finished = db.execute(query, params).fetchall()
        workspace = self.workspace
        return sum(workspace.try_cleanup(item['trial_id'], item['attempt']) for item in finished)

    def recover(self, principal, *, now=None):
        IM._brain(principal)
        if IM._schema_version(self.store) < 3:
            return {'not_run': 0, 'unknown': 0}
        with self._writer() as db:
            counts = self._recover_in(db, principal, now=now)
        self.cleanup_terminal(principal)
        return counts

    def _recover_in(self, db, principal, *, now=None, trial_ids=None):
        """Stop every trial of this brain whose lease ran out (or, never claimed, whose deadline
        passed). `trial_ids`, when given, narrows the sweep to exactly those trials."""
        self.cases._own_transaction(db)
        brain_id = IM._brain(principal)
        only = None
        if trial_ids is not None:
            from improvement_execution_limits import MAX_TRIALS

            well_formed = (
                type(trial_ids) is list
                and len(trial_ids) <= MAX_TRIALS
                and all(type(item) is str and IC._ID.fullmatch(item) for item in trial_ids)
                and len(set(trial_ids)) == len(trial_ids)
            )
            if not well_formed:
                raise ValueError('invalid_trial_recovery_selection')
            only = frozenset(trial_ids)
        counts = {'not_run': 0, 'unknown': 0}
        at = _clock(now)
        overdue = db.execute(
            'SELECT t.* FROM improvement_trials t JOIN improvement_trial_attempts a '
            'ON t.id=a.trial_id AND t.attempt=a.attempt WHERE t.brain_id=? '
            f'AND t.status IN {ACTIVE_STATUSES_SQL} AND '
            '((a.lease_until IS NOT NULL AND a.lease_until<=?) OR '
            "(a.lease_until IS NULL AND json_extract(t.request_json,'$.deadline_at')<=?))",
            (brain_id, at, at),
        ).fetchall()
        for trial in overdue:
            if only is not None and trial['id'] not in only:
                continue
            reached = db.execute(
                'SELECT c.engine_at FROM agent_calls c JOIN improvement_trial_attempts a '
                'ON c.id=a.call_id WHERE a.trial_id=? AND a.attempt=?',
                (trial['id'], trial['attempt']),
            ).fetchone()['engine_at']
            ended_as = 'not_run' if reached is None else 'unknown'
            self._stop(db, trial, ended_as, at)
            counts[ended_as] += 1
        return counts
