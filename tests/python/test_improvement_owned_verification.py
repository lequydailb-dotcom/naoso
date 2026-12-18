"""A cancelled adapter call must wait for its running verification to finish.

The verification runs in a thread; walking away from it while it still runs would let the
native launch race a half-finished check.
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
BARRIER_TIMEOUT = 10

# Per adapter kind: the class, the old manifest version that still goes through owned
# verification (rather than the native parent), and the identity fields of one attempt.
ADAPTER_CASES = {
    'trial': (ClaudeTrialAdapter, 3, {'trial_id': 'synthetic-trial', 'attempt': 1}),
    'operation': (
        ClaudeOperationAdapter,
        1,
        {
            'operation_id': 'synthetic-operation',
            'attempt': 1,
            'role': 'proposer',
            'purpose': 'compose',
        },
    ),
}


def bare_adapter(adapter_class, manifest_version, verify):
    """An adapter built without __init__: no native runtime, an unread synthetic workspace."""
    adapter = object.__new__(adapter_class)
    adapter.pin = {'fixture': 'no native runtime'}
    adapter.before_engine_start = lambda: None
    manifest = {
        'version': manifest_version,
        'engine_config_hash': _hash(adapter.pin),
        'brain_id': 'synthetic',
    }
    adapter._native_boundary = None
    adapter._native = SimpleNamespace(_native_boundary=None)
    adapter.workspace_root = Path('synthetic-unread-workspace')
    adapter.workspace = SimpleNamespace(
        root=adapter.workspace_root, validate=lambda receipt: manifest
    )
    adapter.verify = verify
    return adapter, manifest


class OwnedVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def cancel_during_verification(self, kind):
        adapter_class, manifest_version, identity = ADAPTER_CASES[kind]
        verifying, release = threading.Event(), threading.Event()

        def held_verify():
            verifying.set()
            if not release.wait(BARRIER_TIMEOUT):
                raise RuntimeError('synthetic verification barrier expired')
            return {'supported': True, 'capability_hash': CAPABILITY}

        adapter, manifest = bare_adapter(adapter_class, manifest_version, held_verify)
        request = {
            'version': 1,
            **identity,
            'deadline_at': time.time() + 30,
            'engine_config_hash': manifest['engine_config_hash'],
            'capability_hash': CAPABILITY,
        }
        receipt = dict(identity)
        # Validation is beside the point here. Drive the adapter generator only as far as its
        # preflight step: no files, no SDK, no native launch.
        with (
            patch('improvement_sandbox.TrialWorkspace', return_value=adapter.workspace),
            patch('improvement_native_transport.execute_worker') as native_launch,
        ):
            events = adapter.execute(request, receipt)
            first_event = asyncio.create_task(anext(events))
            try:
                self.assertTrue(await asyncio.to_thread(verifying.wait, BARRIER_TIMEOUT))
                for _ in range(2):
                    first_event.cancel()
                    await asyncio.sleep(0.05)
                self.assertFalse(first_event.done(), 'adapter abandoned its running verification')
                native_launch.assert_not_called()
            finally:
                release.set()
                await asyncio.gather(first_event, return_exceptions=True)
                await events.aclose()
            with self.assertRaises(asyncio.CancelledError):
                await first_event
            native_launch.assert_not_called()

    async def test_trial_adapter_repeated_cancel_waits_for_verification(self):
        await self.cancel_during_verification('trial')

    async def test_operation_adapter_repeated_cancel_waits_for_verification(self):
        await self.cancel_during_verification('operation')


if __name__ == '__main__':
    unittest.main()
