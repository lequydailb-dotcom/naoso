"""Host side of the native worker IPC, shared by real Trial and operation adapters.

Two transports live here.

V1 (`execute_worker`) starts the worker script as a child process, puts it into a WorkerGroup that
owns its whole process tree, then speaks line-delimited JSON over stdin/stdout.

V2 (`GuardianSessionV2`, `execute_worker_v2`, `execute_worker_qualification`) runs a fixed guardian
process that launches the worker itself and reports every image load. The host only duplicates the
handles the guardian offers, checks them against the declared manifests, and lets an engine image
load only after a durable decision was written. No caller enables V2 until it is fully qualified.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import time
from collections import deque
from contextlib import aclosing
from pathlib import Path

import winproc
from improvement_cases import _fields
from improvement_claude import _settled_owned
from improvement_sandbox import _bytes_hash, _private_directory, worker_environment
from improvement_store import _json

# Windows CreateProcess flags.
_CREATE_SUSPENDED = 0x4
_CREATE_NO_WINDOW = 0x08000000

_V1_LINE_LIMIT = 8 * 1024 * 1024
_V1_TARGETS = {
    'trial': ('improvement_worker.py', ('trial_id', 'attempt', 'input_hash')),
    'operation': (
        'improvement_operation_worker.py',
        ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
    ),
}


async def _owned(coroutine):
    """Run one task to its end even if we are cancelled meanwhile.

    Returns (its result or the exception it raised, the cancellation that arrived meanwhile)."""
    task = asyncio.create_task(coroutine)
    outcome, interruption = await _settled_owned(asyncio.gather(task, return_exceptions=True))
    return outcome[0], interruption


def _fence_pair(executions_root, lifetimes_root, brain_id, subject, attempt):
    """The two lock files that fence one execution: one per brain, one per subject attempt."""
    brain_lock = _bytes_hash(brain_id.encode()) + '.lock'
    attempt_lock = _bytes_hash(f'{subject}:{attempt}'.encode()) + '.lock'
    return (
        Path(executions_root) / '.executions' / brain_lock,
        Path(lifetimes_root) / '.lifetimes' / attempt_lock,
    )


def _workspace_fences(kind_namespace, workspace_root, receipt, brain_id):
    root = Path(workspace_root)
    # Operations share the execution lock of the trials folder next to them.
    executions_root = root if kind_namespace == 'trial' else root.parent / 'trials'
    subject = receipt['trial_id' if kind_namespace == 'trial' else 'operation_id']
    return _fence_pair(executions_root, root, brain_id, subject, receipt['attempt'])


def _v1_header_ok(packet, expected_sequence):
    if not isinstance(packet, dict):
        return False
    number, version = packet.get('sequence'), packet.get('version')
    return (
        type(number) is int
        and number == expected_sequence
        and type(version) is int
        and version == 1
    )


def _v1_packet_fields(kind_namespace):
    """Fields each v1 packet type carries on top of version, sequence, type and the identity."""
    table = {
        'worker_ready': {'capability_hash'},
        'engine_start_requested': set(),
        'engine_event': {'event'},
        'worker_complete': {'tool_denials'},
    }
    if kind_namespace == 'trial':
        table['fixture_event'] = {'event'}
        table['worker_complete'] = {'tool_denials', 'fixture_events'}
    return table


async def execute_worker(
    kind_namespace, request, receipt, *, config_pin, workspace_root, brain_id, before_engine_start
):
    from improvement_worker import WorkerGroup, WorkerGroupCleanupError, process_flags

    if kind_namespace not in _V1_TARGETS:
        raise ValueError('unsupported_native_worker_namespace')
    if not callable(before_engine_start):
        raise ValueError('native_start_boundary_unbound')
    worker_file, identity_keys = _V1_TARGETS[kind_namespace]
    prefix = kind_namespace + '_'
    deadline_at = request['deadline_at']
    bad_packet = f'invalid_{kind_namespace}_worker_packet'
    workdir = Path(receipt['path'])
    await asyncio.to_thread(_private_directory, workdir / 'tmp')
    environment = worker_environment(workdir)
    identity = {key: receipt[key] for key in identity_keys}
    process = group = stderr_pump = None

    async def send(packet: dict) -> None:
        line = _json(packet).encode('utf-8') + b'\n'

        def push():
            process.stdin.write(line)
            process.stdin.flush()

        await asyncio.to_thread(push)

    async def swallow_stderr():
        # Read it only so the pipe never fills up and blocks the child; it is never reported.
        chunk = b'?'
        while chunk:
            chunk = await asyncio.to_thread(process.stderr.read, 4096)

    async def shut_down():
        if group is not None:
            # A failed drain check keeps the real job handle. This finally task must stay alive:
            # if the error escaped, the Runner would wipe plaintext and drop its brain lock while
            # child processes might still be reading those bytes. Only cleanup is retried here,
            # never inference.
            group_closed = False
            while not group_closed:
                try:
                    await asyncio.to_thread(group.close)
                    group_closed = True
                except WorkerGroupCleanupError:
                    await asyncio.sleep(0.05)
        elif process and process.poll() is None:
            # Never adopted by a group: take its whole tree down by hand.
            await asyncio.to_thread(winproc.kill_tree, process.pid)
        if process is not None:
            # One polite wait, then a hard kill and a last wait whose timeout is allowed to escape.
            for last_try in (False, True):
                try:
                    await asyncio.to_thread(process.wait, timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    if last_try:
                        raise
                    process.kill()
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
        if stderr_pump is not None:
            await asyncio.gather(stderr_pump, return_exceptions=True)

    try:
        async with asyncio.timeout(max(0.0, deadline_at - time.time())):
            on_windows = sys.platform == 'win32'
            command = [
                sys.executable,
                '-I',
                '-X',
                'utf8',
                str(Path(__file__).with_name(worker_file)),
            ]
            started, spawn_cancel = await _owned(
                asyncio.to_thread(
                    subprocess.Popen,
                    command,
                    cwd=receipt['path'],
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=not on_windows,
                    creationflags=process_flags() | (_CREATE_SUSPENDED if on_windows else 0),
                )
            )
            if isinstance(started, BaseException):
                raise started
            process = started
            # The child waits on its first stdin line until its whole lifetime is owned by the group.
            fences = _workspace_fences(kind_namespace, workspace_root, receipt, brain_id)
            adopted, adopt_cancel = await _owned(
                asyncio.to_thread(
                    WorkerGroup, process.pid, recovery_fences=fences, suspended=on_windows
                )
            )
            if isinstance(adopted, BaseException):
                raise adopted
            group = adopted
            for interruption in (adopt_cancel, spawn_cancel):
                if interruption is not None:
                    raise interruption
            stderr_pump = asyncio.create_task(swallow_stderr())
            await send(
                dict(
                    version=1,
                    config_pin=config_pin,
                    workspace_root=str(workspace_root),
                    receipt=receipt,
                    capability_hash=request['capability_hash'],
                )
            )
            allowed_fields = _v1_packet_fields(kind_namespace)
            expected, phase = 0, 'starting'
            while True:
                line = await asyncio.to_thread(process.stdout.readline, _V1_LINE_LIMIT + 1)
                if not line or len(line) > _V1_LINE_LIMIT or not line.endswith(b'\n'):
                    raise ValueError(prefix + 'worker_protocol_incomplete')
                packet = json.loads(line)
                expected += 1
                if not _v1_header_ok(packet, expected):
                    raise ValueError(bad_packet)
                kind = packet.get('type')
                if kind == 'worker_error':
                    _fields(packet, {'version', 'sequence', 'type', 'reason', 'error_type'})
                    yield packet
                    raise RuntimeError(prefix + 'worker_failed')
                if kind not in allowed_fields:
                    raise ValueError(bad_packet)
                _fields(packet, {'version', 'sequence', 'type', *identity, *allowed_fields[kind]})
                if _json({key: packet[key] for key in identity}) != _json(identity):
                    raise ValueError(prefix + 'worker_identity_drift')
                if kind == 'worker_ready':
                    if phase != 'starting':
                        raise ValueError(prefix + 'capability_drift')
                    if packet['capability_hash'] != request['capability_hash']:
                        raise ValueError(prefix + 'capability_drift')
                    phase = 'ready'
                elif kind == 'engine_start_requested':
                    if phase != 'ready':
                        raise ValueError(prefix + 'worker_start_repeated')
                    await before_engine_start()
                    await send({'type': 'engine_start_ack', **identity})
                    phase = 'running'
                elif phase != 'running':
                    raise ValueError(prefix + 'worker_event_before_start')
                yield packet
                if kind == 'worker_complete':
                    break
            if await asyncio.to_thread(process.wait, timeout=5) != 0:
                raise RuntimeError(prefix + 'worker_failed')
    finally:
        failure, interruption = await _owned(shut_down())
        if isinstance(failure, BaseException):
            raise failure
        if interruption is not None:
            raise interruption


# V2. Nothing enables it yet: no caller or qualification turns it on.

# Owners whose native cleanup is not proven; kept reachable so they are never garbage collected.
_HOST_V2_RETAINED = set()
_HOST_NATIVE_API = None
_V2_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
_STARTUP_PURPOSES = ('adapter_version', 'auth_status')
_INVALID = 'invalid_host_guardian_v2'
_HEX64 = re.compile('[0-9a-f]{64}')
_HEX32 = re.compile('[0-9a-f]{32}')
_PIN_KEYS = ('sha256', 'volume_serial_64', 'file_id_128')
_DISPATCH_KEYS = ('nonce', 'native_pid', 'native_birth', 'dispatch_hash')
_ENVELOPE_KEYS = ('version', 'sequence', 'launch_nonce', 'worker_pid', 'worker_birth')
_CONTROL_LIMIT = 65536

# Access masks the guardian must offer: SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION for the
# worker process, GENERIC_WRITE for its stdin and GENERIC_READ for stdout and stderr.
_PROCESS_ACCESS = 0x101000
_STDIO_ACCESS = {'stdin': 0x40000000, 'stdout': 0x80000000, 'stderr': 0x80000000}
_INVALID_HANDLE = (1 << 64) - 1

_COMPARISON_FIELDS = frozenset(
    {
        'matches',
        'selected',
        'actual',
        'proof_basis',
        'metadata_mutation_exclusion',
        'debug_event_origin',
        'loaded_image_identity',
        'comprehension',
    }
)
# Claims the guardian cannot prove yet; it must say "unknown" for each of them.
_UNPROVEN_CLAIMS = (
    'metadata_mutation_exclusion',
    'debug_event_origin',
    'loaded_image_identity',
    'comprehension',
)
_FILE_IDENTITY_FIELDS = frozenset({'volume_serial_64', 'file_id_128', 'sha256', 'size'})
_MAX_IMAGE_BYTES = 512 * 1024 * 1024

_CONTROL2_BASE = frozenset(
    {'version', 'type', 'sequence', 'launch_nonce', 'worker_pid', 'worker_birth'}
)
_CONTROL2_EXTRAS = {
    'launch_offer': frozenset(
        {
            'worker_tid',
            'worker_thread_birth',
            'process',
            'stdio',
            'images',
            'root_image',
            'bootstrap_count',
        }
    ),
    'stdio_sealed': frozenset({'all_data_pipes_closed'}),
    'image_observed': frozenset(
        {
            'purpose',
            'nonce',
            'native_pid',
            'native_birth',
            'native_tid',
            'native_thread_birth',
            'comparison',
            'source_worker_incarnation_verified',
            'exact_outer_job',
            'association_basis',
            'observation_hash',
        }
    ),
    'drained': frozenset({'root_terminal', 'debug_exit', 'job_active', 'guards_closed', 'reason'}),
}
_DRAIN_REASONS = ('completed', 'host_stop', 'image_denied', 'cancelled', 'refused')


class GuardianSessionV2Error(OSError):
    def __init__(self, owner: GuardianSessionV2 | None = None) -> None:
        super().__init__('host_guardian_v2_unproven')
        self.owner = owner


class GuardianSessionV2CleanupError(GuardianSessionV2Error):
    pass


class _HostCloseRejected(OSError):
    """Raised only when the native CloseHandle really returned FALSE; only then may a close be retried."""


def _invalid():
    return ValueError(_INVALID)


def _v2_fields(value: object, fields) -> None:
    """`value` must be a plain dict with string keys and exactly the keys in `fields`."""
    exact = type(value) is dict and all(type(key) is str for key in value)
    if not exact or set(value) != set(fields):
        raise _invalid()


def _v2_uint(value: object, bits: int = 64) -> bool:
    return type(value) is int and 0 < value < 2**bits


def _v2_digest(value: object) -> None:
    if type(value) is not str or _HEX64.fullmatch(value) is None:
        raise _invalid()


def _control_json(value: object) -> bytes:
    """Canonical bytes of the control channel: sorted keys, no spaces, ASCII only, no NaN."""
    text = json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False
    )
    return text.encode('ascii')


def _json_clone(value):
    """A deep copy through JSON, so a caller never holds a reference into our state."""
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _matches_pin(comparison, pin):
    if comparison['matches'] is not True:
        return False
    return all(comparison['actual'][key] == pin[key] for key in _PIN_KEYS)


def _check_file_identity(item):
    _v2_fields(item, _FILE_IDENTITY_FIELDS)
    _v2_digest(item['sha256'])
    file_id, size = item['file_id_128'], item['size']
    if not _v2_uint(item['volume_serial_64']):
        raise _invalid()
    if type(file_id) is not str or _HEX32.fullmatch(file_id) is None:
        raise _invalid()
    if type(size) is not int or not 0 < size <= _MAX_IMAGE_BYTES:
        raise _invalid()


def _check_comparison(value):
    _v2_fields(value, _COMPARISON_FIELDS)
    if type(value['matches']) is not bool:
        raise _invalid()
    for side in ('selected', 'actual'):
        _check_file_identity(value[side])
    if value['matches'] != (value['selected'] == value['actual']):
        raise _invalid()
    basis = value['proof_basis']
    if type(basis) is not str or basis != 'observed_borrowed_file_identity_and_reopened_sha256':
        raise _invalid()
    for claim in _UNPROVEN_CLAIMS:
        if type(value[claim]) is not str or value[claim] != 'unknown':
            raise _invalid()


def _check_control_shape(raw):
    """Cheap byte scan before parsing: ASCII only, strings closed, nesting at most 12 deep."""
    in_string = escaped = False
    depth = 0
    for byte in raw:
        if byte > 127:
            raise _invalid()
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # closing quote
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):  # { or [
            depth += 1
            if depth > 12:
                raise _invalid()
        elif byte in (0x7D, 0x5D):  # } or ]
            depth -= 1
            if depth < 0:
                raise _invalid()
    if in_string or depth:
        raise _invalid()


def _strict_loads(raw):
    """Parse canonical control JSON: no duplicate keys, no floats or NaN, integers of 20 digits at
    most, and the bytes must be exactly what `_control_json` would produce for the result."""

    def unique_object(pairs):
        built = {}
        for key, item in pairs:
            if key in built:
                raise _invalid()
            built[key] = item
        return built

    def bounded_int(text):
        if len(text) > 20:
            raise _invalid()
        return int(text)

    def refuse(_text):
        raise _invalid()

    try:
        value = json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_int=bounded_int,
            parse_float=refuse,
            parse_constant=refuse,
        )
        if _control_json(value) != raw:
            raise ValueError('canonical')
    except (ValueError, TypeError, RecursionError):
        raise _invalid() from None
    return value


def _check_launch_offer(value, invocations):
    if not _v2_uint(value['worker_tid'], 32) or not _v2_uint(value['worker_thread_birth']):
        raise _invalid()
    if type(value['bootstrap_count']) is not int or value['bootstrap_count'] != 1:
        raise _invalid()
    _check_comparison(value['root_image'])
    _v2_fields(value['stdio'], set(_STDIO_ACCESS))
    offered = [(value['process'], _PROCESS_ACCESS)]
    offered += [
        (value['stdio'][name], _STDIO_ACCESS[name]) for name in ('stdin', 'stdout', 'stderr')
    ]
    for descriptor, access in offered:
        _v2_fields(descriptor, {'handle', 'access'})
        handle = descriptor['handle']
        if not _v2_uint(handle) or handle == _INVALID_HANDLE:
            raise _invalid()
        if type(descriptor['access']) is not int or descriptor['access'] != access:
            raise _invalid()
    distinct = {descriptor['handle'] for descriptor, _ in offered}
    images = value['images']
    if len(distinct) != 4 or type(images) is not list or len(images) != len(invocations):
        raise _invalid()
    for image, wanted in zip(images, invocations):
        _v2_fields(image, {'purpose', 'nonce', 'share'})
        if type(image['purpose']) is not str or type(image['nonce']) is not str:
            raise _invalid()
        if image['purpose'] != wanted['purpose'] or image['nonce'] != wanted['nonce']:
            raise _invalid()
        share = image['share']
        if type(share) is not str or not 0 < len(share) <= 8192:
            raise _invalid()
        blob = base64.b64decode(share, validate=True)
        if not 0 < len(blob) <= 4096 or base64.b64encode(blob).decode('ascii') != share:
            raise _invalid()


def _check_image_observed(value, invocations):
    _check_comparison(value['comparison'])
    _v2_digest(value['observation_hash'])
    purpose, nonce = value['purpose'], value['nonce']
    if type(purpose) is not str or type(nonce) is not str:
        raise _invalid()
    if not any(item['purpose'] == purpose and item['nonce'] == nonce for item in invocations):
        raise _invalid()
    if not (_v2_uint(value['native_pid'], 32) and _v2_uint(value['native_tid'], 32)):
        raise _invalid()
    if not (_v2_uint(value['native_birth']) and _v2_uint(value['native_thread_birth'])):
        raise _invalid()
    if (
        value['source_worker_incarnation_verified'] is not True
        or value['exact_outer_job'] is not True
    ):
        raise _invalid()
    basis = value['association_basis']
    if (
        type(basis) is not str
        or basis != 'qualified_worker_create_capture_and_guardian_object_checks'
    ):
        raise _invalid()
    hashed = {
        key: item
        for key, item in value.items()
        if key not in ('version', 'type', 'sequence', 'observation_hash')
    }
    if hashlib.sha256(_control_json(hashed)).hexdigest() != value['observation_hash']:
        raise _invalid()


def _check_drained(value):
    if any(value[key] is not True for key in ('root_terminal', 'debug_exit', 'guards_closed')):
        raise _invalid()
    if type(value['job_active']) is not int or value['job_active'] != 0:
        raise _invalid()
    if type(value['reason']) is not str or value['reason'] not in _DRAIN_REASONS:
        raise _invalid()


def _decode_guardian_control2(
    raw, *, launch_nonce, expected_sequence, invocations, worker_identity
):
    """Decode the exact canonical JSON bytes received from the guardian, never a projection of them."""
    if type(raw) is not bytes or not 0 < len(raw) <= _CONTROL_LIMIT:
        raise _invalid()
    _check_control_shape(raw)
    value = _strict_loads(raw)
    if type(value) is not dict or type(value.get('type')) is not str:
        raise _invalid()
    kind = value['type']
    if kind not in _CONTROL2_EXTRAS:
        raise _invalid()
    _v2_fields(value, _CONTROL2_BASE | _CONTROL2_EXTRAS[kind])
    if type(value['version']) is not int or value['version'] != 2:
        raise _invalid()
    if not _v2_uint(value['sequence'], 63) or value['sequence'] != expected_sequence:
        raise _invalid()
    if type(value['launch_nonce']) is not str or value['launch_nonce'] != launch_nonce:
        raise _invalid()
    if not _v2_uint(value['worker_pid'], 32) or not _v2_uint(value['worker_birth']):
        raise _invalid()
    if worker_identity is not None:
        for key, known in worker_identity.items():
            if type(value[key]) is not type(known) or value[key] != known:
                raise _invalid()
    if kind == 'launch_offer':
        _check_launch_offer(value, invocations)
    elif kind == 'stdio_sealed':
        if value['all_data_pipes_closed'] is not True:
            raise _invalid()
    elif kind == 'image_observed':
        _check_image_observed(value, invocations)
    else:
        _check_drained(value)
    return value


class _HostApi:
    """The few kernel32 calls the host needs: duplicate offered handles, query and wait on them, and
    pipe I/O. There is deliberately no OpenProcess here: a PID is never reopened."""

    def __init__(self, kernel, ctypes_module, wintypes_module):
        self._kernel = kernel
        self._c = ctypes_module
        self._w = wintypes_module

    def _ok(self, result):
        if not result:
            raise self._c.WinError(self._c.get_last_error())
        return result

    def slot(self):
        return self._w.HANDLE()

    def duplicate(self, source: int, handle: int, access: int, slot) -> None:
        here = self._kernel.GetCurrentProcess()
        self._ok(
            self._kernel.DuplicateHandle(
                source, handle, here, self._c.byref(slot), access, False, 0
            )
        )

    def close(self, handle: int) -> None:
        if not self._kernel.CloseHandle(handle):
            raise _HostCloseRejected('host_native_close_rejected')

    def pid(self, handle):
        return self._ok(self._kernel.GetProcessId(handle))

    def birth(self, handle: int) -> int:
        # GetProcessTimes fills creation, exit, kernel and user times; creation is the birth stamp.
        times = [self._w.FILETIME() for _ in range(4)]
        self._ok(self._kernel.GetProcessTimes(handle, *(self._c.byref(t) for t in times)))
        created = times[0]
        return (created.dwHighDateTime << 32) | created.dwLowDateTime

    def terminal(self, handle: int) -> bool:
        # WAIT_OBJECT_0 (0) means it exited, WAIT_TIMEOUT (258) means it still runs.
        state = self._kernel.WaitForSingleObject(handle, 0)
        if state == 0:
            return True
        if state == 258:
            return False
        raise OSError('host_native_wait_unproven')

    def exit_code(self, handle: int) -> int:
        if not self.terminal(handle):
            raise OSError('host_native_exit_unproven')
        code = self._w.DWORD()
        self._ok(self._kernel.GetExitCodeProcess(handle, self._c.byref(code)))
        return code.value

    def pipe(self, handle: int) -> None:
        if self._kernel.GetFileType(handle) != 3:  # FILE_TYPE_PIPE
            raise OSError('host_native_pipe_required')

    def read(self, handle: int, size: int = 4096) -> bytes:
        chunk, got = self._c.create_string_buffer(size), self._w.DWORD()
        if self._kernel.ReadFile(handle, chunk, size, self._c.byref(got), None):
            return bytes(chunk.raw[: got.value])
        code = self._c.get_last_error()
        if code in (109, 233):  # broken pipe, pipe not connected: end of stream
            return b''
        raise self._c.WinError(code)

    def write(self, handle: int, raw: bytes) -> None:
        sent = 0
        while sent < len(raw):
            piece = raw[sent : sent + 65536]
            wrote = self._w.DWORD()
            staged = self._c.create_string_buffer(piece)
            self._ok(self._kernel.WriteFile(handle, staged, len(piece), self._c.byref(wrote), None))
            if not wrote.value:
                raise OSError('host_native_write_unproven')
            sent += wrote.value

    def environment(self, scratch: str) -> dict:
        text = self._c.create_unicode_buffer(32768)
        length = self._kernel.GetWindowsDirectoryW(text, len(text))
        if not 0 < length < len(text):
            raise OSError('host_windows_directory_unproven')
        windows = text.value
        env = dict.fromkeys(('SYSTEMROOT', 'WINDIR'), windows)
        env['PATH'] = str(Path(windows) / 'System32') + ';' + windows
        env.update(dict.fromkeys(('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA'), scratch))
        env.update(dict.fromkeys(('TEMP', 'TMP'), scratch))
        return env


def _host_windows() -> _HostApi:
    """The process-wide host API, built on first use (Windows, 64-bit only)."""
    global _HOST_NATIVE_API
    if _HOST_NATIVE_API is not None:
        return _HOST_NATIVE_API

    if os.name != 'nt':
        raise OSError('host_guardian_windows_required')
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise OSError('host_guardian_abi_unsupported')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    handle, dword, flag, pointer = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p
    dword_out = ctypes.POINTER(dword)
    io_args = [handle, pointer, dword, dword_out, pointer]
    signatures = {
        'GetCurrentProcess': ([], handle),
        'GetProcessId': ([handle], dword),
        'GetProcessTimes': ([handle] + [ctypes.POINTER(wintypes.FILETIME)] * 4, flag),
        'GetExitCodeProcess': ([handle, dword_out], flag),
        'WaitForSingleObject': ([handle, dword], dword),
        'DuplicateHandle': (
            [handle, handle, handle, ctypes.POINTER(handle), dword, flag, dword],
            flag,
        ),
        'GetFileType': ([handle], dword),
        'CloseHandle': ([handle], flag),
        'ReadFile': (io_args, flag),
        'WriteFile': (list(io_args), flag),
        'GetWindowsDirectoryW': ([wintypes.LPWSTR, wintypes.UINT], wintypes.UINT),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    _HOST_NATIVE_API = _HostApi(kernel, ctypes, wintypes)
    return _HOST_NATIVE_API


def _check_guardian_fences(fences):
    from improvement_fixed_worker_launch import _path

    if type(fences) is not list or len(fences) != 2:
        raise _invalid()
    for path in fences:
        _path(path)
        if not path.endswith('.lock'):
            raise _invalid()
    if len({path.casefold() for path in fences}) != 2:
        raise _invalid()


def _check_invocations(invocations, launch_nonce):
    """1 to 4 invocations in the fixed purpose order, each with its own fresh nonce."""
    if type(invocations) is not list or not 1 <= len(invocations) <= 4:
        raise _invalid()
    order, used_nonces = [], {launch_nonce}
    for item in invocations:
        _v2_fields(item, {'purpose', 'nonce'})
        _v2_digest(item['nonce'])
        purpose = item['purpose']
        if type(purpose) is not str or purpose not in _V2_PURPOSES:
            raise _invalid()
        if item['nonce'] in used_nonces:
            raise _invalid()
        order.append(_V2_PURPOSES.index(purpose))
        used_nonces.add(item['nonce'])
    return order


class GuardianSessionV2:
    """Host-side owner of one fixed guardian process and the worker it launches.

    The manifests passed in were authenticated by the caller; their hashes prove nothing on their
    own. `start({kind, request, environment})` hands private data to the worker only through its
    adopted stdin, and only after the guardian reported `stdio_sealed`. `receive()` returns fresh
    copies of incoming packets; `send_worker()` only carries the accounting ACK. The async
    `persist_before_allow` callback gets a copy of the joined dispatch and image observation and must
    answer exactly {decision, durable_evidence_hash}; its transaction has to check the current lease
    and generation, and this owner never treats it as a database proof.

    A failed cleanup keeps the owner reachable through `error.owner`. The caller must hold its outer
    lease and plaintext until `aclose()` has proved the native drain, both real process exits and
    that all I/O settled. There is no PID reopen, no kill_tree, no provider call and no runtime
    registration here.
    """

    def __init__(
        self,
        guardian_manifest,
        policy,
        *,
        image_policy,
        fences,
        launch_nonce,
        invocations,
        persist_before_allow,
        timeout=15,
        close_timeout=8,
        lifetime_timeout=300,
    ):
        from improvement_native_bootstrap import validate_bootstrap_manifest
        from improvement_fixed_worker_launch import _policy, _path

        guardian = validate_bootstrap_manifest(guardian_manifest)
        policy = _policy(policy)
        if guardian['entrypoint'] != 'guardian':
            raise _invalid()
        if guardian['runtime'] != policy['bootstrap']['runtime']:
            raise _invalid()
        _v2_fields(image_policy, {'version', 'path', 'sha256'})
        if type(image_policy['version']) is not int or image_policy['version'] != 1:
            raise _invalid()
        _path(image_policy['path'])
        _v2_digest(image_policy['sha256'])
        _v2_digest(launch_nonce)
        _check_guardian_fences(fences)
        order = _check_invocations(invocations, launch_nonce)
        if order != sorted(set(order)):
            raise _invalid()
        if not inspect.iscoroutinefunction(persist_before_allow):
            raise _invalid()
        for seconds, ceiling in ((timeout, 60), (close_timeout, 60), (lifetime_timeout, 300)):
            if type(seconds) not in (int, float) or not math.isfinite(seconds):
                raise _invalid()
            if not 0 < seconds <= ceiling:
                raise _invalid()

        # What was declared.
        self._guardian_manifest = guardian
        self._policy = policy
        self._image_policy = dict(image_policy)
        self._fences = list(fences)
        self._invocations = _json_clone(invocations)
        self._nonce = launch_nonce
        self._timeout = timeout
        self._close_timeout = close_timeout
        self._lifetime = lifetime_timeout
        self._persist = persist_before_allow

        # Native objects and the channels built on them.
        self._process = None
        self._guardian_handle = None
        self._guardian_birth = None
        self._worker_identity = None
        self._guardian_identity = None
        self._api = None
        self._loop = None
        self._binding = None
        self._private = None
        self._control_pair = None
        self._private_pair = None
        self._socket_records = []
        self._slots = {}
        self._handle_states = {}
        self._stream_phase = {}
        self._guards = []
        self._readers = []
        self._raw_offers = []

        # Tasks and protocol bookkeeping.
        self._tasks = set()
        self._joins = {}
        self._dispatches = {}
        self._images = {}
        self._allowed = set()
        self._spawn_task = None
        self._start_task = None
        self._guardian_task = None
        self._worker_task = None
        self._cleanup_task = None
        self._public_write_task = None
        self._startup_seed = None
        self._startup_raw = None
        self._failure = None
        self._qualification_boundary = None
        self._out_sequence = 0
        self._in_sequence = 0
        self._packet_sequence = 0

        # Flags. The *_unknown ones mark an operation whose native outcome we could not observe.
        self._io_completion_unknown = False
        self._spawn_unknown = False
        self._pair_unknown = False
        self._share_unknown = False
        self._used = False
        self._stopped = False
        self._admission_attempted = False
        self._adopted = False
        self._sealed = False
        self._guardian_detached = False
        self._worker_ready = False
        self._engine_requested = False
        self._accounting_acknowledged = False
        self._worker_complete = False
        self.closed = False
        self.native_drained = False

    @property
    def guardian_identity(self) -> dict | None:
        current = self._guardian_identity
        return dict(current) if current is not None else None

    @property
    def worker_identity(self) -> dict | None:
        current = self._worker_identity
        return dict(current) if current is not None else None

    def _error(self, cleanup: bool = False) -> GuardianSessionV2Error:
        _HOST_V2_RETAINED.add(self)
        error_type = GuardianSessionV2CleanupError if cleanup else GuardianSessionV2Error
        return error_type(self)

    def _task(self, coroutine) -> asyncio.Task:
        spawned = asyncio.create_task(coroutine)
        self._tasks.add(spawned)
        spawned.add_done_callback(self._note_cancelled)
        return spawned

    def _note_cancelled(self, finished: asyncio.Task) -> None:
        # A cancelled wrapper says nothing about the I/O it wrapped: keep this owner.
        if finished.cancelled():
            self._io_completion_unknown = True
            _HOST_V2_RETAINED.add(self)

    def _remaining(self) -> float:
        left = self._deadline - self._loop.time()
        if left <= 0:
            raise self._error()
        return min(left, 300)

    def _same_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise self._error()

    async def _step(self, task: asyncio.Future):
        """Wait for one protocol step under the per-step timeout."""
        return await self._wait(task, self._timeout)

    async def _wait(self, task: asyncio.Future, timeout: float | None = None):
        budget = self._remaining() if timeout is None else timeout
        done, _ = await asyncio.wait((task,), timeout=budget)
        if not done:
            raise self._error()
        if task.cancelled():
            self._io_completion_unknown = True
            raise self._error()
        result = task.result()
        self._tasks.discard(task)
        return result

    def _verify_guardian(self, *, terminal: bool = False) -> None:
        process, handle = self._process, self._guardian_handle
        if process is None or handle is None:
            raise self._error()
        if self._api.pid(handle) != process.pid:
            raise self._error()
        born = self._api.birth(handle)
        if self._guardian_identity is None:
            # First sight fixes the identity every later check compares against.
            self._guardian_birth = born
            self._guardian_identity = {'guardian_pid': process.pid, 'guardian_birth': born}
        if born != self._guardian_birth:
            raise self._error()
        if not terminal and self._api.terminal(handle):
            raise self._error()

    def _verify_worker(self, *, terminal: bool = False) -> None:
        slot = self._slots.get('process')
        known = self._worker_identity
        if slot is None or not slot.value or known is None:
            raise self._error()
        handle = slot.value
        if self._api.pid(handle) != known['worker_pid']:
            raise self._error()
        if self._api.birth(handle) != known['worker_birth']:
            raise self._error()
        if not terminal and self._api.terminal(handle):
            raise self._error()

    def _guard(self, path: str, digest: str):
        from improvement_native_image import ImageReadGuard

        try:
            guard = ImageReadGuard(path, digest)
        except BaseException as error:
            # A half-built guard still holds handles; keep it so cleanup closes it.
            leftover = getattr(error, 'guard', None)
            if leftover is not None:
                self._guards.append(leftover)
            raise
        self._guards.append(guard)
        return guard

    def _pin_runtime_file(self, pin, os_handle):
        """Guard one runtime file and prove that the bytes we open are the ones that were pinned."""
        guard = self._guard(pin['path'], pin['sha256'])
        reader = open(pin['path'], 'rb')
        self._readers.append(reader)
        seen = guard.compare_file_handle(os_handle(reader.fileno()))
        if not _matches_pin(seen, pin):
            raise self._error()
        self._close_stream(reader)
        self._readers.pop()

    def _prepare_guards(self) -> None:
        import msvcrt
        from improvement_native_bootstrap import _runtime_paths

        here = _runtime_paths()
        for name, pin in self._guardian_manifest['runtime'].items():
            if os.path.normcase(here[name]) != os.path.normcase(pin['path']):
                raise self._error()
        guarded = set()
        for manifest in (self._guardian_manifest, self._policy['bootstrap']):
            for pin in manifest['runtime'].values():
                self._pin_runtime_file(pin, msvcrt.get_osfhandle)
            trees = (
                (manifest['source']['root'], manifest['source']['files']),
                (manifest['imports']['site_packages'], manifest['imports']['files']),
            )
            for base, files in trees:
                for relative, digest in files.items():
                    path = str(Path(base).joinpath(*relative.split('/')))
                    if (path, digest) in guarded:
                        continue
                    self._guard(path, digest)
                    guarded.add((path, digest))
        self._guard(self._image_policy['path'], self._image_policy['sha256'])

    def _pair(self, kind: str) -> tuple:
        # Until both ends are recorded, a failure leaves sockets we cannot account for.
        self._pair_unknown = True
        ends = socket.socketpair()
        setattr(self, f'_{kind}_pair', ends)
        self._socket_records.extend({'socket': end, 'state': 'live'} for end in ends)
        self._pair_unknown = False
        for end in ends:
            end.set_inheritable(False)
            end.setblocking(False)
        return ends

    def _socket_entry(self, sock: socket.socket) -> dict:
        return next(entry for entry in self._socket_records if entry['socket'] is sock)

    def _release_socket(self, sock: socket.socket) -> None:
        entry = self._socket_entry(sock)
        if entry['state'] in ('closed', 'channel_owned'):
            return
        if entry['state'] != 'live' or sock.fileno() < 0:
            raise self._error(cleanup=True)
        entry['state'] = 'closing'
        try:
            sock.close()
        except BaseException:
            raise self._error(cleanup=True) from None
        if sock.fileno() != -1:
            raise self._error(cleanup=True)
        entry['state'] = 'closed'

    def _close_once(self, phases, key, close, is_closed=None, retryable=()):
        """Close one native object at most once, recording each phase in `phases`.

        An object caught mid-close, or found closed by someone else, can no longer be accounted
        for. Only an error listed in `retryable` puts it back to live for another attempt."""
        phase = phases.get(key)
        if phase == 'closed':
            return
        if phase == 'closing' or (is_closed is not None and is_closed()):
            raise self._error(cleanup=True)
        phases[key] = 'closing'
        try:
            close()
        except retryable:
            phases[key] = 'live'
            raise
        if is_closed is not None and not is_closed():
            raise self._error(cleanup=True)
        phases[key] = 'closed'

    def _close_handle(self, key: str, handle: int) -> None:
        # Only a real FALSE from CloseHandle may be retried.
        self._close_once(
            self._handle_states, key, lambda: self._api.close(handle), retryable=_HostCloseRejected
        )

    def _close_stream(self, stream) -> None:
        self._close_once(self._stream_phase, stream, stream.close, lambda: stream.closed)

    def _envelope(self, source: str, source_sequence: int, body: dict) -> dict:
        self._packet_sequence += 1
        header = dict(version=2, sequence=self._packet_sequence, source=source)
        header.update(source_sequence=source_sequence, launch_nonce=self._nonce)
        return {**header, **self._worker_identity, 'body': _json_clone(body)}

    async def _publish(self, source: str, source_sequence: int, body: dict) -> bool:
        packet = self._envelope(source, source_sequence, body)
        if self._stopped and body['type'] == 'drained':
            # After a stop the drain record only feeds closing_observations.
            self._final_drained = packet
            self._available.set()
            return False
        parked = self._pending_publish
        if source in parked:
            raise self._error()
        # Parked until queued, so closing_observations still sees it if we stop meanwhile.
        parked[source] = packet
        while len(self._packets) >= 15 and not self._stopped:
            self._space.clear()
            await self._space.wait()
        if self._stopped:
            return False
        self._packets.append(parked.pop(source))
        self._available.set()
        return True

    async def _read_control(self, size: int) -> bytes:
        buffer = b''
        while len(buffer) < size:
            more = await self._loop.sock_recv(self._control_pair[0], size - len(buffer))
            if not more:
                raise self._error()
            buffer += more
        return buffer

    async def _send_command(self, kind: str, **extra) -> None:
        async with self._control_lock:
            if self._stopped and kind != 'stop':
                raise self._error()
            boundary = self._qualification_boundary
            if boundary is not None and kind == 'image_authorize':
                # Runs after the durable append and under the same send lock: if the query was
                # revoked before the send starts, no allow may ever go out.
                boundary._assert_query_current()
            self._out_sequence += 1
            header = dict(
                version=2, type=kind, sequence=self._out_sequence, launch_nonce=self._nonce
            )
            encoded = _control_json({**header, **self._worker_identity, **extra})
            if not 0 < len(encoded) <= _CONTROL_LIMIT:
                raise self._error()
            frame = struct.pack('!I', len(encoded)) + encoded
            await self._step(self._task(self._loop.sock_sendall(self._control_pair[0], frame)))

    @property
    def closing_observations(self) -> tuple:
        """Copies of at most eighteen received packets that receive() never handed out.

        The consumer must record these durably even when its iterator was cancelled. An unproven
        cleanup never erases a usage event that was already observed."""
        parked = getattr(self, '_pending_publish', {})
        held = [*getattr(self, '_packets', ()), *parked.values()]
        drained = getattr(self, '_final_drained', None)
        if drained is not None:
            held.append(drained)
        ordered = sorted(held, key=lambda packet: packet['sequence'])
        return tuple(_json_clone(packet) for packet in ordered)

    def _stop(self, error: BaseException | None = None) -> None:
        self._stopped = True
        if self._failure is None and error is not None:
            self._failure = error
        for event in (self._space, self._available):
            event.set()

    def _validation_probe(self, version, seed):
        """A startup packet with placeholder identity, used only to validate the private grammar
        before any native capability is acquired. It is never sent or stored."""

        placeholder = base64.b64encode(b'validation-only').decode('ascii')
        probe = {'version': version, 'type': f'startup{version}', **seed}
        probe.update(launch_nonce=self._nonce, worker_pid=1, worker_birth=1)
        probe['private_share'] = placeholder
        probe['images'] = [{**item, 'share': placeholder} for item in self._invocations]
        return probe

    async def start(self, startup: dict) -> None:
        from improvement_native_protocol import validate_startup2

        if self._used or self._qualification_boundary is not None:
            raise self._error()
        _v2_fields(startup, {'kind', 'request', 'environment'})
        checked = validate_startup2(self._validation_probe(2, _json_clone(startup)))
        entrypoint = 'operation' if checked['kind'] == 'operation' else 'trial'
        if self._policy['bootstrap']['entrypoint'] != entrypoint:
            raise _invalid()
        await self._launch({key: checked[key] for key in ('kind', 'request', 'environment')})

    async def start_qualification(self, boundary) -> None:
        from improvement_native_parent import NativeParentBoundary
        from improvement_qualification_protocol import validate_startup3

        foreign = (
            self._used
            or self.closed
            or type(boundary) is not NativeParentBoundary
            or boundary._qualification is None
            or self._qualification_boundary is not boundary
        )
        if foreign:
            raise PermissionError('qualification_native_owner_foreign')
        seed = boundary._check_qualification_start(self)
        checked = validate_startup3(self._validation_probe(3, seed))
        kind = checked['kind']
        if kind not in ('preflight', 'trial') or self._policy['bootstrap']['entrypoint'] != 'trial':
            raise ValueError('qualification_preflight_required')
        if kind == 'trial' and checked['qualification']['version'] != 2:
            raise ValueError('qualification_preflight_required')
        boundary._owner_state = 'STARTING'
        names = ('kind', 'request', 'environment', 'qualification')
        await self._launch({key: checked[key] for key in names})

    async def _launch(self, seed: dict) -> None:
        self._used = True
        self._startup_seed = seed
        self._loop = asyncio.get_running_loop()
        self._deadline = self._loop.time() + self._lifetime
        # Queues and loop-bound primitives only exist once a loop runs this session.
        self._final_drained, self._pending_publish, self._packets = None, {}, deque()
        self._space, self._available = asyncio.Event(), asyncio.Event()
        self._offer_event, self._endpoint_event = asyncio.Event(), asyncio.Event()
        self._seal_event, self._drained_event = asyncio.Event(), asyncio.Event()
        self._control_lock = asyncio.Lock()
        self._published_dispatches, self._published_images = set(), set()
        self._offer = self._ack_task = None
        self._stop_sent, self._pipe_tasks = False, []
        self._api = _host_windows()
        bringing_up = self._start_task = self._task(self._bring_up())
        try:
            await self._step(bringing_up)
        except BaseException:
            self._stop()
            await self.aclose()
            raise

    async def _await_flag(self, event: asyncio.Event) -> None:
        while not event.is_set():
            if self._failure is not None or self._stopped:
                raise self._error()
            await asyncio.sleep(0.005)

    def _spawn_guardian(self):
        manifest = self._guardian_manifest
        scratch = self._policy['scratch']
        bootstrap = Path(manifest['source']['root']) / 'improvement_native_bootstrap.py'
        command = [manifest['runtime']['executable']['path'], '-I', '-S', '-B', str(bootstrap)]
        # Popen is opaque: even when it raises, the native process may already exist, so the
        # outcome stays unknown until the handle is in our hands.
        self._spawn_unknown = True
        self._process = subprocess.Popen(
            command,
            cwd=scratch,
            env=self._api.environment(scratch),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
            close_fds=True,
            bufsize=0,
        )
        self._guardian_handle = int(self._process._handle)
        self._spawn_unknown = False

    def _share_socket(self, sock, pid):
        # Cleared by the caller once the share is stored; a failure in between leaves it unknown.
        self._share_unknown = True
        return sock.share(pid)

    async def _launch_guardian(self):
        """Pin every file, start the guardian and drain its public output. False when stopped."""
        await self._step(self._task(asyncio.to_thread(self._prepare_guards)))
        if self._stopped:
            return False
        self._spawn_task = self._task(asyncio.to_thread(self._spawn_guardian))
        await self._step(self._spawn_task)
        self._verify_guardian()
        outputs = (self._process.stdout, self._process.stderr)
        self._pipe_tasks += [self._task(self._drain_stream(pipe)) for pipe in outputs]
        return not self._stopped

    async def _admit_guardian(self):
        """Give the guardian its control socket and metadata, then wait for its launch offer."""
        from improvement_native_bootstrap import encode_bootstrap_frame

        self._pair('control')
        self._control_share = self._share_socket(self._control_pair[1], self._process.pid)
        self._share_unknown = False
        self._verify_guardian()
        metadata = {
            'version': 2,
            'type': 'guardian_startup2',
            'control_share': base64.b64encode(self._control_share).decode('ascii'),
            'launch_nonce': self._nonce,
        }
        metadata.update(policy=self._policy, image_policy=self._image_policy, fences=self._fences)
        metadata.update(invocations=self._invocations, timeout=self._timeout)
        metadata['close_timeout'] = self._close_timeout
        metadata['lifetime_timeout'] = self._remaining()
        public = encode_bootstrap_frame(self._guardian_manifest) + _control_json(metadata) + b'\n'
        self._admission_attempted = True
        self._public_write_task = self._task(asyncio.to_thread(self._write_public, public))
        await self._step(self._public_write_task)
        self._close_stream(self._process.stdin)
        self._guardian_task = self._task(self._guardian_loop())
        await self._await_flag(self._offer_event)
        return not self._stopped

    def _encode_startup(self):
        """Build the worker's private startup packet and the channel binding derived from it."""
        from improvement_native_protocol import encode_startup2, worker_binding

        startup = {'version': 2, 'type': 'startup2', **self._startup_seed}
        startup['launch_nonce'] = self._nonce
        startup.update(self._worker_identity)
        startup['private_share'] = base64.b64encode(self._private_share).decode('ascii')
        startup['images'] = self._offer['images']
        if self._qualification_boundary is None:
            self._startup_raw = encode_startup2(startup)
            self._binding = worker_binding(startup)
            return
        from improvement_qualification_protocol import encode_startup3, worker_binding3

        startup.update(version=3, type='startup3')
        self._startup_raw = encode_startup3(startup)
        self._binding = worker_binding3(startup)

    async def _hand_over_to_worker(self):
        """Open the private channel to the adopted worker and send it its startup packet."""
        from improvement_native_bootstrap import encode_bootstrap_frame
        from improvement_private_channel import PrivateWorkerChannelV2

        self._release_socket(self._control_pair[1])
        self._pair('private')
        self._verify_worker()
        self._private_share = self._share_socket(
            self._private_pair[1], self._worker_identity['worker_pid']
        )
        self._share_unknown = False
        self._verify_worker()
        self._encode_startup()
        self._adopted = True
        await self._send_command('adopted')
        await self._await_flag(self._seal_event)
        if self._stopped:
            return
        self._private = PrivateWorkerChannelV2(
            self._private_pair[0],
            binding=self._binding,
            role='host',
            timeout=self._timeout,
            close_timeout=self._close_timeout,
            lifetime_timeout=self._remaining(),
        )
        self._socket_entry(self._private_pair[0])['state'] = 'channel_owned'
        self._worker_task = self._task(self._worker_loop())
        outputs = (self._slots['stdout'].value, self._slots['stderr'].value)
        self._pipe_tasks += [self._task(self._drain_handle(handle)) for handle in outputs]
        frame = encode_bootstrap_frame(self._policy['bootstrap']) + self._startup_raw
        writing = asyncio.to_thread(self._api.write, self._slots['stdin'].value, frame)
        await self._step(self._task(writing))
        await self._await_flag(self._endpoint_event)
        self._release_socket(self._private_pair[1])
        # The private configuration and the socket share bytes have done their job.
        self._startup_raw = self._private_share = self._control_share = None

    async def _bring_up(self) -> None:
        if not await self._launch_guardian():
            return
        if not await self._admit_guardian():
            return
        await self._hand_over_to_worker()

    def _write_public(self, raw: bytes) -> None:
        rest = raw
        while rest:
            count = self._process.stdin.write(rest)
            if type(count) is not int or not 0 < count <= len(rest):
                raise OSError('host_guardian_startup_write_incomplete')
            rest = rest[count:]
        self._process.stdin.flush()

    async def _pump(self, read, *args):
        while True:
            chunk = await self._wait(self._task(asyncio.to_thread(read, *args)), self._lifetime)
            if not chunk:
                return

    async def _drain_stream(self, stream) -> None:
        await self._pump(stream.read, 4096)

    async def _drain_handle(self, handle: int) -> None:
        await self._pump(self._api.read, handle)

    def _duplicate_offered(self, descriptors):
        """Duplicate each offered handle into a slot we own; pipes must really be pipes."""
        for key, descriptor in descriptors.items():
            slot = self._api.slot()
            self._slots[key] = slot
            self._handle_states[key] = 'acquiring'
            try:
                self._api.duplicate(
                    self._guardian_handle, descriptor['handle'], descriptor['access'], slot
                )
            finally:
                # Whatever happened, a non-empty slot is a handle we own and must close.
                if slot.value:
                    self._handle_states[key] = 'live'
            if not slot.value:
                raise self._error()
            if key != 'process':
                self._api.pipe(slot.value)

    def _adopt_offer(self, value: dict, raw: bytes) -> dict:
        if self._offer is not None:
            raise self._error()
        self._verify_guardian()
        self._duplicate_offered({'process': value['process'], **value['stdio']})
        worker = self._slots['process'].value
        observed = {'worker_pid': self._api.pid(worker), 'worker_birth': self._api.birth(worker)}
        self._worker_identity = observed
        if any(value[key] != observed[key] for key in observed):
            raise self._error()
        self._verify_worker()
        self._verify_guardian()
        root_image = value['root_image']
        if not _matches_pin(root_image, self._policy['bootstrap']['runtime']['executable']):
            raise self._error()
        self._raw_offers.append(raw)
        self._offer = value
        copied = ('worker_tid', 'worker_thread_birth', 'root_image', 'bootstrap_count')
        summary = {'type': 'launch_offer', **{key: value[key] for key in copied}}
        summary['images'] = _json_clone(self._invocations)
        summary['offer_hash'] = hashlib.sha256(raw).hexdigest()
        return summary

    async def _accept_guardian_record(self, value, raw):
        """Act on one decoded guardian record. Returns True once the guardian reported its drain."""
        kind, number = value['type'], value['sequence']
        if kind == 'launch_offer':
            await self._publish('guardian', number, self._adopt_offer(value, raw))
            self._offer_event.set()
            return False
        body = {key: item for key, item in value.items() if key not in _ENVELOPE_KEYS}
        if kind == 'stdio_sealed':
            if self._sealed or not self._adopted:
                raise self._error()
            self._sealed = True
            await self._publish('guardian', number, body)
            self._seal_event.set()
            return False
        if kind == 'image_observed':
            purpose = body['purpose']
            if purpose in self._images or not self._sealed:
                raise self._error()
            if value['comparison']['selected']['sha256'] != self._image_policy['sha256']:
                raise self._error()
            self._images[purpose] = value  # the full record: _authorize joins on its native fields
            if await self._publish('guardian', number, body):
                self._published_images.add(purpose)
                self._join_when_ready(purpose)
            return False
        if kind == 'drained':
            if self._offer is None or self.native_drained:
                raise self._error()
            self.native_drained = True
            self._drained_event.set()
            await self._publish('guardian', number, body)
            return True
        return False

    async def _guardian_loop(self) -> None:
        try:
            while True:
                (size,) = struct.unpack('!I', await self._read_control(4))
                if not 0 < size <= _CONTROL_LIMIT:
                    raise self._error()
                raw = await self._read_control(size)
                value = _decode_guardian_control2(
                    raw,
                    launch_nonce=self._nonce,
                    expected_sequence=self._in_sequence + 1,
                    invocations=self._invocations,
                    worker_identity=self._worker_identity,
                )
                self._in_sequence += 1
                if await self._accept_guardian_record(value, raw):
                    return
        except BaseException as error:
            if self._halt_pump(error):
                raise

    async def _vet_worker_packet(self, kind, body):
        """Check one worker packet against the protocol phase; raises when it is out of place."""
        if not self._endpoint_event.is_set():
            # The very first packet must confirm the endpoints were adopted.
            if kind != 'endpoints_adopted':
                raise self._error()
            self._verify_worker()
            self._endpoint_event.set()
            return
        if kind == 'endpoints_adopted':
            raise self._error()
        if kind == 'dispatch_observed':
            # Dispatches arrive in invocation order, one per purpose.
            waiting = [item['purpose'] for item in self._invocations]
            following = next((p for p in waiting if p not in self._dispatches), None)
            if body['purpose'] != following:
                raise self._error()
            self._dispatches[body['purpose']] = body
        elif kind == 'worker_ready':
            await self._require_allowed(_STARTUP_PURPOSES)
            if self._worker_ready or not set(_STARTUP_PURPOSES) <= self._allowed:
                raise self._error()
            if body['capability_hash'] != self._startup_seed['request']['capability_hash']:
                raise self._error()
            self._worker_ready = True
        elif kind == 'engine_start_requested':
            await self._require_allowed(_V2_PURPOSES)
            if not self._worker_ready or self._engine_requested:
                raise self._error()
            if self._allowed != set(_V2_PURPOSES):
                raise self._error()
            self._engine_requested = True
        elif kind == 'preflight_complete':
            await self._require_allowed(_STARTUP_PURPOSES)
            if self._startup_seed['kind'] != 'preflight':
                raise self._error()
            if self._allowed != set(_STARTUP_PURPOSES):
                raise self._error()
            self._worker_complete = True
        elif kind != 'worker_error':
            # Engine traffic: only after the accounting ACK went out and the query image was allowed.
            if self._ack_task is not None:
                await self._step(self._ack_task)
            if not self._accounting_acknowledged or 'query' not in self._allowed:
                raise self._error()
            if kind == 'worker_complete':
                self._worker_complete = True

    async def _worker_loop(self) -> None:
        received, queued = None, False
        try:
            while not self._stopped:
                received, queued = None, False
                patience = None if self._accounting_acknowledged else self._timeout
                received = await self._private.receive(timeout=patience)
                body = received['body']
                kind = body['type']
                await self._vet_worker_packet(kind, body)
                queued = await self._publish('worker', received['sequence'], body)
                if queued and kind == 'dispatch_observed':
                    self._published_dispatches.add(body['purpose'])
                    self._join_when_ready(body['purpose'])
                if kind in ('worker_complete', 'preflight_complete', 'worker_error'):
                    return
        except BaseException as error:
            if self._halt_pump(error):
                raise
        finally:
            # A decoded packet is evidence even when the phase check rejected it. It stays out of
            # live delivery and takes the single pending slot reserved for the worker.
            parked = self._pending_publish
            if received is not None and not queued and 'worker' not in parked:
                parked['worker'] = self._envelope('worker', received['sequence'], received['body'])

    def _halt_pump(self, error: BaseException) -> bool:
        """A background pump never lets an error escape: the error stops the session. A
        cancellation also leaves the I/O it wrapped unproven; True tells the caller to re-raise."""
        cancelled = isinstance(error, asyncio.CancelledError)
        if cancelled:
            self._io_completion_unknown = True
        self._stop(error)
        return cancelled

    def _join_when_ready(self, purpose: str) -> None:
        if self._stopped or purpose in self._joins:
            return
        if purpose in self._published_images and purpose in self._published_dispatches:
            self._joins[purpose] = self._task(self._authorize(purpose))

    async def _require_allowed(self, purposes) -> None:
        for purpose in purposes:
            if purpose not in self._joins:
                raise self._error()
            await self._step(self._joins[purpose])
            if purpose not in self._allowed:
                raise self._error()

    async def _authorize(self, purpose: str) -> None:
        try:
            dispatch = self._dispatches[purpose]
            image = self._images[purpose]
            if any(dispatch[key] != image[key] for key in ('nonce', 'native_pid', 'native_birth')):
                raise self._error()
            self._verify_worker()
            native = {key: dispatch[key] for key in _DISPATCH_KEYS}
            joined = {'version': 2, 'launch_nonce': self._nonce, **self._worker_identity}
            joined['purpose'] = purpose
            joined.update(native)
            joined['observation_hash'] = image['observation_hash']
            joined['dispatch'] = dispatch['dispatch']
            joined['image'] = image
            persisting = self._task(self._persist(_json_clone(joined)))
            verdict = _json_clone(await self._step(persisting))
            _v2_fields(verdict, {'decision', 'durable_evidence_hash'})
            _v2_digest(verdict['durable_evidence_hash'])
            choice = verdict['decision']
            if type(choice) is not str or choice not in ('allow', 'deny'):
                raise self._error()
            if self._stopped:
                return
            self._remaining()
            self._verify_worker()
            # An image that does not match its pin may only ever be denied.
            if image['comparison']['matches'] is not True and choice != 'deny':
                raise self._error()
            grant = {'purpose': purpose, 'observation_hash': image['observation_hash']}
            await self._send_command('image_authorize', **grant, **native, **verdict)
            if choice == 'allow':
                self._allowed.add(purpose)
            else:
                self._stop()
        except BaseException as error:
            if self._halt_pump(error):
                raise

    async def send_worker(self, body: dict) -> dict:
        self._same_loop()
        refused = (
            self._stopped
            or self._private is None
            or not self._engine_requested
            or self._accounting_acknowledged
            or self._ack_task is not None
            or self._allowed != set(_V2_PURPOSES)
        )
        if refused:
            raise self._error()

        async def deliver():
            boundary = self._qualification_boundary
            tracked = boundary is not None and hasattr(boundary, '_query_binding')
            # The last synchronous fence of the returning task, right before the original private
            # send. A callback finishing cannot mint the ACK.
            accounting = boundary._ack_accounting() if tracked else None
            reply = await self._private.send(_json_clone(body))
            if self._stopped:
                raise self._error()
            self._accounting_acknowledged = True
            if accounting is not None:
                proof = {'engine_start_request_sequence': boundary._engine_request_sequence}
                proof['ack_identity_hash'] = _bytes_hash(_control_json(body))
                proof['ack_send_complete'] = True
                boundary._ack_witness = {**accounting, **proof}
            return reply

        self._ack_task = self._task(deliver())
        return _json_clone(await self._step(self._ack_task))

    def _raise_if_finished(self) -> None:
        """Nothing is queued: raise the right ending, or return so the caller keeps waiting."""
        if self._failure is not None:
            raise self._error()
        if self.closed:
            raise StopAsyncIteration
        if self._stopped:
            raise self._error()
        pumped_out = self._guardian_task is not None and self._guardian_task.done()
        if not (self.native_drained and pumped_out):
            return
        if self._worker_complete:
            raise StopAsyncIteration
        self._stop(self._error())
        raise self._error()

    async def receive(self) -> dict:
        self._same_loop()
        while not self._packets:
            self._raise_if_finished()
            self._available.clear()
            # Only this logical wait is cancelled on timeout, never a reader or a native write;
            # the real I/O stays with the tasks that own it.
            window = asyncio.timeout(self._remaining())
            try:
                async with window:
                    await self._available.wait()
            except TimeoutError as expired:
                self._stop(expired)
                raise self._error() from None
        packet = self._packets.popleft()
        self._space.set()
        return _json_clone(packet)

    async def _settle(self, tasks, deadline: float) -> None:
        pending = set(tasks)
        if not pending:
            return
        budget = max(0, deadline - self._loop.time())
        done, late = await asyncio.wait(pending, timeout=budget)
        if any(task.cancelled() for task in done):
            self._io_completion_unknown = True
        # A cancelled wrapper proves nothing about the thread or overlapped I/O under it, so the
        # whole group is kept for every later retry.
        if late or self._io_completion_unknown or self._spawn_unknown:
            raise self._error(cleanup=True)
        for task in done:
            # An error is an observation, not a licence to drop a task that has not settled.
            task.exception()
            self._tasks.discard(task)

    async def _until_exited(self, handle: int, deadline: float) -> None:
        while True:
            if self._api.terminal(handle):
                return
            if self._loop.time() >= deadline:
                raise self._error(cleanup=True)
            await asyncio.sleep(0.005)

    def _guardian_ended_early(self):
        task = self._guardian_task
        return task is not None and task.done() and not self.native_drained

    async def _retire_worker(self, deadline: float) -> None:
        """Bring an admitted guardian to its native drain and prove the worker exited."""
        if self._worker_complete and not self.native_drained:
            # After a validated completion give the guardian's own pump a short, bounded chance to
            # finish by itself. This is only about availability: no record or exit is inferred.
            grace = min(1.0, self._close_timeout / 4)
            grace_end = min(deadline, self._deadline, self._loop.time() + grace)
            while self._loop.time() < grace_end and not self.native_drained:
                pump = self._guardian_task
                if pump is None or pump.done():
                    break
                await asyncio.sleep(0.005)
        if self._offer is None or self._guardian_ended_early():
            # EOF asks this exact guardian to drain, but without its native drain record the outer
            # owner and the fences stay UNKNOWN anyway.
            writer, stdin = self._public_write_task, self._process.stdin
            if writer is not None:
                await self._settle((writer,), deadline)
            if stdin is not None:
                self._close_stream(stdin)
            if self._control_pair is not None:
                self._release_socket(self._control_pair[0])
            await self._until_exited(self._guardian_handle, deadline)
            self._verify_guardian(terminal=True)
            raise self._error(cleanup=True)
        if not (self.native_drained or self._stop_sent):
            self._stop_sent = True
            try:
                await self._send_command('stop')
            except BaseException as failed:
                # A failed write neither proves delivery nor cancels a drain record that arrived on
                # its own. It is never replayed; the record and real exits below are still required.
                self._stop_write_error = failed
        while not (self.native_drained or self._drained_event.is_set()):
            pump = self._guardian_task
            if pump is None or pump.done() or self._loop.time() >= deadline:
                raise self._error(cleanup=True)
            await asyncio.sleep(0.005)
        if not self.native_drained or self._worker_identity is None:
            raise self._error(cleanup=True)
        worker = self._slots['process'].value
        await self._until_exited(worker, deadline)
        self._verify_worker(terminal=True)
        self._worker_exit_code = self._api.exit_code(worker)

    async def _retire_guardian(self, deadline):
        if self._guardian_handle is None:
            raise self._error(cleanup=True)
        self._verify_guardian(terminal=True)
        if self._admission_attempted:
            await self._retire_worker(deadline)
        elif self._process.stdin is not None:
            # No metadata reached the guardian, so its fixed entrypoint cannot have launched a
            # worker. Closing its one public pipe gives it EOF.
            self._close_stream(self._process.stdin)
        await self._until_exited(self._guardian_handle, deadline)
        self._verify_guardian(terminal=True)
        self._guardian_exit_code = self._api.exit_code(self._guardian_handle)

    def _release_guardian_process(self) -> None:
        process = self._process
        if not self._guardian_detached:
            # Detach Python's own handle object only now, from this SAME native capability we kept;
            # a PID taken from a receipt is never reopened.
            self._guardian_detached = True
            if process._handle.Detach() != self._guardian_handle:
                raise self._error(cleanup=True)
        process.returncode = self._guardian_exit_code
        self._close_handle('guardian_process', self._guardian_handle)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                self._close_stream(pipe)

    def _release_slots(self) -> None:
        for name, holder in self._slots.items():
            handle = holder.value
            if handle:
                self._close_handle(name, handle)
            elif self._handle_states.get(name) == 'acquiring':
                # The duplicate may have landed after all; we cannot tell, so it stays owned.
                raise self._error(cleanup=True)

    async def _cleanup(self) -> None:
        deadline = self._loop.time() + self._close_timeout
        self._stop()
        # A native acquisition can finish after its public await was cancelled; the slots and the
        # process field set before it are the only authority for adopting what it produced.
        for launch in (self._start_task, self._spawn_task):
            if launch is not None:
                await self._settle((launch,), deadline)
        unknowns = (self._pair_unknown, self._share_unknown, self._spawn_unknown)
        if any(unknowns) or self._io_completion_unknown:
            raise self._error(cleanup=True)
        guardian_open = self._handle_states.get('guardian_process') != 'closed'
        if self._process is not None and guardian_open:
            await self._retire_guardian(deadline)
        if self._private is not None:
            await self._private.aclose()
        # Closing a socket settles real ownership; it is not cancelling a read.
        for entry in self._socket_records:
            if entry['state'] != 'channel_owned':
                self._release_socket(entry['socket'])
        await self._settle(tuple(self._tasks), deadline)
        if self._process is not None:
            self._release_guardian_process()
        self._release_slots()
        for reader in self._readers:
            self._close_stream(reader)
        for guard in self._guards[::-1]:
            guard.close()
        self._guards.clear()
        self._raw_offers.clear()
        self._startup_seed = self._startup_raw = None
        self._private_share = self._control_share = None
        self.closed = True
        _HOST_V2_RETAINED.discard(self)
        self._available.set()

    async def aclose(self) -> None:
        """Retry only failures we understand; an ambiguous native close keeps this owner alive."""
        if self.closed:
            return
        if self._loop is None:
            # Never started: nothing native was acquired.
            self.closed = True
            return
        self._same_loop()
        self._stop()
        cleanup = self._cleanup_task
        if cleanup is None or cleanup.done():
            cleanup = self._cleanup_task = asyncio.create_task(self._cleanup())
        interrupted = False
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                interrupted = True
                if cleanup.cancelled():
                    self._io_completion_unknown = True
                    raise self._error(cleanup=True) from None
            except BaseException:
                raise self._error(cleanup=True) from None
        if interrupted:
            raise asyncio.CancelledError


def _check_callbacks(before_engine_start, on_closing_observations):
    """Both hooks must be coroutine functions; returns them as the pair the loop takes."""
    hooks = (before_engine_start, on_closing_observations)
    if not all(inspect.iscoroutinefunction(hook) for hook in hooks):
        raise ValueError('native_v2_callbacks_unbound')
    return hooks


def _seconds_left(deadline_at):
    left = deadline_at - time.time()
    if not 0 < left <= 300:
        raise ValueError('native_v2_deadline_invalid')
    return left


async def execute_worker_v2(
    kind_namespace,
    request,
    receipt,
    *,
    config_pin,
    workspace_root,
    brain_id,
    before_engine_start,
    guardian_manifest,
    policy,
    image_policy,
    launch_nonce,
    invocations,
    persist_before_allow,
    on_closing_observations,
    environment=None,
    timeout=15,
    close_timeout=8,
):
    """The V2 adapter; nothing calls it until qualification is complete.

    `on_closing_observations(tuple)` is required: it records late evidence and usage durably under
    the caller's real writer and lease state, and it runs even through cancellation and a failed
    cleanup, because an UNKNOWN cleanup never erases usage that was received. `before_engine_start`
    stays the separate accounting transaction behind the ACK. A completion packet also needs both
    retained processes to have exited successfully.
    """
    if kind_namespace not in ('trial', 'operation'):
        raise ValueError('unsupported_native_worker_namespace')
    hooks = _check_callbacks(before_engine_start, on_closing_observations)
    remaining = _seconds_left(request['deadline_at'])
    fences = _workspace_fences(kind_namespace, workspace_root, receipt, brain_id)
    owner = _new_session(
        (guardian_manifest, policy, image_policy),
        fences,
        launch_nonce,
        invocations,
        persist_before_allow,
        (timeout, close_timeout, remaining),
    )
    work = {'version': 1, 'config_pin': config_pin, 'workspace_root': str(workspace_root)}
    work.update(receipt=receipt, capability_hash=request['capability_hash'])
    if environment is None:
        environment = worker_environment(Path(receipt['path']))
    startup = {'kind': kind_namespace, 'request': work, 'environment': environment}
    inner = _execute_worker_loop(owner, startup, kind_namespace, hooks)
    async with aclosing(inner):
        async for packet in inner:
            try:
                yield packet
            except asyncio.CancelledError as cancel:
                await _throw_cancellation(inner, cancel)


def _new_session(launch, fences, launch_nonce, invocations, persist, clocks):
    """Build the owner from (manifest, policy, image policy) and (step, close, lifetime) seconds."""
    manifest, policy, image_policy = launch
    step, close, lifetime = clocks
    return GuardianSessionV2(
        manifest,
        policy,
        image_policy=image_policy,
        fences=[str(path) for path in fences],
        launch_nonce=launch_nonce,
        invocations=invocations,
        persist_before_allow=persist,
        timeout=step,
        close_timeout=close,
        lifetime_timeout=lifetime,
    )


async def execute_worker_qualification(boundary, *, before_engine_start, on_closing_observations):
    from improvement_native_parent import NativeParentBoundary

    if type(boundary) is not NativeParentBoundary or not hasattr(boundary, '_query_binding'):
        raise TypeError('retained_qualification_query_required')
    current = boundary._assert_query_current()
    execution = boundary._query_execution
    remaining = _seconds_left(execution['deadline_at'])
    hooks = _check_callbacks(before_engine_start, on_closing_observations)
    workspace = current['owner'].workspace.root
    query = boundary._query_binding
    brain_id = boundary.principal.brain_id
    fences = _fence_pair(workspace, workspace, brain_id, query.subject_id, query.attempt)
    pinned = execution['launch']
    launch = (pinned['guardian_manifest'], pinned['policy'], pinned['image_policy'])
    # Fresh nonces for this one run: the launch nonce first, then one per invocation purpose.
    launch_nonce = secrets.token_hex(32)
    invocations = [dict(purpose=purpose, nonce=secrets.token_hex(32)) for purpose in _V2_PURPOSES]
    owner = _new_session(
        launch, fences, launch_nonce, invocations, execution['persist'], (15, 8, remaining)
    )
    boundary._guardian = owner
    boundary._qualification._attach_native(owner, boundary)
    inner = _execute_worker_loop(owner, None, 'trial', hooks, boundary)
    async with aclosing(inner):
        async for packet in inner:
            try:
                yield packet
            except asyncio.CancelledError as cancel:
                await _throw_cancellation(inner, cancel)


async def _throw_cancellation(packets, error: BaseException) -> None:
    """Push the caller's cancellation into the inner loop, then keep raising it. A bare aclose would
    look like a normal close and let a nonzero exit status win over the cancellation."""
    try:
        await packets.athrow(error)
    except StopAsyncIteration:
        pass
    raise error


def _raise_first(outcomes, interruptions):
    """After both closing steps ran: a failure wins over a cancellation that came meanwhile."""
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    for interruption in interruptions:
        if interruption is not None:
            raise interruption


async def _execute_worker_loop(owner, startup, kind_namespace, hooks, boundary=None):
    before_engine_start, on_closing_observations = hooks
    in_hand = None
    saw_completion = cancelled = False
    try:
        if boundary is None:
            await owner.start(startup)
        else:
            await owner.start_qualification(boundary)
            boundary._owner_state = 'ACTIVE'
        while not saw_completion:
            # Until it is yielded, a packet is only ours: closing must still report it.
            in_hand = await owner.receive()
            body_type = in_hand['body']['type']
            if body_type == 'engine_start_requested':
                if boundary is not None:
                    boundary._engine_request_sequence = in_hand['sequence']
                gate, gate_cancel = await _owned(before_engine_start())
                _raise_first((gate,), (gate_cancel,))
                await owner.send_worker({'type': 'engine_start_ack', **owner._binding['identity']})
            delivered, in_hand = in_hand, None
            saw_completion = body_type == 'worker_complete'
            yield delivered
            if body_type == 'worker_error':
                raise RuntimeError(kind_namespace + '_worker_failed')
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        closed, close_cancel = await _owned(owner.aclose())
        observations = owner.closing_observations
        if in_hand is not None:
            extended = (*observations, _json_clone(in_hand))
            observations = tuple(sorted(extended, key=lambda item: item['sequence']))
        reported, report_cancel = await _owned(on_closing_observations(observations))
        _raise_first((closed, reported), (close_cancel, report_cancel))
        if saw_completion and not cancelled:
            codes = [
                getattr(owner, name, None) for name in ('_worker_exit_code', '_guardian_exit_code')
            ]
            if any(type(code) is not int or code != 0 for code in codes):
                raise RuntimeError(kind_namespace + '_worker_exit_failed')
