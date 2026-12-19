"""Host side of the V2 guardian session, checked against its consumer contract.

The engineering fixtures here stand in for the SDK: nothing in this file talks to an
account, a model or a real engine. The Windows suite launches a real base-Python
guardian and an inert worker stub that only runs a copy of cmd.exe.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import importlib
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import unittest
import time
import traceback
import threading
import socket
from collections import deque
from types import SimpleNamespace
from unittest.mock import patch

PACKET_FIELDS = {
    'version',
    'sequence',
    'source',
    'source_sequence',
    'launch_nonce',
    'worker_pid',
    'worker_birth',
    'body',
}
WINDOWS_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
WORKER_IDENTITY = {'worker_pid': 300, 'worker_birth': 400}


def component(test):
    transport = importlib.import_module('improvement_native_transport')
    test.assertTrue(hasattr(transport, 'GuardianSessionV2'), 'host guardian V2 consumer missing')
    return transport


def fixture_manifest(entrypoint):
    """A well-formed but fictional manifest; no file it names exists."""
    executable = {
        'path': r'C:\Python\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 1,
        'file_id_128': 'b' * 32,
    }
    dll = dict(executable, path=r'C:\Python\python312.dll')
    if entrypoint == 'guardian':
        main_file = 'improvement_native_lifetime.py'
    else:
        main_file = 'improvement_worker.py'
    source_files = {
        'improvement_native_bootstrap.py': 'c' * 64,
        'improvement_native_image.py': 'd' * 64,
        main_file: 'e' * 64,
    }
    return {
        'version': 1,
        'entrypoint': entrypoint,
        'runtime': {'executable': executable, 'dll': dll},
        'source': {'root': r'C:\source', 'files': source_files},
        'imports': {'site_packages': r'C:\packages', 'files': {}},
    }


async def persist(joined):
    return {'decision': 'allow', 'durable_evidence_hash': 'f' * 64}


def arguments():
    return {
        'image_policy': {'version': 1, 'path': r'C:\native\selected.exe', 'sha256': 'a' * 64},
        'fences': [r'C:\scratch\brain.lock', r'C:\scratch\attempt.lock'],
        'launch_nonce': '1' * 64,
        'invocations': [{'purpose': 'query', 'nonce': '2' * 64}],
        'timeout': 5,
        'close_timeout': 5,
        'lifetime_timeout': 30,
        'persist_before_allow': persist,
    }


def _fixture_policy():
    return {'version': 1, 'bootstrap': fixture_manifest('trial'), 'scratch': r'C:\scratch'}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode(
        'ascii'
    )


def _usage_event(**fields):
    return {'type': 'engine_event', 'event': {'type': 'usage', **fields}}


def _reset_queues(owner):
    owner._packets = deque()
    owner._pending_publish = {}
    owner._final_drained = None
    owner._available = asyncio.Event()
    owner._space = asyncio.Event()


def _arm_on_running_loop(owner):
    owner._loop = asyncio.get_running_loop()
    owner._deadline = owner._loop.time() + 30
    _reset_queues(owner)


def _recording_guard(closed):
    return SimpleNamespace(close=lambda: closed.append(True))


async def _wait_set(flag):
    """Poll a threading.Event from the event loop without blocking it."""
    while not flag.is_set():
        await asyncio.sleep(0.001)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _pin(path):
    """Identity of a real file as the native image guard reads it."""
    from improvement_native_image import ImageReadGuard
    import msvcrt

    with ImageReadGuard(path, _sha256(path)) as guard, open(path, 'rb') as reader:
        handle = msvcrt.get_osfhandle(reader.fileno())
        observed = guard.compare_file_handle(handle)['actual']
    pinned = {key: observed[key] for key in ('sha256', 'volume_serial_64', 'file_id_128')}
    pinned['path'] = path
    return pinned


def _repin(case, target):
    case.guardian['source']['files'][target.name] = _sha256(target)


class HostGuardianContractTests(unittest.TestCase):
    def session(self, **changes):
        transport = component(self)
        options = arguments()
        options.update(changes)
        return transport.GuardianSessionV2(
            fixture_manifest('guardian'), _fixture_policy(), **options
        )

    def test_constructor_never_acquires_files_sockets_handles_or_processes(self):
        transport = component(self)
        session_class = transport.GuardianSessionV2
        with (
            patch.object(
                transport, '_host_windows', side_effect=AssertionError('constructor native API')
            ),
            patch.object(
                transport.subprocess, 'Popen', side_effect=AssertionError('constructor Popen')
            ),
            patch('builtins.open', side_effect=AssertionError('constructor file')),
            patch('socket.socketpair', side_effect=AssertionError('constructor socket pair')),
            patch.object(
                session_class, '_prepare_guards', side_effect=AssertionError('constructor files')
            ),
            patch.object(session_class, '_pair', side_effect=AssertionError('constructor sockets')),
        ):
            owner = self.session()
        self.assertIsNone(owner._api)
        self.assertEqual(owner._guards, [])
        self.assertEqual(owner._socket_records, [])
        self.assertIsNone(owner._loop)
        self.assertIsNone(owner._process)

    def test_closed_construction_does_not_launch_or_claim_a_process_incarnation(self):
        transport = component(self)
        guardian = fixture_manifest('guardian')
        policy = _fixture_policy()
        options = arguments()
        owner = transport.GuardianSessionV2(guardian, policy, **options)
        # Mutating the caller's inputs afterwards must not reach the session.
        guardian['source']['files'].clear()
        policy['bootstrap']['entrypoint'] = 'guardian'
        options['image_policy']['sha256'] = '9' * 64
        options['invocations'].clear()
        self.assertFalse(owner.closed)
        self.assertIsNone(owner.worker_identity)
        self.assertIsNone(owner.guardian_identity)
        self.assertTrue(inspect.iscoroutinefunction(owner.start))
        self.assertTrue(inspect.iscoroutinefunction(owner.aclose))

    def test_sync_or_unbounded_authorization_callback_refuses(self):
        def sync_allow(value):
            return {'decision': 'allow'}

        for callback in (None, sync_allow):
            with self.subTest(callback=callback), self.assertRaises((ValueError, TypeError)):
                self.session(persist_before_allow=callback)
        for timeout in (True, math.inf, 0, 61):
            with self.subTest(timeout=timeout), self.assertRaises((ValueError, TypeError)):
                self.session(timeout=timeout)
        for lifetime in (True, math.inf, 0, 301):
            with (
                self.subTest(lifetime_timeout=lifetime),
                self.assertRaises((ValueError, TypeError)),
            ):
                self.session(lifetime_timeout=lifetime)

    def test_ambiguous_purposes_replayed_nonces_and_metadata_extra_fields_refuse(self):
        image_with_extra = dict(arguments()['image_policy'], config_pin={})
        two_queries = [
            {'purpose': 'query', 'nonce': '2' * 64},
            {'purpose': 'query', 'nonce': '3' * 64},
        ]
        refused = (
            {'image_policy': image_with_extra},
            {'launch_nonce': '2' * 64},
            {'invocations': [{'purpose': 'ambient', 'nonce': '3' * 64}]},
            {'invocations': two_queries},
        )
        for change in refused:
            with self.subTest(change=change), self.assertRaises((ValueError, TypeError)):
                self.session(**change)

    def test_guardian_manifest_cannot_select_worker_or_cross_runtime(self):
        transport = component(self)
        worker_manifest = fixture_manifest('trial')
        crossed_runtime = fixture_manifest('guardian')
        crossed_runtime['runtime']['dll']['file_id_128'] = '9' * 32
        for guardian in (worker_manifest, crossed_runtime):
            with (
                self.subTest(guardian=guardian['entrypoint']),
                self.assertRaises((ValueError, TypeError)),
            ):
                transport.GuardianSessionV2(guardian, _fixture_policy(), **arguments())

    def test_existing_v1_entrypoint_remains_available(self):
        transport = component(self)
        self.assertTrue(inspect.isasyncgenfunction(transport.execute_worker))
        self.assertTrue(inspect.isasyncgenfunction(transport.execute_worker_v2))

    def test_control_decode_refuses_duplicate_keys_noncanonical_extra_and_foreign_binding(self):
        transport = component(self)
        decode = transport._decode_guardian_control2
        sealed = {
            'version': 2,
            'type': 'stdio_sealed',
            'sequence': 2,
            'launch_nonce': '1' * 64,
            'worker_pid': 300,
            'worker_birth': 400,
            'all_data_pipes_closed': True,
        }
        expected = {
            'launch_nonce': '1' * 64,
            'expected_sequence': 2,
            'invocations': arguments()['invocations'],
            'worker_identity': dict(WORKER_IDENTITY),
        }
        decoded = decode(_canonical(sealed), **expected)
        self.assertEqual(decoded, sealed)
        # The decoded value is a fresh copy every time.
        decoded['worker_pid'] = 1
        self.assertEqual(decode(_canonical(sealed), **expected), sealed)
        too_deep = b'{"x":' + b'[' * 33 + b'0' + b']' * 33 + b'}'
        malformed = (
            b' ' + _canonical(sealed),
            _canonical(sealed)[:-1] + b',"version":2}',
            _canonical({**sealed, 'sequence': True}),
            _canonical({**sealed, 'version': 2.0}),
            _canonical({**sealed, 'worker_birth': 401}),
            _canonical({**sealed, 'unexpected': 'private'}),
            _canonical({**sealed, 'all_data_pipes_closed': 1}),
            too_deep,
        )
        for packet in malformed:
            with self.subTest(packet=packet[:40]), self.assertRaises((ValueError, OSError)):
                decode(packet, **expected)

    def test_distinct_real_file_owners_all_close_despite_recycled_python_ids(self):
        owner = self.session()
        with tempfile.TemporaryFile() as backing:
            # Each dup is its own native owner. A recycled Python id of an already
            # closed wrapper must never let the session skip closing a new one.
            for _ in range(128):
                reader = os.fdopen(os.dup(backing.fileno()), 'rb')
                owner._close_stream(reader)
                self.assertTrue(reader.closed, 'new native file owner was skipped')
                del reader


class HostGuardianFlowTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        transport = component(self)
        return transport.GuardianSessionV2(
            fixture_manifest('guardian'), _fixture_policy(), **arguments()
        )

    def local_owner(self):
        session = self.owner()
        _arm_on_running_loop(session)
        session._offer = None
        return session

    async def test_cancelled_thread_task_never_releases_guards_or_disappears_on_retry(self):
        transport = component(self)
        session = self.local_owner()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        closed = []
        session._guards.append(_recording_guard(closed))

        def blocking_work():
            started.set()
            release.wait(8)
            finished.set()

        operation = session._task(asyncio.to_thread(blocking_work))
        try:
            await _wait_set(started)
            operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertFalse(finished.is_set())
            # The thread is still running, so every close attempt must refuse.
            for _ in range(2):
                with self.assertRaises(transport.GuardianSessionV2CleanupError):
                    await session.aclose()
                self.assertFalse(session.closed)
                self.assertEqual(closed, [])
                self.assertIn(operation, session._tasks)
        finally:
            release.set()
            await _wait_set(finished)
            transport._HOST_V2_RETAINED.discard(session)

    async def test_cancelled_actual_control_receive_is_sticky_unknown(self):
        transport = component(self)
        session = self.local_owner()
        endpoints = session._pair('control')
        closed = []
        session._guards.append(_recording_guard(closed))
        session._guardian_task = session._task(session._guardian_loop())
        try:
            await asyncio.sleep(0.01)
            session._guardian_task.cancel()
            await asyncio.gather(session._guardian_task, return_exceptions=True)
            for _ in range(2):
                with self.assertRaises(transport.GuardianSessionV2CleanupError):
                    await session.aclose()
                self.assertFalse(session.closed)
                self.assertEqual(closed, [])
                self.assertIn(session._guardian_task, session._tasks)
        finally:
            for endpoint in endpoints:
                if endpoint.fileno() >= 0:
                    endpoint.close()
            transport._HOST_V2_RETAINED.discard(session)

    async def test_actual_socket_configuration_failure_keeps_both_endpoint_owners(self):
        session = self.local_owner()
        real_socketpair = socket.socketpair
        created = []

        def tracked_socketpair():
            pair = real_socketpair()
            created.extend(pair)
            return pair

        try:
            with (
                patch.object(socket, 'socketpair', side_effect=tracked_socketpair),
                patch.object(
                    socket.socket,
                    'set_inheritable',
                    side_effect=OSError('engineering_configuration_failure'),
                ),
                self.assertRaises(OSError),
            ):
                session._pair('control')
            await session.aclose()
            self.assertTrue(session.closed)
            self.assertEqual(len(created), 2)
            self.assertTrue(all(endpoint.fileno() < 0 for endpoint in created))
        finally:
            for endpoint in created:
                if endpoint.fileno() >= 0:
                    endpoint.close()

    async def test_slow_consumer_and_close_preserve_bounded_defensive_observations(self):
        session = self.owner()
        _reset_queues(session)
        session._worker_identity = dict(WORKER_IDENTITY)
        for index in range(15):
            await session._publish('worker', index + 1, _usage_event(index=index))
        # The queue is full now: the next worker and guardian packets have to wait.
        worker = asyncio.create_task(session._publish('worker', 16, _usage_event(index=15)))
        guardian = asyncio.create_task(session._publish('guardian', 1, {'type': 'image_observed'}))
        await asyncio.sleep(0)
        self.assertFalse(worker.done())
        self.assertFalse(guardian.done())
        self.assertEqual(len(session.closing_observations), 17)
        session._stop()
        self.assertEqual(await asyncio.gather(worker, guardian), [False, False])
        await session._publish('guardian', 2, {'type': 'drained'})
        observed = session.closing_observations
        self.assertEqual(len(observed), 18)
        self.assertEqual([packet['sequence'] for packet in observed], list(range(1, 19)))
        engine_events = [p for p in observed if p['body']['type'] == 'engine_event']
        self.assertEqual(len(engine_events), 16)
        # Observations are handed out as copies.
        observed[0]['body']['event'].clear()
        self.assertEqual(session.closing_observations[0]['body']['event']['type'], 'usage')

    async def test_guardian_terminal_without_worker_completion_refuses_after_queued_usage(self):
        transport = component(self)
        session = self.owner()
        _arm_on_running_loop(session)
        session._worker_identity = dict(WORKER_IDENTITY)
        session.native_drained = True
        session._guardian_task = asyncio.create_task(asyncio.sleep(0))
        await session._guardian_task
        await session._publish('worker', 1, _usage_event(tokens=3))
        await session._publish('guardian', 2, {'type': 'drained'})
        self.assertEqual(len(session.closing_observations), 2)
        first = await session.receive()
        self.assertEqual(first['body']['event']['tokens'], 3)
        second = await session.receive()
        self.assertEqual(second['body']['type'], 'drained')
        with self.assertRaises(transport.GuardianSessionV2Error):
            await asyncio.wait_for(session.receive(), 0.05)
        self.assertFalse(session._worker_complete)

    async def test_actual_short_file_writes_complete_public_bootstrap_and_zero_none_refuse(self):
        session = self.owner()
        payload = b'bootstrap-framing\x00' + bytes(range(256)) * 4

        class ShortWriter:
            """Writes at most 17 bytes a call; the second call may report `failure`."""

            def __init__(self, file, failure=None):
                self.file = file
                self.failure = failure
                self.calls = 0

            def write(self, data):
                self.calls += 1
                if self.calls == 2 and self.failure is not False:
                    return self.failure
                return self.file.write(data[:17])

            def flush(self):
                self.file.flush()

        with tempfile.TemporaryFile() as sink:
            writer = ShortWriter(sink, False)
            session._process = SimpleNamespace(stdin=writer)
            session._write_public(payload)
            sink.seek(0)
            self.assertEqual(sink.read(), payload)
            self.assertGreater(writer.calls, 1)
        for failure in (0, None):
            with self.subTest(failure=failure), tempfile.TemporaryFile() as sink:
                session._process = SimpleNamespace(stdin=ShortWriter(sink, failure))
                with self.assertRaises(OSError):
                    session._write_public(payload)

    async def test_iterator_cancel_settles_accounting_then_preserves_received_and_queued_packets(
        self,
    ):
        transport = component(self)
        accounting_entered = asyncio.Event()
        accounting_release = asyncio.Event()
        closing_entered = asyncio.Event()
        closing_release = asyncio.Event()
        retained = []

        class StartRequestedSession:
            def __init__(self, *args, **kwargs):
                self.closed = False

            async def start(self, startup):
                pass

            async def receive(self):
                return {'sequence': 1, 'body': {'type': 'engine_start_requested'}}

            async def send_worker(self, body):
                raise AssertionError('cancelled accounting must not ACK')

            async def aclose(self):
                self.closed = True

            @property
            def closing_observations(self):
                queued_usage = {'sequence': 2, 'body': _usage_event(tokens=3)}
                return (queued_usage,)

        async def slow_accounting():
            accounting_entered.set()
            await accounting_release.wait()

        async def slow_closing(observations):
            retained.extend(observations)
            closing_entered.set()
            await closing_release.wait()

        with patch.object(transport, 'GuardianSessionV2', StartRequestedSession):
            iterator = transport.execute_worker_v2(
                'trial',
                {'deadline_at': time.time() + 30, 'capability_hash': 'c' * 64},
                {'trial_id': 'engineering', 'attempt': 1, 'path': r'C:\scratch'},
                config_pin={},
                workspace_root=r'C:\scratch',
                brain_id='engineering',
                before_engine_start=slow_accounting,
                guardian_manifest={},
                policy={},
                image_policy={},
                launch_nonce='1' * 64,
                invocations=[],
                persist_before_allow=persist,
                on_closing_observations=slow_closing,
                environment={},
            )
            reading = asyncio.create_task(anext(iterator))
            await accounting_entered.wait()
            # A cancel during accounting waits for accounting to settle...
            reading.cancel()
            await asyncio.sleep(0)
            self.assertFalse(reading.done())
            accounting_release.set()
            # ...and a second cancel waits for the closing evidence to be kept.
            await closing_entered.wait()
            reading.cancel()
            await asyncio.sleep(0)
            self.assertFalse(reading.done())
            closing_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await reading
            self.assertEqual([packet['sequence'] for packet in retained], [1, 2])
            self.assertEqual(retained[1]['body']['event']['tokens'], 3)


# Engineering worker run by the real guardian. It adopts the private channel, walks
# the four declared image invocations against an inert cmd.exe copy, asks for the
# engine start, then reports one marker event and completes. Its marker event line
# is replaced by text in other suites, so keep that dict literal exactly as it is.
_WORKER_STUB = r"""import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys

from improvement_native_protocol import decode_startup2, worker_binding
from improvement_private_channel import PrivateWorkerChannelV2
from improvement_native_capture import NativeDebugInvocation
from improvement_image_channel import ImageMetadataChannel

startup = decode_startup2(sys.stdin.buffer.readline(8 * 1024 * 1024 + 1))
os.environ.clear()
os.environ.update(startup['environment'])
binding = worker_binding(startup)
shared = socket.fromshare(base64.b64decode(startup['private_share'], validate=True))
shared.setblocking(False)
private = None
CREATE_FLAGS = 0x08000006


def canonical(value):
    text = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return text.encode('utf-8')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


async def send(body):
    await private.send(body)


async def receive():
    packet = await private.receive()
    return packet['body']


class Child:
    def __init__(self, popen):
        self.popen = popen
        self.pid = popen.pid

    async def wait(self):
        return await asyncio.to_thread(self.popen.wait)

    async def aclose(self):
        await self.wait()


async def opener(argv, **kwargs):
    popen = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=kwargs['creationflags'],
        env=dict(os.environ),
        cwd=os.getcwd(),
    )
    return Child(popen)


async def run_image(item):
    argv = [SELECTED, '/d', '/c', 'echo INERT_HOST_V2_MARKER']
    proof = {}

    def validate(create_args):
        if create_args[1] != subprocess.list2cmdline(argv) or create_args[5] != CREATE_FLAGS:
            return False
        proof.update(
            version=1,
            basis='engineering_actual_create_arguments',
            argv_hash=digest(canonical(argv)),
            command_hash=digest(create_args[1].encode('utf-8')),
        )
        return True

    image_socket = socket.fromshare(base64.b64decode(item['share'], validate=True))
    channel = ImageMetadataChannel(
        image_socket,
        role='worker',
        nonce=item['nonce'],
        worker_pid=startup['worker_pid'],
        worker_birth=startup['worker_birth'],
        timeout=8,
        close_timeout=8,
    )

    async def acknowledge(frame):
        await send(
            {
                'type': 'dispatch_observed',
                'purpose': item['purpose'],
                'nonce': item['nonce'],
                'native_pid': frame['native_pid'],
                'native_birth': frame['native_birth'],
                'dispatch': proof,
                'dispatch_hash': digest(canonical(proof)),
            }
        )
        return await channel.exchange(frame)

    purpose = 'sdk_query' if item['purpose'] == 'query' else 'isolated_preflight'
    try:
        async with NativeDebugInvocation(
            opener,
            purpose=purpose,
            nonce=item['nonce'],
            validate_create=validate,
            image_ack=acknowledge,
        ) as capture:
            child = await capture.open_process(argv)
            await child.wait()
    finally:
        await channel.aclose()


async def main():
    global private
    private = PrivateWorkerChannelV2(
        shared, binding=binding, role='worker', timeout=8, close_timeout=8
    )
    await send({'type': 'endpoints_adopted'})
    images = startup['images']
    for item in images[:2]:
        await run_image(item)
    identity = binding['identity']
    capability = startup['request']['capability_hash']
    await send({'type': 'worker_ready', **identity, 'capability_hash': capability})
    await run_image(images[2])
    await run_image(images[3])
    await send({'type': 'engine_start_requested', **identity})
    if (await receive()) != {'type': 'engine_start_ack', **identity}:
        raise ValueError('ACK')
    marker = {'type':'engineering_marker','content':'PRIVATE_ENGINE_MARKER'}
    await send({'type': 'engine_event', **identity, 'event': marker})
    await send({'type': 'worker_complete', **identity, 'fixture_events': [], 'tool_denials': []})
    await private.aclose()


asyncio.run(main())
"""

_WORKER_CLOSE = '    await private.aclose()\n\n\nasyncio.run(main())\n'

_COPIED_SOURCES = (
    'improvement_native_bootstrap.py',
    'improvement_native_lifetime.py',
    'improvement_native_image.py',
    'improvement_fixed_worker_launch.py',
    'improvement_native_capture.py',
    'improvement_native_capture_win32.py',
    'improvement_image_channel.py',
    'improvement_blobs.py',
    'improvement_native_protocol.py',
    'improvement_private_channel.py',
)


@unittest.skipUnless(
    os.name == 'nt', 'Actual independent base-Python guardian and engineering worker'
)
class HostGuardianWindowsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = component(self)
        from improvement_native_bootstrap import _runtime_paths
        from improvement_sandbox import worker_environment

        # A short temp root keeps every guarded path well inside MAX_PATH.
        local_app_data = os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local'))
        self.temp = tempfile.TemporaryDirectory(prefix='jh2-', dir=Path(local_app_data) / 'Temp')
        self.root = Path(self.temp.name)
        self.source = self.root / 's'
        self.packages = self.root / 'p'
        self.source.mkdir()
        self.packages.mkdir()
        for folder in ('win32', 'win32/lib', 'pywin32_system32'):
            (self.packages / folder).mkdir(exist_ok=True)
        self.scratch = self.root / 'scratch'
        self.scratch.mkdir()
        self.private_home = self.root / 'PRIVATE_AUTH_HOME'
        self.private_home.mkdir()
        self.selected = self.root / 'inert.exe'
        shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', self.selected)
        for name in _COPIED_SOURCES:
            shutil.copyfile(SERVER / name, self.source / name)
        worker_text = 'SELECTED=' + repr(str(self.selected)) + '\n' + _WORKER_STUB
        (self.source / 'improvement_worker.py').write_text(worker_text, encoding='utf-8')

        source_digests = {path.name: _sha256(path) for path in self.source.iterdir()}
        runtime = {name: _pin(path) for name, path in _runtime_paths().items()}
        self.guardian = {
            'version': 1,
            'entrypoint': 'guardian',
            'runtime': runtime,
            'source': {'root': str(self.source), 'files': source_digests},
            'imports': {'site_packages': str(self.packages), 'files': {}},
        }
        self.policy = {
            'version': 1,
            'scratch': str(self.scratch),
            'bootstrap': dict(self.guardian, entrypoint='trial'),
        }
        self.invocations = [
            {'purpose': purpose, 'nonce': str(position + 2) * 64}
            for position, purpose in enumerate(WINDOWS_PURPOSES)
        ]
        self.joins = []
        self.packets = []
        self.owners = []
        self.options = {
            'image_policy': {
                'version': 1,
                'path': str(self.selected),
                'sha256': _sha256(self.selected),
            },
            'fences': [str(self.root / 'brain.lock'), str(self.root / 'attempt.lock')],
            'launch_nonce': '1' * 64,
            'invocations': self.invocations,
            'timeout': 12,
            'close_timeout': 8,
            'lifetime_timeout': 30,
            'persist_before_allow': self.persist,
        }
        self.identity = {'trial_id': 'engineering', 'attempt': 1, 'input_hash': 'a' * 64}
        request = {
            'version': 1,
            'config_pin': {'engineering': True},
            'workspace_root': str(self.root),
            'receipt': {**self.identity, 'path': str(self.scratch)},
            'capability_hash': 'c' * 64,
        }
        self.startup = {
            'kind': 'trial',
            'request': request,
            'environment': worker_environment(self.scratch, auth_home=self.private_home),
        }
        self.addAsyncCleanup(self.cleanup)

    async def persist(self, joined):
        self.joins.append(copy.deepcopy(joined))
        self.assertEqual(joined['dispatch']['basis'], 'engineering_actual_create_arguments')
        # Mutating what we were handed must not change what the session recorded.
        joined['native_pid'] = 1
        joined['dispatch']['basis'] = 'caller_mutation'
        return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

    def owner(self, **changes):
        options = dict(self.options)
        options.update(changes)
        session = self.mod.GuardianSessionV2(self.guardian, self.policy, **options)
        self.owners.append(session)
        return session

    async def cleanup(self):
        for session in self.owners:
            try:
                await session.aclose()
            except BaseException:
                self.cleanup_diagnostic(session)
                raise
        self.temp.cleanup()

    def cleanup_diagnostic(self, owner):
        # Only function names, line numbers and flags: never private startup or stderr.
        task = owner._cleanup_task
        error = task.exception() if task and task.done() else None
        frames = []
        if error:
            frames = [
                (frame.name, frame.lineno) for frame in traceback.extract_tb(error.__traceback__)
            ]
        control_done = owner._guardian_task.done() if owner._guardian_task else None
        print(
            'HOST_V2_CLEANUP',
            type(error).__name__,
            frames,
            'drained',
            owner.native_drained,
            'stopped',
            owner._stopped,
            'control_done',
            control_done,
            'failure_type',
            type(owner._failure).__name__,
        )

    async def finalize_unknown_engineering_resources(self, owner, children):
        # A fixture-only finalizer, NOT proof of product cleanup. Every child comes
        # from this test's own Popen return value, never from a PID lookup.
        for child in children:
            if child.stdin and not child.stdin.closed:
                child.stdin.close()
            await asyncio.to_thread(child.wait, timeout=8)
        pending = [task for task in owner._tasks if not task.done()]
        if pending:
            _, still_pending = await asyncio.wait(pending, timeout=8)
            self.assertFalse(still_pending)
        for record in owner._socket_records:
            if record['socket'].fileno() >= 0:
                record['socket'].close()
        for child in children:
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream and not stream.closed:
                    stream.close()
            if not child._handle.closed:
                child._handle.Close()
        for guard in reversed(owner._guards):
            guard.close()
        self.mod._HOST_V2_RETAINED.discard(owner)

    async def _receive_until(self, session, last_type):
        """Collect packets, ACK the engine start, and stop after `last_type` arrives."""
        while True:
            packet = await session.receive()
            self.packets.append(packet)
            kind = packet['body']['type']
            if kind == 'engine_start_requested' and last_type != kind:
                await session.send_worker({'type': 'engine_start_ack', **self.identity})
            if kind == last_type:
                return

    async def consume(self, owner):
        while True:
            packet = await owner.receive()
            self.packets.append(packet)
            self.assertEqual(packet['sequence'], len(self.packets))
            self.assertEqual(set(packet), PACKET_FIELDS)
            kind = packet['body']['type']
            if kind == 'engine_start_requested':
                await owner.send_worker({'type': 'engine_start_ack', **self.identity})
            if kind == 'worker_complete':
                break
        try:
            await owner.aclose()
        except BaseException:
            self.cleanup_diagnostic(owner)
            raise

    def _saw_engine_event(self):
        return any(packet['body']['type'] == 'engine_event' for packet in self.packets)

    async def test_partial_public_bootstrap_failure_supplies_stdin_eof_but_never_claims_drain(self):
        session = self.mod.GuardianSessionV2(self.guardian, self.policy, **self.options)

        def write_two_bytes_then_fail(raw):
            session._process.stdin.write(raw[:2])
            session._process.stdin.flush()
            raise OSError('engineering_partial_bootstrap')

        try:
            with (
                patch.object(session, '_write_public', side_effect=write_two_bytes_then_fail),
                self.assertRaises(self.mod.GuardianSessionV2CleanupError),
            ):
                await session.start(self.startup)
            self.assertTrue(
                session._process.stdin.closed, 'partial framed bootstrap requires owned EOF'
            )
            await asyncio.to_thread(session._process.wait, timeout=8)
            self.assertFalse(session.closed)
            self.assertFalse(session.native_drained)
            self.assertTrue(session._guards)
            with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                await session.aclose()
        finally:
            children = [session._process] if session._process else []
            await self.finalize_unknown_engineering_resources(session, children)

    async def test_actual_popen_success_then_boundary_exception_retains_acquisition_unknown(self):
        session = self.mod.GuardianSessionV2(self.guardian, self.policy, **self.options)
        real_popen = self.mod.subprocess.Popen
        children = []

        def spawn_then_fail(*args, **kwargs):
            children.append(real_popen(*args, **kwargs))
            raise OSError('engineering_after_actual_popen_success')

        try:
            with (
                patch.object(self.mod.subprocess, 'Popen', side_effect=spawn_then_fail),
                self.assertRaises(self.mod.GuardianSessionV2CleanupError),
            ):
                await session.start(self.startup)
            self.assertEqual(len(children), 1)
            self.assertIsNone(session._process)
            self.assertFalse(session.closed)
            self.assertTrue(session._guards)
            with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                await session.aclose()
        finally:
            await self.finalize_unknown_engineering_resources(session, children)

    async def test_true_three_actor_private_startup_join_and_actual_terminal_drain(self):
        session = self.owner()
        # The constructor took its own snapshot, so these edits must not matter.
        self.guardian['source']['files']['improvement_worker.py'] = '0' * 64
        self.options['image_policy']['sha256'] = '0' * 64
        api = self.mod._host_windows()
        real_duplicate = api.duplicate
        duplicated_from = []

        def record_duplicate(*args):
            duplicated_from.append(args[0])
            return real_duplicate(*args)

        with patch.object(api, 'duplicate', side_effect=record_duplicate):
            await session.start(self.startup)
        self.assertEqual(len(duplicated_from), 4)
        guardian_handle = int(session._process._handle)
        self.assertTrue(all(handle == guardian_handle for handle in duplicated_from))
        guardian_pid = session.guardian_identity['guardian_pid']
        self.assertNotEqual(guardian_pid, os.getpid())
        self.assertNotEqual(session.worker_identity['worker_pid'], guardian_pid)
        await self.consume(session)
        joined_purposes = [join['purpose'] for join in self.joins]
        self.assertEqual(joined_purposes, [item['purpose'] for item in self.invocations])
        self.assertTrue(session.closed)
        for fence in self.options['fences']:
            native_dir = Path(fence + '.native')
            self.assertFalse(native_dir.exists() and any(native_dir.iterdir()))
        self.assertTrue(self._saw_engine_event())

    async def test_pending_durable_append_cannot_authorize_after_close(self):
        append_started = asyncio.Event()
        append_release = asyncio.Event()

        async def slow_append(joined):
            self.joins.append(joined)
            append_started.set()
            await append_release.wait()
            return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

        session = self.owner(persist_before_allow=slow_append)
        await session.start(self.startup)
        await asyncio.wait_for(append_started.wait(), 8)
        closing = asyncio.create_task(session.aclose())
        await asyncio.sleep(0.01)
        append_release.set()
        await closing
        self.assertTrue(session.closed)
        self.assertFalse(self._saw_engine_event())

    async def test_ambiguous_stop_send_needs_actual_drain_and_preserves_real_guardian_exit_code(
        self,
    ):
        append_started = asyncio.Event()
        append_release = asyncio.Event()

        async def slow_append(joined):
            append_started.set()
            await append_release.wait()
            return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

        # This engineering guardian exits with 17, but only after its real native drain.
        lifetime = self.source / 'improvement_native_lifetime.py'
        with lifetime.open('a', encoding='utf-8') as script:
            script.write('\nif __name__ == "__main__": raise SystemExit(17)\n')
        _repin(self, lifetime)
        session = self.owner(persist_before_allow=slow_append)
        await session.start(self.startup)
        await asyncio.wait_for(append_started.wait(), 8)
        real_send = session._send_command

        async def stop_then_report_failure(kind, **extra):
            result = await real_send(kind, **extra)
            if kind == 'stop':
                append_release.set()
                raise OSError('engineering_post_send_ambiguity')
            return result

        try:
            with patch.object(session, '_send_command', side_effect=stop_then_report_failure):
                await session.aclose()
        finally:
            append_release.set()
            # The guardian reader survives the failed send and still sees the drain.
            await asyncio.wait_for(session._drained_event.wait(), 8)
        self.assertTrue(session.closed)
        self.assertEqual(session._process.returncode, 17)

    async def test_completed_worker_gets_bounded_natural_drain_before_any_stop(self):
        release_file = self.scratch / 'engineering-release'
        worker = self.source / 'improvement_worker.py'
        held_close = (
            '    while not os.path.exists('
            + repr(str(release_file))
            + '):\n        await asyncio.sleep(.005)\n'
            + _WORKER_CLOSE
        )
        worker_text = worker.read_text(encoding='utf-8')
        worker.write_text(worker_text.replace(_WORKER_CLOSE, held_close), encoding='utf-8')
        _repin(self, worker)
        session = self.owner()
        await session.start(self.startup)
        await self._receive_until(session, 'worker_complete')
        self.assertFalse(session.native_drained)
        self.assertFalse(session._api.terminal(session._slots['process'].value))
        drained_at_stop = []
        real_send = session._send_command

        async def record_stop(kind, **extra):
            if kind == 'stop':
                drained_at_stop.append(session.native_drained)
            return await real_send(kind, **extra)

        with patch.object(session, '_send_command', side_effect=record_stop):
            closing = asyncio.create_task(session.aclose())
            try:
                await asyncio.sleep(0.025)
                self.assertEqual(
                    drained_at_stop,
                    [],
                    'completed live worker was stopped before bounded natural drain',
                )
            finally:
                release_file.write_bytes(b'engineering-only')
                await closing
        self.assertTrue(session.native_drained)
        self.assertTrue(session.closed)
        self.assertEqual(drained_at_stop, [])

    async def test_before_engine_accounting_ack_remains_separate_from_image_authorization(self):
        session = self.owner()
        await session.start(self.startup)
        await self._receive_until(session, 'engine_start_requested')
        self.assertEqual([join['purpose'] for join in self.joins], list(WINDOWS_PURPOSES))
        await session.aclose()
        self.assertFalse(self._saw_engine_event())


if __name__ == '__main__':
    unittest.main()
