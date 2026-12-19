"""Image metadata channel over private socket pairs.

Only metadata crosses the wire here: no SDK, no subprocess and no account is touched.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib
import importlib.util
import json
import socket
import struct
import unittest
from unittest.mock import patch


NONCE = 'a' * 64
WORKER_PID = 123
WORKER_BIRTH = 456


class StrSubclass(str):
    """A str subclass: the channel must accept only exact built-in strings."""


def create_frame():
    return {
        'version': 1,
        'type': 'native_create_held',
        'nonce': NONCE,
        'worker_pid': WORKER_PID,
        'worker_birth': WORKER_BIRTH,
        'creator_thread': 7,
        'native_pid': 8,
        'native_birth': 901,
        'native_tid': 10,
        'native_thread_birth': 11,
        'hfile': 12,
        'hprocess': 13,
        'hthread': 14,
        'bootstrap_count': 1,
        'kill_on_exit': True,
    }


def ack_frame(decision, native_birth=901):
    return {
        'version': 1,
        'type': 'native_image_ack',
        'nonce': NONCE,
        'worker_birth': WORKER_BIRTH,
        'native_birth': native_birth,
        'decision': decision,
    }


def length_prefixed(body):
    return struct.pack('!I', len(body)) + body


def wire(payload):
    """Encode a frame the way the channel does: canonical ASCII JSON behind a 4-byte length."""
    body = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return length_prefixed(body.encode('ascii'))


def body_of(payload):
    return wire(payload)[4:]


class ImageMetadataChannelTests(unittest.IsolatedAsyncioTestCase):
    def module(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_image_channel'), 'metadata image channel missing'
        )
        return importlib.import_module('improvement_image_channel')

    def pair(self):
        """A connected non-blocking socket pair: (channel side, test-controlled peer)."""
        local, peer = socket.socketpair()
        for end in (local, peer):
            self.addCleanup(end.close)
            end.setblocking(False)
        return local, peer

    def channel(self, sock, role='guardian', **overrides):
        options = {
            'role': role,
            'nonce': NONCE,
            'worker_pid': WORKER_PID,
            'worker_birth': WORKER_BIRTH,
            'timeout': 1,
            'close_timeout': 1,
        }
        options.update(overrides)
        return self.module().ImageMetadataChannel(sock, **options)

    def assert_poisoned(self, channel):
        self.assertTrue(channel.closed and channel.poisoned)

    def assert_io_settled(self, channel):
        """Every background I/O task finished on its own; none was cancelled."""
        self.assertTrue(all(task.done() and not task.cancelled() for task in channel._io_tasks))

    async def send_raw(self, sock, data):
        await asyncio.get_running_loop().sock_sendall(sock, data)

    async def test_allow_and_deny_roundtrips_are_bound_and_defensive(self):
        for decision in ('allow', 'deny'):
            local, peer = self.pair()
            async with self.channel(local, 'worker') as worker, self.channel(peer) as guardian:
                pending = asyncio.create_task(worker.exchange(create_frame()))
                received = await guardian.receive_create()
                self.assertEqual(received, create_frame())
                # Editing the guardian's copy must not leak into the acknowledgement.
                received['native_birth'] = 999
                await guardian.send_ack(decision)
                self.assertEqual(await pending, ack_frame(decision))
                self.assertEqual(worker.state, 'done')
                self.assertEqual(guardian.state, 'done')
            self.assertTrue(worker.closed and guardian.closed)
            self.assertEqual(local.fileno(), -1)
            self.assertEqual(peer.fileno(), -1)

    async def test_constructor_strict_types_and_connected_noninheritable_stream(self):
        channel_class = self.module().ImageMetadataChannel
        local, _peer = self.pair()
        valid = {
            'role': 'worker',
            'nonce': NONCE,
            'worker_pid': WORKER_PID,
            'worker_birth': WORKER_BIRTH,
        }
        invalid_options = [
            {'role': StrSubclass('worker')},
            {'role': 'other'},
            {'nonce': 'A' * 64},
            {'nonce': StrSubclass(NONCE)},
            {'worker_pid': True},
            {'worker_birth': 0},
            {'worker_pid': 1 << 32},
            {'timeout': True},
            {'timeout': float('inf')},
            {'close_timeout': 0},
        ]
        for override in invalid_options:
            with self.subTest(change=override), self.assertRaises((TypeError, ValueError)):
                channel_class(local, **{**valid, **override})
        self.assertGreaterEqual(local.fileno(), 0)

        # An inheritable handle could leak into a child process, so it is refused.
        local.set_inheritable(True)
        try:
            with self.assertRaises((ValueError, OSError)):
                channel_class(local, **valid)
        finally:
            local.set_inheritable(False)

        # Unconnected or non-stream sockets are refused as well.
        for family, kind in (
            (socket.AF_INET, socket.SOCK_STREAM),
            (socket.AF_INET, socket.SOCK_DGRAM),
        ):
            unsuitable = socket.socket(family, kind)
            try:
                with self.assertRaises((ValueError, OSError)):
                    channel_class(unsuitable, **valid)
            finally:
                unsuitable.close()

    async def test_fragmented_header_and_content_body_are_reassembled_once(self):
        local, peer = self.pair()
        async with self.channel(local) as guardian:
            pending = asyncio.create_task(guardian.receive_create())
            encoded = wire(create_frame())
            # Three bytes at a time splits both the length header and the JSON body.
            for start in range(0, len(encoded), 3):
                await self.send_raw(peer, encoded[start : start + 3])
                await asyncio.sleep(0)
            self.assertEqual(await pending, create_frame())
            await guardian.send_ack('deny')

    async def test_broken_length_duplicate_depth_canonical_and_schema_poison(self):
        frame = create_frame()
        canonical = body_of(frame)
        # The first three entries are bad length headers sent as-is; the rest are bodies.
        bad_headers = [
            struct.pack('!I', 0),
            struct.pack('!I', 8193),
            struct.pack('!I', 0xFFFFFFFF),
        ]
        bad_bodies = [
            b'{"version":1,"version":1}',
            b'{"x":{"nested":1}}',
            b'{"x":[1]}',
            json.dumps(frame).encode(),
            canonical.replace(b'"version":1', b'"version":true'),
            canonical.replace(NONCE.encode(), ('b' * 64).encode()),
            body_of({**frame, 'worker_birth': 999}),
            body_of({**frame, 'hfile': 0}),
            body_of({**frame, 'argv': 'PRIVATE_PAYLOAD'}),
            b'\xff',
            b'{"x":NaN}',
        ]
        attempts = bad_headers + [length_prefixed(body) for body in bad_bodies]
        for index, data in enumerate(attempts):
            local, peer = self.pair()
            guardian = self.channel(local)
            with self.subTest(index=index):
                await self.send_raw(peer, data)
                with self.assertRaises(OSError) as caught:
                    await guardian.receive_create()
                self.assertNotIn('PRIVATE_PAYLOAD', str(caught.exception))
                self.assert_poisoned(guardian)
                # A poisoned channel stays dead; it never tries to resynchronise.
                with self.assertRaises(OSError):
                    await guardian.receive_create()

    async def test_eof_at_header_and_content_body_is_terminal_without_resync(self):
        for truncated in (b'', b'\x00\x00', struct.pack('!I', 100) + b'{'):
            local, peer = self.pair()
            guardian = self.channel(local)
            await self.send_raw(peer, truncated)
            peer.close()
            with self.assertRaises(OSError):
                await guardian.receive_create()
            self.assertTrue(guardian.closed and guardian.poisoned)

    async def test_outbound_broken_metadata_and_wrong_receipt_pairing_cannot_allow(self):
        bad_fields = (
            {'nonce': StrSubclass(NONCE)},
            {'worker_pid': True},
            {'hthread': 1 << 64},
            {'prompt': 'PRIVATE'},
        )
        for override in bad_fields:
            local, _peer = self.pair()
            worker = self.channel(local, 'worker')
            with self.subTest(change=override), self.assertRaises(OSError):
                await worker.exchange({**create_frame(), **override})
            self.assert_poisoned(worker)

        # An allow that names a different native birth does not belong to this request.
        local, peer = self.pair()
        worker = self.channel(local, 'worker')
        pending = asyncio.create_task(worker.exchange(create_frame()))
        await asyncio.get_running_loop().sock_recv(peer, 8192)
        await self.send_raw(peer, wire(ack_frame('allow', native_birth=902)))
        with self.assertRaises(OSError):
            await pending
        self.assert_poisoned(worker)

    async def test_replay_and_wrong_order_are_declined(self):
        local, _peer = self.pair()
        guardian = self.channel(local)
        with self.assertRaises(OSError):
            await guardian.send_ack('allow')
        self.assertTrue(guardian.closed)

        local, peer = self.pair()
        async with self.channel(local, 'worker') as worker, self.channel(peer) as guardian:
            pending = asyncio.create_task(worker.exchange(create_frame()))
            await guardian.receive_create()
            await guardian.send_ack('allow')
            await pending
            # Each side completes exactly one exchange; a replay is refused.
            with self.assertRaises(OSError):
                await worker.exchange(create_frame())
            with self.assertRaises(OSError):
                await guardian.send_ack('allow')

    async def test_partial_receive_repeated_cancellation_settles_uncancelled_io(self):
        local, peer = self.pair()
        guardian = self.channel(local)
        pending = asyncio.create_task(guardian.receive_create())
        await self.send_raw(peer, wire(create_frame())[:9])
        await asyncio.sleep(0.01)
        pending.cancel()
        for _ in range(8):
            await asyncio.sleep(0)
            pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assert_poisoned(guardian)
        self.assert_io_settled(guardian)

    async def test_actual_partial_dispatch_then_abort_poison_closes_without_io_task_abort(self):
        local, peer = self.pair()
        worker = self.channel(local, 'worker')
        loop = asyncio.get_running_loop()
        real_sendall = loop.sock_sendall
        prefix_sent = asyncio.Event()

        async def send_prefix_then_fail(sock, data):
            if sock is not local:
                return await real_sendall(sock, data)
            await real_sendall(sock, data[:6])
            prefix_sent.set()
            await loop.sock_recv(sock, 1)
            raise OSError('injected partial send')

        with patch.object(loop, 'sock_sendall', side_effect=send_prefix_then_fail):
            pending = asyncio.create_task(worker.exchange(create_frame()))
            await asyncio.wait_for(prefix_sent.wait(), 1)
            self.assertEqual(await loop.sock_recv(peer, 100), wire(create_frame())[:6])
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assert_poisoned(worker)
        self.assert_io_settled(worker)

    async def test_deadline_poison_settles_real_blocked_receive(self):
        local, _peer = self.pair()
        guardian = self.channel(local, timeout=0.03)
        with self.assertRaises(OSError):
            await guardian.receive_create()
        self.assert_poisoned(guardian)
        self.assert_io_settled(guardian)

    async def test_shutdown_failure_retains_pending_io_without_cancelling_then_retries(self):
        local, _peer = self.pair()
        guardian = self.channel(local)
        pending = asyncio.create_task(guardian.receive_create())
        await asyncio.sleep(0.01)
        real_shutdown = socket.socket.shutdown

        def shutdown_fails_for_local(sock, how):
            if sock is local:
                raise OSError('injected before shutdown')
            return real_shutdown(sock, how)

        with patch.object(socket.socket, 'shutdown', shutdown_fails_for_local):
            with self.assertRaises(OSError) as caught:
                await guardian.aclose()
        self.assertIs(caught.exception.owner, guardian)
        # The read is still pending and was not cancelled behind the caller's back.
        self.assertTrue(any(not task.done() for task in guardian._io_tasks))
        self.assertTrue(all(not task.cancelled() for task in guardian._io_tasks))
        await guardian.aclose()
        with self.assertRaises(OSError):
            await pending
        self.assertTrue(guardian.closed)

    async def test_live_preclose_failure_retains_real_socket_for_retry(self):
        local, _peer = self.pair()
        guardian = self.channel(local)
        real_close = socket.socket.close

        def close_fails_before_closing(sock):
            if sock is local:
                raise OSError('injected before real close')
            return real_close(sock)

        with patch.object(socket.socket, 'close', close_fails_before_closing):
            with self.assertRaises(OSError) as caught:
                await guardian.aclose()
        self.assertIs(caught.exception.owner, guardian)
        self.assertGreaterEqual(local.fileno(), 0)
        self.assertFalse(guardian.close_authority_lost)
        # The socket is still really open and owned, so a second close can succeed.
        local.getpeername()
        await guardian.aclose()
        self.assertTrue(guardian.closed)

    async def test_consumed_close_fault_is_permanently_unproven_not_false_retry_success(self):
        local, _peer = self.pair()
        guardian = self.channel(local)
        real_close = socket.socket.close

        def close_then_fail(sock):
            real_close(sock)
            if sock is local:
                raise OSError('injected after real close consumed authority')

        with patch.object(socket.socket, 'close', close_then_fail):
            with self.assertRaises(OSError) as caught:
                await guardian.aclose()
        self.assertIs(caught.exception.owner, guardian)
        self.assertEqual(local.fileno(), -1)
        self.assertTrue(guardian.close_authority_lost)
        self.assertFalse(guardian.closed)
        # The handle is gone, so no retry can ever prove a clean close.
        with self.assertRaises(OSError) as caught:
            await guardian.aclose()
        self.assertIs(caught.exception.owner, guardian)
        self.assertFalse(guardian.closed)

    async def test_cancelled_unparsed_receive_never_becomes_completed_io_tidy(self):
        cleanup_error = self.module().ImageChannelCleanupError
        local, _peer = self.pair()
        guardian = self.channel(local)
        caller = asyncio.create_task(guardian.receive_create())
        while not guardian._io_tasks:
            await asyncio.sleep(0)
        socket_read = guardian._io_tasks[0]
        await asyncio.sleep(0.01)  # let the real loop-level socket read start waiting
        socket_read.cancel()
        with self.assertRaises(cleanup_error) as caught:
            await caller
        self.assertIs(caught.exception.owner, guardian)
        self.assertTrue(socket_read.cancelled())
        self.assertEqual(local.fileno(), -1)  # the socket itself is still really closed
        self.assertFalse(guardian.closed)
        self.assertTrue(guardian.io_completion_unknown)
        self.assertTrue(guardian._buffers)
        with self.assertRaises(cleanup_error):
            await guardian.aclose()
        self.assertFalse(guardian.closed)


if __name__ == '__main__':
    unittest.main()
