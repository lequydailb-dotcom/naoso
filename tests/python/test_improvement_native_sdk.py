"""The native SDK owner, driven through fake capture and IO plus the real local SDK builder.

No account is signed in and no real Claude client runs. Other test files borrow pin(),
Capture and the NativeSDKTests setup helpers, so those keep their names, and the
borrowed helpers only call module-level functions.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SYSTEM_PROMPT = 'PRIVATE_SYSTEM'
SELECTED_MODEL = 'selected-model'
FIXTURE_TOOL = 'mcp__fixture__fixture_read'
POLICY_HASH = '3' * 64
EMPTY_DIR = r'C:\empty'
WORK_DIR = r'C:\work'
USER_LINE = '{"type":"user"}\n'
CHANNEL_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
# CREATE_NO_WINDOW | CREATE_SUSPENDED | DEBUG_ONLY_THIS_PROCESS, as a real capture passes.
CREATION_FLAGS = 0x08000006
SDK_HARDENING_FLAGS = (
    'no-session-persistence',
    'disable-slash-commands',
    'no-chrome',
    'restricted',
    'safe-mode',
)
RUNTIME_KEYS = {
    'platform',
    'cli_hash',
    'sdk_version',
    'profile_hash',
    'managed_policy',
    'cli_version',
    'auth',
}
ISOLATED_WINDOWS = os.name == 'nt' and sys.flags.isolated


def component(test):
    spec = importlib.util.find_spec('improvement_native_sdk')
    test.assertIsNotNone(spec, 'native SDK owner missing')
    return importlib.import_module('improvement_native_sdk')


def pin():
    """A fresh engine pin for a selected CLI that is never actually launched."""
    return {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': SELECTED_MODEL,
        'reasoning': 'high',
        'cli_path': r'C:\owned\selected.exe',
        'cli_hash': '1' * 64,
        'cli_version': '2.1.99',
        'sdk_version': '0.2.116',
        'profile_version': 'native-test',
        'profile_hash': '2' * 64,
    }


def user_message_line(content):
    body = {
        'type': 'user',
        'message': {'role': 'user', 'content': content},
        'parent_tool_use_id': None,
        'session_id': 'default',
    }
    return json.dumps(body) + '\n'


def auth_status_output():
    status = {
        'loggedIn': True,
        'authMethod': 'claude.ai',
        'apiProvider': 'firstParty',
        'subscriptionType': 'max',
    }
    return json.dumps(status).encode()


def purposes_launched():
    return [capture.options['purpose'] for capture in Capture.instances]


def query_launched():
    return 'sdk_query' in purposes_launched()


async def ignore_write(*args, **kwargs):
    return None


class FakeImageChannel:
    """Stands in for ImageMetadataChannel and always answers with the stored decision."""

    def __init__(self, purpose, order):
        self._nonce = hashlib.sha256(purpose.encode()).hexdigest()
        self._role = 'worker'
        self._worker_pid = 101
        self._worker_birth = 102
        self.order = order
        self.closed = False
        self.decision = 'allow'

    async def exchange(self, frame):
        self.order.append(('image', frame['nonce']))
        return {
            'version': 1,
            'type': 'native_image_ack',
            'nonce': self._nonce,
            'worker_birth': 102,
            'native_birth': 202,
            'decision': self.decision,
        }

    async def aclose(self):
        self.closed = True


class ScriptedReceiveStream:
    def __init__(self, values=()):
        self.values = list(values)

    async def receive(self, maximum=65536):
        import anyio

        if self.values:
            return self.values.pop(0)
        raise anyio.EndOfStream

    async def aclose(self):
        pass


class RecordingSendStream:
    def __init__(self):
        self.sent = []
        self.error = None

    async def send(self, data):
        if self.error:
            raise self.error
        self.sent.append(data)

    async def aclose(self):
        pass


class FakeProcess:
    def __init__(self, output=b'2.1.99 (local)\n', code=0):
        self.pid = 201
        self.returncode = code
        self.stdout = ScriptedReceiveStream([output])
        self.stderr = ScriptedReceiveStream()
        self.stdin = RecordingSendStream()
        self.closed = False
        self.closed_signal = asyncio.Event()

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    async def aclose(self):
        self.closed = True
        self.closed_signal.set()

    def terminate(self):
        self.returncode = 1

    def kill(self):
        self.returncode = 1


def image_create_frame(nonce):
    """The creation report a real capture would send for a suspended native child."""
    frame = {'version': 1, 'type': 'native_image_create', 'nonce': nonce}
    frame.update(worker_pid=101, worker_birth=102, creator_thread=103)
    frame.update(native_pid=201, native_birth=202, native_tid=203, native_thread_birth=204)
    frame.update(hfile=205, hprocess=206, hthread=207, bootstrap_count=1, kill_on_exit=True)
    return frame


class Capture:
    """Replaces NativeDebugInvocation; every instance is recorded on the class."""

    instances = []
    outputs = []
    fail_close = False

    def __init__(self, opener, **kwargs):
        self.options = kwargs
        self.process = None
        self.closed = False
        self.terminal = False
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    def _next_process(self):
        queued = type(self).outputs
        if queued:
            return queued.pop(0)
        # A query child keeps running; the short fixed probes have already exited.
        still_running = self.options['purpose'] == 'sdk_query'
        return FakeProcess(code=None if still_running else 0)

    async def open_process(self, argv, **kwargs):
        self.argv = copy.deepcopy(argv)
        self.kwargs = copy.deepcopy(kwargs)
        create_arguments = (
            None,
            subprocess.list2cmdline(argv),
            None,
            None,
            True,
            CREATION_FLAGS,
            kwargs.get('env'),
            kwargs.get('cwd'),
            None,
        )
        if self.options['validate_create'](create_arguments) is not True:
            raise OSError('capture refused')
        self.process = self._next_process()
        acknowledgement = await self.options['image_ack'](image_create_frame(self.options['nonce']))
        if acknowledgement['decision'] != 'allow':
            raise OSError('capture denied')
        return self.process

    async def aclose(self):
        if type(self).fail_close:
            raise OSError('PRIVATE_CLOSE')
        if self.process:
            await self.process.aclose()
        self.closed = True
        self.terminal = True

    async def __aexit__(self, *args):
        await self.aclose()


@unittest.skipUnless(ISOLATED_WINDOWS, 'owned SDK transport requires isolated Windows driver')
class NativeSDKTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.m = component(self)
        self.pipe_patch = patch.object(self.m, 'ImageMetadataChannel', FakeImageChannel)
        self.pipe_patch.start()
        self.addCleanup(self.pipe_patch.stop)
        self.order = []
        self.channels = {
            purpose: FakeImageChannel(purpose, self.order) for purpose in CHANNEL_PURPOSES
        }

        async def emit(frame):
            self.order.append(('dispatch', copy.deepcopy(frame)))

        self.emit = emit
        from improvement_native_protocol import _ENV_PATHS, _ENV_FIXED

        self.env = dict.fromkeys(_ENV_PATHS, EMPTY_DIR)
        self.env.update(_ENV_FIXED)
        self.cwd = WORK_DIR
        self.owner = self.m.NativeInvocationSet(
            pin(),
            image_channels=self.channels,
            emit_dispatch=emit,
            environment=self.env,
            cwd=self.cwd,
            source_policy_hash=POLICY_HASH,
        )
        Capture.instances = []
        Capture.outputs = []
        Capture.fail_close = False
        self.capture_patch = patch.object(self.m, 'NativeDebugInvocation', Capture)
        self.capture_patch.start()
        self.addCleanup(self.capture_patch.stop)
        self.hash_patch = patch.object(self.m, '_hash_cli', return_value=pin()['cli_hash'])
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)

    async def asyncTearDown(self):
        Capture.fail_close = False
        if self.owner.closed:
            return
        await self.owner.aclose()

    def _construct(self, engine_pin, **overrides):
        arguments = {
            'image_channels': self.channels,
            'emit_dispatch': self.emit,
            'environment': self.env,
            'cwd': self.cwd,
            'source_policy_hash': POLICY_HASH,
        }
        arguments.update(overrides)
        return self.m.NativeInvocationSet(engine_pin, **arguments)

    async def test_dummy_environment_cannot_enter_default_constructor_or_unadopted_factory(self):
        from improvement_qualification_environment import dummy_environment
        from improvement_native_worker import NativeWorkerSessionV2
        from test_improvement_qualification_protocol import startup

        placeholder_env = dummy_environment(self.env, endpoint='http://127.0.0.1:15432')
        with self.assertRaises(ValueError):
            self._construct(pin(), environment=placeholder_env)
        worker_session = NativeWorkerSessionV2.from_startup3(
            startup('preflight'), namespace='preflight'
        )
        try:
            factory = self.m.NativeInvocationSet.from_qualification_worker
            with self.assertRaisesRegex(TypeError, 'active_qualification_worker_required'):
                factory(worker_session)
            with self.assertRaises(TypeError):
                factory(object())
            self.assertEqual(Capture.instances, [])
        finally:
            await worker_session.aclose()

    async def preflight(self):
        Capture.outputs = [FakeProcess(), FakeProcess(auth_status_output())]
        return await self.owner.preflight(managed_policy='absent')

    def options(self):
        from claude_agent_sdk import ClaudeAgentOptions

        fixture_server = {'type': 'sdk', 'name': 'fixture', 'instance': object()}
        return ClaudeAgentOptions(
            cli_path=pin()['cli_path'],
            cwd=self.cwd,
            system_prompt=SYSTEM_PROMPT,
            model=SELECTED_MODEL,
            effort='high',
            tools=[],
            allowed_tools=[FIXTURE_TOOL],
            mcp_servers={'fixture': fixture_server},
            strict_mcp_config=True,
            setting_sources=[],
            permission_mode='default',
            settings='{"fastMode":false,"disableAllHooks":true}',
            extra_args=dict.fromkeys(SDK_HARDENING_FLAGS),
            env=dict(self.env),
        )

    def policy(self):
        return {
            'version': 2,
            'cli_path': pin()['cli_path'],
            'model': SELECTED_MODEL,
            'reasoning': 'high',
            'prompt_hash': hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            'cwd': self.cwd,
            'tools': [FIXTURE_TOOL],
            'tool_policy': 'fixture_only',
        }

    def transport(self, callback=None):
        on_write = callback or ignore_write
        return self.owner.transport(
            self.options(), query_policy=self.policy(), on_user_write=on_write
        )

    async def connect(self, transport):
        with patch.dict(os.environ, self.env, clear=True):
            await transport.connect()

    async def connected(self, callback=None):
        """Preflight, then open a query transport under the pinned environment."""
        await self.preflight()
        transport = self.transport(callback)
        await self.connect(transport)
        return transport

    def assert_query_closed(self):
        self.assertTrue(Capture.instances[-1].closed)

    async def test_stable_preflight_and_dispatch_before_image(self):
        runtime = await self.preflight()
        self.assertEqual(set(runtime), RUNTIME_KEYS)
        self.assertEqual(runtime['cli_version'], '2.1.99')
        self.assertTrue(runtime['auth']['logged_in'])
        # Every image creation is announced by a dispatch first.
        self.assertEqual(
            [kind for kind, _ in self.order], ['dispatch', 'image', 'dispatch', 'image']
        )
        for hidden in ('native_pid', 'nonce'):
            self.assertNotIn(hidden, runtime)
        with self.assertRaises(OSError):
            await self.preflight()

    async def test_strict_constructor_rejects_pin_environment_channels_and_callback_types(self):
        invalid_fields = [
            {'environment': {'HOME': 'PRIVATE_ENV'}},
            {'source_policy_hash': True},
            {'image_channels': {'adapter_version': self.channels['adapter_version']}},
            {'emit_dispatch': lambda frame: None},
            {'cwd': 'relative'},
        ]
        rejected = (ValueError, TypeError, OSError)
        for override in invalid_fields:
            with self.subTest(fields=list(override)), self.assertRaises(rejected):
                self._construct(pin(), **override)
        boolean_version = dict(pin(), version=True)
        with self.assertRaises(rejected):
            self._construct(boolean_version)

    async def test_constructor_snapshots_private_pin_and_environment(self):
        self.env['HOME'] = r'C:\MUTATED'
        await self.preflight()
        launched_env = Capture.instances[0].kwargs['env']
        self.assertEqual(launched_env['HOME'], EMPTY_DIR)

    async def test_preflight_failure_and_private_callback_errors_are_sanitized(self):
        Capture.outputs = [FakeProcess(b'PRIVATE_BAD_VERSION')]
        with self.assertRaises(OSError) as raised:
            await self.owner.preflight(managed_policy='absent')
        self.assertNotIn('PRIVATE', str(raised.exception))
        self.assertTrue(Capture.instances[0].closed)

    async def test_actual_sdk_builder_stdio_and_stored_global_opener_unchanged(self):
        await self.preflight()
        from claude_agent_sdk._internal.transport import subprocess_cli as sdk

        options = self.options()
        anyio_before = sdk.anyio
        opener_before = sdk.anyio.open_process
        transport = self.owner.transport(
            options, query_policy=self.policy(), on_user_write=ignore_write
        )
        # The caller's options stay untouched; only the transport's copy switches to stdio.
        self.assertIsNone(options.permission_prompt_tool_name)
        self.assertEqual(transport._options.permission_prompt_tool_name, 'stdio')
        await self.connect(transport)
        self.assertIs(sdk.anyio, anyio_before)
        self.assertIs(sdk.anyio.open_process, opener_before)
        self.assertEqual(
            purposes_launched(),
            ['isolated_preflight', 'isolated_preflight', 'sdk_version', 'sdk_query'],
        )
        query_capture = Capture.instances[-1]
        self.assertIs(transport._process, query_capture.process)
        self.assertFalse(query_capture.closed)
        await transport.close()
        self.assertTrue(query_capture.closed)

    async def test_skip_environment_cannot_bypass_sdk_version(self):
        await self.preflight()
        transport = self.transport()
        skipping_env = dict(self.env, CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK='1')
        with patch.dict(os.environ, skipping_env, clear=True), self.assertRaises(OSError):
            await transport.connect()
        self.assertFalse(query_launched())

    async def test_query_environment_drift_declined_before_actual_creation(self):
        await self.preflight()
        transport = self.transport()
        drifted_env = dict(self.env, PRIVATE_AMBIENT='SECRET')
        with patch.dict(os.environ, drifted_env, clear=True):
            with self.assertRaises(OSError) as raised:
                await transport.connect()
        self.assertNotIn('SECRET', str(raised.exception))
        self.assertFalse(query_launched())

    async def test_fresh_single_transport_and_query_policy_required(self):
        # No transport before preflight.
        self.assertRaises(OSError, self.transport)
        await self.preflight()
        resuming = self.options()
        resuming.resume = 'PRIVATE_SESSION'
        with self.assertRaises((OSError, ValueError)):
            self.owner.transport(resuming, query_policy=self.policy(), on_user_write=self.emit)
        only_transport = self.transport()
        # A second transport is refused while the first exists.
        self.assertRaises(OSError, self.transport)
        await only_transport.close()

    async def test_completed_initial_user_write_callback_identity_and_control_exclusion(self):
        calls = []

        async def record(data, **identity):
            calls.append((data, identity))

        transport = await self.connected(record)
        query_process = transport._process
        await transport.write('{"type":"control_request"}\n')
        self.assertEqual(calls, [], 'control frames are not user writes')

        line = user_message_line('PRIVATE_USER')
        await transport.write(line)
        written, identity = calls[0]
        self.assertEqual(written, line)
        self.assertIs(identity['process'], query_process)
        self.assertIs(identity['stdin'], query_process.stdin)
        self.assertEqual(identity['creation']['native_pid'], query_process.pid)
        self.assertEqual(identity['dispatch_nonce'], self.channels['query']._nonce)
        self.assertIn(b'PRIVATE_USER', b''.join(query_process.stdin.sent))
        # Only the first user write is accepted.
        with self.assertRaises(OSError):
            await transport.write(line)

    async def test_failed_and_cancelled_dispatch_never_emits_completed_proof(self):
        calls = []

        async def record(*args, **kwargs):
            calls.append(args)

        transport = await self.connected(record)
        transport._process.stdin.error = OSError('PRIVATE_SEND')
        with self.assertRaises(OSError) as raised:
            await transport.write(USER_LINE)
        self.assertEqual(calls, [])
        self.assertNotIn('PRIVATE', str(raised.exception))
        self.assert_query_closed()

    async def test_user_callback_failure_drains_and_refuses_completion(self):
        async def explode(*args, **kwargs):
            raise ValueError('PRIVATE_USER_CALLBACK')

        transport = await self.connected(explode)
        with self.assertRaises(OSError) as raised:
            await transport.write(USER_LINE)
        self.assertNotIn('PRIVATE', str(raised.exception))
        self.assert_query_closed()

    async def test_user_callback_cancellation_drains_before_caller_returns(self):
        entered = asyncio.Event()

        async def hang(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        transport = await self.connected(hang)
        writer = asyncio.create_task(transport.write(USER_LINE))
        await asyncio.wait_for(entered.wait(), 2)
        writer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await writer
        self.assert_query_closed()

    async def test_cancelled_initial_dispatch_has_no_callback_and_drains(self):
        calls = []
        entered = asyncio.Event()

        async def record(*args, **kwargs):
            calls.append(args)

        transport = await self.connected(record)
        query_process = transport._process
        send_tasks = []

        async def stuck_send(data):
            send_tasks.append(asyncio.current_task())
            entered.set()
            await query_process.closed_signal.wait()
            raise OSError('inert_closed_pipe')

        transport._process.stdin.send = stuck_send
        writer = asyncio.create_task(transport.write(USER_LINE))
        await asyncio.wait_for(entered.wait(), 2)
        writer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await writer
        self.assertEqual(calls, [])
        self.assert_query_closed()
        send_task = send_tasks[0]
        self.assertTrue(send_task.done())
        self.assertFalse(
            send_task.cancelled(), 'cancelling the caller must leave the original send I/O running'
        )

    async def test_sdk_read_consumer_abort_does_not_abort_actual_read_before_drain(self):
        transport = await self.connected()
        query_process = transport._process
        entered = asyncio.Event()
        read_tasks = []

        async def stuck_receive(maximum=65536):
            import anyio

            read_tasks.append(asyncio.current_task())
            entered.set()
            await query_process.closed_signal.wait()
            raise anyio.EndOfStream

        query_process.stdout.receive = stuck_receive
        messages = transport.read_messages()
        consumer = asyncio.create_task(anext(messages))
        await asyncio.wait_for(entered.wait(), 2)
        consumer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await consumer
        self.assertTrue(
            Capture.instances[-1].closed, 'a cancelled reader drains the query before returning'
        )
        await transport.close()
        self.assertTrue(read_tasks[0].done())
        self.assertFalse(
            read_tasks[0].cancelled(),
            'cancelling the SDK consumer must leave the original read I/O running',
        )

    async def test_sdk_stderr_wrapper_abort_preserves_actual_reader_until_close(self):
        await self.preflight()
        query_process = FakeProcess(code=None)
        entered = asyncio.Event()
        read_tasks = []

        async def stuck_receive(maximum=65536):
            import anyio

            read_tasks.append(asyncio.current_task())
            entered.set()
            await query_process.closed_signal.wait()
            raise anyio.EndOfStream

        query_process.stderr.receive = stuck_receive
        Capture.outputs = [FakeProcess(), query_process]
        options = self.options()
        options.stderr = lambda line: None
        transport = self.owner.transport(
            options, query_policy=self.policy(), on_user_write=self.emit
        )
        await self.connect(transport)
        await asyncio.wait_for(entered.wait(), 2)
        await transport.close()
        self.assertTrue(read_tasks[0].done())
        self.assertFalse(read_tasks[0].cancelled())

    async def test_consumed_successful_stream_notes_do_not_accumulate_task_outcomes(self):
        await self.preflight()
        message_total = 40
        lines = []
        for index in range(message_total):
            message = {'type': 'assistant', 'index': index, 'payload': f'{index}' + 'x' * 32768}
            lines.append(json.dumps(message).encode() + b'\n')
        query_process = FakeProcess(code=None)
        query_process.stdout = ScriptedReceiveStream(lines)
        Capture.outputs = [FakeProcess(), query_process]
        transport = self.transport()
        await self.connect(transport)

        received = 0
        async for message in transport.read_messages():
            self.assertEqual(message['index'], received)
            received += 1
        self.assertEqual(received, message_total)

        def holds_plaintext(task):
            if not task.done() or task.cancelled() or task.exception() is not None:
                return False
            return type(task.result()) is dict

        for task_group in (transport._native_io, self.owner._tasks):
            leftovers = [task for task in task_group if holds_plaintext(task)]
            self.assertEqual(
                leftovers, [], 'consumed native plaintext must not linger in finished Task results'
            )
        await transport.close()

    async def test_completed_dispatch_mutating_initial_process_stdin_refuses_callback(self):
        calls = []

        async def record(*args, **kwargs):
            calls.append(kwargs)

        transport = await self.connected(record)
        query_process = transport._process
        first_stdin = query_process.stdin

        async def send_then_swap(data):
            first_stdin.sent.append(data)
            query_process.stdin = RecordingSendStream()

        first_stdin.send = send_then_swap
        with self.assertRaises(OSError):
            await transport.write(USER_LINE)
        self.assertEqual(calls, [])
        self.assert_query_closed()

    async def test_prewrite_process_and_wrapper_replacement_refuses_foreign_dispatch(self):
        await self.preflight()
        from anyio.streams.text import TextSendStream

        calls = []

        async def record(*args, **kwargs):
            calls.append(kwargs)

        transport = self.transport(record)
        await self.connect(transport)
        impostor = FakeProcess(code=None)
        transport._process = impostor
        transport._stdin_stream = TextSendStream(impostor.stdin)
        with self.assertRaises(OSError):
            await transport.write(USER_LINE)
        self.assertEqual(
            impostor.stdin.sent, [], 'the foreign stream is refused before anything is sent'
        )
        self.assertEqual(calls, [])
        self.assert_query_closed()

    async def test_query_policy_cannot_replace_selected_model(self):
        await self.preflight()
        options = self.options()
        policy = self.policy()
        options.model = 'DIFFERENT_MODEL'
        policy['model'] = 'DIFFERENT_MODEL'
        with self.assertRaises((OSError, ValueError)):
            self.owner.transport(options, query_policy=policy, on_user_write=self.emit)

    async def test_dispatch_eof_refuses_allow_and_drains(self):
        async def closed_dispatch(body):
            raise EOFError('PRIVATE_DISPATCH')

        self.owner._emit = closed_dispatch
        with self.assertRaises(OSError) as raised:
            await self.preflight()
        self.assertNotIn('PRIVATE', str(raised.exception))
        self.assertNotIn('image', [kind for kind, _ in self.order])
        self.assertTrue(Capture.instances[0].closed)

    async def test_failed_capture_close_retains_account_owner_then_retry(self):
        await self.connected()
        Capture.fail_close = True
        with self.assertRaises(self.m.NativeSDKCleanupError) as raised:
            await self.owner.aclose()
        # The owner stays open and keeps the capture it could not close ...
        self.assertIs(raised.exception.owner, self.owner)
        self.assertFalse(self.owner.closed)
        self.assertIn(Capture.instances[-1], self.owner.captures)
        # ... so a later close can finish the job.
        Capture.fail_close = False
        await self.owner.aclose()
        self.assertTrue(self.owner.closed)


def paired_image_channels(channel_type, purposes, birth):
    """Connected worker and guardian channel pairs over real local sockets."""
    worker, guardian = {}, {}
    for purpose in purposes:
        worker_end, guardian_end = socket.socketpair()
        identity = {
            'nonce': hashlib.sha256(purpose.encode()).hexdigest(),
            'worker_pid': os.getpid(),
            'worker_birth': birth,
        }
        worker[purpose] = channel_type(worker_end, role='worker', **identity)
        guardian[purpose] = channel_type(guardian_end, role='guardian', **identity)
    return worker, guardian


@unittest.skipUnless(ISOLATED_WINDOWS, 'actual Windows capture requires isolated driver')
class NativeSDKInertWindowsTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_python_version_actual_stored_sdk_opener_and_image_pipe_terminal(self):
        sdk_owner = component(self)
        from improvement_image_channel import ImageMetadataChannel
        from improvement_native_capture_win32 import backend
        from improvement_native_protocol import _ENV_PATHS, _ENV_FIXED
        from claude_agent_sdk._internal.transport import subprocess_cli as sdk

        api = backend()
        birth = api.birth(api.current_process())
        with tempfile.TemporaryDirectory(prefix='native-sdk-inert-') as scratch:
            environment = dict.fromkeys(_ENV_PATHS, scratch)
            environment.update(_ENV_FIXED)
            environment['SYSTEMROOT'] = os.environ.get('SYSTEMROOT', r'C:\Windows')
            environment['WINDIR'] = r'C:\Windows'
            # Use this machine's own Python as a harmless stand-in for the CLI.
            python_path = str(Path(sys._base_executable).resolve())
            runtime_pin = pin()
            runtime_pin.update(
                cli_path=python_path,
                cli_hash=sdk_owner._hash_cli(python_path),
                cli_version='.'.join(str(part) for part in sys.version_info[:3]),
            )
            worker, guardian = paired_image_channels(
                ImageMetadataChannel, ('adapter_version', 'auth_status'), birth
            )
            dispatched = []

            async def emit(body):
                dispatched.append(body)

            invocations = sdk_owner.NativeInvocationSet(
                runtime_pin,
                image_channels=worker,
                emit_dispatch=emit,
                environment=environment,
                cwd=scratch,
                source_policy_hash='4' * 64,
            )
            anyio_before = sdk.anyio
            opener_before = sdk.anyio.open_process

            async def guardian_allows():
                created = await guardian['adapter_version'].receive_create()
                announced = dispatched[0]
                self.assertEqual(announced['native_pid'], created['native_pid'])
                self.assertEqual(announced['native_birth'], created['native_birth'])
                await guardian['adapter_version'].send_ack('allow')

            guardian_task = asyncio.create_task(guardian_allows())
            try:
                version_output = await invocations._fixed('adapter_version')
                self.assertIn(b'Python ', version_output)
                await guardian_task
                first_capture = invocations.captures[0]
                self.assertEqual(first_capture.resume_counts, (1, 0, 1))
                self.assertTrue(first_capture.terminal)
                self.assertEqual(first_capture.owned_handle_count, 0)
            finally:
                await invocations.aclose()
                for channel in guardian.values():
                    await channel.aclose()
                if not guardian_task.done():
                    await asyncio.wait_for(guardian_task, 8)
            self.assertTrue(invocations.closed)
            self.assertIs(sdk.anyio, anyio_before)
            self.assertIs(sdk.anyio.open_process, opener_before)


if __name__ == '__main__':
    unittest.main()
