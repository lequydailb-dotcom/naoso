"""Compose input for a two-arm tuning experiment, built and owned by the host.

The result is the encrypted input plus a basis describing where it came from, written as blobs
with one replayable event. Nothing here calls a model, grants a compose allowance or creates a
candidate, bundle, assessment or activation.
"""

from __future__ import annotations

import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_comparison_plans import ExperimentPlans
from improvement_comparison_results import ComparisonResults
from improvement_compose_protocol import render_compose_input
from improvement_experiment_lineage import current_fences
from improvement_experiments import _identifier, _generation
from improvement_generation_protocol import input_bytes
from improvement_improver_inputs import _bytes, project_packet
from improvement_qualification_records import require_product_store
from improvement_result_domain import require_product_report
from improvement_skill_patch import body_layout
from improvement_trial_evidence import decode_trace
from improvement_trial_records import _brain

# Observation rows read per child are capped one above the allowed total, so going over is seen.
_MAX_TRACE_ROWS = 12000
_ARMS_QUERY = (
    'SELECT * FROM improvement_experiment_arms '
    'WHERE experiment_id=? AND brain_id=? ORDER BY ordinal'
)
_CALL_QUERY = 'SELECT * FROM agent_calls WHERE id=?'
_ATTEMPT_ROW_QUERY = (
    'SELECT * FROM improvement_trial_{} WHERE trial_id=? AND brain_id=? AND attempt=?'
)
_TRACE_QUERY = (
    'SELECT * FROM improvement_trial_observations WHERE trial_id=? AND brain_id=? AND attempt=? '
    f'ORDER BY sequence LIMIT {_MAX_TRACE_ROWS + 1}'
)
_SEALED_QUERY = (
    'SELECT 1 FROM improvement_experiment_selections WHERE experiment_id=? AND brain_id=?'
)
_TUNING_FAMILIES_QUERY = (
    'SELECT DISTINCT fingerprint FROM improvement_case_families '
    "WHERE brain_id=? AND case_set_id=? AND split='tuning'"
)
_EXPOSURE_INSERT = 'INSERT OR IGNORE INTO improvement_case_exposures VALUES(?,?,?,?)'
_PUBLISHED_KEYS = ('input_hash', 'input_blob_hash', 'basis_hash', 'basis_blob_hash')


def _fail_when(condition, error, code):
    """Raise `error(code)` when `condition` holds; keeps each guard on one readable line."""
    if condition:
        raise error(code)


def _dict_rows(db, query, params):
    return [dict(found) for found in db.execute(query, params)]


def _base_args(definition):
    """Target, base revision and base hash: the arguments the authoring state is keyed by."""
    return definition['target_id'], definition['base_revision_id'], definition['base_hash']


def _call_is_bound(call, entry, brain_id):
    """True when the recorded agent call really is the finished probe of this attempt."""
    trial, attempt = entry['trial'], entry['attempt']
    if trial['status'] != 'completed' or attempt['status'] != 'completed' or call is None:
        return False
    number = attempt['attempt']
    mirror = 'improvement_trial:' + trial['id']
    wanted = (
        ('status', 'ok'),
        ('brain_id', brain_id),
        ('engine_at', attempt['engine_at']),
        ('attempt', number),
        ('purpose', 'improve_probe'),
        ('reason_ref', mirror + ':attempt:' + str(number)),
        ('mirror_ref', mirror),
    )
    if attempt['engine_at'] is None or any(call[name] != want for name, want in wanted):
        return False
    return call['context_ref'] == 'improvement:' + entry['request']['pins']['experiment_id']


def _public_assessment(product):
    """Verdicts the composer may see; private checker reasons and evidence stay out."""
    evaluation = product['evaluation']
    if product.get('evidence_origin') == 'synthetic_storage_fixture':
        origin = 'synthetic_storage_fixture'
    else:
        origin = 'recorded_product_report'
    return {
        'verdict': evaluation['verdict'],
        'criteria': [
            {name: rule[name] for name in ('id', 'category', 'critical', 'verdict')}
            for rule in evaluation['criteria']
        ],
        'native': [
            {name: rule[name] for name in ('id', 'verdict')} for rule in product['mandatory']
        ],
        'evidence_origin': origin,
        'business_proof': False,
    }


class ComposeInputs:
    def __init__(self, plans):
        _fail_when(type(plans) is not ExperimentPlans, TypeError, 'concrete_compose_plans_required')
        self.plans = plans
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.reports = ComparisonResults(plans)
        self.cases = IC.CaseStore(self.assets)

    @staticmethod
    def _holdout(db, brain_id, value):
        from improvement_experiment_qualification import require_tuning_families

        require_tuning_families(db, brain_id, value['case_set_id'])

    @staticmethod
    def _children(db, brain_id, captured):
        """Load the call, artifact, receipt and trace rows behind every captured attempt."""
        loaded, total_rows = [], 0
        for entry in captured:
            _fail_when(
                entry is None or entry['attempt'] is None,
                PermissionError,
                'compose_tuning_incomplete',
            )
            key = (entry['trial']['id'], brain_id, entry['attempt']['attempt'])
            call = db.execute(_CALL_QUERY, (entry['attempt']['call_id'],)).fetchone()
            _fail_when(
                not _call_is_bound(call, entry, brain_id),
                PermissionError,
                'compose_trial_call_incomplete',
            )
            child = {'call': dict(call)}
            for table in ('artifacts', 'receipts'):
                found = db.execute(_ATTEMPT_ROW_QUERY.format(table), key).fetchone()
                child[table] = dict(found) if found is not None else None
            child['trace'] = _dict_rows(db, _TRACE_QUERY, key)
            total_rows += len(child['trace'])
            _fail_when(
                total_rows > _MAX_TRACE_ROWS, ValueError, 'compose_trace_projection_too_large'
            )
            loaded.append(child)
        return loaded

    def _tuning_comparison(self, db, brain_id, identifier, ordinal, definition):
        saved = self.plans._latest_tuning_report(db, brain_id, identifier, ordinal)
        metadata = self.reports._metadata(db, brain_id, saved['comparison_id'])
        _fail_when(
            metadata['comparison']['kind'] != 'tuning' or metadata['definition'] != definition,
            PermissionError,
            'compose_tuning_unavailable',
        )
        captured = self.reports._snapshot(db, brain_id, metadata)
        children = self._children(db, brain_id, captured)
        return {'saved': saved, 'metadata': metadata, 'captured': captured, 'children': children}

    def _snapshot(self, db, owner, identifier, generation):
        brain_id = _brain(owner)
        require_product_store(self.assets, owner, connection=db)
        experiment, prepared = self.plans._state(
            db, owner, identifier, generation, unsealed=True, source_split='tuning'
        )
        _fail_when(
            experiment['phase'] != 'probing' and experiment['phase'] != 'comparing',
            IM.ConflictError,
            'compose_tuning_incomplete',
        )
        definition = prepared[0]
        self._holdout(db, brain_id, definition)
        arms = _dict_rows(db, _ARMS_QUERY, (identifier, brain_id))
        _fail_when(
            tuple(arm['ordinal'] for arm in arms) != (1, 2),
            PermissionError,
            'compose_two_arms_required',
        )
        authoring = self.plans.authoring
        state = authoring._state(db, owner, identifier, *_base_args(definition))
        candidates = [
            dict(authoring.records._row(db, brain_id, arm['candidate_id'])) for arm in arms
        ]
        comparisons = [
            self._tuning_comparison(db, brain_id, identifier, arm['ordinal'], definition)
            for arm in arms
        ]
        return {
            'experiment': dict(experiment),
            'prepared': prepared,
            'authoring': state,
            'arms': arms,
            'candidates': candidates,
            'comparisons': comparisons,
        }

    def _fence(self, db, owner, snap):
        """Compare current SQL state with `snap` and refuse any drift.

        Uses SQL only, so it is cheap to repeat after each slow blob, source or policy read.
        """
        brain_id = _brain(owner)
        definition = snap['prepared'][0]
        require_product_store(self.assets, owner, connection=db)
        records = self.plans.records
        experiment = records._row(db, brain_id, definition['experiment_id'])
        _fail_when(
            dict(experiment) != snap['experiment'], IM.ConflictError, 'compose_experiment_changed'
        )
        records._bound_in(db, brain_id, definition, definition['context_generation'])
        self._holdout(db, brain_id, definition)
        experiment_id = experiment['id']
        _fail_when(
            db.execute(_SEALED_QUERY, (experiment_id, brain_id)).fetchone(),
            IM.ConflictError,
            'experiment_sealed',
        )
        authoring = self.plans.authoring
        current_arms = _dict_rows(db, _ARMS_QUERY, (experiment_id, brain_id))
        if current_arms != snap['arms'] or snap['authoring'] != authoring._state(
            db, owner, experiment_id, *_base_args(definition)
        ):
            raise IM.ConflictError('compose_authority_changed')
        for candidate in snap['candidates']:
            current = authoring.records._row(db, brain_id, candidate['id'])
            _fail_when(dict(current) != candidate, IM.ConflictError, 'compose_candidate_changed')
        for comparison in snap['comparisons']:
            metadata = comparison['metadata']
            current_fences(db, brain_id, metadata)
            captured = self.reports._snapshot(db, brain_id, metadata)
            ordinal = metadata['comparison']['ordinal']
            latest = self.plans._latest_tuning_report(db, brain_id, experiment_id, ordinal)
            if (
                latest != comparison['saved']
                or captured != comparison['captured']
                or self._children(db, brain_id, captured) != comparison['children']
            ):
                raise IM.ConflictError('compose_tuning_changed')
        require_product_store(self.assets, owner, connection=db)

    def _bound_trace(self, brain_id, rows, product):
        """Project the stored trace when the report binds one; an unbound trace stays empty."""
        if 'trace' not in product:
            return []
        summary = {
            'count': len(rows),
            'last_sequence': rows[-1]['sequence'] if rows else 0,
            'hash': IM._hash([[row['sequence'], row['payload_hash']] for row in rows]),
        }
        gapless = all(
            not row['late'] and row['sequence'] == position for position, row in enumerate(rows, 1)
        )
        _fail_when(
            not rows or not gapless or summary != product['trace'],
            AssetUnavailable,
            'compose_trace_changed',
        )
        projected = []
        for row in rows:
            packet = project_packet(decode_trace(self.blobs, brain_id, row))
            projected.append(
                {
                    'sequence': row['sequence'],
                    'payload_hash': row['payload_hash'],
                    'observation': packet,
                }
            )
        return projected

    def _observations(self, db, owner, comparison, report):
        brain_id = _brain(owner)
        candidate_id = comparison['metadata']['arm']['candidate_id']
        grouped = []
        paired = zip(comparison['captured'], comparison['children'], report['result_refs'])
        for entry, child, (_, result_id, result_hash) in paired:
            _fail_when(result_id is None, PermissionError, 'compose_tuning_incomplete')
            trial_id, number = entry['trial']['id'], entry['attempt']['attempt']
            request = entry['request']
            result = self.reports._result_row(brain_id, trial_id, result_id, result_hash)
            product = self.reports.results.read(owner, trial_id, number, result_id=result_id)
            require_product_report(product)
            _fail_when(
                IM._hash(product) != result_hash or result['attempt'] != number,
                AssetUnavailable,
                'compose_tuning_result_changed',
            )
            self.reports._artifact(brain_id, result, product)
            artifact = child['artifacts']
            _fail_when(
                artifact is None or product['artifact_hash'] != artifact['content_hash'],
                AssetUnavailable,
                'compose_artifact_unavailable',
            )
            content = _bytes(self.blobs, brain_id, artifact['content_hash'])
            _fail_when(
                artifact['byte_size'] != len(content), AssetUnavailable, 'compose_artifact_changed'
            )
            case = self.cases._case(db, brain_id, request['case_set_id'], request['case_id'])
            _fail_when(case['split'] != 'tuning', PermissionError, 'compose_tuning_only')
            solver_view = self.cases._solver(db, brain_id, case)
            trace = self._bound_trace(brain_id, child['trace'], product)
            if trace:
                coverage = 'bound_observable_projection'
            else:
                coverage = 'not_bound_by_report'
            # What the composer learns: the exact output, the public case and typed verdicts.
            seen = {
                'case': solver_view,
                'repeat': request['repeat'],
                'artifact': {
                    'path': artifact['path'],
                    'hash': artifact['content_hash'],
                    'content': content.decode('utf-8'),
                },
                'trace': trace,
                'trace_coverage': coverage,
                'assessment': _public_assessment(product),
            }
            variant = 'base' if request['variant'] == 'baseline' else candidate_id
            location = f'result:{result["id"]}:artifact:{artifact["content_hash"]}'
            grouped.append(
                (
                    variant,
                    {
                        'ref': {'kind': 'tuning_trial', 'id': entry['trial']['id']},
                        'location': location,
                        'observed': IM._json(seen),
                    },
                )
            )
        return grouped

    def _proposals(self, db, owner, snap, observed, baseline):
        proposals = []
        for candidate in snap['candidates']:
            proposal = self.plans.authoring.read_proposal(
                db, owner, candidate, snap['authoring'], observed, baseline
            )
            proposals.append(
                {
                    'candidate_id': candidate['id'],
                    'content_hash': candidate['content_hash'],
                    'patch': proposal['patch'],
                }
            )
        return proposals

    def _check_report(self, owner, comparison, definition):
        """Read the saved tuning report and demand it is intact, complete and selectable."""
        saved, metadata = comparison['saved'], comparison['metadata']
        report = self.reports.read(owner, saved['id'])
        refs, summary = self.reports._evidence(owner, metadata, comparison['captured'])
        supported = (
            IM._hash(report) == saved['report_hash']
            and report['result_refs'] == refs
            and report['summary'] == summary
            and summary['complete']
            and summary['selection_supported']
            and report['policy'] == self.reports._policy(definition)
        )
        _fail_when(not supported, PermissionError, 'compose_supported_tuning_required')
        return report

    @staticmethod
    def _basis(experiment_id, generation, snap, definition, observed):
        # Callback object ids from the registry only guard this process, so they are left out;
        # the basis hashes the stable definition, binding and SQL history and survives restarts.
        authority = {name: part for name, part in snap.items() if name != 'prepared'}
        authority['definition'] = definition
        authority['binding_hash'] = definition['binding_hash']
        candidate_keys = ('id', 'content_hash', 'patch_hash', 'provenance_hash')
        report_keys = ('id', 'report_hash', 'publication_id')
        return {
            'version': 1,
            'kind': 'compose_input_basis',
            'experiment_id': experiment_id,
            'context_id': definition['context_id'],
            'definition_hash': IM._hash(definition),
            'generation': generation,
            'source_authority_hash': observed['source_authority_hash'],
            'authority_snapshot_hash': IM._hash(authority),
            'candidate_refs': [
                {name: candidate[name] for name in candidate_keys}
                for candidate in snap['candidates']
            ],
            'report_refs': [
                {name: comparison['saved'][name] for name in report_keys}
                for comparison in snap['comparisons']
            ],
        }

    def _publish(self, db, owner, snap, observed, generation, event_key, payload, published):
        definition = snap['prepared'][0]
        brain_id = _brain(owner)
        self._fence(db, owner, snap)
        if any(
            comparison['policy'] != self.reports._policy(definition)
            for comparison in snap['comparisons']
        ):
            raise IM.ConflictError('compose_policy_changed')
        for comparison in snap['comparisons']:
            self.reports._guard(db, owner, comparison['metadata'], generation)
        self.plans.authoring._guard(db, owner, snap['authoring'], observed)
        self._fence(db, owner, snap)
        replayed = self.assets._replay(db, brain_id, event_key, 'compose_input', payload)
        if replayed is None:
            stamp_args = (brain_id, definition['case_set_id'])
            for family in db.execute(_TUNING_FAMILIES_QUERY, stamp_args).fetchall():
                exposure = (brain_id, family[0], definition['case_set_id'], time.time())
                db.execute(_EXPOSURE_INSERT, exposure)
            self.assets._event(db, owner, event_key, 'compose_input', payload, published)
        elif replayed != published:
            raise IM.ConflictError('compose_input_changed')
        self._fence(db, owner, snap)

    def build(self, owner, experiment_id, *, expected_generation):
        brain_id = _brain(owner)
        _identifier(experiment_id)
        _generation(expected_generation)
        require_product_store(self.assets, owner)
        with closing(self.store._conn()) as db:
            snap = self._snapshot(db, owner, experiment_id, expected_generation)
            definition = snap['prepared'][0]
            target = snap['authoring']['target']
            observed, baseline = self.plans.authoring.observe(owner, target)
            proposals = self._proposals(db, owner, snap, observed, baseline)
            by_variant = {'base': []}
            for proposal in proposals:
                by_variant[proposal['candidate_id']] = []
            for comparison in snap['comparisons']:
                report = self._check_report(owner, comparison, definition)
                comparison['policy'] = report['policy']
                pairs = self._observations(db, owner, comparison, report)
                for variant, observation in pairs:
                    by_variant[variant].append(observation)
        contract = snap['comparisons'][0]['metadata']['contract']
        data = {
            'version': 1,
            'kind': 'body_compose_projection',
            'experiment_id': experiment_id,
            'context_id': definition['context_id'],
            'definition_hash': IM._hash(definition),
            'baseline': {
                'target_id': definition['target_id'],
                'revision_id': definition['base_revision_id'],
                'hash': definition['base_hash'],
                'content': baseline.decode('utf-8'),
                'layout': body_layout(baseline),
            },
            'public_contract': IC.public_contract(contract),
            'candidates': proposals,
            'tuning': [
                {'variant': name, 'observations': seen} for name, seen in by_variant.items()
            ],
        }
        # The real upstream renderer and its closed adapter run here, not only a shape check.
        render_compose_input(data)
        basis = self._basis(experiment_id, expected_generation, snap, definition, observed)
        input_ref = self.blobs.write(brain_id, input_bytes(data))
        basis_ref = self.blobs.write(brain_id, input_bytes(basis))
        saved = {
            'data': data,
            'input_hash': IM._hash(data),
            'input_blob_hash': input_ref,
            'basis_hash': IM._hash(basis),
            'basis_blob_hash': basis_ref,
        }
        _fail_when(
            saved['input_hash'] != input_ref or saved['basis_hash'] != basis_ref,
            AssetUnavailable,
            'compose_input_publication_mismatch',
        )
        payload = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        event_key = 'compose-input-' + IM._hash([brain_id, payload])
        published = {name: saved[name] for name in _PUBLISHED_KEYS}
        with self.store._Tx(self.store) as db:
            self._publish(
                db,
                owner,
                snap,
                observed,
                expected_generation,
                event_key,
                payload,
                published,
            )
        return saved
