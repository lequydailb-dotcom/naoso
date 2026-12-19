"""Host and worker talking over the private channel on a local socket pair.

Only the channel module is imported. There are no settings, files, database or child
processes involved.
"""

import asyncio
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

PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
IDENTITY = {'trial_id': 'trial-a', 'attempt': 1, 'input_hash': 'b' * 64}


def _binding():
    """Launch binding shared by both ends; invocation nonces are '1'*64, '2'*64, ..."""
    invocations = [
        {'purpose': purpose, 'nonce': str(number) * 64}
        for number, purpose in enumerate(PURPOSES, 1)
    ]
    return {
        'kind': 'trial',
        'launch_nonce': 'a' * 64,
        'worker_pid': 123,
        'worker_birth': 456,
        'identity': dict(IDENTITY),
        'invocations': invocations,
    }


async def started_readers(endpoint):
    """Yield to the loop until the endpoint has reader tasks, then hand them back."""
    while not endpoint._tasks:
        await asyncio.sleep(0)
    return tuple(endpoint._tasks)


def _close_hook(target, real_close, *, close_first, calls=None):
    """socket.close replacement that faults for ``target`` only, before or after closing."""

    def close(sock):
        if sock is not target:
            return real_close(sock)
        if calls is not None:
            calls.append(True)
        if not close_first:
            raise OSError('controlled preclose fault')
        real_close(sock)
        raise OSError('controlled postclose fault')

    return close


class PrivateChannelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(channel, 'private worker channel absent')
        self.host_sock, self.worker_sock = socket.socketpair()
        self.host_sock.setblocking(False)
        self.worker_sock.setblocking(False)
        self.binding = _binding()
        self.endpoints = []

    async def asyncTearDown(self):
        for endpoint in self.endpoints:
            if not endpoint.close_authority_lost:
                await endpoint.aclose()
        for sock in (self.host_sock, self.worker_sock):
            sock.close()

    def endpoint(self, sock, role, *, timeout=0.2, lifetime_timeout=2):
        made = channel.PrivateWorkerChannelV2(
            sock,
            binding=self.binding,
            role=role,
            timeout=timeout,
            close_timeout=0.3,
            lifetime_timeout=lifetime_timeout,
        )
        self.endpoints.append(made)
        return made

    def host(self, **options):
        return self.endpoint(self.host_sock, 'host', **options)

    def pair(self):
        return self.host(), self.endpoint(self.worker_sock, 'worker')

    def engine_event(self, event):
        return {'type': 'engine_event', **self.binding['identity'], 'event': event}

    def assert_readers_finished(self, endpoint, readers):
        """The endpoint is closed and each reader ran to completion, none cancelled."""
        self.assertTrue(endpoint.closed)
        self.assertTrue(readers)
        self.assertTrue(all(task.done() and not task.cancelled() for task in readers))

    async def test_both_directions_sequence_and_raw_event_values(self):
        host, worker = self.pair()
        first = await worker.send({'type': 'endpoints_adopted'})
        self.assertEqual(await host.receive(), first)
        self.assertEqual(first['sequence'], 1)
        # Values cross unchanged: None is still None, CRLF and diacritics are kept.
        raw = self.engine_event(
            {'type': 'tool_result', 'is_error': None, 'content': 'Tiếng Việt\r\n'}
        )
        await worker.send(raw)
        received = await host.receive()
        self.assertEqual((received['sequence'], received['body']), (2, raw))
        ack = {'type': 'engine_start_ack', **self.binding['identity']}
        await host.send(ack)
        reply = await worker.receive()
        self.assertEqual(reply['body'], ack)

    async def test_eof_resolves_uncancelled_reader_before_closed(self):
        host = self.host()
        waiting = asyncio.create_task(host.receive())
        readers = await started_readers(host)
        self.worker_sock.close()
        with self.assertRaises(channel.PrivateChannelError):
            await waiting
        self.assert_readers_finished(host, readers)

    async def test_incomplete_frame_deadline_poison_never_resynchronizes(self):
        host = self.host()
        # The header announces 100 bytes; only a single byte ever follows it.
        truncated = b'\x00\x00\x00\x64{'
        await asyncio.get_running_loop().sock_sendall(self.worker_sock, truncated)
        with self.assertRaises(channel.PrivateChannelError):
            await host.receive(timeout=0.03)
        self.assertTrue(host.closed and host.poisoned)
        with self.assertRaises(channel.PrivateChannelError):
            await host.receive()

    async def test_repeated_cancellation_waits_for_owned_close_and_genuine_io_completion(self):
        host = self.host()
        closing_now, finish_close = asyncio.Event(), asyncio.Event()
        real_close = host._close_impl

        async def slow_close():
            closing_now.set()
            await finish_close.wait()
            await real_close()

        host._close_impl = slow_close
        waiting = asyncio.create_task(host.receive())
        try:
            readers = await started_readers(host)
            waiting.cancel()
            await closing_now.wait()
            # Cancelling again mid-close must not abort the close that is under way.
            waiting.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(waiting.done())
        finally:
            finish_close.set()
            await asyncio.gather(waiting, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assert_readers_finished(host, readers)

    async def test_preclose_failure_retains_live_socket_for_retry(self):
        host = self.host()
        hook = _close_hook(self.host_sock, socket.socket.close, close_first=False)
        with patch.object(socket.socket, 'close', hook):
            with self.assertRaises(channel.PrivateChannelCleanupError) as caught:
                await host.aclose()
        self.assertIs(caught.exception.owner, host)
        # Nothing was closed, so the channel keeps the socket and a retry is safe.
        self.assertFalse(host.closed or host.close_authority_lost)
        self.assertGreaterEqual(self.host_sock.fileno(), 0)
        await host.aclose()
        self.assertTrue(host.closed)

    async def test_postclose_error_retains_unknown_and_never_blindly_retries(self):
        host = self.host()
        attempts = []
        hook = _close_hook(self.host_sock, socket.socket.close, close_first=True, calls=attempts)
        with patch.object(socket.socket, 'close', hook):
            for _ in range(2):
                with self.assertRaises(channel.PrivateChannelCleanupError):
                    await host.aclose()
        # The handle may be gone already; closing it a second time would be guesswork.
        self.assertEqual(len(attempts), 1)
        self.assertFalse(host.closed)
        self.assertTrue(host.close_authority_lost)
        self.assertEqual(self.host_sock.fileno(), -1)

    async def test_cancellation_after_successful_close_retains_actual_teardown_fact(self):
        host = self.host()
        real_shield = asyncio.shield

        async def shield_then_cancel(task):
            await real_shield(task)
            raise asyncio.CancelledError

        with patch.object(asyncio, 'shield', side_effect=shield_then_cancel):
            with self.assertRaises(asyncio.CancelledError):
                await host.aclose()
        self.assertTrue(host.closed)
        self.assertNotIn(host, channel._RETAINED)

    async def test_receive_silence_uses_lifetime_not_short_send_timeout(self):
        from improvement_native_protocol import encode_private_packet2

        # The worker is silent for three send timeouts, far less than the lifetime, so
        # the receive has to keep waiting instead of giving up.
        host = self.host(timeout=0.02, lifetime_timeout=1)
        binding = self.binding
        frame = {
            'version': 2,
            'sequence': 1,
            'launch_nonce': binding['launch_nonce'],
            'worker_pid': binding['worker_pid'],
            'worker_birth': binding['worker_birth'],
            'body': {'type': 'endpoints_adopted'},
        }
        wire = encode_private_packet2(
            frame, binding=binding, direction='worker', expected_sequence=1
        )

        async def deliver_late():
            await asyncio.sleep(0.06)
            await asyncio.get_running_loop().sock_sendall(self.worker_sock, wire)

        sender = asyncio.create_task(deliver_late())
        try:
            self.assertEqual(await host.receive(), frame)
        finally:
            await sender

    async def test_consumed_stream_does_not_retain_finished_plaintext_frames(self):
        host, worker = self.pair()
        bulky = self.engine_event({'type': 'observation', 'content': 'x' * 16384})
        for _ in range(32):
            await worker.send(bulky)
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
