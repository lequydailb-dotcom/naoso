"""A single image metadata exchange over a connected socket this object owns outright.

The socket is never shared across processes and no authority over a peer process is set up here.
The guardian side must bind to the original live worker handle it kept. Once handed over, the
socket may not be used by any other reader, writer or makefile wrapper.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import socket
import struct
import sys

_FRAME_LIMIT = 8192
# Channels whose cleanup could not be proven stay referenced here, so they are never collected.
_UNSETTLED = set()
_CREATE_KEYS = frozenset(
    {
        'version',
        'type',
        'nonce',
        'worker_pid',
        'worker_birth',
        'creator_thread',
        'native_pid',
        'native_birth',
        'native_tid',
        'native_thread_birth',
        'hfile',
        'hprocess',
        'hthread',
        'bootstrap_count',
        'kill_on_exit',
    }
)
_ACK_KEYS = frozenset({'version', 'type', 'nonce', 'worker_birth', 'native_birth', 'decision'})
_ID32_FIELDS = ('worker_pid', 'creator_thread', 'native_pid', 'native_tid')
_ID64_FIELDS = ('native_birth', 'native_thread_birth', 'hfile', 'hprocess', 'hthread')
_HANDLE_FIELDS = ('hfile', 'hprocess', 'hthread')
_INVALID_HANDLE = 2**64 - 1
_DECISIONS = ('allow', 'deny')
_LENGTH = struct.Struct('!I')
_OPEN, _CLOSE, _QUOTE, _BACKSLASH = b'{}"\\'
_BRACKETS = frozenset(b'[]')


class ImageChannelError(OSError):
    """Protocol error with a fixed public code; packet bytes and inner error text never leak."""


class ImageChannelCleanupError(ImageChannelError):
    def __init__(self, owner):
        super().__init__('image_channel_cleanup_unproven')
        self.owner = owner


def _fail(code):
    raise ImageChannelError(code)


def _bounded_uint(value, bits):
    """A real int strictly between 0 and 2**bits."""
    return type(value) is int and 0 < value < 2**bits


def _unique_object(pairs):
    seen = {}
    for key, item in pairs:
        if key in seen:
            _fail('image_channel_duplicate_key')
        seen[key] = item
    return seen


def _short_int(text):
    if len(text) > 20:
        _fail('image_channel_integer_invalid')
    return int(text)


def _refuse_number(text):
    _fail('image_channel_number_invalid')


def _flat_ascii(payload):
    """Accept only one flat ASCII JSON object, checked byte by byte before json.loads runs.

    The schema is closed (one object, scalar values), so nesting is bounded here instead of
    trusting the parser's recursion limit.
    """
    if not payload or payload[0] != _OPEN or payload[-1] != _CLOSE or max(payload) > 127:
        _fail('image_channel_json_invalid')
    in_string = after_backslash = False
    level = 0
    for code in payload:
        if in_string:
            if after_backslash:
                after_backslash = False
            elif code == _BACKSLASH:
                after_backslash = True
            elif code == _QUOTE:
                in_string = False
            continue
        if code == _QUOTE:
            in_string = True
        elif code == _OPEN or code == _CLOSE:
            level += 1 if code == _OPEN else -1
            if level != (1 if code == _OPEN else 0):
                _fail('image_channel_depth_invalid')
        elif code in _BRACKETS:
            _fail('image_channel_depth_invalid')
    if in_string or level:
        _fail('image_channel_json_invalid')


def _valid_deadline(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= 60


def _argument_problem(role, nonce, worker_pid, worker_birth, timeouts):
    """Error code for the first bad constructor argument, or None when all are fine."""
    if type(role) is not str or role not in ('worker', 'guardian'):
        return 'image_channel_role_invalid'
    if type(nonce) is not str or not re.fullmatch('[0-9a-f]{64}', nonce):
        return 'image_channel_nonce_invalid'
    if not (_bounded_uint(worker_pid, 32) and _bounded_uint(worker_birth, 64)):
        return 'image_channel_worker_binding_invalid'
    if not all(_valid_deadline(value) for value in timeouts):
        return 'image_channel_deadline_invalid'
    return None


def _adopt_socket(sock):
    """Check a connected, private stream socket, make it non-blocking and return the loop."""
    running = None
    try:
        usable = sock.fileno() >= 0 and not sock.get_inheritable()
        usable = usable and sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM
        if usable:
            sock.getpeername()
            running = asyncio.get_running_loop()
            sock.setblocking(False)
    except (OSError, RuntimeError):
        usable = False
    if not usable:
        raise ValueError('image_channel_socket_invalid') from None
    return running


class ImageMetadataChannel:
    """The worker calls exchange(CREATE); the guardian calls receive_create(), then send_ack().

    Each object serves one exchange. Any error poisons it for good, since the stream cannot be
    resynchronised. Pending I/O tasks are never cancelled: shutdown or close interrupts their I/O
    and cleanup holds on to them until they really finish. When close authority is lost the close
    stays unproven forever and the enclosing process has to drain.
    """

    def __init__(
        self, owned_socket, *, role, nonce, worker_pid, worker_birth, timeout=8, close_timeout=8
    ):
        problem = _argument_problem(role, nonce, worker_pid, worker_birth, (timeout, close_timeout))
        if problem is not None:
            raise ValueError(problem)
        if type(owned_socket) is not socket.socket:
            raise TypeError('image_channel_socket_invalid')
        event_loop = _adopt_socket(owned_socket)
        # The socket becomes ours only now, after every strict check above has passed.
        self._socket = owned_socket
        self._event_loop = event_loop
        self._role = role
        self._nonce = nonce
        self._worker_pid = worker_pid
        self._worker_birth = worker_birth
        self._io_timeout = timeout
        self._close_wait = close_timeout
        self._expires_at = None
        self._phase = 'fresh'
        self._held_create = None
        self._shutting_down = False
        self._is_closed = False
        self._broken = False
        self._lost_close_authority = False
        self._socket_closed_ok = False
        self._io_unsettled = False
        self._io_tasks = []
        self._buffers = []
        self._closer = None

    state = property(lambda self: self._phase)
    closed = property(lambda self: self._is_closed)
    poisoned = property(lambda self: self._broken)
    close_authority_lost = property(lambda self: self._lost_close_authority)
    io_completion_unknown = property(lambda self: self._io_unsettled)

    def _require_own_loop(self):
        if self._event_loop is not asyncio.get_running_loop():
            _fail('image_channel_loop_changed')

    def _enter_phase(self, role, expected, entered):
        self._require_own_loop()
        ended = self._is_closed or self._shutting_down or self._broken
        if ended or role != self._role or expected != self._phase:
            _fail('image_channel_order_invalid')
        clock = self._event_loop.time
        if self._expires_at is None:
            self._expires_at = clock() + self._io_timeout
        if clock() >= self._expires_at:
            _fail('image_channel_deadline_exceeded')
        self._phase = entered

    def _ensure_io_allowed(self):
        if self._shutting_down or self._broken:
            _fail('image_channel_poisoned')

    def _bound_to_us(self, frame, kind):
        wanted_type = 'native_create_held' if kind == 'create' else 'native_image_ack'
        return (
            type(frame['version']) is int
            and frame['version'] == 1
            and type(frame['type']) is str
            and frame['type'] == wanted_type
            and type(frame['nonce']) is str
            and frame['nonce'] == self._nonce
            and _bounded_uint(frame['worker_birth'], 64)
            and frame['worker_birth'] == self._worker_birth
        )

    def _create_identity_ok(self, frame):
        return (
            all(_bounded_uint(frame[name], 32) for name in _ID32_FIELDS)
            and all(_bounded_uint(frame[name], 64) for name in _ID64_FIELDS)
            and frame['worker_pid'] == self._worker_pid
            and type(frame['bootstrap_count']) is int
            and frame['bootstrap_count'] == 1
            and frame['kill_on_exit'] is True
            and all(frame[name] != _INVALID_HANDLE for name in _HANDLE_FIELDS)
        )

    def _validate(self, frame, kind, native_birth=None):
        expected_keys = _CREATE_KEYS if kind == 'create' else _ACK_KEYS
        well_formed = type(frame) is dict and all(type(key) is str for key in frame)
        if not well_formed or frame.keys() != expected_keys:
            _fail('image_channel_schema_invalid')
        if not self._bound_to_us(frame, kind):
            _fail('image_channel_binding_invalid')
        if kind != 'create':
            ack_ok = (
                _bounded_uint(frame['native_birth'], 64)
                and frame['native_birth'] == native_birth
                and type(frame['decision']) is str
                and frame['decision'] in _DECISIONS
            )
            if not ack_ok:
                _fail('image_channel_ack_invalid')
        elif not self._create_identity_ok(frame):
            _fail('image_channel_identity_invalid')
        return dict(frame)

    def _encode(self, frame, kind, native_birth=None):
        checked = self._validate(frame, kind, native_birth)
        text = json.dumps(
            checked, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False
        )
        encoded = text.encode('ascii')
        if len(encoded) == 0 or len(encoded) > _FRAME_LIMIT:
            _fail('image_channel_size_invalid')
        return encoded

    async def _recv_exactly(self, size):
        collected = bytearray()
        self._buffers.append(collected)
        while len(collected) < size:
            self._ensure_io_allowed()
            missing = size - len(collected)
            chunk = await self._event_loop.sock_recv(self._socket, missing)
            if not chunk or len(chunk) > missing:
                _fail('image_channel_eof')
            collected += chunk
        return bytes(collected)

    async def _receive_frame(self, kind, native_birth=None):
        (length,) = _LENGTH.unpack(await self._recv_exactly(_LENGTH.size))
        if length == 0 or length > _FRAME_LIMIT:
            _fail('image_channel_size_invalid')
        body = await self._recv_exactly(length)
        _flat_ascii(body)
        frame = json.loads(
            body.decode('ascii'),
            object_pairs_hook=_unique_object,
            parse_int=_short_int,
            parse_float=_refuse_number,
            parse_constant=_refuse_number,
        )
        if self._encode(frame, kind, native_birth) != body:
            _fail('image_channel_noncanonical')
        return dict(frame)

    async def _send(self, frame, kind, native_birth=None):
        body = self._encode(frame, kind, native_birth)
        framed = _LENGTH.pack(len(body)) + body
        self._buffers.append(framed)
        self._ensure_io_allowed()
        await self._event_loop.sock_sendall(self._socket, framed)

    async def _worker_round_trip(self, create_frame):
        checked = self._validate(create_frame, 'create')
        await self._send(checked, 'create')
        return await self._receive_frame('ack', checked['native_birth'])

    async def _run_step(self, role, expected, entered, work, finished):
        self._require_own_loop()
        try:
            self._enter_phase(role, expected, entered)
            io_task = asyncio.create_task(work())
            self._io_tasks.append(io_task)
            # asyncio.wait keeps a cancellation of the caller away from the socket I/O task,
            # which wait_for or a direct await would forward to it.
            remaining = max(0, self._expires_at - self._event_loop.time())
            finished_tasks, _ = await asyncio.wait((io_task,), timeout=remaining)
            if io_task not in finished_tasks:
                _fail('image_channel_deadline_exceeded')
            outcome = io_task.result()
            self._ensure_io_allowed()
            self._phase = finished
            return outcome
        except BaseException as failure:
            self._broken = True
            await self.aclose()
            if isinstance(failure, asyncio.CancelledError):
                raise
            raise ImageChannelError('image_channel_exchange_failed') from None

    async def exchange(self, create_frame):
        def work():
            return self._worker_round_trip(create_frame)

        return await self._run_step('worker', 'fresh', 'exchanging', work, 'done')

    async def receive_create(self):
        def work():
            return self._receive_frame('create')

        held = await self._run_step('guardian', 'fresh', 'receiving', work, 'held')
        self._held_create = dict(held)
        return dict(held)

    async def send_ack(self, decision):
        async def work():
            if type(decision) is not str or decision not in _DECISIONS:
                _fail('image_channel_decision_invalid')
            birth = self._held_create['native_birth']
            ack = dict(
                version=1,
                type='native_image_ack',
                nonce=self._nonce,
                worker_birth=self._worker_birth,
                native_birth=birth,
                decision=decision,
            )
            await self._send(ack, 'ack', birth)

        await self._run_step('guardian', 'held', 'sending_ack', work, 'done')

    async def _await_settled(self, tasks):
        _, unfinished = await asyncio.wait(tasks, timeout=self._close_wait)
        if unfinished:
            _fail('image_channel_io_completion_unproven')

    def _close_socket(self):
        sock = self._socket
        if sock.fileno() < 0:
            self._lost_close_authority = True
            _fail('image_channel_close_authority_lost')
        try:
            sock.close()
        except BaseException:
            # Close may fail after the descriptor is already gone: then authority is lost.
            self._lost_close_authority = self._lost_close_authority or sock.fileno() < 0
            raise
        if sock.fileno() >= 0:
            _fail('image_channel_close_unproven')
        self._socket_closed_ok = True

    async def _settle_and_close(self):
        self._shutting_down = True
        if self._lost_close_authority:
            _fail('image_channel_close_authority_lost')
        in_flight = [task for task in self._io_tasks if not task.done()]
        if in_flight and not self._socket_closed_ok:
            self._broken = True
            self._socket.shutdown(socket.SHUT_RDWR)  # wakes any reader or writer still waiting
            selector = isinstance(self._event_loop, asyncio.SelectorEventLoop)
            if selector and sys.platform != 'win32':
                # The descriptor must stay registered until shutdown has woken the real reader or
                # writer: closing it first would drop the kernel readiness event while the
                # selector's public sock_* future is still waiting.
                await self._await_settled(in_flight)
        if not self._socket_closed_ok:
            self._close_socket()
        # On Windows a shutdown alone may leave a WSARecv outstanding, and a successful
        # closesocket only starts its completion. The uncancelled tasks and their buffers are kept
        # until the public loop API reports them settled.
        if in_flight:
            await self._await_settled(in_flight)
        if any(io.cancelled() for io in self._io_tasks):
            self._io_unsettled = True
        if self._io_unsettled:
            _fail('image_channel_io_completion_unproven')
        for finished in self._io_tasks:
            # Collect each outcome so none goes unobserved; the error text is not exposed.
            with contextlib.suppress(BaseException):
                finished.result()
        self._is_closed = True
        del self._buffers[:]
        _UNSETTLED.discard(self)

    def _cleanup_unproven(self):
        self._broken = True
        _UNSETTLED.add(self)
        return ImageChannelCleanupError(self)

    async def aclose(self):
        self._require_own_loop()
        if self._is_closed:
            return
        if self._closer is None or self._closer.done():
            self._closer = asyncio.create_task(self._settle_and_close())
        # A cancelled caller keeps waiting for the shielded cleanup and is told only afterwards.
        interrupted = settled = False
        while not settled:
            try:
                await asyncio.shield(self._closer)
                settled = True
            except asyncio.CancelledError:
                interrupted = True
                if self._closer.done():
                    settled = True
                    try:
                        self._closer.result()
                    except BaseException:
                        raise self._cleanup_unproven() from None
            except BaseException:
                raise self._cleanup_unproven() from None
        if interrupted:
            raise asyncio.CancelledError

    async def __aenter__(self):
        self._require_own_loop()
        if self._is_closed or self._shutting_down:
            _fail('image_channel_closed')
        return self

    async def __aexit__(self, *_):
        await self.aclose()
