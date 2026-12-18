"""Contract of the V2 host-side consumer. Fixtures only; no SDK call and no account is touched."""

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


def component(test):
    loaded_module = importlib.import_module('improvement_native_transport')
    test.assertTrue(
        hasattr(loaded_module, 'GuardianSessionV2'), 'host guardian V2 consumer missing'
    )
    return loaded_module


def fixture_manifest(entrypoint):
    runtime = {
        'path': r'C:\Python\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 1,
        'file_id_128': 'b' * 32,
    }
    destination = (
        'improvement_native_lifetime.py' if entrypoint == 'guardian' else 'improvement_worker.py'
    )
    return {
        'version': 1,
        'entrypoint': entrypoint,
        'runtime': {'executable': runtime, 'dll': {**runtime, 'path': r'C:\Python\python312.dll'}},
        'source': {
            'root': r'C:\source',
            'files': {
                'improvement_native_bootstrap.py': 'c' * 64,
                'improvement_native_image.py': 'd' * 64,
                destination: 'e' * 64,
            },
        },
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


class HostGuardianContractTests(unittest.TestCase):
    def test_constructor_never_acquires_files_sockets_handles_or_processes(self):
        loaded_module = component(self)
        with (
            patch.object(
                loaded_module, '_host_windows', side_effect=AssertionError('constructor native API')
            ),
            patch.object(
                loaded_module.subprocess, 'Popen', side_effect=AssertionError('constructor Popen')
            ),
            patch('builtins.open', side_effect=AssertionError('constructor file')),
            patch('socket.socketpair', side_effect=AssertionError('constructor socket pair')),
            patch.object(
                loaded_module.GuardianSessionV2,
                '_prepare_guards',
                side_effect=AssertionError('constructor files'),
            ),
            patch.object(
                loaded_module.GuardianSessionV2,
                '_pair',
                side_effect=AssertionError('constructor sockets'),
            ),
        ):
            holder = self.session()
        self.assertIsNone(holder._api)
        self.assertEqual(holder._guards, [])
        self.assertEqual(holder._socket_records, [])
        self.assertIsNone(holder._loop)
        self.assertIsNone(holder._process)

    def session(self, **changes):
        loaded_module = component(self)
        return loaded_module.GuardianSessionV2(
            fixture_manifest('guardian'),
            {'version': 1, 'bootstrap': fixture_manifest('trial'), 'scratch': r'C:\scratch'},
            **{**arguments(), **changes},
        )

    def test_closed_construction_does_not_launch_or_claim_a_process_incarnation(self):
        loaded_module = component(self)
        warden, rule_set, opts = (
            fixture_manifest('guardian'),
            {'version': 1, 'bootstrap': fixture_manifest('trial'), 'scratch': r'C:\scratch'},
            arguments(),
        )
        holder = loaded_module.GuardianSessionV2(warden, rule_set, **opts)
        warden['source']['files'].clear()
        rule_set['bootstrap']['entrypoint'] = 'guardian'
        opts['image_policy']['sha256'] = '9' * 64
        opts['invocations'].clear()
        self.assertFalse(holder.closed)
        self.assertIsNone(holder.worker_identity)
        self.assertIsNone(holder.guardian_identity)
        self.assertTrue(inspect.iscoroutinefunction(holder.start))
        self.assertTrue(inspect.iscoroutinefunction(holder.aclose))

    def test_sync_or_unbounded_authorization_callback_declines(self):
        for hook in (None, lambda value: {'decision': 'allow'}):
            with self.subTest(callback=hook), self.assertRaises((ValueError, TypeError)):
                self.session(persist_before_allow=hook)
        for value in (True, math.inf, 0, 61):
            with self.subTest(timeout=value), self.assertRaises((ValueError, TypeError)):
                self.session(timeout=value)
        for value in (True, math.inf, 0, 301):
            with self.subTest(lifetime_timeout=value), self.assertRaises((ValueError, TypeError)):
                self.session(lifetime_timeout=value)

    def test_ambiguous_purposes_replayed_nonces_and_metadata_additional_fields_decline(self):
        deltas = [
            {'image_policy': {**arguments()['image_policy'], 'config_pin': {}}},
            {'launch_nonce': '2' * 64},
            {'invocations': [{'purpose': 'ambient', 'nonce': '3' * 64}]},
            {
                'invocations': [
                    {'purpose': 'query', 'nonce': '2' * 64},
                    {'purpose': 'query', 'nonce': '3' * 64},
                ]
            },
        ]
        for delta in deltas:
            with self.subTest(change=delta), self.assertRaises((ValueError, TypeError)):
                self.session(**delta)

    def test_guardian_manifest_may_not_select_worker_or_cross_runtime(self):
        loaded_module = component(self)
        rule_set = {'version': 1, 'bootstrap': fixture_manifest('trial'), 'scratch': r'C:\scratch'}
        for warden in (fixture_manifest('trial'), fixture_manifest('guardian')):
            if warden['entrypoint'] == 'guardian':
                warden['runtime']['dll']['file_id_128'] = '9' * 32
            with (
                self.subTest(guardian=warden['entrypoint']),
                self.assertRaises((ValueError, TypeError)),
            ):
                loaded_module.GuardianSessionV2(warden, rule_set, **arguments())

    def test_present_v1_entrypoint_remains_available(self):
        loaded_module = component(self)
        self.assertTrue(inspect.isasyncgenfunction(loaded_module.execute_worker))
        self.assertTrue(inspect.isasyncgenfunction(loaded_module.execute_worker_v2))

    def test_control_decode_declines_twin_keys_noncanonical_additional_and_alien_binding(self):
        loaded_module = component(self)
        item_value = {
            'version': 2,
            'type': 'stdio_sealed',
            'sequence': 2,
            'launch_nonce': '1' * 64,
            'worker_pid': 300,
            'worker_birth': 400,
            'all_data_pipes_closed': True,
        }

        def unparsed(item):
            return json.dumps(
                item, sort_keys=True, separators=(',', ':'), ensure_ascii=True
            ).encode('ascii')

        opts = {
            'launch_nonce': '1' * 64,
            'expected_sequence': 2,
            'invocations': arguments()['invocations'],
            'worker_identity': {'worker_pid': 300, 'worker_birth': 400},
        }
        decoded = loaded_module._decode_guardian_control2(unparsed(item_value), **opts)
        self.assertEqual(decoded, item_value)
        decoded['worker_pid'] = 1
        self.assertEqual(
            loaded_module._decode_guardian_control2(unparsed(item_value), **opts), item_value
        )
        invalid = [
            b' ' + unparsed(item_value),
            unparsed(item_value)[:-1] + b',"version":2}',
            unparsed({**item_value, 'sequence': True}),
            unparsed({**item_value, 'version': 2.0}),
            unparsed({**item_value, 'worker_birth': 401}),
            unparsed({**item_value, 'unexpected': 'private'}),
            unparsed({**item_value, 'all_data_pipes_closed': 1}),
            b'{"x":' + b'[' * 33 + b'0' + b']' * 33 + b'}',
        ]
        for frame in invalid:
            with self.subTest(packet=frame[:40]), self.assertRaises((ValueError, OSError)):
                loaded_module._decode_guardian_control2(frame, **opts)

    def test_distinct_genuine_file_owners_all_close_despite_recycled_python_ids(self):
        holder = self.session()
        with tempfile.TemporaryFile() as sample:
            # Every open owns its own native handle. Letting go of an already closed
            # Python wrapper must not be taken as permission to skip a different native close.
            for unused in range(128):
                consumer = os.fdopen(os.dup(sample.fileno()), 'rb')
                holder._close_stream(consumer)
                self.assertTrue(consumer.closed, 'new native file owner was skipped')
                del consumer


class HostGuardianFlowTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        loaded_module = component(self)
        return loaded_module.GuardianSessionV2(
            fixture_manifest('guardian'),
            {'version': 1, 'bootstrap': fixture_manifest('trial'), 'scratch': r'C:\scratch'},
            **arguments(),
        )

    def local_owner(self):
        holder = self.owner()
        holder._loop = asyncio.get_running_loop()
        holder._deadline = holder._loop.time() + 30
        holder._packets, holder._pending_publish, holder._final_drained = deque(), {}, None
        holder._available, holder._space = asyncio.Event(), asyncio.Event()
        holder._offer = None
        return holder

    async def test_cancelled_thread_task_never_releases_guards_or_disappears_on_reattempt(self):
        loaded_module = component(self)
        holder = self.local_owner()
        launched, let_go, done_flag = threading.Event(), threading.Event(), threading.Event()
        shut = []
        holder._guards.append(SimpleNamespace(close=lambda: shut.append(True)))

        def work():
            launched.set()
            let_go.wait(8)
            done_flag.set()

        current_operation = holder._task(asyncio.to_thread(work))
        try:
            while not launched.is_set():
                await asyncio.sleep(0.001)
            current_operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await current_operation
            self.assertFalse(done_flag.is_set())
            for unused in range(2):
                with self.assertRaises(loaded_module.GuardianSessionV2CleanupError):
                    await holder.aclose()
                self.assertFalse(holder.closed)
                self.assertEqual(shut, [])
                self.assertIn(current_operation, holder._tasks)
        finally:
            let_go.set()
            while not done_flag.is_set():
                await asyncio.sleep(0.001)
            loaded_module._HOST_V2_RETAINED.discard(holder)

    async def test_cancelled_actual_control_receive_is_sticky_unrecognized(self):
        loaded_module = component(self)
        holder = self.local_owner()
        pair = holder._pair('control')
        shut = []
        holder._guards.append(SimpleNamespace(close=lambda: shut.append(True)))
        holder._guardian_task = holder._task(holder._guardian_loop())
        try:
            await asyncio.sleep(0.01)
            holder._guardian_task.cancel()
            await asyncio.gather(holder._guardian_task, return_exceptions=True)
            for unused in range(2):
                with self.assertRaises(loaded_module.GuardianSessionV2CleanupError):
                    await holder.aclose()
                self.assertFalse(holder.closed)
                self.assertEqual(shut, [])
                self.assertIn(holder._guardian_task, holder._tasks)
        finally:
            for entry_point in pair:
                if entry_point.fileno() >= 0:
                    entry_point.close()
            loaded_module._HOST_V2_RETAINED.discard(holder)

    async def test_actual_socket_configuration_failure_holds_both_endpoint_owners(self):
        holder = self.local_owner()
        pristine = socket.socketpair
        endpoints = []

        def pair():
            observed_value = pristine()
            endpoints.extend(observed_value)
            return observed_value

        try:
            with (
                patch.object(socket, 'socketpair', side_effect=pair),
                patch.object(
                    socket.socket,
                    'set_inheritable',
                    side_effect=OSError('engineering_configuration_failure'),
                ),
            ):
                with self.assertRaises(OSError):
                    holder._pair('control')
            await holder.aclose()
            self.assertTrue(holder.closed)
            self.assertEqual(len(endpoints), 2)
            self.assertTrue(all(entry_point.fileno() < 0 for entry_point in endpoints))
        finally:
            for entry_point in endpoints:
                if entry_point.fileno() >= 0:
                    entry_point.close()

    async def test_sluggish_consumer_and_close_preserve_bounded_defensive_observations(self):
        holder = self.owner()
        holder._packets, holder._pending_publish, holder._final_drained = deque(), {}, None
        holder._available, holder._space = asyncio.Event(), asyncio.Event()
        holder._worker_identity = {'worker_pid': 300, 'worker_birth': 400}
        for position in range(15):
            await holder._publish(
                'worker',
                position + 1,
                {'type': 'engine_event', 'event': {'type': 'usage', 'index': position}},
            )
        helper_proc = asyncio.create_task(
            holder._publish(
                'worker', 16, {'type': 'engine_event', 'event': {'type': 'usage', 'index': 15}}
            )
        )
        warden = asyncio.create_task(holder._publish('guardian', 1, {'type': 'image_observed'}))
        await asyncio.sleep(0)
        self.assertFalse(helper_proc.done())
        self.assertFalse(warden.done())
        self.assertEqual(len(holder.closing_observations), 17)
        holder._stop()
        self.assertEqual(await asyncio.gather(helper_proc, warden), [False, False])
        await holder._publish('guardian', 2, {'type': 'drained'})
        seen = holder.closing_observations
        self.assertEqual(len(seen), 18)
        self.assertEqual([p['sequence'] for p in seen], list(range(1, 19)))
        self.assertEqual(sum(p['body']['type'] == 'engine_event' for p in seen), 16)
        seen[0]['body']['event'].clear()
        self.assertEqual(holder.closing_observations[0]['body']['event']['type'], 'usage')

    async def test_guardian_terminal_without_worker_completion_declines_after_queued_usage(self):
        loaded_module = component(self)
        holder = self.owner()
        holder._loop = asyncio.get_running_loop()
        holder._deadline = holder._loop.time() + 30
        holder._packets, holder._pending_publish, holder._final_drained = deque(), {}, None
        holder._available, holder._space = asyncio.Event(), asyncio.Event()
        holder._worker_identity = {'worker_pid': 300, 'worker_birth': 400}
        holder.native_drained = True
        holder._guardian_task = asyncio.create_task(asyncio.sleep(0))
        await holder._guardian_task
        await holder._publish(
            'worker', 1, {'type': 'engine_event', 'event': {'type': 'usage', 'tokens': 3}}
        )
        await holder._publish('guardian', 2, {'type': 'drained'})
        self.assertEqual(len(holder.closing_observations), 2)
        self.assertEqual((await holder.receive())['body']['event']['tokens'], 3)
        self.assertEqual((await holder.receive())['body']['type'], 'drained')
        with self.assertRaises(loaded_module.GuardianSessionV2Error):
            await asyncio.wait_for(holder.receive(), 0.05)
        self.assertFalse(holder._worker_complete)

    async def test_actual_short_file_writes_finished_public_bootstrap_and_zero_none_decline(self):
        holder = self.owner()
        message_body = b'bootstrap-framing\x00' + bytes(range(256)) * 4

        class ShortWriter:
            def __init__(self, file, failure=None):
                self.file, self.failure, self.calls = file, failure, 0

            def write(self, data):
                self.calls += 1
                if self.calls == 2 and self.failure is not False:
                    return self.failure
                return self.file.write(data[:17])

            def flush(self):
                self.file.flush()

        with tempfile.TemporaryFile() as destination:
            writer = ShortWriter(destination, False)
            holder._process = SimpleNamespace(stdin=writer)
            holder._write_public(message_body)
            destination.seek(0)
            self.assertEqual(destination.read(), message_body)
            self.assertGreater(writer.calls, 1)
        for failure in (0, None):
            with self.subTest(failure=failure), tempfile.TemporaryFile() as destination:
                holder._process = SimpleNamespace(stdin=ShortWriter(destination, failure))
                with self.assertRaises(OSError):
                    holder._write_public(message_body)

    async def test_iterator_abort_resolves_accounting_then_retains_received_and_queued_packets(
        self,
    ):
        loaded_module = component(self)
        accounting, release_accounting = asyncio.Event(), asyncio.Event()
        tardy, release_late = asyncio.Event(), asyncio.Event()
        kept = []

        class Session:
            def __init__(self, *positional, **named):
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
                return (
                    {
                        'sequence': 2,
                        'body': {'type': 'engine_event', 'event': {'type': 'usage', 'tokens': 3}},
                    },
                )

        async def earlier():
            accounting.set()
            await release_accounting.wait()

        async def shutting(observations):
            kept.extend(observations)
            tardy.set()
            await release_late.wait()

        with patch.object(loaded_module, 'GuardianSessionV2', Session):
            iterator = loaded_module.execute_worker_v2(
                'trial',
                {'deadline_at': time.time() + 30, 'capability_hash': 'c' * 64},
                {'trial_id': 'engineering', 'attempt': 1, 'path': r'C:\scratch'},
                config_pin={},
                workspace_root=r'C:\scratch',
                brain_id='engineering',
                before_engine_start=earlier,
                guardian_manifest={},
                policy={},
                image_policy={},
                launch_nonce='1' * 64,
                invocations=[],
                persist_before_allow=persist,
                on_closing_observations=shutting,
                environment={},
            )
            reading = asyncio.create_task(anext(iterator))
            await accounting.wait()
            reading.cancel()
            await asyncio.sleep(0)
            self.assertFalse(reading.done())
            release_accounting.set()
            await tardy.wait()
            reading.cancel()
            await asyncio.sleep(0)
            self.assertFalse(reading.done())
            release_late.set()
            with self.assertRaises(asyncio.CancelledError):
                await reading
            self.assertEqual([p['sequence'] for p in kept], [1, 2])
            self.assertEqual(kept[1]['body']['event']['tokens'], 3)


_WORKER_STUB = r"""import asyncio,base64,hashlib,json,os,socket,subprocess,sys
from improvement_native_protocol import decode_startup2,worker_binding
from improvement_private_channel import PrivateWorkerChannelV2
from improvement_native_capture import NativeDebugInvocation
from improvement_image_channel import ImageMetadataChannel
p=decode_startup2(sys.stdin.buffer.readline(8*1024*1024+1))
os.environ.clear();os.environ.update(p['environment'])
b=worker_binding(p);sock=socket.fromshare(base64.b64decode(p['private_share'],validate=True));sock.setblocking(False)
private=None
def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode('utf-8')
async def send(body):
 await private.send(body)
async def receive():
 return (await private.receive())['body']
class Process:
 def __init__(self,p):self.p=p;self.pid=p.pid
 async def wait(self):return await asyncio.to_thread(self.p.wait)
 async def aclose(self):await self.wait()
async def opener(argv,**kwargs):
 return Process(subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
  creationflags=kwargs['creationflags'],env=dict(os.environ),cwd=os.getcwd()))
async def native(item):
 argv=[SELECTED,'/d','/c','echo INERT_HOST_V2_MARKER']
 proof={}
 def validate(args):
  if args[1]!=subprocess.list2cmdline(argv) or args[5]!=0x08000006:return False
  proof.update(version=1,basis='engineering_actual_create_arguments',argv_hash=hashlib.sha256(canonical(argv)).hexdigest(),
   command_hash=hashlib.sha256(args[1].encode('utf-8')).hexdigest())
  return True
 channel=ImageMetadataChannel(socket.fromshare(base64.b64decode(item['share'],validate=True)),role='worker',nonce=item['nonce'],
  worker_pid=p['worker_pid'],worker_birth=p['worker_birth'],timeout=8,close_timeout=8)
 async def ack(frame):
  await send({'type':'dispatch_observed','purpose':item['purpose'],'nonce':item['nonce'],
   'native_pid':frame['native_pid'],'native_birth':frame['native_birth'],'dispatch':proof,
   'dispatch_hash':hashlib.sha256(canonical(proof)).hexdigest()})
  return await channel.exchange(frame)
 purpose='sdk_query' if item['purpose']=='query' else 'isolated_preflight'
 try:
  async with NativeDebugInvocation(opener,purpose=purpose,nonce=item['nonce'],validate_create=validate,image_ack=ack) as owner:
   proc=await owner.open_process(argv);await proc.wait()
 finally:await channel.aclose()
async def main():
 global private
 private=PrivateWorkerChannelV2(sock,binding=b,role='worker',timeout=8,close_timeout=8)
 await send({'type':'endpoints_adopted'})
 for item in p['images'][:2]:await native(item)
 ident=b['identity']
 await send({'type':'worker_ready',**ident,'capability_hash':p['request']['capability_hash']})
 await native(p['images'][2])
 await native(p['images'][3])
 await send({'type':'engine_start_requested',**ident})
 if (await receive())!={'type':'engine_start_ack',**ident}:raise ValueError('ACK')
 await send({'type':'engine_event',**ident,'event':{'type':'engineering_marker','content':'PRIVATE_ENGINE_MARKER'}})
 await send({'type':'worker_complete',**ident,'fixture_events':[],'tool_denials':[]})
 await private.aclose()
asyncio.run(main())
"""


@unittest.skipUnless(
    os.name == 'nt', 'Actual independent base-Python guardian and engineering worker'
)
class HostGuardianWindowsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = component(self)
        from improvement_native_bootstrap import _runtime_paths
        from improvement_native_image import ImageReadGuard
        from improvement_sandbox import worker_environment
        import msvcrt

        short = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local'))) / 'Temp'
        self.temp = tempfile.TemporaryDirectory(prefix='jh2-', dir=short)
        self.root = Path(self.temp.name)
        self.source, self.packages = self.root / 's', self.root / 'p'
        self.source.mkdir()
        self.packages.mkdir()
        for path in (
            self.packages / 'win32',
            self.packages / 'win32/lib',
            self.packages / 'pywin32_system32',
        ):
            path.mkdir(exist_ok=True)
        self.scratch = self.root / 'scratch'
        self.scratch.mkdir()
        self.private_home = self.root / 'PRIVATE_AUTH_HOME'
        self.private_home.mkdir()
        self.selected = self.root / 'inert.exe'
        shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', self.selected)
        labels = (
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
        for label in labels:
            shutil.copyfile(SERVER / label, self.source / label)
        (self.source / 'improvement_worker.py').write_text(
            'SELECTED=' + repr(str(self.selected)) + '\n' + _WORKER_STUB, encoding='utf-8'
        )

        def anchor(path):
            checksum = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            with ImageReadGuard(path, checksum) as guard, open(path, 'rb') as consumer:
                observed_value = guard.compare_file_handle(msvcrt.get_osfhandle(consumer.fileno()))[
                    'actual'
                ]
            return {
                lookup_key: observed_value[lookup_key]
                for lookup_key in ('sha256', 'volume_serial_64', 'file_id_128')
            } | {'path': path}

        self.guardian = {
            'version': 1,
            'entrypoint': 'guardian',
            'runtime': {label: anchor(path) for label, path in _runtime_paths().items()},
            'source': {
                'root': str(self.source),
                'files': {
                    p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in self.source.iterdir()
                },
            },
            'imports': {'site_packages': str(self.packages), 'files': {}},
        }
        self.policy = {
            'version': 1,
            'scratch': str(self.scratch),
            'bootstrap': {**self.guardian, 'entrypoint': 'trial'},
        }
        self.invocations = [
            {'purpose': intent, 'nonce': str(position + 2) * 64}
            for position, intent in enumerate(
                ('adapter_version', 'auth_status', 'sdk_version', 'query')
            )
        ]
        self.joins, self.packets, self.owners = [], [], []
        self.options = {
            'image_policy': {
                'version': 1,
                'path': str(self.selected),
                'sha256': hashlib.sha256(self.selected.read_bytes()).hexdigest(),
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
        self.startup = {
            'kind': 'trial',
            'request': {
                'version': 1,
                'config_pin': {'engineering': True},
                'workspace_root': str(self.root),
                'receipt': {**self.identity, 'path': str(self.scratch)},
                'capability_hash': 'c' * 64,
            },
            'environment': worker_environment(self.scratch, auth_home=self.private_home),
        }
        self.addAsyncCleanup(self.cleanup)

    async def persist(self, joined):
        self.joins.append(copy.deepcopy(joined))
        self.assertEqual(joined['dispatch']['basis'], 'engineering_actual_create_arguments')
        joined['native_pid'] = 1
        joined['dispatch']['basis'] = 'caller_mutation'
        return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

    def owner(self, **changes):
        holder = self.mod.GuardianSessionV2(
            self.guardian, self.policy, **{**self.options, **changes}
        )
        self.owners.append(holder)
        return holder

    async def finalize_unrecognized_engineering_resources(self, owner, children):
        # Standalone fixture finalizer. It is deliberately not evidence of product cleanup.
        # Each child below comes straight from this test's own Popen result, never from a bare PID.
        for subproc in children:
            if subproc.stdin and not subproc.stdin.closed:
                subproc.stdin.close()
            await asyncio.to_thread(subproc.wait, timeout=8)
        waiting = [job for job in owner._tasks if not job.done()]
        if waiting:
            unused, waiting = await asyncio.wait(waiting, timeout=8)
            self.assertFalse(waiting)
        for log_entry in owner._socket_records:
            if log_entry['socket'].fileno() >= 0:
                log_entry['socket'].close()
        for subproc in children:
            for flow in (subproc.stdin, subproc.stdout, subproc.stderr):
                if flow and not flow.closed:
                    flow.close()
            if not subproc._handle.closed:
                subproc._handle.Close()
        for guard in reversed(owner._guards):
            guard.close()
        self.mod._HOST_V2_RETAINED.discard(owner)

    async def test_incomplete_public_bootstrap_failure_supplies_stdin_eof_but_never_claims_flush(
        self,
    ):
        holder = self.mod.GuardianSessionV2(self.guardian, self.policy, **self.options)

        def partial(raw):
            holder._process.stdin.write(raw[:2])
            holder._process.stdin.flush()
            raise OSError('engineering_partial_bootstrap')

        try:
            with patch.object(holder, '_write_public', side_effect=partial):
                with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                    await holder.start(self.startup)
            self.assertTrue(
                holder._process.stdin.closed, 'partial framed bootstrap requires owned EOF'
            )
            await asyncio.to_thread(holder._process.wait, timeout=8)
            self.assertFalse(holder.closed)
            self.assertFalse(holder.native_drained)
            self.assertTrue(holder._guards)
            with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                await holder.aclose()
        finally:
            await self.finalize_unrecognized_engineering_resources(
                holder, [holder._process] if holder._process else []
            )

    async def test_actual_popen_success_then_boundary_exception_retains_acquisition_unrecognized(
        self,
    ):
        holder = self.mod.GuardianSessionV2(self.guardian, self.policy, **self.options)
        pristine, children = self.mod.subprocess.Popen, []

        def boundary(*positional, **named):
            subproc = pristine(*positional, **named)
            children.append(subproc)
            raise OSError('engineering_after_actual_popen_success')

        try:
            with patch.object(self.mod.subprocess, 'Popen', side_effect=boundary):
                with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                    await holder.start(self.startup)
            self.assertEqual(len(children), 1)
            self.assertIsNone(holder._process)
            self.assertFalse(holder.closed)
            self.assertTrue(holder._guards)
            with self.assertRaises(self.mod.GuardianSessionV2CleanupError):
                await holder.aclose()
        finally:
            await self.finalize_unrecognized_engineering_resources(holder, children)

    async def cleanup(self):
        for holder in self.owners:
            try:
                await holder.aclose()
            except BaseException:
                self.cleanup_diagnostic(holder)
                raise
        self.temp.cleanup()

    def cleanup_diagnostic(self, owner):
        # Only the function, the line and booleans are kept; startup output and stderr stay private.
        failure = (
            owner._cleanup_task.exception()
            if owner._cleanup_task and owner._cleanup_task.done()
            else None
        )
        print(
            'HOST_V2_CLEANUP',
            type(failure).__name__,
            [(entry.name, entry.lineno) for entry in traceback.extract_tb(failure.__traceback__)]
            if failure
            else [],
            'drained',
            owner.native_drained,
            'stopped',
            owner._stopped,
            'control_done',
            owner._guardian_task.done() if owner._guardian_task else None,
            'failure_type',
            type(owner._failure).__name__,
        )

    async def consume(self, owner):
        while True:
            frame = await owner.receive()
            self.packets.append(frame)
            self.assertEqual(frame['sequence'], len(self.packets))
            self.assertEqual(
                set(frame),
                {
                    'version',
                    'sequence',
                    'source',
                    'source_sequence',
                    'launch_nonce',
                    'worker_pid',
                    'worker_birth',
                    'body',
                },
            )
            if frame['body']['type'] == 'engine_start_requested':
                await owner.send_worker({'type': 'engine_start_ack', **self.identity})
            if frame['body']['type'] == 'worker_complete':
                break
        try:
            await owner.aclose()
        except BaseException:
            self.cleanup_diagnostic(owner)
            raise

    async def test_true_three_actor_private_startup_join_and_actual_terminal_flush(self):
        holder = self.owner()
        # Constructor arguments are snapshotted, so later mutation must not matter once a process starts.
        self.guardian['source']['files']['improvement_worker.py'] = '0' * 64
        self.options['image_policy']['sha256'] = '0' * 64
        api = self.mod._host_windows()
        pristine, sources = api.duplicate, []

        def duplicate(*positional):
            sources.append(positional[0])
            return pristine(*positional)

        with patch.object(api, 'duplicate', side_effect=duplicate):
            await holder.start(self.startup)
        self.assertEqual(len(sources), 4)
        self.assertTrue(all(item_value == int(holder._process._handle) for item_value in sources))
        self.assertNotEqual(holder.guardian_identity['guardian_pid'], os.getpid())
        self.assertNotEqual(
            holder.worker_identity['worker_pid'], holder.guardian_identity['guardian_pid']
        )
        await self.consume(holder)
        self.assertEqual(
            [entry['purpose'] for entry in self.joins],
            [entry['purpose'] for entry in self.invocations],
        )
        self.assertTrue(holder.closed)
        for file_path in self.options['fences']:
            folder = Path(file_path + '.native')
            self.assertFalse(folder.exists() and any(folder.iterdir()))
        self.assertTrue(any(frame['body']['type'] == 'engine_event' for frame in self.packets))

    async def test_waiting_durable_append_may_not_authorize_after_close(self):
        held, let_go = asyncio.Event(), asyncio.Event()

        async def waiting(joined):
            self.joins.append(joined)
            held.set()
            await let_go.wait()
            return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

        holder = self.owner(persist_before_allow=waiting)
        await holder.start(self.startup)
        await asyncio.wait_for(held.wait(), 8)
        shutting = asyncio.create_task(holder.aclose())
        await asyncio.sleep(0.01)
        let_go.set()
        await shutting
        self.assertTrue(holder.closed)
        self.assertFalse(any(frame['body']['type'] == 'engine_event' for frame in self.packets))

    async def test_ambiguous_stop_send_needs_actual_flush_and_retains_genuine_guardian_exit_code(
        self,
    ):
        held, let_go = asyncio.Event(), asyncio.Event()

        async def waiting(joined):
            held.set()
            await let_go.wait()
            return {'decision': 'allow', 'durable_evidence_hash': 'd' * 64}

        # The engineering guardian exits with 17 only after its genuine native drain has finished.
        destination = self.source / 'improvement_native_lifetime.py'
        with destination.open('a', encoding='utf-8') as produced:
            produced.write('\nif __name__ == "__main__": raise SystemExit(17)\n')
        self.guardian['source']['files'][destination.name] = hashlib.sha256(
            destination.read_bytes()
        ).hexdigest()
        holder = self.owner(persist_before_allow=waiting)
        await holder.start(self.startup)
        await asyncio.wait_for(held.wait(), 8)
        pristine = holder._send_command

        async def ambiguous(kind, **extra):
            outcome = await pristine(kind, **extra)
            if kind == 'stop':
                let_go.set()
                raise OSError('engineering_post_send_ambiguity')
            return outcome

        try:
            with patch.object(holder, '_send_command', side_effect=ambiguous):
                await holder.aclose()
        finally:
            let_go.set()
            # The guardian's independent reader stays held even when an assertion fails.
            await asyncio.wait_for(holder._drained_event.wait(), 8)
        self.assertTrue(holder.closed)
        self.assertEqual(holder._process.returncode, 17)

    async def test_finished_worker_gets_bounded_natural_flush_before_any_stop(self):
        let_go = self.scratch / 'engineering-release'
        destination = self.source / 'improvement_worker.py'
        content_text = destination.read_text(encoding='utf-8')
        content_text = content_text.replace(
            ' await private.aclose()\n',
            ' while not os.path.exists('
            + repr(str(let_go))
            + '): await asyncio.sleep(.005)\n await private.aclose()\n',
        )
        destination.write_text(content_text, encoding='utf-8')
        self.guardian['source']['files'][destination.name] = hashlib.sha256(
            destination.read_bytes()
        ).hexdigest()
        holder = self.owner()
        await holder.start(self.startup)
        while True:
            frame = await holder.receive()
            self.packets.append(frame)
            if frame['body']['type'] == 'engine_start_requested':
                await holder.send_worker({'type': 'engine_start_ack', **self.identity})
            if frame['body']['type'] == 'worker_complete':
                break
        self.assertFalse(holder.native_drained)
        self.assertFalse(holder._api.terminal(holder._slots['process'].value))
        stops = []
        pristine = holder._send_command

        async def track(kind, **extra):
            if kind == 'stop':
                stops.append(holder.native_drained)
            return await pristine(kind, **extra)

        with patch.object(holder, '_send_command', side_effect=track):
            shutting = asyncio.create_task(holder.aclose())
            try:
                await asyncio.sleep(0.025)
                self.assertEqual(
                    stops, [], 'completed live worker was stopped before bounded natural drain'
                )
            finally:
                let_go.write_bytes(b'engineering-only')
                await shutting
        self.assertTrue(holder.native_drained)
        self.assertTrue(holder.closed)
        self.assertEqual(stops, [])

    async def test_before_engine_accounting_ack_remains_separate_from_image_authorization(self):
        holder = self.owner()
        await holder.start(self.startup)
        while True:
            frame = await holder.receive()
            self.packets.append(frame)
            if frame['body']['type'] == 'engine_start_requested':
                break
        self.assertEqual(
            [entry['purpose'] for entry in self.joins],
            ['adapter_version', 'auth_status', 'sdk_version', 'query'],
        )
        await holder.aclose()
        self.assertFalse(any(frame['body']['type'] == 'engine_event' for frame in self.packets))


if __name__ == '__main__':
    unittest.main()
