"""The private2 endpoint owned by one side. Where the process came from and which phase it is in
are checked elsewhere.

Only the closed set of native_protocol bodies travels over this socket. Once its checks pass,
the constructor owns the socket outright: no makefile and no other reader, writer or closer may
touch it. A logical I/O task that was cancelled never counts as observed completion."""

import asyncio
import json
import math
import socket
import struct
import sys
from contextlib import suppress

from improvement_native_protocol import (
    MAX_PRIVATE_BYTES,
    decode_private_packet2,
    encode_private_packet2,
    validate_private_packet2,
)

# Channels whose cleanup could not be proven stay referenced here, so nothing collects them.
_RETAINED: set = set()

_IDENTITY_KEYS = ('launch_nonce', 'worker_pid', 'worker_birth')
_ROLES = ('host', 'worker')


class PrivateChannelError(OSError):
    """Any failure of the private channel; the message is a stable `private_channel_*` code."""


class PrivateChannelCleanupError(PrivateChannelError):
    """Cleanup could not be proven; `owner` is the channel, kept alive in _RETAINED."""

    def __init__(self, channel) -> None:
        PrivateChannelError.__init__(self, 'private_channel_cleanup_unproven')
        self.owner = channel


def _failure(reason: str) -> PrivateChannelError:
    return PrivateChannelError('private_channel_' + reason)


def _invalid(what: str) -> ValueError:
    return ValueError(f'private_channel_{what}_invalid')


def _check_duration(value, ceiling):
    numeric = type(value) in (int, float) and math.isfinite(value)
    if not numeric or not 0 < value <= ceiling:
        raise _invalid('deadline')


def _adopt(candidate):
    """Check the socket, switch it to non-blocking and return the running loop."""
    if type(candidate) is socket.socket:
        with suppress(RuntimeError, OSError):
            if _stream_socket_ok(candidate):
                candidate.getpeername()
                running_loop = asyncio.get_running_loop()
                candidate.setblocking(False)
                return running_loop
    raise _invalid('socket') from None


def _stream_socket_ok(candidate) -> bool:
    if candidate.fileno() < 0 or candidate.get_inheritable():
        return False
    return candidate.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM


def _packet(number, identity, body):
    """A private2 packet in field order: version, sequence, identity, body."""
    return {'version': 2, 'sequence': number, **dict(identity), 'body': body}


class _Lifecycle:
    """Closing state of one channel, grouped so the close path reads in one place."""

    __slots__ = ('closing', 'closed', 'poisoned', 'lost', 'socket_closed', 'cleanup')

    def __init__(self):
        self.closing = self.closed = self.poisoned = False
        # `lost`: someone else closed our descriptor, so closing can no longer be proven.
        self.lost = self.socket_closed = False
        self.cleanup = None


class PrivateWorkerChannelV2:
    """At most one send and one receive at a time, both on the loop that built the channel.

    A receive waits, by default, until the fixed overall lifetime ends, so a model may stay
    silent; callers can ask for a shorter phase deadline. Every real send has its own bounded
    timeout, and no packet extends the lifetime. Cleanup keeps hold of the logical tasks until
    the socket is closed successfully and each task has really finished without being cancelled."""

    def __init__(
        self, owned_socket, *, binding, role, timeout=8, close_timeout=8, lifetime_timeout=300
    ):
        if type(role) is not str or role not in _ROLES:
            raise _invalid('role')
        for value, ceiling in ((timeout, 60), (close_timeout, 60), (lifetime_timeout, 300)):
            _check_duration(value, ceiling)
        if type(binding) is not dict or not all(type(key) is str for key in binding):
            raise _invalid('binding')
        # A first worker packet built from the binding must validate, or the binding is unusable.
        probe_identity = [(key, binding.get(key)) for key in _IDENTITY_KEYS]
        probe = _packet(1, probe_identity, {'type': 'endpoints_adopted'})
        try:
            validate_private_packet2(
                probe, binding=binding, direction='worker', expected_sequence=1
            )
            snapshot = json.loads(json.dumps(binding, ensure_ascii=False, allow_nan=False))
        except (TypeError, ValueError):
            raise _invalid('binding') from None
        running_loop = _adopt(owned_socket)
        self._socket = owned_socket
        self._loop = running_loop
        self._binding = snapshot
        self._role = role
        self._send_timeout = timeout
        self._close_timeout = close_timeout
        self._expires_at = running_loop.time() + lifetime_timeout
        # Packets numbered so far, per direction.
        self._counted = {'send': 0, 'receive': 0}
        self._tasks = []
        self._buffers = {}
        self._active = set()
        self._life = _Lifecycle()

    closed = property(lambda self: self._life.closed)
    poisoned = property(lambda self: self._life.poisoned)
    close_authority_lost = property(lambda self: self._life.lost)

    def _check_loop(self):
        current = asyncio.get_running_loop()
        if current is not self._loop:
            raise _failure('loop_changed')

    def _budget(self, timeout):
        """Seconds this operation may take: the rest of the lifetime, or less when asked."""
        left = self._expires_at - self._loop.time()
        if timeout is None:
            allowed = left
        else:
            _check_duration(timeout, 300)
            allowed = min(left, timeout)
        if allowed <= 0:
            raise _failure('deadline')
        return allowed

    def _hold(self, buffer):
        # A logical I/O task owns only the buffers it is using. They are kept while cleanup is
        # uncertain and dropped once the task's finished result has been taken.
        self._buffers.setdefault(asyncio.current_task(), []).append(buffer)

    async def _read_exactly(self, size):
        collected = bytearray()
        self._hold(collected)
        while len(collected) < size:
            if self._life.closing:
                raise _failure('closing')
            chunk = await self._loop.sock_recv(self._socket, size - len(collected))
            if not chunk:
                raise _failure('eof')
            collected.extend(chunk)
        return bytes(collected)

    def _codec_args(self, outgoing, number):
        peer = 'worker' if self._role == 'host' else 'host'
        direction = self._role if outgoing else peer
        return {'binding': self._binding, 'direction': direction, 'expected_sequence': number}

    async def _receive_one(self):
        prefix = await self._read_exactly(4)
        (length,) = struct.unpack('!I', prefix)
        if length <= 0 or length > MAX_PRIVATE_BYTES:
            raise _failure('size')
        frame = prefix + await self._read_exactly(length)
        number = self._counted['receive'] + 1
        decoded = decode_private_packet2(frame, **self._codec_args(False, number))
        self._counted['receive'] = number
        return decoded

    async def _send_one(self, body):
        number = self._counted['send'] + 1
        identity = [(key, self._binding[key]) for key in _IDENTITY_KEYS]
        frame = encode_private_packet2(
            _packet(number, identity, body), **self._codec_args(True, number)
        )
        self._hold(frame)
        await self._loop.sock_sendall(self._socket, frame)
        self._counted['send'] = number
        # Hand back what was actually sent, never the caller's mutable body.
        return decode_private_packet2(frame, **self._codec_args(True, number))

    def _usable(self):
        life = self._life
        return not (life.closing or life.closed or life.poisoned)

    async def _run_io(self, kind, factory, timeout):
        self._check_loop()
        if not self._usable():
            raise _failure('unavailable')
        try:
            if kind in self._active:
                raise _failure('concurrent_operation')
            budget = self._budget(timeout)
            self._active.add(kind)
            self._tasks.append(task := asyncio.create_task(factory()))
            finished, _ = await asyncio.wait((task,), timeout=budget)
            if task not in finished:
                raise _failure('deadline')
            outcome = task.result()
            # A consumed result releases its kind, buffers and task.
            self._active.discard(kind)
            self._buffers.pop(task, None)
            self._tasks.remove(task)
            return outcome
        except BaseException as problem:
            # Any failure, cancellation included, poisons the channel and closes it.
            self._life.poisoned = True
            await self.aclose()
            if isinstance(problem, asyncio.CancelledError):
                raise
            raise _failure('failed') from None

    async def send(self, body) -> dict:
        return await self._run_io('send', lambda: self._send_one(body), self._send_timeout)

    async def receive(self, *, timeout=None) -> dict:
        return await self._run_io('receive', self._receive_one, timeout)

    async def _await_settled(self):
        unfinished = [task for task in self._tasks if not task.done()]
        if not unfinished:
            return
        _, unfinished = await asyncio.wait(unfinished, timeout=self._close_timeout)
        if unfinished:
            raise _failure('io_unsettled')

    def _descriptor_gone(self):
        return self._socket.fileno() < 0

    async def _release_socket(self):
        life, owned = self._life, self._socket
        if self._descriptor_gone():
            life.lost = True
            raise _failure('close_authority_lost')
        if not all(task.done() for task in self._tasks):
            # Only a nudge to wake the I/O; it proves nothing about closing.
            with suppress(OSError):
                owned.shutdown(socket.SHUT_RDWR)
            selector = isinstance(self._loop, asyncio.SelectorEventLoop)
            if selector and sys.platform != 'win32':
                # With a selector, readiness has to settle while this descriptor is still
                # ours and open. The proactor is the other way round: it needs closesocket to
                # complete the outstanding Windows operations.
                await self._await_settled()
        try:
            owned.close()
        except BaseException:
            life.lost = life.lost or self._descriptor_gone()
            raise
        if not self._descriptor_gone():
            raise _failure('close_unproven')
        life.socket_closed = True

    async def _close_impl(self) -> None:
        life = self._life
        life.closing = life.poisoned = True
        if life.lost:
            raise _failure('close_authority_lost')
        if not life.socket_closed:
            await self._release_socket()
        await self._await_settled()
        for finished in self._tasks:
            if finished.cancelled():
                raise _failure('cancelled_io_unproven')
            # Reading the result marks an operation's own error as observed; it is no cancel.
            finished.exception()
        life.closed = True
        self._buffers.clear()
        self._tasks.clear()
        _RETAINED.discard(self)

    def _cleanup_failed(self):
        _RETAINED.add(self)
        return PrivateChannelCleanupError(self)

    async def aclose(self) -> None:
        self._check_loop()
        life = self._life
        if life.closed:
            return
        if life.cleanup is None or life.cleanup.done():
            life.cleanup = asyncio.create_task(self._close_impl())
        interrupted = settled = False
        # A cancel of the caller does not stop the shielded cleanup; wait for it to finish.
        while not settled:
            try:
                await asyncio.shield(life.cleanup)
                settled = True
            except asyncio.CancelledError:
                interrupted = True
                if life.cleanup.done():
                    if life.cleanup.cancelled() or life.cleanup.exception() is not None:
                        raise self._cleanup_failed() from None
                    settled = True
            except BaseException:
                raise self._cleanup_failed() from None
        if interrupted:
            raise asyncio.CancelledError
