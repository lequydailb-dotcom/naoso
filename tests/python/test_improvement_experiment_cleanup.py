"""A stop is finished only when execution is really shut out and the cleanup is proven.

This covers the execution lock that spans a whole brain and the attempt cleanup of the trial
workspace, which is checked against its journal.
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

TOO_BIG = b' ' * 16385

# Run in a second Python process: it takes the brain-a runner lock, prints 'locked', and keeps
# the lock until a line arrives on stdin.
LOCK_HOLDER = '\n'.join(
    [
        'import sys',
        'from pathlib import Path',
        'from improvement_sandbox import TrialWorkspace',
        'space = TrialWorkspace(Path(sys.argv[1]))',
        "grip = space.acquire_execution('brain-a', 'foreign-worker', 1)",
        'assert grip is not None',
        "print('locked', flush=True)",
        'try:',
        '    sys.stdin.readline()',
        'finally:',
        '    space.release_execution(grip)',
        '',
    ]
)


def break_hash(record):
    record.update(input_hash='0' * 64)


def break_trial(record):
    record['receipt'].update(trial_id='other')


def add_extra(record):
    record.update(untrusted=True)


def invent_state(record):
    record.update(state='invented')


class ExperimentCleanupTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = sandbox_fixture.SandboxTests()
        self.sandbox.setUp()
        self.workspace = self.sandbox.workspaces

    # Helpers

    def tools(self):
        """The brain lock and the proven cleanup, failing the test when either is missing."""
        brain_lock = getattr(self.workspace, 'acquire_brain_execution', None)
        cleanup = getattr(self.workspace, 'cleanup_proven', None)
        self.assertTrue(callable(brain_lock), 'Brain-only execution lock is absent')
        self.assertTrue(callable(cleanup), 'Verified attempt cleanup is absent')
        return brain_lock, cleanup

    def receipt_for(self, trial):
        return self.workspace.prepare(trial, 1, self.sandbox.request())

    def journal(self, trial):
        return self.workspace._paths(trial, 1)[1]

    def tamper(self, trial, change):
        path = self.journal(trial)
        record = json.loads(path.read_bytes())
        change(record)
        path.write_text(json.dumps(record), encoding='utf-8')
        return path

    def expect_free(self, brain_lock, brain='brain-a'):
        grip = brain_lock(brain)
        self.assertIsNotNone(grip)
        grip.close()

    def expect_kept(self, receipt):
        self.assertTrue(Path(receipt['path']).exists())

    # Tests

    def test_the_brain_lock_is_the_runner_lock_itself_with_no_run_identity(self):
        brain_lock, _ = self.tools()
        runner = self.workspace.acquire_execution('brain-a', 'runner', 1)
        self.assertIsNotNone(runner)
        try:
            # A runner on brain-a blocks that brain's lock and leaves brain-b alone.
            self.assertIsNone(brain_lock('brain-a'))
            self.expect_free(brain_lock, 'brain-b')
        finally:
            self.workspace.release_execution(runner)
        self.expect_free(brain_lock)

    def test_cleanup_keeps_a_valid_cleaned_journal_that_blocks_a_replay(self):
        brain_lock, cleanup = self.tools()
        receipt = self.receipt_for('trial-a')
        grip = brain_lock('brain-a')
        try:
            # Doing it twice is fine, the second call finds the journal already cleaned.
            for _ in range(2):
                self.assertTrue(cleanup('trial-a', 1, receipt))
        finally:
            grip.close()
        folder, path = self.workspace._paths('trial-a', 1)
        self.assertFalse(folder.exists())
        wanted = {'state': 'cleaned', 'input_hash': receipt['input_hash'], 'receipt': receipt}
        self.assertEqual(json.loads(path.read_bytes()), wanted)
        # Because the journal stays, the same attempt cannot be prepared a second time.
        with self.assertRaisesRegex(ValueError, 'trial_workspace_conflict'):
            self.receipt_for('trial-a')

    def test_a_missing_attempt_counts_as_clean_while_a_busy_one_does_not(self):
        _, cleanup = self.tools()
        self.assertTrue(cleanup('never-materialized', 1, None))
        receipt = self.receipt_for('busy-attempt')
        busy = self.workspace._try_lifetime_lock('.lifetimes', 'busy-attempt:1')
        try:
            self.assertFalse(cleanup('busy-attempt', 1, receipt))
            self.expect_kept(receipt)
        finally:
            busy.close()

    def test_a_damaged_or_foreign_journal_is_never_relabelled_clean(self):
        _, cleanup = self.tools()

        def point_elsewhere(record):
            record['receipt'].update(path=str(self.sandbox.root))

        damages = [
            ('hash', break_hash),
            ('trial', break_trial),
            ('path', point_elsewhere),
            ('extra', add_extra),
            ('state', invent_state),
        ]
        for label, damage in damages:
            with self.subTest(suffix=label):
                trial = f'bad-{label}'
                receipt = self.receipt_for(trial)
                path = self.tamper(trial, damage)
                bad_bytes = path.read_bytes()
                self.assertRaises(ValueError, cleanup, trial, 1, receipt)
                # The refusal leaves both the journal and the workspace as they were.
                self.assertEqual(path.read_bytes(), bad_bytes)
                self.expect_kept(receipt)

    def test_a_receipt_mismatch_or_an_oversized_journal_fails_closed(self):
        _, cleanup = self.tools()
        receipt = self.receipt_for('trial-a')
        wrong = copy.deepcopy(receipt)
        wrong['effective_hash'] = '0' * 64
        self.assertRaises(ValueError, cleanup, 'trial-a', 1, wrong)
        self.journal('trial-a').write_bytes(TOO_BIG)
        self.assertRaises(ValueError, cleanup, 'trial-a', 1, receipt)
        self.expect_kept(receipt)

    def test_an_attempt_prepared_before_its_sql_receipt_is_cleaned_from_its_journal(self):
        _, cleanup = self.tools()
        receipt = self.receipt_for('precommit')
        # With no SQL receipt yet, the journal alone says what has to go.
        self.assertTrue(cleanup('precommit', 1, None))
        self.assertFalse(Path(receipt['path']).exists())

    def test_the_old_abort_cleanup_cannot_hide_a_broken_journal_before_proof(self):
        trial = 'invalid-before-cancel'
        receipt = self.receipt_for(trial)
        path = self.tamper(trial, lambda record: record.update(state='untrusted'))
        self.assertRaises(ValueError, self.workspace.cleanup, trial, 1)
        self.expect_kept(receipt)
        self.assertEqual(json.loads(path.read_bytes())['state'], 'untrusted')

    def test_a_lock_held_by_another_process_blocks_the_same_brain(self):
        brain_lock, _ = self.tools()
        child = subprocess.Popen(
            [sys.executable, '-c', LOCK_HOLDER, str(self.workspace.root)],
            cwd=SERVER,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=winproc.no_window(),
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            self.assertIsNone(brain_lock('brain-a'))
            child.communicate('release\n', timeout=10)
            self.assertEqual(child.returncode, 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=10)
        self.expect_free(brain_lock)


if __name__ == '__main__':
    unittest.main()
