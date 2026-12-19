"""Folders and locks for one operation attempt (improver or reviewer work).

Each attempt gets a private folder plus a receipt that proves what was written there. The
attempt also holds the brain-wide lock the solver uses, so an operation and a solver Trial can
never run on the same brain together. Several other test files reuse `OperationWorkspaceTests`
and `materialization()` from here as a ready-made sandbox.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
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
import winproc
from improvement_sandbox import TrialWorkspace
from test_improvement_experiment_execution import _REAL_POPEN
from test_improvement_experiment_execution import _REAL_RUN
from test_improvement_experiment_execution import _acl_only

OPERATION = 'operation-1'
BRAIN = 'brain-1'

# Source for a helper child process. It puts the server folder on its path, grabs the
# operation lock for brain-1 / operation-1 attempt 1, prints "held" and then blocks on stdin,
# so the lock lives exactly as long as that process.
LOCK_HOLDER_SOURCE = '\n'.join(
    (
        'import sys',
        'sys.path.insert(0, sys.argv.pop(1))',
        'from pathlib import Path',
        'from improvement_sandbox import TrialWorkspace',
        'from improvement_operation_workspace import OperationWorkspace',
        'base = Path(sys.argv[1])',
        "solver_side = TrialWorkspace(base / 'trials')",
        "area = OperationWorkspace(base / 'operations', brain_barrier=solver_side)",
        "lock = area.acquire_execution('brain-1', 'operation-1', 1)",
        'assert lock is not None',
        "print('held', flush=True)",
        'sys.stdin.readline()',
    )
)

# Journal contents that are broken in different ways: not JSON, empty JSON, and oversized.
BROKEN_JOURNALS = (b'not-json', b'{}', b'x' * 16385)


def materialization():
    """Return a valid materialization for the improver's propose step on brain-1."""
    payload = dict(
        task='Return bounded proposal JSON from supplied authorized tuning evidence.',
        evidence=[dict(ref='tuning-result-1', summary='A synthetic row was omitted.')],
    )
    propose_request = dict(
        version=1,
        experiment_id='experiment-1',
        context_id='context-1',
        definition_hash='b' * 64,
        kind='propose',
        role='improver',
        purpose='improve_propose',
        candidate_id=None,
        parent_id=None,
        input_hash=improvement_store._hash(payload),
    )
    return dict(
        version=1,
        brain_id=BRAIN,
        operation_id=OPERATION,
        engine_config_hash='a' * 64,
        request=propose_request,
        data=payload,
        learning_origin='compose',
    )


def _guard_subprocess(target, original):
    """Patch `target` so that only the workspace ACL tools (whoami, icacls) really run."""

    def gated(*args, **kwargs):
        return _acl_only(original, *args, **kwargs)

    return patch(target, side_effect=gated)


def _first_line_within(stream, seconds):
    """Read one stripped line from `stream` on a side thread, waiting at most `seconds`."""
    lines = queue.Queue()

    def pump():
        lines.put(stream.readline().strip())

    threading.Thread(target=pump, daemon=True).start()
    return lines.get(timeout=seconds)


def _stop(process):
    process.kill()
    process.communicate(timeout=10)


class OperationWorkspaceTests(unittest.TestCase):
    def setUp(self):
        # `directory`, `root`, `barrier` and `workspace()` are read by other test files.
        self.directory = tempfile.TemporaryDirectory(prefix='operation-workspace-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        guards = ExitStack()
        self.addCleanup(guards.close)
        for target, original in (('subprocess.run', _REAL_RUN), ('subprocess.Popen', _REAL_POPEN)):
            guards.enter_context(_guard_subprocess(target, original))
        self.barrier = TrialWorkspace(self.root / 'trials')

    def workspace(self):
        spec = importlib.util.find_spec('improvement_operation_workspace')
        self.assertIsNotNone(spec, 'Actual operation workspace is absent')
        from improvement_operation_workspace import OperationWorkspace

        return OperationWorkspace(self.root / 'operations', brain_barrier=self.barrier)

    def _prepared(self, manifest=None):
        """A fresh workspace plus the receipt for attempt 1 of OPERATION."""
        area = self.workspace()
        return area, area.prepare(OPERATION, 1, manifest or materialization())

    def _expect_solver_locked_out(self):
        self.assertIsNone(self.barrier.acquire_brain_execution(BRAIN))

    def _spawn_lock_holder(self):
        command = [sys.executable, '-c', LOCK_HOLDER_SOURCE, str(SERVER), str(self.root)]
        return _REAL_POPEN(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=winproc.no_window(),
        )

    def test_closed_materialization_refuses_trial_fields_and_swapped_input(self):
        check = getattr(operation_protocol, 'operation_materialization', None)
        self.assertTrue(callable(check), 'Closed operation materialization is absent')
        good = materialization()
        self.assertEqual(check(good), good)
        tampered = (
            {'trial_id': 'fake-trial'},
            {'learning_origin': 'production'},
            {'data': {'task': 'Unbound replacement input'}},
            {'native_ready': True},
        )
        for overlay in tampered:
            with self.subTest(changes=overlay), self.assertRaises(ValueError):
                check(dict(good, **overlay))

    def test_receipt_carries_identity_and_hash_and_dies_with_teardown(self):
        manifest = materialization()
        area, receipt = self._prepared(manifest)
        self.assertEqual(receipt['operation_id'], OPERATION)
        self.assertEqual((receipt['role'], receipt['purpose']), ('improver', 'improve_propose'))
        self.assertNotIn('trial_id', receipt)
        digest = hashlib.sha256(improvement_store._json(manifest).encode()).hexdigest()
        self.assertEqual(receipt['input_hash'], digest)
        self.assertEqual(area.validate(receipt), manifest)
        # Re-preparing a live attempt is idempotent ...
        self.assertEqual(area.prepare(OPERATION, 1, manifest), receipt)
        self.assertTrue(area.cleanup_proven(OPERATION, 1, receipt))
        self.assertFalse(Path(receipt['path']).exists())
        # ... while a torn-down attempt cannot be brought back.
        with self.assertRaises(ValueError):
            area.prepare(OPERATION, 1, manifest)

    def test_brain_lock_is_shared_with_solver_but_scoped_per_brain(self):
        area = self.workspace()
        solver_hold = self.barrier.acquire_brain_execution(BRAIN)
        self.assertIsNotNone(solver_hold)
        try:
            self.assertIsNone(area.acquire_execution(BRAIN, OPERATION, 1))
            elsewhere = area.acquire_execution('brain-2', 'operation-2', 1)
            self.assertIsNotNone(elsewhere)
            area.release_execution(elsewhere)
        finally:
            solver_hold.close()

        held = area.acquire_execution(BRAIN, OPERATION, 1)
        self.assertIsNotNone(held)
        try:
            self._expect_solver_locked_out()
            self.assertFalse(area.cleanup_proven(OPERATION, 1, None))
        finally:
            area.release_execution(held)

    def test_folder_without_journal_is_left_alone(self):
        area = self.workspace()
        folder, _ = area._paths(OPERATION, 1)
        folder.mkdir(parents=True)
        stray = folder / 'owner.txt'
        stray.write_text('Unproven owner content')
        with self.assertRaisesRegex(ValueError, 'unproven'):
            area.cleanup_proven(OPERATION, 1, None)
        self.assertEqual(stray.read_text(), 'Unproven owner content')

    def test_forged_receipt_or_broken_journal_blocks_teardown(self):
        area, receipt = self._prepared()
        folder, journal = area._paths(OPERATION, 1)
        intact = journal.read_bytes()

        # One forged field at a time; pointing `path` at the sandbox root is the nastiest.
        swaps = {
            'path': str(self.root),
            'operation_id': 'other-op',
            'role': 'semantic_reviewer',
            'input_hash': 'f' * 64,
            'attempt': True,
        }
        for field, value in swaps.items():
            forged = dict(receipt)
            forged[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                area.cleanup_proven(OPERATION, 1, forged)
            self.assertTrue((folder / 'input.json').is_file())

        for broken in BROKEN_JOURNALS:
            journal.write_bytes(broken)
            with self.subTest(corrupt=broken[:12]), self.assertRaises(ValueError):
                area.cleanup_proven(OPERATION, 1, receipt)
            self.assertTrue(folder.exists())

        journal.write_bytes(intact)
        self.assertTrue(area.cleanup_proven(OPERATION, 1, receipt))

    def test_edited_input_file_stops_validate_and_rerun(self):
        manifest = materialization()
        area, receipt = self._prepared(manifest)
        written = Path(receipt['input_path'])
        written.chmod(0o600)
        written.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'input_changed'):
            area.validate(receipt)
        with self.assertRaises(ValueError):
            area.prepare(OPERATION, 1, manifest)
        self.assertTrue(area.cleanup_proven(OPERATION, 1, receipt))

    def test_lock_in_another_process_holds_until_that_process_dies(self):
        area, receipt = self._prepared()
        holder = self._spawn_lock_holder()
        try:
            self.assertEqual(_first_line_within(holder.stdout, 20), 'held')
            # The child is alive: neither the solver nor a teardown may proceed.
            self._expect_solver_locked_out()
            self.assertFalse(area.cleanup_proven(OPERATION, 1, receipt))
            _stop(holder)
            # The child is gone: teardown succeeds and the solver can lock again.
            self.assertTrue(area.cleanup_proven(OPERATION, 1, receipt))
            solver_hold = self.barrier.acquire_brain_execution(BRAIN)
            self.assertIsNotNone(solver_hold)
            solver_hold.close()
        finally:
            if holder.poll() is None:
                _stop(holder)

    def test_owner_cleanup_keeps_both_locks_until_release(self):
        area, receipt = self._prepared()
        held = area.acquire_execution(BRAIN, OPERATION, 1)
        self.assertIsNotNone(held)
        try:
            owned_cleanup = getattr(area, 'cleanup_owned', None)
            self.assertTrue(
                callable(owned_cleanup), 'Owned cleanup must retain both actual lifetime locks'
            )
            # Passing a rebuilt tuple instead of the real handle is refused.
            with self.assertRaises(ValueError):
                owned_cleanup(OPERATION, 1, receipt, (held[0], held[1]))
            self.assertTrue(owned_cleanup(OPERATION, 1, receipt, held))
            # The files are gone, yet brain and attempt stay locked until release.
            self._expect_solver_locked_out()
            self.assertFalse(area.cleanup_proven(OPERATION, 1, receipt))
        finally:
            area.release_execution(held)
        with self.assertRaises(ValueError):
            owned_cleanup(OPERATION, 1, receipt, held)


if __name__ == '__main__':
    unittest.main()
