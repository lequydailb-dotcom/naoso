"""Channel teardown on a real selector event loop.

Standard library sockets only: no app state and no child processes.
"""

import asyncio
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'server'))

from improvement_image_channel import ImageMetadataChannel
from improvement_private_channel import PrivateWorkerChannelV2

INVOCATION_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
PRIVATE_BINDING = {
    'kind': 'trial',
    'launch_nonce': 'a' * 64,
    'worker_pid': 123,
    'worker_birth': 456,
    'identity': {'trial_id': 'trial-a', 'attempt': 1, 'input_hash': 'b' * 64},
    'invocations': [
        {'purpose': purpose, 'nonce': str(index + 1) * 64}
        for index, purpose in enumerate(INVOCATION_PURPOSES)
    ],
}


def open_image_channel(sock):
    """An image channel with one receive waiting; returns (channel, receive task, readers)."""
    opened = ImageMetadataChannel(
        sock,
        role='guardian',
        nonce='a' * 64,
        worker_pid=123,
        worker_birth=456,
        timeout=1,
        close_timeout=0.2,
    )
    return opened, asyncio.create_task(opened.receive_create()), lambda: tuple(opened._io_tasks)


def open_private_channel(sock):
    """A private host channel with one receive waiting; same shape as above."""
    opened = PrivateWorkerChannelV2(
        sock,
        role='host',
        binding=PRIVATE_BINDING,
        timeout=1,
        close_timeout=0.2,
        lifetime_timeout=2,
    )
    return opened, asyncio.create_task(opened.receive()), lambda: tuple(opened._tasks)


@unittest.skipIf(
    sys.platform == 'win32', 'POSIX readiness semantics; Windows native qualification uses Proactor'
)
class SelectorChannelTeardownTests(unittest.IsolatedAsyncioTestCase):
    def _setupAsyncioRunner(self):
        # A real SelectorEventLoop, so the public selector API is exercised, not stand-in futures.
        self._asyncioRunner = asyncio.Runner(debug=True, loop_factory=asyncio.SelectorEventLoop)

    async def test_wind_down_resolves_actual_waiting_receive_before_descriptor_close(self):
        for kind, open_channel in (
            ('image', open_image_channel),
            ('private', open_private_channel),
        ):
            with self.subTest(kind=kind):
                own_sock, peer_sock = socket.socketpair()
                own_sock.setblocking(False)
                peer_sock.setblocking(False)
                try:
                    opened, pending, readers = open_channel(own_sock)
                    while not readers():
                        await asyncio.sleep(0)
                    started_readers = readers()
                    # Let the real sock_recv register; the peer sends nothing and stays open.
                    await asyncio.sleep(0.01)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    self.assertTrue(opened.closed)
                    self.assertEqual(own_sock.fileno(), -1)
                    self.assertTrue(started_readers)
                    self.assertTrue(
                        all(task.done() and not task.cancelled() for task in started_readers)
                    )
                finally:
                    try:
                        peer_sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    peer_sock.close()
                    # Even after a failed assertion, never close a descriptor a reader still
                    # has registered: give stragglers a moment, then cancel them. This is only
                    # the failure path and plays no part in the checks above.
                    stragglers = {task for task in (pending, *readers()) if not task.done()}
                    if stragglers:
                        _, stragglers = await asyncio.wait(stragglers, timeout=1)
                    for task in stragglers:
                        task.cancel()
                    await asyncio.gather(pending, *readers(), return_exceptions=True)
                    own_sock.close()


if __name__ == '__main__':
    unittest.main()
