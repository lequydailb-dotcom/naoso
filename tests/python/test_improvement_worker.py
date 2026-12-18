"""Fresh worker protocol and cleanup of descendants, with no provider or model call."""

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

TEST_ROOT = Path(tempfile.mkdtemp(prefix='improvement-worker-'))
for key, name in {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}.items():
    os.environ[key] = str(TEST_ROOT / name)

if importlib.util.find_spec('improvement_worker'):
    import improvement_worker as IW
else:
    IW = None


class WorkerProcessTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IW, 'Fresh trial worker and process ownership are missing')

    def test_descendant_is_removed_after_worker_crashes(self):
        enclosing = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--crash-parent'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != 'nt',
            creationflags=IW.process_flags(),
        )
        sentinel = IW.WorkerGroup(enclosing.pid)
        try:
            stdout, stderr = enclosing.communicate('spawn\n', timeout=10)
            self.assertEqual(enclosing.returncode, 0, stderr)
            offspring = int(stdout.strip())
            if os.name == 'nt':
                import ctypes
                from ctypes import wintypes

                kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                kernel.OpenProcess.restype = wintypes.HANDLE
                handle = kernel.OpenProcess(0x100000, False, offspring)  # SYNCHRONIZE
                self.assertTrue(handle)
                try:
                    sentinel.close()
                    self.assertEqual(kernel.WaitForSingleObject(wintypes.HANDLE(handle), 5000), 0)
                finally:
                    kernel.CloseHandle(wintypes.HANDLE(handle))
            else:
                sentinel.close()
                # A reparented zombie is already dead; tell it apart from a survivor that still runs.
                cutoff = time.monotonic() + 5
                while time.monotonic() < cutoff:
                    location = Path(f'/proc/{offspring}/stat')
                    if not location.exists() or location.read_text().split()[2] == 'Z':
                        break
                    time.sleep(0.02)
                else:
                    self.fail('Trial descendant survived group cleanup')
        finally:
            sentinel.close()
            if enclosing.poll() is None:
                enclosing.kill()
            enclosing.wait(timeout=5)

    def payload(self):
        from improvement_sandbox import TrialWorkspace
        from improvement_store import _hash
        import improvement_claude as IC

        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
        base = Path(tempfile.mkdtemp(prefix='inputs-', dir=TEST_ROOT))
        pin = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(base / 'unused-native'),
            'cli_hash': 'a' * 64,
            'cli_version': '2.1.304',
            'sdk_version': '0.2.116',
            'profile_version': IC.PROFILE_VERSION,
            'profile_hash': 'b' * 64,
        }
        public = {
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
                    'description': 'Accuracy must be verified against the authorized fixture.',
                    'kind': 'independent_check',
                },
            ],
        }
        listing = {
            'version': 1,
            'brain_id': 'brain-a',
            'bundle_hash': sha('bundle'),
            'engine_config_hash': _hash(pin),
            'contract_hash': sha('contract'),
            'grant_hash': sha('grant'),
            'baseline_context': {
                'content': 'Full owner rules',
                'hash': sha('Full owner rules'),
                'coverage': 'complete',
            },
            'public_contract': {'content': public, 'hash': _hash(public)},
            'assets': [
                {
                    'id': 'revision-a',
                    'path': 'skills/report/SKILL.md',
                    'hash': sha('Full skill'),
                    'content': 'Full skill',
                }
            ],
            'case': {'id': 'case-a', 'task': 'Return final text', 'fixtures': []},
            'learning_origin': 'trial',
        }
        voucher = TrialWorkspace(base).prepare('trial-a', 1, listing)
        return {
            'version': 1,
            'config_pin': pin,
            'workspace_root': str(base),
            'receipt': voucher,
            'capability_hash': 'c' * 64,
        }

    def test_worker_verifies_workspace_and_requires_exact_host_ack_before_query(self):
        self.assertTrue(hasattr(IW, 'run_request'), 'Worker execution protocol is missing')
        payload, occurrences, ranking = self.payload(), [], []
        testcase = self

        class Bridge:
            def __init__(self, pin):
                pass

            def verify(self):
                return {'supported': True, 'capability_hash': 'c' * 64}

        class Engine:
            def __init__(self, **kwargs):
                testcase.assertIn('Full owner rules', kwargs['system_prompt'])
                testcase.assertIn('Full skill', kwargs['system_prompt'])
                testcase.assertIn(
                    'Accuracy must be verified against the authorized fixture.',
                    kwargs['system_prompt'],
                )
                testcase.assertIn('"path":"result.txt"', kwargs['system_prompt'])
                ranking.append('engine_created')

            async def query(self, prompt):
                await self.trial_profile.before_query()
                ranking.append('model_query')
                yield {'type': 'artifact', 'content': 'Exact result\r\n'}

        async def send(event):
            occurrences.append(event)

        async def ack():
            ranking.append('host_ack')
            return {
                'type': 'engine_start_ack',
                'trial_id': 'trial-a',
                'attempt': 1,
                'input_hash': payload['receipt']['input_hash'],
            }

        asyncio.run(
            IW.run_request(payload, ack, send, adapter_factory=Bridge, engine_factory=Engine)
        )
        self.assertEqual(ranking, ['engine_created', 'host_ack', 'model_query'])
        self.assertEqual(
            [e['type'] for e in occurrences],
            ['worker_ready', 'engine_start_requested', 'engine_event', 'worker_complete'],
        )
        self.assertEqual(occurrences[2]['event']['content'], 'Exact result\r\n')

        async def incorrect_ack():
            return {
                'type': 'engine_start_ack',
                'trial_id': 'another-trial',
                'attempt': 1,
                'input_hash': payload['receipt']['input_hash'],
            }

        ranking.clear()
        with self.assertRaisesRegex(ValueError, 'trial_engine_start_not_acknowledged'):
            asyncio.run(
                IW.run_request(
                    payload, incorrect_ack, send, adapter_factory=Bridge, engine_factory=Engine
                )
            )
        self.assertEqual(ranking, ['engine_created'])

    def test_invalid_workspace_or_capability_never_constructs_an_engine(self):
        self.assertTrue(hasattr(IW, 'run_request'), 'Worker execution protocol is missing')
        payload = self.payload()

        class Bridge:
            def __init__(self, pin):
                pass

            def verify(self):
                return {'supported': True, 'capability_hash': 'd' * 64}

        def barred_engine(**kw_args):
            self.fail('Engine constructed with unverified input')

        async def noop(*args):
            return None

        with self.assertRaisesRegex(ValueError, 'trial_capability_drift'):
            asyncio.run(
                IW.run_request(
                    payload, noop, noop, adapter_factory=Bridge, engine_factory=barred_engine
                )
            )
        location = Path(payload['receipt']['input_path'])
        location.chmod(0o600)
        location.write_text('{}')
        with self.assertRaises(ValueError):
            asyncio.run(
                IW.run_request(
                    payload, noop, noop, adapter_factory=Bridge, engine_factory=barred_engine
                )
            )

    def test_parent_executor_persists_start_before_ack_and_uses_a_clean_child(self):
        import improvement_claude as IC

        self.assertTrue(
            hasattr(IC.ClaudeTrialAdapter, 'execute'), 'Parent trial executor is missing'
        )
        payload = self.payload()
        identity = {key: payload['receipt'][key] for key in ('trial_id', 'attempt', 'input_hash')}
        packets = [
            {'type': 'worker_ready', **identity, 'capability_hash': 'c' * 64},
            {'type': 'engine_start_requested', **identity},
            {
                'type': 'engine_event',
                **identity,
                'event': {'type': 'artifact', 'content': 'Exact result\r\n'},
            },
            {'type': 'worker_complete', **identity, 'fixture_events': [], 'tool_denials': []},
        ]

        class Process:
            pid = 987654321
            returncode = None

            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(
                    b''.join(
                        json.dumps({'version': 1, 'sequence': n, **packet}).encode() + b'\n'
                        for n, packet in enumerate(packets, 1)
                    )
                )
                self.stderr = io.BytesIO()

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        process, acknowledgements, surroundings = Process(), [], {}
        initial_launch = IC.subprocess.Popen

        def spawn(*args, **kwargs):
            if not str(args[0][-1]).endswith('improvement_worker.py'):
                return initial_launch(*args, **kwargs)
            self.assertIn(
                '-I', args[0], 'Worker must ignore ambient Python paths and user startup modules'
            )
            surroundings.update(kwargs['env'])
            return process

        async def persist_begin():
            self.assertNotIn(b'engine_start_ack', process.stdin.getvalue())
            acknowledgements.append('persisted')

        async def run():
            bridge = IC.ClaudeTrialAdapter(
                payload['config_pin'],
                workspace_root=Path(payload['workspace_root']),
                before_engine_start=persist_begin,
            )
            req = {
                'version': 1,
                'trial_id': 'trial-a',
                'attempt': 1,
                'deadline_at': time.time() + 20,
                'engine_config_hash': hashlib.sha256(b'unused').hexdigest(),
                'capability_hash': 'c' * 64,
            }
            from improvement_store import _hash

            req['engine_config_hash'] = _hash(payload['config_pin'])
            with (
                patch.object(
                    bridge, 'verify', return_value={'supported': True, 'capability_hash': 'c' * 64}
                ),
                patch.object(IC.subprocess, 'Popen', side_effect=spawn),
                patch.object(IW, 'WorkerGroup') as sentinel,
            ):
                occurrences = [event async for event in bridge.execute(req, payload['receipt'])]
                sentinel.return_value.close.assert_called_once()
            return occurrences

        with patch.dict(
            os.environ,
            {'ANTHROPIC_API_KEY': 'do-not-pass-host-secret', 'X_NAOTA_TURN': 'owner-turn'},
        ):
            occurrences = asyncio.run(run())
        self.assertEqual(acknowledgements, ['persisted'])
        self.assertNotIn('ANTHROPIC_API_KEY', surroundings)
        self.assertNotIn('X_NAOTA_TURN', surroundings)
        self.assertEqual(
            next(e for e in occurrences if e['type'] == 'engine_event')['event']['content'],
            'Exact result\r\n',
        )

    def test_unbound_start_boundary_cannot_launch_a_worker(self):
        import improvement_claude as IC

        self.assertTrue(
            hasattr(IC.ClaudeTrialAdapter, 'execute'), 'Parent trial executor is missing'
        )
        payload = self.payload()

        async def run():
            bridge = IC.ClaudeTrialAdapter(payload['config_pin'])
            with patch.object(
                IC.subprocess, 'Popen', side_effect=AssertionError('Unbound worker launch')
            ):
                return [event async for event in bridge.execute({}, payload['receipt'])]

        with self.assertRaisesRegex(ValueError, 'trial_start_boundary_unbound'):
            asyncio.run(run())

    def test_isolated_worker_entrypoint_ignores_workspace_python_startup_modules(self):
        from improvement_sandbox import worker_environment

        base = Path(tempfile.mkdtemp(prefix='python-isolation-', dir=TEST_ROOT))
        (base / 'tmp').mkdir()
        canary = base / 'ambient-startup-ran'
        (base / 'sitecustomize.py').write_text(
            'from pathlib import Path\nPath(' + repr(str(canary)) + ").write_text('ambient')\n"
        )
        (base / 'winproc.py').write_text(
            "raise RuntimeError('Loaded a workspace module instead of the host module')\n"
        )
        surroundings = worker_environment(base, auth_home=base / 'empty-auth')
        surroundings['PYTHONPATH'] = str(
            base
        )  # Hostile on purpose, even if environment filtering regresses.
        outcome = subprocess.run(
            [sys.executable, '-I', '-X', 'utf8', str(SERVER / 'improvement_worker.py')],
            input=b'{"version":1}\n',
            cwd=base,
            env=surroundings,
            capture_output=True,
            timeout=15,
            creationflags=IW.process_flags(),
        )
        self.assertEqual(outcome.returncode, 1)
        self.assertTrue(outcome.stdout, outcome.stderr.decode(errors='replace'))
        self.assertEqual(json.loads(outcome.stdout)['type'], 'worker_error')
        self.assertFalse(canary.exists())


class WorkerLaunchPossessionTests(unittest.IsolatedAsyncioTestCase):
    async def check_interrupted_launch(self, *, timeout, interrupt_cleanup=False):
        import improvement_claude as IC
        from improvement_store import _hash

        payload = WorkerProcessTests().payload()
        joined, release = threading.Event(), threading.Event()
        closing, release_close = threading.Event(), threading.Event()
        descendants = []
        initial_launch = subprocess.Popen
        initial_cluster = IW.WorkerGroup

        class Cluster:
            def __init__(self, pid, **kwargs):
                self.guard = initial_cluster(pid, **kwargs)

            def close(self):
                closing.set()
                if interrupt_cleanup and not release_close.wait(10):
                    raise RuntimeError('test_close_barrier_expired')
                self.guard.close()

        def spawn(*args, **kwargs):
            nested = initial_launch(*args, **kwargs)
            if str(args[0][-1]).endswith('improvement_worker.py'):
                descendants.append(nested)
                joined.set()
                if not release.wait(10):
                    raise RuntimeError('test_spawn_barrier_expired')
            return nested

        async def barred_begin():
            self.fail('An interrupted spawn must not release a query')

        bridge = IC.ClaudeTrialAdapter(
            payload['config_pin'],
            workspace_root=payload['workspace_root'],
            before_engine_start=barred_begin,
        )
        req = {
            'version': 1,
            'trial_id': 'trial-a',
            'attempt': 1,
            'deadline_at': time.time() + (0.6 if timeout else 20),
            'engine_config_hash': _hash(payload['config_pin']),
            'capability_hash': 'c' * 64,
        }

        async def consume():
            return [event async for event in bridge.execute(req, payload['receipt'])]

        job = None
        try:
            with (
                patch.object(
                    bridge, 'verify', return_value={'supported': True, 'capability_hash': 'c' * 64}
                ),
                patch.object(subprocess, 'Popen', side_effect=spawn),
                patch.object(IW, 'WorkerGroup', side_effect=Cluster) as cluster,
            ):
                job = asyncio.create_task(consume())
                self.assertTrue(await asyncio.to_thread(joined.wait, 5))
                if timeout:
                    await asyncio.sleep(max(0, req['deadline_at'] - time.time()) + 0.1)
                else:
                    job.cancel()
                    await asyncio.sleep(0.05)
                    job.cancel()
                    await asyncio.sleep(0.05)
                self.assertFalse(
                    job.done(), 'Cancellation returned before the spawned child was owned'
                )
                release.set()
                if interrupt_cleanup:
                    self.assertTrue(await asyncio.to_thread(closing.wait, 5))
                    job.cancel()
                    await asyncio.sleep(0.05)
                    job.cancel()
                    await asyncio.sleep(0.05)
                    self.assertFalse(
                        job.done(), 'Repeated cancellation interrupted owned worker cleanup'
                    )
                    release_close.set()
                with self.assertRaises(TimeoutError if timeout else asyncio.CancelledError):
                    await asyncio.wait_for(job, 5)
                cluster.assert_called_once()
                self.assertEqual(cluster.call_args.args, (descendants[0].pid,))
                self.assertEqual(len(cluster.call_args.kwargs['recovery_fences']), 2)
                self.assertEqual(cluster.call_args.kwargs['suspended'], sys.platform == 'win32')
                self.assertIsNotNone(descendants[0].poll(), 'Interrupted worker survived cleanup')
                self.assertTrue(
                    all(
                        stream.closed
                        for stream in (
                            descendants[0].stdin,
                            descendants[0].stdout,
                            descendants[0].stderr,
                        )
                    )
                )
        finally:
            release.set()
            release_close.set()
            if job is not None:
                await asyncio.gather(job, return_exceptions=True)
            for nested in descendants:
                if nested.poll() is None:
                    nested.kill()
                nested.wait(timeout=5)
                for stream in (nested.stdin, nested.stdout, nested.stderr):
                    stream.close()

    async def test_repeated_cancellation_retains_spawn_until_child_is_owned_and_closed(self):
        await self.check_interrupted_launch(timeout=False)

    async def test_deadline_retains_spawn_until_child_is_owned_and_closed(self):
        await self.check_interrupted_launch(timeout=True)

    async def test_repeated_cancellation_also_retains_worker_cleanup(self):
        await self.check_interrupted_launch(timeout=False, interrupt_cleanup=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--crash-parent']:
        if sys.stdin.readline().strip() == 'spawn':
            descendant = subprocess.Popen(
                [sys.executable, '-c', 'import time; time.sleep(120)'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            print(descendant.pid, flush=True)
            os._exit(0)
    else:
        unittest.main()
