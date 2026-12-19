"""A packet turned away for arriving out of phase must still survive as closing evidence.

Runs over a real private socket pair. No native process, account or authority is involved.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import socket
import unittest

import test_improvement_native_transport_v2 as transport_fixture
from improvement_private_channel import PrivateWorkerChannelV2

TRIAL = {'trial_id': 'closing-trial', 'attempt': 1, 'input_hash': 'b' * 64}
PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
WORKER = {'worker_pid': 123, 'worker_birth': 456}
CHANNEL_LIFETIME = 5


def early_usage_packet():
    """An engine usage event, sent before the accounting receipt has been acknowledged."""
    tokens = {'input_tokens': 7, 'output_tokens': None}
    return {'type': 'engine_event', **TRIAL, 'event': {'type': 'usage', 'usage': tokens}}


def planned_invocations():
    # One nonce per expected invocation: '2'*64 for the first, '3'*64 next, and so on.
    return [
        {'purpose': purpose, 'nonce': str(index) * 64} for index, purpose in enumerate(PURPOSES, 2)
    ]


class ClosingObservationTests(unittest.IsolatedAsyncioTestCase):
    _guardian = transport_fixture.HostGuardianFlowTests
    owner = _guardian.owner
    local_owner = _guardian.local_owner

    def ready_owner(self):
        """A local owner that already thinks its worker is running and its endpoint is up."""
        guardian = self.local_owner()
        guardian._invocations = planned_invocations()
        guardian._worker_identity = dict(WORKER)
        endpoint_ready = asyncio.Event()
        endpoint_ready.set()
        guardian._endpoint_event = endpoint_ready
        return guardian

    def connected_channels(self, guardian):
        binding = dict(
            kind='trial',
            launch_nonce=guardian._nonce,
            **WORKER,
            identity=TRIAL,
            invocations=guardian._invocations,
        )
        host_end, worker_end = socket.socketpair()

        def open_side(sock, role):
            return PrivateWorkerChannelV2(
                sock, binding=binding, role=role, lifetime_timeout=CHANNEL_LIFETIME
            )

        return open_side(host_end, 'host'), open_side(worker_end, 'worker')

    async def test_usage_refused_before_the_receipt_is_still_kept_for_closing(self):
        guardian = self.ready_owner()
        host_channel, worker_channel = self.connected_channels(guardian)
        guardian._private = host_channel
        sent = early_usage_packet()
        try:
            # Usage ahead of the accounting receipt is out of phase and ends the loop.
            guardian._worker_task = guardian._task(guardian._worker_loop())
            await worker_channel.send(sent)
            await asyncio.wait_for(asyncio.shield(guardian._worker_task), 1)
            self.assertTrue(guardian._stopped)
            self.assertFalse(guardian._accounting_acknowledged)
            self.assertIsNotNone(guardian._failure)
            self.assertFalse(guardian._packets, 'rejected phase must not enter live delivery')

            evidence = guardian.closing_observations
            self.assertEqual(len(evidence), 1, 'received usage was discarded by phase rejection')
            first = evidence[0]
            self.assertEqual(first['body'], sent)
            self.assertEqual((first['source'], first['source_sequence']), ('worker', 1))

            # The property returns a copy, so editing it changes nothing inside the owner.
            first['body']['event']['usage']['input_tokens'] = 999
            fresh = guardian.closing_observations[0]
            self.assertEqual(fresh['body']['event']['usage']['input_tokens'], 7)
            await guardian.aclose()
            self.assertEqual(len(guardian.closing_observations), 1)
        finally:
            await guardian.aclose()
            await worker_channel.aclose()


if __name__ == '__main__':
    unittest.main()
