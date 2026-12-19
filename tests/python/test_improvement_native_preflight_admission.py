"""Native preflight admission is a purely static gate.

Before any guarded preflight command may start, the adapter decides admission by hashing the
CLI file on disk. The file is a harmless byte string here and must never be executed. The gate
also must not look at sign-in state or announce what the CLI is able to do live.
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

PLACEHOLDER_BINARY = b'INERT_BINARY_BYTES_NEVER_EXECUTED'
FIELDS_OF_AN_ADMISSION = {'admitted', 'reason', 'runtime', 'profile_qualification_hash'}
REFUSAL_FOR_UNQUALIFIED_PROFILE = {'admitted': False, 'reason': 'native_profile_unqualified'}
OTHER_HASH = 'd' * 64


def must_not_be_called(owner, name, why):
    """Replace owner.name with a trap that fails the test the moment it is used."""
    return patch.object(owner, name, side_effect=AssertionError(why))


def drift_cases(pin):
    """One way at a time for the environment to stop matching the pin, keyed by label."""
    metadata = adapter.importlib.metadata
    missing_sdk = metadata.PackageNotFoundError('claude-agent-sdk')
    return {
        'configuration': lambda: patch.dict(pin, provider='unselected-provider'),
        'source': lambda: patch.object(adapter, 'profile_hash', return_value=OTHER_HASH),
        'sdk': lambda: patch.object(metadata, 'version', return_value='9.9.9'),
        'sdk_missing': lambda: patch.object(metadata, 'version', side_effect=missing_sdk),
        'policy_present': lambda: patch.object(adapter, '_managed_policy', return_value='present'),
        'policy_unknown': lambda: patch.object(adapter, '_managed_policy', return_value='unknown'),
        'binary': lambda: patch.dict(pin, cli_hash=OTHER_HASH),
        'known_runtime': lambda: patch.object(adapter, 'VERIFIED_NATIVE_RUNTIMES', set()),
    }


class StaticPreflightGateTests(unittest.TestCase):
    def setUp(self):
        borrowed = verification_fixture.ObservedVerificationTests()
        borrowed.setUp()
        self.pin = borrowed.pin

        scratch = tempfile.TemporaryDirectory(prefix='preflight-admission-')
        self.addCleanup(scratch.cleanup)
        fake_cli = Path(scratch.name) / 'inert-cli.exe'
        fake_cli.write_bytes(PLACEHOLDER_BINARY)
        digest = hashlib.sha256(fake_cli.read_bytes()).hexdigest()
        self.pin.update(cli_path=str(fake_cli), cli_hash=digest)

    @contextmanager
    def matching_environment(self):
        """Make every probe the gate consults agree with the pin, and trap subprocess.run."""
        pin = self.pin
        runtime_entry = (
            adapter.sys.platform,
            pin['cli_version'],
            pin['cli_hash'],
            pin['sdk_version'],
        )
        replacements = [
            patch.object(adapter, '_profile_qualification', return_value='c' * 64),
            patch.object(adapter, 'profile_hash', return_value=pin['profile_hash']),
            patch.object(adapter.importlib.metadata, 'version', return_value=pin['sdk_version']),
            patch.object(adapter, '_managed_policy', return_value='absent'),
            patch.object(adapter, 'VERIFIED_NATIVE_RUNTIMES', {runtime_entry}),
            must_not_be_called(adapter.subprocess, 'run', 'CLI ran during static admission'),
        ]
        with ExitStack() as stack:
            for replacement in replacements:
                stack.enter_context(replacement)
            yield

    def ask_gate(self):
        """Build a fresh adapter for the pin and return its preflight admission decision."""
        candidate = adapter.ClaudeTrialAdapter(self.pin)
        gate = getattr(candidate, 'admit_preflight', None)
        self.assertTrue(callable(gate), 'native preflight admission missing')
        return gate()

    def test_profile_without_qualification_is_refused_before_anything_is_inspected(self):
        # No qualified profile means the gate stops at once: source hash, SDK version,
        # managed policy and the binary file must all stay untouched.
        metadata = adapter.importlib.metadata
        with ExitStack() as stack:
            stack.enter_context(patch.object(adapter, '_profile_qualification', return_value=None))
            for owner, name, why in (
                (adapter, 'profile_hash', 'unregistered source observed'),
                (metadata, 'version', 'unregistered SDK observed'),
                (adapter, '_managed_policy', 'unregistered policy observed'),
                (Path, 'open', 'unregistered binary opened'),
            ):
                stack.enter_context(must_not_be_called(owner, name, why))
            decision = self.ask_gate()
        self.assertEqual(decision, REFUSAL_FOR_UNQUALIFIED_PROFILE)

    def test_matching_environment_is_admitted_from_file_bytes_alone(self):
        with self.matching_environment():
            decision = self.ask_gate()

        self.assertEqual(set(decision), FIELDS_OF_AN_ADMISSION)
        self.assertTrue(decision['admitted'])
        self.assertIsNone(decision['reason'])

        observed = decision['runtime']
        self.assertEqual(observed['cli_hash'], self.pin['cli_hash'])
        self.assertEqual(observed['profile_hash'], self.pin['profile_hash'])
        # A static gate knows nothing about sign-in or live CLI features.
        self.assertNotIn('auth', observed)
        self.assertNotIn('cli_version', observed)
        self.assertNotIn('supported', decision)
        self.assertNotIn('capability_hash', decision)

    def test_any_single_mismatch_with_the_pin_is_refused(self):
        for label, make_drift in drift_cases(self.pin).items():
            with self.subTest(name=label), self.matching_environment(), make_drift():
                decision = self.ask_gate()
                self.assertFalse(decision['admitted'])
                self.assertNotIn('runtime', decision)
                self.assertNotIn('capability_hash', decision)


if __name__ == '__main__':
    unittest.main()
