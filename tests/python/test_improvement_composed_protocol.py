"""Wire format for the third (compose) arm, plus the real paired arithmetic it changes.

Only request validation and statistics run here; no host authority is involved.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest

import improvement_experiment_protocol as P
from improvement_comparison_results import aggregate
from improvement_experiment_requests import validate
from improvement_trial_requests import TrialRequestError
from improvement_view_protocol import view_manifest
from improvement_view_trial_protocol import validate_request_v4
import test_improvement_comparison_results as arithmetic
from test_improvement_experiment_protocol import request_v2
from test_improvement_views import manifest

POLICY_HASH = 'c' * 64
SCHEDULE_SEED = 812
TWO_CASES = ['case-a', 'case-b']
# Bool, zero, one past the max, and a float that only looks like 3.
BAD_ORDINALS = (True, 0, 4, 3.0)
PRE_COMPOSE_CREATE = {
    'experiment_id': 'experiment',
    'contract_id': 'contract',
    'case_set_id': 'cases',
    'base_bundle_id': 'bundle',
    'expected_context_generation': 1,
    'repeat_policy': 'pilot',
    'timeout_seconds': 120,
    'event_key': 'explicit-compose-budget',
}


def _content_verdict(cell):
    """Baseline loses qualification cases 0-7; the candidate loses case 8; all else ties."""
    case_id = cell['case_id']
    if not case_id.startswith('qualification-'):
        return 'pass'
    number = int(case_id.rsplit('-', 1)[1])
    baseline_fails = number < 8 and cell['variant'] == 'baseline'
    candidate_fails = number == 8 and cell['variant'] == 'candidate'
    return 'fail' if baseline_fails or candidate_fails else 'pass'


def _evidence_for(matrix):
    evidence = []
    for position in range(2 * len(matrix['pairs'])):
        cell = P.matrix_cell(matrix, position)
        criteria = {'shape': 'pass', 'protected': 'pass', 'content': _content_verdict(cell)}
        evidence.append({'position': position, 'integrity': 'pass', 'criteria': criteria})
    return evidence


class ComposedProtocolTests(unittest.TestCase):
    def accept(self, function, *arguments):
        try:
            return function(*arguments)
        except (ValueError, TrialRequestError) as error:
            self.fail('Closed reserved compose-arm input is refused: ' + str(error))

    def test_actual_account_owner_req_obj_validator_accepts_only_explicit_create_policy_and_bounded_ordinals(
        self,
    ):
        # A create request from before compose existed is still valid unchanged.
        self.assertEqual(validate(PRE_COMPOSE_CREATE, 'create'), PRE_COMPOSE_CREATE)
        create = {**PRE_COMPOSE_CREATE, 'candidate_policy': 'two_proposals_and_one_compose'}
        self.assertEqual(self.accept(validate, create, 'create'), create)
        rejected_extras = (
            {'candidate_policy': True},
            {'candidate_policy': 'three_proposals'},
            {'multiple_tests': 3},
            {'native_ready': True},
        )
        for extra in rejected_extras:
            with self.subTest(extra=extra), self.assertRaises(TrialRequestError):
                validate({**create, **extra}, 'create')

        third_arm_actions = (
            ('freeze', {'kind': 'tuning'}),
            ('freeze', {'kind': 'final'}),
            ('select', {'choice': 'candidate'}),
        )
        for operation, fields in third_arm_actions:
            third_arm = {
                **fields,
                'ordinal': 3,
                'expected_generation': 2,
                'event_key': 'explicit-third-arm-wire',
            }
            self.assertEqual(self.accept(validate, third_arm, operation), third_arm)
            for bad in BAD_ORDINALS:
                with (
                    self.subTest(operation=operation, bad=bad),
                    self.assertRaises(TrialRequestError),
                ):
                    validate({**third_arm, 'ordinal': bad}, operation)

    def test_matrix_requires_reserved_budget_for_three_and_keeps_complete_independent_pairs(self):
        definition = arithmetic.dataset()[0]
        # Without a reserved budget of three tests, a third arm is refused.
        with self.assertRaises(ValueError):
            P.comparison_matrix(definition, POLICY_HASH, 3, 'tuning', TWO_CASES, SCHEDULE_SEED)
        definition['decision_policy']['multiple_tests'] = 3

        every_cell = {
            (case, repeat, variant)
            for case in TWO_CASES
            for repeat in (1, 2)
            for variant in ('baseline', 'candidate')
        }
        matrices = []
        for ordinal in (1, 2, 3):
            matrix = self.accept(
                P.comparison_matrix,
                definition,
                POLICY_HASH,
                ordinal,
                'tuning',
                TWO_CASES,
                SCHEDULE_SEED,
            )
            cells = [P.matrix_cell(matrix, position) for position in range(8)]
            self.assertEqual(
                {(cell['case_id'], cell['repeat'], cell['variant']) for cell in cells}, every_cell
            )
            matrices.append(matrix)
        # Each arm gets its own seed and its own pair ids.
        self.assertEqual(len({matrix['schedule_seed'] for matrix in matrices}), 3)
        all_pair_ids = {pair['pair_id'] for matrix in matrices for pair in matrix['pairs']}
        self.assertEqual(len(all_pair_ids), 12)
        for bad in BAD_ORDINALS:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                P.comparison_matrix(definition, POLICY_HASH, bad, 'tuning', ['case-a'], 812)

    def test_new_attempt_run_and_manifest_shape_retains_typed_three_without_readiness_fields(self):
        request = request_v2()
        request['lineage']['arm_ordinal'] = 3
        normalized = self.accept(P.validate_request_v2, request)
        self.assertEqual(normalized['lineage']['arm_ordinal'], 3)

        view = {'view_id': 'view-composed', 'view_hash': 'a' * 64, 'binding_hash': 'b' * 64}
        request_v4 = {**request, 'version': 4, 'view': view}
        self.assertEqual(self.accept(validate_request_v4, request_v4)['lineage']['arm_ordinal'], 3)

        third_arm_manifest = {**manifest('candidate'), 'arm_ordinal': 3}
        checked = self.accept(view_manifest, third_arm_manifest)
        self.assertEqual(checked['assets'][0]['content_hash'], 'c' * 64)
        for bad in BAD_ORDINALS:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                P.validate_lineage({**request['lineage'], 'arm_ordinal': bad})
            with self.subTest(manifest_bad=bad), self.assertRaises(ValueError):
                view_manifest({**third_arm_manifest, 'arm_ordinal': bad})
        with self.assertRaises(ValueError):
            view_manifest({**third_arm_manifest, 'native_ready': True})

    def test_reserved_three_applies_actual_corrected_threshold_to_every_arm(self):
        # 8 wins and 1 loss over 20 qualification cases.
        dataset = arithmetic.dataset(qualification=20, wins=8)
        arithmetic.ComparisonArithmeticTests.change(
            dataset, 'qualification-8', 'candidate', criterion='content', verdict='fail'
        )
        two_arms = aggregate(*dataset)
        self.assertEqual(two_arms['statistics']['tail_numerator'], '10')
        self.assertEqual(two_arms['statistics']['tail_denominator'], '512')
        self.assertEqual(two_arms['statistics']['threshold_denominator'], 40)
        self.assertIs(two_arms['statistics']['significant'], True)
        self.assertIs(two_arms['pilot']['numeric_gate'], True)
        self.assertEqual(two_arms['mechanical_verdict'], 'eligible')

        # The same record with three arms reserved faces a stricter threshold on every arm.
        definition, _, contract, cases, _ = dataset
        final_case_ids = [
            case['id']
            for case in cases['cases']
            if case['split'] in ('qualification', 'regression')
        ]
        definition = copy.deepcopy(definition)
        definition['decision_policy']['multiple_tests'] = 3
        for ordinal in (1, 2, 3):
            matrix = self.accept(
                P.comparison_matrix,
                definition,
                POLICY_HASH,
                ordinal,
                'final',
                final_case_ids,
                cases['seed'],
            )
            outcome = aggregate(definition, matrix, contract, cases, _evidence_for(matrix))
            self.assertEqual(
                outcome['outcomes']['qualification'], {'win': 8, 'loss': 1, 'tie': 11, 'unknown': 0}
            )
            self.assertEqual(outcome['statistics']['tail_numerator'], '10')
            self.assertEqual(outcome['statistics']['tail_denominator'], '512')
            self.assertEqual(outcome['statistics']['threshold_denominator'], 60)
            self.assertIs(outcome['statistics']['significant'], False)
            self.assertIs(outcome['pilot']['numeric_gate'], False)
            self.assertEqual(outcome['mechanical_verdict'], 'inconclusive')
            self.assertEqual(outcome['business_eligibility'], 'unverified')


if __name__ == '__main__':
    unittest.main()
