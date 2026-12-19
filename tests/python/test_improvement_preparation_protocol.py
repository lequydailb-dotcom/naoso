"""A preparation request is a real baseline request, never a made-up comparison arm."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest

import improvement_store as IM
import improvement_preparation_protocol as P

ENGINE = {
    'version': 1,
    'provider': 'anthropic-cli',
    'engine_id': 'claude-sdk',
    'model': 'synthetic-model',
    'reasoning': 'medium',
    'cli_path': 'synthetic-unexecuted.exe',
    'cli_hash': 'a' * 64,
    'cli_version': 'synthetic',
    'sdk_version': 'synthetic',
    'profile_version': 'synthetic',
    'profile_hash': 'b' * 64,
}


def request_v3():
    """A fresh, valid version-3 baseline request for cell 0 of preparation-1."""
    engine = copy.deepcopy(ENGINE)
    pins = {
        'experiment_id': 'experiment-1',
        'base_bundle_hash': 'a' * 64,
        'contract_hash': 'b' * 64,
        'case_set_hash': 'c' * 64,
        'engine_config_hash': IM._hash(engine),
        'grant_hash': 'd' * 64,
        'scope_hash': 'e' * 64,
        'policy_version': 0,
    }
    preparation = {
        'version': 1,
        'context_id': 'context-1',
        'definition_hash': '1' * 64,
        'preparation_id': 'preparation-1',
        'schedule_hash': '2' * 64,
        'cell_position': 0,
    }
    return {
        'version': 3,
        'pins': pins,
        'case_set_id': 'case-set-1',
        'case_id': 'case-1',
        'variant': 'baseline',
        'repeat': 1,
        'engine_config': engine,
        'baseline_context_hash': 'f' * 64,
        'target_generations': {'target-1': 1},
        'deadline_at': 10000.0,
        'preparation': preparation,
    }


# (where, field, value): where is None for the top level, else the nested section name.
FORGERIES = (
    (None, 'variant', 'candidate'),
    (None, 'qualification_id', 'hidden-holdout'),
    ('pins', 'candidate_bundle_hash', '3' * 64),
    (None, 'lineage', {'arm_ordinal': 1}),
    (None, 'version', True),
    (None, 'repeat', True),
    (None, 'repeat', 3),
    ('preparation', 'cell_position', True),
    ('preparation', 'cell_position', 2000),
    ('preparation', 'arm_hash', '3' * 64),
    ('preparation', 'version', True),
    ('pins', 'policy_version', True),
    (None, 'target_generations', {'target-1': True}),
    (None, 'deadline_at', float('inf')),
    ('engine_config', 'model', 'forged-model'),
)


class PreparationProtocolTests(unittest.TestCase):
    def validate(self, value):
        validator = getattr(P, 'validate_preparation_request_v3', None)
        self.assertTrue(callable(validator), 'Closed genuine preparation request is absent')
        return validator(value)

    def test_baseline_without_candidate_arm_or_comparison_pins_is_valid_and_frozen(self):
        original = request_v3()
        parsed = self.validate(original)
        self.assertEqual(parsed, original)
        # The parsed copy is independent: editing it leaves the input alone.
        parsed['preparation']['preparation_id'] = 'changed'
        self.assertEqual(original['preparation']['preparation_id'], 'preparation-1')

    def test_holdout_candidate_fake_arm_fields_and_bool_numbers_are_rejected(self):
        for where, field, value in FORGERIES:
            forged = request_v3()
            section = forged if where is None else forged[where]
            section[field] = value
            with self.subTest(where=where, field=field, value=value), self.assertRaises(ValueError):
                self.validate(forged)

    def test_logical_identity_is_separate_from_legacy_trial_and_freezes_schedule_cell(self):
        request = request_v3()
        self.validate(request)
        logical_key = getattr(P, 'logical_key_v3', None)
        self.assertTrue(callable(logical_key), 'Preparation logical identity is absent')
        key = logical_key(request)
        legacy_key = IM._hash(['experiment-1', 'baseline', 'case-set-1', 'case-1', 1])
        self.assertNotEqual(key, legacy_key)
        # Any change to which schedule cell this is gives a different identity ...
        cell_changes = {
            'preparation_id': 'preparation-2',
            'schedule_hash': '3' * 64,
            'cell_position': 1,
        }
        for field, value in cell_changes.items():
            moved = copy.deepcopy(request)
            moved['preparation'][field] = value
            self.assertNotEqual(logical_key(moved), key)
        # ... while a later deadline is not part of it.
        request['deadline_at'] = 20000.0
        self.assertEqual(logical_key(request), key)


if __name__ == '__main__':
    unittest.main()
