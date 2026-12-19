"""Owner-initiated trial admission: the native engine is confirmed before the slot is reserved atomically.

Everything here is synchronous. It never dispatches, resumes or retries a query; the caller keeps the
whole off-loop call alive through cancellation and shutdown and passes the exact request it gets back
to TrialTasks. Owner events only ever record IDs and hashes. In M1 the baseline and candidate must be
the same captured bytes; a changed candidate needs a trusted body-only authoring path that does not
exist yet, so it is reported unavailable.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from dataclasses import dataclass

import improvement_cases as IC
import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_trial_associations import TrialCaseAssociations, _association, _FIELDS
from improvement_trial_host import HostContextStore, _brain
from improvement_trial_requests import validate_body, MAX_TIMEOUT_SECONDS
from improvement_trials import TrialStore, _request

_START = 'trial_owner_start'
_PLAN = 'trial_owner_plan'
# Exact field set of a stored revision manifest.
_MANIFEST = {
    'kind',
    'canonical_ref',
    'source_hash',
    'protected_hash',
    'enabled',
    'ownership',
    'identity',
    'agent_key',
}

_START_RESULT_FIELDS = {'trial_id', 'reserve_event_key', 'plan_hash'}
# Public start fields a replayed plan must still match, then request fields it must still match.
_PLAN_PUBLIC_KEYS = (
    'contract_id',
    'case_set_id',
    'base_bundle_id',
    'candidate_bundle_id',
    'timeout_seconds',
)
_PLAN_REQUEST_KEYS = ('pins', 'baseline_context_hash', 'target_generations')
# Target fields copied into the manifest a revision is expected to carry.
_TARGET_MANIFEST_KEYS = (
    'kind',
    'canonical_ref',
    'source_hash',
    'protected_hash',
    'ownership',
    'identity',
)
_BUNDLE_ITEM_KEYS = ('id', 'target_id', 'manifest_hash', 'content_hash')
_CONTEXT_PIN_KEYS = ('engine_config_hash', 'grant_hash', 'policy_version', 'scope_hash')
_STARTED_CHANGED = 'trial_owner_start_changed'
_AUTHORITY_CHANGED = 'trial_admission_authority_changed'


@dataclass(frozen=True)
class AdmittedTrial:
    """Handed over inside the host only; the raw request is never an HTTP response."""

    trial_id: str
    request: dict
    reserve_event_key: str


def _logical_key(public) -> str:
    """Identity of one trial slot: experiment, variant, case set, case and repeat."""
    parts = ('experiment_id', 'variant', 'case_set_id', 'case_id', 'repeat')
    return IM._hash([public[name] for name in parts])


class TrialAdmission:
    def __init__(self, host, *, checker_registry=None):
        if type(host) is not HostContextStore:
            raise TypeError('concrete_trial_admission_host_required')
        self.host = host
        self.assets = host.assets
        self.store = host.store
        self.associations = TrialCaseAssociations(host, checker_registry=checker_registry)
        self.trials = TrialStore(self.assets, native_host=host)

    @staticmethod
    def _reserve_key(brain, event_key):
        return f'owner-trial-reserve-{IM._hash([brain, event_key])}'

    @staticmethod
    def _plan_key(brain, experiment):
        return f'owner-trial-plan-{IM._hash([brain, experiment])}'

    # Replaying an earlier start

    def _stored_plan(self, connection, brain, experiment_id):
        """The saved plan event of an experiment, checked for shape; conflict when it is gone."""
        record = connection.execute(
            'SELECT request_hash,result_json FROM improvement_events '
            'WHERE brain_id=? AND event_key=? AND operation=?',
            (brain, self._plan_key(brain, experiment_id), _PLAN),
        ).fetchone()
        if record is None:
            raise IM.ConflictError(_STARTED_CHANGED)
        stored = json.loads(record['result_json'])
        IC._fields(stored, {'plan', 'plan_hash'})
        return record['request_hash'], stored

    def _replay(self, connection, principal, public):
        brain = _brain(principal)
        started = self.assets._replay(connection, brain, public['event_key'], _START, public)
        if started is None:
            return None
        IC._fields(started, _START_RESULT_FIELDS)
        IC._digest(started['plan_hash'])
        reserve_key = started['reserve_event_key']
        if reserve_key != self._reserve_key(brain, public['event_key']):
            raise IM.ConflictError(_STARTED_CHANGED)
        trial_row = self.trials._row(connection, brain, started['trial_id'])
        request = _request(json.loads(trial_row['request_json']))
        if IM._hash(request) != trial_row['request_hash']:
            raise IM.ConflictError(_STARTED_CHANGED)
        event_hash, stored = self._stored_plan(connection, brain, public['experiment_id'])
        plan = stored['plan']
        hashes_agree = IM._hash(plan) == stored['plan_hash'] == started['plan_hash'] == event_hash
        if (
            not hashes_agree
            or any(plan[name] != public[name] for name in _PLAN_PUBLIC_KEYS)
            or any(plan[name] != request[name] for name in _PLAN_REQUEST_KEYS)
        ):
            raise IM.ConflictError(_STARTED_CHANGED)
        reserved = self.assets._replay(connection, brain, reserve_key, 'trial_reserve', request)
        if reserved is None or reserved['trial_id'] != trial_row['id']:
            raise IM.ConflictError(_STARTED_CHANGED)
        return AdmittedTrial(trial_row['id'], request, reserve_key)

    def _registry(self, refs):
        """Fingerprint of the checkers in use: ref, version, hash and the checker object's id."""
        registry = self.associations.registry
        fingerprint = []
        for ref in refs:
            entry = registry[ref]
            fingerprint.append((ref, entry['version'], entry['hash'], id(entry['check'])))
        return tuple(fingerprint)

    # Bundles and their captured source bytes

    def _bundle(self, connection, brain, identifier, targets, *, baseline, blobs):
        refusal = (
            'trial_baseline_revision_unavailable'
            if baseline
            else 'trial_candidate_revision_unavailable'
        )
        bundle = IC.CaseStore._row(connection, 'improvement_bundles', brain, identifier)
        items = json.loads(bundle['manifest_json'])
        if (
            type(items) is not list
            or len(items) != len(targets)
            or IM._hash(items) != bundle['manifest_hash']
        ):
            raise PermissionError(refusal)
        covered = set()
        for item in items:
            IC._fields(item, set(_BUNDLE_ITEM_KEYS))
            target_id = item['target_id']
            target = targets.get(target_id)
            if target is None or target_id in covered:
                raise PermissionError(refusal)
            covered.add(target_id)
            revision = IC.CaseStore._row(connection, 'improvement_revisions', brain, item['id'])
            revision_manifest = json.loads(revision['manifest_json'])
            IC._fields(revision_manifest, _MANIFEST)
            wanted = {name: target[name] for name in _TARGET_MANIFEST_KEYS}
            wanted['enabled'] = True
            wanted['agent_key'] = ''
            revision_item = {name: revision[name] for name in _BUNDLE_ITEM_KEYS}
            if (
                IM._json(revision_manifest) != IM._json(wanted)
                or revision['target_id'] != target_id
                or revision_item != item
                or IM._hash(revision_manifest) != revision['manifest_hash']
                or revision['content_hash'] != target['source_hash']
            ):
                raise PermissionError(refusal)
            if baseline:
                live = IM.ImprovementStore._target(connection, brain, target_id)
                if live['current_revision_id'] != item['id']:
                    raise PermissionError(refusal)
            content_hash = revision['content_hash']
            if content_hash not in blobs:
                blobs[content_hash] = self.host.blobs.read(brain, content_hash)
            content = blobs[content_hash]
            if (
                not isinstance(content, bytes)
                or hashlib.sha256(content).hexdigest() != content_hash
            ):
                raise PermissionError(refusal)
        return bundle['manifest_hash']

    # Preparing the plan and request

    def _associated_case(self, connection, brain, public, context, contract_hash):
        """(case set row, case) once the case set is proven tied to this context and contract."""
        association = _association(connection, brain, public['case_set_id'])
        if association is None:
            raise PermissionError('trial_case_set_unassociated')
        IC._fields(association, _FIELDS)
        expected = {
            'context_id': context['id'],
            'experiment_id': public['experiment_id'],
            'contract_id': public['contract_id'],
            'contract_hash': contract_hash,
            'grant_hash': context['grant_hash'],
        }
        for name, value in expected.items():
            if association[name] != value:
                raise PermissionError('trial_case_set_association_changed')
        cases = self.associations.cases
        case_set = cases._row(connection, 'improvement_case_sets', brain, public['case_set_id'])
        listing = json.loads(case_set['manifest_json'])
        if (
            case_set['manifest_hash'] != association['manifest_hash']
            or IM._hash(listing) != case_set['manifest_hash']
        ):
            raise IM.ConflictError('trial_case_set_association_changed')
        case = cases._case(connection, brain, public['case_set_id'], public['case_id'])
        matching = [entry for entry in listing['cases'] if entry['id'] == public['case_id']]
        if matching != [case]:
            raise IM.ConflictError('trial_case_set_association_changed')
        return case_set, case

    def _prepare(self, connection, principal, public):
        brain = _brain(principal)
        context, binding, contract_hash, refs = self.associations._authority(
            connection, principal, public['experiment_id'], public['contract_id']
        )
        grant = self.host._grant(connection, context)
        if grant['generation'] != public['expected_context_generation']:
            raise IM.ConflictError('trial_context_grant_stale')
        case_set, case = self._associated_case(connection, brain, public, context, contract_hash)
        bound = binding['targets']
        targets = {target['id']: target for target in bound}
        if len(targets) != len(bound) or any(t['kind'] != 'skill' for t in targets.values()):
            raise PermissionError('trial_target_unavailable')
        blobs = {}
        base_hash = self._bundle(
            connection, brain, public['base_bundle_id'], targets, baseline=True, blobs=blobs
        )
        candidate_hash = self._bundle(
            connection, brain, public['candidate_bundle_id'], targets, baseline=False, blobs=blobs
        )
        pins = {
            'experiment_id': context['experiment_id'],
            'base_bundle_hash': base_hash,
            'candidate_bundle_hash': candidate_hash,
            'contract_hash': contract_hash,
            'case_set_hash': case_set['manifest_hash'],
        }
        pins.update({name: context[name] for name in _CONTEXT_PIN_KEYS})
        IC.CaseStore._pin_shape(pins)
        generations = json.loads(context['target_generations_json'])
        request = {
            'version': 1,
            'pins': pins,
            'case_set_id': public['case_set_id'],
            'case_id': public['case_id'],
            'variant': public['variant'],
            'repeat': public['repeat'],
            'engine_config': binding['engine_config'],
            'baseline_context_hash': context['context_hash'],
            'target_generations': generations,
        }
        plan = {
            'version': 1,
            'context_id': context['id'],
            'contract_id': public['contract_id'],
            'case_set_id': public['case_set_id'],
            'base_bundle_id': public['base_bundle_id'],
            'candidate_bundle_id': public['candidate_bundle_id'],
            'pins': pins,
            'baseline_context_hash': context['context_hash'],
            'target_generations': generations,
            'timeout_seconds': public['timeout_seconds'],
            'timeout_policy': {
                'id': 'explicit-owner-trial',
                'version': 1,
                'maximum_seconds': MAX_TIMEOUT_SECONDS,
            },
        }
        return plan, request, case['split'], self._registry(refs)

    def _available(self, connection, brain, public, plan, request):
        plan_key = self._plan_key(brain, public['experiment_id'])
        earlier = self.assets._replay(connection, brain, plan_key, _PLAN, plan)
        if earlier is not None and earlier != {'plan': plan, 'plan_hash': IM._hash(plan)}:
            raise IM.ConflictError('trial_owner_plan_changed')
        taken = connection.execute(
            'SELECT 1 FROM improvement_trials WHERE brain_id=? AND logical_key=?',
            (brain, _logical_key(public)),
        ).fetchone()
        if taken:
            raise IM.ConflictError('trial_identity_conflict')

    # Public entry points

    def admit(self, principal, public_start_request):
        return self._admit(principal, public_start_request)

    def admit_qualification(self, session, principal, public_start_request):
        from improvement_qualification_session import QualificationSession

        if type(session) is not QualificationSession:
            raise TypeError('concrete_qualification_session_required')
        session._assert_trial_owner(self, principal)
        session._require_preflight()
        return self._admit(principal, public_start_request, session=session)

    def _session_check(self, session, connection, principal, public):
        """With a qualification session, prove it still owns the trial and its pin is unchanged."""
        if session is None:
            return
        session._assert_trial_owner(self, principal)
        session._assert_native_current(connection=connection)
        fresh = self._prepare(connection, principal, public)
        if fresh[1]['engine_config'] != session._pin:
            raise PermissionError('qualification_pin_changed')
        self.host.live_guard(principal, fresh[1])
        session._require_preflight()
        session._assert_native_current(connection=connection)

    def _require_same(self, connection, principal, public, prepared):
        if self._prepare(connection, principal, public) != prepared:
            raise IM.ConflictError(_AUTHORITY_CHANGED)

    def _record_plan(self, connection, principal, brain, public, plan, plan_hash):
        """Write the plan event the first time this experiment is admitted."""
        plan_key = self._plan_key(brain, public['experiment_id'])
        if self.assets._replay(connection, brain, plan_key, _PLAN, plan) is None:
            outcome = {'plan': plan, 'plan_hash': plan_hash}
            self.assets._event(connection, principal, plan_key, _PLAN, plan, outcome)

    def _admit(self, principal, public_start_request, *, session=None):
        brain = _brain(principal)
        public = validate_body(public_start_request, 'start_trial')

        def guard_session(connection):
            self._session_check(session, connection, principal, public)

        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_context_unavailable')

        # Stage 1: read-only look at replay, lineage, preparation and slot.
        with closing(self.store._conn()) as connection:
            guard_session(connection)
            earlier = self._replay(connection, principal, public)
            if earlier is not None:
                return earlier
            from improvement_experiment_lineage import require_experiment_version

            lineage_probe = {
                'version': 1,
                'case_set_id': public['case_set_id'],
                'pins': {'experiment_id': public['experiment_id']},
            }
            require_experiment_version(connection, brain, lineage_probe)
            prepared = self._prepare(connection, principal, public)
            plan, planned, split, _ = prepared
            self._available(connection, brain, public, plan, planned)

        def confirm_live(request):
            self.host.live_guard(principal, IC._frozen(request))

        def confirm_slot(connection):
            self._available(connection, brain, public, plan, planned)
            confirm_live(planned)

        confirm_live(planned)

        def native_current(connection, joined):
            # Preflight has no attempt of its own yet, so it keeps the admission plan, the free
            # slot and the real source authority current instead (checked twice).
            for _ in range(2):
                self._require_same(connection, principal, public, prepared)
                confirm_slot(connection)
            return 'allow'

        # Stage 2: the native engine must be there before anything is reserved.
        if session is None:
            self._verify_native(principal, public, prepared, native_current)
        confirm_live(planned)
        with closing(self.store._conn()) as connection:
            guard_session(connection)
            self._require_same(connection, principal, public, prepared)

        # Stage 3: one transaction records the plan, reserves the slot and logs the start.
        reserve_key = self._reserve_key(brain, public['event_key'])
        with self.store._Tx(self.store) as connection:
            guard_session(connection)
            earlier = self._replay(connection, principal, public)
            if earlier is not None:
                return earlier
            self._require_same(connection, principal, public, prepared)
            confirm_slot(connection)
            plan_hash = IM._hash(plan)
            self._record_plan(connection, principal, brain, public, plan, plan_hash)
            outgoing = planned
            if split == 'qualification':
                pins = planned['pins']
                held = self.associations.cases._reserve_qualification_in(
                    connection,
                    principal,
                    public['case_set_id'],
                    pins,
                    event_key=f'owner-trial-qualification-{IM._hash([brain, pins])}',
                )
                outgoing = dict(outgoing, qualification_id=held['reservation_id'])
            outgoing = dict(outgoing, deadline_at=time.time() + public['timeout_seconds'])
            reserved = self.trials._reserve_in(
                connection, principal, outgoing, event_key=reserve_key
            )
            confirm_live(outgoing)
            self._require_same(connection, principal, public, prepared)
            summary = {
                'trial_id': reserved['trial_id'],
                'reserve_event_key': reserve_key,
                'plan_hash': plan_hash,
            }
            self.assets._event(connection, principal, public['event_key'], _START, public, summary)
            guard_session(connection)
            return AdmittedTrial(reserved['trial_id'], IC._frozen(reserved['request']), reserve_key)

    def _verify_native(self, principal, public, prepared, native_current):
        brain = _brain(principal)
        try:
            adapter = ClaudeTrialAdapter(prepared[1]['engine_config'])
            scope = {
                'version': 1,
                'kind': 'trial_owner_admission',
                'brain_id': brain,
                'request_hash': IM._hash(public),
                'authority_hash': IM._hash(prepared),
            }
            adapter.bind_native_authority(
                self.assets, principal, scope_hash=IM._hash(scope), current=native_current
            )
            report = adapter.verify()
            usable = (
                type(report) is dict
                and report.get('supported') is True
                and report.get('account_ready') is not False
                and report.get('domain') != 'qualification'
            )
            if not usable:
                raise ValueError('trial_native_unavailable')
            IC._digest(report.get('capability_hash'))
        except (OSError, ValueError, RuntimeError):
            raise ValueError('trial_native_unavailable') from None
