"""Guardian v2 under engineering fixtures.

No SDK, model or account is used, and nothing is registered with the runtime.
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
from pathlib import Path
import shutil
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch


NONCE = 'a' * 64
INVOCATION = 'b' * 64
MARKER = b'OWNED_NATIVE_MARKER'


class StrSubclass(str):
    """Not an exact built-in str, so it must not carry authority."""


def policy():
    executable_pin = {
        'path': r'C:\Python\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 1,
        'file_id_128': 'b' * 32,
    }
    dll_pin = {**executable_pin, 'path': r'C:\Python\python312.dll'}
    source_files = {
        'improvement_native_bootstrap.py': 'c' * 64,
        'improvement_native_image.py': 'd' * 64,
        'improvement_worker.py': 'e' * 64,
    }
    return {
        'version': 1,
        'scratch': r'C:\scratch',
        'bootstrap': {
            'version': 1,
            'entrypoint': 'trial',
            'runtime': {'executable': executable_pin, 'dll': dll_pin},
            'source': {'root': r'C:\source', 'files': source_files},
            'imports': {'site_packages': r'C:\packages', 'files': {}},
        },
    }


def arguments():
    return {
        'image_policy': {'version': 1, 'path': r'C:\selected.exe', 'sha256': 'd' * 64},
        'fences': [r'C:\scratch\brain.lock', r'C:\scratch\attempt.lock'],
        'launch_nonce': NONCE,
        'invocations': [{'purpose': 'query', 'nonce': INVOCATION}],
        'timeout': 3,
        'close_timeout': 3,
    }


def component(test):
    lifetime = importlib.import_module('improvement_native_lifetime')
    test.assertTrue(hasattr(lifetime, 'GuardianV2'), 'guardian-first canonical v2 owner missing')
    return lifetime


def wire(value):
    """Canonical ASCII JSON behind a 4-byte big-endian length."""
    body = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    encoded = body.encode('ascii')
    return struct.pack('!I', len(encoded)) + encoded


def line_body(value):
    """The JSON body of ``value`` as one newline-terminated line, without the length prefix."""
    return wire(value)[4:] + b'\n'


async def receive(sock):
    loop = asyncio.get_running_loop()

    async def read_exactly(size):
        collected = bytearray()
        while len(collected) < size:
            chunk = await loop.sock_recv(sock, size - len(collected))
            if not chunk:
                raise EOFError('fixture peer closed')
            collected.extend(chunk)
        return bytes(collected)

    (size,) = struct.unpack('!I', await read_exactly(4))
    if not 0 < size <= 65536:
        raise AssertionError('fixture bounded frame')
    return json.loads(await read_exactly(size))


class GuardianV2ContractTests(unittest.TestCase):
    def test_closed_inputs_reject_private_dispatch_and_nonbuiltin_authority(self):
        guardian_class = component(self).GuardianV2
        for extra in ({'argv': ['private']}, {'env': {}}, {'config': {}}, {'model': 'private'}):
            with self.subTest(extra=extra), self.assertRaises((ValueError, TypeError)):
                guardian_class({**policy(), **extra}, **arguments())

        invalid_arguments = [
            {'launch_nonce': True},
            {'launch_nonce': StrSubclass(NONCE)},
            {'timeout': math.inf},
            {'close_timeout': True},
            {'invocations': []},
            {'invocations': [{'purpose': 'other', 'nonce': INVOCATION}]},
            {'invocations': [{'purpose': 'query', 'nonce': INVOCATION}] * 2},
            {'image_policy': {**arguments()['image_policy'], 'auth_home': r'C:\private'}},
            {'fences': [r'C:\scratch\brain.lock'] * 2},
        ]
        for override in invalid_arguments:
            with self.subTest(change=override), self.assertRaises((ValueError, TypeError)):
                guardian_class(policy(), **{**arguments(), **override})

    def test_constructor_does_not_create_process_or_take_private_input(self):
        lifetime = component(self)
        with patch('subprocess.Popen', side_effect=AssertionError('constructor must not spawn')):
            launch_policy = policy()
            guardian = lifetime.GuardianV2(launch_policy, **arguments())
            launch_policy['bootstrap']['entrypoint'] = 'operation'
            self.assertFalse(guardian.closed)
            self.assertEqual(guardian.state, 'fresh')

    def test_closed_startup2_reader_rejects_duplicate_private_depth_and_types(self):
        lifetime = component(self)
        self.assertTrue(
            hasattr(lifetime, 'read_guardian_startup2'), 'closed guardian startup2 reader missing'
        )
        startup = {
            'version': 2,
            'type': 'guardian_startup2',
            'control_share': base64.b64encode(b'fixture').decode(),
            'policy': policy(),
            **arguments(),
            'lifetime_timeout': 300,
        }
        encoded = line_body(startup)
        parsed = lifetime.read_guardian_startup2(io.BytesIO(encoded))
        self.assertEqual(parsed, startup)
        # The reader hands back its own copy.
        parsed['policy']['bootstrap']['entrypoint'] = 'operation'
        self.assertEqual(startup['policy']['bootstrap']['entrypoint'], 'trial')

        deeply_nested = b'{"x":' + b'[' * 30 + b'0' + b']' * 30 + b'}\n'
        bad_lines = [
            encoded[:-1],
            b'{"version":2,"version":2}\n',
            deeply_nested,
            line_body({**startup, 'argv': ['private']}),
            line_body({**startup, 'version': True}),
            line_body({**startup, 'control_share': 'invalid!'}),
        ]
        for bad_line in bad_lines:
            with (
                self.subTest(size=len(bad_line)),
                self.assertRaises((ValueError, OSError, TypeError)),
            ):
                lifetime.read_guardian_startup2(io.BytesIO(bad_line))

    def test_legacy_main_consumes_one_packet_and_routes_without_v2_authority(self):
        from types import SimpleNamespace

        lifetime = component(self)
        self.assertTrue(
            hasattr(lifetime, 'guardian_main'), 'versioned guardian startup routing missing'
        )
        legacy_packet = {'pid': 123, 'locks': [r'C:\a.lock', r'C:\b.lock'], 'suspended': False}
        stdin_bytes = io.BytesIO(json.dumps(legacy_packet).encode() + b'\nUNREAD\n')
        supervised = []
        with (
            patch.object(sys, 'stdin', SimpleNamespace(buffer=stdin_bytes)),
            patch.object(lifetime, 'supervise', side_effect=supervised.append),
        ):
            lifetime.guardian_main()
        self.assertEqual(supervised, [legacy_packet])
        # Exactly one line was consumed; whatever follows is left for the next reader.
        self.assertEqual(stdin_bytes.read(), b'UNREAD\n')

    def test_lifetime_budget_accepts_public_234s_and_rejects_unbounded_extensions(self):
        guardian_class = component(self).GuardianV2
        guardian = guardian_class(policy(), **arguments(), lifetime_timeout=234)
        self.assertEqual(guardian.state, 'fresh')
        for budget in (True, 0, -1, math.inf, 300.01):
            with self.subTest(value=budget), self.assertRaises((ValueError, TypeError)):
                guardian_class(policy(), **arguments(), lifetime_timeout=budget)


class GuardianV2ControlIOTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_unparsed_control_io_is_permanently_unproven(self):
        lifetime = component(self)
        local, peer = socket.socketpair()
        self.addCleanup(local.close)
        self.addCleanup(peer.close)
        control = lifetime._GuardianControl(local, 1)
        receiver = asyncio.create_task(control.receive())
        while not control.tasks or not control.buffers:
            await asyncio.sleep(0)
        socket_read = control.tasks[0]
        socket_read.cancel()
        with self.assertRaises(lifetime.GuardianV2Error):
            await receiver
        with self.assertRaises(lifetime.GuardianV2Error):
            await control.close(1)
        # The socket itself closed, but the cancelled read means completion is never proven.
        self.assertFalse(control.closed)
        self.assertTrue(control.socket_closed)
        self.assertTrue(control.buffers)
        self.assertIn(socket_read, control.tasks)
        self.assertTrue(socket_read.cancelled())
        with self.assertRaises(lifetime.GuardianV2Error):
            await control.close(1)
        self.assertFalse(control.closed)


# Stand-in for the bootstrap inside the guarded worker. In 'root' mode it only starts;
# in 'image' mode it opens a copied cmd.exe through the real capture and image channel.
_STUB = r"""import os,sys,json,asyncio,socket,subprocess
sys.path.insert(0,os.path.dirname(__file__))
from improvement_native_capture import NativeDebugInvocation
from improvement_image_channel import ImageMetadataChannel
p=json.loads(sys.stdin.buffer.readline(16384))
os.write(1,b'WORKER_STARTED\n')
if p['mode']=='root': sys.exit(0)
class Process:
 def __init__(self,p): self.p=p;self.pid=p.pid;self.stdin=p.stdin;self.stdout=p.stdout;self.stderr=p.stderr
 async def wait(self): return await self.p.wait()
 async def aclose(self):
  if self.stdin:self.stdin.close()
  await self.p.wait()
async def opener(command,**kw): return Process(await asyncio.create_subprocess_exec(*command,**kw))
async def main():
 import base64
 sock=socket.fromshare(base64.b64decode(p['share']))
 channel=ImageMetadataChannel(sock,role='worker',nonce=p['nonce'],worker_pid=os.getpid(),worker_birth=p['birth'])
 command=[p['exe'],'/d','/c','echo OWNED_NATIVE_MARKER']
 def validate(args): return args[1]==subprocess.list2cmdline(command)
 async with channel:
  async with NativeDebugInvocation(opener,purpose='sdk_query',nonce=p['nonce'],validate_create=validate,image_ack=channel.exchange) as owner:
   proc=await owner.open_process(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,cwd=os.path.dirname(__file__),env={'SystemRoot':r'C:\Windows'})
   raw=await proc.stdout.read()
   await proc.wait()
   os.write(1,raw)
asyncio.run(main())
"""

# Tests whose setup needs different deadlines from the default fixture.
SHORT_DEADLINE_OPTIONS = {
    'test_delayed_unused_channel_preserves_short_actual_create_gate': {
        'timeout': 8,
        'lifetime_timeout': 5,
    },
    'test_held_create_authorization_keeps_short_deadline': {
        'timeout': 0.05,
        'lifetime_timeout': 5,
    },
}


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'actual x64 guardian requires isolated fixture driver'
)
class GuardianV2WindowsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = component(self)
        from improvement_native_capture_win32 import backend
        from improvement_native_bootstrap import _runtime_paths
        from improvement_native_image import ImageReadGuard
        import msvcrt

        self.api = backend()
        self.msvcrt = msvcrt
        self.temp = tempfile.TemporaryDirectory(prefix='guardian-v2-')
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.packages = self.root / 'packages'
        for folder in (self.source, self.packages, self.root / 'scratch'):
            folder.mkdir()
        for module_file in (
            'improvement_native_image.py',
            'improvement_native_capture.py',
            'improvement_native_capture_win32.py',
            'improvement_image_channel.py',
        ):
            shutil.copyfile(SERVER / module_file, self.source / module_file)
        (self.source / 'improvement_native_bootstrap.py').write_text(_STUB, encoding='utf-8')
        (self.source / 'improvement_worker.py').write_text(
            '# inert fixed target\n', encoding='utf-8'
        )
        # Two byte-identical copies of cmd.exe: only the selected one is authorised.
        self.selected = self.root / 'selected.exe'
        self.foreign = self.root / 'foreign.exe'
        system_cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
        for copy_path in (self.selected, self.foreign):
            shutil.copyfile(system_cmd, copy_path)

        def runtime_pin(path):
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            with ImageReadGuard(path, digest) as guard, open(path, 'rb') as handle:
                identity = guard.compare_file_handle(msvcrt.get_osfhandle(handle.fileno()))[
                    'actual'
                ]
            pin = {key: identity[key] for key in ('sha256', 'volume_serial_64', 'file_id_128')}
            pin['path'] = path
            return pin

        source_digests = {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest()
            for item in self.source.iterdir()
        }
        self.policy = {
            'version': 1,
            'scratch': str(self.root / 'scratch'),
            'bootstrap': {
                'version': 1,
                'entrypoint': 'trial',
                'runtime': {name: runtime_pin(path) for name, path in _runtime_paths().items()},
                'source': {'root': str(self.source), 'files': source_digests},
                'imports': {'site_packages': str(self.packages), 'files': {}},
            },
        }
        self.options = {
            **arguments(),
            'image_policy': {
                'version': 1,
                'path': str(self.selected),
                'sha256': hashlib.sha256(self.selected.read_bytes()).hexdigest(),
            },
            'fences': [str(self.root / 'brain.lock'), str(self.root / 'attempt.lock')],
            'timeout': 8,
            'close_timeout': 8,
        }
        self.options.update(SHORT_DEADLINE_OPTIONS.get(self._testMethodName, {}))

        self.left, self.right = socket.socketpair()
        self.left.setblocking(False)
        self.right.setblocking(False)
        self.owner = self.mod.GuardianV2(self.policy, **self.options)
        # The guardian only starts running once a test first waits for an event.
        self.start_gate = asyncio.Event()
        guardian, control_socket = self.owner, self.left

        async def run_after_gate():
            await self.start_gate.wait()
            return await guardian.run(control_socket)

        self.task = asyncio.create_task(run_after_gate())
        self.frames = []
        self.fds = []
        self.out_sequence = 0
        self.addAsyncCleanup(self.finish)

    async def finish(self):
        self.right.close()
        if not self.task.done():
            self.task.cancel()
        try:
            await self.task
        except BaseException:
            pass
        try:
            await self.owner.aclose()
        except BaseException:
            import traceback

            guardian = self.owner
            pending_code = None if guardian._pending is None else guardian._pending.code
            print(
                'FIXTURE_OWNED_STATE',
                guardian._caps,
                'pending',
                pending_code,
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
            raise
        self.left.close()
        for fd in self.fds:
            os.close(fd)
        self.temp.cleanup()

    async def event(self):
        self.start_gate.set()
        try:
            frame = await asyncio.wait_for(receive(self.right), 12)
        except EOFError:
            import traceback

            self.fail(
                'fixture guardian closed before event: '
                + ''.join(traceback.format_exception(self.owner._failure))
            )
        self.assertEqual(frame['sequence'], len(self.frames) + 1)
        self.assertEqual(frame['launch_nonce'], NONCE)
        self.frames.append(frame)
        return frame

    async def command(self, kind, **extra):
        self.out_sequence += 1
        frame = {
            'version': 2,
            'type': kind,
            'sequence': self.out_sequence,
            'launch_nonce': NONCE,
            'worker_pid': self.offer['worker_pid'],
            'worker_birth': self.offer['worker_birth'],
            **extra,
        }
        await asyncio.get_running_loop().sock_sendall(self.right, wire(frame))

    async def authorize(self, observed, *, decision='allow', **overrides):
        """Answer an image_observed event with an image_authorize command."""
        fields = {
            'purpose': 'query',
            'nonce': INVOCATION,
            'native_pid': observed['native_pid'],
            'native_birth': observed['native_birth'],
            'observation_hash': observed['observation_hash'],
            'dispatch_hash': 'c' * 64,
            'durable_evidence_hash': 'd' * 64,
            'decision': decision,
        }
        fields.update(overrides)
        await self.command('image_authorize', **fields)

    def send_worker_startup(self, mode, exe=None):
        """Write the stub's one-line startup packet to the worker's stdin."""
        image = self.offer['images'][0]
        startup = {
            'mode': mode,
            'exe': str(exe or self.selected),
            'share': image['share'],
            'nonce': image['nonce'],
            'birth': self.offer['worker_birth'],
        }
        os.write(self.stdin_fd, (json.dumps(startup) + '\n').encode('ascii'))

    async def start(self, mode='root', exe=None):
        self.offer = await self.event()
        self.assertEqual(self.offer['type'], 'launch_offer')
        self.assertTrue(self.offer['root_image']['matches'])
        self.assertEqual(self.offer['bootstrap_count'], 1)
        self.assertFalse(self.owner.closed)
        self.assertFalse((self.source / 'marker').exists())
        # Take over the worker's three pipes; the guardian then seals its own copies.
        for name, flag in (
            ('stdin', os.O_WRONLY),
            ('stdout', os.O_RDONLY),
            ('stderr', os.O_RDONLY),
        ):
            handle = self.api.duplicate(self.offer['stdio'][name]['handle'])
            setattr(self, name, handle)
            fd = self.msvcrt.open_osfhandle(handle, flag | os.O_BINARY)
            self.fds.append(fd)
            setattr(self, name + '_fd', fd)
        await self.command('adopted')
        sealed = await self.event()
        self.assertEqual(sealed['type'], 'stdio_sealed')
        self.assertTrue(sealed['all_data_pipes_closed'])
        if mode is not None:
            self.send_worker_startup(mode, exe)
        return sealed

    async def drain(self):
        while True:
            frame = await self.event()
            if frame['type'] == 'drained':
                self.assertEqual(
                    (frame['root_terminal'], frame['debug_exit'], frame['job_active']),
                    (True, True, 0),
                )
                break
        await self.task
        self.assertTrue(self.owner.closed)
        # Every fence directory is gone or empty once the guardian has drained.
        for fence in self.options['fences']:
            fence_dir = Path(fence + '.native')
            self.assertFalse(fence_dir.exists() and any(fence_dir.iterdir()))
        return os.read(self.stdout_fd, 16384)

    async def observed_image(self):
        observed = await self.event()
        self.assertEqual(observed['type'], 'image_observed')
        return observed

    def assert_closed_and_drained(self):
        self.assertTrue(self.owner.closed)
        self.assertTrue(self.owner.native_drained)

    async def test_root_gate_seals_stdio_and_root_exit_drains_fences(self):
        await self.start()
        self.assertEqual(await self.drain(), b'WORKER_STARTED\n')

    async def test_selected_image_requires_matching_durable_authorization(self):
        await self.start('image')
        observed = await self.observed_image()
        self.assertTrue(observed['comparison']['matches'])
        self.assertNotIn('argv', json.dumps(observed))
        await self.authorize(observed)
        self.assertIn(MARKER, await self.drain())

    async def test_identical_foreign_file_cannot_allow(self):
        await self.start('image', self.foreign)
        observed = await self.event()
        comparison = observed['comparison']
        # Same bytes, different file: identity, not content, decides.
        self.assertFalse(comparison['matches'])
        self.assertEqual(comparison['selected']['sha256'], comparison['actual']['sha256'])
        await self.authorize(observed)
        self.assertNotIn(MARKER, await self.drain())

    async def test_explicit_deny_cannot_resume_native_even_if_image_matches(self):
        await self.start('image')
        await self.authorize(await self.event(), decision='deny')
        self.assertNotIn(MARKER, await self.drain())

    async def test_wrong_observation_authorization_cannot_resume_native(self):
        await self.start('image')
        await self.authorize(await self.event(), observation_hash='f' * 64)
        self.assertNotIn(MARKER, await self.drain())

    async def test_worker_death_held_create_uses_work_drain_not_foreign_continue(self):
        await self.start('image')
        await self.observed_image()
        self.api.terminate(self.owner._caps['process_handle'])
        self.assertNotIn(MARKER, await self.drain())

    async def test_eof_held_create_drains_without_allow(self):
        await self.start('image')
        await self.observed_image()
        self.right.shutdown(socket.SHUT_RDWR)
        self.right.close()
        await self.task
        self.assert_closed_and_drained()
        self.assertNotIn(MARKER, os.read(self.stdout_fd, 16384))

    async def test_repeated_abort_before_adopted_drains_root_and_unadopted_shares(self):
        self.offer = await self.event()
        self.task.cancel()
        await asyncio.sleep(0)
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task
        self.assert_closed_and_drained()

    async def test_wrong_pairing_and_replay_refuse_without_root_private_input(self):
        self.offer = await self.event()
        await self.command('adopted', worker_birth=self.offer['worker_birth'] + 1)
        await self.task
        self.assert_closed_and_drained()

    async def test_partial_share_failure_drains_exact_unadopted_target(self):
        real_share = socket.socket.share

        def share_then_fail(sock, pid):
            real_share(sock, pid)
            raise OSError('fixture failure after actual target share creation')

        with patch.object(socket.socket, 'share', share_then_fail):
            self.start_gate.set()
            await self.task
        self.assertTrue(self.owner.native_drained)
        self.assertTrue(self.owner.closed)
        self.assertTrue(self.owner._root_terminal and self.owner._seen_exit)

    async def test_known_rejected_close_retains_guard_fences_and_can_retry(self):
        await self.start()
        rejected = self.mod._GuardianCloseRejected('fixture rejected native close')
        with patch.object(self.owner._api, 'close', side_effect=rejected):
            with self.assertRaises(self.mod.GuardianV2CleanupError) as caught:
                await self.task
        self.assertIs(caught.exception.owner, self.owner)
        self.assertFalse(self.owner.closed or self.owner.native_drained)
        # The guardian stays registered and keeps its fence guards until a retry succeeds.
        self.assertIn(self.owner, self.mod._V2_RETAINED)
        self.assertTrue(self.owner._root_terminal and self.owner._seen_exit)
        self.assertTrue(self.owner._guards)
        self.assertTrue(
            all(any(Path(fence + '.native').iterdir()) for fence in self.options['fences'])
        )
        await self.owner.aclose()
        self.assertTrue(self.owner.closed and self.owner.native_drained)

    async def test_absent_nondirectory_or_linked_fence_parent_refuses_before_worker(self):
        # Retire the default guardian first; this test builds its own per fence.
        self.right.close()
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        await self.owner.aclose()
        import subprocess

        junction = self.root / 'linked'
        mklink = subprocess.run(
            [
                str(self.selected),
                '/d',
                '/c',
                'mklink',
                '/J',
                str(junction),
                str(self.root / 'scratch'),
            ],
            capture_output=True,
            timeout=5,
            creationflags=0x08000000,
            env={'SystemRoot': os.environ['SystemRoot']},
        )
        self.assertEqual(mklink.returncode, 0, mklink.stderr)
        unusable_fences = (
            self.root / 'missing' / 'brain.lock',
            self.selected / 'brain.lock',
            junction / 'brain.lock',
        )
        for fence in unusable_fences:
            self.left, peer = socket.socketpair()
            self.left.setblocking(False)
            self.addCleanup(peer.close)
            fences = [str(fence), self.options['fences'][1]]
            self.owner = self.mod.GuardianV2(self.policy, **{**self.options, 'fences': fences})
            await self.owner.run(self.left)
            self.assertIsNone(self.owner._caps)
            self.assertTrue(self.owner.closed)

    async def test_replayed_adopted_drains_before_any_private_startup(self):
        await self.start(mode=None)
        await self.command('adopted')
        self.assertEqual(await self.drain(), b'')

    async def test_oversized_control_frame_refuses_without_resynchronization(self):
        self.offer = await self.event()
        await asyncio.get_running_loop().sock_sendall(self.right, struct.pack('!I', 65537))
        await self.task
        self.assertTrue(self.owner.closed and self.owner.native_drained)

    async def test_precreate_refusal_releases_only_empty_owned_work(self):
        import improvement_fixed_worker_launch as factory

        refused = OSError('fixture before CreateProcess')
        with patch.object(factory._backend(), 'create', side_effect=refused):
            self.start_gate.set()
            await self.task
        self.assertIsNone(self.owner._caps)
        self.assertTrue(self.owner.closed and self.owner.native_drained)

    async def test_postcreate_refusal_retains_unparsed_root_until_actual_debug_exit(self):
        import improvement_fixed_worker_launch as factory

        factory_api = factory._backend()
        real_create = factory_api.create

        def create_then_fail(*args):
            real_create(*args)
            raise OSError('fixture after actual CreateProcess output slots filled')

        with patch.object(factory_api, 'create', create_then_fail):
            self.start_gate.set()
            try:
                await self.task
            except self.mod.GuardianV2CleanupError:
                import traceback

                traceback.print_exception(self.owner._cleanup_error)
                raise
        self.assertTrue(self.owner._factory.created)
        self.assertIsNone(self.owner._caps['birth'])
        self.assertTrue(self.owner._root_terminal and self.owner._seen_exit)
        self.assertTrue(self.owner.closed and self.owner.native_drained)

    async def test_pump_exception_is_refusal_after_actual_exit_drain(self):
        await self.start(mode=None)
        real_next_event = self.owner._debug.next_event
        already_failed = []

        def fail_first_read():
            if not already_failed:
                already_failed.append(True)
                raise OSError('fixture debug read failed')
            return real_next_event()

        with patch.object(self.owner._debug, 'next_event', fail_first_read):
            self.assertEqual(await self.drain(), b'')
        self.assertEqual(self.frames[-1]['reason'], 'refused')

    async def test_delayed_unused_channel_preserves_short_actual_create_gate(self):
        await self.start(mode=None)
        lifetime_deadline = self.owner._lifetime_deadline
        await asyncio.sleep(0.10)
        # An image channel that has not been used yet carries no running deadline.
        idle_image = self.owner._images['query']
        self.assertIsNone(idle_image['task'])
        self.assertIsNone(idle_image['deadline'])
        self.assertIsNone(self.owner._channels['query']._deadline)
        self.send_worker_startup('image')
        observed = await self.observed_image()
        await self.authorize(observed)
        self.assertIn(MARKER, await self.drain())
        self.assertEqual(self.owner._lifetime_deadline, lifetime_deadline)

    async def test_held_create_authorization_keeps_short_deadline(self):
        await self.start('image')
        await self.observed_image()
        await asyncio.sleep(0.10)
        self.assertNotIn(MARKER, await self.drain())
        self.assertEqual(self.frames[-1]['reason'], 'refused')


if __name__ == '__main__':
    unittest.main()
