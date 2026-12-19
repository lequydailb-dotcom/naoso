"""The Windows job object of a worker is held until the kill is shown to be finished.

TerminateJobObject only begins the kill; the processes leave the job some time later. Letting go
of the job handle before the job is seen empty would allow a native process to outlive the code
that owns it. Any path that cannot show an empty job therefore keeps the handle so a later
attempt can try again.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import ctypes
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import improvement_worker as worker

ORIGINAL_POPEN = subprocess.Popen

FAKE_JOB = 123
FAKE_WORKER_PID = 999
FAKE_PROCESS_HANDLE = 456
LEFTOVER_PID = 987
# Info classes of QueryInformationJobObject that the worker asks for.
INFO_BASIC_ACCOUNTING = 1
INFO_PROCESS_ID_LIST = 3
WAIT_TIMED_OUT = 0x102
SYNCHRONIZE_ACCESS = 0x100000
BOTH_NAMESPACES = ('trial', 'operation')
WORKER_SCRIPTS = ('improvement_worker.py', 'improvement_operation_worker.py')


class JobAccounting(ctypes.Structure):
    """Layout of JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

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


class JobProcessList(ctypes.Structure):
    """Layout of JOBOBJECT_BASIC_PROCESS_ID_LIST with room for many ids."""

    _fields_ = [
        ('assigned', ctypes.c_uint32),
        ('count', ctypes.c_uint32),
        ('pids', ctypes.c_size_t * 4096),
    ]


def view_as(buffer, layout):
    return ctypes.cast(buffer, ctypes.POINTER(layout)).contents


def pretend_windows():
    return patch.object(worker.os, 'name', 'nt')


def clock_already_past_deadline():
    """First read of the clock starts the wait; the second one is beyond the deadline."""
    return patch.object(worker.time, 'monotonic', side_effect=[0, 6])


def fake_kernel32():
    return SimpleNamespace(
        TerminateJobObject=Mock(return_value=True),
        QueryInformationJobObject=Mock(),
        CloseHandle=Mock(return_value=True),
        OpenProcess=Mock(return_value=FAKE_PROCESS_HANDLE),
        WaitForSingleObject=Mock(return_value=0),
    )


def group_on(kernel):
    """A WorkerGroup built without __init__, wired to the given fake kernel32."""
    group = object.__new__(worker.WorkerGroup)
    group.pid = FAKE_WORKER_PID
    group.handle = FAKE_JOB
    group._kernel = kernel
    group._close_lock = threading.Lock()
    group._process_handles = {}
    return group


class JobGroupCloseTests(unittest.TestCase):
    def group_reporting(self, active_sequence):
        """A group whose accounting query answers with `active_sequence`, one value per call.

        Returns the group, its fake kernel and the list of active counts actually read.
        """
        read_back = []

        def answer_query(handle, info_class, buffer, size, returned):
            self.assertEqual(handle, FAKE_JOB)
            if info_class != INFO_PROCESS_ID_LIST:
                self.assertEqual(info_class, INFO_BASIC_ACCOUNTING)
                self.assertEqual(size, ctypes.sizeof(JobAccounting))
                active_now = active_sequence.pop(0)
                view_as(buffer, JobAccounting).active = active_now
                read_back.append(active_now)
            return True

        kernel = fake_kernel32()
        kernel.QueryInformationJobObject.side_effect = answer_query
        return group_on(kernel), kernel, read_back

    def assert_job_kept(self, group, kernel):
        kernel.CloseHandle.assert_not_called()
        self.assertEqual(group.handle, FAKE_JOB)

    def test_handle_released_only_after_active_count_reaches_zero(self):
        group, kernel, read_back = self.group_reporting([2, 1, 0])
        with pretend_windows():
            group.close()
        self.assertEqual(read_back, [2, 1, 0])
        kernel.TerminateJobObject.assert_called_once_with(FAKE_JOB, 1)
        kernel.CloseHandle.assert_called_once_with(FAKE_JOB)
        self.assertIsNone(group.handle)
        self.assertIsNone(group.pid)

    def test_query_failure_keeps_the_job_for_a_later_attempt(self):
        group, kernel, _ = self.group_reporting([])
        kernel.QueryInformationJobObject = Mock(return_value=False)
        with pretend_windows(), self.assertRaises(OSError):
            group.close()
        self.assert_job_kept(group, kernel)
        self.assertEqual(group.pid, FAKE_WORKER_PID)

    def test_terminate_failure_is_not_reported_as_closed(self):
        group, kernel, _ = self.group_reporting([])
        kernel.TerminateJobObject = Mock(return_value=False)
        with pretend_windows(), self.assertRaises(OSError):
            group.close()
        asked_for = [call.args[1] for call in kernel.QueryInformationJobObject.call_args_list]
        self.assertEqual(asked_for, [INFO_PROCESS_ID_LIST])
        self.assert_job_kept(group, kernel)

    def test_job_still_busy_at_the_deadline_keeps_its_handle(self):
        group, kernel, read_back = self.group_reporting([1])
        with pretend_windows(), clock_already_past_deadline(), self.assertRaises(OSError):
            group.close()
        self.assertEqual(read_back, [1])
        self.assert_job_kept(group, kernel)

    def test_process_handle_wait_still_runs_when_pid_list_and_accounting_look_empty(self):
        group, kernel, _ = self.group_reporting([])
        list_calls = []

        def answer_query(handle, info_class, buffer, size, returned):
            if info_class == INFO_PROCESS_ID_LIST:
                if not list_calls:
                    listing = view_as(buffer, JobProcessList)
                    listing.assigned = listing.count = 1
                    listing.pids[0] = LEFTOVER_PID
                list_calls.append(True)
            # Accounting already shows zero because the process left the job, but the process
            # object opened earlier has not signalled that it exited.
            return True

        kernel.QueryInformationJobObject.side_effect = answer_query
        kernel.WaitForSingleObject.side_effect = [WAIT_TIMED_OUT, 0]
        with pretend_windows():
            group.close()
        kernel.OpenProcess.assert_called_once_with(SYNCHRONIZE_ACCESS, False, LEFTOVER_PID)
        self.assertGreaterEqual(kernel.WaitForSingleObject.call_count, 2)
        released = [call.args[0] for call in kernel.CloseHandle.call_args_list]
        self.assertEqual(released, [FAKE_PROCESS_HANDLE, FAKE_JOB])

    def test_missed_birth_notice_is_never_taken_as_proof_of_cleanup(self):
        group, kernel, _ = self.group_reporting([])
        group._inventory_port = 999
        group._births = 1
        group._inventory_error = False

        def answer_query(handle, info_class, buffer, size, returned):
            # The job saw two processes start, the inventory heard about one of them.
            if info_class == INFO_BASIC_ACCOUNTING:
                counters = view_as(buffer, JobAccounting)
                counters.total = 2
                counters.active = 0
            return True

        kernel.QueryInformationJobObject.side_effect = answer_query
        with (
            pretend_windows(),
            clock_already_past_deadline(),
            self.assertRaises(worker.WorkerGroupCleanupError),
        ):
            group.close()
        self.assert_job_kept(group, kernel)

    def test_leftover_fence_blocks_brain_and_attempt_locks(self):
        from improvement_native_lifetime import fence_directory
        from improvement_sandbox import TrialWorkspace, _bytes_hash

        locks_to_try = (('.executions', 'synthetic-brain'), ('.lifetimes', 'trial-a:1'))
        with tempfile.TemporaryDirectory() as folder:
            workspace = TrialWorkspace(Path(folder) / 'trials')
            for lock_kind, lock_key in locks_to_try:
                lock_path = workspace.root / lock_kind / (_bytes_hash(lock_key.encode()) + '.lock')
                fence_dir = fence_directory(lock_path)
                fence_dir.mkdir(parents=True)
                marker = fence_dir / 'crashed-guardian.fence'
                marker.write_text('native-cleanup-unproven')
                self.assertIsNone(workspace._try_lifetime_lock(lock_kind, lock_key))
                self.assertTrue(marker.exists())


def run_identity(namespace):
    shared = {'attempt': 1, 'input_hash': 'd' * 64}
    if namespace != 'trial':
        role_fields = {
            'operation_id': 'operation-quiescence',
            'role': 'improver',
            'purpose': 'improve_propose',
        }
        return {**shared, **role_fields}
    return {**shared, 'trial_id': 'trial-quiescence'}


def protocol_lines(namespace, identity):
    """The stdout bytes of a worker that behaves: ready, engine start, complete."""
    header = {'version': 1}
    ready = {
        **header,
        'sequence': 1,
        'type': 'worker_ready',
        **identity,
        'capability_hash': 'c' * 64,
    }
    engine_start = {**header, 'sequence': 2, 'type': 'engine_start_requested', **identity}
    complete = {**header, 'sequence': 3, 'type': 'worker_complete', **identity}
    complete['tool_denials'] = []
    if namespace == 'trial':
        complete['fixture_events'] = []
    return b''.join(
        json.dumps(packet).encode() + b'\n' for packet in (ready, engine_start, complete)
    )


class ExitedWorker:
    """A Popen look-alike for a worker that already finished and printed its protocol."""

    pid = 987654321
    returncode = 0

    def __init__(self, stdout_bytes):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO()

    def poll(self):
        return self.returncode

    def wait(self, **kwargs):
        return self.returncode


class TransportWaitsForJobTests(unittest.IsolatedAsyncioTestCase):
    async def run_until_close_allowed(self, namespace, *, cancel):
        """The job group refuses to close until released here; the transport has to wait."""
        from improvement_native_transport import execute_worker

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        workspace = Path(scratch.name)
        identity = run_identity(namespace)
        exited = ExitedWorker(protocol_lines(namespace, identity))
        first_close_tried = threading.Event()
        close_permitted = threading.Event()
        close_times = []

        class GroupThatWontClose:
            def __init__(self, pid, **kwargs):
                if pid != exited.pid:
                    raise AssertionError('Unexpected process ownership')

            def close(self):
                close_times.append(time.monotonic())
                first_close_tried.set()
                if not close_permitted.is_set():
                    raise worker.WorkerGroupCleanupError('synthetic_job_observation_unavailable')

        def fake_popen(command, **kwargs):
            if str(command[-1]).endswith(WORKER_SCRIPTS):
                return exited
            return ORIGINAL_POPEN(command, **kwargs)

        async def no_op_before_engine():
            return None

        async def all_events():
            stream = execute_worker(
                namespace,
                {'deadline_at': time.time() + 10, 'capability_hash': 'c' * 64},
                {**identity, 'path': str(workspace)},
                config_pin={},
                workspace_root=workspace,
                brain_id='synthetic-brain',
                before_engine_start=no_op_before_engine,
            )
            return [event async for event in stream]

        with (
            patch.object(subprocess, 'Popen', side_effect=fake_popen),
            patch.object(worker, 'WorkerGroup', GroupThatWontClose),
        ):
            task = asyncio.create_task(all_events())
            try:
                self.assertTrue(await asyncio.to_thread(first_close_tried.wait, 5))
                # Cancelling twice is the case that used to slip through.
                for _ in range(2 if cancel else 0):
                    task.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(
                    task.done(),
                    'Transport detached ownership before native job drain could be proven',
                )
                self.assertFalse(exited.stdin.closed)
                close_permitted.set()
                if not cancel:
                    self.assertEqual(len(await task), 3)
                else:
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertGreaterEqual(len(close_times), 2)
                pipes = (exited.stdin, exited.stdout, exited.stderr)
                self.assertTrue(all(pipe.closed for pipe in pipes))
            finally:
                close_permitted.set()
                await asyncio.gather(task, return_exceptions=True)

    async def each_namespace(self, *, cancel):
        for namespace in BOTH_NAMESPACES:
            with self.subTest(namespace=namespace, cancel=cancel):
                await self.run_until_close_allowed(namespace, cancel=cancel)

    async def test_both_transports_keep_a_job_they_cannot_prove_empty(self):
        await self.each_namespace(cancel=False)

    async def test_cancelling_the_caller_twice_still_waits_for_job_cleanup(self):
        await self.each_namespace(cancel=True)


if __name__ == '__main__':
    unittest.main()
