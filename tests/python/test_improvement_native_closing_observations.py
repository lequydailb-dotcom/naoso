"""Packets refused for arriving in the wrong phase are still kept as closing evidence.

Uses a real private socket pair; there is no native process, account or authority claim.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import socket
import unittest

from improvement_private_channel import PrivateWorkerChannelV2
import test_improvement_native_transport_v2 as transport_fixture

TRIAL_IDENTITY = {'trial_id': 'closing-trial', 'attempt': 1, 'input_hash': 'b' * 64}
INVOCATION_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
WORKER = {'worker_pid': 123, 'worker_birth': 456}


def _usage_packet():
    usage_event = {'type': 'usage', 'usage': {'input_tokens': 7, 'output_tokens': None}}
    return {'type': 'engine_event', **TRIAL_IDENTITY, 'event': usage_event}


class ClosingObservationTests(unittest.IsolatedAsyncioTestCase):
    _guardian_tests = transport_fixture.HostGuardianFlowTests
    owner = _guardian_tests.owner
    local_owner = _guardian_tests.local_owner

    def owner_with_live_worker(self):
        """A local owner that already believes its worker is up and its endpoint ready."""
        owner = self.local_owner()
        # Nonces '2'*64, '3'*64, ... one per expected invocation.
        owner._invocations = [
            {'purpose': purpose, 'nonce': str(position + 2) * 64}
            for position, purpose in enumerate(INVOCATION_PURPOSES)
        ]
        owner._worker_identity = dict(WORKER)
        owner._endpoint_event = asyncio.Event()
        owner._endpoint_event.set()
        return owner

    def channel_pair(self, owner):
        binding = {
            'kind': 'trial',
            'launch_nonce': owner._nonce,
            **WORKER,
            'identity': TRIAL_IDENTITY,
            'invocations': owner._invocations,
        }
        host_socket, worker_socket = socket.socketpair()
        host = PrivateWorkerChannelV2(host_socket, binding=binding, role='host', lifetime_timeout=5)
        worker = PrivateWorkerChannelV2(
            worker_socket, binding=binding, role='worker', lifetime_timeout=5
        )
        return host, worker

    async def test_validated_usage_rejected_before_account_receipt_stays_in_closing_evidence(self):
        owner = self.owner_with_live_worker()
        host, worker = self.channel_pair(owner)
        owner._private = host
        packet = _usage_packet()
        try:
            # Usage before the accounting receipt is out of phase, so the loop stops.
            owner._worker_task = owner._task(owner._worker_loop())
            await worker.send(packet)
            await asyncio.wait_for(asyncio.shield(owner._worker_task), 1)
            self.assertTrue(owner._stopped)
            self.assertFalse(owner._accounting_acknowledged)
            self.assertIsNotNone(owner._failure)
            self.assertFalse(owner._packets, 'rejected phase must not enter live delivery')

            kept = owner.closing_observations
            self.assertEqual(len(kept), 1, 'received usage was discarded by phase rejection')
            self.assertEqual(kept[0]['body'], packet)
            self.assertEqual((kept[0]['source'], kept[0]['source_sequence']), ('worker', 1))

            # What the property hands out is a copy.
            kept[0]['body']['event']['usage']['input_tokens'] = 999
            self.assertEqual(
                owner.closing_observations[0]['body']['event']['usage']['input_tokens'], 7
            )
            await owner.aclose()
            self.assertEqual(len(owner.closing_observations), 1)
        finally:
            await owner.aclose()
            await worker.aclose()


if __name__ == '__main__':
    unittest.main()
