"""Static admission is decided before any guarded native preflight command can run.

It reads the real CLI bytes on disk but never executes them, never checks sign-in, and
never claims a live capability.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import test_improvement_observed_verification as verification_fixture

adapter = verification_fixture.adapter
INERT_CLI_BYTES = b'INERT_BINARY_BYTES_NEVER_EXECUTED'
ADMITTED_KEYS = {'admitted', 'reason', 'runtime', 'profile_qualification_hash'}


def _forbid(target, attribute, message):
    return patch.object(target, attribute, side_effect=AssertionError(message))


class PreflightAdmissionTests(unittest.TestCase):
    def setUp(self):
        verification = verification_fixture.ObservedVerificationTests()
        verification.setUp()
        self.pin = verification.pin
        workspace = tempfile.TemporaryDirectory(prefix='preflight-admission-')
        self.addCleanup(workspace.cleanup)
        inert_cli = Path(workspace.name) / 'inert-cli.exe'
        inert_cli.write_bytes(INERT_CLI_BYTES)
        self.pin.update(
            cli_path=str(inert_cli), cli_hash=hashlib.sha256(inert_cli.read_bytes()).hexdigest()
        )

    @contextmanager
    def admitted_metadata(self):
        """Everything admission inspects reports exactly what the pin expects."""
        known_runtime = (
            adapter.sys.platform,
            self.pin['cli_version'],
            self.pin['cli_hash'],
            self.pin['sdk_version'],
        )
        metadata = adapter.importlib.metadata
        with ExitStack() as patches:
            patches.enter_context(
                patch.object(adapter, '_profile_qualification', return_value='c' * 64)
            )
            patches.enter_context(
                patch.object(adapter, 'profile_hash', return_value=self.pin['profile_hash'])
            )
            patches.enter_context(
                patch.object(metadata, 'version', return_value=self.pin['sdk_version'])
            )
            patches.enter_context(patch.object(adapter, '_managed_policy', return_value='absent'))
            patches.enter_context(
                patch.object(adapter, 'VERIFIED_NATIVE_RUNTIMES', {known_runtime})
            )
            patches.enter_context(
                _forbid(adapter.subprocess, 'run', 'CLI ran during static admission')
            )
            yield

    def admit(self):
        trial_adapter = adapter.ClaudeTrialAdapter(self.pin)
        self.assertTrue(
            callable(getattr(trial_adapter, 'admit_preflight', None)),
            'native preflight admission missing',
        )
        return trial_adapter.admit_preflight()

    def test_unregistered_source_refuses_before_binary_sdk_or_policy_observation(self):
        # With no qualified profile, nothing else may even be looked at.
        with (
            patch.object(adapter, '_profile_qualification', return_value=None),
            _forbid(adapter, 'profile_hash', 'unregistered source observed'),
            _forbid(adapter.importlib.metadata, 'version', 'unregistered SDK observed'),
            _forbid(adapter, '_managed_policy', 'unregistered policy observed'),
            _forbid(Path, 'open', 'unregistered binary opened'),
        ):
            result = self.admit()
        self.assertEqual(result, {'admitted': False, 'reason': 'native_profile_unqualified'})

    def test_active_static_admission_reads_real_bytes_without_auth_or_live_capability(self):
        with self.admitted_metadata():
            result = self.admit()
        self.assertEqual(set(result), ADMITTED_KEYS)
        self.assertTrue(result['admitted'])
        self.assertIsNone(result['reason'])
        runtime = result['runtime']
        self.assertEqual(runtime['cli_hash'], self.pin['cli_hash'])
        self.assertEqual(runtime['profile_hash'], self.pin['profile_hash'])
        # Static admission says nothing about sign-in or what the CLI can do.
        self.assertNotIn('auth', runtime)
        self.assertNotIn('cli_version', runtime)
        self.assertNotIn('supported', result)
        self.assertNotIn('capability_hash', result)

    def test_configuration_source_sdk_policy_binary_and_known_runtime_drift_refuse(self):
        metadata = adapter.importlib.metadata
        drift_by_name = {
            'configuration': lambda: patch.dict(self.pin, provider='unselected-provider'),
            'source': lambda: patch.object(adapter, 'profile_hash', return_value='d' * 64),
            'sdk': lambda: patch.object(metadata, 'version', return_value='9.9.9'),
            'sdk_missing': lambda: patch.object(
                metadata,
                'version',
                side_effect=metadata.PackageNotFoundError('claude-agent-sdk'),
            ),
            'policy_present': lambda: patch.object(
                adapter, '_managed_policy', return_value='present'
            ),
            'policy_unknown': lambda: patch.object(
                adapter, '_managed_policy', return_value='unknown'
            ),
            'binary': lambda: patch.dict(self.pin, cli_hash='d' * 64),
            'known_runtime': lambda: patch.object(adapter, 'VERIFIED_NATIVE_RUNTIMES', set()),
        }
        for name, drift in drift_by_name.items():
            with self.subTest(name=name), self.admitted_metadata(), drift():
                result = self.admit()
                self.assertFalse(result['admitted'])
                self.assertNotIn('runtime', result)
                self.assertNotIn('capability_hash', result)


if __name__ == '__main__':
    unittest.main()
