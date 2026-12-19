"""Cancelling an adapter call must not abandon a verification that is still running.

Verification happens on a worker thread. If the call gave up on it midway, the native
launch could start while the check was only half done.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from improvement_claude import ClaudeTrialAdapter
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_store import _hash

CAPABILITY = 'c' * 64
WAIT_SECONDS = 10

TRIAL_IDENTITY = {'trial_id': 'synthetic-trial', 'attempt': 1}
OPERATION_IDENTITY = {
    'operation_id': 'synthetic-operation',
    'attempt': 1,
    'role': 'proposer',
    'purpose': 'compose',
}
# kind -> (adapter class, legacy manifest version that still takes the owned
# verification path instead of the native parent, identity of one attempt)
CASES = {
    'trial': (ClaudeTrialAdapter, 3, TRIAL_IDENTITY),
    'operation': (ClaudeOperationAdapter, 1, OPERATION_IDENTITY),
}


class _HeldVerification:
    """A verify() that blocks on a thread until the test lets it return."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.started.set()
        if not self.release.wait(WAIT_SECONDS):
            raise RuntimeError('synthetic verification barrier expired')
        return {'supported': True, 'capability_hash': CAPABILITY}


def _adapter_without_init(cls, version, verify):
    """Skip __init__: no native runtime, and a workspace nobody ever reads."""
    adapter = object.__new__(cls)
    adapter.pin = {'fixture': 'no native runtime'}
    adapter.before_engine_start = lambda: None
    manifest = {
        'version': version,
        'engine_config_hash': _hash(adapter.pin),
        'brain_id': 'synthetic',
    }
    adapter._native_boundary = None
    adapter._native = SimpleNamespace(_native_boundary=None)
    root = Path('synthetic-unread-workspace')
    adapter.workspace_root = root
    adapter.workspace = SimpleNamespace(root=root, validate=lambda receipt: manifest)
    adapter.verify = verify
    return adapter, manifest


class OwnedVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def cancel_during_verification(self, kind):
        cls, version, identity = CASES[kind]
        verify = _HeldVerification()
        adapter, manifest = _adapter_without_init(cls, version, verify)
        request = dict(
            version=1,
            **identity,
            deadline_at=time.time() + 30,
            engine_config_hash=manifest['engine_config_hash'],
            capability_hash=CAPABILITY,
        )
        # Only the preflight step of the generator runs: no files, no SDK, no native
        # launch, so validation itself is not under test.
        with (
            patch('improvement_sandbox.TrialWorkspace', return_value=adapter.workspace),
            patch('improvement_native_transport.execute_worker') as launch,
        ):
            stream = adapter.execute(request, dict(identity))
            pending = asyncio.create_task(anext(stream))
            try:
                started = await asyncio.to_thread(verify.started.wait, WAIT_SECONDS)
                self.assertTrue(started)
                for _ in range(2):
                    pending.cancel()
                    await asyncio.sleep(0.05)
                self.assertFalse(pending.done(), 'adapter abandoned its running verification')
                launch.assert_not_called()
            finally:
                verify.release.set()
                await asyncio.gather(pending, return_exceptions=True)
                await stream.aclose()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            launch.assert_not_called()

    async def test_trial_adapter_repeated_cancel_waits_for_verification(self):
        await self.cancel_during_verification('trial')

    async def test_operation_adapter_repeated_cancel_waits_for_verification(self):
        await self.cancel_during_verification('operation')


if __name__ == '__main__':
    unittest.main()
