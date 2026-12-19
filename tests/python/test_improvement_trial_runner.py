"""Drive the host TrialRunner with a fake async adapter over real trial storage.

No native binary and no model is ever called. The fake adapter streams the same
packet protocol a real worker would, and the fixture records every step in
``self.log`` so the tests can check the ordering.

Several other test files reuse ``TrialRunnerTests`` as a fixture (some bind its
methods one by one onto their own class), so its helper methods and attribute
names are a shared contract: helpers they need live at module level instead of
as new methods.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import threading
import time
import unittest
from unittest.mock import patch

import test_improvement_trials as fixtures
import improvement_store as IM
import turn_context

if importlib.util.find_spec('improvement_trial_runner'):
    import improvement_trial_runner as runner_module
else:
    runner_module = None

CAPABILITY = 'd' * 64
ARTIFACT_TEXT = '{"value":"synthetic"}\r\n'
RECEIPT = {'label': 'synthetic'}
GUARDED_REQUEST_KEYS = ('baseline_context_hash', 'target_generations')
GUARDED_PIN_KEYS = ('scope_hash', 'grant_hash', 'engine_config_hash')
PACKET_IDENTITY_KEYS = ('trial_id', 'attempt', 'input_hash')
SYNTHETIC_USAGE = {
    'label': 'synthetic',
    'coverage': {'status': 'partial'},
    'requests': None,
}


def engine_events(model):
    """The four engine events one successful synthetic run reports, in order."""
    observation = {
        'type': 'observation',
        'model': model,
        'message_id': 'synthetic-request',
        'session_id': 'synthetic-session',
        'usage': {'input_tokens': 3, 'output_tokens': 2},
    }
    artifact = {
        'type': 'artifact',
        'content': ARTIFACT_TEXT,
        'hash': fixtures.fixtures.digest(ARTIFACT_TEXT),
    }
    receipt = {'type': 'installation_receipt', 'receipt': RECEIPT, 'hash': IM._hash(RECEIPT)}
    terminal = {
        'type': 'terminal',
        'subtype': 'success',
        'is_error': False,
        'artifact_status': 'observed',
    }
    return [observation, artifact, receipt, terminal]


def packet_maker(workspace):
    """Return a builder for worker packets stamped with this workspace identity."""
    identity = {key: workspace[key] for key in PACKET_IDENTITY_KEYS}

    def make(sequence, kind, **fields):
        return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

    return make


def gated(original, entered, release, timeout, message, *, call_first=False):
    """Wrap ``original`` so it signals ``entered`` and parks until ``release``.

    With ``call_first`` the real call runs before parking, so its effect is
    already committed while the caller is blocked.
    """

    def wrapper(*args, **kwargs):
        if call_first:
            result = original(*args, **kwargs)
        entered.set()
        if not release.wait(timeout):
            raise RuntimeError(message)
        return result if call_first else original(*args, **kwargs)

    return wrapper


async def cancel_twice(task, pause=0.05):
    """Cancel, let the runner react, then cancel again to prove it still holds on."""
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(pause)


async def release_and_settle(task, release):
    """Open the barrier and let the task finish however it ends."""
    release.set()
    await asyncio.gather(task, return_exceptions=True)


def fast_heartbeat():
    """Shrink the runner heartbeat so guard and policy changes are noticed within the test."""
    return patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.01)


class TrialRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(runner_module, 'Host trial runner is not implemented')
        self.f = fixtures.TrialStoreTests()
        self.f.setUp()
        self.trial = self.f.reserve()
        # What the fake adapter did, plus every adapter and recorder created.
        self.log = []
        self.adapters = []
        self.recorders = []
        # Switches the tests flip to steer the fake run.
        self.revoked = False
        self.supported = True
        self.hang = False
        self.cleanup_failure = False
        self.before_callback = None
        self.after_ack = None
        self.after_cleanup = None
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.usage_patch = patch('improvement_usage.trial_usage', return_value=SYNTHETIC_USAGE)
        self.usage_patch.start()
        self.addCleanup(self.usage_patch.stop)

    def guard(self, principal, request):
        """Host live guard: echo the pinned hashes, or a changed grant once revoked."""
        self.assertEqual(principal, self.f.owner)
        pins = request['pins']
        snapshot = {key: request[key] for key in GUARDED_REQUEST_KEYS}
        for key in GUARDED_PIN_KEYS:
            snapshot[key] = pins[key]
        if self.revoked:
            return {**snapshot, 'grant_hash': 'f' * 64}
        return copy.deepcopy(snapshot)

    def factory(self, pin, *, workspace_root, before_engine_start):
        owner_test = self

        class FakeAdapter:
            def verify(self):
                owner_test.log.append('verify')
                return {'supported': owner_test.supported, 'capability_hash': CAPABILITY}

            async def execute(self, request, workspace):
                owner_test.log.append('execute')
                packet = packet_maker(workspace)
                try:
                    yield packet(1, 'worker_ready', capability_hash=CAPABILITY)
                    if owner_test.before_callback:
                        owner_test.before_callback()
                    await before_engine_start()
                    owner_test.log.append('ack')
                    owner_test.acked.set()
                    if owner_test.after_ack:
                        await owner_test.after_ack()
                    yield packet(2, 'engine_start_requested')
                    for sequence, event in enumerate(engine_events(pin['model']), start=3):
                        yield packet(sequence, 'engine_event', event=event)
                        # Stall right after the first engine event when asked to.
                        if owner_test.hang and sequence == 3:
                            await asyncio.Event().wait()
                    yield packet(7, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    await asyncio.sleep(0)
                    owner_test.log.append('closed')
                    owner_test.closed.set()
                    if owner_test.after_cleanup:
                        owner_test.after_cleanup()
                    if owner_test.cleanup_failure:
                        raise RuntimeError('synthetic cleanup failure')

        adapter = FakeAdapter()
        self.adapters.append(adapter)
        self.assertEqual(pin, self.f.request['engine_config'])
        self.assertEqual(workspace_root, self.f.trials.workspace.root)
        return adapter

    def recorder(self, ledger, call_id, execution, *, brain_id, provider, model):
        owner_test = self
        ledger_call = ledger.get(call_id)
        self.assertIsNotNone(ledger_call['engine_at'])
        self.assertEqual(ledger_call['status'], 'running')
        self.assertEqual(
            (brain_id, provider, model), (self.f.owner.brain_id, 'anthropic-cli', 'claude-opus-5-5')
        )
        self.assertEqual(execution['trial_id'], self.trial['trial_id'])
        self.assertEqual(execution['attempt'], 1)
        self.assertIsNotNone(
            turn_context.execution_metadata(execution),
            'Recorder identity must use the host canonical schema',
        )
        self.log.append('recorder-created')

        class FakeRecorder:
            def __init__(self):
                self.observed = []
                self.finished = []

            def observe(self, event, *, sequence):
                owner_test.log.append('observe:' + str(sequence))
                # Usage must only be reported after the event is durably stored.
                if not getattr(owner_test, 'allow_unpersisted_usage', False):
                    stored = owner_test.f.trials.read_observation(
                        owner_test.f.owner, owner_test.trial['trial_id'], 1, sequence
                    )
                    owner_test.assertEqual(stored['event'], event)
                self.observed.append((sequence, event))

            def finish(self, status):
                owner_test.log.append('usage-finish:' + status)
                self.finished.append(status)

        usage = FakeRecorder()
        self.recorders.append(usage)
        return usage

    def runner(self, **changes):
        dependencies = dict(
            context_loader=lambda principal, request: copy.deepcopy(self.f.context),
            live_guard=self.guard,
            adapter_factory=self.factory,
            recorder_factory=self.recorder,
            checker_registry={},
        )
        dependencies.update(changes)
        return runner_module.TrialRunner(self.f.trials, **dependencies)

    async def run_trial(self, **changes):
        return await self.runner(**changes).run(self.f.owner, self.trial['trial_id'])

    def call(self):
        first_attempt = self.trial['attempts'][0]
        return self.f.ledger.get(first_attempt['call_id'])

    def call_status(self):
        return self.call()['status']

    def trial_status(self):
        return self.f.trials.get(self.f.owner, self.trial['trial_id'])['status']

    async def start_hanging_run(self):
        """Start a run whose engine never finishes and return once the start is acknowledged."""
        self.hang = True
        running = asyncio.create_task(self.run_trial())
        await asyncio.wait_for(self.acked.wait(), 5)
        return running

    async def test_verify_cancelled_twice_still_holds_the_brain_until_its_thread_ends(self):
        entered = threading.Event()
        release = threading.Event()
        build_adapter = self.factory

        def slow_verify_factory(*args, **kwargs):
            adapter = build_adapter(*args, **kwargs)
            adapter.verify = gated(
                adapter.verify, entered, release, 15, 'synthetic verification barrier expired'
            )
            return adapter

        task = asyncio.create_task(self.run_trial(adapter_factory=slow_verify_factory))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 15))
            task.cancel()
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.wait((task,), timeout=1)
            self.assertFalse(task.done(), 'verification escaped its owned execution')
            competitor = self.f.trials.workspace.acquire_brain_execution(self.f.owner.brain_id)
            try:
                self.assertIsNone(competitor, 'verification released its brain lifetime early')
            finally:
                if competitor is not None:
                    competitor.close()
        finally:
            await release_and_settle(task, release)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn('execute', self.log)
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'refunded')

    async def test_happy_path_order_recorder_before_ack_and_close_before_stage(self):
        real_stage = self.f.trials.stage_evaluation

        def stage_after_close(*args, **kwargs):
            self.assertTrue(self.closed.is_set())
            self.log.append('stage')
            return real_stage(*args, **kwargs)

        with patch.object(self.f.trials, 'stage_evaluation', side_effect=stage_after_close):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'completed')
        self.assertIsInstance(outcome['result'], dict)
        self.assertEqual(outcome['result']['usage']['coverage']['status'], 'partial')
        self.assertLess(self.log.index('recorder-created'), self.log.index('ack'))
        self.assertLess(self.log.index('closed'), self.log.index('stage'))
        self.assertEqual(self.recorders[0].finished, ['completed'])
        self.assertEqual(self.call_status(), 'ok')
        with self.f.rs._conn() as connection:
            stored_rows = connection.execute(
                'SELECT COUNT(*) FROM improvement_trial_observations'
            ).fetchone()[0]
            self.assertEqual(stored_rows, 7)

    async def test_on_claimed_sees_the_lease_before_an_adapter_exists(self):
        claimed_rows = []

        def on_claimed(row):
            self.assertEqual(self.adapters, [])
            self.assertIsNotNone(row['lease_token'])
            self.assertIsNone(self.call()['engine_at'])
            claimed_rows.append(row)

        outcome = await self.runner().run(
            self.f.owner, self.trial['trial_id'], on_claimed=on_claimed
        )
        self.assertEqual(outcome['status'], 'completed')
        self.assertEqual(len(claimed_rows), 1)

    async def test_raising_on_claimed_refunds_the_claim_and_builds_no_adapter(self):
        def broken_observer(row):
            raise RuntimeError('synthetic claim observer failed')

        with self.assertRaises(RuntimeError):
            await self.runner().run(
                self.f.owner, self.trial['trial_id'], on_claimed=broken_observer
            )
        self.assertEqual(self.call_status(), 'refunded')
        self.assertEqual(self.adapters, [])

    async def test_coroutine_on_claimed_is_refused_before_claiming(self):
        async def coroutine_observer(row):
            pass

        with self.assertRaises(ValueError):
            await self.runner().run(
                self.f.owner, self.trial['trial_id'], on_claimed=coroutine_observer
            )
        self.assertEqual(self.f.trials.get(self.f.owner, self.trial['trial_id'])['generation'], 1)

    async def test_rerunning_a_finished_trial_replays_the_stored_result(self):
        first_outcome = await self.run_trial()
        replayed = await self.run_trial()
        self.assertEqual(first_outcome, replayed)
        self.assertEqual(len(self.adapters), 1)
        self.assertEqual(len(self.f.ledger.rows()), 1)

    async def test_native_usage_recorder_takes_host_identity_and_keeps_partial_coverage(self):
        recorded = []
        with (
            patch('improvement_telemetry.usage_index.improvement_events', return_value=([], [])),
            patch(
                'improvement_telemetry.usage_store.record',
                side_effect=lambda *a, **kw: recorded.append((a, kw)),
            ),
            patch('improvement_telemetry.usage_store.improvement_telemetry_errors', return_value=0),
        ):
            outcome = await self.run_trial(recorder_factory=runner_module.NativeUsageRecorder)
        self.assertEqual(outcome['status'], 'completed')
        self.assertTrue(recorded)
        expected_execution_id = 'improvement_trial:' + self.trial['trial_id']
        for _, keywords in recorded:
            self.assertEqual(keywords['execution']['execution_id'], expected_execution_id)
            self.assertEqual(keywords['execution']['attempt'], 1)
        last_record = recorded[-1][1]
        self.assertEqual(last_record['event_kind'], 'execution')
        self.assertFalse(last_record['usage_complete'])

    async def test_adapter_without_support_refunds_with_no_query_and_no_recorder(self):
        self.supported = False
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertNotIn('execute', self.log)
        self.assertEqual(self.recorders, [])
        self.assertEqual(self.call_status(), 'refunded')

    async def test_missing_host_callback_or_foreign_principal_is_refused(self):
        for required in ('context_loader', 'live_guard'):
            with self.assertRaises(ValueError):
                self.runner(**{required: None})
        with self.assertRaises(PermissionError):
            await self.runner().run(self.f.other, self.trial['trial_id'])
        self.assertEqual(self.adapters, [])

    async def test_coroutine_dependencies_are_refused_at_construction(self):
        async def coroutine_function(*args, **kwargs):
            return None

        class CoroutineCallable:
            async def __call__(self, *args, **kwargs):
                return None

        injected = ('context_loader', 'live_guard', 'adapter_factory', 'recorder_factory')
        for name in injected:
            for bad_dependency in (coroutine_function, CoroutineCallable()):
                with self.assertRaises(ValueError):
                    self.runner(**{name: bad_dependency})
        self.assertEqual(self.trial_status(), 'reserved')

    async def test_cancel_during_engine_start_waits_then_interrupts_the_started_call(self):
        entered = threading.Event()
        release = threading.Event()
        slow_start = gated(
            self.f.trials.start_engine, entered, release, 5, 'synthetic start barrier expired'
        )
        with patch.object(self.f.trials, 'start_engine', side_effect=slow_start):
            task = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                await cancel_twice(task)
                self.assertFalse(
                    task.done(), 'Runner must settle its owned transition before returning'
                )
            finally:
                await release_and_settle(task, release)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn('ack', self.log)
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.trial_status(), 'unknown')
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_cancel_during_evaluation_marks_unknown_before_the_thread_returns(self):
        from improvement_trial_results import EVAL

        entered = threading.Event()
        release = threading.Event()
        # Park inside evaluate_trial: by then finish has taken its leased
        # snapshot and dropped the database lock.
        slow_evaluate = gated(
            EVAL.evaluate_trial, entered, release, 5, 'synthetic finish barrier expired'
        )
        with patch.object(EVAL, 'evaluate_trial', side_effect=slow_evaluate):
            task = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                for _ in range(100):
                    status = self.trial_status()
                    if status == 'unknown':
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(status, 'unknown')
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(
                    task.done(), 'Runner cannot return with its evaluation thread in flight'
                )
            finally:
                await release_and_settle(task, release)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.trial_status(), 'unknown')
        with self.assertRaises(PermissionError):
            self.f.trials.read_result(self.f.owner, self.trial['trial_id'], 1)
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_cancel_right_after_claim_refunds_the_lease_and_builds_no_adapter(self):
        entered = threading.Event()
        release = threading.Event()
        slow_claim = gated(
            self.f.trials.claim,
            entered,
            release,
            5,
            'synthetic claim barrier expired',
            call_first=True,
        )
        with patch.object(self.f.trials, 'claim', side_effect=slow_claim):
            task = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                await cancel_twice(task)
                self.assertFalse(task.done())
            finally:
                await release_and_settle(task, release)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.adapters, [])
        self.assertEqual(self.trial_status(), 'not_run')
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'refunded')

    async def test_guard_change_just_before_ack_never_marks_the_engine_start(self):
        self.before_callback = lambda: setattr(self, 'revoked', True)
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertNotIn('ack', self.log)
        self.assertTrue(self.closed.is_set())
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'refunded')

    async def test_policy_off_before_claim_refunds_the_reserved_call(self):
        self.f.assets.set_policy(
            self.f.owner, 'off', expected_version=0, event_key='synthetic-before-claim-policy-off'
        )
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertEqual(outcome['attempts'][-1]['failure_reason'], 'authority_changed')
        self.assertEqual(self.adapters, [])
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'refunded')

    async def test_guard_change_after_start_stops_the_run_and_keeps_its_usage(self):
        self.hang = True

        async def flip_guard():
            self.revoked = True

        self.after_ack = flip_guard
        with fast_heartbeat():
            outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'interrupted')
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')

    async def test_cancel_from_outside_ends_cancelled_and_stops_the_stream(self):
        with fast_heartbeat():
            running = await self.start_hanging_run()
            live_row = self.f.trials.get(self.f.owner, self.trial['trial_id'])
            self.f.trials.cancel(
                self.f.owner,
                self.trial['trial_id'],
                expected_generation=live_row['generation'],
                event_key='synthetic-external-cancel',
            )
            outcome = await asyncio.wait_for(running, 5)
        self.assertEqual(outcome['status'], 'cancelled')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_cancelling_the_task_waits_for_the_generator_finally(self):
        running = await self.start_hanging_run()
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.trial_status(), 'unknown')
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_failed_evidence_write_still_reports_usage_and_is_not_rerun(self):
        real_append = self.f.trials.append_observation
        self.allow_unpersisted_usage = True

        def failing_append(*args, **kwargs):
            if args[2].get('event', {}).get('type') == 'observation':
                raise OSError('synthetic evidence disk failure')
            return real_append(*args, **kwargs)

        with patch.object(self.f.trials, 'append_observation', side_effect=failing_append):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        self.assertEqual(self.recorders[0].observed[0][1]['usage']['input_tokens'], 3)
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')
        await self.run_trial()
        self.assertEqual(len(self.adapters), 1)

    async def test_cleanup_error_after_worker_complete_publishes_no_result(self):
        self.cleanup_failure = True
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        self.assertIsNone(outcome['result'])
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_guard_is_checked_again_between_cleanup_and_evaluation(self):
        self.after_cleanup = lambda: setattr(self, 'revoked', True)
        with patch.object(
            self.f.trials, 'stage_evaluation', wraps=self.f.trials.stage_evaluation
        ) as stage_spy:
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        stage_spy.assert_not_called()
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')

    async def test_recorder_of_the_wrong_type_blocks_the_ack_after_the_marker(self):
        outcome = await self.run_trial(recorder_factory=lambda *args, **kwargs: object())
        self.assertEqual(outcome['status'], 'unknown')
        self.assertNotIn('ack', self.log)
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call_status(), 'interrupted')
        self.assertTrue(self.closed.is_set())

    async def test_second_run_while_live_reports_running_and_leaves_the_lease_alone(self):
        running = await self.start_hanging_run()
        concurrent = await self.run_trial()
        self.assertEqual(concurrent['status'], 'running')
        self.assertEqual(len(self.adapters), 1)
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running

    async def test_policy_off_is_caught_even_when_the_guard_hashes_still_match(self):
        self.hang = True

        async def switch_policy_off():
            await asyncio.to_thread(
                self.f.assets.set_policy,
                self.f.owner,
                'off',
                expected_version=0,
                event_key='synthetic-runner-policy-off',
            )

        self.after_ack = switch_policy_off
        with fast_heartbeat():
            outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call_status(), 'interrupted')

    async def test_passing_the_deadline_closes_a_started_query_without_refund(self):
        self.hang = True
        self.f.request['repeat'] = 2
        self.f.request['deadline_at'] = time.time() + 1.5
        self.trial = self.f.reserve(key='short-deadline-trial', **self.f.request)
        outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call_status(), 'interrupted')


if __name__ == '__main__':
    unittest.main()
