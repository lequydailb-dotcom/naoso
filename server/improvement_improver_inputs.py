"""Build the improver's model input from a real, sealed tuning preparation (host side only).

Everything comes from the sealed preparation itself: no private evaluator API, no native
query, no full recipe library and no artifact picked by the caller. Publishing the model
input and recording the tuning exposure happen behind one final compare-and-set.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing

import improvement_cases as IC
import improvement_generation_protocol as generation_protocol
import improvement_preparation_lineage as lineage
import improvement_skill_patch as skill_patch
import improvement_store as IM
import improvement_trial_evidence as trial_evidence
import improvement_tuning_history as tuning_history
from improvement_comparison_plans import ExperimentPlans
from improvement_experiments import _generation, _identifier
from improvement_preparation import PreparationService
from improvement_result_domain import require_product_report
from improvement_trial_records import _brain

# Engine event types the improver may see, and the only fields kept from each.
_VISIBLE_EVENT_FIELDS = {
    event_type: tuple(names.split())
    for event_type, names in (
        ('tool_call', 'id name'),
        ('tool_result', 'id is_error'),
        ('tool_denied', 'name reason tool_use_id'),
        ('error', 'status error_type code'),
        ('observation', 'model message_id usage session_id error'),
        ('usage', 'usage cost_usd model_usage session_id duration_ms duration_api_ms num_turns'),
        ('terminal', 'subtype is_error artifact_status session_id'),
        ('artifact', 'hash'),
        ('installation_receipt', 'hash'),
    )
}
_NATIVE_SYSTEM_DATA = ('session_id', 'model', 'tools')
_FIXTURE_FIELDS = ('sequence', 'status', 'snapshot_id', 'capability_id')
_OTHER_PACKET_FIELDS = ('capability_hash', 'tool_denials', 'reason', 'error_type')
# Worker packets (native observation v2) whose body is projected; anything else is withheld.
_WORKER_BODY_TYPES = frozenset(
    {
        'engine_event',
        'fixture_event',
        'worker_ready',
        'engine_start_requested',
        'worker_complete',
        'worker_error',
    }
)
_CRITERION_FIELDS = ('id', 'category', 'critical', 'verdict')
_INDEPENDENT_CHECK_KINDS = ('host_checker', 'command_ok')
_MANDATORY_FIELDS = ('id', 'verdict', 'reason')
_SOURCE_PIN_FIELDS = (
    'scope_hash',
    'grant_hash',
    'policy_version',
    'context_generation',
    'binding_hash',
    'evaluator',
)
_CANDIDATE_LIMIT = 2
_TRACE_COVERAGE = {
    'reasoning': 'withheld',
    'tool_payload': 'not_recorded_by_current_profile',
    'timing': 'when_observed',
}


def _conflict_unless(condition, code: str) -> None:
    """Raise the store's conflict error with this code when the condition does not hold."""
    if not condition:
        raise IM.ConflictError(code)


def _pick(source: dict, fields) -> dict:
    """The listed fields that exist in source, in the listed order."""
    return {name: source[name] for name in fields if name in source}


def _bytes(blobs, brain_id, content_hash):
    """Read a blob and insist it still hashes to the digest it was stored under."""
    content = blobs.read(brain_id, content_hash)
    intact = type(content) is bytes and hashlib.sha256(content).hexdigest() == content_hash
    _conflict_unless(intact, 'improver_evidence_changed')
    return content


def _criterion_view(criterion: dict) -> dict:
    view = {name: criterion[name] for name in _CRITERION_FIELDS}
    kind = criterion['kind']
    view['kind'] = 'independent_check' if kind in _INDEPENDENT_CHECK_KINDS else kind
    return view


def _assessment(product_report):
    """Typed verdicts only.

    Checker reasons and evidence may quote answers the evaluator keeps private, so neither
    free-form checker feedback nor private contract settings are passed on.
    """
    require_product_report(product_report)
    evaluation = product_report['evaluation']
    criteria = [_criterion_view(criterion) for criterion in evaluation['criteria']]
    mandatory = [
        {name: record[name] for name in _MANDATORY_FIELDS} for record in product_report['mandatory']
    ]
    natively_clean = bool(mandatory) and all(record['verdict'] == 'pass' for record in mandatory)
    usage = product_report['usage']
    defect = 'unknown'
    if natively_clean and evaluation['verdict'] == 'fail':
        defect = 'eligible_for_analysis'
    return {
        'execution_status': product_report['execution_status'],
        'native_records': mandatory,
        'evaluation': criteria,
        'target_defect': defect,
        'usage': usage,
        'usage_coverage': usage['coverage']['status'],
        'business_proof': False,
        'reasoning_observation': 'unknown',
    }


def _is_positive_int(value) -> bool:
    return type(value) is int and value >= 1


def _withheld(reason: str) -> dict:
    return {'type': 'withheld', 'reason': reason}


def _project_native_v2(packet):
    # The caller has already authenticated the stored history and the result/trace hashes.
    # What comes out is a derived model-input view, never a legacy wire record.
    source = packet.get('source')
    body = packet.get('body')
    well_formed = (
        source in ('worker', 'guardian')
        and type(body) is dict
        and _is_positive_int(packet.get('sequence'))
        and _is_positive_int(packet.get('source_sequence'))
    )
    if not well_formed:
        raise ValueError('invalid_improver_native_projection')
    if source == 'worker' and body.get('type') in _WORKER_BODY_TYPES:
        observation = project_packet(body)
    else:
        observation = _withheld('native_control_metadata')
    return {
        'type': 'native_observation2_projection',
        'sequence': packet['sequence'],
        'source': source,
        'source_sequence': packet['source_sequence'],
        'observation': observation,
    }


def _project_engine_event(kind, event):
    event_type = event.get('type')
    if event_type == 'native_system':
        data = _pick(event.get('data', {}), _NATIVE_SYSTEM_DATA)
        system = {'type': 'native_system', 'subtype': event.get('subtype'), 'data': data}
        return {'type': kind, 'event': system}
    fields = _VISIBLE_EVENT_FIELDS.get(event_type)
    if fields is None:
        return _withheld('outside_authorized_trace_projection')
    kept = {'type': event['type']}
    kept.update(_pick(event, fields))
    return {'type': kind, 'event': kept}


def project_packet(packet):
    """Keep observable tool, error, timing and result metadata; reasoning text never passes."""
    version = packet.get('version')
    if type(version) is int and version == 2:
        return _project_native_v2(packet)
    packet_type = packet['type']
    if packet_type == 'engine_event':
        return _project_engine_event(packet_type, packet['event'])
    if packet_type == 'fixture_event':
        return {'type': packet_type, 'event': _pick(packet['event'], _FIXTURE_FIELDS)}
    projected = {'type': packet_type}
    projected.update(_pick(packet, _OTHER_PACKET_FIELDS))
    return projected


def _trace_matches(records, summary) -> bool:
    """Stored trace rows agree with the report's count, ordering, last sequence and hash."""
    if len(records) != summary['count'] or not records:
        return False
    for expected, record in enumerate(records, 1):
        if record['late'] or record['sequence'] != expected:
            return False
    if records[-1]['sequence'] != summary['last_sequence']:
        return False
    pairs = [[record['sequence'], record['payload_hash']] for record in records]
    return IM._hash(pairs) == summary['hash']


class ImproverInputs:
    """Assembles, checks and publishes the improver's model input for one experiment."""

    def __init__(self, plans):
        if type(plans) is not ExperimentPlans:
            raise TypeError('concrete_improver_plans_required')
        self.plans = plans
        self.host = plans.host
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.preparation = PreparationService(plans)

    @staticmethod
    def _holdout(db, brain_id, case_set_id):
        import improvement_experiment_qualification as qualification

        qualification.require_tuning_families(db, brain_id, case_set_id)

    def _observe_sources(self, principal, binding):
        self.host._snapshot_observe(principal, binding)

    @staticmethod
    def _candidate_rows(db, experiment_id, brain_id):
        cursor = db.execute(
            'SELECT id,ordinal FROM improvement_skill_candidates '
            'WHERE experiment_id=? AND brain_id=? ORDER BY ordinal',
            (experiment_id, brain_id),
        )
        return [dict(row) for row in cursor]

    def _snapshot(self, db, principal, experiment_id, generation):
        brain_id = _brain(principal)
        record, prepared = self.plans._state(
            db, principal, experiment_id, generation, unsealed=True, source_split='tuning'
        )
        _conflict_unless(record['phase'] == 'proposing', 'improver_preparation_incomplete')
        definition = prepared[0]
        self._holdout(db, brain_id, definition['case_set_id'])
        history = tuning_history.sealed_history(self, db, principal, experiment_id, generation)
        authoring = self.plans.authoring._state(
            db,
            principal,
            experiment_id,
            definition['target_id'],
            definition['base_revision_id'],
            definition['base_hash'],
        )
        candidates = self._candidate_rows(db, experiment_id, brain_id)
        _conflict_unless(len(candidates) <= _CANDIDATE_LIMIT, 'improver_candidate_limit_changed')
        snapshot = {'prepared': prepared}
        snapshot.update(history)
        snapshot['authoring'] = authoring
        snapshot['candidates'] = candidates
        return snapshot

    def _artifact_view(self, brain_id, stored, report):
        if stored is None:
            _conflict_unless(report['artifact_hash'] is None, 'improver_artifact_changed')
            return None
        content = _bytes(self.blobs, brain_id, stored['content_hash'])
        unchanged = (
            stored['content_hash'] == report['artifact_hash']
            and len(content) == stored['byte_size']
        )
        _conflict_unless(unchanged, 'improver_artifact_changed')
        return {
            'hash': stored['content_hash'],
            'path': stored['path'],
            'content': content.decode('utf-8'),
        }

    def _receipt_view(self, brain_id, stored):
        if stored is None:
            return None
        import improvement_trial_checks as trial_checks

        fields = json.loads(_bytes(self.blobs, brain_id, stored['content_hash']))
        allowed = sorted(trial_checks._RECEIPT_FIELDS)
        return {'hash': stored['content_hash'], 'content': _pick(fields, allowed)}

    def _projected_trace(self, brain_id, trace_rows):
        projected = []
        for row in trace_rows:
            packet = trial_evidence.decode_trace(self.blobs, brain_id, row)
            projected.append(
                {
                    'sequence': row['sequence'],
                    'payload_hash': row['payload_hash'],
                    'observed_at': row['created_at'],
                    'observation': project_packet(packet),
                }
            )
        return projected

    def _tuning_entry(self, db, principal, brain_id, link, ref, evidence):
        trials = self.preparation.trials
        cases = trials.cases
        trial_request = json.loads(link['request_json'])
        lineage.load_preparation_lineage(
            db,
            brain_id,
            trial_request,
            blobs=self.blobs,
            current=False,
            require_link=True,
            trial_id=link['trial_id'],
        )
        case_row = cases._case(db, brain_id, trial_request['case_set_id'], trial_request['case_id'])
        if case_row['split'] != 'tuning':
            raise PermissionError('improver_non_tuning_case')
        # _solver only loads the exact case snapshots; answers stay closed.
        solver_case = cases._solver(db, brain_id, case_row)
        result_report = trials.read_result(
            principal, ref['trial_id'], ref['attempt'], result_id=ref['result_id']
        )
        require_product_report(result_report)
        expected_hash = ref['result_hash']
        result_intact = (
            IM._hash(result_report) == expected_hash and ref['blob_hash'] == expected_hash
        )
        _conflict_unless(result_intact, 'improver_result_changed')
        trace_rows = evidence['trace']
        _conflict_unless(
            _trace_matches(trace_rows, result_report['trace']), 'improver_trace_changed'
        )
        trace = self._projected_trace(brain_id, trace_rows)
        artifact = self._artifact_view(brain_id, evidence['artifacts'], result_report)
        receipt = self._receipt_view(brain_id, evidence['receipts'])
        return {
            'ref': ref,
            'case': solver_case,
            'repeat': trial_request['repeat'],
            'artifact': artifact,
            'receipt': receipt,
            'trace': trace,
            'assessment': _assessment(result_report),
            'trace_coverage': dict(_TRACE_COVERAGE),
        }

    def _tuning(self, db, principal, snapshot):
        brain_id = _brain(principal)
        triples = zip(
            snapshot['links'], snapshot['completion']['result_refs'], snapshot['evidence']
        )
        return [
            self._tuning_entry(db, principal, brain_id, link, ref, evidence)
            for link, ref, evidence in triples
        ]

    @staticmethod
    def _model_input(experiment_id, snapshot, tuning_rows, sources):
        definition = sources['definition']
        binding = sources['binding']
        baseline_bytes = sources['baseline']
        completion = snapshot['completion']
        capture = binding['capture']
        return {
            'version': 1,
            'kind': 'authorized_tuning',
            'experiment_id': experiment_id,
            'definition_hash': IM._hash(definition),
            'context_id': definition['context_id'],
            'preparation': completion,
            'engine_config': binding['engine_config'],
            'source_pins': {name: definition[name] for name in _SOURCE_PIN_FIELDS},
            'baseline': {
                'target_id': definition['target_id'],
                'revision_id': definition['base_revision_id'],
                'hash': definition['base_hash'],
                'content': baseline_bytes.decode('utf-8'),
                'layout': skill_patch.body_layout(baseline_bytes),
                'source_authority_hash': sources['authority']['source_authority_hash'],
            },
            'baseline_context': capture['baseline_context'],
            'public_contract': IC.public_contract(sources['contract']),
            'tuning': tuning_rows,
            'candidate_limit': _CANDIDATE_LIMIT - len(snapshot['candidates']),
            'evidence_refs': [
                {'kind': 'tuning_trial', 'id': ref['trial_id']} for ref in completion['result_refs']
            ],
            'recipes': [],
            'recipe_coverage': 'no_separate_scoped_recipe_grant',
            'evidence_class': 'technical',
        }

    def _require_unchanged(self, db, principal, experiment_id, generation, expected):
        current = self._snapshot(db, principal, experiment_id, generation)
        _conflict_unless(current == expected, 'improver_authority_changed')

    @staticmethod
    def _record_exposure(db, brain_id, case_set_id):
        families = db.execute(
            'SELECT DISTINCT fingerprint FROM improvement_case_families '
            "WHERE brain_id=? AND case_set_id=? AND split='tuning'",
            (brain_id, case_set_id),
        )
        for family in families:
            db.execute(
                'INSERT OR IGNORE INTO improvement_case_exposures VALUES(?,?,?,?)',
                (brain_id, family[0], case_set_id, time.time()),
            )

    def _read_sealed(self, principal, experiment_id, generation, brain_id):
        """Snapshot, tuning rows and contract, all read on one plain connection."""
        with closing(self.store._conn()) as db:
            snapshot = self._snapshot(db, principal, experiment_id, generation)
            tuning_rows = self._tuning(db, principal, snapshot)
            definition = snapshot['prepared'][0]
            contract_row = IC.CaseStore._row(
                db, 'improvement_contracts', brain_id, definition['contract_id']
            )
            contract = json.loads(contract_row['contract_json'])
        return snapshot, tuning_rows, contract

    def build(self, principal, experiment_id, *, expected_generation):
        brain_id = _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        records = self.plans.records
        records._available()
        snapshot, tuning_rows, contract = self._read_sealed(
            principal, experiment_id, expected_generation, brain_id
        )
        definition, binding = snapshot['prepared'][:2]
        authority, baseline_bytes = self.plans.authoring.observe(
            principal, snapshot['authoring']['target']
        )
        self._observe_sources(principal, binding)
        sources = {
            'definition': definition,
            'binding': binding,
            'contract': contract,
            'authority': authority,
            'baseline': baseline_bytes,
        }
        data = self._model_input(experiment_id, snapshot, tuning_rows, sources)
        blob_hash = self.blobs.write(brain_id, generation_protocol.input_bytes(data))
        self._observe_sources(principal, binding)
        with self.store._Tx(self.store) as db:
            self._require_unchanged(db, principal, experiment_id, expected_generation, snapshot)
            self.plans.authoring._guard(db, principal, snapshot['authoring'], authority)
            self._observe_sources(principal, binding)
            # Check SQL state once more, now that every slow source and blob read is behind us.
            self._require_unchanged(db, principal, experiment_id, expected_generation, snapshot)
            saved = {'data': data, 'input_hash': IM._hash(data), 'input_blob_hash': blob_hash}
            request = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
            replay_key = 'improver-input-' + IM._hash([brain_id, request])
            metadata = {
                'input_hash': saved['input_hash'],
                'input_blob_hash': saved['input_blob_hash'],
            }
            replayed = self.assets._replay(db, brain_id, replay_key, 'improver_input', request)
            if replayed is not None:
                _conflict_unless(replayed == metadata, 'improver_input_changed')
                return saved
            self._record_exposure(db, brain_id, definition['case_set_id'])
            self.assets._event(db, principal, replay_key, 'improver_input', request, metadata)
            return saved
