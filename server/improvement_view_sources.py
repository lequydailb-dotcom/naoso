"""The host's concrete, current capture of the sources behind isolated technical skill views.

C keeps its unknown verdict and A keeps its unreviewed status. No object handed in by a caller,
and no observational permission, counts as proof of quality, of native execution or of
activation.
"""

import contextlib
import dataclasses
import importlib
import json

import improvement_experiments as experiments
import improvement_result_domain as result_domain
import improvement_store as IM
import improvement_trial_records as trial_records
import improvement_view_protocol as view_protocol
import improvement_view_schema as view_schema

# Imported by name on purpose: tests swap this module attribute to pin older comparisons.
from improvement_experiment_protocol import comparison_hash

# The native checks every version 1 report must carry; version 2 adds result_domain.NATIVE_GATES.
_NATIVE_CHECKS = frozenset(
    {
        'materialization',
        'worker_protocol',
        'installation',
        'tool_inventory',
        'side_effects',
        'completion',
        'actual_model',
        'actual_reasoning',
        'native_session',
        'actual_input_use',
    }
)
# Checks that may stay unknown, but only for exactly this reason: the host cannot observe them.
_OBSERVATIONAL = {
    'actual_reasoning': 'native_reasoning_unobserved',
    'actual_input_use': 'semantic_input_use_unobserved',
}
_ROW_VERDICTS = ('pass', 'fail', 'unknown')
_CANDIDATE_TARGET_KEYS = ('target_id', 'base_revision_id', 'base_hash', 'base_generation')
_STATE_TARGET_KEYS = ('canonical_ref', 'identity', 'protected_hash', 'ownership')
_CONTEXT_KEYS = (
    'engine_config_hash',
    'baseline_context_hash',
    'contract_hash',
    'case_set_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)


def _deny(allowed, code):
    """PermissionError(code) unless `allowed`."""
    if not allowed:
        raise PermissionError(code)


def _same(unchanged, code):
    """ConflictError(code) unless `unchanged`: something moved between the reads."""
    if not unchanged:
        raise IM.ConflictError(code)


def _expected_checks(evidence):
    version = evidence.get('native_result_version', 1)
    _deny(type(version) is int and version in (1, 2), 'view_native_inventory_incomplete')
    return _NATIVE_CHECKS | result_domain.NATIVE_GATES if version == 2 else _NATIVE_CHECKS


def _semantic_gate(evidence):
    """The semantic review must pass, or be unknown/owner_required with an owner pass on top."""
    review = evidence['assessment']
    owner = evidence['owner_assessment']

    def owner_said(verdict):
        return owner is not None and owner['verdict'] == verdict

    rejected = (
        review['verdict'] == 'fail'
        or any(finding['verdict'] == 'fail' for finding in review['findings'])
        or owner_said('fail')
    )
    _deny(not rejected, 'view_semantic_rejected')
    if review['verdict'] == 'pass':
        return
    owner_cleared = review['verdict'] in ('unknown', 'owner_required') and owner_said('pass')
    _deny(owner_cleared, 'view_semantic_owner_required')


def _well_formed_check(row) -> bool:
    return (
        type(row) is dict
        and type(row.get('id')) is str
        and row.get('verdict') in _ROW_VERDICTS
        and type(row.get('reason')) is str
    )


def _probe_observations(evidence):
    """The internal gate over current C evidence; its verdict is never rewritten here.

    Returns the sorted ids of the checks that stayed unknown only because they cannot be observed."""
    result_domain.require_product_report(evidence)
    expected = _expected_checks(evidence)
    _semantic_gate(evidence)
    _deny(evidence['dependencies']['verdict'] == 'pass', 'view_dependencies_unresolved')
    native = evidence.get('native_verdict')
    _deny(native in ('pass', 'unknown'), 'view_native_evidence_rejected')
    rows = evidence['native_checks']
    complete = (
        type(rows) is list
        and len(rows) == len(expected)
        and all(_well_formed_check(row) for row in rows)
        and {row['id'] for row in rows} == expected
    )
    _deny(complete, 'view_native_inventory_incomplete')
    unobserved = []
    for row in rows:
        verdict = row['verdict']
        excused = verdict == 'unknown' and _OBSERVATIONAL.get(row['id']) == row.get('reason')
        _deny(verdict == 'pass' or excused, 'view_native_evidence_rejected')
        if excused:
            unobserved.append(row['id'])
    return tuple(sorted(unobserved))


def _owner_event(connection, brain, evidence):
    """The key of the arbitration event that recorded this owner assessment, or None without one."""
    assessment = evidence['owner_assessment']
    if assessment is None:
        return assessment
    wanted = dict(assessment)
    wanted.pop('reason', None)
    events = connection.execute(
        'SELECT event_key,result_json FROM improvement_events WHERE brain_id=? '
        "AND operation='semantic_owner_arbitration' ORDER BY id DESC",
        (brain,),
    )
    match = next((event for event in events if json.loads(event['result_json']) == wanted), None)
    _same(match is not None, 'view_semantic_owner_event_changed')
    return match['event_key']


def _pick(source, keys):
    return {key: source[key] for key in keys}


@dataclasses.dataclass(frozen=True)
class _CapturedSources:
    experiment: dict  # the experiment row, re-read unchanged at the end
    comparison: dict  # the comparison row the views belong to
    arm: dict  # the experiment arm, equal to its frozen copy
    candidate: dict  # the candidate revision under test
    state: dict  # authoring state, including the target
    prepared: tuple  # (context value, host snapshot) from the plan state
    observed: dict  # what the host observed of the target sources
    proposal: dict  # proposal bytes, before and after
    evidence: dict  # current semantic evidence for the candidate
    owner_event_key: str | None  # the owner arbitration event, if any
    observational_unknowns: tuple[str, ...]  # checks that stayed unknown as unobservable

    def _semantic_refs(self):
        refs = _pick(self.evidence, ('receipt_id', 'binding_hash', 'assessment_hash'))
        refs['dependency_hash'] = self.evidence['binding']['dependency_hash']
        refs['owner_event_key'] = self.owner_event_key
        return refs

    def _asset(self, variant):
        cand = self.candidate
        target = self.state['target']
        baseline = variant == 'baseline'
        return {
            'id': cand['base_revision_id'] if baseline else cand['id'],
            'canonical_ref': target['canonical_ref'],
            'before_hash': cand['base_hash'],
            'content_hash': cand['base_hash'] if baseline else cand['content_hash'],
            'identity': target['identity'],
            'authority_hash': self.observed['source_authority_hash'],
            'origin': variant,
        }

    def _manifest_body(self, variant, semantic):
        context = self.prepared[0]
        cand = self.candidate
        body = {
            'version': 1,
            'evidence_class': 'technical',
            'brain_id': cand['brain_id'],
            'experiment_id': self.experiment['id'],
            'context_id': context['context_id'],
            'context_generation': context['context_generation'],
            'comparison_id': self.comparison['id'],
            'comparison_hash': comparison_hash(self.comparison),
            'definition_hash': self.experiment['definition_hash'],
            'arm_ordinal': self.comparison['ordinal'],
            'arm_hash': self.comparison['arm_hash'],
            'candidate_id': cand['id'],
            'variant': variant,
            'target': _pick(cand, _CANDIDATE_TARGET_KEYS)
            | _pick(self.state['target'], _STATE_TARGET_KEYS),
        }
        body.update(_pick(context, _CONTEXT_KEYS))
        body['source_authority_hash'] = self.observed['source_authority_hash']
        body['semantic'] = semantic
        body['assets'] = [self._asset(variant)]
        return body

    def manifests(self):
        """{variant: view manifest} for the baseline and the candidate."""
        semantic = self._semantic_refs()
        return {
            variant: view_protocol.view_manifest(self._manifest_body(variant, semantic))
            for variant in ('baseline', 'candidate')
        }


def _fetch(connection, sql, params, refusal):
    found = connection.execute(sql, params).fetchone()
    if found is None:
        raise PermissionError(refusal)
    return found


def capture_sources(plans, semantic, principal, comparison_id, generation, *, connection=None):
    """The private concrete service boundary; reuses the caller's writer connection when given."""
    if connection is None:
        with contextlib.closing(plans.store._conn()) as reader:
            return capture_sources(
                plans, semantic, principal, comparison_id, generation, connection=reader
            )
    brain = trial_records._brain(principal)
    experiments._identifier(comparison_id)
    experiments._generation(generation)
    _deny(IM._schema_version(plans.store) >= 7, 'comparison_views_unavailable')
    view_schema.assert_installed(connection)
    comparison = dict(
        _fetch(
            connection,
            'SELECT * FROM improvement_comparisons WHERE id=? AND brain_id=?',
            (comparison_id, brain),
            'comparison_unavailable',
        )
    )
    experiment_id = comparison['experiment_id']
    arm = _fetch(
        connection,
        'SELECT * FROM improvement_experiment_arms WHERE experiment_id=? AND brain_id=? AND ordinal=?',
        (experiment_id, brain, comparison['ordinal']),
        'experiment_arm_unavailable',
    )
    qualification = importlib.import_module('improvement_experiment_qualification')
    experiment = plans.records._row(connection, brain, experiment_id)
    case_set_id = json.loads(experiment['definition_json'])['case_set_id']
    qualification.require_tuning_families(connection, brain, case_set_id)
    candidate = plans.authoring.records._row(connection, brain, arm['candidate_id'])
    # Grant, policy and source scope are checked before any encrypted context is read.
    state = plans.authoring._state(
        connection,
        principal,
        experiment_id,
        candidate['target_id'],
        candidate['base_revision_id'],
        candidate['base_hash'],
    )
    current, prepared = plans._state(
        connection,
        principal,
        experiment_id,
        generation,
        unsealed=comparison['kind'] == 'tuning',
        source_split='tuning',
    )
    in_scope = (
        comparison['definition_hash'] == current['definition_hash']
        and comparison['arm_hash'] == arm['envelope_hash']
        and candidate['experiment_id'] == current['id']
        and candidate['context_id'] == current['context_id']
        and candidate['target_id'] == current['target_id']
    )
    _same(in_scope, 'comparison_view_scope_changed')
    frozen = plans._frozen_arm(connection, principal, current, prepared, comparison['ordinal'])
    _same(dict(frozen) == dict(arm), 'comparison_view_arm_changed')
    observed, before = plans.authoring.observe(principal, state['target'])
    proposal = plans.authoring.read_proposal(
        connection, principal, candidate, state, observed, before
    )
    evidence = semantic.current_evidence(principal, candidate['id'], expected_generation=generation)
    unknowns = _probe_observations(evidence)
    binding = evidence['binding']
    same_sources = (
        binding['source_authority_hash'] == observed['source_authority_hash']
        and binding['definition_hash'] == current['definition_hash']
    )
    _same(same_sources, 'comparison_view_semantic_changed')
    owner_event = _owner_event(connection, brain, evidence)
    plans.authoring._guard(connection, principal, state, observed)
    plans.host._snapshot_observe(principal, prepared[1])
    latest = plans.records._row(connection, brain, current['id'])
    _same(dict(latest) == dict(current), 'comparison_view_generation_changed')
    return _CapturedSources(
        experiment=dict(current),
        comparison=comparison,
        arm=dict(arm),
        candidate=dict(candidate),
        state=state,
        prepared=prepared,
        observed=observed,
        proposal=proposal,
        evidence=evidence,
        owner_event_key=owner_event,
        observational_unknowns=unknowns,
    )


@dataclasses.dataclass(frozen=True)
class ResolvedView:
    """What the host hands back, with immutable bytes; reading the manifest decodes a fresh copy."""

    view_id: str  # the effective view row
    comparison_id: str  # the comparison it was frozen for
    binding_hash: str  # hash of the comparison binding
    manifest_hash: str  # hash of `manifest_bytes`
    manifest_bytes: bytes  # the canonical manifest, as stored
    content: bytes  # the skill bytes this variant runs with
    observational_unknowns: tuple[str, ...]  # copied from the capture

    @property
    def manifest(self):
        """A freshly decoded dict, so a caller can never alter the stored bytes."""
        return json.loads(self.manifest_bytes)
