"""Recipes: procedures the owner writes down after a tuning experiment, stored encrypted.

A recipe is only guidance. Outcomes of trials never isolate a procedure that would carry over
to another place, so every recipe stays untrusted: whoever uses one later needs fresh
controlling sources and its own transfer authority. What this module guarantees is the
publication fence: a recipe is recorded only while the sources and evidence it cites are still
exactly the ones that were checked.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
from contextlib import closing

from cryptography.fernet import InvalidToken

import improvement_store as IM
from evidence_store import redact
from improvement_blobs import AssetUnavailable
from improvement_recipe_sources import owner_rule_hash
from improvement_comparison_plans import ExperimentPlans
from improvement_comparison_results import ComparisonResults
from improvement_experiments import _generation, _identifier
from improvement_harness2_context import assert_tree_has_no_grader_verdicts
from improvement_improver_inputs import ImproverInputs
from improvement_qualification_records import require_product_store
from improvement_result_domain import require_product_report
from improvement_trial_evidence import decode_trace
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_records import _brain
from improvement_trial_results import TrialResults
from improvement_trial_semantics import validate_capture
from improvement_tuning_history import sealed_history

# Sources older than 30 days no longer support a recipe.
_SOURCE_LIFETIME_SECONDS = 2592000
_MAX_MANIFEST_BYTES = 1048576
_MAX_TRIAL_REFS = 4000
_WRITER_SCHEMAS = (9, 10, 11, 12, 13, 14, 15, 16, 17)

_NO_ENTRY = {'kind': 'NO_ENTRY'}
_PROCEDURE_FIELDS = frozenset(
    {'kind', 'cue', 'procedure', 'applicability', 'exclusions', 'expires_at'}
)
_GUIDANCE_LISTS = ('applicability', 'exclusions')
_BASIS_FIELDS = frozenset(
    {
        'version',
        'kind',
        'experiment_id',
        'context_id',
        'definition_hash',
        'generation',
        'source_authority_hash',
        'authority_snapshot_hash',
        'candidate_refs',
        'report_refs',
    }
)
_PIN_FIELDS = ('scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version')
_CANDIDATE_SCOPE = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
)
_BASIS_CANDIDATE_FIELDS = (
    'id',
    'context_id',
    'experiment_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'content_hash',
    'patch_hash',
    'provenance_hash',
    'ordinal',
)
_BASIS_CONTEXT_FIELDS = (
    'binding_hash',
    'scope_hash',
    'grant_hash',
    'context_generation',
    'policy_version',
    'engine_config_hash',
)
_RECIPE_ROW_SCOPE = ('experiment_id', 'context_id', 'target_id', 'base_revision_id', 'candidate_id')
_RECIPE_ROW_FACTS = (
    'source_basis_hash',
    'scope_hash',
    'engine_config_hash',
    'owner_rule_hash',
    'target_protected_hash',
    'source_authority_hash',
    'language',
    'verdict',
    'checked_at',
    'expires_at',
    'actor',
    'created_at',
)
# Everything a composition row points at, read back for the final comparison.
_COMPOSITION_TABLES = (
    ('improvement_compose_authorizations', 'id', 'authorization_id'),
    ('improvement_compose_grants', 'authorization_id', 'authorization_id'),
    ('improvement_operations', 'id', 'operation_id'),
    ('improvement_operation_attempts', 'operation_id', 'operation_id'),
    ('improvement_operation_results', 'operation_id', 'operation_id'),
    ('improvement_operation_observations', 'operation_id', 'operation_id'),
)


def _check_owner_text(text, limit):
    if type(text) is not str or not text.strip() or '\0' in text:
        raise ValueError('invalid_recipe_text')
    try:
        encoded = text.encode('utf-8', errors='strict')
    except UnicodeError as exc:
        raise ValueError('invalid_recipe_utf8') from exc
    if len(encoded) > limit:
        raise ValueError('recipe_text_too_large')
    # Look at the owner's raw text before any redaction or JSON encoding could hide a credential
    # or a grader marker copied from upstream.
    if redact(text) != text:
        raise ValueError('recipe_contains_credentials')
    assert_tree_has_no_grader_verdicts({'procedure.md': text})


def _normalized_decision(decision):
    """The owner's decision, checked: either NO_ENTRY or a complete procedure."""
    if type(decision) is not dict:
        raise ValueError('invalid_recipe_decision')
    if decision == _NO_ENTRY:
        return dict(decision)
    if set(decision) != _PROCEDURE_FIELDS or decision['kind'] != 'procedure':
        raise ValueError('invalid_recipe_decision')
    _check_owner_text(decision['cue'], 1000)
    _check_owner_text(decision['procedure'], 16384)
    for list_name in _GUIDANCE_LISTS:
        entries = decision[list_name]
        if type(entries) is not list or len(entries) > 8:
            raise ValueError('invalid_recipe_guidance')
        for entry in entries:
            _check_owner_text(entry, 512)
        if len(set(entries)) != len(entries):
            raise ValueError('duplicate_recipe_guidance')
    expiry = decision['expires_at']
    if type(expiry) not in (int, float) or not math.isfinite(expiry):
        raise ValueError('invalid_recipe_expiry')
    return json.loads(IM._json(decision))


def _all_rows(connection, sql, args):
    return [dict(found) for found in connection.execute(sql, args)]


def _composed_basis_ok(basis, raw, composition, definition, provenance) -> bool:
    if type(basis) is not dict or set(basis) != _BASIS_FIELDS:
        return False
    if type(basis['version']) is not int or basis['version'] != 1:
        return False
    return (
        basis['kind'] == 'compose_input_basis'
        and raw == IM._json(basis).encode('utf-8')
        and IM._hash(basis) == composition['basis_hash']
        and basis['definition_hash'] == IM._hash(definition)
        and basis['context_id'] == definition['context_id']
        and basis['experiment_id'] == definition['experiment_id']
        and basis['source_authority_hash'] == provenance['source_authority_hash']
        and type(basis['report_refs']) is list
        and len(basis['report_refs']) == 2
    )


def _trace_matches(report, result, records) -> bool:
    """The stored trace rows are exactly the ones the trial report counted and hashed."""
    trace = report.get('trace')
    if IM._hash(report) != result['result_hash'] or type(trace) is not dict:
        return False
    if not records or len(records) != trace.get('count'):
        return False
    if trace.get('last_sequence') != len(records):
        return False
    for expected_sequence, stored in enumerate(records, 1):
        if stored['late'] or stored['sequence'] != expected_sequence:
            return False
    chain = [[stored['sequence'], stored['payload_hash']] for stored in records]
    return IM._hash(chain) == trace.get('hash')


class RecipeArchive:
    def __init__(self, plans):
        if type(plans) is not ExperimentPlans:
            raise TypeError('concrete_recipe_plans_required')
        self.plans = plans
        self.host = plans.host
        self.authoring = plans.authoring
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.inputs = ImproverInputs(plans)
        self.comparisons = ComparisonResults(plans)
        self.results = TrialResults(plans.admission.trials)

    # Reading history ---------------------------------------------------------

    def _latest_report(self, connection, brain, experiment_id, ordinal):
        # "No report" has to come from the real history. A corrupt report or publication must
        # raise, never be skipped in favour of an older, friendlier report.
        has_report = connection.execute(
            'SELECT 1 FROM improvement_comparison_reports r JOIN improvement_comparisons c '
            'ON c.id=r.comparison_id AND c.brain_id=r.brain_id WHERE c.brain_id=? AND c.experiment_id=? '
            "AND c.ordinal=? AND c.kind='tuning'",
            (brain, experiment_id, ordinal),
        ).fetchone()
        has_publication = connection.execute(
            "SELECT 1 FROM improvement_events e WHERE e.brain_id=? AND e.operation='comparison_report' "
            "AND json_extract(e.result_json,'$.comparison_id') IN (SELECT id FROM improvement_comparisons "
            "WHERE brain_id=? AND experiment_id=? AND ordinal=? AND kind='tuning')",
            (brain, brain, experiment_id, ordinal),
        ).fetchone()
        if has_report is None and has_publication is None:
            return None
        return self.plans._latest_tuning_report(connection, brain, experiment_id, ordinal)

    def _trial_rows(self, connection, brain, trial_id, attempt, result_id):
        """Trial, result, attempt and trace rows of one pinned result; refuses a missing one."""
        trial = connection.execute(
            'SELECT * FROM improvement_trials WHERE id=? AND brain_id=?', (trial_id, brain)
        ).fetchone()
        result = connection.execute(
            'SELECT * FROM improvement_trial_results WHERE id=? AND trial_id=? AND brain_id=? AND attempt=?',
            (result_id, trial_id, brain, attempt),
        ).fetchone()
        attempt_row = connection.execute(
            'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND brain_id=? AND attempt=?',
            (trial_id, brain, attempt),
        ).fetchone()
        if trial is None or result is None or attempt_row is None:
            raise PermissionError('recipe_trial_unavailable')
        trace = _all_rows(
            connection,
            'SELECT * FROM improvement_trial_observations WHERE trial_id=? AND brain_id=? AND attempt=? ORDER BY sequence',
            (trial_id, brain, attempt),
        )
        return {
            'trial': dict(trial),
            'result': dict(result),
            'attempt': dict(attempt_row),
            'trace': trace,
        }

    def _pinned_rows(self, connection, brain, pins):
        return [
            self._trial_rows(connection, brain, pin['trial_id'], pin['attempt'], pin['result_id'])
            for pin in pins
        ]

    @staticmethod
    def _composition_snapshot(connection, brain, composition_id):
        if composition_id is None:
            return None
        composition = connection.execute(
            'SELECT * FROM improvement_compositions WHERE id=? AND brain_id=?',
            (composition_id, brain),
        ).fetchone()
        if composition is None:
            raise PermissionError('recipe_composition_unavailable')
        snapshot = {'composition': dict(composition)}
        for table, column, source in _COMPOSITION_TABLES:
            snapshot[table] = _all_rows(
                connection,
                f'SELECT * FROM {table} WHERE {column}=? AND brain_id=? ORDER BY rowid',
                (composition[source], brain),
            )
        return snapshot

    def _contribution_snapshot(self, connection, brain, contribution):
        saved = contribution['saved']
        report_rows = _all_rows(
            connection,
            'SELECT * FROM improvement_comparison_reports WHERE id=? AND brain_id=?',
            (saved['id'], brain),
        )
        publication_rows = _all_rows(
            connection,
            'SELECT * FROM improvement_events WHERE id=? AND brain_id=?',
            (saved['publication_id'], brain),
        )
        return {
            'report': report_rows,
            'publication': publication_rows,
            'captured': self.comparisons._snapshot(connection, brain, contribution['metadata']),
            'trials': self._pinned_rows(connection, brain, contribution['refs']),
        }

    @staticmethod
    def _result_pin(connection, brain, cell, result_id, digest):
        """Pin one report cell to the attempt its stored result belongs to."""
        stored = connection.execute(
            'SELECT attempt FROM improvement_trial_results WHERE id=? AND brain_id=?',
            (result_id, brain),
        ).fetchone()
        return {
            'trial_id': cell['trial']['id'],
            'attempt': stored['attempt'],
            'result_id': result_id,
            'result_hash': digest,
            'request_hash': cell['trial']['request_hash'],
        }

    def _composed_refs(self, connection, principal, captured, provenance):
        """Trial pins of the two original reports that a composed candidate's provenance names,
        and nothing else: each report is re-authenticated before its pins are taken."""
        brain = _brain(principal)
        composition = connection.execute(
            'SELECT * FROM improvement_compositions WHERE id=? AND brain_id=?',
            (provenance['composition_id'], brain),
        ).fetchone()
        if composition is None:
            raise PermissionError('recipe_composition_unavailable')
        raw = self.blobs.read(brain, composition['basis_hash'])
        basis = json.loads(raw)
        definition = captured['prepared'][0]
        if not _composed_basis_ok(basis, raw, composition, definition, provenance):
            raise AssetUnavailable('recipe_composed_basis_changed')
        pins, seen_reports = {}, set()
        for ref in basis['report_refs']:
            well_formed = type(ref) is dict and set(ref) == {'id', 'report_hash', 'publication_id'}
            if not well_formed or ref['id'] in seen_reports:
                raise AssetUnavailable('recipe_composed_report_ref_changed')
            seen_reports.add(ref['id'])
            for pin in self._authenticated_report_pins(
                connection, principal, brain, captured, definition, ref
            ):
                if pin['trial_id'] in pins and pins[pin['trial_id']] != pin:
                    raise IM.ConflictError('recipe_conflicting_trial_pins')
                pins[pin['trial_id']] = pin
        captured['composition_id'] = composition['id']
        return pins

    def _authenticated_report_pins(self, connection, principal, brain, captured, definition, ref):
        """Yield the trial pins of one source report of a composition, recording it as a
        contribution. Generator on purpose: pins are checked one by one, as they are taken."""
        saved = connection.execute(
            'SELECT * FROM improvement_comparison_reports WHERE id=? AND brain_id=?',
            (ref['id'], brain),
        ).fetchone()
        publication = connection.execute(
            'SELECT * FROM improvement_events WHERE id=? AND brain_id=?',
            (ref['publication_id'], brain),
        ).fetchone()
        if saved is None or publication is None or saved['report_hash'] != ref['report_hash']:
            raise AssetUnavailable('recipe_composed_report_ref_changed')
        announced = json.loads(publication['result_json'])
        if (
            publication['operation'] != 'comparison_report'
            or type(announced) is not dict
            or announced.get('report_id') != ref['id']
            or announced.get('report_hash') != ref['report_hash']
            or announced.get('comparison_id') != saved['comparison_id']
        ):
            raise AssetUnavailable('recipe_composed_publication_changed')
        metadata = self.comparisons._metadata(connection, brain, saved['comparison_id'])
        comparison = metadata['comparison']
        if (
            comparison['kind'] != 'tuning'
            or comparison['ordinal'] not in (1, 2)
            or metadata['definition'] != definition
            or saved['experiment_id'] != definition['experiment_id']
        ):
            raise PermissionError('recipe_composed_report_scope_changed')
        cells = self.comparisons._snapshot(connection, brain, metadata)
        report = self.comparisons.read(principal, ref['id'])
        result_refs, summary = self.comparisons._evidence(
            principal, metadata, cells, refs=report['result_refs']
        )
        if (
            IM._hash(report) != ref['report_hash']
            or report['summary'] != summary
            or report['policy'] != self.comparisons._policy(metadata['definition'])
        ):
            raise AssetUnavailable('recipe_composed_report_changed')
        contribution = {
            'saved': {**dict(saved), 'publication_id': ref['publication_id']},
            'metadata': metadata,
            'refs': [],
        }
        captured['contributions'].append(contribution)
        for position, result_id, digest in result_refs:
            if result_id is None:
                continue
            pin = self._result_pin(connection, brain, cells[position], result_id, digest)
            self._pin_trial(connection, principal, captured, pin)
            contribution['refs'].append(pin)
            yield pin

    @staticmethod
    def _view_snapshot(connection, brain, comparison_id):
        # TrialResults owns the validation of encrypted historical v4 results. Only the SQL rows
        # it depends on are kept here, for the final compare-and-set after the slow callbacks;
        # this neither resolves a view nor grants any current execution.
        binding = connection.execute(
            'SELECT * FROM improvement_comparison_views WHERE comparison_id=? AND brain_id=?',
            (comparison_id, brain),
        ).fetchone()
        if binding is None:
            return None
        receipt_id = binding['semantic_receipt_id']
        snapshot = {'binding': dict(binding)}
        snapshot['comparison'] = _all_rows(
            connection,
            'SELECT * FROM improvement_comparisons WHERE id=? AND brain_id=?',
            (comparison_id, brain),
        )
        snapshot['arm'] = _all_rows(
            connection,
            'SELECT a.* FROM improvement_experiment_arms a JOIN improvement_comparisons c '
            'ON c.experiment_id=a.experiment_id AND c.brain_id=a.brain_id AND c.ordinal=a.ordinal '
            'WHERE c.id=? AND c.brain_id=?',
            (comparison_id, brain),
        )
        snapshot['views'] = _all_rows(
            connection,
            'SELECT * FROM improvement_effective_views WHERE comparison_id=? AND brain_id=? ORDER BY id',
            (comparison_id, brain),
        )
        snapshot['assets'] = _all_rows(
            connection,
            'SELECT a.* FROM improvement_effective_view_assets a JOIN improvement_effective_views v '
            'ON v.id=a.view_id AND v.brain_id=a.brain_id WHERE v.comparison_id=? AND v.brain_id=? ORDER BY a.view_id,a.position',
            (comparison_id, brain),
        )
        snapshot['receipt'] = _all_rows(
            connection,
            'SELECT * FROM improvement_semantic_receipts WHERE id=? AND brain_id=?',
            (receipt_id, brain),
        )
        snapshot['links'] = _all_rows(
            connection,
            'SELECT * FROM improvement_view_trial_links WHERE comparison_id=? AND brain_id=? ORDER BY cell_position',
            (comparison_id, brain),
        )
        snapshot['publications'] = _all_rows(
            connection,
            'SELECT * FROM improvement_events WHERE brain_id=? AND '
            "((operation='comparison_views_freeze' AND json_extract(result_json,'$.comparison_id')=?) OR "
            "(operation='semantic_owner_arbitration' AND json_extract(result_json,'$.receipt_id')=?)) ORDER BY id",
            (brain, comparison_id, receipt_id),
        )
        return snapshot

    def _sql_snapshot(self, connection, principal, captured):
        """Every SQL fact the capture relied on, read again with no blob or source callback, so
        the last check before publishing is a pure SQL comparison."""
        brain = _brain(principal)
        candidate = captured['candidate']
        definition = captured['prepared'][0]
        experiment_id = definition['experiment_id']
        records = self.plans.records
        self.inputs._holdout(connection, brain, definition['case_set_id'])
        records._bound_in(connection, brain, definition, definition['context_generation'])
        records._public(records._row(connection, brain, experiment_id))
        state = self._suggest_state(connection, principal, experiment_id, definition)
        experiment = dict(records._row(connection, brain, experiment_id))
        if (
            experiment['generation'] != captured['generation']
            or state['grant']['generation'] != captured['context_generation']
        ):
            raise IM.ConflictError('recipe_generation_stale')
        preparation = _all_rows(
            connection,
            'SELECT * FROM improvement_preparations WHERE experiment_id=? AND brain_id=?',
            (experiment_id, brain),
        )
        completions = _all_rows(
            connection,
            "SELECT * FROM improvement_events WHERE brain_id=? AND operation='preparation_complete' "
            "AND json_extract(result_json,'$.experiment_id')=? ORDER BY id",
            (brain, experiment_id),
        )
        latest = self._latest_report(connection, brain, experiment_id, candidate['ordinal'])
        frozen_metadata = captured['comparison_metadata']
        comparison = None
        if latest is not None:
            if (
                frozen_metadata is None
                or latest['comparison_id'] != frozen_metadata['comparison']['id']
            ):
                raise IM.ConflictError('recipe_comparison_changed')
            comparison = self.comparisons._snapshot(connection, brain, frozen_metadata)
        cited = {entry['metadata']['comparison']['id'] for entry in captured['contributions']}
        if frozen_metadata is not None:
            cited.add(frozen_metadata['comparison']['id'])
        snapshot = {
            'state': state,
            'experiment': experiment,
            'candidate': dict(self.authoring.records._row(connection, brain, candidate['id'])),
            'preparation': preparation,
            'completions': completions,
        }
        snapshot['preparation_links'] = _all_rows(
            connection,
            'SELECT * FROM improvement_preparation_trial_links WHERE experiment_id=? AND brain_id=? ORDER BY cell_position',
            (experiment_id, brain),
        )
        snapshot['latest'] = latest
        snapshot['comparison'] = comparison
        snapshot['views'] = {
            comparison_id: self._view_snapshot(connection, brain, comparison_id)
            for comparison_id in sorted(cited)
        }
        snapshot['composition'] = self._composition_snapshot(
            connection, brain, captured['composition_id']
        )
        snapshot['contributions'] = [
            self._contribution_snapshot(connection, brain, entry)
            for entry in captured['contributions']
        ]
        snapshot['trials'] = self._pinned_rows(connection, brain, captured['refs'])
        return snapshot

    def _pin_trial(self, connection, principal, captured, ref, *, sealed=False):
        """Check one trial result against the experiment and its stored trace.

        Returns (normalized pin, whether the trial ran the candidate variant)."""
        brain = _brain(principal)
        rows = self._trial_rows(
            connection, brain, ref['trial_id'], ref['attempt'], ref['result_id']
        )
        trial, result = rows['trial'], rows['result']
        attempt_row, records = rows['attempt'], rows['trace']
        request = json.loads(trial['request_json'])
        definition = captured['prepared'][0]
        request_pins = request['pins']
        case = connection.execute(
            'SELECT split FROM improvement_cases WHERE id=? AND brain_id=? AND case_set_id=?',
            (request['case_id'], brain, request['case_set_id']),
        ).fetchone()
        fallback_context = request.get('preparation', {}).get('context_id')
        context_id = request.get('lineage', {}).get('context_id', fallback_context)
        if (
            case is None
            or case['split'] != 'tuning'
            or context_id != definition['context_id']
            or request_pins['experiment_id'] != definition['experiment_id']
            or trial['request_hash'] != IM._hash(request)
            or ref.get('request_hash', trial['request_hash']) != trial['request_hash']
            or any(request_pins[name] != definition[name] for name in _PIN_FIELDS)
            or result['result_hash'] != ref['result_hash']
            or result['blob_hash'] != ref['result_hash']
        ):
            raise PermissionError('recipe_trial_scope_changed')
        if sealed:
            pointer = {
                'result_id': result['id'],
                'result_hash': result['result_hash'],
                'blob_hash': result['blob_hash'],
            }
            if (
                json.loads(attempt_row['result_json']) != pointer
                or ref['blob_hash'] != result['blob_hash']
            ):
                raise IM.ConflictError('recipe_sealed_result_changed')
        report = self.results.read(
            principal, trial['id'], result['attempt'], result_id=result['id']
        )
        require_product_report(report)
        if not _trace_matches(report, result, records):
            raise IM.ConflictError('recipe_trace_changed')
        for stored in records:
            decode_trace(self.blobs, brain, stored)
        captured['times'].append(result['created_at'])
        captured['times'].extend(stored['created_at'] for stored in records)
        trace = report['trace']
        pin = {
            'trial_id': trial['id'],
            'attempt': result['attempt'],
            'result_id': result['id'],
            'result_hash': result['result_hash'],
            'trace_hash': trace['hash'],
            'trace_count': trace['count'],
            'request_hash': trial['request_hash'],
        }
        return pin, request['variant'] == 'candidate'

    # Capture -----------------------------------------------------------------

    def _candidate_and_state(self, connection, principal, brain, experiment_id, candidate_id):
        # The candidate, its context grant and the current target rights are filtered in SQL
        # before the plan owner decrypts its frozen binding or any source.
        candidate = dict(self.authoring.records._row(connection, brain, candidate_id))
        if candidate['experiment_id'] != experiment_id:
            raise PermissionError('recipe_candidate_scope_changed')
        return candidate, self._suggest_state(connection, principal, experiment_id, candidate)

    def _suggest_state(self, connection, principal, experiment_id, source):
        """Authoring state for the target that `source` names; recipes exist only in suggest mode."""
        state = self.authoring._state(
            connection,
            principal,
            experiment_id,
            source['target_id'],
            source['base_revision_id'],
            source['base_hash'],
        )
        if state['policy']['mode'] != 'suggest':
            raise PermissionError('recipe_suggest_required')
        return state

    def _checked_capture(self, binding):
        """The binding's semantic capture, required complete; returns (capture, language)."""
        observer_ok = type(self.host.fixture_observer) is BrainFileFixtures
        if not observer_ok or any(
            fixture['freshness_policy'] != 'require_current_version'
            or not fixture['source_ref'].startswith('brain-file:')
            for fixture in binding['fixture_inventory']
        ):
            raise PermissionError('recipe_source_lifetime_unsupported')
        raw_capture = binding['capture']
        if type(raw_capture.get('version')) is not int or raw_capture['version'] != 2:
            raise PermissionError('recipe_complete_semantic_capture_required')
        semantic = validate_capture(raw_capture)
        language = semantic['surface'].get('language')
        complete = semantic['baseline_context']['coverage'] == 'complete'
        if not complete or language not in ('vi', 'en'):
            raise PermissionError('recipe_complete_semantic_capture_required')
        return semantic, language

    def _latest_comparison(self, connection, principal, brain, latest, captured, references):
        """Authenticate the latest tuning report and add its trial pins.

        Returns (comparison summary for the recipe, summary, pins by trial id)."""
        metadata = self.comparisons._metadata(connection, brain, latest['comparison_id'])
        cells = self.comparisons._snapshot(connection, brain, metadata)
        report = self.comparisons.read(principal, latest['id'])
        result_refs, summary = self.comparisons._evidence(principal, metadata, cells)
        if (
            IM._hash(report) != latest['report_hash']
            or report['result_refs'] != result_refs
            or report['summary'] != summary
            or report['policy'] != self.comparisons._policy(metadata['definition'])
        ):
            raise IM.ConflictError('recipe_comparison_changed')
        captured['comparison_metadata'] = metadata
        comparison = {
            'report_id': latest['id'],
            'report_hash': latest['report_hash'],
            'comparison_id': latest['comparison_id'],
            'kind': 'tuning',
            'summary': summary,
        }
        by_trial = {}
        for position, result_id, digest in result_refs:
            if result_id is None:
                continue
            pin = self._result_pin(connection, brain, cells[position], result_id, digest)
            references.append((pin, False))
            by_trial[pin['trial_id']] = pin
        return comparison, summary, by_trial

    def _source_basis(self, candidate, state, definition, history, evidence_refs, latest, proposal):
        context = {'context_id': state['context']['id']}
        context.update({name: definition[name] for name in _BASIS_CONTEXT_FIELDS})
        comparison_ref = None
        if latest is not None:
            comparison_ref = {
                'report_id': latest['id'],
                'report_hash': latest['report_hash'],
                'comparison_id': latest['comparison_id'],
                'publication_id': latest['publication_id'],
            }
        basis_candidate = {name: candidate[name] for name in _BASIS_CANDIDATE_FIELDS}
        basis_candidate['source_authority_hash'] = proposal['provenance']['source_authority_hash']
        return {
            'version': 1,
            'candidate': basis_candidate,
            'context': context,
            'preparation': None if history is None else history['completion'],
            'candidate_evidence_refs': evidence_refs,
            'comparison_ref': comparison_ref,
        }

    def _capture(
        self, connection, principal, experiment_id, candidate_id, generation, context_generation
    ):
        brain = _brain(principal)
        require_product_store(self.assets, principal, connection=connection)
        candidate, state = self._candidate_and_state(
            connection, principal, brain, experiment_id, candidate_id
        )
        if context_generation != state['grant']['generation']:
            raise IM.ConflictError('recipe_context_generation_stale')
        _, prepared = self.plans._state(
            connection, principal, experiment_id, generation, unsealed=False, source_split='tuning'
        )
        definition, binding = prepared[:2]
        semantic, language = self._checked_capture(binding)
        if any(candidate[name] != definition[name] for name in _CANDIDATE_SCOPE):
            raise PermissionError('recipe_candidate_scope_changed')
        observed, raw = self.authoring.observe(principal, state['target'])
        proposal = self.authoring.read_proposal(
            connection, principal, candidate, state, observed, raw
        )
        evidence_refs = self.authoring._evidence(
            connection, brain, state['context'], proposal['provenance']['evidence_refs']
        )
        captured = {
            'prepared': prepared,
            'candidate': candidate,
            'state': state,
            'observed': observed,
            'generation': generation,
            'context_generation': context_generation,
            'refs': [],
            'times': [state['context']['created_at'], candidate['created_at']],
            'comparison_metadata': None,
            'composition_id': None,
            'contributions': [],
        }
        prepared_row = connection.execute(
            'SELECT 1 FROM improvement_preparations WHERE experiment_id=? AND brain_id=?',
            (experiment_id, brain),
        ).fetchone()
        completed_event = connection.execute(
            "SELECT 1 FROM improvement_events WHERE brain_id=? AND operation='preparation_complete' "
            "AND json_extract(result_json,'$.experiment_id')=?",
            (brain, experiment_id),
        ).fetchone()
        history = None
        if prepared_row is not None or completed_event is not None:
            history = sealed_history(self.inputs, connection, principal, experiment_id, generation)
        # (pin, sealed) pairs; preparation results are sealed, report results are not.
        references = []
        if history is not None:
            references = [(pin, True) for pin in history['completion']['result_refs']]
        latest = self._latest_report(connection, brain, experiment_id, candidate['ordinal'])
        comparison, summary, report_pins = None, None, {}
        if latest is not None:
            comparison, summary, report_pins = self._latest_comparison(
                connection, principal, brain, latest, captured, references
            )
        preparation_pins = {}
        if history is not None:
            preparation_pins = {
                pin['trial_id']: pin for pin in history['completion']['result_refs']
            }
        composed_pins = {}
        if candidate['ordinal'] == 3:
            composed_pins = self._composed_refs(
                connection, principal, captured, proposal['provenance']
            )
        # Trials known only through the composition's provenance do not count as the candidate
        # having been observed.
        provenance_only = set()
        for evidence in evidence_refs:
            if evidence['kind'] != 'tuning_trial':
                continue
            trial_id = evidence['id']
            chosen = (
                preparation_pins.get(trial_id)
                or report_pins.get(trial_id)
                or composed_pins.get(trial_id)
            )
            if chosen is None:
                raise PermissionError('recipe_evidence_not_sealed')
            references.append((chosen, trial_id in preparation_pins))
            if trial_id in composed_pins and trial_id not in report_pins:
                provenance_only.add(trial_id)
        by_attempt = {}
        candidate_seen = False
        for ref, sealed in references:
            pin, ran_candidate = self._pin_trial(
                connection, principal, captured, ref, sealed=sealed
            )
            slot = (pin['trial_id'], pin['attempt'])
            if slot in by_attempt and by_attempt[slot] != pin:
                raise IM.ConflictError('recipe_conflicting_trial_pins')
            by_attempt[slot] = pin
            if not candidate_seen:
                candidate_seen = ran_candidate and pin['trial_id'] not in provenance_only
        captured['refs'] = [by_attempt[slot] for slot in sorted(by_attempt)]
        if len(captured['refs']) > _MAX_TRIAL_REFS:
            raise ValueError('recipe_trial_limit')
        basis = self._source_basis(
            candidate, state, definition, history, evidence_refs, latest, proposal
        )
        if summary is None:
            outcome, evidence_class = 'unobserved', 'technical'
        else:
            outcome, evidence_class = summary['mechanical_verdict'], summary['evidence_class']
        captured.update(
            basis=basis,
            comparison=comparison,
            language=language,
            owner_rule_hash=owner_rule_hash(semantic),
            verdict='confounded' if candidate_seen else 'untested',
            confidence={
                'attribution': 'not_isolated',
                'candidate_outcome': outcome,
                'evidence_class': evidence_class,
                'business_proof': False,
                'transfer': 'unverified',
            },
        )
        captured['sql'] = self._sql_snapshot(connection, principal, captured)
        return captured

    def _final_guard(self, connection, principal, before):
        # Two real observations in a row: the second brackets any source change made while the
        # first observer was busy with slow blob reads. The SQL fence below closes publication.
        binding = before['prepared'][1]
        for _round in range(2):
            self.authoring._guard(connection, principal, before['state'], before['observed'])
            self.host._snapshot_observe(principal, binding)
        require_product_store(self.assets, principal, connection=connection)
        if self._sql_snapshot(connection, principal, before) != before['sql']:
            raise IM.ConflictError('recipe_authority_changed')

    def _capture_authenticated(self, connection, principal, *scope):
        """_capture, with a failed decryption reported as unavailable evidence."""
        try:
            return self._capture(connection, principal, *scope)
        except InvalidToken as exc:
            raise AssetUnavailable('recipe_evidence_unavailable') from exc

    @staticmethod
    def _manifest(principal, brain, experiment_id, candidate_id, decision, before, times):
        checked_at, expires, now = times
        candidate = before['candidate']
        definition, binding = before['prepared'][:2]
        basis = before['basis']
        manifest = {
            'version': 1,
            'kind': 'recipe',
            'authorship': 'owner_unverified_procedure',
            'recipe_id': 'ir_' + secrets.token_hex(12),
            'brain_id': brain,
            'experiment_id': experiment_id,
            'context_id': candidate['context_id'],
            'target_id': candidate['target_id'],
            'base_revision_id': candidate['base_revision_id'],
            'candidate_id': candidate_id,
            'cue': decision['cue'],
            'procedure': decision['procedure'],
            'applicability': decision['applicability'],
            'exclusions': decision['exclusions'],
            'before_hash': candidate['base_hash'],
            'after_hash': candidate['content_hash'],
            'patch_hash': candidate['patch_hash'],
            'provenance_hash': candidate['provenance_hash'],
            'source_basis': basis,
            'source_basis_hash': IM._hash(basis),
            'scope_hash': definition['scope_hash'],
            'engine_config': binding['engine_config'],
            'engine_config_hash': definition['engine_config_hash'],
            'owner_rule_hash': before['owner_rule_hash'],
            'target_protected_hash': before['state']['target']['protected_hash'],
            'source_authority_hash': basis['candidate']['source_authority_hash'],
            'language': before['language'],
            'trial_refs': before['refs'],
            'comparison': before['comparison'],
            'verdict': before['verdict'],
            'confidence_basis': before['confidence'],
            'checked_at': checked_at,
            'expires_at': expires,
            'actor': principal.by,
            'created_at': now,
        }
        return manifest

    @staticmethod
    def _insert_recipe(connection, brain, manifest, digest, refs, now):
        comparison = manifest['comparison']
        row = {'id': manifest['recipe_id'], 'brain_id': brain}
        row.update({name: manifest[name] for name in _RECIPE_ROW_SCOPE})
        row['comparison_report_id'] = None if comparison is None else comparison['report_id']
        row['manifest_hash'] = digest
        row['manifest_blob_hash'] = digest
        row.update({name: manifest[name] for name in _RECIPE_ROW_FACTS})
        columns = ','.join(row)
        marks = ','.join('?' * len(row))
        connection.execute(
            f'INSERT INTO improvement_recipes({columns}) VALUES({marks})', list(row.values())
        )
        for position, ref in enumerate(refs):
            connection.execute(
                'INSERT INTO improvement_recipe_trial_refs VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    row['id'],
                    brain,
                    position,
                    ref['trial_id'],
                    ref['attempt'],
                    ref['result_id'],
                    ref['result_hash'],
                    ref['trace_hash'],
                    ref['trace_count'],
                ),
            )
        connection.execute(
            'INSERT INTO improvement_recipe_states VALUES(?,?,?,1,NULL,NULL,?)',
            (row['id'], brain, 'active', now),
        )

    def _replay(self, connection, brain, event_key, payload):
        return self.assets._replay(connection, brain, event_key, 'recipe_capture', payload)

    def capture(
        self,
        principal,
        experiment_id,
        candidate_id,
        decision,
        *,
        expected_generation,
        expected_context_generation,
        event_key,
    ):
        """Record the owner's decision on a candidate: NO_ENTRY, or a procedure stored as an
        encrypted manifest. Replays return the first answer for the same event key."""
        from resonance_store import GoalStore

        brain = _brain(principal)
        _identifier(experiment_id)
        _identifier(candidate_id)
        _generation(expected_generation)
        _generation(expected_context_generation)
        decision = _normalized_decision(decision)
        payload = {
            'experiment_id': experiment_id,
            'candidate_id': candidate_id,
            'decision': decision,
            'expected_generation': expected_generation,
            'expected_context_generation': expected_context_generation,
        }
        if (
            type(self.store) is not GoalStore
            or IM._schema_version(self.store) not in _WRITER_SCHEMAS
        ):
            raise PermissionError('recipe_writer_unavailable')
        scope = (experiment_id, candidate_id, expected_generation, expected_context_generation)
        with closing(self.store._conn()) as connection:
            if (replay := self._replay(connection, brain, event_key, payload)) is not None:
                return replay
            before = self._capture_authenticated(connection, principal, *scope)
        checked_at = min(before['times'])
        now = time.time()
        source_deadline = checked_at + _SOURCE_LIFETIME_SECONDS
        if not 0 <= checked_at <= now or source_deadline <= now:
            raise PermissionError('recipe_source_expired')
        result = {
            'kind': 'NO_ENTRY',
            'experiment_id': experiment_id,
            'candidate_id': candidate_id,
            'source_basis_hash': IM._hash(before['basis']),
            'authority_status': 'not_checked',
            'business_proof': False,
        }
        manifest = None
        if decision['kind'] == 'procedure':
            expires = min(decision['expires_at'], source_deadline)
            if expires <= now:
                raise PermissionError('recipe_source_expired')
            manifest = self._manifest(
                principal,
                brain,
                experiment_id,
                candidate_id,
                decision,
                before,
                (checked_at, expires, now),
            )
            encoded = IM._json(manifest).encode('utf-8')
            if len(encoded) > _MAX_MANIFEST_BYTES:
                raise ValueError('recipe_manifest_too_large')
            digest = self.blobs.write(brain, encoded)
            written_back = digest == hashlib.sha256(encoded).hexdigest()
            if not written_back or self.blobs.read(brain, digest) != encoded:
                raise AssetUnavailable('recipe_manifest_changed')
            result = {
                'kind': 'recorded',
                'recipe_id': manifest['recipe_id'],
                'manifest_hash': digest,
                'experiment_id': experiment_id,
                'candidate_id': candidate_id,
                'authority_status': 'not_checked',
                'business_proof': False,
            }
        with self.store._Tx(self.store) as connection:
            if (replay := self._replay(connection, brain, event_key, payload)) is not None:
                return replay
            # The manifest write was slow: authenticate the encrypted sources, proposal and
            # evidence again, then finish with the SQL-only compare-and-set of the final guard.
            again = self._capture_authenticated(connection, principal, *scope)
            if again != before:
                raise IM.ConflictError('recipe_authority_changed')
            self._final_guard(connection, principal, before)
            expired = checked_at + _SOURCE_LIFETIME_SECONDS <= time.time()
            if expired or (manifest is not None and manifest['expires_at'] <= time.time()):
                raise PermissionError('recipe_source_expired')
            if manifest is not None:
                self._insert_recipe(connection, brain, manifest, digest, before['refs'], now)
            self.assets._event(connection, principal, event_key, 'recipe_capture', payload, result)
            return result
