"""Frozen comparison plans, derived only from what the host holds.

Nothing stored in an experiment's metadata ever grants the right to run or to activate anything:
each step re-derives its authority from the live context, grant, case set and candidate records.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_store import ConflictError
from improvement_experiments import ExperimentRecords, _generation, _identifier
from improvement_experiment_protocol import definition
from improvement_skill_candidates import SkillCandidates
from improvement_trial_admission import TrialAdmission
from improvement_trial_associations import _association, _FIELDS
from improvement_trial_host import HostContextStore, _brain
from improvement_trial_sources import authorize_case
from improvement_experiment_schema import TERMINAL_PHASES
from improvement_qualification_records import require_product_store

# The one optional policy: two proposals plus one composed arm, which costs a third test.
_COMPOSED_POLICY = 'two_proposals_and_one_compose'
_CREATE_FIELDS = frozenset(
    {
        'experiment_id',
        'contract_id',
        'case_set_id',
        'base_bundle_id',
        'expected_context_generation',
        'repeat_policy',
        'timeout_seconds',
    }
)
# The only case split a plan may be re-prepared for; None means every case.
_SOURCE_SPLITS = (None, 'tuning')
_REFERENCE_FIELDS = ('experiment_id', 'contract_id', 'case_set_id', 'base_bundle_id')
_CONTEXT_PINS = ('engine_config_hash', 'grant_hash', 'scope_hash', 'policy_version')
_STORED_PUBLIC = (
    'experiment_id',
    'contract_id',
    'case_set_id',
    'base_bundle_id',
    'timeout_seconds',
)
# A candidate must come from exactly this experiment and base.
_CANDIDATE_SCOPE = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
)
# What an edit authority must still match from the experiment definition.
_AUTHORITY_PINS = (
    'context_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
    'context_generation',
)
# Candidate facts copied into an arm's envelope, in this order.
_ENVELOPE_FROM_CANDIDATE = (
    'context_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
    'ordinal',
    'content_hash',
    'byte_size',
    'patch_hash',
    'provenance_hash',
    'semantic_status',
    'owner_event_key',
)

_SEALED_SQL = 'SELECT 1 FROM improvement_experiment_selections WHERE brain_id=? AND experiment_id=?'
_ARM_SQL = (
    'SELECT * FROM improvement_experiment_arms WHERE experiment_id=? AND brain_id=? AND ordinal=?'
)
_ARM_ORDINALS_SQL = (
    'SELECT ordinal FROM improvement_experiment_arms '
    'WHERE brain_id=? AND experiment_id=? ORDER BY ordinal'
)
# The newest publication event for one arm's tuning comparison, with the report it names (if any).
# Events only ever append, so the highest id wins; wall time can go backwards, and publishing the
# same evidence twice points at the same report row.
_LATEST_TUNING_REPORT_SQL = (
    'SELECT r.*,e.id AS publication_id,e.result_json AS publication_json,'
    'c.id AS expected_comparison_id '
    'FROM improvement_events e JOIN improvement_comparisons c '
    "ON c.id=json_extract(e.result_json,'$.comparison_id') AND c.brain_id=e.brain_id "
    'LEFT JOIN improvement_comparison_reports r '
    "ON r.id=json_extract(e.result_json,'$.report_id') "
    'AND r.brain_id=e.brain_id '
    'WHERE e.brain_id=? AND c.experiment_id=? AND c.ordinal=? '
    "AND c.kind='tuning' AND e.operation='comparison_report' "
    'ORDER BY e.id DESC LIMIT 1'
)
_KEEP_BASE_UPDATE = (
    "UPDATE improvement_experiments SET phase='stopping',generation=generation+1,"
    "stop_kind='completed',stop_event_key=?,stop_reason='keep_base',resume_from=NULL,"
    'blocker_json=NULL,blocker_hash=NULL,updated_at=? WHERE id=? AND brain_id=?'
)


def _ordinals(db, brain_id, experiment_id) -> tuple:
    rows = db.execute(_ARM_ORDINALS_SQL, (brain_id, experiment_id))
    return tuple(row[0] for row in rows)


def _is_sealed(db, brain_id, experiment_id) -> bool:
    return bool(db.execute(_SEALED_SQL, (brain_id, experiment_id)).fetchone())


def _advance(db, brain_id, experiment_id, phase) -> None:
    db.execute(
        'UPDATE improvement_experiments SET phase=?,generation=generation+1,updated_at=? '
        'WHERE id=? AND brain_id=?',
        (phase, time.time(), experiment_id, brain_id),
    )


def _cases_by_id(cases) -> list:
    return sorted(cases, key=lambda case: case['id'])


def _single_skill_target(binding) -> dict:
    by_id = {target['id']: target for target in binding['targets']}
    only = list(by_id.values())
    if len(by_id) != 1 or len(binding['targets']) != 1 or only[0]['kind'] != 'skill':
        raise PermissionError('experiment_target_unavailable')
    return by_id


def _arm_authority_matches(authority, candidate) -> bool:
    if authority['kind'] == 'editable_region':
        if authority['id'] == candidate['authority_id']:
            return True
    if authority['kind'] != 'exact_diff':
        return False
    return (
        authority['candidate_id'] == candidate['id']
        and authority['after_hash'] == candidate['content_hash']
    )


class ExperimentPlans:
    def __init__(self, host, skill_candidates, *, checker_registry=None):
        concrete = (
            type(host) is HostContextStore
            and type(skill_candidates) is SkillCandidates
            and skill_candidates.assets is host.assets
        )
        if not concrete:
            raise TypeError('concrete_experiment_plans_required')
        self.host = host
        self.authoring = skill_candidates
        self.assets = host.assets
        self.store = host.store
        self.blobs = host.blobs
        self.records = ExperimentRecords(host.assets)
        admission = TrialAdmission(host, checker_registry=checker_registry)
        self.admission = admission
        self.associations = admission.associations

    def _replayer(self, brain_id, event_key, operation, payload):
        """How to look up an earlier answer: an event key that already ran gets that answer back."""

        def replayed(db):
            return self.assets._replay(db, brain_id, event_key, operation, payload)

        return replayed

    # -- creating a plan ------------------------------------------------------------------------

    @staticmethod
    def _create_request(value):
        request = IC._frozen(value)
        if type(request) is dict and set(request) == _CREATE_FIELDS | {'candidate_policy'}:
            policy = request['candidate_policy']
            if type(policy) is not str or policy != _COMPOSED_POLICY:
                raise ValueError('invalid_experiment_candidate_policy')
        else:
            IC._fields(request, _CREATE_FIELDS)
        for name in _REFERENCE_FIELDS:
            _identifier(request[name])
        _generation(request['expected_context_generation'])
        repeat = request['repeat_policy']
        timeout = request['timeout_seconds']
        repeat_ok = type(repeat) is str and repeat in ('feasibility', 'pilot')
        timeout_ok = type(timeout) is int and 1 <= timeout <= 300
        if not (repeat_ok and timeout_ok):
            raise ValueError('invalid_experiment_request')
        return request

    def _checked_case_set(self, db, brain_id, public, associated):
        """The associated case set, re-read and proven unchanged, with its stored cases."""
        case_set_id = public['case_set_id']
        case_set = IC.CaseStore._row(db, 'improvement_case_sets', brain_id, case_set_id)
        manifest = json.loads(case_set['manifest_json'])
        intact = (
            case_set['manifest_hash'] == associated['manifest_hash']
            and IM._hash(manifest) == case_set['manifest_hash']
            and type(manifest.get('cases')) is list
            and 1 <= len(manifest['cases']) <= 1000
        )
        if not intact:
            raise ConflictError('experiment_case_set_changed')
        stored = db.execute(
            'SELECT case_json FROM improvement_cases WHERE brain_id=? AND case_set_id=? ORDER BY id',
            (brain_id, case_set_id),
        )
        actual = [json.loads(item[0]) for item in stored]
        if _cases_by_id(actual) != _cases_by_id(manifest['cases']):
            raise ConflictError('experiment_case_set_changed')
        return case_set, actual

    def _prepare(self, db, principal, public, *, source_split=None):
        if source_split not in _SOURCE_SPLITS:
            raise ValueError('invalid_experiment_source_projection')
        brain_id = _brain(principal)
        row, binding, contract_hash, refs = self.associations._authority(
            db, principal, public['experiment_id'], public['contract_id']
        )
        grant = self.host._grant(db, row)
        if grant['generation'] != public['expected_context_generation']:
            raise ConflictError('trial_context_grant_stale')
        associated = _association(db, brain_id, public['case_set_id'])
        if associated is None:
            raise PermissionError('experiment_case_set_unassociated')
        IC._fields(associated, _FIELDS)
        must_match = {
            'context_id': row['id'],
            'experiment_id': public['experiment_id'],
            'contract_id': public['contract_id'],
            'contract_hash': contract_hash,
            'grant_hash': row['grant_hash'],
        }
        for name, wanted in must_match.items():
            if associated[name] != wanted:
                raise PermissionError('experiment_case_set_unassociated')
        case_set, actual = self._checked_case_set(db, brain_id, public, associated)
        targets = _single_skill_target(binding)
        (target,) = targets.values()
        current = self.assets._target(db, brain_id, target['id'])
        base_hash = self.admission._bundle(
            db, brain_id, public['base_bundle_id'], targets, baseline=True, blobs={}
        )
        contract_row = IC.CaseStore._row(
            db, 'improvement_contracts', brain_id, public['contract_id']
        )
        contract = json.loads(contract_row['contract_json'])
        metric = contract['primary_metric']
        if metric['direction'] != 'higher' or metric['aggregation'] != 'all_pass':
            raise PermissionError('experiment_endpoint_unsupported')
        repeat_kind = public['repeat_policy']
        tests = 3 if public.get('candidate_policy') == _COMPOSED_POLICY else 2
        plan = {
            'version': 1,
            'experiment_id': public['experiment_id'],
            'context_id': row['id'],
            'target_id': target['id'],
            'base_revision_id': current['current_revision_id'],
            'base_hash': target['source_hash'],
            'base_generation': target['generation'],
            'base_bundle_id': public['base_bundle_id'],
            'base_bundle_hash': base_hash,
            'contract_id': public['contract_id'],
            'contract_hash': contract_hash,
            'case_set_id': public['case_set_id'],
            'case_set_hash': case_set['manifest_hash'],
            'baseline_context_hash': row['context_hash'],
            'binding_hash': row['binding_hash'],
        }
        for name in _CONTEXT_PINS:
            plan[name] = row[name]
        plan['context_generation'] = grant['generation']
        plan['repeat_policy'] = {'kind': repeat_kind, 'repeats': 2 if repeat_kind == 'pilot' else 1}
        plan['timeout_seconds'] = public['timeout_seconds']
        plan['endpoint'] = {
            'kind': 'binary_all_pass',
            'criterion_id': metric['criterion_id'],
            'direction': 'higher',
        }
        plan['decision_policy'] = {'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': tests}
        plan['evaluator'] = contract['evaluator']
        plan['evidence_class'] = 'technical'
        value = definition(plan)
        self.records._bound_in(db, brain_id, value, public['expected_context_generation'])
        if source_split is None:
            authorized = actual
        else:
            authorized = [case for case in actual if case['split'] == source_split]
        for case in authorized:
            pins = {'case_set_hash': case_set['manifest_hash'], 'grant_hash': row['grant_hash']}
            request = {'case_set_id': public['case_set_id'], 'case_id': case['id'], 'pins': pins}
            authorize_case(
                db,
                brain_id,
                request,
                binding['fixture_inventory'],
                blobs=self.blobs,
                baseline_content=binding['capture']['baseline_context']['content'],
            )
        registry = self.admission._registry(refs)
        return value, binding, registry

    def create(self, principal, request, *, event_key):
        brain_id = _brain(principal)
        public = self._create_request(request)
        IM.ensure(self.store)
        operation = 'experiment_owner_create'
        replayed = self._replayer(brain_id, event_key, operation, public)
        # First a read-only pass to do the slow checks, then the same checks again inside the write.
        with closing(self.store._conn()) as db:
            if (earlier := replayed(db)) is not None:
                return earlier
            prepared = self._prepare(db, principal, public)
        snapshot = prepared[1]
        self.host._snapshot_observe(principal, snapshot)
        with self.store._Tx(self.store) as db:
            if (earlier := replayed(db)) is not None:
                return earlier
            if self._prepare(db, principal, public) != prepared:
                raise ConflictError('experiment_authority_changed')
            inner_key = 'experiment-definition-' + IM._hash([brain_id, event_key])
            generation = public['expected_context_generation']
            result = self.records._create_in(db, principal, prepared[0], generation, inner_key)
            self.host._snapshot_observe(principal, snapshot)
            if self._prepare(db, principal, public) != prepared:
                raise ConflictError('experiment_authority_changed')
            self.host._snapshot_observe(principal, snapshot)
            self.assets._event(db, principal, event_key, operation, public, result)
            return result

    # -- reading a plan back ----------------------------------------------------------------------

    def _state(
        self,
        db,
        principal,
        experiment_id,
        expected_generation,
        *,
        unsealed,
        source_split=None,
    ):
        brain_id = _brain(principal)
        row = self.records._row(db, brain_id, experiment_id)
        self.records._public(row)
        closed = row['phase'] in (*TERMINAL_PHASES, 'blocked', 'stopping')
        if row['generation'] != expected_generation or closed:
            raise ConflictError('experiment_state_stale')
        if unsealed and _is_sealed(db, brain_id, experiment_id):
            raise ConflictError('experiment_sealed')
        value = definition(json.loads(row['definition_json']))
        # Rebuild the owner's original request from the stored definition and prepare it again.
        public = {name: value[name] for name in _STORED_PUBLIC}
        public['expected_context_generation'] = value['context_generation']
        public['repeat_policy'] = value['repeat_policy']['kind']
        tests = value['decision_policy']['multiple_tests']
        if tests == 3:
            public['candidate_policy'] = _COMPOSED_POLICY
        prepared = self._prepare(db, principal, public, source_split=source_split)
        if prepared[0] == value:
            return row, prepared
        raise ConflictError('experiment_definition_changed')

    # -- arms -------------------------------------------------------------------------------------

    def _arm(self, db, principal, row, prepared, candidate_id, authority_id):
        """Check the original, immutable proposal together with the ONE live edit grant the owner
        chose for it."""
        if row['phase'] == 'preparing':
            raise ConflictError('preparation_incomplete')
        brain_id = _brain(principal)
        plan = prepared[0]
        candidate = self.authoring.records._row(db, brain_id, candidate_id)
        composed = candidate['ordinal'] == 3
        if composed and plan['decision_policy']['multiple_tests'] != 3:
            raise PermissionError('experiment_composed_arm_budget_unreserved')
        for name in _CANDIDATE_SCOPE:
            if candidate[name] != plan[name]:
                raise PermissionError('experiment_arm_scope_changed')
        state = self.authoring._state(
            db,
            principal,
            row['id'],
            plan['target_id'],
            plan['base_revision_id'],
            plan['base_hash'],
        )
        observed, raw = self.authoring.observe(principal, state['target'])
        self.authoring.read_proposal(db, principal, candidate, state, observed, raw)
        authority = self.authoring.records._authority(db, brain_id, authority_id)
        if composed and authority['kind'] != 'exact_diff':
            raise PermissionError('experiment_composed_exact_diff_required')
        if authority['status'] != 'active' or authority['generation'] != 1:
            raise PermissionError('experiment_arm_authority_unavailable')
        expected = {name: plan[name] for name in _AUTHORITY_PINS}
        expected['before_hash'] = plan['base_hash']
        expected['source_authority_hash'] = observed['source_authority_hash']
        for name, wanted in expected.items():
            if authority[name] != wanted:
                raise PermissionError('experiment_arm_authority_changed')
        if not _arm_authority_matches(authority, candidate):
            raise PermissionError('experiment_arm_authority_changed')
        envelope = {
            'version': 1,
            'experiment_id': row['id'],
            'definition_hash': row['definition_hash'],
        }
        for name in _ENVELOPE_FROM_CANDIDATE:
            envelope[name] = candidate[name]
        envelope['candidate_id'] = candidate['id']
        envelope['authority_id'] = authority['id']
        envelope['authority_generation'] = authority['generation']
        envelope['authority_hash'] = IM._hash(dict(authority))
        envelope['source_authority_hash'] = observed['source_authority_hash']
        self.authoring._guard(db, principal, state, observed)
        again = self.authoring.records._authority(db, brain_id, authority_id)
        if dict(again) != dict(authority):
            raise ConflictError('experiment_arm_authority_changed')
        return envelope

    def bind_arm(
        self,
        principal,
        experiment_id,
        candidate_id,
        authority_id,
        *,
        expected_generation,
        event_key,
    ):
        brain_id = _brain(principal)
        for given in (experiment_id, candidate_id, authority_id):
            _identifier(given)
        _generation(expected_generation)
        self.records._available()
        operation = 'experiment_bind_arm'
        payload = {
            'experiment_id': experiment_id,
            'candidate_id': candidate_id,
            'authority_id': authority_id,
            'expected_generation': expected_generation,
        }
        replayed = self._replayer(brain_id, event_key, operation, payload)
        with closing(self.store._conn()) as db:
            if (earlier := replayed(db)) is not None:
                return earlier
            row, prepared = self._state(
                db, principal, experiment_id, expected_generation, unsealed=True
            )
            envelope = self._arm(db, principal, row, prepared, candidate_id, authority_id)
        snapshot = prepared[1]
        self.host._snapshot_observe(principal, snapshot)
        with self.store._Tx(self.store) as db:
            if (earlier := replayed(db)) is not None:
                return earlier
            current, current_prepared = self._state(
                db, principal, experiment_id, expected_generation, unsealed=True
            )

            def rebuilt():
                return self._arm(
                    db, principal, current, current_prepared, candidate_id, authority_id
                )

            if current_prepared != prepared or rebuilt() != envelope:
                raise ConflictError('experiment_arm_changed')
            ordinal = envelope['ordinal']
            if db.execute(_ARM_SQL, (experiment_id, brain_id, ordinal)).fetchone() is not None:
                raise ConflictError('experiment_arm_already_bound')
            envelope_hash = IM._hash(envelope)
            db.execute(
                'INSERT INTO improvement_experiment_arms VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    experiment_id,
                    brain_id,
                    ordinal,
                    candidate_id,
                    authority_id,
                    envelope['authority_generation'],
                    envelope_hash,
                    IM._json(envelope),
                    time.time(),
                ),
            )
            self.host._snapshot_observe(principal, snapshot)
            if rebuilt() != envelope:
                raise ConflictError('experiment_arm_changed')
            self.host._snapshot_observe(principal, snapshot)
            _advance(db, brain_id, experiment_id, 'proposing')
            result = {
                'experiment_id': experiment_id,
                'candidate_id': candidate_id,
                'ordinal': ordinal,
                'authority_id': authority_id,
                'envelope_hash': IM._hash(envelope),
                'generation': expected_generation + 1,
            }
            self.assets._event(db, principal, event_key, operation, payload, result)
            return result

    def _frozen_arm(self, db, principal, row, prepared, ordinal):
        saved = db.execute(_ARM_SQL, (row['id'], _brain(principal), ordinal)).fetchone()
        if saved is None:
            raise PermissionError('experiment_arm_unavailable')
        envelope = self._arm(
            db, principal, row, prepared, saved['candidate_id'], saved['authority_id']
        )
        unchanged = (
            IM._json(envelope) == saved['envelope_json']
            and IM._hash(envelope) == saved['envelope_hash']
        )
        if not unchanged:
            raise ConflictError('experiment_arm_changed')
        return saved

    # -- freezing a comparison -------------------------------------------------------------------

    def freeze(self, principal, experiment_id, ordinal, kind, *, expected_generation, event_key):
        from improvement_experiment_protocol import comparison_matrix

        brain_id = _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        ordinal_ok = type(ordinal) is int and ordinal in (1, 2, 3)
        kind_ok = type(kind) is str and kind in ('tuning', 'final')
        if not (ordinal_ok and kind_ok):
            raise ValueError('invalid_comparison_request')
        self.records._available()
        operation = 'experiment_freeze'
        payload = {
            'experiment_id': experiment_id,
            'ordinal': ordinal,
            'kind': kind,
            'expected_generation': expected_generation,
        }
        tuning = kind == 'tuning'
        replayed = self._replayer(brain_id, event_key, operation, payload)
        with self.store._Tx(self.store) as db:
            if (earlier := replayed(db)) is not None:
                return earlier
            row, prepared = self._state(
                db, principal, experiment_id, expected_generation, unsealed=tuning
            )
            if row['phase'] == 'preparing':
                raise ConflictError('preparation_incomplete')
            if kind == 'final':
                self._require_final_selection(db, brain_id, experiment_id, ordinal)
            arm = self._frozen_arm(db, principal, row, prepared, ordinal)
            already = db.execute(
                'SELECT 1 FROM improvement_comparisons '
                'WHERE experiment_id=? AND brain_id=? AND ordinal=? AND kind=?',
                (experiment_id, brain_id, ordinal, kind),
            ).fetchone()
            if already:
                raise ConflictError('experiment_comparison_already_frozen')
            plan = prepared[0]
            case_set = IC.CaseStore._row(db, 'improvement_case_sets', brain_id, plan['case_set_id'])
            manifest = json.loads(case_set['manifest_json'])
            splits = ('tuning',) if tuning else ('qualification', 'regression')
            case_ids = [case['id'] for case in manifest['cases'] if case['split'] in splits]
            matrix = comparison_matrix(
                plan, arm['envelope_hash'], ordinal, kind, case_ids, manifest['seed']
            )
            encoded = IM._json(matrix).encode('utf-8')
            snapshot = prepared[1]
            self.host._snapshot_observe(principal, snapshot)
            matrix_hash = IM._hash(matrix)
            blob_hash = self.blobs.write(brain_id, encoded)
            if blob_hash != matrix_hash:
                raise ConflictError('experiment_matrix_changed')
            current, current_prepared = self._state(
                db, principal, experiment_id, expected_generation, unsealed=tuning
            )
            if current_prepared != prepared:
                raise ConflictError('experiment_authority_changed')
            again = self._frozen_arm(db, principal, current, current_prepared, ordinal)
            if dict(again) != dict(arm):
                raise ConflictError('experiment_authority_changed')
            self.host._snapshot_observe(principal, snapshot)
            comparison_id = (
                'icp_' + IM._hash([brain_id, experiment_id, ordinal, kind, blob_hash])[:32]
            )
            cells = 2 * len(matrix['pairs'])
            db.execute(
                'INSERT INTO improvement_comparisons VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (
                    comparison_id,
                    brain_id,
                    experiment_id,
                    ordinal,
                    kind,
                    row['definition_hash'],
                    arm['envelope_hash'],
                    matrix_hash,
                    blob_hash,
                    cells,
                    time.time(),
                ),
            )
            _advance(db, brain_id, experiment_id, 'probing' if tuning else 'qualifying')
            result = {
                'comparison_id': comparison_id,
                'experiment_id': experiment_id,
                'ordinal': ordinal,
                'kind': kind,
                'matrix_hash': blob_hash,
                'cell_count': cells,
                'generation': expected_generation + 1,
            }
            self.assets._event(db, principal, event_key, operation, payload, result)
            return result

    @staticmethod
    def _require_final_selection(db, brain_id, experiment_id, ordinal):
        selection = db.execute(
            'SELECT * FROM improvement_experiment_selections WHERE brain_id=? AND experiment_id=?',
            (brain_id, experiment_id),
        ).fetchone()
        chosen = (
            selection is not None
            and selection['choice'] == 'candidate'
            and selection['ordinal'] == ordinal
        )
        if not chosen:
            raise PermissionError('experiment_final_selection_unavailable')

    # -- the owner's choice -------------------------------------------------------------------

    def select(self, principal, experiment_id, choice, *, ordinal, expected_generation, event_key):
        brain_id = _brain(principal)
        require_product_store(self.assets, principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        if type(choice) is not str or choice not in ('keep_base', 'candidate'):
            raise ValueError('invalid_experiment_selection')
        if choice == 'keep_base' and ordinal is not None:
            raise ValueError('invalid_experiment_selection')
        if choice == 'candidate' and (type(ordinal) is not int or ordinal not in (1, 2, 3)):
            raise ValueError('invalid_experiment_selection')
        self.records._available()
        payload = {
            'experiment_id': experiment_id,
            'choice': choice,
            'ordinal': ordinal,
            'expected_generation': expected_generation,
        }
        if choice == 'candidate':
            return self._select_candidate(principal, payload, event_key)
        operation = 'experiment_select'
        replayed = self._replayer(brain_id, event_key, operation, payload)
        with self.store._Tx(self.store) as db:
            require_product_store(self.assets, principal, connection=db)
            if (earlier := replayed(db)) is not None:
                return earlier
            row = self.records._row(db, brain_id, experiment_id)
            self.records._public(row)
            closed = row['phase'] in (*TERMINAL_PHASES, 'stopping')
            if row['generation'] != expected_generation or closed:
                raise ConflictError('experiment_state_stale')
            if _is_sealed(db, brain_id, experiment_id):
                raise ConflictError('experiment_sealed')
            db.execute(
                'INSERT INTO improvement_experiment_selections VALUES(?,?,?,?,?,?,?,?)',
                (
                    experiment_id,
                    brain_id,
                    choice,
                    None,
                    row['definition_hash'],
                    '[]',
                    event_key,
                    time.time(),
                ),
            )
            db.execute(_KEEP_BASE_UPDATE, (event_key, time.time(), experiment_id, brain_id))
            result = self.records._public(self.records._row(db, brain_id, experiment_id))
            self.assets._event(db, principal, event_key, operation, payload, result)
            return result

    @staticmethod
    def _latest_tuning_report(db, brain_id, experiment_id, ordinal):
        row = db.execute(_LATEST_TUNING_REPORT_SQL, (brain_id, experiment_id, ordinal)).fetchone()
        if row is None:
            raise PermissionError('experiment_selection_report_unavailable')
        published = json.loads(row['publication_json'])
        consistent = (
            row['id'] is not None
            and row['experiment_id'] == experiment_id
            and row['comparison_id'] == row['expected_comparison_id']
            and published.get('report_hash') == row['report_hash']
        )
        if not consistent:
            raise PermissionError('experiment_selection_report_unavailable')
        return dict(row)

    def _select_candidate(self, principal, payload, event_key):
        """Seal the exact tuning evidence that exists now. This grants no final run by itself."""
        from improvement_comparison_results import ComparisonResults

        brain_id = _brain(principal)
        experiment_id = payload['experiment_id']
        generation = payload['expected_generation']
        ordinal = payload['ordinal']
        operation = 'experiment_select'
        reports = ComparisonResults(self)
        replayed = self._replayer(brain_id, event_key, operation, payload)
        with closing(self.store._conn()) as db:
            require_product_store(self.assets, principal, connection=db)
            if (earlier := replayed(db)) is not None:
                return earlier
            self._state(db, principal, experiment_id, generation, unsealed=True)
            declared = _ordinals(db, brain_id, experiment_id)
            if ordinal not in declared:
                raise PermissionError('experiment_selection_report_unavailable')
            gathered = []
            for arm_ordinal in declared:
                saved = self._latest_tuning_report(db, brain_id, experiment_id, arm_ordinal)
                metadata = reports._metadata(db, brain_id, saved['comparison_id'])
                captured = reports._snapshot(db, brain_id, metadata)
                gathered.append((arm_ordinal, saved, metadata, captured))
        # The slow part (reading reports, blobs and policies) runs outside any transaction.
        validated = []
        for arm_ordinal, saved, metadata, captured in gathered:
            report = reports.read(principal, saved['id'])
            result_refs, summary = reports._evidence(principal, metadata, captured)
            policy = reports._policy(metadata['definition'])
            backed = (
                report['policy'] == policy
                and report['result_refs'] == result_refs
                and report['summary'] == summary
                and summary['complete']
                and (arm_ordinal != ordinal or summary['selection_supported'])
                and report['arm_hash'] == metadata['comparison']['arm_hash']
                and IM._hash(report) == saved['report_hash']
            )
            if not backed:
                raise PermissionError('experiment_selection_report_unavailable')
            validated.append((arm_ordinal, saved, metadata, captured, policy))
        with self.store._Tx(self.store) as db:
            require_product_store(self.assets, principal, connection=db)
            if (earlier := replayed(db)) is not None:
                return earlier
            if _ordinals(db, brain_id, experiment_id) != declared:
                raise ConflictError('experiment_selection_evidence_changed')
            for checked_ordinal, report_row, meta, snapshot, arm_policy in validated:
                latest = self._latest_tuning_report(db, brain_id, experiment_id, checked_ordinal)
                if (
                    latest != report_row
                    or reports._snapshot(db, brain_id, meta) != snapshot
                    or reports._policy(meta['definition']) != arm_policy
                ):
                    raise ConflictError('experiment_selection_evidence_changed')
            # The last full observation of sources and arms, and the SQL fences, come after all the
            # slow work. No model call, new claim or exposure is opened here.
            for entry in validated:
                reports._guard(db, principal, entry[2], generation)
            require_product_store(self.assets, principal, connection=db)
            evidence = [[entry[1]['id'], entry[1]['report_hash']] for entry in validated]
            # The definition hash is read from the last arm's comparison, as it always has been.
            definition_hash = validated[-1][2]['comparison']['definition_hash']
            db.execute(
                'INSERT INTO improvement_experiment_selections VALUES(?,?,?,?,?,?,?,?)',
                (
                    experiment_id,
                    brain_id,
                    'candidate',
                    ordinal,
                    definition_hash,
                    IM._json(evidence),
                    event_key,
                    time.time(),
                ),
            )
            _advance(db, brain_id, experiment_id, 'comparing')
            result = self.records._public(self.records._row(db, brain_id, experiment_id))
            self.assets._event(db, principal, event_key, operation, payload, result)
            return result
