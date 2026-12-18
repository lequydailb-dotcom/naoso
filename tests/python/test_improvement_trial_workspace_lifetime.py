"""How long a trial's plaintext workspace lives on disk.

Decrypted context and fixtures may exist only while the host that owns the
worker still needs them. These tests drive the scripted runner from
test_improvement_trial_runner and the store fixtures from test_improvement_trials,
then check that every way out (success, cancel, failure, crash recovery) scrubs
the folder without racing a thread that is still using it.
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

# Child process that takes the cross-process execution lock and holds it until stdin closes.
LOCK_HOLDER_SCRIPT = (
    'import sys; from pathlib import Path; from improvement_sandbox import TrialWorkspace; '
    'w=TrialWorkspace(Path(sys.argv[1])); h=w.acquire_execution(sys.argv[2],sys.argv[3],1); '
    "assert h is not None; print('held',flush=True); sys.stdin.readline()"
)


def blocking(original, entered, released, timeout_message):
    """Signal entry, wait until released, then run the real call."""

    def wrapper(*args, **kwargs):
        entered.set()
        if not released.wait(10):
            raise RuntimeError(timeout_message)
        return original(*args, **kwargs)

    return wrapper


class SandboxLifespanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixtures.TrialRunnerTests()
        self.f.setUp()
        self.addCleanup(self.f.f.tearDown)
        self.addCleanup(self.f.doCleanups)
        self.trials = self.f.f.trials
        self.owner = self.f.f.owner
        self.workspace = self.trials.workspace
        self.identifier = self.f.trial['trial_id']
        self.path, self.journal = self.workspace._paths(self.identifier, 1)

    def assert_scrubbed(self):
        self.assertFalse(
            self.path.exists(), 'Terminal workspace retains protected context/fixtures'
        )
        journal = json.loads(self.journal.read_text(encoding='utf-8'))
        self.assertEqual(journal['state'], 'cleaned')

    async def start_hanging_run(self):
        """Start a run that parks after the engine ack and wait for that ack."""
        self.f.hang = True
        job = asyncio.create_task(self.f.run_trial())
        await asyncio.wait_for(self.f.acked.wait(), 10)
        return job

    # Normal endings -------------------------------------------------------------

    async def test_completion_cleans_plaintext_but_keeps_encrypted_products_and_trace(self):
        outcome = await self.f.run_trial()
        self.assertEqual(outcome['status'], 'completed')
        self.assert_scrubbed()
        # Encrypted outputs stay readable after the plaintext is gone.
        self.assertEqual(
            self.trials.read_artifact(self.owner, self.identifier, 1),
            b'{"value":"synthetic"}\r\n',
        )
        first_observation = self.trials.read_observation(self.owner, self.identifier, 1, 1)
        self.assertEqual(first_observation['type'], 'worker_ready')
        self.assertIsInstance(self.trials.read_result(self.owner, self.identifier, 1), dict)

    async def test_cancel_waits_for_worker_close_before_removing_plaintext(self):
        self.f.after_teardown = lambda: self.assertTrue(
            self.path.exists(), 'Workspace removed before worker lifetime settled'
        )
        job = await self.start_hanging_run()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(self.f.closed.is_set())
        self.assert_scrubbed()
        self.assertEqual(self.f.call()['status'], 'interrupted')

    async def test_same_brain_closing_lifetime_refunds_next_trial_before_materialization(self):
        older = self.workspace.acquire_execution(self.owner.brain_id, 'older-closing-trial', 1)
        self.assertIsNotNone(older)
        try:
            outcome = await self.f.run_trial()
            self.assertEqual(outcome['status'], 'not_run')
            self.assertEqual(outcome['attempts'][0]['failure_reason'], 'capacity_unavailable')
            self.assertEqual(self.f.call()['status'], 'refunded')
            self.assertNotIn('execute', self.f.log)
            self.assertFalse(self.path.exists())
        finally:
            self.workspace.release_execution(older)

    # Failures and recovery ------------------------------------------------------

    async def test_partial_prepare_failure_cleans_committed_input_without_counting_query(self):
        real_prepare = self.workspace.prepare

        def prepare_then_fail(*args):
            real_prepare(*args)
            raise OSError('synthetic prepare publication fault')

        with patch.object(self.workspace, 'prepare', side_effect=prepare_then_fail):
            outcome = await self.f.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assert_scrubbed()
        self.assertEqual(self.f.call()['status'], 'refunded')
        self.assertNotIn('execute', self.f.log)

    async def test_recovery_never_removes_live_expired_worker_until_it_has_closed(self):
        job = await self.start_hanging_run()
        try:
            for _ in range(1000):
                if 'observe:3' in self.f.log:
                    break
                await asyncio.sleep(0.01)
            self.assertIn('observe:3', self.f.log)
            # Recover as if the lease expired ten minutes ago; the worker is still alive.
            await asyncio.to_thread(self.trials.recover, self.owner, now=time.time() + 600)
            self.assertTrue(self.path.exists())
            self.assertFalse(self.f.closed.is_set())
        finally:
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assert_scrubbed()
        self.assertEqual(self.f.call()['status'], 'interrupted')

    async def test_cleanup_failure_is_explicit_and_recovery_retries_terminal_journal(self):
        real_cleanup = self.workspace.cleanup
        with patch.object(self.workspace, 'cleanup', side_effect=OSError('synthetic unlink fault')):
            with self.assertRaisesRegex(RuntimeError, 'trial_workspace_cleanup_failed'):
                await self.f.run_trial()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.f.call()['status'], 'ok')
        with patch.object(self.workspace, 'cleanup', wraps=real_cleanup):
            await asyncio.to_thread(self.trials.recover, self.owner)
        self.assert_scrubbed()

    # Cancellation must wait for threads that still hold the plaintext -----------

    async def test_repeated_cancel_drains_owned_cleanup_before_returning(self):
        entered, released = threading.Event(), threading.Event()
        slow_cleanup = blocking(
            self.workspace.cleanup, entered, released, 'synthetic cleanup wait timeout'
        )
        with patch.object(self.workspace, 'cleanup', side_effect=slow_cleanup):
            job = asyncio.create_task(self.f.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 10))
                job.cancel()
                await asyncio.sleep(0.02)
                job.cancel()
                await asyncio.sleep(0.02)
                self.assertFalse(
                    job.done(), 'Caller abandoned plaintext cleanup on repeated cancellation'
                )
            finally:
                released.set()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assert_scrubbed()
        next_lock = self.workspace.acquire_execution(self.owner.brain_id, 'next-trial', 1)
        self.assertIsNotNone(next_lock)
        self.workspace.release_execution(next_lock)

    async def test_abort_failure_still_drains_owned_evaluation_before_plaintext_cleanup(self):
        await self._assert_assessment_empties_on_fault('abort')

    async def test_cleanup_read_failure_still_drains_owned_evaluation_before_plaintext_cleanup(
        self,
    ):
        await self._assert_assessment_empties_on_fault('get')

    async def _assert_assessment_empties_on_fault(self, operation):
        """Cancel during evaluation while abort or get fails; cleanup must still wait."""
        evaluating, released, cleanup_started, fault_raised = [threading.Event() for _ in range(4)]
        real_get = self.trials.get
        real_cleanup = self.workspace.cleanup
        slow_finish = blocking(
            self.trials.finish, evaluating, released, 'synthetic evaluation wait timeout'
        )

        def recording_cleanup(*args):
            cleanup_started.set()
            return real_cleanup(*args)

        def get_failing_while_evaluating(*args, **kwargs):
            if evaluating.is_set() and not released.is_set():
                fault_raised.set()
                raise OSError('synthetic cleanup read failure')
            return real_get(*args, **kwargs)

        def failing_abort(*args, **kwargs):
            fault_raised.set()
            raise OSError('synthetic abort storage fault')

        if operation == 'abort':
            fault = patch.object(self.trials, 'abort', side_effect=failing_abort)
        else:
            fault = patch.object(self.trials, 'get', side_effect=get_failing_while_evaluating)
        with (
            patch.object(self.trials, 'finish', side_effect=slow_finish),
            fault,
            patch.object(self.workspace, 'cleanup', side_effect=recording_cleanup),
        ):
            job = asyncio.create_task(self.f.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(evaluating.wait, 10))
                job.cancel()
                self.assertTrue(await asyncio.to_thread(fault_raised.wait, 5))
                self.assertFalse(
                    await asyncio.to_thread(cleanup_started.wait, 0.5),
                    'Cleanup started before owned evaluation settled',
                )
                self.assertFalse(job.done(), 'Aborted caller abandoned the owned evaluation thread')
                self.assertTrue(
                    self.path.exists(), 'Cleanup raced the still-running host evaluation'
                )
            finally:
                released.set()
                await asyncio.gather(job, return_exceptions=True)
        self.assert_scrubbed()


class SandboxRepairTests(unittest.TestCase):
    def setUp(self):
        self.f = store_fixtures.TrialStoreTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.workspace = self.f.trials.workspace

    def path(self, row):
        return self.workspace._paths(row['trial_id'], 1)[0]

    def cancel(self, record, event_key):
        self.f.trials.cancel(
            self.f.owner,
            record['trial_id'],
            expected_generation=record['generation'],
            event_key=event_key,
        )

    def recover_as_owner(self):
        return recover_trials(self.f.assets, self.f.owner, event_key='cleanup-owner-recovery')

    def test_expired_prepared_crash_is_cleaned_but_other_brain_is_untouched(self):
        record, _ = self.f.prepared()
        folder = self.path(record)
        self.f.trials.recover(self.f.other, now=time.time() + 600)
        self.assertTrue(folder.exists())
        self.f.trials.recover(self.f.owner, now=time.time() + 600)
        self.assertFalse(folder.exists(), 'Crash recovery leaves protected plaintext')
        call = self.f.ledger.get(record['attempts'][0]['call_id'])
        self.assertEqual(call['status'], 'refunded')

    def test_explicit_cancel_without_worker_cleans_only_its_prepared_attempt(self):
        record, _ = self.f.prepared()
        unrelated = self.workspace.root / 'untracked-owner-file'
        unrelated.write_text('Keep unrelated bytes')
        self.cancel(record, 'cleanup-explicit-cancel')
        self.assertFalse(self.path(record).exists(), 'Cancelled prepared plaintext persists')
        self.assertEqual(unrelated.read_text(), 'Keep unrelated bytes')

    def test_fresh_foreign_lease_is_preserved_by_recovery(self):
        record, _ = self.f.prepared()
        self.f.trials.recover(self.f.owner)
        self.assertTrue(self.path(record).exists())
        self.assertEqual(self.f.trials.get(self.f.owner, record['trial_id'])['status'], 'prepared')

    def test_owned_prestart_abort_removes_prepared_plaintext(self):
        record, lease_token = self.f.prepared()
        self.f.trials.abort(
            self.f.owner,
            record['trial_id'],
            expected_generation=record['generation'],
            lease_token=lease_token,
            reason='worker_failed',
        )
        self.assertFalse(self.path(record).exists(), 'Host abort leaves prepared plaintext')

    def test_completed_host_finish_cleans_plaintext_and_preserves_recheck(self):
        import test_improvement_trial_results as results

        harness = results.TrialResultTests()
        harness.setUp()
        self.addCleanup(harness.f.tearDown)
        self.addCleanup(harness.doCleanups)
        record, lease_token, artifact = harness.staged(supported=True)
        harness.finish(record, lease_token)
        folder, _ = harness.f.trials.workspace._paths(record['trial_id'], 1)
        self.assertFalse(folder.exists(), 'Host finish leaves completed plaintext')
        self.assertEqual(
            harness.f.trials.read_artifact(harness.f.owner, record['trial_id'], 1), artifact
        )

    def test_cross_process_live_lock_survives_expiry_but_host_death_allows_cleanup(self):
        record, _ = self.f.prepared()
        holder = subprocess.Popen(
            [
                sys.executable,
                '-c',
                'import sys; sys.path.insert(0,sys.argv.pop(1)); ' + LOCK_HOLDER_SCRIPT,
                str(SERVER),
                str(self.workspace.root),
                self.f.owner.brain_id,
                record['trial_id'],
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=__import__('winproc').no_window(),
        )
        try:
            first_line = queue.Queue()
            threading.Thread(
                target=lambda: first_line.put(holder.stdout.readline().strip()), daemon=True
            ).start()
            self.assertEqual(first_line.get(timeout=20), 'held')
            self.f.trials.recover(self.f.owner, now=time.time() + 600)
            self.assertTrue(
                self.path(record).exists(), 'Recovery deleted a live other-process workspace'
            )
            holder.kill()
            holder.communicate(timeout=10)
            self.f.trials.recover(self.f.owner)
            self.assertFalse(self.path(record).exists(), 'Dead-host lock prevents journal recovery')
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.communicate(timeout=10)

    def test_different_brain_execution_locks_are_independent(self):
        owner_lock = self.workspace.acquire_execution(self.f.owner.brain_id, 'owner-one', 1)
        other_lock = self.workspace.acquire_execution(self.f.other.brain_id, 'owner-two', 1)
        try:
            self.assertIsNotNone(owner_lock)
            self.assertIsNotNone(other_lock)
        finally:
            if other_lock:
                self.workspace.release_execution(other_lock)
            if owner_lock:
                self.workspace.release_execution(owner_lock)

    def test_replayed_owner_recovery_retries_cleanup_after_post_commit_failure(self):
        record, _ = self.f.prepared()
        prepared_input = json.loads((self.path(record) / 'input.json').read_bytes())
        self.cancel(record, 'replay-cleanup-cancel')
        # Put back a folder like one an older host or a crash left behind for a
        # terminal attempt. The durable journal must still refuse to run it again.
        folder, _ = self.workspace._paths(record['trial_id'], 1)
        if not folder.exists():
            folder.mkdir()
            (folder / 'input.json').write_text('private historical plaintext')
        with patch(
            'improvement_sandbox.TrialWorkspace.cleanup',
            side_effect=OSError('synthetic unlink failure'),
        ):
            with self.assertRaisesRegex(RuntimeError, 'trial_workspace_cleanup_failed'):
                self.recover_as_owner()
        with closing(self.f.rs._conn()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM improvement_events WHERE event_key='cleanup-owner-recovery'"
                ).fetchone()[0],
                1,
            )
        replayed = self.recover_as_owner()
        self.assertFalse(
            folder.exists(), 'Owner recovery replay cannot clean historical terminal workspace'
        )
        self.assertEqual(replayed, {'not_run': 0, 'unknown': 0})
        self.assertEqual(replayed, self.recover_as_owner())
        with self.assertRaisesRegex(ValueError, 'trial_workspace_conflict'):
            self.workspace.prepare(record['trial_id'], 1, prepared_input)


if __name__ == '__main__':
    unittest.main()
