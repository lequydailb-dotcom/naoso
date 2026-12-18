"""A worker's Windows job object stays owned until termination is proven complete.

TerminateJobObject only starts the kill; processes leave the job later. Releasing the job handle
before the job is observed empty would let a native process outlive its owner, so every path
that cannot prove an empty job must keep the handle for another attempt.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ctypes
import asyncio
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path

import improvement_worker as worker

_REAL_POPEN = subprocess.Popen

JOB_HANDLE = 123
WORKER_PID = 999
PROCESS_HANDLE = 456
# QueryInformationJobObject info classes used by the worker.
BASIC_ACCOUNTING = 1
PROCESS_ID_LIST = 3
WAIT_TIMEOUT = 0x102
SYNCHRONIZE = 0x100000


class Accounting(ctypes.Structure):
    _fields_ = [
        ('user', ctypes.c_int64),
        ('kernel', ctypes.c_int64),
        ('period_user', ctypes.c_int64),
        ('period_kernel', ctypes.c_int64),
        ('faults', ctypes.c_uint32),
        ('total', ctypes.c_uint32),
        ('active', ctypes.c_uint32),
        ('terminated', ctypes.c_uint32),
    ]


def accounting_in(buffer):
    return ctypes.cast(buffer, ctypes.POINTER(Accounting)).contents


def on_windows():
    return patch.object(worker.os, 'name', 'nt')


def deadline_passes():
    """The first clock read starts the wait, the second is already past the deadline."""
    return patch.object(worker.time, 'monotonic', side_effect=[0, 6])


class WorkerQuiescenceTests(unittest.TestCase):
    def make_group(self, active_counts):
        """A WorkerGroup over a fake kernel32 whose accounting reports `active_counts` in turn.

        Returns (group, kernel, list of active counts the group actually read).
        """
        observed = []

        def query(handle, info_class, buffer, size, returned):
            self.assertEqual(handle, JOB_HANDLE)
            if info_class == PROCESS_ID_LIST:
                return True
            self.assertEqual(info_class, BASIC_ACCOUNTING)
            self.assertEqual(size, ctypes.sizeof(Accounting))
            active = active_counts.pop(0)
            accounting_in(buffer).active = active
            observed.append(active)
            return True

        kernel = SimpleNamespace(
            TerminateJobObject=Mock(return_value=True),
            QueryInformationJobObject=Mock(side_effect=query),
            CloseHandle=Mock(return_value=True),
            OpenProcess=Mock(return_value=PROCESS_HANDLE),
            WaitForSingleObject=Mock(return_value=0),
        )
        group = object.__new__(worker.WorkerGroup)
        group.pid, group.handle, group._kernel = WORKER_PID, JOB_HANDLE, kernel
        group._close_lock = threading.Lock()
        group._process_handles = {}
        return group, kernel, observed

    def assert_still_owned(self, group, kernel):
        kernel.CloseHandle.assert_not_called()
        self.assertEqual(group.handle, JOB_HANDLE)

    def test_close_waits_for_the_job_to_be_empty_before_releasing_its_handle(self):
        group, kernel, observed = self.make_group([2, 1, 0])
        with on_windows():
            group.close()
        self.assertEqual(observed, [2, 1, 0])
        kernel.TerminateJobObject.assert_called_once_with(JOB_HANDLE, 1)
        kernel.CloseHandle.assert_called_once_with(JOB_HANDLE)
        self.assertIsNone(group.handle)
        self.assertIsNone(group.pid)

    def test_failed_quiescence_observation_retains_ownership_for_a_retry(self):
        group, kernel, _ = self.make_group([])
        kernel.QueryInformationJobObject.side_effect = None
        kernel.QueryInformationJobObject.return_value = False
        with on_windows(), self.assertRaises(OSError):
            group.close()
        self.assert_still_owned(group, kernel)
        self.assertEqual(group.pid, WORKER_PID)

    def test_failed_termination_does_not_claim_the_job_closed(self):
        group, kernel, _ = self.make_group([])
        kernel.TerminateJobObject.return_value = False
        with on_windows(), self.assertRaises(OSError):
            group.close()
        queried_classes = [call.args[1] for call in kernel.QueryInformationJobObject.call_args_list]
        self.assertEqual(queried_classes, [PROCESS_ID_LIST])
        self.assert_still_owned(group, kernel)

    def test_a_still_active_job_retains_its_handle_after_the_observation_deadline(self):
        group, kernel, observed = self.make_group([1])
        with on_windows(), deadline_passes(), self.assertRaises(OSError):
            group.close()
        self.assertEqual(observed, [1])
        self.assert_still_owned(group, kernel)

    def test_pid_list_and_accounting_removal_do_not_replace_process_handle_waits(self):
        group, kernel, _ = self.make_group([])

        class Members(ctypes.Structure):
            _fields_ = [
                ('assigned', ctypes.c_uint32),
                ('count', ctypes.c_uint32),
                ('pids', ctypes.c_size_t * 4096),
            ]

        listings = []

        def query(handle, info_class, buffer, size, returned):
            if info_class == PROCESS_ID_LIST:
                members = ctypes.cast(buffer, ctypes.POINTER(Members)).contents
                if not listings:
                    members.assigned = members.count = 1
                    members.pids[0] = 987
                listings.append(True)
            # Accounting already reads zero after the process left the job, yet the process
            # object captured earlier has not signalled its exit.
            return True

        kernel.QueryInformationJobObject.side_effect = query
        kernel.WaitForSingleObject.side_effect = [WAIT_TIMEOUT, 0]
        with on_windows():
            group.close()
        kernel.OpenProcess.assert_called_once_with(SYNCHRONIZE, False, 987)
        self.assertGreaterEqual(kernel.WaitForSingleObject.call_count, 2)
        closed_handles = [call.args[0] for call in kernel.CloseHandle.call_args_list]
        self.assertEqual(closed_handles, [PROCESS_HANDLE, JOB_HANDLE])

    def test_a_dropped_birth_notification_cannot_become_a_cleanup_proof(self):
        group, kernel, _ = self.make_group([])
        group._inventory_port = 999
        group._births, group._inventory_error = 1, False

        def query(handle, info_class, buffer, size, returned):
            # Two processes were born but only one birth was heard about.
            if info_class == BASIC_ACCOUNTING:
                accounting = accounting_in(buffer)
                accounting.total, accounting.active = 2, 0
            return True

        kernel.QueryInformationJobObject.side_effect = query
        with (
            on_windows(),
            deadline_passes(),
            self.assertRaises(worker.WorkerGroupCleanupError),
        ):
            group.close()
        self.assert_still_owned(group, kernel)

    def test_durable_native_fences_block_both_brain_and_attempt_recovery(self):
        from improvement_sandbox import TrialWorkspace, _bytes_hash
        from improvement_native_lifetime import fence_directory

        with tempfile.TemporaryDirectory() as folder:
            workspace = TrialWorkspace(Path(folder) / 'trials')
            for namespace, key in (('.executions', 'synthetic-brain'), ('.lifetimes', 'trial-a:1')):
                lock = workspace.root / namespace / (_bytes_hash(key.encode()) + '.lock')
                fences = fence_directory(lock)
                fences.mkdir(parents=True)
                fence_file = fences / 'crashed-guardian.fence'
                fence_file.write_text('native-cleanup-unproven')
                self.assertIsNone(workspace._try_lifetime_lock(namespace, key))
                self.assertTrue(fence_file.exists())


def worker_packets(namespace, identity):
    """The three protocol lines a well behaved worker prints for one run."""
    complete = {'version': 1, 'sequence': 3, 'type': 'worker_complete', **identity}
    complete['tool_denials'] = []
    if namespace == 'trial':
        complete['fixture_events'] = []
    return [
        {
            'version': 1,
            'sequence': 1,
            'type': 'worker_ready',
            **identity,
            'capability_hash': 'c' * 64,
        },
        {'version': 1, 'sequence': 2, 'type': 'engine_start_requested', **identity},
        complete,
    ]


class TransportQuiescenceTests(unittest.IsolatedAsyncioTestCase):
    async def verify_ownership(self, namespace, *, cancel):
        """The job group refuses to close until the test says so; the transport must wait."""
        from improvement_native_transport import execute_worker

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        workspace = Path(folder.name)
        close_attempted, allow_close = threading.Event(), threading.Event()
        identity = {'attempt': 1, 'input_hash': 'd' * 64}
        if namespace == 'trial':
            identity['trial_id'] = 'trial-quiescence'
        else:
            identity.update(
                operation_id='operation-quiescence', role='improver', purpose='improve_propose'
            )
        output = b''.join(
            json.dumps(packet).encode() + b'\n' for packet in worker_packets(namespace, identity)
        )

        class FinishedProcess:
            pid, returncode = 987654321, 0

            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(output)
                self.stderr = io.BytesIO()

            def poll(self):
                return self.returncode

            def wait(self, **kwargs):
                return self.returncode

        process = FinishedProcess()
        close_attempts = []

        class StubbornGroup:
            def __init__(self, pid, **kwargs):
                if pid != process.pid:
                    raise AssertionError('Unexpected process ownership')

            def close(self):
                close_attempts.append(time.monotonic())
                close_attempted.set()
                if not allow_close.is_set():
                    raise worker.WorkerGroupCleanupError('synthetic_job_observation_unavailable')

        def spawn(command, **kwargs):
            worker_scripts = ('improvement_worker.py', 'improvement_operation_worker.py')
            if str(command[-1]).endswith(worker_scripts):
                return process
            return _REAL_POPEN(command, **kwargs)

        async def before_engine_start():
            pass

        async def collect_events():
            return [
                event
                async for event in execute_worker(
                    namespace,
                    {'deadline_at': time.time() + 10, 'capability_hash': 'c' * 64},
                    {**identity, 'path': str(workspace)},
                    config_pin={},
                    workspace_root=workspace,
                    brain_id='synthetic-brain',
                    before_engine_start=before_engine_start,
                )
            ]

        with (
            patch.object(subprocess, 'Popen', side_effect=spawn),
            patch.object(worker, 'WorkerGroup', StubbornGroup),
        ):
            run = asyncio.create_task(collect_events())
            try:
                self.assertTrue(await asyncio.to_thread(close_attempted.wait, 5))
                if cancel:
                    run.cancel()
                    run.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(
                    run.done(),
                    'Transport detached ownership before native job drain could be proven',
                )
                self.assertFalse(process.stdin.closed)
                allow_close.set()
                if cancel:
                    with self.assertRaises(asyncio.CancelledError):
                        await run
                else:
                    self.assertEqual(len(await run), 3)
                self.assertGreaterEqual(len(close_attempts), 2)
                streams = (process.stdin, process.stdout, process.stderr)
                self.assertTrue(all(stream.closed for stream in streams))
            finally:
                allow_close.set()
                await asyncio.gather(run, return_exceptions=True)

    async def test_trial_and_role_transports_retain_unproven_job_ownership(self):
        for namespace in ('trial', 'operation'):
            with self.subTest(namespace=namespace):
                await self.verify_ownership(namespace, cancel=False)

    async def test_repeated_caller_cancellation_cannot_detach_failed_job_cleanup(self):
        for namespace in ('trial', 'operation'):
            with self.subTest(namespace=namespace):
                await self.verify_ownership(namespace, cancel=True)


if __name__ == '__main__':
    unittest.main()
