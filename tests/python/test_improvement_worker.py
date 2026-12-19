"""The isolated trial worker: its start protocol and how its process tree is cleaned up.

No provider or model is ever called; engines and adapters are local stand-ins.
`WorkerProcessTests().payload()` is reused by the runtime qualification test, so it
must keep working on an instance that never ran setUp.

Run with `--crash-parent` the file acts as a helper parent that spawns a sleeping
child, prints its pid and exits at once, leaving the child behind.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

SCRATCH_ROOT = Path(tempfile.mkdtemp(prefix='improvement-worker-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH_ROOT / 'state')
os.environ['BRAINS_DIR'] = str(SCRATCH_ROOT / 'brains')
os.environ['OBSIDIAN_VAULT_PATH'] = str(SCRATCH_ROOT / 'vault')
os.environ['BRAIN_PATH'] = str(SCRATCH_ROOT / 'brain')
os.environ['SOURCES_PATH'] = str(SCRATCH_ROOT / 'sources')

if importlib.util.find_spec('improvement_worker'):
    import improvement_worker as IW
else:
    IW = None

EXACT_RESULT = 'Exact result\r\n'
ACCURACY_RULE = 'Accuracy must be verified against the authorized fixture.'
VERIFIED_CAPABILITY = {'supported': True, 'capability_hash': 'c' * 64}
SYNCHRONIZE = 0x100000


def text_digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def public_contract():
    return {
        'version': 1,
        'objective': 'Report input accurately.',
        'output': {'kind': 'text', 'path': 'result.txt', 'media_type': 'text/plain'},
        'criteria': [
            {
                'id': 'shape',
                'category': 'mandatory',
                'critical': True,
                'description': 'Return the final artifact.',
                'kind': 'file_exists',
                'config': {'path': 'result.txt'},
            },
            {
                'id': 'accuracy',
                'category': 'business',
                'critical': True,
                'description': ACCURACY_RULE,
                'kind': 'independent_check',
            },
        ],
    }


def start_ack(payload, trial_id='trial-a'):
    return {
        'type': 'engine_start_ack',
        'trial_id': trial_id,
        'attempt': 1,
        'input_hash': payload['receipt']['input_hash'],
    }


class CapabilityAdapter:
    """Adapter stand-in that reports a fixed capability hash."""

    capability_hash = 'c' * 64

    def __init__(self, pin):
        pass

    def verify(self):
        return {'supported': True, 'capability_hash': self.capability_hash}


class DriftedCapabilityAdapter(CapabilityAdapter):
    capability_hash = 'd' * 64


def wait_until_gone_on_posix(pid, seconds=5):
    """True once the pid is gone or a zombie; a reparented zombie is already dead."""
    give_up_at = time.monotonic() + seconds
    while time.monotonic() < give_up_at:
        stat_file = Path(f'/proc/{pid}/stat')
        if not stat_file.exists() or stat_file.read_text().split()[2] == 'Z':
            return True
        time.sleep(0.02)
    return False


def trial_request(pin, deadline_at):
    from improvement_store import _hash

    return {
        'version': 1,
        'trial_id': 'trial-a',
        'attempt': 1,
        'deadline_at': deadline_at,
        'engine_config_hash': _hash(pin),
        'capability_hash': 'c' * 64,
    }


def child_streams(child):
    return (child.stdin, child.stdout, child.stderr)


class WorkerProcessTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IW, 'Fresh trial worker and process ownership are missing')

    def payload(self):
        """A prepared workspace receipt plus the engine pin the worker will check."""
        from improvement_sandbox import TrialWorkspace
        from improvement_store import _hash
        import improvement_claude as IC

        workspace = Path(tempfile.mkdtemp(prefix='inputs-', dir=SCRATCH_ROOT))
        engine_pin = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(workspace / 'unused-native'),
            'cli_hash': 'a' * 64,
            'cli_version': '2.1.304',
            'sdk_version': '0.2.116',
            'profile_version': IC.PROFILE_VERSION,
            'profile_hash': 'b' * 64,
        }
        contract = public_contract()
        skill_asset = {
            'id': 'revision-a',
            'path': 'skills/report/SKILL.md',
            'hash': text_digest('Full skill'),
            'content': 'Full skill',
        }
        input_manifest = {
            'version': 1,
            'brain_id': 'brain-a',
            'bundle_hash': text_digest('bundle'),
            'engine_config_hash': _hash(engine_pin),
            'contract_hash': text_digest('contract'),
            'grant_hash': text_digest('grant'),
            'baseline_context': {
                'content': 'Full owner rules',
                'hash': text_digest('Full owner rules'),
                'coverage': 'complete',
            },
            'public_contract': {'content': contract, 'hash': _hash(contract)},
            'assets': [skill_asset],
            'case': {'id': 'case-a', 'task': 'Return final text', 'fixtures': []},
            'learning_origin': 'trial',
        }
        receipt = TrialWorkspace(workspace).prepare('trial-a', 1, input_manifest)
        return {
            'version': 1,
            'config_pin': engine_pin,
            'workspace_root': str(workspace),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }

    def test_orphaned_grandchild_dies_when_the_worker_group_closes(self):
        helper_parent = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--crash-parent'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != 'nt',
            creationflags=IW.process_flags(),
        )
        group = IW.WorkerGroup(helper_parent.pid)
        try:
            printed, errors = helper_parent.communicate('spawn\n', timeout=10)
            self.assertEqual(helper_parent.returncode, 0, errors)
            orphan_pid = int(printed.strip())
            if os.name == 'nt':
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
                kernel32.OpenProcess.restype = wintypes.HANDLE
                handle = kernel32.OpenProcess(SYNCHRONIZE, False, orphan_pid)
                self.assertTrue(handle)
                try:
                    group.close()
                    wait_result = kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 5000)
                    self.assertEqual(wait_result, 0)
                finally:
                    kernel32.CloseHandle(wintypes.HANDLE(handle))
            else:
                group.close()
                if not wait_until_gone_on_posix(orphan_pid):
                    self.fail('Trial descendant survived group cleanup')
        finally:
            group.close()
            if helper_parent.poll() is None:
                helper_parent.kill()
            helper_parent.wait(timeout=5)

    def test_engine_query_waits_for_the_matching_host_acknowledgement(self):
        self.assertTrue(hasattr(IW, 'run_request'), 'Worker execution protocol is missing')
        payload = self.payload()
        emitted = []
        steps = []
        test = self

        class RecordingEngine:
            def __init__(self, **kwargs):
                prompt = kwargs['system_prompt']
                test.assertIn('Full owner rules', prompt)
                test.assertIn('Full skill', prompt)
                test.assertIn(ACCURACY_RULE, prompt)
                test.assertIn('"path":"result.txt"', prompt)
                steps.append('engine_created')

            async def query(self, prompt):
                await self.trial_profile.before_query()
                steps.append('model_query')
                yield {'type': 'artifact', 'content': EXACT_RESULT}

        async def emit(event):
            emitted.append(event)

        async def matching_ack():
            steps.append('host_ack')
            return start_ack(payload)

        async def foreign_ack():
            return start_ack(payload, trial_id='another-trial')

        def run_with(acknowledge):
            return asyncio.run(
                IW.run_request(
                    payload,
                    acknowledge,
                    emit,
                    adapter_factory=CapabilityAdapter,
                    engine_factory=RecordingEngine,
                )
            )

        run_with(matching_ack)
        self.assertEqual(steps, ['engine_created', 'host_ack', 'model_query'])
        self.assertEqual(
            [event['type'] for event in emitted],
            ['worker_ready', 'engine_start_requested', 'engine_event', 'worker_complete'],
        )
        self.assertEqual(emitted[2]['event']['content'], EXACT_RESULT)

        steps.clear()
        with self.assertRaisesRegex(ValueError, 'trial_engine_start_not_acknowledged'):
            run_with(foreign_ack)
        self.assertEqual(steps, ['engine_created'])

    def test_bad_capability_or_tampered_input_stops_before_any_engine(self):
        self.assertTrue(hasattr(IW, 'run_request'), 'Worker execution protocol is missing')
        payload = self.payload()

        def engine_must_not_exist(**kwargs):
            self.fail('Engine constructed with unverified input')

        async def ignore(*args):
            return None

        def run_with(adapter_class):
            return asyncio.run(
                IW.run_request(
                    payload,
                    ignore,
                    ignore,
                    adapter_factory=adapter_class,
                    engine_factory=engine_must_not_exist,
                )
            )

        with self.assertRaisesRegex(ValueError, 'trial_capability_drift'):
            run_with(DriftedCapabilityAdapter)
        input_file = Path(payload['receipt']['input_path'])
        input_file.chmod(0o600)
        input_file.write_text('{}')
        with self.assertRaises(ValueError):
            run_with(DriftedCapabilityAdapter)

    def test_parent_saves_the_start_before_acking_and_launches_a_clean_child(self):
        import improvement_claude as IC

        self.assertTrue(
            hasattr(IC.ClaudeTrialAdapter, 'execute'), 'Parent trial executor is missing'
        )
        payload = self.payload()
        identity = {key: payload['receipt'][key] for key in ('trial_id', 'attempt', 'input_hash')}
        worker_packets = [
            {'type': 'worker_ready', **identity, 'capability_hash': 'c' * 64},
            {'type': 'engine_start_requested', **identity},
            {
                'type': 'engine_event',
                **identity,
                'event': {'type': 'artifact', 'content': EXACT_RESULT},
            },
            {'type': 'worker_complete', **identity, 'fixture_events': [], 'tool_denials': []},
        ]
        stdout_lines = [
            json.dumps({'version': 1, 'sequence': number, **packet}).encode() + b'\n'
            for number, packet in enumerate(worker_packets, 1)
        ]

        class ScriptedWorker:
            pid = 987654321
            returncode = None

            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b''.join(stdout_lines))
                self.stderr = io.BytesIO()

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        worker = ScriptedWorker()
        saved_starts = []
        child_environment = {}
        real_popen = IC.subprocess.Popen

        def popen_worker(*args, **kwargs):
            command = args[0]
            if not str(command[-1]).endswith('improvement_worker.py'):
                return real_popen(*args, **kwargs)
            self.assertIn(
                '-I', command, 'Worker must ignore ambient Python paths and user startup modules'
            )
            child_environment.update(kwargs['env'])
            return worker

        async def save_start():
            self.assertNotIn(b'engine_start_ack', worker.stdin.getvalue())
            saved_starts.append('persisted')

        async def collect_events():
            adapter = IC.ClaudeTrialAdapter(
                payload['config_pin'],
                workspace_root=Path(payload['workspace_root']),
                before_engine_start=save_start,
            )
            request = trial_request(payload['config_pin'], time.time() + 20)
            with (
                patch.object(adapter, 'verify', return_value=VERIFIED_CAPABILITY),
                patch.object(IC.subprocess, 'Popen', side_effect=popen_worker),
                patch.object(IW, 'WorkerGroup') as group_class,
            ):
                events = [event async for event in adapter.execute(request, payload['receipt'])]
                group_class.return_value.close.assert_called_once()
            return events

        host_secrets = {
            'ANTHROPIC_API_KEY': 'do-not-pass-host-secret',
            'X_NAOTA_TURN': 'owner-turn',
        }
        with patch.dict(os.environ, host_secrets):
            events = asyncio.run(collect_events())
        self.assertEqual(saved_starts, ['persisted'])
        self.assertNotIn('ANTHROPIC_API_KEY', child_environment)
        self.assertNotIn('X_NAOTA_TURN', child_environment)
        engine_event = next(event for event in events if event['type'] == 'engine_event')
        self.assertEqual(engine_event['event']['content'], EXACT_RESULT)

    def test_adapter_without_a_start_hook_refuses_to_launch(self):
        import improvement_claude as IC

        self.assertTrue(
            hasattr(IC.ClaudeTrialAdapter, 'execute'), 'Parent trial executor is missing'
        )
        payload = self.payload()

        async def try_execute():
            adapter = IC.ClaudeTrialAdapter(payload['config_pin'])
            with patch.object(
                IC.subprocess, 'Popen', side_effect=AssertionError('Unbound worker launch')
            ):
                return [event async for event in adapter.execute({}, payload['receipt'])]

        with self.assertRaisesRegex(ValueError, 'trial_start_boundary_unbound'):
            asyncio.run(try_execute())

    def test_worker_entrypoint_does_not_load_python_files_from_the_workspace(self):
        from improvement_sandbox import worker_environment

        workspace = Path(tempfile.mkdtemp(prefix='python-isolation-', dir=SCRATCH_ROOT))
        (workspace / 'tmp').mkdir()
        canary = workspace / 'ambient-startup-ran'
        (workspace / 'sitecustomize.py').write_text(
            'from pathlib import Path\nPath(' + repr(str(canary)) + ").write_text('ambient')\n"
        )
        (workspace / 'winproc.py').write_text(
            "raise RuntimeError('Loaded a workspace module instead of the host module')\n"
        )
        environment = worker_environment(workspace, auth_home=workspace / 'empty-auth')
        # Point PYTHONPATH at the workspace on purpose, in case env filtering ever regresses.
        environment['PYTHONPATH'] = str(workspace)
        completed = subprocess.run(
            [sys.executable, '-I', '-X', 'utf8', str(SERVER / 'improvement_worker.py')],
            input=b'{"version":1}\n',
            cwd=workspace,
            env=environment,
            capture_output=True,
            timeout=15,
            creationflags=IW.process_flags(),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertTrue(completed.stdout, completed.stderr.decode(errors='replace'))
        self.assertEqual(json.loads(completed.stdout)['type'], 'worker_error')
        self.assertFalse(canary.exists())


class WorkerSpawnOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def cancel_twice(self, task):
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0.05)

    async def interrupt_spawn(self, *, timeout, interrupt_cleanup=False):
        """Interrupt a trial while its worker is mid-spawn and check the child is still reaped.

        `timeout` lets the deadline expire instead of cancelling; `interrupt_cleanup`
        also cancels again while the worker group is closing.
        """
        import improvement_claude as IC

        payload = WorkerProcessTests().payload()
        spawn_started = threading.Event()
        let_spawn_finish = threading.Event()
        close_started = threading.Event()
        let_close_finish = threading.Event()
        spawned_workers = []
        real_popen = subprocess.Popen
        real_group = IW.WorkerGroup

        class SlowClosingGroup:
            def __init__(self, pid, **kwargs):
                self.inner = real_group(pid, **kwargs)

            def close(self):
                close_started.set()
                if interrupt_cleanup and not let_close_finish.wait(10):
                    raise RuntimeError('test_close_barrier_expired')
                self.inner.close()

        def popen_and_pause(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            if str(args[0][-1]).endswith('improvement_worker.py'):
                spawned_workers.append(child)
                spawn_started.set()
                if not let_spawn_finish.wait(10):
                    raise RuntimeError('test_spawn_barrier_expired')
            return child

        async def start_must_not_happen():
            self.fail('An interrupted spawn must not release a query')

        adapter = IC.ClaudeTrialAdapter(
            payload['config_pin'],
            workspace_root=payload['workspace_root'],
            before_engine_start=start_must_not_happen,
        )
        request = trial_request(payload['config_pin'], time.time() + (0.6 if timeout else 20))

        async def drain():
            return [event async for event in adapter.execute(request, payload['receipt'])]

        task = None
        try:
            with (
                patch.object(adapter, 'verify', return_value=VERIFIED_CAPABILITY),
                patch.object(subprocess, 'Popen', side_effect=popen_and_pause),
                patch.object(IW, 'WorkerGroup', side_effect=SlowClosingGroup) as group_class,
            ):
                task = asyncio.create_task(drain())
                self.assertTrue(await asyncio.to_thread(spawn_started.wait, 5))
                if timeout:
                    await asyncio.sleep(max(0, request['deadline_at'] - time.time()) + 0.1)
                else:
                    await self.cancel_twice(task)
                self.assertFalse(
                    task.done(), 'Cancellation returned before the spawned child was owned'
                )
                let_spawn_finish.set()
                if interrupt_cleanup:
                    self.assertTrue(await asyncio.to_thread(close_started.wait, 5))
                    await self.cancel_twice(task)
                    self.assertFalse(
                        task.done(), 'Repeated cancellation interrupted owned worker cleanup'
                    )
                    let_close_finish.set()
                expected_error = TimeoutError if timeout else asyncio.CancelledError
                with self.assertRaises(expected_error):
                    await asyncio.wait_for(task, 5)
                worker = spawned_workers[0]
                group_class.assert_called_once()
                self.assertEqual(group_class.call_args.args, (worker.pid,))
                self.assertEqual(len(group_class.call_args.kwargs['recovery_fences']), 2)
                self.assertEqual(group_class.call_args.kwargs['suspended'], sys.platform == 'win32')
                self.assertIsNotNone(worker.poll(), 'Interrupted worker survived cleanup')
                self.assertTrue(all(stream.closed for stream in child_streams(worker)))
        finally:
            let_spawn_finish.set()
            let_close_finish.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            for child in spawned_workers:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                for stream in child_streams(child):
                    stream.close()

    async def test_double_cancel_keeps_the_spawn_until_the_child_is_owned_and_closed(self):
        await self.interrupt_spawn(timeout=False)

    async def test_deadline_keeps_the_spawn_until_the_child_is_owned_and_closed(self):
        await self.interrupt_spawn(timeout=True)

    async def test_double_cancel_during_cleanup_still_lets_cleanup_finish(self):
        await self.interrupt_spawn(timeout=False, interrupt_cleanup=True)


def spawn_orphan_and_exit():
    """Helper parent mode: start a long sleeper, print its pid, then die abruptly."""
    if sys.stdin.readline().strip() != 'spawn':
        return
    sleeper = subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(120)'],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    print(sleeper.pid, flush=True)
    os._exit(0)


if __name__ == '__main__':
    if sys.argv[1:] == ['--crash-parent']:
        spawn_orphan_and_exit()
    else:
        unittest.main()
