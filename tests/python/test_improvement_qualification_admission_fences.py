"""Capability markers must halt work at the real owner and database boundaries.

When verify reports a capability that is not account-ready, or that belongs to the
qualification domain, admission, reservation and both runners have to refuse before
anything is spent. The seams used here are engineering-only and say nothing about
whether native execution is ready.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import subprocess
import unittest
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

# The native preflight suite reaches ``scratch`` and these four modules through this one.
import test_improvement_trial_admission as admission_fixtures
import test_improvement_operation_execution as operation_fixtures
import test_improvement_operation_runner as operation_runner_fixtures
import test_improvement_trial_runner as trial_runner_fixtures

# Markers that must be refused, and harmless ones that must not change the outcome.
REFUSED_MARKERS = (
    {'account_ready': False},
    {'domain': 'qualification'},
    {'account_ready': False, 'domain': 'qualification'},
    {'supported': False, 'account_ready': False, 'domain': 'qualification'},
)
HARMLESS_MARKERS = ({}, {'account_ready': 0, 'domain': 'ordinary'})
REFUSED_REASON = 'unsupported_configuration'
OPERATION_VERIFY = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'

# Globals the borrowed fixtures patch; scratch() checks every one is restored.
FIXTURE_PATCHED = (
    (subprocess, ('run', 'Popen')),
    (operation_fixtures.US, ('_PATH', '_EVENTS_PATH', '_TELEMETRY_ERRORS')),
    (operation_fixtures.UI, ('_EVENTS_PATH', 'DB_PATH', '_claude_dir', '_codex_dir')),
)


def _is_nested_cleanup(callback):
    owner = getattr(callback, '__self__', None)
    is_case = isinstance(owner, unittest.TestCase)
    return is_case and getattr(callback, '__func__', None) is unittest.TestCase.doCleanups


def _drain_cleanups(case):
    """Run cleanups newest first, recursing into a nested fixture's own doCleanups.

    Fixtures register only synchronous callbacks; anything async is the outer test's job.
    """
    while case._cleanups:
        callback, args, kwargs = case._cleanups.pop()
        if _is_nested_cleanup(callback):
            _drain_cleanups(callback.__self__)
        else:
            callback(*args, **kwargs)


def _fixture_chain(fixture):
    """The fixture and every fixture reachable through successive ``f`` attributes."""
    chain = []
    while isinstance(fixture, unittest.TestCase):
        chain.append(fixture)
        fixture = getattr(fixture, 'f', None)
    return chain


@contextmanager
def scratch(case_type):
    """Borrow another test class's setUp as a fixture without collecting its tests."""
    fixture = case_type()
    before = [
        (module, name, getattr(module, name)) for module, names in FIXTURE_PATCHED for name in names
    ]
    try:
        fixture.setUp()
        yield fixture
    finally:
        for level in _fixture_chain(fixture):
            _drain_cleanups(level)
            directory = getattr(level, 'directory', None)
            if directory is not None:
                level.assertFalse(Path(directory.name).exists())
        for module, name, value in before:
            fixture.assertIs(
                getattr(module, name), value, 'Scratch fixture did not restore ' + name
            )


def with_markers(adapter, markers):
    """Leave the real verify in place but lay ``markers`` over its report."""
    real_verify = adapter.verify
    adapter.verify = lambda: {**real_verify(), **markers}
    return adapter


def count_rows(store, table):
    with closing(store._conn()) as connection:
        return connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]


class AdmissionFenceTests(unittest.TestCase):
    def check_refused(self, fixture, markers):
        genuine = copy.deepcopy(fixture.verified)
        fixture.verify.return_value = {**genuine, **markers}
        with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
            fixture.admit()
        fixture.verify.assert_called_once()
        fixture.assert_no_admission()
        reported = fixture.verify.return_value['capability_hash']
        self.assertEqual(reported, genuine['capability_hash'])

    def check_admitted(self, fixture, markers):
        fixture.verify.return_value = {**fixture.verified, **markers}
        admitted = fixture.admit()
        stored = fixture.admission.trials.get(fixture.owner, admitted.trial_id)
        self.assertEqual(stored['status'], 'reserved')
        for table in ('improvement_qualification', 'improvement_trials', 'agent_calls'):
            self.assertEqual(fixture.count(table), 1, table)
        self.assertEqual(fixture.count('improvement_qualification_claims'), 2)
        with closing(fixture.store._conn()) as connection:
            call = connection.execute('SELECT status,engine_at FROM agent_calls').fetchone()
        self.assertEqual(tuple(call), ('reserved', None))

    def test_marked_capabilities_reserve_no_qualification_trial_or_call(self):
        for markers in REFUSED_MARKERS:
            with (
                self.subTest(markers=markers),
                scratch(admission_fixtures.AdmissionTests) as fixture,
            ):
                self.check_refused(fixture, markers)

    def test_ordinary_capabilities_keep_genuine_owner_admission(self):
        for markers in HARMLESS_MARKERS:
            with (
                self.subTest(markers=markers),
                scratch(admission_fixtures.AdmissionTests) as fixture,
            ):
                self.check_admitted(fixture, markers)


class OperationReservationFenceTests(unittest.TestCase):
    def reported_capability(self, markers):
        report = {'supported': True, 'capability_hash': 'c' * 64}
        report.update(markers)
        return patch(OPERATION_VERIFY, return_value=report)

    def reserve(self, fixture, execution, event_key):
        operation_id = fixture.operation['operation_id']
        return execution.reserve(
            fixture.owner, operation_id, expected_generation=1, event_key=event_key
        )

    def check_refused(self, fixture, markers):
        execution = fixture.execution()
        with self.reported_capability(markers) as verify:
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                self.reserve(fixture, execution, 'qualification-fence-reserve')
        verify.assert_called_once()
        waiting = execution.get(fixture.owner, fixture.operation['operation_id'])
        self.assertEqual((waiting['status'], waiting['attempts']), ('pending', []))
        for table in ('agent_calls', 'improvement_operation_attempts'):
            self.assertEqual(count_rows(fixture.store, table), 0)

    def check_reserved(self, fixture, markers):
        execution = fixture.execution()
        with self.reported_capability(markers):
            reserved = self.reserve(fixture, execution, 'ordinary-fence-control')
        self.assertEqual((reserved['status'], len(reserved['attempts'])), ('reserved', 1))
        call = execution.ledger.get(reserved['attempts'][0]['call_id'])
        self.assertEqual((call['status'], call['engine_at']), ('reserved', None))

    def test_marked_capabilities_leave_genuine_operation_waiting_without_call(self):
        for markers in REFUSED_MARKERS:
            with (
                self.subTest(markers=markers),
                scratch(operation_fixtures.OperationExecutionTests) as fixture,
            ):
                self.check_refused(fixture, markers)

    def test_ordinary_capabilities_keep_genuine_operation_reservation(self):
        for markers in HARMLESS_MARKERS:
            with (
                self.subTest(markers=markers),
                scratch(operation_fixtures.OperationExecutionTests) as fixture,
            ):
                self.check_reserved(fixture, markers)


class BrainReleaseMixin:
    def assert_brain_released(self, barrier, brain_id):
        lifetime = barrier.acquire_brain_execution(brain_id)
        self.assertIsNotNone(lifetime, 'Runner retained the brain execution lifetime')
        lifetime.close()

    def assert_refunded_unsupported(self, result, call):
        self.assertEqual(result['status'], 'not_run')
        self.assertEqual(result['attempts'][0]['failure_reason'], REFUSED_REASON)
        self.assertEqual((call['status'], call['engine_at']), ('refunded', None))

    def assert_settled_ok(self, result, call):
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(call['status'], 'ok')
        self.assertIsNotNone(call['engine_at'])


def _spy(target, name):
    return patch.object(target, name, wraps=getattr(target, name))


class TrialRunnerFenceTests(BrainReleaseMixin, unittest.IsolatedAsyncioTestCase):
    async def run_with_markers(self, markers, *, refused):
        with scratch(trial_runner_fixtures.TrialRunnerTests) as fixture:
            # The synthetic adapter keeps its real packet, start and cleanup flow; only the
            # capability it reports is changed.
            def marked_factory(*args, **kwargs):
                return with_markers(fixture.factory(*args, **kwargs), markers)

            runner = fixture.runner(adapter_factory=marked_factory)
            trials = fixture.f.trials
            with (
                _spy(runner, 'context_loader') as load_context,
                _spy(trials, 'materialize') as materialize,
                _spy(trials, 'start_engine') as start_engine,
            ):
                result = await runner.run(fixture.f.owner, fixture.trial['trial_id'])
            call = fixture.call()
            self.assertEqual(len(fixture.adapters), 1)
            spies = (load_context, materialize, start_engine)
            if refused:
                self.assert_refunded_unsupported(result, call)
                self.assertEqual(fixture.recorders, [])
                self.assertNotIn('execute', fixture.log)
                for spy in spies:
                    spy.assert_not_called()
            else:
                self.assert_settled_ok(result, call)
                for spy in spies:
                    spy.assert_called_once()
                self.assertTrue(fixture.closed.is_set())
                log = fixture.log
                self.assertLess(log.index('recorder-created'), log.index('ack'))
            self.assertEqual(len(fixture.f.ledger.rows()), 1)
            self.assert_brain_released(trials.workspace, fixture.f.owner.brain_id)

    async def test_marked_capabilities_refund_claim_before_context_materialization_or_query(self):
        for markers in REFUSED_MARKERS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=True)

    async def test_ordinary_capabilities_keep_genuine_trial_start_and_settlement(self):
        for markers in HARMLESS_MARKERS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=False)


class OperationRunnerFenceTests(BrainReleaseMixin, unittest.IsolatedAsyncioTestCase):
    async def run_with_markers(self, markers, *, refused):
        with scratch(operation_runner_fixtures.OperationRunnerTests) as fixture:
            runner = fixture.runner()
            real_factory = runner.adapter_factory
            adapters = []

            def marked_factory(*args, **kwargs):
                adapter = with_markers(real_factory(*args, **kwargs), markers)
                adapters.append(adapter)
                return adapter

            runner.adapter_factory = marked_factory
            execution = fixture.execution
            with (
                _spy(execution, 'materialize') as materialize,
                _spy(execution, 'start_engine') as start,
                _spy(runner, 'recorder_factory') as make_recorder,
            ):
                result = await runner.run(fixture.owner, fixture.row['operation_id'])
            call = execution.ledger.get(result['attempts'][0]['call_id'])
            self.assertEqual(len(adapters), 1)
            if refused:
                self.assert_refunded_unsupported(result, call)
                self.assertEqual(getattr(fixture, 'native_queries', 0), 0)
                self.assertFalse(fixture.acked.is_set())
                for spy in (materialize, start, make_recorder):
                    spy.assert_not_called()
            else:
                self.assert_settled_ok(result, call)
                self.assertEqual(fixture.native_queries, 1)
                self.assertTrue(fixture.closed.is_set())
                # Materialized once for the claim and once again when the worker starts.
                self.assertEqual(materialize.call_count, 2)
                start.assert_called_once()
                make_recorder.assert_called_once()
            self.assertFalse(fixture.path().exists())
            self.assert_brain_released(execution.workspace.brain_barrier, fixture.owner.brain_id)

    async def test_marked_capabilities_refund_claim_before_materialization_or_query(self):
        for markers in REFUSED_MARKERS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=True)

    async def test_ordinary_capabilities_keep_genuine_worker_start_and_settlement(self):
        for markers in HARMLESS_MARKERS:
            with self.subTest(markers=markers):
                await self.run_with_markers(markers, refused=False)


if __name__ == '__main__':
    unittest.main()
