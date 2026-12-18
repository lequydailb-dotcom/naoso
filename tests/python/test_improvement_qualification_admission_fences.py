"""Capability markers stop work at the real owner and database boundaries.

A verify result marked as not account-ready, or as belonging to the qualification domain, must
block admission, reservation and both runners before anything is spent. These are engineering
seams only; nothing here shows that native execution is ready.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import subprocess
import unittest
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

# The native preflight tests reach `scratch` and these four fixture modules by name.
import test_improvement_trial_admission as admission_fixtures
import test_improvement_operation_execution as operation_fixtures
import test_improvement_operation_runner as operation_runner_fixtures
import test_improvement_trial_runner as trial_runner_fixtures

# Capability markers that must be refused, and ordinary ones that must change nothing.
REFUSALS = (
    {'account_ready': False},
    {'domain': 'qualification'},
    {'account_ready': False, 'domain': 'qualification'},
    {'supported': False, 'account_ready': False, 'domain': 'qualification'},
)
CONTROLS = ({}, {'account_ready': 0, 'domain': 'ordinary'})

OPERATION_VERIFY = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'

# Module attributes the borrowed fixtures patch; each must be back in place afterwards.
PATCHED_BY_FIXTURES = (
    (subprocess, ('run', 'Popen')),
    (operation_fixtures.US, ('_PATH', '_EVENTS_PATH', '_TELEMETRY_ERRORS')),
    (operation_fixtures.UI, ('_EVENTS_PATH', 'DB_PATH', '_claude_dir', '_codex_dir')),
)


def _run_cleanups(case):
    # Pop in LIFO order like unittest does, but descend into a nested fixture's own doCleanups
    # in place. The fixtures only register synchronous callbacks; async runs belong to the
    # outer test.
    while case._cleanups:
        callback, args, kwargs = case._cleanups.pop()
        bound_to = getattr(callback, '__self__', None)
        nested = isinstance(bound_to, unittest.TestCase) and (
            getattr(callback, '__func__', None) is unittest.TestCase.doCleanups
        )
        if nested:
            _run_cleanups(bound_to)
        else:
            callback(*args, **kwargs)


@contextmanager
def scratch(case_type):
    """Run another test class's setUp as a fixture, without collecting its tests here."""
    fixture = case_type()
    saved = [
        (module, name, getattr(module, name))
        for module, names in PATCHED_BY_FIXTURES
        for name in names
    ]
    try:
        fixture.setUp()
        yield fixture
    finally:
        # Fixtures nest through their `f` attribute; clean each level and check its temp dir.
        levels, level = [], fixture
        while isinstance(level, unittest.TestCase):
            levels.append(level)
            level = getattr(level, 'f', None)
        for level in levels:
            _run_cleanups(level)
            temp_dir = getattr(level, 'directory', None)
            if temp_dir is not None:
                level.assertFalse(Path(temp_dir.name).exists())
        for module, name, original in saved:
            fixture.assertIs(
                getattr(module, name), original, 'Scratch fixture did not restore ' + name
            )


def with_markers(adapter, markers):
    """Keep the adapter's real verify, but overlay `markers` on what it reports."""
    real_verify = adapter.verify
    adapter.verify = lambda: {**real_verify(), **markers}
    return adapter


def count_rows(store, table):
    with closing(store._conn()) as conn:
        return conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]


class AdmissionFenceTests(unittest.TestCase):
    def test_marked_capabilities_reserve_no_qualification_trial_or_call(self):
        for markers in REFUSALS:
            with (
                self.subTest(markers=markers),
                scratch(admission_fixtures.AdmissionTests) as fixture,
            ):
                verified = copy.deepcopy(fixture.verified)
                fixture.verify.return_value = {**verified, **markers}
                with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
                    fixture.admit()
                fixture.verify.assert_called_once()
                fixture.assert_no_admission()
                self.assertEqual(
                    fixture.verify.return_value['capability_hash'], verified['capability_hash']
                )

    def test_ordinary_capabilities_keep_genuine_owner_admission(self):
        for markers in CONTROLS:
            with (
                self.subTest(markers=markers),
                scratch(admission_fixtures.AdmissionTests) as fixture,
            ):
                fixture.verify.return_value = {**fixture.verified, **markers}
                admitted = fixture.admit()
                trial = fixture.admission.trials.get(fixture.owner, admitted.trial_id)
                self.assertEqual(trial['status'], 'reserved')
                for table in ('improvement_qualification', 'improvement_trials', 'agent_calls'):
                    self.assertEqual(fixture.count(table), 1, table)
                self.assertEqual(fixture.count('improvement_qualification_claims'), 2)
                with closing(fixture.store._conn()) as conn:
                    call = conn.execute('SELECT status,engine_at FROM agent_calls').fetchone()
                self.assertEqual(tuple(call), ('reserved', None))


class OperationReservationFenceTests(unittest.TestCase):
    def reported_capability(self, markers):
        capability = {'supported': True, 'capability_hash': 'c' * 64, **markers}
        return patch(OPERATION_VERIFY, return_value=capability)

    def reserve(self, fixture, execution, event_key):
        return execution.reserve(
            fixture.owner,
            fixture.operation['operation_id'],
            expected_generation=1,
            event_key=event_key,
        )

    def test_marked_capabilities_leave_genuine_operation_waiting_without_call(self):
        for markers in REFUSALS:
            with (
                self.subTest(markers=markers),
                scratch(operation_fixtures.OperationExecutionTests) as fixture,
            ):
                execution = fixture.execution()
                with self.reported_capability(markers) as verify:
                    with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                        self.reserve(fixture, execution, 'qualification-fence-reserve')
                verify.assert_called_once()
                operation = execution.get(fixture.owner, fixture.operation['operation_id'])
                self.assertEqual((operation['status'], operation['attempts']), ('pending', []))
                self.assertEqual(count_rows(fixture.store, 'agent_calls'), 0)
                self.assertEqual(count_rows(fixture.store, 'improvement_operation_attempts'), 0)

    def test_ordinary_capabilities_keep_genuine_operation_reservation(self):
        for markers in CONTROLS:
            with (
                self.subTest(markers=markers),
                scratch(operation_fixtures.OperationExecutionTests) as fixture,
            ):
                execution = fixture.execution()
                with self.reported_capability(markers):
                    operation = self.reserve(fixture, execution, 'ordinary-fence-control')
                self.assertEqual((operation['status'], len(operation['attempts'])), ('reserved', 1))
                call = execution.ledger.get(operation['attempts'][0]['call_id'])
                self.assertEqual((call['status'], call['engine_at']), ('reserved', None))


class BrainReleaseMixin:
    def assert_brain_released(self, barrier, brain_id):
        lock = barrier.acquire_brain_execution(brain_id)
        self.assertIsNotNone(lock, 'Runner retained the brain execution lifetime')
        lock.close()


class TrialRunnerFenceTests(BrainReleaseMixin, unittest.IsolatedAsyncioTestCase):
    async def run_with_markers(self, markers, *, refused):
        with scratch(trial_runner_fixtures.TrialRunnerTests) as fixture:
            # The existing synthetic adapter keeps its real packet, start and cleanup flow;
            # the only seam is the capability result it reports.
            def marked_factory(*args, **kwargs):
                return with_markers(fixture.factory(*args, **kwargs), markers)

            runner = fixture.runner(adapter_factory=marked_factory)
            trials = fixture.f.trials
            with (
                patch.object(runner, 'context_loader', wraps=runner.context_loader) as load_context,
                patch.object(trials, 'materialize', wraps=trials.materialize) as materialize,
                patch.object(trials, 'start_engine', wraps=trials.start_engine) as start_engine,
            ):
                result = await runner.run(fixture.f.owner, fixture.trial['trial_id'])
            call = fixture.call()
            self.assertEqual(len(fixture.adapters), 1)
            if refused:
                self.assertEqual(result['status'], 'not_run')
                self.assertEqual(
                    result['attempts'][0]['failure_reason'], 'unsupported_configuration'
                )
                self.assertEqual((call['status'], call['engine_at']), ('refunded', None))
                self.assertEqual(fixture.recorders, [])
                self.assertNotIn('execute', fixture.log)
                load_context.assert_not_called()
                materialize.assert_not_called()
                start_engine.assert_not_called()
            else:
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(call['status'], 'ok')
                self.assertIsNotNone(call['engine_at'])
                load_context.assert_called_once()
                materialize.assert_called_once()
                start_engine.assert_called_once()
                self.assertTrue(fixture.closed.is_set())
                self.assertLess(fixture.log.index('recorder-created'), fixture.log.index('ack'))
            self.assertEqual(len(fixture.f.ledger.rows()), 1)
            self.assert_brain_released(trials.workspace, fixture.f.owner.brain_id)

    async def test_marked_capabilities_refund_claim_before_context_materialization_or_query(self):
        for markers in REFUSALS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=True)

    async def test_ordinary_capabilities_keep_genuine_trial_start_and_settlement(self):
        for markers in CONTROLS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=False)


class OperationRunnerFenceTests(BrainReleaseMixin, unittest.IsolatedAsyncioTestCase):
    async def run_with_markers(self, markers, *, refused):
        with scratch(operation_runner_fixtures.OperationRunnerTests) as fixture:
            runner = fixture.runner()
            real_factory = runner.adapter_factory
            built = []

            def marked_factory(*args, **kwargs):
                adapter = with_markers(real_factory(*args, **kwargs), markers)
                built.append(adapter)
                return adapter

            runner.adapter_factory = marked_factory
            execution = fixture.execution
            with (
                patch.object(execution, 'materialize', wraps=execution.materialize) as materialize,
                patch.object(execution, 'start_engine', wraps=execution.start_engine) as start,
                patch.object(
                    runner, 'recorder_factory', wraps=runner.recorder_factory
                ) as make_recorder,
            ):
                result = await runner.run(fixture.owner, fixture.row['operation_id'])
            call = execution.ledger.get(result['attempts'][0]['call_id'])
            self.assertEqual(len(built), 1)
            if refused:
                self.assertEqual(result['status'], 'not_run')
                self.assertEqual(
                    result['attempts'][0]['failure_reason'], 'unsupported_configuration'
                )
                self.assertEqual((call['status'], call['engine_at']), ('refunded', None))
                self.assertEqual(getattr(fixture, 'native_queries', 0), 0)
                self.assertFalse(fixture.acked.is_set())
                materialize.assert_not_called()
                start.assert_not_called()
                make_recorder.assert_not_called()
            else:
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(call['status'], 'ok')
                self.assertIsNotNone(call['engine_at'])
                self.assertEqual(fixture.native_queries, 1)
                self.assertTrue(fixture.closed.is_set())
                self.assertEqual(materialize.call_count, 2)
                start.assert_called_once()
                make_recorder.assert_called_once()
            self.assertFalse(fixture.path().exists())
            self.assert_brain_released(execution.workspace.brain_barrier, fixture.owner.brain_id)

    async def test_marked_capabilities_refund_claim_before_materialization_or_query(self):
        for markers in REFUSALS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=True)

    async def test_ordinary_capabilities_keep_genuine_worker_start_and_settlement(self):
        for markers in CONTROLS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=False)


if __name__ == '__main__':
    unittest.main()
