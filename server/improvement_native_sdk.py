"""One isolated worker's SDK 0.2.116 calls: the fixed preflight and at most one fresh transport.

Two authorizations stay outside this module: the guardian authorizes the native image, and the
host keeps the durable authorization. The private callback fired after the user frame is written
only proves delivery. It says nothing about the input being accepted, the provider accepting it,
which page was loaded, or whether anything was understood.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from improvement_image_channel import ImageMetadataChannel
from improvement_native_capture import NativeDebugInvocation
from improvement_native_protocol import (
    _ENV_FIXED,
    _ENV_OPTIONAL,
    _ENV_PATHS,
    _digest,
    _fields,
    _text,
    _tree,
)
from improvement_query_dispatch import validate_query_dispatch

# Image channels in the order a worker hands them over. A preflight worker owns the first two.
_CHANNEL_ORDER = ('adapter_version', 'auth_status', 'sdk_version', 'query')
_PREFLIGHT_CHANNELS = _CHANNEL_ORDER[:2]
# CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED, as the SDK spawn must request.
_CREATION_FLAGS = 0x08000006
_OUTPUT_CAP = 64 * 1024
_IMAGE_CAP = 512 * 1024 * 1024
_FRAME_CAP = 8 * 1024 * 1024
_SEMVER = r'[0-9]+\.[0-9]+\.[0-9]+'
_REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_PIN_KEYS = frozenset(
    (
        'version',
        'provider',
        'engine_id',
        'model',
        'reasoning',
        'cli_path',
        'cli_hash',
        'cli_version',
        'sdk_version',
        'profile_version',
        'profile_hash',
    )
)
# Arguments of the three fixed technical calls, after the pinned binary.
_FIXED_ARGS = {
    'adapter_version': ('--version',),
    'auth_status': ('auth', 'status', '--json'),
    'sdk_version': ('-v',),
}
# What NativeDebugInvocation is told each channel is for.
_CAPTURE_PURPOSE = {'query': 'sdk_query', 'sdk_version': 'sdk_version'}
# Options that would reuse an earlier conversation; a trial transport must start fresh.
_SESSION_REUSE = (
    'resume',
    'continue_conversation',
    'fork_session',
    'session_id',
    'session_store',
    'user',
)
_SPAWN_KWARGS = frozenset(('stdin', 'stdout', 'stderr', 'cwd', 'env', 'user'))

# Owners whose cleanup could not be proven. Keeping them referenced stops the garbage collector
# from finalizing processes and pipes that may still be live.
_UNPROVEN_CLEANUPS = set()
# The single owner currently holding the SDK module's patched `anyio`.
_ANYIO_HOLDER = None


class NativeSDKError(OSError):
    """The only error this module raises; its text never carries SDK, callback or input errors."""


class NativeSDKCleanupError(NativeSDKError):
    def __init__(self, owner):
        super().__init__('native_sdk_cleanup_unproven')
        self.owner = owner


def _canonical(value):
    _tree(value)
    text = json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False
    )
    return text.encode()


def _hash(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _copy(value):
    return json.loads(_canonical(value))


def _sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _hash_cli(path):
    """Hash the binary as it is on disk right now; comparing images is the guardian's job."""
    with Path(path).open('rb') as handle:
        opened = os.fstat(handle.fileno())
        if opened.st_size <= 0 or opened.st_size > _IMAGE_CAP:
            raise NativeSDKError('native_sdk_image_size_invalid')
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        finished = os.fstat(handle.fileno())
        identity = (opened.st_size, opened.st_mtime_ns, opened.st_ino)
        if identity != (finished.st_size, finished.st_mtime_ns, finished.st_ino):
            raise NativeSDKError('native_sdk_image_drift')
        return digest


def _environment(value):
    _tree(value)
    required = _ENV_PATHS | _ENV_FIXED.keys()
    shaped = (
        type(value) is dict
        and required <= value.keys()
        and value.keys() <= required | _ENV_OPTIONAL
    )
    if not shaped:
        raise ValueError('native_sdk_environment_invalid')
    for key, setting in value.items():
        _text(setting)
        if key in _ENV_FIXED and setting != _ENV_FIXED[key]:
            raise ValueError('native_sdk_environment_invalid')
    return dict(value)


def _pin(value):
    _tree(value)
    _fields(value, set(_PIN_KEYS))
    acceptable = (
        type(value['version']) is int
        and value['version'] == 1
        and value['provider'] == 'anthropic-cli'
        and value['engine_id'] == 'claude-sdk'
        and value['sdk_version'] == '0.2.116'
        and value['reasoning'] in _REASONING_LEVELS
    )
    if not acceptable:
        raise ValueError('native_sdk_pin_invalid')
    for key in value:
        if key != 'version':
            _text(value[key])
    _digest(value['cli_hash'])
    _digest(value['profile_hash'])
    from improvement_native_bootstrap import _absolute

    _absolute(value['cli_path'])
    if not re.fullmatch(_SEMVER, value['cli_version']):
        raise ValueError('native_sdk_pin_invalid')
    return dict(value)


class _OpenProcessOverride:
    """Stands in for the SDK module's `anyio`, replacing only `open_process`."""

    def __init__(self, wrapped, opener):
        self._original = wrapped
        self.open_process = opener

    def __getattr__(self, name):
        return getattr(self._original, name)


def _adoptable_worker(owner, worker_class):
    """True when `owner` is a live qualification worker in its adoption task on this loop."""
    return bool(
        type(owner) is worker_class
        and owner._qualification
        and owner._namespace in ('preflight', 'trial')
        and owner._started
        and not owner._closing
        and not owner._closed
        and not owner._failed
        and not owner._adopted
        and owner._runtime is None
        and not owner._runtime_owns_images
        and owner._adopt_task is asyncio.current_task()
        and owner._loop is asyncio.get_running_loop()
        and owner._environment_installed
    )


def _check_worker_resources(owner, packet, environment, purposes, private_class, binding_of):
    """Raise unless the worker's channels, sockets and image nonces match its startup packet."""
    private = owner._private
    kind = packet['kind']
    consistent = (
        kind == owner._namespace
        and dict(os.environ) == environment
        and not (kind == 'trial' and packet['qualification']['version'] != 2)
        and type(private) is private_class
        and not private.closed
        and private._role == 'worker'
        and private._binding == binding_of(packet)
        and owner._binding == private._binding
        and tuple(owner._channels) == purposes
        and len(owner._records) == 1 + len(purposes)
        and owner._cwd
        == (owner._scratch if kind == 'preflight' else packet['request']['receipt']['path'])
    )
    if not consistent:
        raise ValueError('qualification_worker_adoption_invalid')
    names = ('private', *purposes)
    channels = (private, *owner._channels.values())
    for record, name, channel in zip(owner._records, names, channels):
        held = (
            record['name'] == name
            and record['state'] == 'channel_owned'
            and not record['acquisition_unknown']
            and not record['close_succeeded']
            and not record['close_authority_lost']
            and record['channel'] is channel
            and record['socket'] is channel._socket
            and record['socket'].fileno() >= 0
        )
        if not held:
            raise ValueError('qualification_worker_adoption_invalid')
    for image, channel in zip(packet['images'], owner._channels.values()):
        bound = (
            channel._nonce == image['nonce']
            and channel._worker_pid == packet['worker_pid']
            and channel._worker_birth == packet['worker_birth']
        )
        if not bound:
            raise ValueError('qualification_worker_adoption_invalid')


def _parse_user_frame(data):
    """True when `data` is one JSON line of type "user"; anything malformed raises."""
    single_line = (
        type(data) is str
        and data.endswith('\n')
        and data.count('\n') == 1
        and len(data.encode()) <= _FRAME_CAP
    )
    if not single_line:
        raise NativeSDKError('native_sdk_frame_invalid')

    def unique_keys(pairs):
        mapping = {}
        for key, item in pairs:
            if key in mapping:
                raise NativeSDKError('native_sdk_frame_invalid')
            mapping[key] = item
        return mapping

    def no_constants(_):
        raise NativeSDKError('native_sdk_frame_invalid')

    frame = json.loads(data, object_pairs_hook=unique_keys, parse_constant=no_constants)
    _tree(frame)
    if type(frame) is not dict or type(frame.get('type')) is not str:
        raise NativeSDKError('native_sdk_frame_invalid')
    return frame['type'] == 'user'


async def _await_settled(owner, task):
    """Await `task`; a failure that left it finished is tolerated, an unfinished one re-raises."""
    try:
        await owner._settle(task)
    except Exception:
        if not task.done() or task.cancelled():
            raise


def _owned_transport_class(owner, sdk, effective, private_policy, on_user_write):
    """Subclass of the SDK transport whose every process, stream and write this owner tracks."""

    class NativeSDKTransport(sdk.SubprocessCLITransport):
        def __init__(self):
            super().__init__(prompt='', options=effective)
            self._native_entry = None
            self._native_user = False
            self._native_io = []
            self._held_lock = asyncio.Lock()
            self._held_closer = None
            self._held_closed = False
            self._held_version_ok = False
            self._held_failed = False
            self._held_sdk_refs = []
            self._held_iterators = []
            self._held_originals = None

        def _io(self, coroutine):
            task = owner._task(coroutine)
            self._native_io.append(task)
            return task

        async def _handle_stderr(self):
            # Closing the SDK cancels its own wrapper task around this reader. The real stream
            # reader stays alive until close wakes it and its completion is proven.
            await asyncio.shield(self._io(super()._handle_stderr()))

        def read_messages(self):
            return self._held_messages()

        async def _held_messages(self):
            iterator = sdk.SubprocessCLITransport._read_messages_impl(self)
            self._held_iterators.append(iterator)
            try:
                while True:
                    step = self._io(anext(iterator))
                    try:
                        message = await asyncio.shield(step)
                    except StopAsyncIteration:
                        return
                    # From here the consumer owns this message. Leaving finished tasks around
                    # would keep every plaintext message alive for the whole call and past close.
                    if step.cancelled() or not step.done() or step.exception() is not None:
                        raise NativeSDKError('native_sdk_read_completion_unknown')
                    self._native_io.remove(step)
                    owner._tasks.remove(step)
                    yield message
            except BaseException as error:
                self._held_failed = True
                await self.close()
                if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
                    raise
                raise NativeSDKError('native_sdk_read_failed') from None

        async def _check_claude_version(self):
            if self._held_version_ok:
                return
            owner._version(await owner._fixed('sdk_version'))
            self._held_version_ok = True

        async def _held_open(self, argv, **kwargs):
            if not self._held_version_ok or self._native_entry is not None:
                raise NativeSDKError('native_sdk_query_refused')
            spawn_env = {
                **owner._environment,
                'CLAUDE_CODE_ENTRYPOINT': 'sdk-py',
                'CLAUDE_AGENT_SDK_VERSION': owner._pin['sdk_version'],
                'PWD': owner._cwd,
            }
            permitted = (
                type(argv) is list
                and type(kwargs.get('env')) is dict
                and kwargs['env'] == spawn_env
                and kwargs.get('cwd') == owner._cwd
                and kwargs.get('user') is None
                and set(kwargs) == _SPAWN_KWARGS
                and kwargs['stdin'] == subprocess.PIPE
                and kwargs['stdout'] == subprocess.PIPE
                and kwargs['stderr'] in (None, subprocess.PIPE)
            )
            if not permitted:
                raise NativeSDKError('native_sdk_spawn_options_refused')
            # The builder's output is checked here too, before the raw Create hook goes in.
            validate_query_dispatch(
                argv,
                command_line=subprocess.list2cmdline(argv),
                executable=None,
                cwd=owner._cwd,
                creationflags=_CREATION_FLAGS,
                expected=private_policy,
            )
            self._native_entry = owner._capture(
                'query', argv, spawn_env, query_policy=private_policy
            )
            capture = self._native_entry['capture']
            await capture.__aenter__()
            self._native_entry['entered'] = True
            return await capture.open_process(argv, **kwargs)

        def _same_handles(self, process, raw_stdin, stream):
            return (
                self._process is process
                and process is self._native_entry['capture'].process
                and self._stdin_stream is stream
                and process.stdin is raw_stdin
                and stream.transport_stream is raw_stdin
            )

        async def _held_connect(self):
            isolated = (
                os.name == 'nt' and sys.flags.isolated and dict(os.environ) == owner._environment
            )
            if not isolated:
                raise NativeSDKError('native_sdk_isolated_environment_required')
            await self._check_claude_version()
            owner._install(sdk, self._held_open)
            try:
                await super().connect()
            except BaseException:
                # The proxy stays ours until the failed capture has fully drained, so a peer's
                # patch is never the one put back.
                await self.close()
                raise
            finally:
                owner._restore()
            attested = (
                self._held_version_ok
                and self._native_entry is not None
                and self._process is self._native_entry['capture'].process
            )
            if not attested:
                raise NativeSDKError('native_sdk_connect_unattested')
            stdin = self._stdin_stream
            if stdin is None or stdin.transport_stream is not self._process.stdin:
                raise NativeSDKError('native_sdk_stdin_unattested')
            self._held_originals = (
                self._process,
                self._process.stdin,
                stdin,
                self._stdout_stream,
                self._stderr_stream,
                self._stderr_task,
            )

        async def connect(self):
            if self._held_closed or self._held_failed or self._process is not None:
                raise NativeSDKError('native_sdk_connect_refused')
            try:
                await self._held_connect()
            except BaseException as error:
                self._held_failed = True
                await self.close()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise NativeSDKError('native_sdk_connect_failed') from None

        async def _held_write(self, data):
            if self._held_failed or self._held_closed:
                raise NativeSDKError('native_sdk_write_refused')
            from_user = owner._user_frame(data)
            if from_user and self._native_user:
                raise NativeSDKError('native_sdk_single_user_required')
            if self._held_originals is None:
                raise NativeSDKError('native_sdk_write_unbound')
            process, raw_stdin, stream = self._held_originals[:3]
            if not self._same_handles(process, raw_stdin, stream):
                raise NativeSDKError('native_sdk_write_identity_changed')
            await asyncio.shield(self._io(super().write(data)))
            if not from_user:
                return
            if not self._same_handles(process, raw_stdin, stream):
                raise NativeSDKError('native_sdk_write_identity_changed')
            self._native_user = True
            await on_user_write(
                data,
                process=process,
                stdin=raw_stdin,
                creation=_copy(self._native_entry['creation']),
                dispatch_nonce=owner._channels['query']._nonce,
                dispatch_hash=_hash(self._native_entry['dispatch']),
            )

        async def write(self, data):
            try:
                async with self._held_lock:
                    await self._held_write(data)
            except BaseException as error:
                self._held_failed = True
                await self.close()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise NativeSDKError('native_sdk_write_failed') from None

        def _put_back_originals(self):
            # A substituted SDK field gives no right to close the object put there; only the
            # references this transport owns are restored.
            process, raw_stdin, stream, stdout, stderr, stderr_task = self._held_originals
            self._process = process
            self._stdin_stream = stream
            self._stdout_stream = stdout
            self._stderr_stream = stderr
            self._stderr_task = stderr_task
            if process.stdin is not raw_stdin:
                # The real anyio Process.stdin is read only. If this cannot be restored the
                # native owner is kept for the enclosing process drain instead of closing an
                # unrelated stream. Mutable test doubles do get restored.
                process.stdin = raw_stdin
            if stream.transport_stream is not raw_stdin:
                stream.transport_stream = raw_stdin

        async def _held_close(self):
            async with self._held_lock:
                if self._held_originals is not None:
                    self._put_back_originals()
                self._held_sdk_refs.append(
                    (
                        self._process,
                        self._stdin_stream,
                        self._stdout_stream,
                        self._stderr_stream,
                        self._stderr_task,
                    )
                )
                if self._held_failed and self._native_entry is not None:
                    # An interrupted send is woken only by the real native and pipe drain, which
                    # must happen before the SDK close waits on the original write lock.
                    await owner._close_entry(self._native_entry)
                await super().close()
                if self._native_entry is not None:
                    await owner._close_entry(self._native_entry)
                for task in self._native_io:
                    await _await_settled(owner, task)
                for iterator in self._held_iterators:
                    await owner._settle(owner._task(iterator.aclose()))
                for refs in self._held_sdk_refs:
                    reader = refs[-1]
                    if reader is not None and not reader.done():
                        raise NativeSDKError('native_sdk_stderr_unsettled')
                self._held_closed = True

        async def close(self):
            if self._held_closed:
                return
            if self._held_closer is None or self._held_closer.done():
                self._held_closer = owner._task(self._held_close())
            await owner._shield(self._held_closer)

    return NativeSDKTransport


class NativeInvocationSet:
    """Owns the fresh preflight and at most one fresh SDK transport inside one worker.

    Once construction succeeds the caller has handed over every image channel; startup and
    source qualification have already bound them to the held worker. Nothing here creates a
    client, resumes a session or sends model input.
    """

    def __init__(self, pin, *, image_channels, emit_dispatch, environment, cwd, source_policy_hash):
        checked_environment = _environment(environment)
        self._initialize(
            pin,
            image_channels=image_channels,
            emit_dispatch=emit_dispatch,
            environment=checked_environment,
            cwd=cwd,
            source_policy_hash=source_policy_hash,
        )

    @classmethod
    def from_qualification_worker(cls, owner):
        from improvement_native_worker import NativeWorkerSessionV2
        from improvement_private_channel import PrivateWorkerChannelV2
        from improvement_qualification_protocol import validate_startup3, worker_binding3
        from improvement_qualification_environment import validate_dummy_environment

        if cls is not NativeInvocationSet or not _adoptable_worker(owner, NativeWorkerSessionV2):
            raise TypeError('active_qualification_worker_required')
        packet = validate_startup3(owner._packet)
        environment = validate_dummy_environment(packet['environment'])
        purposes = _PREFLIGHT_CHANNELS if packet['kind'] == 'preflight' else _CHANNEL_ORDER
        _check_worker_resources(
            owner, packet, environment, purposes, PrivateWorkerChannelV2, worker_binding3
        )
        config_pin = packet['request']['config_pin']
        adopted = cls.__new__(cls)
        adopted._initialize(
            config_pin,
            image_channels=owner._channels,
            emit_dispatch=owner._emit_dispatch,
            environment=environment,
            cwd=owner._cwd,
            source_policy_hash=config_pin['profile_hash'],
        )
        adopted._qualification_owner = owner
        return adopted

    def _initialize(
        self, pin, *, image_channels, emit_dispatch, environment, cwd, source_policy_hash
    ):
        from improvement_native_bootstrap import _absolute

        self._pin = _pin(pin)
        self._environment = dict(environment)
        _absolute(cwd)
        _digest(source_policy_hash)
        if not inspect.iscoroutinefunction(emit_dispatch):
            raise TypeError('native_sdk_dispatch_callback_invalid')
        self._check_channels(image_channels)
        self._channels = dict(image_channels)
        self._emit = emit_dispatch
        self._cwd = cwd
        self._source_hash = source_policy_hash
        self._used = set()
        self._entries = []
        self._tasks = []
        self._output_buffers = []
        self._runtime = None
        self._transport = None
        self._cleanup_task = None
        self._preflight_started = False
        self._closing = False
        self._closed = False
        self._poisoned = False
        self._anyio_saved = None
        self._anyio_proxy = None
        self._anyio_module = None
        self._anyio_lost = False
        self._real_open_process = None

    @staticmethod
    def _check_channels(image_channels):
        well_keyed = (
            type(image_channels) is dict
            and all(type(key) is str for key in image_channels)
            and tuple(image_channels) in (_CHANNEL_ORDER, _PREFLIGHT_CHANNELS)
        )
        if not well_keyed:
            raise ValueError('native_sdk_channels_invalid')
        seen_nonces = set()
        bound_worker = None
        for channel in image_channels.values():
            usable = (
                type(channel) is ImageMetadataChannel
                and channel._role == 'worker'
                and not channel.closed
            )
            if not usable:
                raise ValueError('native_sdk_channels_invalid')
            _digest(channel._nonce)
            worker = (channel._worker_pid, channel._worker_birth)
            if channel._nonce in seen_nonces:
                raise ValueError('native_sdk_channels_invalid')
            if bound_worker is not None and bound_worker != worker:
                raise ValueError('native_sdk_channels_invalid')
            seen_nonces.add(channel._nonce)
            bound_worker = worker

    @property
    def closed(self):
        return self._closed

    @property
    def captures(self):
        return tuple(entry['capture'] for entry in self._entries)

    def _sdk(self):
        from claude_agent_sdk._internal.transport import subprocess_cli
        from claude_agent_sdk import __version__ as installed

        if installed != self._pin['sdk_version']:
            raise NativeSDKError('native_sdk_version_drift')
        return subprocess_cli

    def _task(self, coroutine):
        created = asyncio.create_task(coroutine)
        self._tasks.append(created)
        return created

    async def _settle(self, task, timeout=8):
        finished, _pending = await asyncio.wait((task,), timeout=timeout)
        if task in finished and not task.cancelled():
            return task.result()
        raise NativeSDKError('native_sdk_task_unproven')

    def _dispatch_record(self, purpose, argv, environment, args, query_policy):
        """The argument-consistency evidence for one observed native Create call."""
        command_line, creation_flags, cwd = args[1], args[5], args[7]
        if purpose == 'query':
            consistency = validate_query_dispatch(
                argv,
                command_line=command_line,
                executable=args[0],
                cwd=cwd,
                creationflags=creation_flags,
                expected=query_policy,
            )
        else:
            consistency = {
                'version': 1,
                'argv_hash': _hash(argv),
                'command_line_hash': _sha256_text(command_line),
                'cwd_hash': _sha256_text(self._cwd),
                'creationflags': creation_flags,
            }
        return {
            'version': 1,
            'purpose': purpose,
            'basis': 'native_argument_consistency',
            'argument_consistency': consistency,
            'environment_hash': _hash(environment),
            'source_policy_hash': self._source_hash,
        }

    def _capture(self, purpose, argv, environment, *, query_policy=None):
        refused = (
            self._closing
            or self._poisoned
            or purpose in self._used
            or purpose not in self._channels
        )
        if refused:
            raise NativeSDKError('native_sdk_invocation_refused')
        self._used.add(purpose)
        argv = list(argv)
        environment = dict(environment)
        entry = {
            'purpose': purpose,
            'entered': False,
            'closed': False,
            'creation': None,
            'dispatch': None,
            'capture': None,
            'argv': argv,
            'environment': environment,
            'output_tasks': [],
        }

        def validate(args):
            matches = (
                len(args) == 9
                and args[0] is None
                and type(args[1]) is str
                and args[1] == subprocess.list2cmdline(argv)
                and type(args[5]) is int
                and args[5] == _CREATION_FLAGS
                and type(args[6]) is dict
                and args[6] == environment
                and args[7] == self._cwd
            )
            if not matches:
                return False
            entry['dispatch'] = self._dispatch_record(
                purpose, argv, environment, args, query_policy
            )
            return True

        async def image_ack(frame):
            if entry['dispatch'] is None:
                raise NativeSDKError('native_sdk_dispatch_missing')
            entry['creation'] = _copy(frame)
            observed = {
                'type': 'dispatch_observed',
                'purpose': purpose,
                'nonce': self._channels[purpose]._nonce,
                'native_pid': frame['native_pid'],
                'native_birth': frame['native_birth'],
                'dispatch_hash': _hash(entry['dispatch']),
                'dispatch': _copy(entry['dispatch']),
            }
            await self._emit(observed)
            return await self._channels[purpose].exchange(frame)

        sdk = self._sdk()
        if self._real_open_process is None:
            if _ANYIO_HOLDER is not None:
                raise NativeSDKError('native_sdk_patch_busy')
            self._real_open_process = sdk.anyio.open_process
        entry['capture'] = NativeDebugInvocation(
            self._real_open_process,
            purpose=_CAPTURE_PURPOSE.get(purpose, 'isolated_preflight'),
            nonce=self._channels[purpose]._nonce,
            validate_create=validate,
            image_ack=image_ack,
        )
        self._entries.append(entry)
        return entry

    async def _read(self, stream, buffer):
        if stream is None:
            raise NativeSDKError('native_sdk_output_missing')
        sdk = self._sdk()
        while True:
            try:
                chunk = await stream.receive(65536)
            except sdk.anyio.EndOfStream:
                return bytes(buffer)
            if type(chunk) is not bytes or not chunk or len(buffer) + len(chunk) > _OUTPUT_CAP:
                raise NativeSDKError('native_sdk_output_invalid')
            buffer.extend(chunk)

    async def _close_entry(self, entry):
        if entry['entered'] and not entry['closed']:
            await entry['capture'].aclose()
            entry['closed'] = True
        # A read that failed has still finished; a cancelled or still pending raw operation has
        # not proven completion, so it stays owned and the error propagates.
        for task in entry['output_tasks']:
            await _await_settled(self, task)

    async def _run_fixed(self, entry, argv, purpose):
        capture = entry['capture']
        await capture.__aenter__()
        entry['entered'] = True
        process = await capture.open_process(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self._cwd,
            env=dict(self._environment),
        )
        stdout_buffer, stderr_buffer = bytearray(), bytearray()
        self._output_buffers.extend((stdout_buffer, stderr_buffer))
        readers = [
            self._task(self._read(process.stdout, stdout_buffer)),
            self._task(self._read(process.stderr, stderr_buffer)),
        ]
        entry['output_tasks'].extend(readers)
        exit_wait = self._task(process.wait())

        async def gather_all():
            return await asyncio.gather(*readers, exit_wait)

        limit = 2 if purpose == 'sdk_version' else 15
        outcome = await self._settle(self._task(gather_all()), limit)
        if outcome[2] != 0:
            raise NativeSDKError('native_sdk_preflight_exit')
        return outcome[0]

    async def _fixed(self, purpose):
        argv = [self._pin['cli_path'], *_FIXED_ARGS[purpose]]
        entry = self._capture(purpose, argv, self._environment)
        try:
            return await self._run_fixed(entry, argv, purpose)
        finally:
            await self._close_entry(entry)

    async def _technical_preflight(self, managed_policy):
        cli_hash = _hash_cli(self._pin['cli_path'])
        if cli_hash != self._pin['cli_hash']:
            raise NativeSDKError('native_sdk_image_drift')
        cli_version = self._version(await self._fixed('adapter_version'))
        status = json.loads((await self._fixed('auth_status')).decode('utf-8'))
        if type(status) is not dict:
            raise NativeSDKError('native_sdk_auth_invalid')
        auth = {
            'logged_in': status.get('loggedIn') is True,
            'method': status.get('authMethod'),
            'provider': status.get('apiProvider'),
            'plan': status.get('subscriptionType'),
        }
        for field in ('method', 'provider', 'plan'):
            if auth[field] is not None:
                _text(auth[field], 128)
        self._runtime = {
            'platform': sys.platform,
            'cli_hash': cli_hash,
            'sdk_version': self._pin['sdk_version'],
            'profile_hash': self._pin['profile_hash'],
            'managed_policy': managed_policy,
            'cli_version': cli_version,
            'auth': auth,
        }
        return _copy(self._runtime)

    async def preflight(self, *, managed_policy):
        allowed = (
            not self._preflight_started
            and not self._closing
            and type(managed_policy) is str
            and managed_policy in ('absent', 'present', 'unknown')
        )
        if not allowed:
            raise NativeSDKError('native_sdk_preflight_refused')
        self._preflight_started = True
        try:
            return await self._technical_preflight(managed_policy)
        except asyncio.CancelledError:
            self._poisoned = True
            await self.aclose()
            raise
        except BaseException:
            self._poisoned = True
            await self.aclose()
            raise NativeSDKError('native_sdk_preflight_failed') from None

    def _version(self, data):
        found = re.match(rb'([0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)', data)
        version = found[1].decode('ascii') if found is not None else None
        if version is None or version != self._pin['cli_version']:
            raise NativeSDKError('native_sdk_cli_version_drift')
        return version

    def _check_query_policy(self, query_policy):
        private_policy = _copy(query_policy)
        pinned = (
            ('cli_path', self._pin['cli_path']),
            ('model', self._pin['model']),
            ('reasoning', self._pin['reasoning']),
            ('cwd', self._cwd),
        )
        for field, expected in pinned:
            if private_policy.get(field) != expected:
                raise NativeSDKError('native_sdk_query_pin_drift')
        return private_policy

    def transport(self, options, *, query_policy, on_user_write):
        ready = (
            self._runtime is not None
            and self._transport is None
            and not self._closing
            and not self._poisoned
            and tuple(self._channels) == _CHANNEL_ORDER
        )
        if not ready:
            raise NativeSDKError('native_sdk_transport_refused')
        if not inspect.iscoroutinefunction(on_user_write):
            raise TypeError('native_sdk_write_callback_invalid')
        sdk = self._sdk()
        from claude_agent_sdk import ClaudeAgentOptions

        if type(options) is not ClaudeAgentOptions:
            raise TypeError('native_sdk_options_invalid')
        if any(getattr(options, name, None) for name in _SESSION_REUSE):
            raise NativeSDKError('native_sdk_fresh_session_required')
        matches_pin = (
            str(options.cli_path) == self._pin['cli_path']
            and str(options.cwd) == self._cwd
            and dict(options.env) == self._environment
        )
        if not matches_pin:
            raise NativeSDKError('native_sdk_options_drift')
        private_policy = self._check_query_policy(query_policy)
        effective = replace(options, permission_prompt_tool_name='stdio')
        transport_class = _owned_transport_class(
            self, sdk, effective, private_policy, on_user_write
        )
        created = transport_class()
        # A malformed command from the real SDK fails here, before anything is created.
        argv = created._build_command()
        validate_query_dispatch(
            argv,
            command_line=subprocess.list2cmdline(argv),
            executable=None,
            cwd=self._cwd,
            creationflags=_CREATION_FLAGS,
            expected=private_policy,
        )
        self._transport = created
        return created

    @staticmethod
    def _user_frame(data):
        return _parse_user_frame(data)

    def _install(self, sdk, opener):
        global _ANYIO_HOLDER
        if _ANYIO_HOLDER is not None or self._anyio_proxy is not None:
            raise NativeSDKError('native_sdk_patch_busy')
        self._anyio_module = sdk
        self._anyio_saved = sdk.anyio
        self._anyio_proxy = _OpenProcessOverride(sdk.anyio, opener)
        sdk.anyio = self._anyio_proxy
        _ANYIO_HOLDER = self

    def _restore(self):
        global _ANYIO_HOLDER
        proxy = self._anyio_proxy
        if proxy is None:
            return
        if _ANYIO_HOLDER is not self or self._anyio_module.anyio is not proxy:
            self._anyio_lost = True
            raise NativeSDKError('native_sdk_patch_ownership_lost')
        self._anyio_module.anyio = self._anyio_saved
        self._anyio_proxy = None
        _ANYIO_HOLDER = None

    async def _shield(self, task):
        interrupted = False
        while True:
            try:
                finished, _pending = await asyncio.wait((task,), timeout=20)
                if task not in finished or task.cancelled():
                    raise NativeSDKError('native_sdk_cleanup_task_unproven')
                task.result()
            except asyncio.CancelledError:
                interrupted = True
                continue
            except BaseException:
                _UNPROVEN_CLEANUPS.add(self)
                raise NativeSDKCleanupError(self) from None
            break
        if interrupted:
            raise asyncio.CancelledError

    async def _cleanup(self):
        self._closing = True
        if self._transport is not None:
            await self._transport.close()
        for entry in reversed(self._entries):
            await self._close_entry(entry)
        for channel in self._channels.values():
            await channel.aclose()
        for task in self._tasks:
            if task is self._cleanup_task or task is asyncio.current_task():
                continue
            if not task.done():
                await self._settle(task)
            if task.cancelled():
                raise NativeSDKError('native_sdk_task_completion_unknown')
        if self._anyio_lost:
            raise NativeSDKError('native_sdk_patch_ownership_lost')
        self._restore()
        self._closed = True
        _UNPROVEN_CLEANUPS.discard(self)

    async def aclose(self):
        if self._closed:
            return
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup())
        await self._shield(self._cleanup_task)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()
