"""How the native worker adopts its startup packet.

Nothing here signs in, starts the CLI, builds an SDK client or calls a model. The Windows class
launches a real child process and hands it real shared sockets, but the child only adopts them.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import base64
import copy
import hashlib
import importlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SECURE_FLAGS = ('-I', '-S', '-B')
CREATE_NO_WINDOW = 0x08000000
QUALIFICATION_ENDPOINT = 'http://127.0.0.1:15432'
BAD_SHARE = base64.b64encode(b'invalid-native-share').decode('ascii')


def worker_module(test):
    test.assertIsNotNone(
        importlib.util.find_spec('improvement_native_worker'), 'native worker session missing'
    )
    return importlib.import_module('improvement_native_worker')


def packet(kind='preflight', *, scratch=r'C:\private\scratch'):
    """A well-formed startup2 packet for one worker kind, rooted in `scratch`."""
    from improvement_native_protocol import _ENV_FIXED
    from improvement_native_protocol import _ENV_PATHS

    environment = {name: scratch for name in _ENV_PATHS}
    environment.update(_ENV_FIXED)
    # Every directory the worker could read state from points at an empty place in scratch.
    for name, folder in (
        ('TEMP', 'tmp'),
        ('TMP', 'tmp'),
        ('NAOTA_STATE_DIR', 'host-state'),
        ('BRAINS_DIR', 'empty-brains'),
        ('OBSIDIAN_VAULT_PATH', 'empty-vault'),
        ('BRAIN_PATH', 'empty-brain'),
        ('SOURCES_PATH', 'empty-sources'),
    ):
        environment[name] = scratch + '\\' + folder

    config_pin = {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'selected',
        'reasoning': 'high',
        'cli_path': r'C:\private\inert.exe',
        'cli_hash': 'a' * 64,
        'cli_version': '2.1.99',
        'sdk_version': '0.2.116',
        'profile_version': 'unqualified-test',
        'profile_hash': 'b' * 64,
    }
    request = {'version': 1, 'config_pin': config_pin}
    image_purposes = ['adapter_version', 'auth_status']
    if kind != 'preflight':
        receipt = {'path': scratch, 'attempt': 1, 'input_hash': 'c' * 64}
        if kind == 'trial':
            receipt['trial_id'] = 'owned'
        else:
            receipt.update(operation_id='owned', role='improver', purpose='improve_propose')
        request.update(workspace_root=scratch, receipt=receipt, capability_hash='d' * 64)
        image_purposes += ['sdk_version', 'query']

    placeholder_share = base64.b64encode(b'constructor-only').decode('ascii')
    images = [
        # Nonces '2...', '3...' and so on, one per image, distinct from the launch nonce.
        {'purpose': purpose, 'nonce': str(index + 2) * 64, 'share': placeholder_share}
        for index, purpose in enumerate(image_purposes)
    ]
    return {
        'version': 2,
        'type': 'startup2',
        'kind': kind,
        'launch_nonce': '1' * 64,
        'worker_pid': 101,
        'worker_birth': 102,
        'private_share': placeholder_share,
        'images': images,
        'request': request,
        'environment': environment,
    }


class NativeWorkerContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup3_is_declared_precheck_only_and_default_route_never_adopts_it(self):
        from improvement_qualification_protocol import encode_startup3
        from test_improvement_qualification_protocol import startup

        worker = worker_module(self)
        preflight = startup('preflight')
        # fromshare may be missing on this platform; creating it here is only a tripwire that
        # proves nothing was acquired, not a stand-in for adopting a native endpoint.
        tripwire = AssertionError('no acquisition')
        with patch.object(worker.socket, 'fromshare', side_effect=tripwire, create=True):
            with self.assertRaises(ValueError):
                worker.NativeWorkerSessionV2(preflight, namespace='preflight')
            with self.assertRaises(ValueError):
                await worker.run_startup2(encode_startup3(preflight), entrypoint='trial')
            with self.assertRaises(ValueError):
                await worker.run_startup3(encode_startup3(preflight), entrypoint='operation')
            for kind in ('trial', 'operation'):
                with self.assertRaises(ValueError):
                    worker.NativeWorkerSessionV2.from_startup3(startup(kind), namespace=kind)
                with self.assertRaises(ValueError):
                    await worker.run_startup3(encode_startup3(startup(kind)), entrypoint='trial')

            session = worker.NativeWorkerSessionV2.from_startup3(preflight, namespace='preflight')
            self.assertEqual(session._packet['qualification'], preflight['qualification'])
            # The session keeps its own copy: changing the caller's dict afterwards is not seen.
            preflight['qualification']['run_hash'] = '0' * 64
            self.assertNotEqual(session._packet['qualification'], preflight['qualification'])
            await session.aclose()

    async def test_closed_constructor_snapshots_without_socket_environment_or_sdk_side_effect(self):
        worker = worker_module(self)
        startup = packet()
        environ_before = dict(os.environ)
        session = worker.NativeWorkerSessionV2(startup, namespace='preflight')
        startup['environment']['HOME'] = 'MUTATED'
        self.assertNotEqual(session._packet['environment']['HOME'], 'MUTATED')
        self.assertEqual(dict(os.environ), environ_before)
        self.assertFalse(session.closed)
        with self.assertRaises(worker.NativeWorkerError):
            _ = session.runtime
        await session.aclose()
        self.assertTrue(session.closed)

    async def test_namespace_and_closed_startup_refuse_before_adoption(self):
        worker = worker_module(self)
        for namespace in ('', 'trial', True, None):
            with self.subTest(namespace=namespace), self.assertRaises((ValueError, TypeError)):
                worker.NativeWorkerSessionV2(packet(), namespace=namespace)
        bad_fields = ({'version': True}, {'unexpected': 'PRIVATE'}, {'worker_birth': False})
        for override in bad_fields:
            with self.subTest(keys=list(override)), self.assertRaises((ValueError, TypeError)):
                worker.NativeWorkerSessionV2({**packet(), **override}, namespace='preflight')

    async def test_all_supported_namespace_constructors_have_no_execution_authority(self):
        worker = worker_module(self)
        for kind in ('preflight', 'trial', 'operation'):
            session = worker.NativeWorkerSessionV2(packet(kind), namespace=kind)
            with self.subTest(kind=kind), self.assertRaises(worker.NativeWorkerError):
                await session.send({'type': 'endpoints_adopted'})
            await session.aclose()
            self.assertTrue(session.closed)


# The child process. It adopts the packet it reads on stdin, then prints one JSON line that
# describes what happened, so the parent test can check it. `mode` picks a scenario.
_CHILD = r"""
import asyncio
import builtins
import json
import os
import socket
import sys

sys.path.insert(0, sys.argv[1])
from improvement_native_worker import NativeWorkerSessionV2

mode = sys.argv[2]
startup = json.loads(sys.stdin.buffer.readline())
environ_at_start = dict(os.environ)
if startup['version'] == 3:
    session = NativeWorkerSessionV2.from_startup3(startup, namespace=startup['kind'])
else:
    session = NativeWorkerSessionV2(startup, namespace=startup['kind'])

# For each sensitive module, note whether the worker environment was already in place when it
# was imported. The qualification_factory_* modes also wrap the SDK factory to tamper with it.
WATCHED = ('improvement_private_channel', 'improvement_image_channel', 'improvement_native_sdk')
env_ready_at_import = []
real_import = builtins.__import__


def tamper_factory(module):
    real_factory = module.NativeInvocationSet.from_qualification_worker

    def factory(cls, current):
        if mode == 'qualification_factory_environment':
            os.environ['ANTHROPIC_BASE_URL'] = 'http://127.0.0.1:15433'
        elif mode == 'qualification_factory_record':
            current._records[0]['acquisition_unknown'] = True
        elif mode == 'qualification_factory_run':
            current._packet['qualification']['run_hash'] = '0' * 64
        try:
            return real_factory(current)
        finally:
            # Undo the injected record fault so the close afterwards is a real known close.
            if mode == 'qualification_factory_record':
                current._records[0]['acquisition_unknown'] = False

    module.NativeInvocationSet.from_qualification_worker = classmethod(factory)


def watching_import(name, *args, **kwargs):
    if name in WATCHED:
        env_ready_at_import.append(dict(os.environ) == startup['environment'])
    module = real_import(name, *args, **kwargs)
    if name == 'improvement_native_sdk' and mode.startswith('qualification_factory_'):
        tamper_factory(module)
    return module


builtins.__import__ = watching_import

if mode == 'cancel':
    # Fill the send buffer of the first adopted socket so the next send blocks, giving the
    # parent a send to cancel in the middle of.
    real_fromshare = socket.fromshare
    adopted_count = [0]

    def clogged_fromshare(info):
        sock = real_fromshare(info)
        adopted_count[0] += 1
        if adopted_count[0] == 1:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
            sock.setblocking(False)
            for _ in range(4096):
                try:
                    sock.send(b'x' * 4096)
                except BlockingIOError:
                    break
            else:
                raise RuntimeError('fixture_backpressure_unavailable')
        return sock

    socket.fromshare = clogged_fromshare


class ActiveRuntime:
    # Stands in for the runtime during dispatch_failure. The real metadata socket is already
    # closed and no fake native identity is attested: this only models the order
    # capture -> dispatch -> runtime close.
    def __init__(self, real_runtime):
        self.real_runtime = real_runtime
        self.active = None
        self.reentrant = False

    async def dispatch(self):
        self.active = asyncio.current_task()
        try:
            await self.real_runtime._emit({
                'type': 'dispatch_observed', 'purpose': 'adapter_version',
                'nonce': startup['images'][0]['nonce'], 'native_pid': 1, 'native_birth': 1,
                'dispatch_hash': '0' * 64, 'dispatch': {},
            })
        finally:
            self.active = None

    async def aclose(self):
        if self.active is not None and not self.active.done():
            self.reentrant = True
            done, _ = await asyncio.wait((self.active,), timeout=0.05)
            if self.active not in done:
                raise RuntimeError('fixture_active_callback_cycle')
        await self.real_runtime.aclose()


async def adopt_with_repeated_cancel():
    adoption = asyncio.create_task(session.adopt())
    for _ in range(2000):
        private = session._private
        if private is not None and any(not task.done() for task in private._tasks):
            break
        if adoption.done():
            raise RuntimeError('fixture_gate_missing')
        await asyncio.sleep(0.001)
    else:
        raise RuntimeError('fixture_gate_timeout')
    for _ in range(4):
        adoption.cancel()
        await asyncio.sleep(0)
    await adoption


async def main():
    report = {'adopted': False, 'error_type': None, 'closed': False, 'env_unchanged': False}
    try:
        if mode == 'cancel':
            await adopt_with_repeated_cancel()
        else:
            await session.adopt()
        report.update(
            adopted=True,
            env_exact=dict(os.environ) == startup['environment'],
            runtime_cwd=session.runtime._cwd,
            sdk_imported='claude_agent_sdk' in sys.modules,
            initial_scratch_preserved=session._scratch == environ_at_start['HOME'],
            login_home_preserved=os.environ['HOME'] == startup['environment']['HOME'],
            imports_after_env=all(env_ready_at_import),
            runtime_commands=len(session.runtime.captures),
        )
        if mode == 'dispatch_failure':
            stand_in = ActiveRuntime(session.runtime)
            session._runtime = stand_in
            await session._private.aclose()
            try:
                await stand_in.dispatch()
            finally:
                report['runtime_cleanup_reentrant'] = stand_in.reentrant
        elif mode == 'eof':
            await session.receive()
        elif startup['kind'] != 'preflight':
            capability = startup['request']['capability_hash']
            ready = {'type': 'worker_ready', **session._binding['identity']}
            ready['capability_hash'] = capability
            await session.send(ready)
            report['ack'] = await session.receive()
    except BaseException as error:
        report['error_type'] = type(error).__name__
    finally:
        try:
            await session.aclose()
        except BaseException as error:
            report['cleanup_error_type'] = type(error).__name__
        records = session._records
        report.update(
            closed=session.closed,
            env_unchanged=dict(os.environ) == environ_at_start,
            environment_started=session._environment_started,
            records=len(records),
            acquisition_unknown=any(record['acquisition_unknown'] for record in records),
            channels_closed=all(
                record['channel'] is None or record['channel'].closed for record in records
            ),
            retained=session in sys.modules['improvement_native_worker']._RETAINED,
        )
    print(json.dumps(report, separators=(',', ':')), flush=True)


asyncio.run(main())
"""


def _sha256(value):
    from improvement_native_protocol import _canonical

    return hashlib.sha256(_canonical(value)).hexdigest()


def _upgrade_to_startup3(startup, base_dir):
    """Turn a startup2 packet into a qualification startup3 packet, in place."""
    from improvement_qualification_environment import dummy_environment

    startup.update(version=3, type='startup3')
    startup['request']['config_pin']['profile_version'] = 'claude-owned-images-v3'
    startup['environment'] = dummy_environment(
        startup['environment'], endpoint=QUALIFICATION_ENDPOINT
    )
    scope = {
        'version': 1,
        'domain': 'qualification',
        'account_ready': False,
        'run_nonce': '9' * 64,
        'root': str(base_dir),
        'brain_id': str(base_dir / 'brain'),
        'pin_hash': _sha256(startup['request']['config_pin']),
        'release_fingerprint': '8' * 64,
        'review_hash': '7' * 64,
        'endpoint': QUALIFICATION_ENDPOINT,
        'maximum_queries': 4,
        'created_at': 1000.0,
        'deadline_at': 1300.0,
    }
    startup['qualification'] = {
        'version': 1,
        'run_hash': _sha256(scope),
        'scope': scope,
        'environment_hash': _sha256(startup['environment']),
        'attempt_link': None,
    }


def _launch_environment(scratch):
    """The bare environment the child starts with, before it installs the packet's own."""
    environment = dict.fromkeys(
        ('HOME', 'USERPROFILE', 'TEMP', 'TMP', 'APPDATA', 'LOCALAPPDATA'), str(scratch)
    )
    environment['SYSTEMROOT'] = os.environ.get('SYSTEMROOT', r'C:\Windows')
    environment['WINDIR'] = r'C:\Windows'
    environment['PATH'] = str(Path(sys._base_executable).parent)
    return environment


def _close_quietly(child, host_channel_open, socket_pairs):
    for index, (host_end, child_end) in enumerate(socket_pairs):
        # Pair 0's host end belongs to the host channel once that exists; it closes it.
        if index != 0 or not host_channel_open:
            host_end.close()
        child_end.close()
    for stream in (child.stdin, child.stdout, child.stderr):
        if stream is not None:
            stream.close()


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated,
    'real fromshare fixtures require isolated Windows driver',
)
class NativeWorkerWindowsTests(unittest.IsolatedAsyncioTestCase):
    def assert_flags(self, outcome, *, true=(), false=()):
        for key in true:
            self.assertTrue(outcome[key], key)
        for key in false:
            self.assertFalse(outcome[key], key)

    def assert_child_alive(self, api, handle, pid, birth=None):
        self.assertEqual(api.process_id(handle), pid)
        if birth is not None:
            self.assertEqual(api.birth(handle), birth)
        self.assertFalse(api.wait(handle))

    async def run_child(
        self,
        kind='preflight',
        *,
        change=None,
        mode='normal',
        flags=SECURE_FLAGS,
        wrong_cwd=False,
        qualification=False,
    ):
        worker_module(self)
        from improvement_native_capture_win32 import backend
        from improvement_native_protocol import worker_binding
        from improvement_private_channel import PrivateWorkerChannelV2

        api = backend()
        with tempfile.TemporaryDirectory(prefix='native-worker-') as folder:
            base_dir = Path(folder)
            scratch = base_dir / 'scratch'
            workspace = base_dir / 'workspace'
            login = base_dir / 'external-empty-login'
            for directory in (scratch, workspace, login):
                directory.mkdir()

            startup = packet(kind, scratch=str(scratch))
            startup['environment'].update(
                HOME=str(login),
                USERPROFILE=str(login),
                APPDATA=str(login / 'AppData/Roaming'),
                LOCALAPPDATA=str(login / 'AppData/Local'),
            )
            if qualification:
                _upgrade_to_startup3(startup, base_dir)
            if kind != 'preflight':
                startup['request']['receipt']['path'] = str(workspace)

            child = subprocess.Popen(
                [sys._base_executable, *flags, '-c', _CHILD, str(SERVER), mode],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(scratch if wrong_cwd else SERVER),
                env=_launch_environment(scratch),
                creationflags=CREATE_NO_WINDOW,
            )
            handle = int(child._handle)
            birth = api.birth(handle)
            self.assert_child_alive(api, handle, child.pid)
            startup['worker_pid'], startup['worker_birth'] = child.pid, birth
            # One pair for the private channel plus one per image channel.
            socket_pairs = [socket.socketpair() for _ in range(len(startup['images']) + 1)]
            host_channel = None
            try:
                shares = []
                for _, child_end in socket_pairs:
                    self.assert_child_alive(api, handle, child.pid, birth)
                    shared = child_end.share(child.pid)
                    shares.append(base64.b64encode(shared).decode('ascii'))
                startup['private_share'] = shares[0]
                for image, share in zip(startup['images'], shares[1:]):
                    image['share'] = share
                untouched = copy.deepcopy(startup)
                if change is not None:
                    change(startup)
                # The host binds to the child it actually launched, even when the test hands
                # the worker a wrong pid or birth in its receipt.
                host_view = {**untouched, 'worker_pid': child.pid, 'worker_birth': birth}
                if qualification:
                    from improvement_qualification_protocol import worker_binding3

                    binding = worker_binding3(host_view)
                else:
                    binding = worker_binding(host_view)
                host_channel = PrivateWorkerChannelV2(
                    socket_pairs[0][0], binding=binding, role='host'
                )
                for _, child_end in socket_pairs:
                    child_end.close()

                child.stdin.write(json.dumps(startup).encode() + b'\n')
                child.stdin.flush()
                child.stdin.close()
                child.stdin = None

                adoption_expected = (
                    change is None
                    and flags == SECURE_FLAGS
                    and not wrong_cwd
                    and mode != 'cancel'
                    and not mode.startswith('qualification_factory_')
                )
                if adoption_expected:
                    message = await host_channel.receive(timeout=8)
                    self.assertEqual(message['body'], {'type': 'endpoints_adopted'})
                    if mode == 'eof':
                        await host_channel.aclose()
                    elif kind != 'preflight':
                        message = await host_channel.receive(timeout=8)
                        self.assertEqual(message['body']['type'], 'worker_ready')
                        identity = worker_binding(startup)['identity']
                        await host_channel.send({'type': 'engine_start_ack', **identity})

                stdout, stderr = await asyncio.to_thread(child.communicate, timeout=12)
                self.assertEqual(child.returncode, 0, stderr.decode(errors='replace')[-1000:])
                self.assertTrue(api.wait(handle))
                outcome = json.loads(stdout)
                outcome['expected_runtime_cwd'] = str(scratch if kind == 'preflight' else workspace)
                return outcome
            finally:
                if child.poll() is None:
                    child.terminate()
                    await asyncio.to_thread(child.wait, timeout=8)
                if host_channel is not None:
                    await host_channel.aclose()
                _close_quietly(child, host_channel is not None, socket_pairs)

    async def test_genuine_precheck_adoption_installs_env_before_runtime_without_cli_or_sdk(self):
        outcome = await self.run_child()
        self.assert_flags(
            outcome,
            true=(
                'adopted',
                'closed',
                'env_exact',
                'imports_after_env',
                'login_home_preserved',
                'initial_scratch_preserved',
            ),
        )
        self.assertEqual(outcome['runtime_cwd'], outcome['expected_runtime_cwd'])
        self.assertEqual(outcome['runtime_commands'], 0)
        self.assertFalse(outcome['sdk_imported'])
        self.assertTrue(outcome['channels_closed'])

    async def test_startup3_actual_adoption_constructs_sdk_only_after_exact_dummy_environment(self):
        outcome = await self.run_child(qualification=True)
        self.assert_flags(outcome, true=('adopted', 'closed', 'env_exact', 'imports_after_env'))
        self.assertEqual(outcome['records'], 3)
        self.assertFalse(outcome['sdk_imported'])
        self.assertEqual(outcome['runtime_commands'], 0)
        self.assertTrue(outcome['channels_closed'])

    async def test_startup3_actual_factory_refuses_changed_environment_run_and_private_record(
        self,
    ):
        for tampered in ('environment', 'run', 'record'):
            with self.subTest(mode=tampered):
                outcome = await self.run_child(
                    qualification=True, mode='qualification_factory_' + tampered
                )
                self.assertFalse(outcome['adopted'])
                self.assertTrue(outcome['closed'])
                self.assertEqual(outcome['records'], 3)
                self.assertTrue(outcome['channels_closed'])

    async def test_startup3_actual_fromshare_failure_retains_unknown_for_enclosing_process_flush(
        self,
    ):
        def corrupt_first_image(startup):
            startup['images'][0]['share'] = BAD_SHARE

        outcome = await self.run_child(qualification=True, change=corrupt_first_image)
        self.assert_flags(
            outcome,
            true=('retained', 'acquisition_unknown', 'channels_closed'),
            false=('adopted', 'closed'),
        )

    async def test_genuine_trial_and_operation_body_channels_use_closed_protocol(self):
        for kind in ('trial', 'operation'):
            with self.subTest(kind=kind):
                outcome = await self.run_child(kind)
                self.assert_flags(outcome, true=('adopted', 'closed'))
                self.assertEqual(outcome['runtime_cwd'], outcome['expected_runtime_cwd'])
                self.assertEqual(outcome['ack']['type'], 'engine_start_ack')
                self.assertFalse(outcome['sdk_imported'])

    async def test_actual_self_incarnation_refuses_wrong_pid_and_birth_before_env_or_fromshare(
        self,
    ):
        for field in ('worker_pid', 'worker_birth'):

            def off_by_one(startup):
                startup[field] += 1

            with self.subTest(name=field):
                outcome = await self.run_child(change=off_by_one)
                self.assert_flags(
                    outcome, true=('env_unchanged',), false=('adopted', 'environment_started')
                )
                self.assertEqual(outcome['records'], 0)
                self.assertTrue(outcome['closed'])

    async def test_actual_absent_isolation_and_wrong_cwd_refuse_before_env_or_sockets(self):
        # Dropping -I or -S, or starting in the wrong folder, must stop the child early.
        for launch in ({'flags': ('-S', '-B')}, {'flags': ('-I', '-B')}, {'wrong_cwd': True}):
            with self.subTest(args=launch):
                outcome = await self.run_child(**launch)
                self.assertFalse(outcome['environment_started'])
                self.assertEqual(outcome['records'], 0)
                self.assertTrue(outcome['closed'])

    async def test_precheck_scratch_mismatch_refuses_before_environment(self):
        def foreign_temp(startup):
            startup['environment']['TEMP'] += '-foreign'

        outcome = await self.run_child(change=foreign_temp)
        self.assertFalse(outcome['environment_started'])
        self.assertEqual(outcome['records'], 0)
        self.assertTrue(outcome['closed'])

    async def test_genuine_fromshare_failure_after_private_adoption_retains_unknown_until_process_exit(
        self,
    ):
        def corrupt_first_image(startup):
            startup['images'][0]['share'] = BAD_SHARE

        outcome = await self.run_child(change=corrupt_first_image)
        self.assert_flags(
            outcome,
            true=('environment_started', 'acquisition_unknown', 'retained', 'channels_closed'),
            false=('adopted', 'closed'),
        )

    async def test_runtime_constructor_failure_closes_all_known_adopted_channels(self):
        def unsupported_sdk(startup):
            startup['request']['config_pin']['sdk_version'] = 'unsupported'

        outcome = await self.run_child(change=unsupported_sdk)
        self.assert_flags(
            outcome, true=('closed', 'channels_closed'), false=('adopted', 'acquisition_unknown')
        )

    async def test_private_host_eof_drains_session_without_runtime_command(self):
        outcome = await self.run_child(mode='eof')
        self.assert_flags(outcome, true=('adopted', 'closed'))
        self.assertEqual(outcome['error_type'], 'NativeWorkerError')
        self.assertEqual(outcome['runtime_commands'], 0)

    async def test_repeated_adopt_cancellation_closes_waiting_genuine_socket_send(self):
        outcome = await self.run_child(mode='cancel')
        self.assert_flags(outcome, true=('closed', 'channels_closed'), false=('adopted',))
        self.assertEqual(outcome['error_type'], 'CancelledError')

    async def test_active_runtime_dispatch_failure_unwinds_before_worker_teardown(self):
        outcome = await self.run_child(mode='dispatch_failure')
        self.assert_flags(outcome, true=('adopted', 'closed'))
        self.assertFalse(
            outcome['runtime_cleanup_reentrant'],
            'capture callback must unwind before worker cleanup',
        )
        self.assertEqual(outcome['error_type'], 'NativeWorkerError')


if __name__ == '__main__':
    unittest.main()
