"""Paired-case arithmetic over a synthetic comparison: it can show technical evidence, but it never
says the case set itself is good enough for a business decision.

Other suites reuse `dataset`, `ComparisonArithmeticTests.change` and
`ResultProjectionTests.fixture`, so their signatures and return shapes stay fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import unittest

import improvement_store as IM
import improvement_experiment_protocol as P
import improvement_comparison_results as C

aggregate = None
if importlib.util.find_spec('improvement_comparison_results'):
    from improvement_comparison_results import aggregate

# Positions inside the tuple `dataset` returns.
DEFINITION, MATRIX, CONTRACT, MANIFEST, EVIDENCE = range(5)
NAMED_IDS = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_bundle_id',
    'contract_id',
    'case_set_id',
)
FILLER_HASHES = (
    'base_hash',
    'base_bundle_hash',
    'baseline_context_hash',
    'binding_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
)
# Host-side checks a native run reports; all of them must pass for a clean integrity verdict.
NATIVE_CHECKS = (
    'materialization',
    'contract_projection',
    'workspace_binding',
    'worker_protocol',
    'installation',
    'tool_inventory',
    'prompt_installation',
    'asset_installation',
    'asset_observed_use',
    'actual_reasoning',
    'context_coverage',
    'fixture_inventory',
    'source_coverage',
    'actual_model',
    'session_binding',
    'side_effects',
    'completion',
    'event_coverage',
)


def compared_splits(kind):
    return ('tuning',) if kind == 'tuning' else ('qualification', 'regression')


def comparison_contract():
    return {
        'primary_metric': {
            'criterion_id': 'content',
            'direction': 'higher',
            'aggregation': 'all_pass',
        },
        'criteria': [
            {'id': 'shape', 'category': 'mandatory', 'critical': True},
            {'id': 'protected', 'category': 'business', 'critical': True},
            {'id': 'content', 'category': 'business', 'critical': False},
        ],
    }


def synthetic_case(split, index):
    name = f'{split}-{index}'
    return {
        'id': name,
        'family_key': 'family-' + name,
        'split': split,
        'fingerprints': ['family:' + IM._hash(name), 'source:' + IM._hash([name])],
    }


def outcome_for(cell, wins):
    """The baseline fails the primary criterion on the first `wins` non-regression cases."""
    split, number = cell['case_id'].rsplit('-', 1)
    baseline_loses = cell['variant'] == 'baseline' and split != 'regression' and int(number) < wins
    return 'fail' if baseline_loses else 'pass'


def dataset(*, kind='final', qualification=20, regression=12, tuning=12, pilot=True, wins=6):
    """Return (definition, matrix, contract, manifest, evidence) for one complete comparison."""
    contract = comparison_contract()
    sizes = (('qualification', qualification), ('regression', regression), ('tuning', tuning))
    cases = [synthetic_case(split, index) for split, size in sizes for index in range(size)]
    manifest = {'version': 1, 'seed': 812, 'cases': cases}
    definition = {name: name.replace('_', '-') for name in NAMED_IDS}
    definition.update(dict.fromkeys(FILLER_HASHES, 'a' * 64))
    definition.update(
        version=1,
        base_generation=1,
        context_generation=1,
        policy_version=1,
        contract_hash=IM._hash(contract),
        case_set_hash=IM._hash(manifest),
        repeat_policy={'kind': 'pilot' if pilot else 'feasibility', 'repeats': 2 if pilot else 1},
        timeout_seconds=120,
        endpoint={'kind': 'binary_all_pass', 'criterion_id': 'content', 'direction': 'higher'},
        decision_policy={'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': 2},
        evaluator={'id': 'technical-evaluator', 'version': '1', 'hash': 'b' * 64},
        evidence_class='technical',
    )
    chosen = [case['id'] for case in cases if case['split'] in compared_splits(kind)]
    matrix = P.comparison_matrix(definition, 'c' * 64, 1, kind, chosen, manifest['seed'])
    evidence = []
    for position in range(2 * len(matrix['pairs'])):
        verdict = outcome_for(P.matrix_cell(matrix, position), wins)
        evidence.append(
            {
                'position': position,
                'integrity': 'pass',
                'criteria': {'shape': 'pass', 'protected': 'pass', 'content': verdict},
            }
        )
    return definition, matrix, contract, manifest, evidence


def cell_identity(matrix, position):
    cell = P.matrix_cell(matrix, position)
    return cell['case_id'], cell['variant'], cell['repeat']


def counts(win, loss, tie, unknown):
    return {'win': win, 'loss': loss, 'tie': tie, 'unknown': unknown}


class ComparisonArithmeticTests(unittest.TestCase):
    def evaluate(self, data):
        self.assertTrue(callable(aggregate), 'improvement_comparison_results has no aggregate')
        return aggregate(*data)

    @staticmethod
    def change(
        data, case_id, variant, *, repeat=None, criterion=None, verdict=None, integrity=None
    ):
        """Edit the evidence rows of one case and variant, all repeats unless `repeat` is set."""
        matrix, rows = data[MATRIX], data[EVIDENCE]
        for position, row in enumerate(rows):
            cell = P.matrix_cell(matrix, position)
            if cell['case_id'] != case_id or cell['variant'] != variant:
                continue
            if repeat is not None and cell['repeat'] != repeat:
                continue
            if criterion is not None:
                row['criteria'][criterion] = verdict
            if integrity is not None:
                row['integrity'] = integrity

    @staticmethod
    def repin(data):
        """Re-hash an edited manifest and rebuild the matrix, carrying each row to its new slot."""
        definition, matrix, contract, manifest, evidence = data
        rows_by_cell = {
            cell_identity(matrix, position): row for position, row in enumerate(evidence)
        }
        definition['case_set_hash'] = IM._hash(manifest)
        chosen = [
            case['id']
            for case in manifest['cases']
            if case['split'] in compared_splits(matrix['kind'])
        ]
        rebuilt = P.comparison_matrix(
            definition,
            matrix['arm_hash'],
            matrix['ordinal'],
            matrix['kind'],
            chosen,
            manifest['seed'],
        )
        moved = [
            {**rows_by_cell[cell_identity(rebuilt, position)], 'position': position}
            for position in range(2 * len(rebuilt['pairs']))
        ]
        return definition, rebuilt, contract, manifest, moved

    def test_a_clean_pilot_passes_the_numbers_but_stays_business_unverified(self):
        result = self.evaluate(dataset())
        self.assertTrue(result['complete'])
        self.assertTrue(result['pilot']['numeric_gate'])
        self.assertEqual(result['outcomes']['qualification'], counts(6, 0, 14, 0))
        self.assertEqual(result['statistics']['discordant'], 6)
        self.assertEqual(result['business_eligibility'], 'unverified')
        self.assertEqual(result['independence'], 'unverified')
        self.assertEqual(result['evidence_class'], 'technical')

    def test_corrected_threshold_needs_six_wins_and_five_fall_short(self):
        five = self.evaluate(dataset(wins=5))
        six = self.evaluate(dataset(wins=6))
        self.assertFalse(five['statistics']['significant'])
        self.assertFalse(five['pilot']['numeric_gate'])
        self.assertEqual(five['statistics']['tail_numerator'], '1')
        self.assertEqual(five['statistics']['tail_denominator'], '32')
        self.assertEqual(six['statistics']['tail_denominator'], '64')
        self.assertTrue(six['statistics']['significant'])

    def test_a_missing_cell_still_counts_and_marks_the_run_incomplete(self):
        data = dataset()
        data[EVIDENCE][0] = None
        result = self.evaluate(data)
        self.assertFalse(result['complete'])
        self.assertEqual(result['integrity']['missing'], 1)
        self.assertFalse(result['pilot']['numeric_gate'])
        self.assertEqual(sum(result['outcomes']['qualification'].values()), 20)

    def test_a_broken_baseline_run_is_unknown_not_a_candidate_win(self):
        data = dataset()
        self.change(data, 'qualification-0', 'baseline', integrity='fail')
        result = self.evaluate(data)
        self.assertEqual(result['outcomes']['qualification'], counts(5, 0, 14, 1))
        self.assertFalse(result['complete'])

    def test_repeats_that_disagree_make_one_unstable_case(self):
        data = dataset()
        self.change(
            data, 'qualification-0', 'candidate', repeat=2, criterion='content', verdict='fail'
        )
        result = self.evaluate(data)
        self.assertFalse(result['complete'])
        self.assertEqual(result['stability']['unstable_cases'], 1)
        self.assertEqual(result['outcomes']['qualification']['unknown'], 1)
        self.assertFalse(result['pilot']['numeric_gate'])

    def test_losing_a_critical_criterion_rejects_whatever_the_primary_gain(self):
        data = dataset(wins=15)
        self.change(data, 'qualification-19', 'candidate', criterion='protected', verdict='fail')
        result = self.evaluate(data)
        self.assertEqual(result['required_loss_count'], 1)
        self.assertEqual(result['mechanical_verdict'], 'rejected')
        self.assertFalse(result['pilot']['numeric_gate'])

    def test_an_unstable_critical_criterion_the_baseline_keeps_rejects(self):
        data = dataset()
        self.change(
            data, 'qualification-19', 'candidate', repeat=2, criterion='protected', verdict='fail'
        )
        result = self.evaluate(data)
        self.assertEqual(result['mechanical_verdict'], 'rejected')
        self.assertFalse(result['complete'])

    def test_qualification_wins_do_not_buy_back_a_regression_loss(self):
        data = dataset(wins=15)
        self.change(data, 'regression-0', 'candidate', criterion='shape', verdict='fail')
        result = self.evaluate(data)
        self.assertEqual(result['mechanical_verdict'], 'rejected')
        self.assertFalse(result['pilot']['numeric_gate'])

    def test_an_unknown_required_check_is_inconclusive_not_a_loss(self):
        data = dataset()
        self.change(data, 'regression-0', 'candidate', criterion='shape', verdict='unknown')
        result = self.evaluate(data)
        self.assertEqual(result['required_loss_count'], 0)
        self.assertFalse(result['complete'])
        self.assertEqual(result['mechanical_verdict'], 'inconclusive')

    def test_a_small_feasibility_run_is_not_a_pilot(self):
        small = dataset(qualification=6, regression=6, tuning=6, pilot=False, wins=6)
        result = self.evaluate(small)
        self.assertTrue(result['complete'])
        self.assertFalse(result['pilot']['numeric_gate'])

    def test_tuning_supports_selection_without_any_qualification_claim(self):
        result = self.evaluate(dataset(kind='tuning', pilot=False, wins=6))
        self.assertTrue(result['selection_supported'])
        self.assertFalse(result['pilot']['numeric_gate'])
        self.assertEqual(result['outcomes']['qualification'], counts(0, 0, 0, 0))

    def test_ties_or_a_better_baseline_never_select_the_candidate(self):
        data = dataset(kind='tuning', pilot=False, wins=0)
        self.assertFalse(self.evaluate(data)['selection_supported'])
        self.change(data, 'tuning-0', 'candidate', criterion='content', verdict='fail')
        self.assertFalse(self.evaluate(data)['selection_supported'])

    def test_tampered_rows_cases_endpoint_or_matrix_are_refused(self):
        tamperings = (
            lambda d: d[EVIDENCE][0].update(position=1),
            lambda d: d[EVIDENCE][0]['criteria'].pop('protected'),
            lambda d: d[EVIDENCE][0].update(integrity=True),
            lambda d: d[DEFINITION]['endpoint'].update(criterion_id='shape'),
            lambda d: d[MANIFEST]['cases'][0].update(family_key='substituted'),
            lambda d: d[MATRIX]['pairs'].pop(),
        )
        for tamper in tamperings:
            data = copy.deepcopy(dataset())
            tamper(data)
            with self.subTest(mutation=tamper), self.assertRaises(ValueError):
                self.evaluate(data)

    def test_a_qualification_case_sharing_a_source_fails_separation(self):
        for split in ('tuning', 'regression'):
            data = dataset()
            cases = data[MANIFEST]['cases']
            target = next(case for case in cases if case['id'] == 'qualification-0')
            donor = next(case for case in cases if case['split'] == split)
            target['fingerprints'][1] = donor['fingerprints'][1]
            result = self.evaluate(self.repin(data))
            with self.subTest(split=split):
                self.assertFalse(result['pilot']['declared_separation'])
                self.assertFalse(result['pilot']['numeric_gate'])

    def test_a_known_critical_fail_survives_an_unknown_sibling_repeat(self):
        data = dataset()
        for repeat, verdict in ((1, 'fail'), (2, 'unknown')):
            self.change(
                data,
                'qualification-19',
                'candidate',
                repeat=repeat,
                criterion='protected',
                verdict=verdict,
            )
        result = self.evaluate(data)
        self.assertFalse(result['complete'])
        self.assertEqual(result['required_loss_count'], 1)
        self.assertEqual(result['mechanical_verdict'], 'rejected')

    def test_a_regression_primary_loss_rejects_even_off_the_critical_list(self):
        data = dataset()
        self.change(data, 'regression-0', 'candidate', criterion='content', verdict='fail')
        result = self.evaluate(data)
        self.assertEqual(result['outcomes']['regression']['loss'], 1)
        self.assertFalse(result['pilot']['numeric_gate'])
        self.assertEqual(result['mechanical_verdict'], 'rejected')


class ResultProjectionTests(unittest.TestCase):
    def fixture(self):
        """Return (definition, contract, request, report) for one passing native trial."""
        from test_improvement_experiment_protocol import request_v2

        definition, _matrix, contract, _manifest, _evidence = dataset()
        contract['output'] = {'path': 'answer.json'}
        for criterion in contract['criteria']:
            criterion['kind'] = 'json_keys' if criterion['id'] == 'shape' else 'owner_confirm'
        contract_hash = IM._hash(contract)
        definition['contract_hash'] = contract_hash
        request = request_v2()
        request['pins']['contract_hash'] = contract_hash
        artifact_hash = 'e' * 64
        evaluation = {
            'version': 1,
            'case_id': request['case_id'],
            'contract_hash': contract_hash,
            'evaluator': definition['evaluator'],
            'output_hash': artifact_hash,
            'output_manifest': [{'path': 'answer.json', 'sha256': artifact_hash, 'size': 2}],
            'criteria': [{**criterion, 'verdict': 'pass'} for criterion in contract['criteria']],
            'primary_metric': {**contract['primary_metric'], 'verdict': 'pass'},
            'mandatory_verdict': 'pass',
            'business_verdict': 'pass',
            'verdict': 'pass',
        }
        report = {
            'version': 2,
            'trial_id': 'trial-1',
            'attempt': 1,
            'execution_status': 'completed',
            'request_hash': IM._hash(request),
            'experiment_lineage': request['lineage'],
            'contract_hash': contract_hash,
            'artifact_hash': artifact_hash,
            'mandatory': [{'id': check, 'verdict': 'pass'} for check in NATIVE_CHECKS],
            'verdict': 'pass',
            'evaluation': evaluation,
        }
        return definition, contract, request, report

    def project(self, fixture):
        project_result = getattr(C, 'project_result', None)
        self.assertTrue(
            callable(project_result), 'improvement_comparison_results has no project_result'
        )
        definition, contract, request, report = fixture
        return project_result(definition, contract, request, 'trial-1', 1, report)

    def test_a_wrong_answer_is_not_an_execution_integrity_failure(self):
        fixture = self.fixture()
        evaluation = fixture[3]['evaluation']
        content = next(row for row in evaluation['criteria'] if row['id'] == 'content')
        content['verdict'] = 'fail'
        evaluation['primary_metric']['verdict'] = 'fail'
        evaluation.update(business_verdict='fail', verdict='fail')
        fixture[3]['verdict'] = 'fail'
        projected = self.project(fixture)
        self.assertEqual(projected['integrity'], 'pass')
        self.assertEqual(projected['criteria']['content'], 'fail')

    def test_absent_native_checks_leave_integrity_unknown(self):
        fixture = self.fixture()
        fixture[3]['mandatory'] = []
        self.assertEqual(self.project(fixture)['integrity'], 'unknown')

    def test_any_swapped_identity_evaluator_output_or_criterion_is_refused(self):
        swaps = [
            lambda f: f[3].update(attempt=2),
            lambda f: f[3].update(trial_id='other'),
            lambda f: f[3].update(request_hash='0' * 64),
            lambda f: f[3]['evaluation'].update(case_id='other'),
            lambda f: f[3]['evaluation'].update(evaluator={'id': 'other'}),
            lambda f: f[3]['evaluation'].update(output_hash='0' * 64),
            lambda f: f[3]['evaluation']['criteria'].pop(),
            lambda f: f[3]['evaluation']['criteria'][0].update(critical=False),
            lambda f: f[3]['evaluation']['primary_metric'].update(criterion_id='shape'),
        ]
        for swap in swaps:
            fixture = self.fixture()
            swap(fixture)
            with self.subTest(mutate=swap), self.assertRaises(ValueError):
                self.project(fixture)


if __name__ == '__main__':
    unittest.main()
