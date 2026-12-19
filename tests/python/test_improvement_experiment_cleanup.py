"""A stop only counts as done once execution is truly excluded and cleanup is proven.

Covers the brain-wide execution lock and the journal-checked attempt cleanup of the
trial workspace.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

import winproc

import test_improvement_sandbox as sandbox_fixture

OVERSIZED_JOURNAL = b' ' * 16385

# A second Python process takes the brain-a runner lock, says 'locked', then holds it
# until it reads a line from stdin.
FOREIGN_LOCK_HOLDER = (
    'import sys\nfrom pathlib import Path\nfrom improvement_sandbox import TrialWorkspace\n'
    'workspace=TrialWorkspace(Path(sys.argv[1]))\n'
    "held=workspace.acquire_execution('brain-a','foreign-worker',1)\n"
    "assert held is not None\nprint('locked',flush=True)\n"
    'try:\n sys.stdin.readline()\nfinally:\n workspace.release_execution(held)\n'
)


class ExperimentCleanupTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = sandbox_fixture.SandboxTests()
        self.sandbox.setUp()
        self.workspace = self.sandbox.workspaces

    def lock_and_cleanup(self):
        lock_brain = getattr(self.workspace, 'acquire_brain_execution', None)
        proven_cleanup = getattr(self.workspace, 'cleanup_proven', None)
        self.assertTrue(callable(lock_brain), 'Brain-only execution lock is absent')
        self.assertTrue(callable(proven_cleanup), 'Verified attempt cleanup is absent')
        return lock_brain, proven_cleanup

    def prepare(self, trial_id):
        return self.workspace.prepare(trial_id, 1, self.sandbox.request())

    def journal_of(self, trial_id):
        return self.workspace._paths(trial_id, 1)[1]

    def rewrite_journal(self, trial_id, edit):
        journal = self.journal_of(trial_id)
        record = json.loads(journal.read_bytes())
        edit(record)
        journal.write_text(json.dumps(record), encoding='utf-8')
        return journal

    def assert_lock_free(self, lock_brain, brain_id='brain-a'):
        handle = lock_brain(brain_id)
        self.assertIsNotNone(handle)
        handle.close()

    def test_brain_lock_uses_the_actual_runner_lock_without_a_attempt_run_identity(self):
        lock_brain, _ = self.lock_and_cleanup()
        runner_lock = self.workspace.acquire_execution('brain-a', 'runner', 1)
        self.assertIsNotNone(runner_lock)
        try:
            # A runner on brain-a blocks the brain lock there, but not on brain-b.
            self.assertIsNone(lock_brain('brain-a'))
            self.assert_lock_free(lock_brain, 'brain-b')
        finally:
            self.workspace.release_execution(runner_lock)
        self.assert_lock_free(lock_brain)

    def test_tidy_preserves_a_valid_cleaned_journal_and_prevents_replay(self):
        lock_brain, proven_cleanup = self.lock_and_cleanup()
        receipt = self.prepare('trial-a')
        brain_lock = lock_brain('brain-a')
        try:
            # Running it twice is fine: the second call sees the cleaned journal.
            self.assertTrue(proven_cleanup('trial-a', 1, receipt))
            self.assertTrue(proven_cleanup('trial-a', 1, receipt))
        finally:
            brain_lock.close()
        attempt_dir, journal = self.workspace._paths('trial-a', 1)
        self.assertFalse(attempt_dir.exists())
        self.assertEqual(
            json.loads(journal.read_bytes()),
            {'state': 'cleaned', 'input_hash': receipt['input_hash'], 'receipt': receipt},
        )
        # The kept journal stops the same attempt from being prepared again.
        with self.assertRaisesRegex(ValueError, 'trial_workspace_conflict'):
            self.prepare('trial-a')

    def test_absent_attempt_is_success_but_busy_lifetime_is_not(self):
        _, proven_cleanup = self.lock_and_cleanup()
        self.assertTrue(proven_cleanup('never-materialized', 1, None))
        receipt = self.prepare('busy-attempt')
        lifetime_lock = self.workspace._try_lifetime_lock('.lifetimes', 'busy-attempt:1')
        try:
            self.assertFalse(proven_cleanup('busy-attempt', 1, receipt))
            self.assertTrue(Path(receipt['path']).exists())
        finally:
            lifetime_lock.close()

    def test_damaged_or_wrong_journal_cannot_be_relabelled_as_clean(self):
        _, proven_cleanup = self.lock_and_cleanup()
        damage_by_name = {
            'hash': lambda record: record.update(input_hash='0' * 64),
            'trial': lambda record: record['receipt'].update(trial_id='other'),
            'path': lambda record: record['receipt'].update(path=str(self.sandbox.root)),
            'extra': lambda record: record.update(untrusted=True),
            'state': lambda record: record.update(state='invented'),
        }
        for name, damage in damage_by_name.items():
            with self.subTest(suffix=name):
                trial_id = 'bad-' + name
                receipt = self.prepare(trial_id)
                journal = self.rewrite_journal(trial_id, damage)
                damaged_bytes = journal.read_bytes()
                with self.assertRaises(ValueError):
                    proven_cleanup(trial_id, 1, receipt)
                # Refused without touching either the journal or the workspace.
                self.assertEqual(journal.read_bytes(), damaged_bytes)
                self.assertTrue(Path(receipt['path']).exists())

    def test_durable_receipt_mismatch_and_oversized_journal_fail_closed(self):
        _, proven_cleanup = self.lock_and_cleanup()
        receipt = self.prepare('trial-a')
        mismatched = copy.deepcopy(receipt)
        mismatched['effective_hash'] = '0' * 64
        with self.assertRaises(ValueError):
            proven_cleanup('trial-a', 1, mismatched)
        self.journal_of('trial-a').write_bytes(OVERSIZED_JOURNAL)
        with self.assertRaises(ValueError):
            proven_cleanup('trial-a', 1, receipt)
        self.assertTrue(Path(receipt['path']).exists())

    def test_prepared_before_sql_receipt_commit_is_cleaned_using_its_exact_journal(self):
        _, proven_cleanup = self.lock_and_cleanup()
        receipt = self.prepare('precommit')
        # No SQL receipt yet: the journal alone identifies what to remove.
        self.assertTrue(proven_cleanup('precommit', 1, None))
        self.assertFalse(Path(receipt['path']).exists())

    def test_legacy_abort_tidy_cannot_mask_an_invalid_journal_before_halt_proof(self):
        receipt = self.prepare('invalid-before-cancel')
        journal = self.rewrite_journal(
            'invalid-before-cancel', lambda record: record.update(state='untrusted')
        )
        with self.assertRaises(ValueError):
            self.workspace.cleanup('invalid-before-cancel', 1)
        self.assertTrue(Path(receipt['path']).exists())
        self.assertEqual(json.loads(journal.read_bytes())['state'], 'untrusted')

    def test_foreign_process_holds_the_same_brain_execution_lock(self):
        lock_brain, _ = self.lock_and_cleanup()
        holder = subprocess.Popen(
            [sys.executable, '-c', FOREIGN_LOCK_HOLDER, str(self.workspace.root)],
            cwd=SERVER,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=winproc.no_window(),
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'locked')
            self.assertIsNone(lock_brain('brain-a'))
            holder.communicate('release\n', timeout=10)
            self.assertEqual(holder.returncode, 0)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.communicate(timeout=10)
        self.assert_lock_free(lock_brain)


if __name__ == '__main__':
    unittest.main()
