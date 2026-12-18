"""Operation workspaces: who they belong to, and the per-brain lock they share with the solver.

An operation attempt gets its own folder and receipt, but it takes the same brain lock as a
solver trial, so the two never run on one brain at once.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import improvement_operation_protocol as operation_protocol
import improvement_store
from improvement_sandbox import TrialWorkspace
from test_improvement_experiment_execution import _REAL_POPEN
from test_improvement_experiment_execution import _REAL_RUN
from test_improvement_experiment_execution import _acl_only

OPERATION = 'operation-1'
BRAIN = 'brain-1'

# Runs in a second process: take the operation lock on brain-1, say so, then wait forever.
HOLDER_SCRIPT = (
    'import sys; from pathlib import Path; '
    'from improvement_sandbox import TrialWorkspace; '
    'from improvement_operation_workspace import OperationWorkspace; '
    "b=TrialWorkspace(Path(sys.argv[1])/'trials'); "
    "w=OperationWorkspace(Path(sys.argv[1])/'operations',brain_barrier=b); "
    "h=w.acquire_execution('brain-1','operation-1',1); "
    "assert h is not None; print('held',flush=True); sys.stdin.readline()"
)


def materialization():
    """A valid operation materialization for the improver's propose step."""
    data = {
        'task': 'Return bounded proposal JSON from supplied authorized tuning evidence.',
        'evidence': [{'ref': 'tuning-result-1', 'summary': 'A synthetic row was omitted.'}],
    }
    request = {
        'version': 1,
        'experiment_id': 'experiment-1',
        'context_id': 'context-1',
        'definition_hash': 'b' * 64,
        'kind': 'propose',
        'role': 'improver',
        'purpose': 'improve_propose',
        'candidate_id': None,
        'parent_id': None,
        'input_hash': improvement_store._hash(data),
    }
    return {
        'version': 1,
        'brain_id': BRAIN,
        'operation_id': OPERATION,
        'engine_config_hash': 'a' * 64,
        'request': request,
        'data': data,
        'learning_origin': 'compose',
    }


def acl_only_patch(target, real):
    # Only whoami and icacls may really run; any other command fails the test.
    return patch(target, side_effect=lambda *args, **kwargs: _acl_only(real, *args, **kwargs))


class OperationWorkspaceTests(unittest.TestCase):
    def setUp(self):
        # Other fixtures look for `directory`, `root` and `barrier` on this class by name.
        self.directory = tempfile.TemporaryDirectory(prefix='operation-workspace-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(acl_only_patch('subprocess.run', _REAL_RUN))
        patches.enter_context(acl_only_patch('subprocess.Popen', _REAL_POPEN))
        self.barrier = TrialWorkspace(self.root / 'trials')

    def workspace(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_operation_workspace'),
            'Actual operation workspace is absent',
        )
        from improvement_operation_workspace import OperationWorkspace

        return OperationWorkspace(self.root / 'operations', brain_barrier=self.barrier)

    def assert_solver_blocked(self):
        self.assertIsNone(self.barrier.acquire_brain_execution(BRAIN))

    def test_manifest_binds_genuine_operation_request_without_trial_or_contender_arm(self):
        validate = getattr(operation_protocol, 'operation_materialization', None)
        self.assertTrue(callable(validate), 'Closed operation materialization is absent')
        valid = materialization()
        self.assertEqual(validate(valid), valid)
        for extra in (
            {'trial_id': 'fake-trial'},
            {'learning_origin': 'production'},
            {'data': {'task': 'Unbound replacement input'}},
            {'native_ready': True},
        ):
            with self.subTest(changes=extra), self.assertRaises(ValueError):
                validate({**valid, **extra})

    def test_actual_receipt_rerun_and_teardown_keep_operation_identity_and_exact_hashes(self):
        workspace = self.workspace()
        manifest = materialization()
        receipt = workspace.prepare(OPERATION, 1, manifest)
        self.assertEqual(receipt['operation_id'], OPERATION)
        self.assertEqual((receipt['role'], receipt['purpose']), ('improver', 'improve_propose'))
        self.assertNotIn('trial_id', receipt)
        expected_hash = hashlib.sha256(improvement_store._json(manifest).encode()).hexdigest()
        self.assertEqual(receipt['input_hash'], expected_hash)
        self.assertEqual(workspace.validate(receipt), manifest)
        # Preparing the same attempt again returns the same receipt...
        self.assertEqual(workspace.prepare(OPERATION, 1, manifest), receipt)
        self.assertTrue(workspace.cleanup_proven(OPERATION, 1, receipt))
        self.assertFalse(Path(receipt['path']).exists())
        # ...but not once it has been torn down.
        with self.assertRaises(ValueError):
            workspace.prepare(OPERATION, 1, manifest)

    def test_solver_and_operation_share_actual_brain_lock_but_other_brain_is_independent(self):
        workspace = self.workspace()
        solver_lock = self.barrier.acquire_brain_execution(BRAIN)
        self.assertIsNotNone(solver_lock)
        try:
            self.assertIsNone(workspace.acquire_execution(BRAIN, OPERATION, 1))
            other_brain = workspace.acquire_execution('brain-2', 'operation-2', 1)
            self.assertIsNotNone(other_brain)
            workspace.release_execution(other_brain)
        finally:
            solver_lock.close()
        operation_lock = workspace.acquire_execution(BRAIN, OPERATION, 1)
        self.assertIsNotNone(operation_lock)
        try:
            self.assert_solver_blocked()
            self.assertFalse(workspace.cleanup_proven(OPERATION, 1, None))
        finally:
            workspace.release_execution(operation_lock)

    def test_teardown_without_journal_may_not_delete_unproven_owner_files(self):
        workspace = self.workspace()
        attempt_dir, _ = workspace._paths(OPERATION, 1)
        attempt_dir.mkdir(parents=True)
        owner_file = attempt_dir / 'owner.txt'
        owner_file.write_text('Unproven owner content')
        with self.assertRaisesRegex(ValueError, 'unproven'):
            workspace.cleanup_proven(OPERATION, 1, None)
        self.assertEqual(owner_file.read_text(), 'Unproven owner content')

    def test_tampered_or_alien_receipt_never_deletes_actual_workspace(self):
        workspace = self.workspace()
        receipt = workspace.prepare(OPERATION, 1, materialization())
        attempt_dir, journal = workspace._paths(OPERATION, 1)
        good_journal = journal.read_bytes()
        for field, forged in (
            ('path', str(self.root)),
            ('operation_id', 'other-op'),
            ('role', 'semantic_reviewer'),
            ('input_hash', 'f' * 64),
            ('attempt', True),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                workspace.cleanup_proven(OPERATION, 1, {**receipt, field: forged})
            self.assertTrue((attempt_dir / 'input.json').is_file())
        for corrupt in (b'not-json', b'{}', b'x' * 16385):
            journal.write_bytes(corrupt)
            with self.subTest(corrupt=corrupt[:12]), self.assertRaises(ValueError):
                workspace.cleanup_proven(OPERATION, 1, receipt)
            self.assertTrue(attempt_dir.exists())
        journal.write_bytes(good_journal)
        self.assertTrue(workspace.cleanup_proven(OPERATION, 1, receipt))

    def test_modified_input_and_cross_role_materialization_may_not_rerun(self):
        workspace = self.workspace()
        manifest = materialization()
        receipt = workspace.prepare(OPERATION, 1, manifest)
        input_file = Path(receipt['input_path'])
        input_file.chmod(0o600)
        input_file.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'input_changed'):
            workspace.validate(receipt)
        with self.assertRaises(ValueError):
            workspace.prepare(OPERATION, 1, manifest)
        self.assertTrue(workspace.cleanup_proven(OPERATION, 1, receipt))

    def start_lock_holder(self):
        bootstrap = 'import sys; sys.path.insert(0,sys.argv.pop(1)); '
        return _REAL_POPEN(
            [sys.executable, '-c', bootstrap + HOLDER_SCRIPT, str(SERVER), str(self.root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=__import__('winproc').no_window(),
        )

    def test_other_process_lifetime_blocks_teardown_and_solver_until_host_death(self):
        workspace = self.workspace()
        receipt = workspace.prepare(OPERATION, 1, materialization())
        holder = self.start_lock_holder()
        try:
            first_line = queue.Queue()
            threading.Thread(
                target=lambda: first_line.put(holder.stdout.readline().strip()), daemon=True
            ).start()
            self.assertEqual(first_line.get(timeout=20), 'held')
            # While the other process lives, its lock stops both the solver and teardown.
            self.assert_solver_blocked()
            self.assertFalse(workspace.cleanup_proven(OPERATION, 1, receipt))
            holder.kill()
            holder.communicate(timeout=10)
            # Its death frees both.
            self.assertTrue(workspace.cleanup_proven(OPERATION, 1, receipt))
            solver_lock = self.barrier.acquire_brain_execution(BRAIN)
            self.assertIsNotNone(solver_lock)
            solver_lock.close()
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.communicate(timeout=10)

    def test_owning_runner_cleans_without_releasing_brain_or_attempt_lifetime(self):
        workspace = self.workspace()
        receipt = workspace.prepare(OPERATION, 1, materialization())
        operation_lock = workspace.acquire_execution(BRAIN, OPERATION, 1)
        self.assertIsNotNone(operation_lock)
        try:
            cleanup_owned = getattr(workspace, 'cleanup_owned', None)
            self.assertTrue(
                callable(cleanup_owned), 'Owned cleanup must retain both actual lifetime locks'
            )
            # A copy of the lock tuple is not the lock itself.
            with self.assertRaises(ValueError):
                cleanup_owned(OPERATION, 1, receipt, (operation_lock[0], operation_lock[1]))
            self.assertTrue(cleanup_owned(OPERATION, 1, receipt, operation_lock))
            # Cleaning up does not hand the brain or the attempt back yet.
            self.assert_solver_blocked()
            self.assertFalse(workspace.cleanup_proven(OPERATION, 1, receipt))
        finally:
            workspace.release_execution(operation_lock)
        with self.assertRaises(ValueError):
            cleanup_owned(OPERATION, 1, receipt, operation_lock)


if __name__ == '__main__':
    unittest.main()
