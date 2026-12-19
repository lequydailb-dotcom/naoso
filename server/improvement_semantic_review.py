"""Semantic reviewer role: one isolated native call that judges one candidate patch.

The outcome is evidence only, a receipt plus sealed blobs, optionally with the owner's
arbitration on top of it. Nothing here can activate a candidate.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from contextlib import closing
from pathlib import Path

import improvement_store as IM
from improvement_dependency_evidence import dependency_evidence
from improvement_experiments import _generation, _identifier
from improvement_generation_protocol import input_bytes
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_schema import TERMINAL, assert_installed
from improvement_role_workflow import RoleWorkflow
from improvement_semantic_protocol import semantic_output, combined_verdict
from improvement_semantic_records import SemanticReceipts
from improvement_trial_records import _brain
from improvement_trial_runner import _settled_call

# The exact bytes of these files define what a semantic verdict means, so editing any of them
# gives a new validator hash.
_VALIDATOR_FILES = (
    'improvement_semantic_review.py',
    'improvement_semantic_protocol.py',
    'improvement_dependency_evidence.py',
    'improvement_role_workflow.py',
    'improvement_skill_patch.py',
    'improvement_semantic_records.py',
)
# Fields a candidate must share with the experiment definition it was written against.
_SCOPE_FIELDS = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
)
_CANDIDATE_PINS = (*_SCOPE_FIELDS, 'content_hash', 'patch_hash', 'provenance_hash')
_DEFINITION_PINS = (
    'binding_hash',
    'baseline_context_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'context_generation',
    'policy_version',
    'evaluator',
)
_NATIVE_FIELDS = ('native_verdict', 'native_checks', 'native_result_version')
_UNSEALED_PHASES = ('proposing', 'probing', 'comparing')
_ANY_REVIEW_PHASE = (*_UNSEALED_PHASES, 'qualifying', 'awaiting_apply')
_OWNER_CHOICES = ('pass', 'fail', 'unknown')
# What `semantic_output` raises when the reviewer's answer cannot become an assessment.
_BAD_ANSWER = (ValueError, TypeError, PermissionError, KeyError, UnicodeError, RecursionError)
_REVIEW_EVENT = 'semantic_review'
_START_EVENT = 'semantic_review_start'
_ARBITRATION_EVENT = 'semantic_owner_arbitration'
_REASON_LIMIT = 4000
_EVENT_KEY_LENGTH = range(8, 161)

_SELECTION_SQL = (
    'SELECT 1 FROM improvement_experiment_selections WHERE brain_id=? AND experiment_id=?'
)
_PRIOR_REQUEST_SQL = (
    'SELECT 1 FROM improvement_operations '
    "WHERE brain_id=? AND candidate_id=? AND kind='semantic'"
)
_ARBITRATIONS_SQL = (
    'SELECT result_json FROM improvement_events '
    "WHERE brain_id=? AND operation='semantic_owner_arbitration' ORDER BY id"
)
_RECEIPT_INSERT_SQL = 'INSERT INTO improvement_semantic_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)'


def validator_hash() -> str:
    """Hash over the files that decide how a semantic review is judged."""
    folder = Path(__file__).parent
    per_file = {
        name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in _VALIDATOR_FILES
    }
    return IM._hash(per_file)


def _native_report_evidence(report) -> dict:
    from improvement_role_workflow import _product_checks

    _product_checks(report)
    summary = {'native_verdict': report['verdict'], 'native_checks': report['checks']}
    if report['version'] == 2:
        summary['native_result_version'] = 2
    return summary


def _scoped_key(prefix: str, *parts) -> str:
    return prefix + IM._hash(list(parts))


def _check_optional_generation(value) -> None:
    if value is not None:
        _generation(value)


def _require(ok, code: str) -> None:
    """Raise a ConflictError named `code` unless `ok` holds."""
    if not ok:
        raise IM.ConflictError(code)


class SemanticReview(RoleWorkflow):
    _product_kinds = frozenset({'semantic'})

    def __init__(self, execution, tasks) -> None:
        super().__init__(execution, tasks)
        self.records = SemanticReceipts(self.assets)

    def history(self, principal, candidate_id):
        return self.records.history(principal, candidate_id)

    def _reading(self):
        return closing(self.store._conn())

    def _writing(self):
        return self.store._Tx(self.store)

    # Capturing the review input.

    def _authorized_scope(self, principal, candidate_id, generation, unsealed):
        """Candidate, authoring state and prepared definition, all read on one connection.

        `authoring._state` checks the source grant and policy first, before `plans._state`
        decrypts anything protected (the context, the baseline)."""
        authoring = self.plans.authoring
        brain = _brain(principal)
        with self._reading() as conn:
            candidate = authoring.records._row(conn, brain, candidate_id)
            state = authoring._state(
                conn,
                principal,
                candidate['experiment_id'],
                candidate['target_id'],
                candidate['base_revision_id'],
                candidate['base_hash'],
            )
            _experiment, prepared = self.plans._state(
                conn,
                principal,
                candidate['experiment_id'],
                generation,
                unsealed=unsealed,
                source_split='tuning',
            )
            definition = prepared[0]
            _require(
                all(candidate[field] == definition[field] for field in _SCOPE_FIELDS),
                'semantic_candidate_scope_changed',
            )
        return candidate, state, prepared

    @staticmethod
    def _pins(candidate_id, candidate, definition, observed, dependencies) -> dict:
        pins = {'version': 1, 'validator_hash': validator_hash(), 'candidate_id': candidate_id}
        pins.update({field: candidate[field] for field in _CANDIDATE_PINS})
        pins.update({field: definition[field] for field in _DEFINITION_PINS})
        pins.update(
            definition_hash=IM._hash(definition),
            source_authority_hash=observed['source_authority_hash'],
            dependency_hash=IM._hash(dependencies),
        )
        return pins

    def _snapshot(self, principal, candidate_id, generation, *, unsealed=True):
        authoring = self.plans.authoring
        candidate, state, prepared = self._authorized_scope(
            principal, candidate_id, generation, unsealed
        )
        definition, binding = prepared[:2]
        observed, before = authoring.observe(principal, state['target'])
        with self._reading() as conn:
            proposal = authoring.read_proposal(conn, principal, candidate, state, observed, before)
        dependencies = dependency_evidence(
            binding['capture'],
            state['target']['canonical_ref'],
            proposal['before'],
            proposal['after'],
            candidate_root=Path(_brain(principal)),
        )
        pins = self._pins(candidate_id, candidate, definition, observed, dependencies)
        references = [
            {'kind': 'candidate', 'id': candidate_id},
            {'kind': 'baseline_revision', 'id': candidate['base_revision_id']},
            {'kind': 'protected_context', 'id': definition['baseline_context_hash']},
            *({'kind': 'dependency', 'id': node['ref']} for node in dependencies['nodes']),
        ]
        review_input = {
            'version': 1,
            'kind': 'authorized_semantic_review',
            'binding': pins,
            'candidate': {
                'id': candidate_id,
                'before': proposal['before'].decode('utf-8'),
                'after': proposal['after'].decode('utf-8'),
                'patch': proposal['patch'],
                'semantic_status': 'unreviewed',
            },
            'protected_context': binding['capture']['baseline_context'],
            'dependencies': dependencies,
            'engine_config': binding['engine_config'],
            'source_refs': references,
            'business_proof': False,
        }
        # Encoding checks size and that no credential slipped in; the bytes are thrown away.
        input_bytes(review_input)
        self.plans.host._snapshot_observe(principal, binding)
        with self._reading() as conn:
            authoring._guard(conn, principal, state, observed)
        return {
            'candidate': dict(candidate),
            'prepared': prepared,
            'authoring': state,
            'observed': observed,
            'data': review_input,
            'binding': pins,
            'dependencies': dependencies,
        }

    def _expect_unchanged(self, principal, candidate_id, generation, snapshot, code, **options):
        """Capture the input once more and raise `code` if it differs from `snapshot`."""
        again = self._snapshot(principal, candidate_id, generation, **options)
        _require(again == snapshot, code)

    def _fence(self, conn, principal, snapshot, generation, *, unsealed=True):
        self._open()
        assert_installed(conn)
        brain = _brain(principal)
        definition = snapshot['prepared'][0]
        experiment = self.plans.records._row(conn, brain, definition['experiment_id'])
        phases = _UNSEALED_PHASES if unsealed else _ANY_REVIEW_PHASE
        _require(
            experiment['generation'] == generation
            and experiment['phase'] in phases
            and experiment['definition_hash'] == IM._hash(definition),
            'semantic_experiment_changed',
        )
        if unsealed:
            sealed = conn.execute(_SELECTION_SQL, (brain, experiment['id'])).fetchone()
            _require(not sealed, 'experiment_sealed')
        self.plans.records._bound_in(conn, brain, definition, definition['context_generation'])
        candidate = self.plans.authoring.records._row(conn, brain, snapshot['candidate']['id'])
        _require(dict(candidate) == snapshot['candidate'], 'semantic_candidate_changed')
        authority = self.plans.authoring._state(
            conn,
            principal,
            experiment['id'],
            candidate['target_id'],
            candidate['base_revision_id'],
            candidate['base_hash'],
        )
        _require(authority == snapshot['authoring'], 'semantic_authority_changed')

    # Running the review.

    @staticmethod
    def _start_key(brain, event_key) -> str:
        return _scoped_key('semantic-start-', brain, event_key)

    def _earlier_start(self, conn, principal, brain, payload, event_key):
        """Replay of a finished review or of an already recorded start, else None."""
        finished = self.assets._replay(conn, brain, event_key, _REVIEW_EVENT, payload)
        if finished is not None:
            return finished
        start_key = self._start_key(brain, event_key)
        started = self.assets._replay(conn, brain, start_key, _START_EVENT, payload)
        if started is None:
            return None
        operation = self.execution._row(conn, principal, started['operation_id'])
        return {**started, 'status': 'operation_recorded', 'operation_status': operation['status']}

    def _bound_adapter(self, principal, brain, payload, event_key, snapshot):
        generation = payload['expected_generation']

        def still_current(conn, _joined):
            # Fence, recapture, fence, and all of it twice, so a change racing the native call
            # is caught on either side.
            for _round in range(2):
                self._fence(conn, principal, snapshot, generation)
                self._expect_unchanged(
                    principal,
                    payload['candidate_id'],
                    generation,
                    snapshot,
                    'semantic_input_changed',
                )
                self._fence(conn, principal, snapshot, generation)
            return 'allow'

        admission = {
            'version': 1,
            'kind': 'semantic_review_admission',
            'brain_id': brain,
            'event_key_hash': IM._hash(event_key),
            'request_hash': IM._hash(payload),
            'authority_hash': IM._hash([snapshot['binding'], IM._hash(snapshot['data'])]),
        }
        engine_config = snapshot['prepared'][1]['engine_config']
        adapter = ClaudeOperationAdapter(engine_config)
        adapter.bind_native_authority(
            self.assets, principal, scope_hash=IM._hash(admission), current=still_current
        )
        return adapter

    def _begin(self, principal, payload, event_key) -> dict:
        brain = _brain(principal)
        candidate_id = payload['candidate_id']
        generation = payload['expected_generation']
        with self._reading() as conn:
            earlier = self._earlier_start(conn, principal, brain, payload, event_key)
            if earlier is not None:
                return {'replay': earlier}
            asked_before = conn.execute(_PRIOR_REQUEST_SQL, (brain, candidate_id)).fetchone()
            _require(not asked_before, 'semantic_already_requested')
            assert_installed(conn)
        snapshot = self._snapshot(principal, candidate_id, generation)
        self._open()
        support = self._bound_adapter(principal, brain, payload, event_key, snapshot).verify()
        if not (type(support) is dict and support.get('supported') is True):
            raise ValueError('operation_native_unavailable')
        input_hash = self.blobs.write(brain, input_bytes(snapshot['data']))
        self._expect_unchanged(
            principal, candidate_id, generation, snapshot, 'semantic_input_changed'
        )
        start_key = self._start_key(brain, event_key)
        with self._writing() as conn:
            started = self.assets._replay(conn, brain, start_key, _START_EVENT, payload)
            if started is not None:
                return {'replay': {**started, 'status': 'operation_recorded'}}
            self._fence(conn, principal, snapshot, generation)
            pins = snapshot['binding']
            request = {
                'version': 1,
                'experiment_id': pins['experiment_id'],
                'context_id': pins['context_id'],
                'definition_hash': pins['definition_hash'],
                'kind': 'semantic',
                'role': 'semantic_reviewer',
                'purpose': 'improve_evaluate',
                'candidate_id': candidate_id,
                'parent_id': None,
                'input_hash': input_hash,
            }
            operation = self.execution.records._create_in(
                conn,
                principal,
                request,
                input_hash,
                expected_generation=generation,
                event_key=_scoped_key('semantic-operation-', brain, event_key),
            )
            started = {
                'candidate_id': candidate_id,
                'experiment_id': pins['experiment_id'],
                'operation_id': operation['operation_id'],
                'input_hash': input_hash,
                'generation': generation + 1,
            }
            self.assets._event(conn, principal, start_key, _START_EVENT, payload, started)
            return {'snapshot': snapshot, **started}

    def _recapture(self, principal, candidate_id, opening) -> dict:
        """Capture again at the generation the review began with; it must match the original."""
        fresh = self._snapshot(principal, candidate_id, opening['generation'])
        _require(fresh == opening['snapshot'], 'semantic_source_changed')
        return fresh

    @staticmethod
    def _native_refs(product) -> dict:
        report = product['report']
        return {
            'result_hash': product['record']['result_hash'],
            'input_hash': product['row']['input_hash'],
            'artifact_hash': report['artifact']['hash'],
            'installation_hash': report['installation']['hash'],
            'call_id': product['call']['id'],
            'trace_hash': IM._hash(report['trace_hashes']),
        }

    def _publish(self, principal, payload, event_key, opening, product) -> dict:
        brain = _brain(principal)
        candidate_id = payload['candidate_id']
        snapshot = self._recapture(principal, candidate_id, opening)
        operation, record, report = product['row'], product['record'], product['report']
        _require(
            operation['candidate_id'] == candidate_id
            and operation['input_hash'] == IM._hash(snapshot['data']),
            'semantic_input_changed',
        )
        try:
            assessment = semantic_output(product['raw'], snapshot['data'])
        except _BAD_ANSWER:
            return self._invalid_output(principal, payload, event_key, opening, product)
        verdict = combined_verdict(
            assessment['verdict'], snapshot['dependencies']['verdict'], report['verdict']
        )
        evidence = {
            'version': 1,
            'candidate_id': candidate_id,
            'binding': snapshot['binding'],
            'assessment': assessment,
            'dependencies': snapshot['dependencies'],
            'operation_id': operation['id'],
            'result_id': record['id'],
            **_native_report_evidence(report),
            'native_refs': self._native_refs(product),
            'usage': report['usage'],
            'verdict': verdict,
            'business_proof': False,
            'semantic_status': 'unreviewed',
        }
        evidence_blob = self.blobs.write(brain, input_bytes(evidence))
        pins_blob = self.blobs.write(brain, input_bytes(snapshot['binding']))
        self._expect_unchanged(
            principal, candidate_id, opening['generation'], snapshot, 'semantic_source_changed'
        )
        assessment_hash = IM._hash(assessment)
        with self._writing() as conn:
            finished = self.assets._replay(conn, brain, event_key, _REVIEW_EVENT, payload)
            if finished is not None:
                return finished
            self._fence(conn, principal, snapshot, opening['generation'])
            self._product_fence(conn, principal, product)
            receipt_id = f'isr_{secrets.token_hex(12)}'
            conn.execute(
                _RECEIPT_INSERT_SQL,
                (
                    receipt_id,
                    brain,
                    opening['experiment_id'],
                    candidate_id,
                    operation['id'],
                    record['id'],
                    IM._hash(snapshot['binding']),
                    pins_blob,
                    assessment_hash,
                    evidence_blob,
                    time.time(),
                ),
            )
            published = {
                'receipt_id': receipt_id,
                'candidate_id': candidate_id,
                'operation_id': operation['id'],
                'result_id': record['id'],
                'binding_hash': pins_blob,
                'assessment_hash': assessment_hash,
                'blob_hash': evidence_blob,
                'verdict': verdict,
                'native_verdict': report['verdict'],
                'semantic_status': 'unreviewed',
            }
            self.assets._event(conn, principal, event_key, _REVIEW_EVENT, payload, published)
            return published

    def _invalid_output(self, principal, payload, event_key, opening, product) -> dict:
        # The finished native call is kept untouched but does not count as a review: no
        # assessment is made up, no receipt is written and nothing is retried.
        snapshot = self._recapture(principal, payload['candidate_id'], opening)
        brain = _brain(principal)
        with self._writing() as conn:
            finished = self.assets._replay(conn, brain, event_key, _REVIEW_EVENT, payload)
            if finished is not None:
                return finished
            self._fence(conn, principal, snapshot, opening['generation'])
            self._product_fence(conn, principal, product)
            outcome = {
                'candidate_id': payload['candidate_id'],
                'experiment_id': opening['experiment_id'],
                'operation_id': product['row']['id'],
                'result_id': product['record']['id'],
                'status': 'invalid_output',
                'native_verdict': product['report']['verdict'],
                'business_proof': False,
            }
            self.assets._event(conn, principal, event_key, _REVIEW_EVENT, payload, outcome)
            return outcome

    async def _cancel_if_closed(self, principal, operation_id) -> None:
        """A service shut down mid-review must not leave its native operation running."""
        if not self._closed:
            return
        operation = await asyncio.to_thread(self.execution.get, principal, operation_id)
        if operation['status'] not in TERMINAL:
            await _settled_call(
                self.execution.cancel,
                principal,
                operation_id,
                expected_generation=operation['generation'],
                event_key=_scoped_key('semantic-close-', _brain(principal), operation_id),
            )

    async def _review(self, principal, payload, event_key) -> dict:
        opening = await _settled_call(self._begin, principal, payload, event_key)
        if 'replay' in opening:
            return opening['replay']
        operation_id = opening['operation_id']
        try:
            self._open()
            await self.tasks.start(
                principal,
                operation_id,
                expected_generation=1,
                event_key=_scoped_key('semantic-native-', _brain(principal), event_key),
            )
            joined = await self.tasks.join(principal, operation_id)
            self._open()
            _require(joined['status'] == 'completed', 'semantic_native_incomplete')
            product = await _settled_call(self._read_product, principal, operation_id)
            return await _settled_call(
                self._publish, principal, payload, event_key, opening, product
            )
        finally:
            await self._cancel_if_closed(principal, operation_id)

    async def review(self, principal, candidate_id, *, expected_generation, event_key) -> dict:
        self._bind()
        self._open()
        _identifier(candidate_id)
        _generation(expected_generation)
        if type(event_key) is not str or len(event_key) not in _EVENT_KEY_LENGTH:
            raise ValueError('invalid_event_key')
        with self._reading() as conn:
            candidate = self.plans.authoring.records._row(conn, _brain(principal), candidate_id)
        payload = dict(candidate_id=candidate_id, expected_generation=expected_generation)
        return await self._run_owned(
            principal,
            candidate['experiment_id'],
            event_key,
            payload,
            lambda: self._review(principal, payload, event_key),
        )

    # Reading evidence back.

    @staticmethod
    def _owner_decision(conn, brain, metadata):
        """Newest owner arbitration recorded for this exact receipt and binding, or None."""
        decided = [json.loads(row[0]) for row in conn.execute(_ARBITRATIONS_SQL, (brain,))]
        relevant = [
            item
            for item in decided
            if item['receipt_id'] == metadata['receipt_id']
            and item['binding_hash'] == metadata['binding_hash']
        ]
        return relevant[-1] if relevant else None

    def _with_owner_reason(self, brain, decision) -> dict:
        stored = json.loads(self.blobs.read(brain, decision['reason_blob_hash']))
        _require(
            IM._hash(stored) == decision['reason_blob_hash'] and set(stored) == {'reason'},
            'semantic_owner_reason_changed',
        )
        return {**decision, 'reason': stored['reason']}

    def _current_generation(self, conn, brain, candidate_id, expected_generation):
        candidate = self.plans.authoring.records._row(conn, brain, candidate_id)
        generation = self.plans.records._row(conn, brain, candidate['experiment_id'])['generation']
        _check_optional_generation(expected_generation)
        _require(
            expected_generation in (None, generation),
            'experiment_state_stale',
        )
        return generation

    def current_evidence(
        self, principal, candidate_id, receipt_id=None, *, expected_generation=None
    ) -> dict:
        with self._reading() as conn:
            self.records.row(conn, principal, candidate_id, receipt_id)
            brain = _brain(principal)
            generation = self._current_generation(conn, brain, candidate_id, expected_generation)
        snapshot = self._snapshot(principal, candidate_id, generation, unsealed=False)
        metadata, evidence = self.records.read(principal, candidate_id, receipt_id)
        _require(
            evidence['binding'] == snapshot['binding']
            and evidence['dependencies'] == snapshot['dependencies'],
            'semantic_evidence_stale',
        )
        with self._reading() as conn:
            self._fence(conn, principal, snapshot, generation, unsealed=False)
            product = self._product(conn, principal, evidence['operation_id'])
            stored_native = {key: evidence[key] for key in _NATIVE_FIELDS if key in evidence}
            _require(
                product['record']['id'] == metadata['result_id']
                and product['record']['result_hash'] == evidence['native_refs']['result_hash']
                and product['row']['input_hash'] == IM._hash(snapshot['data'])
                and evidence['assessment'] == semantic_output(product['raw'], snapshot['data'])
                and stored_native == _native_report_evidence(product['report']),
                'semantic_native_evidence_changed',
            )
            owner = self._owner_decision(conn, brain, metadata)
        if owner is not None:
            owner = self._with_owner_reason(brain, owner)
        # Reading the product and the owner's reason takes a while and the source may have moved
        # since the first capture, so capture once more and fence again before answering.
        self._expect_unchanged(
            principal, candidate_id, generation, snapshot, 'semantic_evidence_stale', unsealed=False
        )
        with self._reading() as conn:
            self._fence(conn, principal, snapshot, generation, unsealed=False)
            self._product_fence(conn, principal, product)
        overall = combined_verdict(
            evidence['assessment']['verdict'],
            evidence['dependencies']['verdict'],
            evidence['native_verdict'],
            owner['verdict'] if owner else None,
        )
        return {**evidence, **metadata, 'owner_assessment': owner, 'verdict': overall}

    # The owner's arbitration.

    def arbitrate(
        self,
        principal,
        candidate_id,
        receipt_id,
        *,
        verdict,
        reason,
        expected_binding_hash,
        event_key,
        expected_generation=None,
    ) -> dict:
        from improvement_cases import _text, _digest

        brain = _brain(principal)
        for identifier in (candidate_id, receipt_id):
            _identifier(identifier)
        _digest(expected_binding_hash)
        _text(reason, _REASON_LIMIT)
        if verdict not in _OWNER_CHOICES:
            raise ValueError('invalid_semantic_owner_verdict')
        payload = dict(
            candidate_id=candidate_id,
            receipt_id=receipt_id,
            verdict=verdict,
            reason=reason,
            binding_hash=expected_binding_hash,
        )
        _check_optional_generation(expected_generation)
        if expected_generation is not None:
            payload.update(expected_generation=expected_generation)
        with self._reading() as conn:
            earlier = self.assets._replay(conn, brain, event_key, _ARBITRATION_EVENT, payload)
        if earlier is not None:
            return earlier
        current = self.current_evidence(
            principal, candidate_id, receipt_id, expected_generation=expected_generation
        )
        moved = 'semantic_arbitration_binding_changed'
        _require(current['binding_hash'] == expected_binding_hash, moved)
        with self._reading() as conn:
            experiment = self.plans.records._row(conn, brain, current['binding']['experiment_id'])
        generation = experiment['generation']
        _require(expected_generation in (None, generation), 'experiment_state_stale')
        snapshot = self._snapshot(principal, candidate_id, generation)
        _require(snapshot['binding'] == current['binding'], moved)
        product = self._read_product(principal, identifier=current['operation_id'])
        _require(
            product['record']['id'] == current['result_id'], 'semantic_arbitration_result_changed'
        )
        reason_blob = self.blobs.write(brain, input_bytes(dict(reason=reason)))
        self._expect_unchanged(principal, candidate_id, generation, snapshot, moved)
        with self._writing() as conn:
            earlier = self.assets._replay(conn, brain, event_key, _ARBITRATION_EVENT, payload)
            if earlier is not None:
                return earlier
            self._fence(conn, principal, snapshot, generation)
            self._product_fence(conn, principal, product)
            # The reason lives in its own blob; the event records only that blob's hash.
            decision = {key: value for key, value in payload.items() if key != 'reason'}
            decision.update(
                reason_blob_hash=reason_blob,
                actor=principal.by,
                arbitration_hash=IM._hash([brain, event_key, payload]),
            )
            self.assets._event(conn, principal, event_key, _ARBITRATION_EVENT, payload, decision)
            return decision
