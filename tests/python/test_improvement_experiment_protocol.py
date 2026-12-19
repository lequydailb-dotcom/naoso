"""Closed v2 data is validated with no host, engine, filesystem or case store involved."""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from copy import deepcopy

import improvement_experiment_protocol as P
import improvement_store as IM

HASHED_PINS = (
    'base_bundle_hash',
    'candidate_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
)


def synthetic_engine():
    return dict(
        version=1,
        provider='anthropic-cli',
        engine_id='claude-sdk',
        model='synthetic-model',
        reasoning='medium',
        cli_path='synthetic-unexecuted.exe',
        cli_hash='a' * 64,
        cli_version='synthetic',
        sdk_version='synthetic',
        profile_version='synthetic',
        profile_hash='b' * 64,
    )


def request_v2():
    """A complete, valid v2 trial request; other suites import this builder."""
    engine = synthetic_engine()
    pins = dict.fromkeys(HASHED_PINS, 'a' * 64)
    pins['experiment_id'] = 'experiment-1'
    pins['policy_version'] = 1
    pins['engine_config_hash'] = IM._hash(engine)
    lineage = dict(
        version=1,
        context_id='context-1',
        definition_hash='d' * 64,
        comparison_id='comparison-1',
        comparison_hash='e' * 64,
        matrix_hash='f' * 64,
        arm_ordinal=1,
        arm_hash=pins['candidate_bundle_hash'],
        candidate_id='candidate-1',
        pair_id='1' * 64,
        cell_position=0,
    )
    return dict(
        version=2,
        pins=pins,
        case_set_id='case-set',
        case_id='case-1',
        variant='baseline',
        repeat=1,
        engine_config=engine,
        baseline_context_hash='c' * 64,
        target_generations={'target-1': 1},
        deadline_at=10000.0,
        lineage=lineage,
    )


def pair(pair_id, case_id, repeat, first_variant):
    return {
        'pair_id': pair_id,
        'case_id': case_id,
        'repeat': repeat,
        'first_variant': first_variant,
    }


class ProtocolTests(unittest.TestCase):
    def protocol_function(self, name, missing_message):
        found = getattr(P, name, None)
        self.assertTrue(callable(found), missing_message)
        return found

    def validate(self, value):
        check = self.protocol_function('validate_request_v2', 'Closed v2 trial protocol is absent')
        return check(value)

    def test_a_valid_request_keeps_v2_lineage_and_detaches_from_the_caller(self):
        original = request_v2()
        checked = self.validate(original)
        self.assertEqual(checked, original)
        checked['lineage']['candidate_id'] = 'mutated'
        self.assertEqual(original['lineage']['candidate_id'], 'candidate-1')

    def test_v2_refuses_swapped_arms_or_config_extra_fields_and_bool_numbers(self):
        def section(name, **values):
            return lambda request: request[name].update(values)

        def top(**values):
            return lambda request: request.update(values)

        tamperings = (
            section('lineage', arm_hash='0' * 64),
            section('engine_config', model='another-model'),
            top(accepted_business=True),
            section('lineage', version=True),
            section('lineage', cell_position=True),
            top(repeat=True),
            top(version=1),
            top(deadline_at=float('inf')),
            section('target_generations', other=2),
            top(qualification_id=''),
            section('pins', policy_version=True),
        )
        for tamper in tamperings:
            broken = request_v2()
            tamper(broken)
            with self.subTest(value=str(broken)[:70]), self.assertRaises(ValueError):
                self.validate(broken)

    def test_cell_positions_give_paired_variants_and_the_whole_pair_identity(self):
        cell_at = self.protocol_function(
            'matrix_cell', 'Canonical pair-to-cell projection is absent'
        )
        matrix = {
            'pairs': [
                pair('a' * 64, 'case-1', 1, 'candidate'),
                pair('b' * 64, 'case-2', 2, 'baseline'),
            ]
        }
        cells = [cell_at(matrix, position) for position in range(4)]
        variants = [cell['variant'] for cell in cells]
        self.assertEqual(variants, ['candidate', 'baseline', 'baseline', 'candidate'])
        pair_ids = [cell['pair_id'] for cell in cells]
        self.assertEqual(pair_ids, ['a' * 64, 'a' * 64, 'b' * 64, 'b' * 64])
        for out_of_range in (-1, 4, True):
            with self.assertRaises(ValueError):
                cell_at(matrix, out_of_range)

    def test_the_v2_logical_key_separates_challengers_and_comparisons(self):
        key_of = self.protocol_function(
            'logical_key_v2', 'Namespaced v2 logical identity is absent'
        )
        first = request_v2()
        challenger = deepcopy(first)
        challenger['lineage'].update(
            comparison_id='comparison-2',
            arm_ordinal=2,
            candidate_id='candidate-2',
            arm_hash='2' * 64,
        )
        challenger['pins']['candidate_bundle_hash'] = '2' * 64
        self.assertNotEqual(key_of(first), key_of(challenger))
        legacy_parts = [
            first['pins']['experiment_id'],
            first['variant'],
            first['case_set_id'],
            first['case_id'],
            first['repeat'],
        ]
        self.assertNotEqual(key_of(first), IM._hash(legacy_parts))


if __name__ == '__main__':
    unittest.main()
