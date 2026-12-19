"""The v4 trial request shape and its logical identity, checked on plain data only.

The sample request below is a shape, nothing more: it grants nothing, is never stored
as a Trial row and says nothing about readiness. `request` is reused by the view checks
test.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import unittest

import improvement_store as IM
from improvement_experiment_protocol import validate_request_v2, logical_key_v2

FLAGS_NEVER_ACCEPTED = (
    'allow_unknown',
    'owner_approved',
    'candidate_ready',
    'native_ready',
    'trial_id',
)

VIEW_FIELDS = ('view_id', 'view_hash', 'binding_hash')


def shape_only_engine():
    return {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'shape-only-model',
        'reasoning': 'medium',
        'cli_path': 'C:/synthetic/never.exe',
        'cli_hash': 'a' * 64,
        'cli_version': 'shape-only',
        'sdk_version': 'shape-only',
        'profile_version': 'shape-only',
        'profile_hash': 'b' * 64,
    }


def request(variant='baseline'):
    """A complete, valid v4 request for one side of the comparison."""
    is_baseline = variant == 'baseline'
    engine = shape_only_engine()
    pins = {
        'experiment_id': 'view_experiment',
        'base_bundle_hash': 'c' * 64,
        'candidate_bundle_hash': 'd' * 64,
        'contract_hash': 'e' * 64,
        'case_set_hash': 'f' * 64,
        'engine_config_hash': IM._hash(engine),
        'grant_hash': '0' * 64,
        'scope_hash': '1' * 64,
        'policy_version': 0,
    }
    lineage = {
        'version': 1,
        'context_id': 'view_context',
        'definition_hash': '3' * 64,
        'comparison_id': 'view_comparison',
        'comparison_hash': '4' * 64,
        'matrix_hash': '5' * 64,
        'arm_ordinal': 1,
        'arm_hash': 'd' * 64,
        'candidate_id': 'view_candidate',
        'pair_id': '6' * 64,
        'cell_position': 0 if is_baseline else 1,
    }
    view = {
        'view_id': 'view_' + variant,
        'view_hash': ('7' if is_baseline else '8') * 64,
        'binding_hash': '9' * 64,
    }
    return {
        'version': 4,
        'pins': pins,
        'case_set_id': 'view_cases',
        'case_id': 'case_tuning',
        'variant': variant,
        'repeat': 1,
        'engine_config': engine,
        'baseline_context_hash': '2' * 64,
        'target_generations': {'view_target': 1},
        'deadline_at': 2_000_000_000.0,
        'lineage': lineage,
        'view': view,
    }


def as_v2(value):
    """The same request with its view dropped and the version set back to 2."""
    without_view = {key: child for key, child in value.items() if key != 'view'}
    return without_view | {'version': 2}


def with_view(**changes):
    value = request()
    value['view'].update(changes)
    return value


class ViewTrialProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_trial_protocol'),
            'Explicit v4 trial protocol is absent',
        )
        self.protocol = importlib.import_module('improvement_view_trial_protocol')

    def expect_rejected(self, value):
        with self.assertRaises((ValueError, TypeError)):
            self.protocol.validate_request_v4(value)

    def test_valid_requests_normalize_to_an_independent_equal_copy(self):
        for variant in ('baseline', 'candidate'):
            original = request(variant)
            untouched = copy.deepcopy(original)
            normalized = self.protocol.validate_request_v4(original)
            self.assertEqual(normalized, untouched)
            self.assertEqual(normalized['version'], 4)
            # Editing the result must not leak back into the caller's dict.
            normalized['view']['view_hash'] = '0' * 64
            self.assertEqual(original, untouched)

    def test_approval_or_readiness_flags_and_missing_view_parts_are_rejected(self):
        for flag in FLAGS_NEVER_ACCEPTED:
            self.expect_rejected({**request(), flag: True})
            self.expect_rejected(with_view(**{flag: True}))
        for field in VIEW_FIELDS:
            value = request()
            del value['view'][field]
            self.expect_rejected(value)
        value = request()
        del value['view']
        self.expect_rejected(value)

    def test_view_id_and_hashes_must_be_exact_and_bounded(self):
        for bad_id in ('../view', '', None, True, 'v' * 129):
            self.expect_rejected(with_view(view_id=bad_id))
        for field in ('view_hash', 'binding_hash'):
            for bad_hash in ('A' * 64, 'a' * 63, None, True):
                self.expect_rejected(with_view(**{field: bad_hash}))

    def test_root_and_lineage_fields_keep_the_shared_strict_checks(self):
        bad_root_fields = (
            {'version': True},
            {'version': 2},
            {'version': 3},
            {'repeat': True},
            {'variant': 'live'},
            {'deadline_at': float('inf')},
            {'deadline_at': True},
        )
        for changes in bad_root_fields:
            self.expect_rejected({**request(), **changes})
        bad_lineage_fields = (
            {'cell_position': 4000},
            {'cell_position': True},
            {'arm_ordinal': 4},
            {'arm_hash': 'a' * 64},
        )
        for changes in bad_lineage_fields:
            value = request()
            value['lineage'].update(changes)
            self.expect_rejected(value)

    def test_logical_key_separates_v2_and_every_view_binding_change(self):
        value = request()
        key = self.protocol.logical_key_v4(value)
        self.assertNotEqual(key, logical_key_v2(as_v2(value)))
        for changes in (
            {'view_id': 'different_view'},
            {'view_hash': 'a' * 64},
            {'binding_hash': 'b' * 64},
        ):
            rebound = copy.deepcopy(value)
            rebound['view'].update(changes)
            self.assertNotEqual(key, self.protocol.logical_key_v4(rebound))
        self.assertNotEqual(key, self.protocol.logical_key_v4(request('candidate')))
        # A later deadline changes the stored hash but not the logical identity.
        extended = {**value, 'deadline_at': value['deadline_at'] + 1}
        self.assertEqual(key, self.protocol.logical_key_v4(extended))
        self.assertNotEqual(IM._hash(value), IM._hash(extended))

    def test_qualification_id_is_only_shape_checked_and_v2_refuses_v4(self):
        qualified = {**request('candidate'), 'qualification_id': 'qualified_shape_only'}
        self.assertEqual(self.protocol.validate_request_v4(qualified), qualified)
        with self.assertRaises(ValueError):
            validate_request_v2(qualified)
        downgraded = as_v2(qualified)
        self.assertEqual(validate_request_v2(downgraded), downgraded)
        self.expect_rejected({**qualified, 'qualification_id': True})


if __name__ == '__main__':
    unittest.main()
