"""The wire format of the third (compose) arm and the paired arithmetic it alters.

Only request checks and statistics run; no host authority takes part.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest

from improvement_experiment_protocol import (
    comparison_matrix,
    matrix_cell,
    validate_lineage,
    validate_request_v2,
)
from improvement_comparison_results import aggregate
from improvement_experiment_requests import validate
from improvement_trial_requests import TrialRequestError
from improvement_view_protocol import view_manifest
from improvement_view_trial_protocol import validate_request_v4
import test_improvement_comparison_results as arithmetic
from test_improvement_experiment_protocol import request_v2
from test_improvement_views import manifest

POLICY = 'c' * 64
SEED = 812
CASES = ['case-a', 'case-b']
# A bool, zero, one above the top ordinal, and a float that merely looks like 3.
NOT_ORDINALS = [True, 0, 4, 3.0]
LEGACY_CREATE = dict(
    experiment_id='experiment',
    contract_id='contract',
    case_set_id='cases',
    base_bundle_id='bundle',
    expected_context_generation=1,
    repeat_policy='pilot',
    timeout_seconds=120,
    event_key='explicit-compose-budget',
)
REJECTED_CREATE_EXTRAS = [
    {'candidate_policy': True},
    {'candidate_policy': 'three_proposals'},
    {'multiple_tests': 3},
    {'native_ready': True},
]
THIRD_ARM_STEPS = [
    ('freeze', {'kind': 'tuning'}),
    ('freeze', {'kind': 'final'}),
    ('select', {'choice': 'candidate'}),
]


def content_verdict(cell):
    """Qualification cases 0-7 fail for the baseline, case 8 fails for the candidate."""
    name = cell['case_id']
    if not name.startswith('qualification-'):
        return 'pass'
    index = int(name.rsplit('-', 1)[1])
    side = cell['variant']
    if (side == 'baseline' and index < 8) or (side == 'candidate' and index == 8):
        return 'fail'
    return 'pass'


def evidence(matrix):
    total = 2 * len(matrix['pairs'])
    return [
        {
            'position': spot,
            'integrity': 'pass',
            'criteria': {
                'shape': 'pass',
                'protected': 'pass',
                'content': content_verdict(matrix_cell(matrix, spot)),
            },
        }
        for spot in range(total)
    ]


class ComposedProtocolTests(unittest.TestCase):
    def accept(self, call, *args):
        """Result of `call(*args)`; a refusal fails the test with the refusal text."""
        refusal = None
        try:
            outcome = call(*args)
        except (ValueError, TrialRequestError) as problem:
            refusal = problem
        if refusal is not None:
            self.fail(f'Closed reserved compose-arm input is refused: {refusal}')
        return outcome

    def matrix(self, definition, ordinal, split, case_ids, seed):
        return self.accept(comparison_matrix, definition, POLICY, ordinal, split, case_ids, seed)

    def expect_tail(self, result, threshold, passes):
        stats = result['statistics']
        self.assertEqual(stats['tail_numerator'], '10')
        self.assertEqual(stats['tail_denominator'], '512')
        self.assertEqual(stats['threshold_denominator'], threshold)
        self.assertIs(stats['significant'], passes)
        self.assertIs(result['pilot']['numeric_gate'], passes)

    def test_create_and_arm_requests_take_only_the_explicit_policy_and_bounded_ordinals(self):
        # A create request written before compose existed still validates as is.
        self.assertEqual(validate(LEGACY_CREATE, 'create'), LEGACY_CREATE)
        create = dict(LEGACY_CREATE, candidate_policy='two_proposals_and_one_compose')
        self.assertEqual(self.accept(validate, create, 'create'), create)
        for added in REJECTED_CREATE_EXTRAS:
            with self.subTest(extra=added), self.assertRaises(TrialRequestError):
                validate(dict(create, **added), 'create')

        for step, fields in THIRD_ARM_STEPS:
            body = dict(
                fields, ordinal=3, expected_generation=2, event_key='explicit-third-arm-wire'
            )
            self.assertEqual(self.accept(validate, body, step), body)
            for wrong in NOT_ORDINALS:
                with self.subTest(operation=step, bad=wrong), self.assertRaises(TrialRequestError):
                    validate(dict(body, ordinal=wrong), step)

    def test_third_arm_needs_a_budget_of_three_and_gets_its_own_full_pairs(self):
        spec = arithmetic.dataset()[0]
        # With no budget reserved for three tests, a third arm is refused.
        self.assertRaises(ValueError, comparison_matrix, spec, POLICY, 3, 'tuning', CASES, SEED)
        spec['decision_policy']['multiple_tests'] = 3

        wanted = set()
        for case in CASES:
            for repeat in (1, 2):
                wanted |= {(case, repeat, 'baseline'), (case, repeat, 'candidate')}
        built = []
        for arm in (1, 2, 3):
            grid = self.matrix(spec, arm, 'tuning', CASES, SEED)
            seen = set()
            for spot in range(8):
                cell = matrix_cell(grid, spot)
                seen.add((cell['case_id'], cell['repeat'], cell['variant']))
            self.assertEqual(seen, wanted)
            built.append(grid)
        # Every arm has a seed and pair ids of its own.
        self.assertEqual(len({grid['schedule_seed'] for grid in built}), 3)
        pair_ids = {pair['pair_id'] for grid in built for pair in grid['pairs']}
        self.assertEqual(len(pair_ids), 12)
        for wrong in NOT_ORDINALS:
            with self.subTest(bad=wrong), self.assertRaises(ValueError):
                comparison_matrix(spec, POLICY, wrong, 'tuning', ['case-a'], 812)

    def test_run_request_and_manifest_keep_a_typed_three_and_no_readiness_field(self):
        run = request_v2()
        run['lineage']['arm_ordinal'] = 3
        self.assertEqual(self.accept(validate_request_v2, run)['lineage']['arm_ordinal'], 3)

        view = dict(view_id='view-composed', view_hash='a' * 64, binding_hash='b' * 64)
        v4 = dict(run, version=4, view=view)
        self.assertEqual(self.accept(validate_request_v4, v4)['lineage']['arm_ordinal'], 3)

        third = dict(manifest('candidate'), arm_ordinal=3)
        self.assertEqual(self.accept(view_manifest, third)['assets'][0]['content_hash'], 'c' * 64)
        for wrong in NOT_ORDINALS:
            with self.subTest(bad=wrong), self.assertRaises(ValueError):
                validate_lineage(dict(run['lineage'], arm_ordinal=wrong))
            with self.subTest(manifest_bad=wrong), self.assertRaises(ValueError):
                view_manifest(dict(third, arm_ordinal=wrong))
        self.assertRaises(ValueError, view_manifest, dict(third, native_ready=True))

    def test_a_budget_of_three_puts_the_stricter_threshold_on_every_arm(self):
        # 20 qualification cases: 8 wins and a single loss.
        records = arithmetic.dataset(qualification=20, wins=8)
        arithmetic.ComparisonArithmeticTests.change(
            records, 'qualification-8', 'candidate', criterion='content', verdict='fail'
        )
        paired = aggregate(*records)
        self.expect_tail(paired, 40, True)
        self.assertEqual(paired['mechanical_verdict'], 'eligible')

        # Reserving three arms on the same record raises the bar for every one of them.
        definition, _, contract, cases, _ = records
        splits = ('qualification', 'regression')
        final_ids = [case['id'] for case in cases['cases'] if case['split'] in splits]
        strict = copy.deepcopy(definition)
        strict['decision_policy']['multiple_tests'] = 3
        for arm in (1, 2, 3):
            grid = self.matrix(strict, arm, 'final', final_ids, cases['seed'])
            result = aggregate(strict, grid, contract, cases, evidence(grid))
            tally = {'win': 8, 'loss': 1, 'tie': 11, 'unknown': 0}
            self.assertEqual(result['outcomes']['qualification'], tally)
            self.expect_tail(result, 60, False)
            self.assertEqual(result['mechanical_verdict'], 'inconclusive')
            self.assertEqual(result['business_eligibility'], 'unverified')


if __name__ == '__main__':
    unittest.main()
