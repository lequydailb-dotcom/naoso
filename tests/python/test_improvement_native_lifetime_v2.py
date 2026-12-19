"""Guardian v2 driven by engineering fixtures only.

No SDK, model or account takes part, and nothing is registered with the runtime.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import base64
import hashlib
import importlib
import io
import json
import math
import os
import shutil
import socket
import struct
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

NONCE = 'a' * 64
INVOCATION = 'b' * 64
MARKER = b'OWNED_NATIVE_MARKER'
MAX_FRAME = 65536
STDOUT_READ = 16384
CREATE_NO_WINDOW = 0x08000000
COPIED_MODULES = (
    'improvement_native_image.py',
    'improvement_native_capture.py',
    'improvement_native_capture_win32.py',
    'improvement_image_channel.py',
)
PIN_FIELDS = ('sha256', 'volume_serial_64', 'file_id_128')
RUNS_REAL_GUARDIAN = os.name == 'nt' and sys.flags.isolated


class LookalikeStr(str):
    """A str subclass: close to text, but never trusted as an authority value."""


def sample_policy():
    python_pin = {
        'path': r'C:\Python\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 1,
        'file_id_128': 'b' * 32,
    }
    runtime = {'executable': python_pin, 'dll': dict(python_pin, path=r'C:\Python\python312.dll')}
    pinned_sources = {
        'improvement_native_bootstrap.py': 'c' * 64,
        'improvement_native_image.py': 'd' * 64,
        'improvement_worker.py': 'e' * 64,
    }
    bootstrap = {
        'version': 1,
        'entrypoint': 'trial',
        'runtime': runtime,
        'source': {'root': r'C:\source', 'files': pinned_sources},
        'imports': {'site_packages': r'C:\packages', 'files': {}},
    }
    return {'version': 1, 'scratch': r'C:\scratch', 'bootstrap': bootstrap}


def sample_arguments():
    return dict(
        image_policy={'version': 1, 'path': r'C:\selected.exe', 'sha256': 'd' * 64},
        fences=[r'C:\scratch\brain.lock', r'C:\scratch\attempt.lock'],
        launch_nonce=NONCE,
        invocations=[{'purpose': 'query', 'nonce': INVOCATION}],
        timeout=3,
        close_timeout=3,
    )


def load_lifetime(case):
    module = importlib.import_module('improvement_native_lifetime')
    case.assertTrue(hasattr(module, 'GuardianV2'), 'guardian-first canonical v2 owner missing')
    return module


def framed(value):
    """Canonical ASCII JSON preceded by its length as a 4-byte big-endian integer."""
    text = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    payload = text.encode('ascii')
    return struct.pack('!I', len(payload)) + payload


def startup_line(value):
    """Same canonical JSON, but as one line ending in a newline and with no length prefix."""
    return framed(value)[4:] + b'\n'


async def read_frame(sock):
    event_loop = asyncio.get_running_loop()

    async def take(count):
        pending = bytearray()
        while len(pending) < count:
            piece = await event_loop.sock_recv(sock, count - len(pending))
            if not piece:
                raise EOFError('fixture peer closed')
            pending.extend(piece)
        return bytes(pending)

    (length,) = struct.unpack('!I', await take(4))
    if length <= 0 or length > MAX_FRAME:
        raise AssertionError('fixture bounded frame')
    return json.loads(await take(length))


class GuardianV2ContractTests(unittest.TestCase):
    def assert_rejected(self, build, errors=(ValueError, TypeError)):
        with self.assertRaises(errors):
            build()

    def test_private_dispatch_fields_and_lookalike_values_are_rejected(self):
        guardian_cls = load_lifetime(self).GuardianV2
        private_fields = ({'argv': ['private']}, {'env': {}}, {'config': {}}, {'model': 'private'})
        for extra in private_fields:
            with self.subTest(extra=extra):
                self.assert_rejected(
                    lambda: guardian_cls({**sample_policy(), **extra}, **sample_arguments())
                )

        query = {'purpose': 'query', 'nonce': INVOCATION}
        leaky_image_policy = dict(sample_arguments()['image_policy'], auth_home=r'C:\private')
        broken = (
            {'launch_nonce': True},
            {'launch_nonce': LookalikeStr(NONCE)},
            {'timeout': math.inf},
            {'close_timeout': True},
            {'invocations': []},
            {'invocations': [{'purpose': 'other', 'nonce': INVOCATION}]},
            {'invocations': [query] * 2},
            {'image_policy': leaky_image_policy},
            {'fences': [r'C:\scratch\brain.lock'] * 2},
        )
        for override in broken:
            options = sample_arguments()
            options.update(override)
            with self.subTest(change=override):
                self.assert_rejected(lambda: guardian_cls(sample_policy(), **options))

    def test_building_a_guardian_spawns_nothing_and_copies_its_policy(self):
        lifetime = load_lifetime(self)
        spawn_guard = AssertionError('constructor must not spawn')
        with patch('subprocess.Popen', side_effect=spawn_guard):
            policy = sample_policy()
            guardian = lifetime.GuardianV2(policy, **sample_arguments())
            policy['bootstrap']['entrypoint'] = 'operation'
            self.assertFalse(guardian.closed)
            self.assertEqual(guardian.state, 'fresh')

    def test_startup2_reader_refuses_duplicates_private_fields_depth_and_types(self):
        lifetime = load_lifetime(self)
        self.assertTrue(
            hasattr(lifetime, 'read_guardian_startup2'), 'closed guardian startup2 reader missing'
        )
        startup = dict(
            version=2,
            type='guardian_startup2',
            control_share=base64.b64encode(b'fixture').decode(),
            policy=sample_policy(),
            **sample_arguments(),
            lifetime_timeout=300,
        )
        good_line = startup_line(startup)
        decoded = lifetime.read_guardian_startup2(io.BytesIO(good_line))
        self.assertEqual(decoded, startup)
        # The reader returns a copy that the caller may change freely.
        decoded['policy']['bootstrap']['entrypoint'] = 'operation'
        self.assertEqual(startup['policy']['bootstrap']['entrypoint'], 'trial')

        too_deep = b'{"x":' + b'[' * 30 + b'0' + b']' * 30 + b'}\n'
        refused_lines = (
            good_line[:-1],
            b'{"version":2,"version":2}\n',
            too_deep,
            startup_line(dict(startup, argv=['private'])),
            startup_line(dict(startup, version=True)),
            startup_line(dict(startup, control_share='invalid!')),
        )
        for line in refused_lines:
            with self.subTest(size=len(line)):
                with self.assertRaises((ValueError, OSError, TypeError)):
                    lifetime.read_guardian_startup2(io.BytesIO(line))

    def test_legacy_main_reads_one_packet_and_routes_it_without_v2_authority(self):
        lifetime = load_lifetime(self)
        self.assertTrue(
            hasattr(lifetime, 'guardian_main'), 'versioned guardian startup routing missing'
        )
        legacy = {'pid': 123, 'locks': [r'C:\a.lock', r'C:\b.lock'], 'suspended': False}
        piped_input = io.BytesIO(json.dumps(legacy).encode() + b'\nUNREAD\n')
        handed_over = []
        with (
            patch.object(sys, 'stdin', SimpleNamespace(buffer=piped_input)),
            patch.object(lifetime, 'supervise', side_effect=handed_over.append),
        ):
            lifetime.guardian_main()
        self.assertEqual(handed_over, [legacy])
        # One line was taken; the rest stays for whoever reads next.
        self.assertEqual(piped_input.read(), b'UNREAD\n')

    def test_lifetime_budget_allows_234_seconds_and_refuses_open_ended_values(self):
        guardian_cls = load_lifetime(self).GuardianV2
        accepted = guardian_cls(sample_policy(), **sample_arguments(), lifetime_timeout=234)
        self.assertEqual(accepted.state, 'fresh')
        for budget in (True, 0, -1, math.inf, 300.01):
            with self.subTest(value=budget):
                self.assert_rejected(
                    lambda: guardian_cls(
                        sample_policy(), **sample_arguments(), lifetime_timeout=budget
                    )
                )


class GuardianV2ControlIOTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cancelled_control_read_leaves_completion_unproven_for_good(self):
        lifetime = load_lifetime(self)
        near_end, far_end = socket.socketpair()
        self.addCleanup(near_end.close)
        self.addCleanup(far_end.close)
        gate_control = lifetime._GuardianControl(near_end, 1)
        receiving = asyncio.create_task(gate_control.receive())
        while not (gate_control.tasks and gate_control.buffers):
            await asyncio.sleep(0)
        pending_read = gate_control.tasks[0]
        pending_read.cancel()
        with self.assertRaises(lifetime.GuardianV2Error):
            await receiving
        with self.assertRaises(lifetime.GuardianV2Error):
            await gate_control.close(1)
        # The socket is shut, yet with its read cancelled nothing can prove a clean finish.
        self.assertFalse(gate_control.closed)
        self.assertTrue(gate_control.socket_closed)
        self.assertTrue(gate_control.buffers)
        self.assertIn(pending_read, gate_control.tasks)
        self.assertTrue(pending_read.cancelled())
        with self.assertRaises(lifetime.GuardianV2Error):
            await gate_control.close(1)
        self.assertFalse(gate_control.closed)


# The bootstrap that runs inside the guarded worker. 'root' mode just announces itself;
# 'image' mode starts a copied cmd.exe through the real capture and image channel.
WORKER_STUB = r"""import asyncio
import base64
import json
import os
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(__file__))
from improvement_native_capture import NativeDebugInvocation
from improvement_image_channel import ImageMetadataChannel

startup = json.loads(sys.stdin.buffer.readline(16384))
os.write(1, b'WORKER_STARTED\n')
if startup['mode'] == 'root':
    sys.exit(0)


class WrappedProcess:
    def __init__(self, inner):
        self.inner = inner
        self.pid = inner.pid
        self.stdin = inner.stdin
        self.stdout = inner.stdout
        self.stderr = inner.stderr

    async def wait(self):
        return await self.inner.wait()

    async def aclose(self):
        if self.stdin:
            self.stdin.close()
        await self.inner.wait()


async def opener(command, **options):
    return WrappedProcess(await asyncio.create_subprocess_exec(*command, **options))


async def main():
    shared = socket.fromshare(base64.b64decode(startup['share']))
    channel = ImageMetadataChannel(
        shared,
        role='worker',
        nonce=startup['nonce'],
        worker_pid=os.getpid(),
        worker_birth=startup['birth'],
    )
    command = [startup['exe'], '/d', '/c', 'echo OWNED_NATIVE_MARKER']

    def validate(args):
        return args[1] == subprocess.list2cmdline(command)

    async with channel:
        invocation = NativeDebugInvocation(
            opener,
            purpose='sdk_query',
            nonce=startup['nonce'],
            validate_create=validate,
            image_ack=channel.exchange,
        )
        async with invocation as capture:
            child = await capture.open_process(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=os.path.dirname(__file__),
                env={'SystemRoot': r'C:\Windows'},
            )
            printed = await child.stdout.read()
            await child.wait()
            os.write(1, printed)


asyncio.run(main())
"""

TIGHT_DEADLINE_TEST = 'test_unused_channel_keeps_the_short_create_deadline'
HELD_CREATE_TEST = 'test_held_create_runs_out_the_short_deadline'
# Cases whose setup needs other deadlines than the shared fixture uses.
SHORT_DEADLINE_OPTIONS = {
    TIGHT_DEADLINE_TEST: {'timeout': 8, 'lifetime_timeout': 5},
    HELD_CREATE_TEST: {'timeout': 0.05, 'lifetime_timeout': 5},
}


@unittest.skipUnless(RUNS_REAL_GUARDIAN, 'actual x64 guardian requires isolated fixture driver')
class GuardianV2WindowsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lifetime = load_lifetime(self)
        import msvcrt

        from improvement_native_bootstrap import _runtime_paths
        from improvement_native_capture_win32 import backend
        from improvement_native_image import ImageReadGuard

        self.api = backend()
        self.msvcrt = msvcrt
        self.workspace = tempfile.TemporaryDirectory(prefix='guardian-v2-')
        self.base = Path(self.workspace.name)
        self.source = self.base / 'source'
        self.packages = self.base / 'packages'
        scratch = self.base / 'scratch'
        for folder in (self.source, self.packages, scratch):
            folder.mkdir()
        for name in COPIED_MODULES:
            shutil.copyfile(SERVER / name, self.source / name)
        self.source.joinpath('improvement_native_bootstrap.py').write_text(
            WORKER_STUB, encoding='utf-8'
        )
        self.source.joinpath('improvement_worker.py').write_text(
            '# inert fixed target\n', encoding='utf-8'
        )
        # Two byte-for-byte copies of cmd.exe; only the selected one is authorised.
        self.selected = self.base / 'selected.exe'
        self.foreign = self.base / 'foreign.exe'
        system_cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
        shutil.copyfile(system_cmd, self.selected)
        shutil.copyfile(system_cmd, self.foreign)

        def pin_runtime_file(path):
            expected = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            with ImageReadGuard(path, expected) as guard, open(path, 'rb') as stream:
                borrowed = msvcrt.get_osfhandle(stream.fileno())
                observed = guard.compare_file_handle(borrowed)['actual']
            pin = {field: observed[field] for field in PIN_FIELDS}
            pin['path'] = path
            return pin

        digests = {
            entry.name: hashlib.sha256(entry.read_bytes()).hexdigest()
            for entry in self.source.iterdir()
        }
        runtime = {role: pin_runtime_file(path) for role, path in _runtime_paths().items()}
        self.policy = {
            'version': 1,
            'scratch': str(scratch),
            'bootstrap': {
                'version': 1,
                'entrypoint': 'trial',
                'runtime': runtime,
                'source': {'root': str(self.source), 'files': digests},
                'imports': {'site_packages': str(self.packages), 'files': {}},
            },
        }
        selected_digest = hashlib.sha256(self.selected.read_bytes()).hexdigest()
        self.options = sample_arguments()
        self.options.update(
            image_policy={'version': 1, 'path': str(self.selected), 'sha256': selected_digest},
            fences=[str(self.base / 'brain.lock'), str(self.base / 'attempt.lock')],
            timeout=8,
            close_timeout=8,
        )
        self.options.update(SHORT_DEADLINE_OPTIONS.get(self._testMethodName, {}))

        self.control_end, self.peer_end = socket.socketpair()
        for end in (self.control_end, self.peer_end):
            end.setblocking(False)
        self.guardian = self.lifetime.GuardianV2(self.policy, **self.options)
        # The guardian does not start until a case first waits for one of its events.
        self.release_run = asyncio.Event()
        guardian = self.guardian
        control_end = self.control_end

        async def run_once_released():
            await self.release_run.wait()
            return await guardian.run(control_end)

        self.run_task = asyncio.create_task(run_once_released())
        self.frames = []
        self.fds = []
        self.out_sequence = 0
        self.addAsyncCleanup(self.tear_down_guardian)

    # --- fixture plumbing ----------------------------------------------------------

    def dump_guardian_state(self):
        guardian = self.guardian
        pending = guardian._pending
        print(
            'FIXTURE_OWNED_STATE',
            guardian._caps,
            'pending',
            None if pending is None else pending.code,
            'exit',
            guardian._seen_exit,
            'terminal',
            guardian._root_terminal,
            'births',
            guardian._births,
            'inventory_error',
            guardian._inventory_error,
            'root_failure',
            repr(guardian._root_failure),
            flush=True,
        )
        traceback.print_exception(guardian._cleanup_error)

    async def tear_down_guardian(self):
        self.peer_end.close()
        if not self.run_task.done():
            self.run_task.cancel()
        try:
            await self.run_task
        except BaseException:
            pass
        try:
            await self.guardian.aclose()
        except BaseException:
            self.dump_guardian_state()
            raise
        self.control_end.close()
        for descriptor in self.fds:
            os.close(descriptor)
        self.workspace.cleanup()

    async def next_frame(self):
        self.release_run.set()
        try:
            frame = await asyncio.wait_for(read_frame(self.peer_end), 12)
        except EOFError:
            why = ''.join(traceback.format_exception(self.guardian._failure))
            self.fail('fixture guardian closed before event: ' + why)
        self.assertEqual(frame['sequence'], len(self.frames) + 1)
        self.assertEqual(frame['launch_nonce'], NONCE)
        self.frames.append(frame)
        return frame

    async def send_command(self, kind, **extra):
        self.out_sequence += 1
        offer = self.launch_offer
        message = dict(
            version=2,
            type=kind,
            sequence=self.out_sequence,
            launch_nonce=NONCE,
            worker_pid=offer['worker_pid'],
            worker_birth=offer['worker_birth'],
        )
        message.update(extra)
        await asyncio.get_running_loop().sock_sendall(self.peer_end, framed(message))

    async def authorize(self, observed, *, decision='allow', **overrides):
        """Reply to an image_observed event with an image_authorize command."""
        verdict = dict(purpose='query', nonce=INVOCATION)
        for copied in ('native_pid', 'native_birth', 'observation_hash'):
            verdict[copied] = observed[copied]
        verdict.update(dispatch_hash='c' * 64, durable_evidence_hash='d' * 64, decision=decision)
        verdict.update(overrides)
        await self.send_command('image_authorize', **verdict)

    def send_worker_startup(self, mode, exe=None):
        """Feed the stub its single startup line through the worker's stdin."""
        channel = self.launch_offer['images'][0]
        packet = {
            'mode': mode,
            'exe': str(exe or self.selected),
            'share': channel['share'],
            'nonce': channel['nonce'],
            'birth': self.launch_offer['worker_birth'],
        }
        os.write(self.stdin_fd, (json.dumps(packet) + '\n').encode('ascii'))

    def adopt_stdio(self):
        """Duplicate the worker's three pipes so the guardian can seal its own copies."""
        for stream, access in (
            ('stdin', os.O_WRONLY),
            ('stdout', os.O_RDONLY),
            ('stderr', os.O_RDONLY),
        ):
            duplicate = self.api.duplicate(self.launch_offer['stdio'][stream]['handle'])
            setattr(self, stream, duplicate)
            descriptor = self.msvcrt.open_osfhandle(duplicate, access | os.O_BINARY)
            self.fds.append(descriptor)
            setattr(self, stream + '_fd', descriptor)

    async def launch_worker(self, mode='root', exe=None):
        self.launch_offer = await self.next_frame()
        self.assertEqual(self.launch_offer['type'], 'launch_offer')
        self.assertTrue(self.launch_offer['root_image']['matches'])
        self.assertEqual(self.launch_offer['bootstrap_count'], 1)
        self.assertFalse(self.guardian.closed)
        self.assertFalse(self.source.joinpath('marker').exists())
        self.adopt_stdio()
        await self.send_command('adopted')
        sealed = await self.next_frame()
        self.assertEqual(sealed['type'], 'stdio_sealed')
        self.assertTrue(sealed['all_data_pipes_closed'])
        if mode is not None:
            self.send_worker_startup(mode, exe)
        return sealed

    def worker_output(self):
        return os.read(self.stdout_fd, STDOUT_READ)

    async def drain_all(self):
        frame = await self.next_frame()
        while frame['type'] != 'drained':
            frame = await self.next_frame()
        summary = (frame['root_terminal'], frame['debug_exit'], frame['job_active'])
        self.assertEqual(summary, (True, True, 0))
        await self.run_task
        self.assertTrue(self.guardian.closed)
        # After draining, every fence folder is either missing or empty.
        for fence in self.options['fences']:
            folder = Path(fence + '.native')
            self.assertFalse(folder.exists() and any(folder.iterdir()))
        return self.worker_output()

    async def observed_image(self):
        observed = await self.next_frame()
        self.assertEqual(observed['type'], 'image_observed')
        return observed

    def assert_closed_and_drained(self):
        self.assertTrue(self.guardian.closed)
        self.assertTrue(self.guardian.native_drained)

    def assert_exit_seen(self):
        self.assertTrue(self.guardian._root_terminal and self.guardian._seen_exit)

    async def stop_default_guardian(self):
        self.peer_end.close()
        self.run_task.cancel()
        try:
            await self.run_task
        except asyncio.CancelledError:
            pass
        await self.guardian.aclose()

    # --- cases -------------------------------------------------------------------

    async def test_root_start_seals_stdio_and_root_exit_drains_the_fences(self):
        await self.launch_worker()
        self.assertEqual(await self.drain_all(), b'WORKER_STARTED\n')

    async def test_the_selected_image_runs_only_with_a_matching_authorization(self):
        await self.launch_worker('image')
        observed = await self.observed_image()
        self.assertTrue(observed['comparison']['matches'])
        self.assertNotIn('argv', json.dumps(observed))
        await self.authorize(observed)
        self.assertIn(MARKER, await self.drain_all())

    async def test_an_identical_copy_elsewhere_is_never_allowed(self):
        await self.launch_worker('image', self.foreign)
        observed = await self.next_frame()
        comparison = observed['comparison']
        # Same content, different file: the file identity decides, not the bytes.
        self.assertFalse(comparison['matches'])
        self.assertEqual(comparison['selected']['sha256'], comparison['actual']['sha256'])
        await self.authorize(observed)
        self.assertNotIn(MARKER, await self.drain_all())

    async def test_an_explicit_deny_never_resumes_even_a_matching_image(self):
        await self.launch_worker('image')
        await self.authorize(await self.next_frame(), decision='deny')
        self.assertNotIn(MARKER, await self.drain_all())

    async def test_authorizing_the_wrong_observation_never_resumes(self):
        await self.launch_worker('image')
        await self.authorize(await self.next_frame(), observation_hash='f' * 64)
        self.assertNotIn(MARKER, await self.drain_all())

    async def test_worker_dying_during_a_held_create_drains_without_continuing(self):
        await self.launch_worker('image')
        await self.observed_image()
        self.api.terminate(self.guardian._caps['process_handle'])
        self.assertNotIn(MARKER, await self.drain_all())

    async def test_control_eof_during_a_held_create_drains_without_allow(self):
        await self.launch_worker('image')
        await self.observed_image()
        self.peer_end.shutdown(socket.SHUT_RDWR)
        self.peer_end.close()
        await self.run_task
        self.assert_closed_and_drained()
        self.assertNotIn(MARKER, self.worker_output())

    async def test_double_cancel_before_adoption_drains_root_and_shares(self):
        self.launch_offer = await self.next_frame()
        self.run_task.cancel()
        await asyncio.sleep(0)
        self.run_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_task
        self.assert_closed_and_drained()

    async def test_a_mismatched_adoption_is_refused_before_any_private_input(self):
        self.launch_offer = await self.next_frame()
        await self.send_command('adopted', worker_birth=self.launch_offer['worker_birth'] + 1)
        await self.run_task
        self.assert_closed_and_drained()

    async def test_share_failing_after_creation_drains_the_unadopted_target(self):
        share_for_real = socket.socket.share

        def share_then_raise(sock, pid):
            share_for_real(sock, pid)
            raise OSError('fixture failure after actual target share creation')

        with patch.object(socket.socket, 'share', share_then_raise):
            self.release_run.set()
            await self.run_task
        self.assertTrue(self.guardian.native_drained)
        self.assertTrue(self.guardian.closed)
        self.assert_exit_seen()

    async def test_a_refused_close_keeps_guards_and_fences_until_a_retry(self):
        await self.launch_worker()
        refusal = self.lifetime._GuardianCloseRejected('fixture rejected native close')
        with patch.object(self.guardian._api, 'close', side_effect=refusal):
            with self.assertRaises(self.lifetime.GuardianV2CleanupError) as raised:
                await self.run_task
        self.assertIs(raised.exception.owner, self.guardian)
        self.assertFalse(self.guardian.closed or self.guardian.native_drained)
        # Still registered and still holding its fence guards until a retry works.
        self.assertIn(self.guardian, self.lifetime._V2_RETAINED)
        self.assert_exit_seen()
        self.assertTrue(self.guardian._guards)
        fence_folders = [Path(fence + '.native') for fence in self.options['fences']]
        self.assertTrue(all(any(folder.iterdir()) for folder in fence_folders))
        await self.guardian.aclose()
        self.assertTrue(self.guardian.closed and self.guardian.native_drained)

    async def test_missing_file_or_junction_fence_parent_stops_before_the_worker(self):
        # This case builds a guardian per fence, so the shared one is shut down first.
        await self.stop_default_guardian()
        import subprocess

        junction = self.base / 'linked'
        mklink = [str(self.selected), '/d', '/c', 'mklink', '/J', str(junction)]
        mklink.append(str(self.base / 'scratch'))
        made = subprocess.run(
            mklink,
            capture_output=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
            env={'SystemRoot': os.environ['SystemRoot']},
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        bad_parents = (
            self.base / 'missing' / 'brain.lock',
            self.selected / 'brain.lock',
            junction / 'brain.lock',
        )
        for fence in bad_parents:
            self.control_end, spare = socket.socketpair()
            self.control_end.setblocking(False)
            self.addCleanup(spare.close)
            options = dict(self.options, fences=[str(fence), self.options['fences'][1]])
            self.guardian = self.lifetime.GuardianV2(self.policy, **options)
            await self.guardian.run(self.control_end)
            self.assertIsNone(self.guardian._caps)
            self.assertTrue(self.guardian.closed)

    async def test_a_repeated_adoption_drains_before_any_private_startup(self):
        await self.launch_worker(mode=None)
        await self.send_command('adopted')
        self.assertEqual(await self.drain_all(), b'')

    async def test_an_oversized_control_frame_is_refused_without_resync(self):
        self.launch_offer = await self.next_frame()
        oversize = struct.pack('!I', MAX_FRAME + 1)
        await asyncio.get_running_loop().sock_sendall(self.peer_end, oversize)
        await self.run_task
        self.assertTrue(self.guardian.closed and self.guardian.native_drained)

    async def test_refusal_before_create_releases_only_empty_owned_work(self):
        import improvement_fixed_worker_launch as factory

        before_create = OSError('fixture before CreateProcess')
        with patch.object(factory._backend(), 'create', side_effect=before_create):
            self.release_run.set()
            await self.run_task
        self.assertIsNone(self.guardian._caps)
        self.assertTrue(self.guardian.closed and self.guardian.native_drained)

    async def test_refusal_after_create_keeps_the_root_until_its_debug_exit(self):
        import improvement_fixed_worker_launch as factory

        launch_backend = factory._backend()
        create_for_real = launch_backend.create

        def create_then_raise(*args):
            create_for_real(*args)
            raise OSError('fixture after actual CreateProcess output slots filled')

        with patch.object(launch_backend, 'create', create_then_raise):
            self.release_run.set()
            try:
                await self.run_task
            except self.lifetime.GuardianV2CleanupError:
                traceback.print_exception(self.guardian._cleanup_error)
                raise
        self.assertTrue(self.guardian._factory.created)
        self.assertIsNone(self.guardian._caps['birth'])
        self.assert_exit_seen()
        self.assertTrue(self.guardian.closed and self.guardian.native_drained)

    async def test_a_debug_pump_error_is_a_refusal_after_the_exit_drain(self):
        await self.launch_worker(mode=None)
        next_event_for_real = self.guardian._debug.next_event
        failures = []

        def first_read_breaks():
            if failures:
                return next_event_for_real()
            failures.append(True)
            raise OSError('fixture debug read failed')

        with patch.object(self.guardian._debug, 'next_event', first_read_breaks):
            self.assertEqual(await self.drain_all(), b'')
        self.assertEqual(self.frames[-1]['reason'], 'refused')

    async def test_unused_channel_keeps_the_short_create_deadline(self):
        await self.launch_worker(mode=None)
        deadline_before = self.guardian._lifetime_deadline
        await asyncio.sleep(0.10)
        # A channel nobody has used yet has no deadline running.
        idle_channel = self.guardian._images['query']
        self.assertIsNone(idle_channel['task'])
        self.assertIsNone(idle_channel['deadline'])
        self.assertIsNone(self.guardian._channels['query']._deadline)
        self.send_worker_startup('image')
        observed = await self.observed_image()
        await self.authorize(observed)
        self.assertIn(MARKER, await self.drain_all())
        self.assertEqual(self.guardian._lifetime_deadline, deadline_before)

    async def test_held_create_runs_out_the_short_deadline(self):
        await self.launch_worker('image')
        await self.observed_image()
        await asyncio.sleep(0.10)
        self.assertNotIn(MARKER, await self.drain_all())
        self.assertEqual(self.frames[-1]['reason'], 'refused')


if __name__ == '__main__':
    unittest.main()
