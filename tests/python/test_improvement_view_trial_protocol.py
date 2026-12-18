"""Validation and logical identity of the v4 trial request, the one that carries a view.

Every value here is shape-only: nothing in these requests stands for a real
grant, Trial row or readiness signal, so the protocol must accept the exact
shape and nothing that tries to smuggle approval in through extra fields.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import unittest

import improvement_store as IM
from improvement_experiment_protocol import validate_request_v2, logical_key_v2

READINESS_FLAGS = ('allow_unknown', 'owner_approved', 'candidate_ready', 'native_ready', 'trial_id')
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
    """A complete v4 request for one arm; view_checks borrows this builder."""
    is_baseline = variant == 'baseline'
    engine = shape_only_engine()
    return {
        'version': 4,
        'pins': {
            'experiment_id': 'view_experiment',
            'base_bundle_hash': 'c' * 64,
            'candidate_bundle_hash': 'd' * 64,
            'contract_hash': 'e' * 64,
            'case_set_hash': 'f' * 64,
            'engine_config_hash': IM._hash(engine),
            'grant_hash': '0' * 64,
            'scope_hash': '1' * 64,
            'policy_version': 0,
        },
        'case_set_id': 'view_cases',
        'case_id': 'case_tuning',
        'variant': variant,
        'repeat': 1,
        'engine_config': engine,
        'baseline_context_hash': '2' * 64,
        'target_generations': {'view_target': 1},
        'deadline_at': 2_000_000_000.0,
        'lineage': {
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
        },
        'view': {
            'view_id': 'view_' + variant,
            'view_hash': ('7' if is_baseline else '8') * 64,
            'binding_hash': '9' * 64,
        },
    }


def as_v2(v4_request):
    """The same request with the view dropped and the version lowered to 2."""
    without_view = {key: value for key, value in v4_request.items() if key != 'view'}
    return without_view | {'version': 2}


def with_view(**changes):
    changed = request()
    changed['view'].update(changes)
    return changed


class ViewTrialProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_trial_protocol'),
            'Explicit v4 trial protocol is absent',
        )
        self.protocol = importlib.import_module('improvement_view_trial_protocol')

    def reject(self, value):
        with self.assertRaises((ValueError, TypeError)):
            self.protocol.validate_request_v4(value)

    def test_exact_full_v4_normalization_preserves_both_variants_without_aliasing(self):
        for variant in ('baseline', 'candidate'):
            original = request(variant)
            untouched = copy.deepcopy(original)
            normalized = self.protocol.validate_request_v4(original)
            self.assertEqual(normalized, untouched)
            self.assertEqual(normalized['version'], 4)
            # The result is a copy: editing it must not reach the caller's dict.
            normalized['view']['view_hash'] = '0' * 64
            self.assertEqual(original, untouched)

    def test_closed_view_and_root_fields_never_accept_readiness_or_approval_flags(self):
        for flag in READINESS_FLAGS:
            self.reject({**request(), flag: True})
            self.reject(with_view(**{flag: True}))
        for field in VIEW_FIELDS:
            missing_field = request()
            del missing_field['view'][field]
            self.reject(missing_field)
        missing_view = request()
        del missing_view['view']
        self.reject(missing_view)

    def test_view_ids_and_hashes_are_exact_bounded_values(self):
        for bad_id in ('../view', '', None, True, 'v' * 129):
            self.reject(with_view(view_id=bad_id))
        for field in ('view_hash', 'binding_hash'):
            for bad_hash in ('A' * 64, 'a' * 63, None, True):
                self.reject(with_view(**{field: bad_hash}))

    def test_shared_pins_types_and_lineage_keep_existing_exact_validation(self):
        bad_root_values = (
            {'version': True},
            {'version': 2},
            {'version': 3},
            {'repeat': True},
            {'variant': 'live'},
            {'deadline_at': float('inf')},
            {'deadline_at': True},
        )
        for changes in bad_root_values:
            self.reject({**request(), **changes})
        bad_lineage_values = (
            {'cell_position': 4000},
            {'cell_position': True},
            {'arm_ordinal': 4},
            {'arm_hash': 'a' * 64},
        )
        for changes in bad_lineage_values:
            changed = request()
            changed['lineage'].update(changes)
            self.reject(changed)

    def test_v4_logical_identity_cannot_collide_with_v2_or_changed_view_binding(self):
        baseline = request()
        key = self.protocol.logical_key_v4(baseline)
        self.assertNotEqual(key, logical_key_v2(as_v2(baseline)))
        for changes in (
            {'view_id': 'different_view'},
            {'view_hash': 'a' * 64},
            {'binding_hash': 'b' * 64},
        ):
            self.assertNotEqual(key, self.protocol.logical_key_v4(with_view(**changes)))
        self.assertNotEqual(key, self.protocol.logical_key_v4(request('candidate')))
        # The deadline is not part of what the trial is, only of when it expires.
        later_deadline = {**baseline, 'deadline_at': baseline['deadline_at'] + 1}
        self.assertEqual(key, self.protocol.logical_key_v4(later_deadline))
        self.assertNotEqual(IM._hash(baseline), IM._hash(later_deadline))

    def test_qualification_identity_is_shape_only_and_v2_does_not_accept_v4(self):
        qualified = {**request('candidate'), 'qualification_id': 'qualified_shape_only'}
        self.assertEqual(self.protocol.validate_request_v4(qualified), qualified)
        with self.assertRaises(ValueError):
            validate_request_v2(qualified)
        downgraded = as_v2(qualified)
        self.assertEqual(validate_request_v2(downgraded), downgraded)
        self.reject({**qualified, 'qualification_id': True})


if __name__ == '__main__':
    unittest.main()
