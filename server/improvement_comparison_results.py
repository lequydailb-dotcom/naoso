"""Paired-case comparison arithmetic over trial results the host has already verified.

Nothing in this layer runs a trial, accepts a dataset or activates a candidate. Repeats of one
case only check that the case is stable; they never count as extra independent samples.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import time
from contextlib import closing
from math import comb
from pathlib import Path

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_experiment_protocol import (
    comparison_hash,
    comparison_matrix,
    definition,
    matrix_cell,
    validate_request_v2,
)
from improvement_qualification_records import require_product_store

_VERDICTS = {'pass', 'fail', 'unknown'}
_SPLITS = ('tuning', 'qualification', 'regression')
_SHA256_HEX = re.compile('[0-9a-f]{64}')
_MAX_BLOB_BYTES = 1048576

# Every native execution check a result must report; integrity passes only when all of them pass.
_NATIVE_CHECKS = frozenset(
    """
    materialization contract_projection workspace_binding worker_protocol installation
    tool_inventory prompt_installation asset_installation asset_observed_use actual_reasoning
    context_coverage fixture_inventory source_coverage actual_model session_binding side_effects
    completion event_coverage
    """.split()
)

_REPORT_KEYS = frozenset(
    {
        'version',
        'experiment_id',
        'comparison_id',
        'definition_hash',
        'comparison_hash',
        'matrix_hash',
        'arm_hash',
        'policy',
        'result_refs',
        'summary',
    }
)
_PINNED_DEFINITION_KEYS = (
    'experiment_id',
    'base_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)

_COMPARISON_SQL = 'SELECT * FROM improvement_comparisons WHERE id=? AND brain_id=?'
_ARM_SQL = (
    'SELECT * FROM improvement_experiment_arms WHERE experiment_id=? AND brain_id=? AND ordinal=?'
)
_CASE_ROWS_SQL = (
    'SELECT case_json FROM improvement_cases WHERE brain_id=? AND case_set_id=? ORDER BY id'
)
_ATTEMPT_SQL = (
    'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND brain_id=? AND attempt=?'
)
_CALL_SQL = (
    'SELECT id,brain_id,purpose,reason_ref,context_ref,engine_at FROM agent_calls WHERE id=?'
)
# The result must belong to an attempt whose engine call really ran, for this trial and experiment.
_RESULT_SQL = (
    'SELECT r.* FROM improvement_trial_results r '
    'JOIN improvement_trial_attempts a ON a.trial_id=r.trial_id AND a.brain_id=r.brain_id AND a.attempt=r.attempt '
    'JOIN agent_calls c ON c.id=a.call_id AND c.brain_id=r.brain_id '
    'JOIN improvement_trials t ON t.id=r.trial_id AND t.brain_id=r.brain_id '
    'WHERE r.id=? AND r.brain_id=? AND r.trial_id=? AND a.engine_at IS NOT NULL AND c.engine_at IS NOT NULL '
    "AND c.purpose='improve_probe' AND c.reason_ref=('improvement_trial:'||r.trial_id||':attempt:'||r.attempt) "
    "AND c.context_ref=('improvement:'||json_extract(t.request_json,'$.pins.experiment_id'))"
)
_ARTIFACT_SQL = (
    'SELECT * FROM improvement_trial_artifacts WHERE brain_id=? AND trial_id=? AND attempt=?'
)
_REPORT_INSERT_SQL = 'INSERT OR IGNORE INTO improvement_comparison_reports VALUES(?,?,?,?,?,?,?,?)'
_BUMP_GENERATION_SQL = 'UPDATE improvement_experiments SET generation=generation+1,updated_at=? WHERE id=? AND brain_id=?'
_REPORT_SQL = 'SELECT * FROM improvement_comparison_reports WHERE id=? AND brain_id=?'

# Errors that mean "this cell has no usable result" rather than a broken comparison.
_POINTER_DOUBTS = (KeyError, TypeError, ValueError, PermissionError, AssetUnavailable)

# Modules whose exact source decides a verdict, so the report policy pins their hashes.
_POLICY_MODULES = (
    ('protocol', 'improvement_experiment_protocol'),
    ('checks', 'improvement_trial_checks'),
    ('results', 'improvement_trial_results'),
    ('view_request', 'improvement_view_trial_protocol'),
    ('view_manifest', 'improvement_view_protocol'),
)


def _policy_source_files():
    paths = {'comparison': __file__}
    for name, module in _POLICY_MODULES:
        paths[name] = importlib.import_module(module).__file__
    return paths


def _criterion_shape_ok(item, seen):
    if type(item) is not dict:
        return False
    ident = item.get('id')
    return (
        type(ident) is str
        and 0 < len(ident) <= 128
        and ident not in seen
        and item.get('category') in ('mandatory', 'business')
        and type(item.get('critical')) is bool
    )


def _criteria_of(value, contract):
    """Check the frozen contract against the definition.

    Returns every criterion id, and the ids whose loss rejects a candidate outright (mandatory or
    critical ones)."""
    if type(contract) is not dict or IM._hash(contract) != value['contract_hash']:
        raise ValueError('comparison_contract_changed')
    endpoint = value['endpoint']['criterion_id']
    wanted_metric = {'criterion_id': endpoint, 'direction': 'higher', 'aggregation': 'all_pass'}
    listed = contract.get('criteria')
    if contract.get('primary_metric') != wanted_metric:
        raise ValueError('comparison_endpoint_changed')
    if type(listed) is not list or not 1 <= len(listed) <= 12:
        raise ValueError('comparison_endpoint_changed')
    known, must_hold = set(), set()
    for item in listed:
        if not _criterion_shape_ok(item, known):
            raise ValueError('invalid_comparison_criteria')
        known.add(item['id'])
        if item['critical'] or item['category'] == 'mandatory':
            must_hold.add(item['id'])
    if endpoint not in known:
        raise ValueError('comparison_endpoint_changed')
    return known, must_hold


def _case_shape_ok(case, seen_ids, seen_families):
    if type(case) is not dict:
        return False
    ident, family, prints = case.get('id'), case.get('family_key'), case.get('fingerprints')
    if type(ident) is not str or not ident or ident in seen_ids:
        return False
    if type(family) is not str or not family or family in seen_families:
        return False
    if case.get('split') not in _SPLITS or type(prints) is not list or not prints:
        return False
    # Fingerprints are non-empty strings, each declared once.
    return all(type(token) is str and token for token in prints) and len(set(prints)) == len(prints)


def _matrix_cases(value, matrix, manifest):
    """Validate the case set and matrix; return the cases (by id) that this matrix compares."""
    listed = manifest.get('cases') if type(manifest) is dict else None
    if type(manifest) is not dict or IM._hash(manifest) != value['case_set_hash']:
        raise ValueError('comparison_case_set_changed')
    if type(listed) is not list or not 1 <= len(listed) <= 1000:
        raise ValueError('comparison_case_set_changed')
    by_id, families = {}, set()
    for case in listed:
        if not _case_shape_ok(case, by_id, families):
            raise ValueError('invalid_comparison_case')
        by_id[case['id']] = case
        families.add(case['family_key'])
    if type(matrix) is not dict or matrix.get('kind') not in ('tuning', 'final'):
        raise ValueError('invalid_comparison_matrix')
    in_scope = ('tuning',) if matrix['kind'] == 'tuning' else ('qualification', 'regression')
    chosen = {ident: case for ident, case in by_id.items() if case['split'] in in_scope}
    try:
        rebuilt = comparison_matrix(
            value,
            matrix['arm_hash'],
            matrix['ordinal'],
            matrix['kind'],
            list(chosen),
            manifest['seed'],
        )
    except (KeyError, TypeError) as error:
        raise ValueError('invalid_comparison_matrix') from error
    if rebuilt != matrix:
        raise ValueError('comparison_matrix_changed')
    return chosen


def _fold_repeats(rows, identifiers):
    """Reduce the repeats of one case and variant to a verdict per criterion.

    Returns (verdicts, criteria that flipped between repeats, whether every repeat ran cleanly,
    criteria that failed in some clean repeat)."""

    def failed_somewhere(ident):
        return any(
            row is not None and row['integrity'] == 'pass' and row['criteria'][ident] == 'fail'
            for row in rows
        )

    failures = set(filter(failed_somewhere, identifiers))
    # Product answers from an invalid execution never make a paired win or loss.
    if not all(row is not None and row['integrity'] == 'pass' for row in rows):
        return dict.fromkeys(identifiers, 'unknown'), set(), False, failures
    verdicts, flipped = {}, set()
    for ident in identifiers:
        answers = {row['criteria'][ident] for row in rows}
        if len(answers) == 1 and 'unknown' not in answers:
            verdicts[ident] = answers.pop()
            continue
        verdicts[ident] = 'unknown'
        if 'unknown' not in answers:
            flipped.add(ident)
    return verdicts, flipped, True, failures


def _statistics(outcomes, multiple_tests):
    """One-sided exact sign test over the discordant pairs, Bonferroni-style 0.05 threshold."""
    wins, losses = outcomes['win'], outcomes['loss']
    discordant = wins + losses
    tail = sum(comb(discordant, k) for k in range(wins, discordant + 1))
    space = 2**discordant
    bar = 20 * multiple_tests
    return dict(
        wins=wins,
        losses=losses,
        ties=outcomes['tie'],
        unknown=outcomes['unknown'],
        discordant=discordant,
        tail_numerator=str(tail),
        tail_denominator=str(space),
        p_value=tail / space,
        threshold_denominator=bar,
        significant=discordant >= 5 and bar * tail <= space,
    )


def _check_cell_row(row, position, identifiers):
    good = (
        type(row) is dict
        and set(row) == {'position', 'integrity', 'criteria'}
        and type(row['position']) is int
        and row['position'] == position
        and type(row['integrity']) is str
        and row['integrity'] in _VERDICTS
        and type(row['criteria']) is dict
        and set(row['criteria']) == identifiers
        and all(type(word) is str and word in _VERDICTS for word in row['criteria'].values())
    )
    if not good:
        raise ValueError('invalid_comparison_cell_evidence')


def _paired_outcome(baseline, candidate):
    if 'unknown' in (baseline, candidate):
        return 'unknown'
    if baseline == candidate:
        return 'tie'
    return 'win' if candidate == 'pass' else 'loss'


def _declared_separate(all_cases, qualification):
    """No qualification case shares a fingerprint with another case. This catches overlap that was
    declared; it says nothing about real scientific independence."""
    used = {
        token
        for case in all_cases
        if case['split'] != 'qualification'
        for token in case['fingerprints']
    }
    for case in qualification:
        own = set(case['fingerprints'])
        if used & own:
            return False
        used |= own
    return True


def aggregate(value, matrix, contract, manifest, evidence):
    """Compare every expected cell. The rows are host projections, never HTTP input.

    Each position holds either None (an explicit missing marker) or the exact integrity and
    criterion verdict projection of its pinned immutable result. Product criteria and native
    execution integrity are kept apart on purpose.
    """
    value = definition(value)
    identifiers, required = _criteria_of(value, contract)
    cases = _matrix_cases(value, matrix, manifest)
    expected_cells = 2 * len(matrix['pairs'])
    if type(evidence) is not list or len(evidence) != expected_cells:
        raise ValueError('comparison_cell_coverage_changed')
    integrity = dict.fromkeys(('pass', 'fail', 'unknown', 'missing'), 0)
    by_cell = {}
    for position, row in enumerate(evidence):
        cell = matrix_cell(matrix, position)
        if row is None:
            integrity['missing'] += 1
        else:
            _check_cell_row(row, position, identifiers)
            integrity[row['integrity']] += 1
        by_cell[cell['case_id'], cell['variant'], cell['repeat']] = row

    repeats = range(1, value['repeat_policy']['repeats'] + 1)
    complete = integrity['pass'] == expected_cells
    outcomes = {split: dict.fromkeys(('win', 'loss', 'tie', 'unknown'), 0) for split in _SPLITS}
    required_losses = unstable_cases = 0
    primary = value['endpoint']['criterion_id']
    for case_id, case in cases.items():
        base_rows = [by_cell[case_id, 'baseline', n] for n in repeats]
        base, base_flips, base_clean, _ = _fold_repeats(base_rows, identifiers)
        cand_rows = [by_cell[case_id, 'candidate', n] for n in repeats]
        cand, cand_flips, cand_clean, cand_failures = _fold_repeats(cand_rows, identifiers)
        decided = 'unknown' not in (*base.values(), *cand.values())
        complete = complete and base_clean and cand_clean and decided
        unstable_cases += bool(base_flips or cand_flips)
        # A required criterion the baseline passes may never fail in any clean candidate repeat.
        required_losses += sum(base[name] == 'pass' and name in cand_failures for name in required)
        outcomes[case['split']][_paired_outcome(base[primary], cand[primary])] += 1

    stats = _statistics(outcomes['qualification'], value['decision_policy']['multiple_tests'])
    qualification = [case for case in cases.values() if case['split'] == 'qualification']
    separate = _declared_separate(manifest['cases'], qualification)
    family_count = len({case['family_key'] for case in qualification})
    regression_count = sum(case['split'] == 'regression' for case in cases.values())
    regression_lost = bool(outcomes['regression']['loss'])
    clean = complete and not required_losses
    numeric_gate = bool(
        matrix['kind'] == 'final'
        and value['repeat_policy']['kind'] == 'pilot'
        and clean
        and not regression_lost
        and separate
        and family_count >= 20
        and regression_count >= 12
        and stats['significant']
    )
    tuning = outcomes['tuning']
    selection_supported = bool(
        matrix['kind'] == 'tuning' and clean and tuning['win'] > tuning['loss']
    )
    if required_losses or regression_lost:
        verdict = 'rejected'
    elif numeric_gate or selection_supported:
        verdict = 'eligible'
    else:
        verdict = 'inconclusive'
    pilot = dict(
        numeric_gate=numeric_gate,
        qualification_family_count=family_count,
        regression_count=regression_count,
        declared_separation=separate,
    )
    return dict(
        version=1,
        complete=bool(complete),
        expected_cells=expected_cells,
        integrity=integrity,
        stability={'unstable_cases': unstable_cases},
        outcomes=outcomes,
        required_loss_count=required_losses,
        statistics=stats,
        pilot=pilot,
        selection_supported=selection_supported,
        mechanical_verdict=verdict,
        evidence_class=value['evidence_class'],
        business_eligibility='unverified',
        independence='unverified',
    )


def _worst(verdicts):
    """fail beats unknown beats pass; nothing at all is unknown."""
    seen = list(verdicts)
    if 'fail' in seen:
        return 'fail'
    if not seen or 'unknown' in seen:
        return 'unknown'
    return 'pass'


def _is_sha256(text):
    return type(text) is str and _SHA256_HEX.fullmatch(text) is not None


def _report_identity_ok(report, value, request, trial_id, attempt, view_runtime):
    if type(report) is not dict:
        return False
    version, number = report.get('version'), report.get('attempt')
    return (
        type(version) is int
        and version == (4 if view_runtime else 2)
        and (not view_runtime or report.get('effective_view') == request['view'])
        and report.get('trial_id') == trial_id
        and type(number) is int
        and number == attempt
        and report.get('request_hash') == IM._hash(request)
        and report.get('experiment_lineage') == request['lineage']
        and report.get('contract_hash') == value['contract_hash']
        and request['pins']['contract_hash'] == value['contract_hash']
        and report.get('execution_status') in ('completed', 'failed')
        and _is_sha256(report.get('artifact_hash'))
    )


def _evaluation_ok(evaluation, value, request, report, criterion_count):
    if type(evaluation) is not dict:
        return False
    version, listed = evaluation.get('version'), evaluation.get('criteria')
    return (
        type(version) is int
        and version == 1
        and evaluation.get('case_id') == request['case_id']
        and evaluation.get('contract_hash') == value['contract_hash']
        and evaluation.get('evaluator') == value['evaluator']
        and evaluation.get('output_hash') == report['artifact_hash']
        and type(listed) is list
        and len(listed) == criterion_count
    )


def _output_ok(output, contract, report):
    """Exactly one output file: the contract's path, the reported hash, at most 1 MiB."""
    if type(output) is not list or len(output) != 1 or type(output[0]) is not dict:
        return False
    entry = output[0]
    size = entry.get('size')
    return (
        entry.get('path') == contract['output']['path']
        and entry.get('sha256') == report['artifact_hash']
        and type(size) is int
        and 0 <= size <= _MAX_BLOB_BYTES
    )


def _criterion_matches(item, expected, already):
    if type(item) is not dict:
        return False
    ident, word = item.get('id'), item.get('verdict')
    if ident not in expected or ident in already:
        return False
    if type(word) is not str or word not in _VERDICTS or type(item.get('critical')) is not bool:
        return False
    pinned = expected[ident]
    return all(item.get(key) == pinned[key] for key in ('kind', 'category', 'critical'))


def _check_native_decisions(decisions):
    def allowed(row):
        if type(row) is not dict or set(row) != {'decision', 'durable_evidence_hash'}:
            return False
        return row.get('decision') == 'allow' and _is_sha256(row.get('durable_evidence_hash'))

    if type(decisions) is not list or len(decisions) != 4 or not all(map(allowed, decisions)):
        raise ValueError('invalid_comparison_native_decisions')


def _execution_integrity(report, native_gates):
    """Missing native checks can never add up to a passing integrity."""
    checks = report.get('mandatory')
    if type(checks) is not list or len(checks) > 100:
        raise ValueError('invalid_comparison_execution_checks')
    seen = {}
    for row in checks:
        ident = row.get('id') if type(row) is dict else None
        word = row.get('verdict') if type(row) is dict else None
        if (
            type(ident) is not str
            or ident in seen
            or type(word) is not str
            or word not in _VERDICTS
        ):
            raise ValueError('invalid_comparison_execution_checks')
        seen[ident] = word
    wanted = _NATIVE_CHECKS
    if 'native_decisions' in report:
        wanted = _NATIVE_CHECKS | native_gates
        _check_native_decisions(report['native_decisions'])
    if report['execution_status'] != 'completed':
        return 'fail'
    return _worst(seen.values()) if set(seen) == wanted else 'unknown'


def project_result(value, contract, request, trial_id, attempt, report):
    """Check a result's identities, then derive its product and its execution verdicts.

    The scoped store separately verifies the exact encrypted result hash and the linked trial and
    attempt; this only reads the decrypted report.
    """
    from improvement_result_domain import NATIVE_GATES, require_product_report
    from improvement_view_trial_protocol import validate_request_v4

    require_product_report(report)
    value = definition(value)
    identifiers, _ = _criteria_of(value, contract)
    version = request.get('version') if type(request) is dict else None
    view_runtime = type(version) is int and version == 4
    request = validate_request_v4(request) if view_runtime else validate_request_v2(request)
    if not _report_identity_ok(report, value, request, trial_id, attempt, view_runtime):
        raise ValueError('comparison_result_identity_changed')
    evaluation = report.get('evaluation')
    if not _evaluation_ok(evaluation, value, request, report, len(identifiers)):
        raise ValueError('comparison_evaluation_changed')
    if not _output_ok(evaluation.get('output_manifest'), contract, report):
        raise ValueError('comparison_output_changed')
    expected = {item['id']: item for item in contract['criteria']}
    criteria = {}
    for item in evaluation['criteria']:
        if not _criterion_matches(item, expected, criteria):
            raise ValueError('comparison_criterion_changed')
        criteria[item['id']] = item['verdict']
    by_category = {
        category: _worst(
            criteria[key] for key, row in expected.items() if row['category'] == category
        )
        for category in ('mandatory', 'business')
    }
    endpoint = value['endpoint']['criterion_id']
    summary_ok = (
        evaluation.get('mandatory_verdict') == by_category['mandatory']
        and evaluation.get('business_verdict') == by_category['business']
        and evaluation.get('verdict') == _worst(by_category.values())
        and evaluation.get('primary_metric')
        == {**contract['primary_metric'], 'verdict': criteria[endpoint]}
    )
    if not summary_ok:
        raise ValueError('comparison_evaluation_summary_changed')
    return {'integrity': _execution_integrity(report, NATIVE_GATES), 'criteria': criteria}


class ComparisonResults:
    """Host-owned reports over exact results, kept in the existing encrypted shared store.

    No result selector or verdict is ever taken from owner JSON. Creating a report snapshots every
    expected cell, and reading it later always resolves those same exact references.
    """

    def __init__(self, plans):
        import improvement_comparison_plans as plan_module
        import improvement_trial_results as trial_results

        if type(plans) is not plan_module.ExperimentPlans:
            raise TypeError('concrete_comparison_plans_required')
        self.plans, self.records = plans, plans.records
        self.assets, self.store, self.blobs = plans.assets, plans.store, plans.blobs
        self.results = trial_results.TrialResults(plans.admission.trials)

    @classmethod
    def from_existing(cls, assets):
        """A cold reader of history: no Host or Plans factory, no migration, no recovery."""
        import improvement_experiments as experiments
        import improvement_trial_results as trial_results
        import improvement_trials as trials

        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_comparison_assets_required')
        cold = cls.__new__(cls)
        cold.plans, cold.assets = None, assets
        cold.store, cold.blobs = assets.store, assets.blobs
        cold.records = experiments.ExperimentRecords(assets)
        cold.results = trial_results.TrialResults(trials.TrialStore(assets))
        return cold

    def _metadata(self, db, brain_id, wanted_id):
        import improvement_cases as case_module

        found = db.execute(_COMPARISON_SQL, (wanted_id, brain_id)).fetchone()
        if found is None:
            raise PermissionError('comparison_unavailable')
        experiment = self.records._row(db, brain_id, found['experiment_id'])
        self.records._public(experiment)
        value = definition(json.loads(experiment['definition_json']))
        contract_row = case_module.CaseStore._row(
            db, 'improvement_contracts', brain_id, value['contract_id']
        )
        contract = json.loads(contract_row['contract_json'])
        case_module._contract(contract)
        case_set = case_module.CaseStore._row(
            db, 'improvement_case_sets', brain_id, value['case_set_id']
        )
        manifest = json.loads(case_set['manifest_json'])
        arm_row = db.execute(_ARM_SQL, (experiment['id'], brain_id, found['ordinal'])).fetchone()
        pinned = arm_row is not None and (
            arm_row['envelope_hash'] == found['arm_hash']
            and IM._hash(json.loads(arm_row['envelope_json'])) == arm_row['envelope_hash']
            and found['definition_hash'] == experiment['definition_hash']
            and contract_row['manifest_hash'] == value['contract_hash']
            and case_set['manifest_hash'] == value['case_set_hash']
        )
        if not pinned:
            raise AssetUnavailable('comparison_metadata_changed')
        # The stored case rows must still be exactly the frozen manifest's cases.
        case_params = (brain_id, value['case_set_id'])
        stored = [json.loads(entry[0]) for entry in db.execute(_CASE_ROWS_SQL, case_params)]

        def by_id(item):
            return item['id']

        if sorted(stored, key=by_id) != sorted(manifest['cases'], key=by_id):
            raise AssetUnavailable('comparison_case_membership_changed')
        matrix_bytes = self.blobs.read(brain_id, found['matrix_blob_hash'])
        matrix = json.loads(matrix_bytes)
        _criteria_of(value, contract)
        _matrix_cases(value, matrix, manifest)
        matrix_ok = (
            len(matrix_bytes) <= _MAX_BLOB_BYTES
            and matrix_bytes == IM._json(matrix).encode('utf-8')
            and IM._hash(matrix) == found['matrix_hash']
            and found['matrix_blob_hash'] == found['matrix_hash']
            and found['cell_count'] == 2 * len(matrix['pairs'])
            and all(matrix[key] == found[key] for key in ('arm_hash', 'ordinal', 'kind'))
        )
        if not matrix_ok:
            raise AssetUnavailable('comparison_matrix_changed')
        return dict(
            comparison=dict(found),
            definition=value,
            contract=contract,
            manifest=manifest,
            matrix=matrix,
            arm=json.loads(arm_row['envelope_json']),
        )

    def _guard(self, db, actor, frozen, generation):
        import improvement_comparison_links as link_module
        import improvement_experiment_lineage as lineage

        value, row_of = frozen['definition'], frozen['comparison']
        uses_views = link_module.has_view_binding(db, actor.brain_id, row_of['id'])
        extra = {'source_split': 'tuning'} if uses_views else {}
        state_row, prepared = self.plans._state(
            db,
            actor,
            value['experiment_id'],
            generation,
            unsealed=row_of['kind'] == 'tuning',
            **extra,
        )
        frozen_arm = self.plans._frozen_arm(db, actor, state_row, prepared, row_of['ordinal'])
        if prepared[0] != value or frozen_arm['envelope_hash'] != row_of['arm_hash']:
            raise ValueError('comparison_authority_changed')
        self.plans.host._snapshot_observe(actor, prepared[1])
        if uses_views:
            self._check_views(db, actor, row_of, generation)
        lineage.current_fences(db, actor.brain_id, frozen)

    def _check_views(self, db, actor, row_of, generation):
        import improvement_views as view_module

        resolver = self.plans.host._views
        if type(resolver) is not view_module.EffectiveViews or resolver.plans is not self.plans:
            raise PermissionError('view_resolver_unavailable')
        # Checks both frozen manifests and their current meaning and dependencies, then captures
        # the real sources, after all the slow lineage I/O is done.
        if row_of['kind'] != 'final':
            resolver.load_current(actor, row_of['id'], 'baseline')
            return
        import improvement_view_qualification as qualification

        preview = qualification.ViewQualification(self.plans, resolver).preview
        preview(db, actor, row_of['id'], expected_generation=generation)

    @staticmethod
    def _expected_lineage(value, row_of, frozen, slot, position):
        return dict(
            version=1,
            context_id=value['context_id'],
            definition_hash=row_of['definition_hash'],
            comparison_id=row_of['id'],
            comparison_hash=comparison_hash(row_of),
            matrix_hash=row_of['matrix_hash'],
            arm_ordinal=row_of['ordinal'],
            arm_hash=row_of['arm_hash'],
            candidate_id=frozen['arm']['candidate_id'],
            pair_id=slot['pair_id'],
            cell_position=position,
        )

    def _snapshot(self, db, brain_id, frozen):
        """Capture every cell slot with SQL only, missing and unfinished ones included, so a later
        publication can compare and swap against it."""
        import improvement_comparison_links as link_module
        import improvement_view_history as view_history

        row_of, value = frozen['comparison'], frozen['definition']
        link_table = link_module.comparison_table(db, brain_id, row_of['id'])
        uses_views = link_table == 'improvement_view_trial_links'
        view_binding = None
        if uses_views:
            view_binding = view_history.metadata(db, brain_id, row_of['id'])
            if view_binding is None:
                raise AssetUnavailable('comparison_views_unavailable')
            current = self.records._row(db, brain_id, value['experiment_id'])['generation']
            view_history.require_publication(db, brain_id, view_binding, current)
        query = f'SELECT * FROM {link_table} WHERE comparison_id=? AND brain_id=? LIMIT 4001'
        by_position = {
            entry['cell_position']: dict(entry)
            for entry in db.execute(query, (row_of['id'], brain_id))
        }
        slots = range(row_of['cell_count'])
        if any(type(key) is not int or key not in slots for key in by_position):
            raise AssetUnavailable('comparison_cell_link_changed')
        cells = []
        for position in slots:
            slot_link = by_position.get(position)
            if slot_link is None:
                cells.append(None)
                continue
            cells.append(
                self._capture_cell(db, brain_id, frozen, position, slot_link, view_binding)
            )
        return cells

    def _capture_cell(self, db, brain_id, frozen, position, slot_link, view_binding):
        """Load the trial linked to one cell and prove it was run for exactly that cell."""
        import improvement_view_trial_protocol as view_trials

        row_of, value = frozen['comparison'], frozen['definition']
        trial = self.results.trials._row(db, brain_id, slot_link['trial_id'])
        check_request = (
            validate_request_v2 if view_binding is None else view_trials.validate_request_v4
        )
        request = check_request(json.loads(trial['request_json']))
        slot = matrix_cell(frozen['matrix'], position)
        pins = {key: value[key] for key in _PINNED_DEFINITION_KEYS}
        pins['candidate_bundle_hash'] = row_of['arm_hash']
        lineage = self._expected_lineage(value, row_of, frozen, slot, position)
        consistent = (
            trial['request_hash'] == IM._hash(request)
            and slot_link['request_hash'] == trial['request_hash']
            and slot_link['experiment_id'] == value['experiment_id']
            and all(slot_link[key] == item for key, item in slot.items())
            and request['pins'] == pins
            and request['lineage'] == lineage
            and request['case_set_id'] == value['case_set_id']
            and all(request[key] == slot[key] for key in ('case_id', 'variant', 'repeat'))
            and request['baseline_context_hash'] == value['baseline_context_hash']
            and request['target_generations'] == {value['target_id']: value['base_generation']}
        )
        if not consistent:
            raise AssetUnavailable('comparison_trial_lineage_changed')
        if view_binding is not None:
            self._check_cell_view(view_binding, slot_link, request)
        return dict(
            trial=dict(trial), request=request, **self._attempt_and_call(db, brain_id, trial)
        )

    @staticmethod
    def _check_cell_view(view_binding, slot_link, request):
        entry = view_binding['views'][request['variant']]
        bound = dict(
            view_id=entry['view_id'],
            view_hash=entry['manifest_hash'],
            binding_hash=view_binding['binding_hash'],
        )
        pinned = request['view']
        if pinned != bound or any(slot_link[key] != part for key, part in pinned.items()):
            raise AssetUnavailable('comparison_trial_view_changed')

    @staticmethod
    def _attempt_and_call(db, brain_id, trial):
        attempt_row = db.execute(_ATTEMPT_SQL, (trial['id'], brain_id, trial['attempt'])).fetchone()
        if attempt_row is None:
            return {'attempt': None, 'call': None}
        call_row = db.execute(_CALL_SQL, (attempt_row['call_id'],)).fetchone()
        return {
            'attempt': dict(attempt_row),
            'call': None if call_row is None else dict(call_row),
        }

    @staticmethod
    def _policy(value):
        # The policy is pinned to the exact source of every module that decides a verdict.
        digests = {
            name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for name, path in _policy_source_files().items()
        }
        return {
            'id': 'complete-paired-results',
            'version': 1,
            'decision_policy': value['decision_policy'],
            'evaluator': value['evaluator'],
            'source_hash': IM._hash(digests),
        }

    def _locate_result(self, brain_id, item, ref, replaying):
        """The pinned result row behind one captured cell, or None when it has none yet.

        Replaying a saved report must find exactly the referenced row; a fresh report
        follows the attempt's own result pointer and treats any doubt as no result."""
        import improvement_trials as trials

        if item is None:
            return None
        trial, attempt_row = item['trial'], item['attempt']
        if replaying:
            if ref[1] is None:
                return None
            return self._result_row(brain_id, trial['id'], ref[1], ref[2])
        finished = (
            trial['status'] in trials.TERMINAL
            and attempt_row is not None
            and attempt_row['status'] in trials.TERMINAL
            and attempt_row['engine_at'] is not None
            and attempt_row['result_json']
        )
        if not finished:
            return None
        try:
            pointer = json.loads(attempt_row['result_json'])
            hit = self._result_row(
                brain_id, trial['id'], pointer['result_id'], pointer['result_hash']
            )
            same_attempt = hit['attempt'] == attempt_row['attempt']
            return hit if same_attempt and hit['blob_hash'] == pointer['blob_hash'] else None
        except _POINTER_DOUBTS:
            return None

    def _cell_evidence(self, actor, frozen, item, hit):
        """Project one located result; any doubt about it makes that cell UNKNOWN, not an error."""
        import cryptography.fernet as fernet

        try:
            decrypted = self.results.read(
                actor, hit['trial_id'], hit['attempt'], result_id=hit['id']
            )
            if IM._hash(decrypted) != hit['result_hash']:
                raise AssetUnavailable('comparison_result_changed')
            projection = project_result(
                frozen['definition'],
                frozen['contract'],
                item['request'],
                hit['trial_id'],
                hit['attempt'],
                decrypted,
            )
            self._artifact(actor.brain_id, hit, decrypted)
        except (*_POINTER_DOUBTS, fernet.InvalidToken):
            return None
        return projection

    def _evidence(self, actor, frozen, cells, *, refs=None):
        # A domain refusal is categorical: it sits outside the per-cell UNKNOWN recovery.
        require_product_store(self.assets, actor)
        replaying = refs is not None
        projected_rows, chosen = [], []
        for position, item in enumerate(cells):
            hit = self._locate_result(
                actor.brain_id, item, refs[position] if replaying else None, replaying
            )
            if hit is None:
                chosen.append([position, None, None])
                projected_rows.append(None)
                continue
            chosen.append([position, hit['id'], hit['result_hash']])
            projection = self._cell_evidence(actor, frozen, item, hit)
            if projection is not None:
                projection = {'position': position, **projection}
            projected_rows.append(projection)
        if replaying and chosen != refs:
            raise AssetUnavailable('comparison_result_reference_changed')
        inputs = [frozen[key] for key in ('definition', 'matrix', 'contract', 'manifest')]
        summary = aggregate(*inputs, projected_rows)
        require_product_store(self.assets, actor)
        return chosen, summary

    def _result_row(self, brain_id, trial_id, result_id, result_hash):
        with closing(self.store._conn()) as db:
            found = db.execute(_RESULT_SQL, (result_id, brain_id, trial_id)).fetchone()
        if found is None or found['result_hash'] != result_hash:
            raise AssetUnavailable('comparison_result_reference_changed')
        return dict(found)

    def _artifact(self, brain_id, hit, decrypted):
        params = (brain_id, hit['trial_id'], hit['attempt'])
        with closing(self.store._conn()) as db:
            stored = db.execute(_ARTIFACT_SQL, params).fetchone()
        if stored is None or stored['content_hash'] != decrypted['artifact_hash']:
            raise AssetUnavailable('comparison_artifact_changed')
        content = self.blobs.read(brain_id, stored['content_hash'])
        expected_manifest = [
            {'path': stored['path'], 'sha256': stored['content_hash'], 'size': stored['byte_size']}
        ]
        size_ok = len(content) == stored['byte_size']
        if not size_ok or decrypted['evaluation']['output_manifest'] != expected_manifest:
            raise AssetUnavailable('comparison_artifact_changed')

    def create(self, principal, comparison_id, *, expected_generation, event_key):
        if self.plans is None:
            raise PermissionError('comparison_write_unavailable')
        import improvement_experiments as experiments

        experiments._identifier(comparison_id)
        experiments._generation(expected_generation)
        brain_id = IM._brain(principal)
        self.records._available()
        payload = {'comparison_id': comparison_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as db:
            require_product_store(self.assets, principal, connection=db)
            earlier = self.assets._replay(db, brain_id, event_key, 'comparison_report', payload)
            if earlier is not None:
                return earlier
            frozen = self._metadata(db, brain_id, comparison_id)
            self._guard(db, principal, frozen, expected_generation)
            cells = self._snapshot(db, brain_id, frozen)
        policy = self._policy(frozen['definition'])
        pinned_refs, summary = self._evidence(principal, frozen, cells)
        row_of = frozen['comparison']
        report = {
            'version': 1,
            'experiment_id': row_of['experiment_id'],
            'comparison_id': comparison_id,
            'definition_hash': row_of['definition_hash'],
            'comparison_hash': comparison_hash(row_of),
            'matrix_hash': row_of['matrix_hash'],
            'arm_hash': row_of['arm_hash'],
            'policy': policy,
            'result_refs': pinned_refs,
            'summary': summary,
        }
        encoded = IM._json(report).encode('utf-8')
        if len(encoded) > _MAX_BLOB_BYTES:
            raise ValueError('comparison_report_too_large')
        blob_hash = self.blobs.write(brain_id, encoded)
        report_hash = IM._hash(report)
        if blob_hash != report_hash:
            raise IM.ConflictError('comparison_report_hash_changed')
        with self.store._Tx(self.store) as db:
            require_product_store(self.assets, principal, connection=db)
            earlier = self.assets._replay(db, brain_id, event_key, 'comparison_report', payload)
            if earlier is not None:
                return earlier
            unchanged = self._snapshot(db, brain_id, frozen) == cells and (
                self._policy(frozen['definition']) == policy
            )
            if not unchanged:
                raise IM.ConflictError('comparison_results_changed')
            # Hashing the policy reads public source files, so the final full observation and the
            # SQL-only authority fences have to come after that last slow I/O.
            self._guard(db, principal, frozen, expected_generation)
            require_product_store(self.assets, principal, connection=db)
            report_id = 'icr_' + IM._hash([brain_id, comparison_id, report_hash])[:32]
            stored = (report_id, brain_id, row_of['experiment_id'], comparison_id, report_hash)
            db.execute(_REPORT_INSERT_SQL, (*stored, blob_hash, IM._hash(policy), time.time()))
            db.execute(_BUMP_GENERATION_SQL, (time.time(), row_of['experiment_id'], brain_id))
            outcome = {
                'report_id': report_id,
                'report_hash': report_hash,
                'comparison_id': comparison_id,
                'generation': expected_generation + 1,
                'complete': summary['complete'],
            }
            self.assets._event(db, principal, event_key, 'comparison_report', payload, outcome)
            return outcome

    @staticmethod
    def _report_matches(report, raw, stored, row_of):
        if len(raw) > _MAX_BLOB_BYTES or raw != IM._json(report).encode('utf-8'):
            return False
        if (
            IM._hash(report) != stored['report_hash']
            or stored['blob_hash'] != stored['report_hash']
        ):
            return False
        if type(report) is not dict or set(report) != _REPORT_KEYS:
            return False
        if type(report['version']) is not int or report['version'] != 1:
            return False
        copied = ('experiment_id', 'definition_hash', 'matrix_hash', 'arm_hash')
        return (
            all(report[key] == row_of[key] for key in copied)
            and report['comparison_id'] == row_of['id']
            and report['comparison_hash'] == comparison_hash(row_of)
            and IM._hash(report['policy']) == stored['policy_hash']
        )

    @staticmethod
    def _refs_shape_ok(refs, cell_count):
        if type(refs) is not list or len(refs) != cell_count:
            return False
        for index, ref in enumerate(refs):
            if type(ref) is not list or len(ref) != 3 or type(ref[0]) is not int:
                return False
            # A slot is either fully missing or names both a result id and its hash.
            if ref[0] != index or (ref[1] is None) != (ref[2] is None):
                return False
        return True

    def read(self, principal, report_id):
        import improvement_experiments as experiments

        experiments._identifier(report_id)
        brain_id = IM._brain(principal)
        self.records._available()
        with closing(self.store._conn()) as db:
            require_product_store(self.assets, principal, connection=db)
            stored = db.execute(_REPORT_SQL, (report_id, brain_id)).fetchone()
            if stored is None:
                raise PermissionError('comparison_report_unavailable')
            frozen = self._metadata(db, brain_id, stored['comparison_id'])
            raw = self.blobs.read(brain_id, stored['blob_hash'])
            report = json.loads(raw)
            row_of = frozen['comparison']
            if not self._report_matches(report, raw, stored, row_of):
                raise AssetUnavailable('comparison_report_changed')
            saved_refs = report['result_refs']
            if not self._refs_shape_ok(saved_refs, row_of['cell_count']):
                raise AssetUnavailable('comparison_report_references_changed')
            # A frozen report without any result reference has no Trial evidence to authenticate.
            # That exact missing or inconclusive history stays readable even on metadata-only
            # prototypes; it grants no current runtime.
            if any(ref[1] is not None for ref in saved_refs):
                cells = self._snapshot(db, brain_id, frozen)
            else:
                cells = [None] * row_of['cell_count']
        _, summary = self._evidence(principal, frozen, cells, refs=saved_refs)
        if summary != report['summary']:
            raise AssetUnavailable('comparison_report_evidence_changed')
        require_product_store(self.assets, principal)
        return report
