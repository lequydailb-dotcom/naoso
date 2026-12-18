"""The private host/worker channel over a local socket pair.

Only the channel module is loaded: no app settings, no files, no database, no child process.
"""

import asyncio
import importlib.util
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER = Path(__file__).resolve().parents[2] / 'server'
sys.path.insert(0, str(SERVER))
if (SERVER / 'improvement_private_channel.py').exists():
    import improvement_private_channel as channel
else:
    channel = None

INVOCATION_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')


async def wait_for_reader(endpoint):
    """Spin until the endpoint has started its reader tasks, then return them."""
    while not endpoint._tasks:
        await asyncio.sleep(0)
    return tuple(endpoint._tasks)


class PrivateChannelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(channel, 'private worker channel absent')
        self.host_sock, self.worker_sock = socket.socketpair()
        for sock in (self.host_sock, self.worker_sock):
            sock.setblocking(False)
        self.binding = {
            'kind': 'trial',
            'launch_nonce': 'a' * 64,
            'worker_pid': 123,
            'worker_birth': 456,
            'identity': {'trial_id': 'trial-a', 'attempt': 1, 'input_hash': 'b' * 64},
            # Nonces '1...', '2...' and so on, one per purpose.
            'invocations': [
                {'purpose': purpose, 'nonce': str(index + 1) * 64}
                for index, purpose in enumerate(INVOCATION_PURPOSES)
            ],
        }
        self.endpoints = []

    def endpoint(self, sock, role, *, timeout=0.2, lifetime_timeout=2):
        opened = channel.PrivateWorkerChannelV2(
            sock,
            binding=self.binding,
            role=role,
            timeout=timeout,
            close_timeout=0.3,
            lifetime_timeout=lifetime_timeout,
        )
        self.endpoints.append(opened)
        return opened

    def pair(self):
        return self.endpoint(self.host_sock, 'host'), self.endpoint(self.worker_sock, 'worker')

    async def asyncTearDown(self):
        for opened in self.endpoints:
            if not opened.close_authority_lost:
                await opened.aclose()
        self.host_sock.close()
        self.worker_sock.close()

    def engine_event(self, event):
        return {'type': 'engine_event', **self.binding['identity'], 'event': event}

    def assert_readers_finished(self, endpoint, readers):
        """Closed, and every reader task ran to its end rather than being cancelled."""
        self.assertTrue(endpoint.closed)
        self.assertTrue(readers)
        self.assertTrue(all(task.done() and not task.cancelled() for task in readers))

    async def test_both_directions_sequence_and_raw_event_values(self):
        host, worker = self.pair()
        adopted = await worker.send({'type': 'endpoints_adopted'})
        self.assertEqual(await host.receive(), adopted)
        self.assertEqual(adopted['sequence'], 1)
        # Raw values pass through untouched: None stays None, CRLF and accents survive.
        event = self.engine_event(
            {'type': 'tool_result', 'is_error': None, 'content': 'Tiếng Việt\r\n'}
        )
        await worker.send(event)
        frame = await host.receive()
        self.assertEqual((frame['sequence'], frame['body']), (2, event))
        ack = {'type': 'engine_start_ack', **self.binding['identity']}
        await host.send(ack)
        self.assertEqual((await worker.receive())['body'], ack)

    async def test_eof_resolves_uncancelled_reader_before_closed(self):
        host = self.endpoint(self.host_sock, 'host')
        pending_receive = asyncio.create_task(host.receive())
        readers = await wait_for_reader(host)
        self.worker_sock.close()
        with self.assertRaises(channel.PrivateChannelError):
            await pending_receive
        self.assert_readers_finished(host, readers)

    async def test_incomplete_frame_deadline_poison_never_resynchronizes(self):
        host = self.endpoint(self.host_sock, 'host')
        # A length header promising 100 bytes, followed by just one.
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(self.worker_sock, b'\x00\x00\x00\x64{')
        with self.assertRaises(channel.PrivateChannelError):
            await host.receive(timeout=0.03)
        self.assertTrue(host.closed and host.poisoned)
        with self.assertRaises(channel.PrivateChannelError):
            await host.receive()

    async def test_repeated_cancellation_waits_for_owned_close_and_genuine_io_completion(self):
        host = self.endpoint(self.host_sock, 'host')
        close_started, release_close = asyncio.Event(), asyncio.Event()
        real_close = host._close_impl

        async def held_close():
            close_started.set()
            await release_close.wait()
            await real_close()

        host._close_impl = held_close
        pending_receive = asyncio.create_task(host.receive())
        try:
            readers = await wait_for_reader(host)
            pending_receive.cancel()
            await close_started.wait()
            # A second cancel while the close is in progress must not cut it short.
            pending_receive.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(pending_receive.done())
        finally:
            release_close.set()
            await asyncio.gather(pending_receive, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await pending_receive
        self.assert_readers_finished(host, readers)

    async def test_preclose_failure_retains_live_socket_for_retry(self):
        host = self.endpoint(self.host_sock, 'host')
        real_close = socket.socket.close

        def fail_before_closing(sock):
            if sock is self.host_sock:
                raise OSError('controlled preclose fault')
            return real_close(sock)

        with patch.object(socket.socket, 'close', fail_before_closing):
            with self.assertRaises(channel.PrivateChannelCleanupError) as caught:
                await host.aclose()
        self.assertIs(caught.exception.owner, host)
        # The socket never closed, so the channel still owns it and may simply try again.
        self.assertFalse(host.closed or host.close_authority_lost)
        self.assertGreaterEqual(self.host_sock.fileno(), 0)
        await host.aclose()
        self.assertTrue(host.closed)

    async def test_postclose_error_retains_unknown_and_never_blindly_retries(self):
        host = self.endpoint(self.host_sock, 'host')
        real_close = socket.socket.close
        host_close_calls = []

        def close_then_fail(sock):
            if sock is self.host_sock:
                host_close_calls.append(True)
                real_close(sock)
                raise OSError('controlled postclose fault')
            return real_close(sock)

        with patch.object(socket.socket, 'close', close_then_fail):
            for _ in range(2):
                with self.assertRaises(channel.PrivateChannelCleanupError):
                    await host.aclose()
        # The handle may already be gone, so a second close attempt would be a guess.
        self.assertEqual(len(host_close_calls), 1)
        self.assertFalse(host.closed)
        self.assertTrue(host.close_authority_lost)
        self.assertEqual(self.host_sock.fileno(), -1)

    async def test_cancellation_after_successful_close_retains_actual_teardown_fact(self):
        host = self.endpoint(self.host_sock, 'host')
        real_shield = asyncio.shield

        async def cancel_after_finishing(task):
            await real_shield(task)
            raise asyncio.CancelledError

        with patch.object(asyncio, 'shield', side_effect=cancel_after_finishing):
            with self.assertRaises(asyncio.CancelledError):
                await host.aclose()
        self.assertTrue(host.closed)
        self.assertNotIn(host, channel._RETAINED)

    async def test_receive_silence_uses_lifetime_not_short_send_timeout(self):
        from improvement_native_protocol import encode_private_packet2

        # The worker stays quiet three times longer than the send timeout, still well inside
        # the lifetime, and the receive must simply wait.
        host = self.endpoint(self.host_sock, 'host', timeout=0.02, lifetime_timeout=1)
        frame = {
            'version': 2,
            'sequence': 1,
            'launch_nonce': self.binding['launch_nonce'],
            'worker_pid': self.binding['worker_pid'],
            'worker_birth': self.binding['worker_birth'],
            'body': {'type': 'endpoints_adopted'},
        }
        packet = encode_private_packet2(
            frame, binding=self.binding, direction='worker', expected_sequence=1
        )

        async def send_late():
            await asyncio.sleep(0.06)
            await asyncio.get_running_loop().sock_sendall(self.worker_sock, packet)

        late_sender = asyncio.create_task(send_late())
        try:
            self.assertEqual(await host.receive(), frame)
        finally:
            await late_sender

    async def test_consumed_stream_does_not_retain_finished_plaintext_frames(self):
        host, worker = self.pair()
        large_event = self.engine_event({'type': 'observation', 'content': 'x' * 16384})
        for _ in range(32):
            await worker.send(large_event)
            await host.receive()
        for endpoint in (host, worker):
            self.assertEqual(
                len(endpoint._tasks), 0, 'consumed completed results retained across stream'
            )
            self.assertEqual(
                len(endpoint._buffers), 0, 'settled plaintext frame buffers retained across stream'
            )


if __name__ == '__main__':
    unittest.main()
