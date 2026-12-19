"""Qualification reuses what a closed child already observed about the runtime.

`verify_observed` must give the same answer as a fresh `verify`, without starting the CLI or
the engine again, and must refuse anything it cannot vouch for.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

# Every state folder points into a fresh temporary tree before the adapter module loads.
TEST_ROOT = Path(tempfile.mkdtemp(prefix='observed-verify-'))
STATE_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in STATE_FOLDERS.items():
    os.environ[variable] = str(TEST_ROOT / folder)

# The native preflight admission tests reuse `adapter` and this class's `pin`.
import improvement_claude as adapter

CLI_HASH = 'a' * 64
PROFILE_HASH = 'b' * 64
CLI_VERSION = '2.1.304'
SDK_VERSION = '0.2.116'
REQUESTED_FIELDS = ('provider', 'engine_id', 'model', 'reasoning')


class ObservedVerificationTests(unittest.TestCase):
    def setUp(self):
        self.pin = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(TEST_ROOT / 'claude.exe'),
            'cli_hash': CLI_HASH,
            'cli_version': CLI_VERSION,
            'sdk_version': SDK_VERSION,
            'profile_version': adapter.PROFILE_VERSION,
            'profile_hash': PROFILE_HASH,
        }
        self.observed = {
            'platform': 'win32',
            'cli_hash': CLI_HASH,
            'cli_version': CLI_VERSION,
            'sdk_version': SDK_VERSION,
            'profile_hash': PROFILE_HASH,
            'managed_policy': 'absent',
            'auth': {
                'logged_in': True,
                'method': 'claude.ai',
                'provider': 'firstParty',
                'plan': 'max',
            },
        }

    def with_auth(self, **auth):
        return {**self.observed, 'auth': {**self.observed['auth'], **auth}}

    @contextmanager
    def registered(self, qualification='c' * 64):
        """The pinned runtime is on the verified list, and any CLI call would fail the test."""
        verified_runtimes = {('win32', CLI_VERSION, CLI_HASH, SDK_VERSION)}
        no_cli = AssertionError('unexpected CLI call')
        with (
            patch.object(adapter, '_profile_qualification', return_value=qualification),
            patch.object(adapter, 'VERIFIED_NATIVE_RUNTIMES', verified_runtimes),
            patch.object(adapter, 'profile_hash', return_value=PROFILE_HASH),
            patch.object(adapter.importlib.metadata, 'version', return_value=SDK_VERSION),
            patch.object(adapter.subprocess, 'run', side_effect=no_cli),
        ):
            yield

    def confirm_observation(self, observation=None):
        trial_adapter = adapter.ClaudeTrialAdapter(self.pin)
        self.assertTrue(
            callable(getattr(trial_adapter, 'verify_observed', None)),
            'closed observed-runtime verifier missing',
        )
        # Reusing an observation must never fall back to probing the runtime again.
        no_preflight = AssertionError('repeated native preflight')
        with patch.object(adapter, '_runtime_observation', side_effect=no_preflight):
            return trial_adapter.verify_observed(
                self.observed if observation is None else observation
            )

    def assert_refused_without_capability(self, answer):
        self.assertFalse(answer['supported'])
        self.assertNotIn('capability_hash', answer)

    def test_same_capability_as_legacy_without_repeating_precheck_and_defensive_result(self):
        fresh_probe = patch.object(
            adapter, '_runtime_observation', return_value=copy.deepcopy(self.observed)
        )
        with self.registered(), fresh_probe:
            fresh_answer = adapter.ClaudeTrialAdapter(self.pin).verify()
        with self.registered():
            answer = self.confirm_observation()
        self.assertTrue(answer['supported'])
        self.assertEqual(answer, fresh_answer)
        # The answer holds its own copy of the observation.
        self.observed['auth']['plan'] = 'changed'
        self.assertEqual(answer['runtime']['auth']['plan'], 'max')

    def test_no_registration_never_creates_capability(self):
        with self.registered(None):
            answer = self.confirm_observation()
        self.assertEqual(answer['reason'], 'native_profile_unqualified')
        self.assertNotIn('capability_hash', answer)

    def test_runtime_deviation_never_switches_requested_configuration(self):
        requested = {field: self.pin[field] for field in REQUESTED_FIELDS}
        for field, observed_value in (
            ('cli_hash', 'd' * 64),
            ('cli_version', '9.9.9'),
            ('sdk_version', '9.9.9'),
            ('profile_hash', 'd' * 64),
            ('platform', 'linux'),
        ):
            with self.subTest(key=field), self.registered():
                answer = self.confirm_observation({**self.observed, field: observed_value})
                self.assertFalse(answer['supported'])
                self.assertEqual(answer['requested'], requested)

    def test_managed_policy_and_auth_uncertainty_are_not_supported(self):
        doubtful = [
            {**self.observed, 'managed_policy': policy} for policy in ('present', 'unknown')
        ]
        doubtful += [
            self.with_auth(logged_in=False),
            self.with_auth(method=None),
            self.with_auth(provider='other'),
            self.with_auth(plan='enterprise'),
        ]
        for observation in doubtful:
            with self.subTest(value=observation), self.registered():
                self.assertFalse(self.confirm_observation(observation)['supported'])

    def test_closed_observation_refuses_private_additional_fields_and_bad_types(self):
        class DictSubclass(dict):
            pass

        without_cli_version = {
            field: value for field, value in self.observed.items() if field != 'cli_version'
        }
        malformed = [
            DictSubclass(self.observed),
            {**self.observed, 'nonce': 'sensitive-sentinel'},
            without_cli_version,
            self.with_auth(token='sensitive-sentinel'),
            self.with_auth(logged_in=1),
            {**self.observed, 'cli_hash': True},
        ]
        for observation in malformed:
            with self.subTest(value=observation), self.registered():
                answer = self.confirm_observation(observation)
                self.assert_refused_without_capability(answer)
                # Extra private fields must not be echoed back.
                self.assertNotIn('sensitive-sentinel', json.dumps(answer))

    def test_unsupported_pin_never_uses_observation_to_bypass_policy(self):
        self.pin['provider'] = 'unselected-provider'
        with self.registered():
            answer = self.confirm_observation()
        self.assertEqual(answer['reason'], 'unsupported_trial_configuration')
        self.assertNotIn('capability_hash', answer)

    def test_asserted_pin_metadata_may_not_hide_actual_local_source_or_sdk_deviation(self):
        # The pin and the observation agree, but what is really on disk does not.
        metadata = adapter.importlib.metadata
        local_faults = {
            'source': lambda: patch.object(adapter, 'profile_hash', return_value='d' * 64),
            'sdk_version': lambda: patch.object(metadata, 'version', return_value='9.9.9'),
            'sdk_unavailable': lambda: patch.object(
                metadata,
                'version',
                side_effect=metadata.PackageNotFoundError('claude-agent-sdk'),
            ),
        }
        for kind, make_fault in local_faults.items():
            with self.subTest(kind=kind), self.registered():
                with make_fault():
                    answer = self.confirm_observation()
                self.assert_refused_without_capability(answer)


if __name__ == '__main__':
    unittest.main()
