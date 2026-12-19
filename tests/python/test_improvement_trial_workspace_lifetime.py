"""Plaintext in a trial workspace lives exactly as long as the host that owns it.

The first group drives the fake runner from test_improvement_trial_runner and
watches the workspace folder and its journal. The second group works on the
store fixture directly to check crash recovery and the cross-process locks.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import queue
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_improvement_trial_runner as fixtures
import test_improvement_trials as store_fixtures
import improvement_store as IM
from improvement_trial_service import recover_trials

SYNTHETIC_ARTIFACT = b'{"value":"synthetic"}\r\n'
EXPIRED_LATER = 600
RECOVERY_KEY = 'cleanup-owner-recovery'

# Child process that takes a brain execution lock and keeps it until stdin closes.
LOCK_HOLDER_SCRIPT = (
    'import sys\n'
    'sys.path.insert(0, sys.argv.pop(1))\n'
    'from pathlib import Path\n'
    'from improvement_sandbox import TrialWorkspace\n'
    'workspace = TrialWorkspace(Path(sys.argv[1]))\n'
    'handle = workspace.acquire_execution(sys.argv[2], sys.argv[3], 1)\n'
    'assert handle is not None\n'
    "print('held', flush=True)\n"
    'sys.stdin.readline()\n'
)


def parked(original, entered, release, timeout, message):
    """Wrap ``original`` so it signals ``entered`` and waits for ``release`` first."""

    def wrapper(*args, **kwargs):
        entered.set()
        if not release.wait(timeout):
            raise RuntimeError(message)
        return original(*args, **kwargs)

    return wrapper


def stop_child(child):
    child.kill()
    child.communicate(timeout=10)


class WorkspaceLifetimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixtures.TrialRunnerTests()
        self.f.setUp()
        self.addCleanup(self.f.f.tearDown)
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.f
        self.workspace = self.store.trials.workspace
        self.identifier = self.f.trial['trial_id']
        self.path, self.journal = self.workspace._paths(self.identifier, 1)

    def assert_plaintext_removed(self):
        """The folder is gone and the journal says the attempt was cleaned."""
        self.assertFalse(
            self.path.exists(), 'Terminal workspace retains protected context/fixtures'
        )
        journal_state = json.loads(self.journal.read_text(encoding='utf-8'))['state']
        self.assertEqual(journal_state, 'cleaned')

    def call_status(self):
        return self.f.call()['status']

    async def start_hanging_run(self):
        """Begin a run that stalls after its first engine event."""
        self.f.hang = True
        task = asyncio.create_task(self.f.run_trial())
        await asyncio.wait_for(self.f.acked.wait(), 10)
        return task

    async def test_finished_run_drops_plaintext_but_keeps_encrypted_outputs(self):
        outcome = await self.f.run_trial()
        trials = self.store.trials
        owner = self.store.owner
        self.assertEqual(outcome['status'], 'completed')
        self.assert_plaintext_removed()
        self.assertEqual(trials.read_artifact(owner, self.identifier, 1), SYNTHETIC_ARTIFACT)
        first_packet = trials.read_observation(owner, self.identifier, 1, 1)
        self.assertEqual(first_packet['type'], 'worker_ready')
        self.assertIsInstance(trials.read_result(owner, self.identifier, 1), dict)

    async def test_cancelled_run_removes_plaintext_only_after_the_worker_closes(self):
        self.f.after_cleanup = lambda: self.assertTrue(
            self.path.exists(), 'Workspace removed before worker lifetime settled'
        )
        task = await self.start_hanging_run()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.f.closed.is_set())
        self.assert_plaintext_removed()
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_prepare_that_fails_after_publishing_is_cleaned_and_refunded(self):
        real_prepare = self.workspace.prepare

        def publish_then_fail(*args):
            real_prepare(*args)
            raise OSError('synthetic prepare publication fault')

        with patch.object(self.workspace, 'prepare', side_effect=publish_then_fail):
            outcome = await self.f.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assert_plaintext_removed()
        self.assertEqual(self.call_status(), 'refunded')
        self.assertNotIn('execute', self.f.log)

    async def test_recovery_leaves_an_expired_but_live_worker_alone(self):
        task = await self.start_hanging_run()
        try:
            for _ in range(1000):
                if 'observe:3' in self.f.log:
                    break
                await asyncio.sleep(0.01)
            self.assertIn('observe:3', self.f.log)
            await asyncio.to_thread(
                self.store.trials.recover, self.store.owner, now=time.time() + EXPIRED_LATER
            )
            self.assertTrue(self.path.exists())
            self.assertFalse(self.f.closed.is_set())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assert_plaintext_removed()
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_failed_cleanup_is_reported_and_a_later_recovery_finishes_it(self):
        real_cleanup = self.workspace.cleanup
        unlink_fault = OSError('synthetic unlink fault')
        with patch.object(self.workspace, 'cleanup', side_effect=unlink_fault):
            with self.assertRaisesRegex(RuntimeError, 'trial_workspace_cleanup_failed'):
                await self.f.run_trial()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.call_status(), 'ok')
        with patch.object(self.workspace, 'cleanup', wraps=real_cleanup):
            await asyncio.to_thread(self.store.trials.recover, self.store.owner)
        self.assert_plaintext_removed()

    async def test_busy_brain_refunds_the_next_trial_before_it_writes_anything(self):
        older = self.workspace.acquire_execution(
            self.store.owner.brain_id, 'older-closing-trial', 1
        )
        self.assertIsNotNone(older)
        try:
            outcome = await self.f.run_trial()
            self.assertEqual(outcome['status'], 'not_run')
            self.assertEqual(outcome['attempts'][0]['failure_reason'], 'capacity_unavailable')
            self.assertEqual(self.call_status(), 'refunded')
            self.assertNotIn('execute', self.f.log)
            self.assertFalse(self.path.exists())
        finally:
            self.workspace.release_execution(older)

    async def test_double_cancel_still_waits_for_the_cleanup_it_started(self):
        entered = threading.Event()
        release = threading.Event()
        slow_cleanup = parked(
            self.workspace.cleanup, entered, release, 10, 'synthetic cleanup wait timeout'
        )
        with patch.object(self.workspace, 'cleanup', side_effect=slow_cleanup):
            task = asyncio.create_task(self.f.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0.02)
                self.assertFalse(
                    task.done(), 'Caller abandoned plaintext cleanup on repeated cancellation'
                )
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assert_plaintext_removed()
        next_lock = self.workspace.acquire_execution(self.store.owner.brain_id, 'next-trial', 1)
        self.assertIsNotNone(next_lock)
        self.workspace.release_execution(next_lock)

    async def test_abort_fault_waits_for_the_evaluation_before_cleanup(self):
        await self.assert_evaluation_outlives_fault('abort')

    async def test_read_fault_during_cleanup_waits_for_the_evaluation_first(self):
        await self.assert_evaluation_outlives_fault('get')

    async def assert_evaluation_outlives_fault(self, operation):
        """Inject a storage fault while finish is parked and watch cleanup wait for it."""
        trials = self.store.trials
        finish_entered = threading.Event()
        finish_release = threading.Event()
        cleanup_started = threading.Event()
        fault_raised = threading.Event()
        real_get = trials.get
        real_cleanup = self.workspace.cleanup
        slow_finish = parked(
            trials.finish, finish_entered, finish_release, 10, 'synthetic evaluation wait timeout'
        )

        def watched_cleanup(*args):
            cleanup_started.set()
            return real_cleanup(*args)

        def failing_read(*args, **kwargs):
            # Only fail while finish is parked: that is when cleanup would read.
            if finish_entered.is_set() and not finish_release.is_set():
                fault_raised.set()
                raise OSError('synthetic cleanup read failure')
            return real_get(*args, **kwargs)

        def failing_abort(*args, **kwargs):
            fault_raised.set()
            raise OSError('synthetic abort storage fault')

        if operation == 'abort':
            fault = patch.object(trials, 'abort', side_effect=failing_abort)
        else:
            fault = patch.object(trials, 'get', side_effect=failing_read)
        with (
            patch.object(trials, 'finish', side_effect=slow_finish),
            fault,
            patch.object(self.workspace, 'cleanup', side_effect=watched_cleanup),
        ):
            task = asyncio.create_task(self.f.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(finish_entered.wait, 10))
                task.cancel()
                self.assertTrue(await asyncio.to_thread(fault_raised.wait, 5))
                self.assertFalse(
                    await asyncio.to_thread(cleanup_started.wait, 0.5),
                    'Cleanup started before owned evaluation settled',
                )
                self.assertFalse(
                    task.done(), 'Aborted caller abandoned the owned evaluation thread'
                )
                self.assertTrue(
                    self.path.exists(), 'Cleanup raced the still-running host evaluation'
                )
            finally:
                finish_release.set()
                await asyncio.gather(task, return_exceptions=True)
        self.assert_plaintext_removed()


class WorkspaceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = store_fixtures.TrialStoreTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.workspace = self.f.trials.workspace

    def path(self, row):
        return self.workspace._paths(row['trial_id'], 1)[0]

    def cancel_prepared(self, row, event_key):
        self.f.trials.cancel(
            self.f.owner,
            row['trial_id'],
            expected_generation=row['generation'],
            event_key=event_key,
        )

    def test_crashed_prepared_attempt_is_cleaned_only_for_its_own_brain(self):
        row, _lease = self.f.prepared()
        folder = self.path(row)
        self.f.trials.recover(self.f.other, now=time.time() + EXPIRED_LATER)
        self.assertTrue(folder.exists())
        self.f.trials.recover(self.f.owner, now=time.time() + EXPIRED_LATER)
        self.assertFalse(folder.exists(), 'Crash recovery leaves protected plaintext')
        ledger_row = self.f.ledger.get(row['attempts'][0]['call_id'])
        self.assertEqual(ledger_row['status'], 'refunded')

    def test_cancel_with_no_worker_removes_only_that_attempt_folder(self):
        row, _lease = self.f.prepared()
        bystander = self.workspace.root / 'untracked-owner-file'
        bystander.write_text('Keep unrelated bytes')
        self.cancel_prepared(row, 'cleanup-explicit-cancel')
        self.assertFalse(self.path(row).exists(), 'Cancelled prepared plaintext persists')
        self.assertEqual(bystander.read_text(), 'Keep unrelated bytes')

    def test_recovery_keeps_a_lease_that_has_not_expired(self):
        row, _lease = self.f.prepared()
        self.f.trials.recover(self.f.owner)
        self.assertTrue(self.path(row).exists())
        self.assertEqual(self.f.trials.get(self.f.owner, row['trial_id'])['status'], 'prepared')

    def test_host_abort_before_start_removes_the_prepared_plaintext(self):
        row, lease = self.f.prepared()
        self.f.trials.abort(
            self.f.owner,
            row['trial_id'],
            expected_generation=row['generation'],
            lease_token=lease,
            reason='worker_failed',
        )
        self.assertFalse(self.path(row).exists(), 'Host abort leaves prepared plaintext')

    def test_host_finish_removes_plaintext_but_keeps_the_artifact_for_recheck(self):
        import test_improvement_trial_results as results

        result_fixture = results.TrialResultTests()
        result_fixture.setUp()
        self.addCleanup(result_fixture.f.tearDown)
        self.addCleanup(result_fixture.doCleanups)
        row, lease, artifact_bytes = result_fixture.staged(supported=True)
        result_fixture.finish(row, lease)
        trials = result_fixture.f.trials
        folder, _journal = trials.workspace._paths(row['trial_id'], 1)
        self.assertFalse(folder.exists(), 'Host finish leaves completed plaintext')
        stored = trials.read_artifact(result_fixture.f.owner, row['trial_id'], 1)
        self.assertEqual(stored, artifact_bytes)

    def test_lock_in_another_live_process_outlasts_expiry_until_that_process_dies(self):
        row, _lease = self.f.prepared()
        holder_args = [
            str(SERVER),
            str(self.workspace.root),
            self.f.owner.brain_id,
            row['trial_id'],
        ]
        child = subprocess.Popen(
            [sys.executable, '-c', LOCK_HOLDER_SCRIPT, *holder_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=__import__('winproc').no_window(),
        )
        try:
            first_line = queue.Queue()
            reader = threading.Thread(
                target=lambda: first_line.put(child.stdout.readline().strip()), daemon=True
            )
            reader.start()
            self.assertEqual(first_line.get(timeout=20), 'held')
            self.f.trials.recover(self.f.owner, now=time.time() + EXPIRED_LATER)
            self.assertTrue(
                self.path(row).exists(), 'Recovery deleted a live other-process workspace'
            )
            stop_child(child)
            self.f.trials.recover(self.f.owner)
            self.assertFalse(self.path(row).exists(), 'Dead-host lock prevents journal recovery')
        finally:
            if child.poll() is None:
                stop_child(child)

    def test_two_brains_take_their_execution_locks_independently(self):
        owner_lock = self.workspace.acquire_execution(self.f.owner.brain_id, 'owner-one', 1)
        other_lock = self.workspace.acquire_execution(self.f.other.brain_id, 'owner-two', 1)
        try:
            self.assertIsNotNone(owner_lock)
            self.assertIsNotNone(other_lock)
        finally:
            for held in (other_lock, owner_lock):
                if held:
                    self.workspace.release_execution(held)

    def test_owner_recovery_replay_finishes_a_cleanup_that_failed_after_commit(self):
        row, _lease = self.f.prepared()
        manifest = json.loads((self.path(row) / 'input.json').read_bytes())
        self.cancel_prepared(row, 'replay-cleanup-cancel')
        # Pretend an older host crashed and left this terminal folder behind.
        # Its journal must still forbid the attempt from being prepared again.
        folder, _journal = self.workspace._paths(row['trial_id'], 1)
        if not folder.exists():
            folder.mkdir()
            (folder / 'input.json').write_text('private historical plaintext')
        unlink_fault = patch(
            'improvement_sandbox.TrialWorkspace.cleanup',
            side_effect=OSError('synthetic unlink failure'),
        )
        with unlink_fault:
            with self.assertRaisesRegex(RuntimeError, 'trial_workspace_cleanup_failed'):
                recover_trials(self.f.assets, self.f.owner, event_key=RECOVERY_KEY)
        with closing(self.f.rs._conn()) as connection:
            recorded_events = connection.execute(
                "SELECT COUNT(*) FROM improvement_events WHERE event_key='cleanup-owner-recovery'"
            ).fetchone()[0]
            self.assertEqual(recorded_events, 1)
        replayed = recover_trials(self.f.assets, self.f.owner, event_key=RECOVERY_KEY)
        self.assertFalse(
            folder.exists(), 'Owner recovery replay cannot clean historical terminal workspace'
        )
        self.assertEqual(replayed, {'not_run': 0, 'unknown': 0})
        self.assertEqual(
            replayed, recover_trials(self.f.assets, self.f.owner, event_key=RECOVERY_KEY)
        )
        with self.assertRaisesRegex(ValueError, 'trial_workspace_conflict'):
            self.workspace.prepare(row['trial_id'], 1, manifest)


if __name__ == '__main__':
    unittest.main()
