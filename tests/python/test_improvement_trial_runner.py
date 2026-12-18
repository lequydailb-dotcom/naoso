"""Host trial runner against real trial storage, driven by a scripted async adapter.

Nothing here reaches a native engine or a model: the adapter below replays a fixed
packet stream, and every hook the runner calls is a plain test method. Several other
test modules borrow this case (setUp, guard, factory, recorder, runner, run_trial,
call and the state flags), so those names are part of its contract.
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

ARTIFACT_TEXT = '{"value":"synthetic"}\r\n'
GUARDED_REQUEST_KEYS = ('baseline_context_hash', 'target_generations')
GUARDED_PIN_KEYS = ('scope_hash', 'grant_hash', 'engine_config_hash')
HOST_CALLBACKS = ('context_loader', 'live_guard', 'adapter_factory', 'recorder_factory')


def scripted_engine_events(model):
    """The four engine events the adapter emits between start and completion."""
    return [
        {
            'type': 'observation',
            'model': model,
            'message_id': 'synthetic-request',
            'session_id': 'synthetic-session',
            'usage': {'input_tokens': 3, 'output_tokens': 2},
        },
        {
            'type': 'artifact',
            'content': ARTIFACT_TEXT,
            'hash': fixtures.fixtures.digest(ARTIFACT_TEXT),
        },
        {
            'type': 'installation_receipt',
            'receipt': {'label': 'synthetic'},
            'hash': IM._hash({'label': 'synthetic'}),
        },
        {
            'type': 'terminal',
            'subtype': 'success',
            'is_error': False,
            'artifact_status': 'observed',
        },
    ]


def gated(original, released, entered, *, timeout, label, call_first=False):
    """Wrap a blocking callable so it signals entry, then waits to be released.

    With call_first the real work happens before the wait, which models a thread
    that has already committed its change when the caller gets cancelled.
    """

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs) if call_first else None
        entered.set()
        if not released.wait(timeout):
            raise RuntimeError(f'synthetic {label} barrier expired')
        return result if call_first else original(*args, **kwargs)

    return wrapper


class TrialRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(runner_module, 'Host trial runner is not implemented')
        self.f = fixtures.TrialStoreTests()
        self.f.setUp()
        self.trial = self.f.reserve()
        self.log = []
        self.adapters = []
        self.recorders = []
        # Switches the scripted adapter and guard read while a test runs.
        self.revoked = False
        self.supported = True
        self.hang = False
        self.cleanup_raises = False
        self.before_ack = None
        self.after_ack = None
        self.after_teardown = None
        self.acked = asyncio.Event()
        self.closed = asyncio.Event()
        self.usage_patch = patch(
            'improvement_usage.trial_usage',
            return_value={
                'label': 'synthetic',
                'coverage': {'status': 'partial'},
                'requests': None,
            },
        )
        self.usage_patch.start()
        self.addCleanup(self.usage_patch.stop)

    # Host hooks handed to the runner ------------------------------------------

    def guard(self, principal, request):
        self.assertEqual(principal, self.f.owner)
        pins = request['pins']
        fingerprint = {key: request[key] for key in GUARDED_REQUEST_KEYS}
        fingerprint.update({key: pins[key] for key in GUARDED_PIN_KEYS})
        if self.revoked:
            # A changed grant hash is how the host reports withdrawn authority.
            return {**fingerprint, 'grant_hash': 'f' * 64}
        return copy.deepcopy(fingerprint)

    def factory(self, pin, *, workspace_root, before_engine_start):
        case = self

        class ScriptedAdapter:
            def verify(self):
                case.log.append('verify')
                return {'supported': case.supported, 'capability_hash': 'd' * 64}

            async def execute(self, request, workspace):
                case.log.append('execute')
                identity = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}

                def packet(sequence, kind, **fields):
                    return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

                try:
                    yield packet(1, 'worker_ready', capability_hash='d' * 64)
                    if case.before_ack:
                        case.before_ack()
                    await before_engine_start()
                    case.log.append('ack')
                    case.acked.set()
                    if case.after_ack:
                        await case.after_ack()
                    yield packet(2, 'engine_start_requested')
                    for sequence, event in enumerate(scripted_engine_events(pin['model']), 3):
                        yield packet(sequence, 'engine_event', event=event)
                        if case.hang and sequence == 3:
                            # Park forever after the first engine event.
                            await asyncio.Event().wait()
                    yield packet(7, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    await asyncio.sleep(0)
                    case.log.append('closed')
                    case.closed.set()
                    if case.after_teardown:
                        case.after_teardown()
                    if case.cleanup_raises:
                        raise RuntimeError('synthetic cleanup failure')

        self.assertEqual(pin, self.f.request['engine_config'])
        self.assertEqual(workspace_root, self.f.trials.workspace.root)
        adapter = ScriptedAdapter()
        self.adapters.append(adapter)
        return adapter

    def recorder(self, ledger, call_id, execution, *, brain_id, provider, model):
        case = self
        invocation = ledger.get(call_id)
        self.assertIsNotNone(invocation['engine_at'])
        self.assertEqual(invocation['status'], 'running')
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

        class CapturingRecorder:
            def __init__(self):
                self.observed = []
                self.finished = []

            def observe(self, event, *, sequence):
                case.log.append('observe:' + str(sequence))
                # Usage must only be counted after the evidence row is durable,
                # unless the test deliberately breaks that write.
                if not getattr(case, 'allow_unpersisted_usage', False):
                    stored = case.f.trials.read_observation(
                        case.f.owner, case.trial['trial_id'], 1, sequence
                    )
                    case.assertEqual(stored['event'], event)
                self.observed.append((sequence, event))

            def finish(self, status):
                case.log.append('usage-finish:' + status)
                self.finished.append(status)

        recorder = CapturingRecorder()
        self.recorders.append(recorder)
        return recorder

    def runner(self, **overrides):
        hooks = {
            'context_loader': lambda principal, request: copy.deepcopy(self.f.context),
            'live_guard': self.guard,
            'adapter_factory': self.factory,
            'recorder_factory': self.recorder,
            'checker_registry': {},
        }
        hooks.update(overrides)
        return runner_module.TrialRunner(self.f.trials, **hooks)

    async def run_trial(self, **overrides):
        return await self.runner(**overrides).run(self.f.owner, self.trial['trial_id'])

    def call(self):
        return self.f.ledger.get(self.trial['attempts'][0]['call_id'])

    # Local helpers ------------------------------------------------------------

    def trial_status(self):
        return self.f.trials.get(self.f.owner, self.trial['trial_id'])['status']

    async def cancel_twice_while_blocked(self, job, entered, released, timeout, message=None):
        """Cancel a run stuck in a worker thread twice and confirm it has not returned."""
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, timeout))
            job.cancel()
            await asyncio.sleep(0.05)
            job.cancel()
            await asyncio.sleep(0.05)
            self.assertFalse(job.done(), message)
        finally:
            released.set()
            await asyncio.gather(job, return_exceptions=True)

    # Cancellation while a thread is still working -----------------------------

    async def test_cancelled_verification_retains_execution_until_thread_settles(self):
        entered, released = threading.Event(), threading.Event()
        build_adapter = self.factory

        def factory_with_slow_verify(*args, **kwargs):
            adapter = build_adapter(*args, **kwargs)
            adapter.verify = gated(
                adapter.verify, released, entered, timeout=15, label='verification'
            )
            return adapter

        job = asyncio.create_task(self.run_trial(adapter_factory=factory_with_slow_verify))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 15))
            job.cancel()
            await asyncio.sleep(0.05)
            job.cancel()
            await asyncio.wait((job,), timeout=1)
            self.assertFalse(job.done(), 'verification escaped its owned execution')
            competing = self.f.trials.workspace.acquire_brain_execution(self.f.owner.brain_id)
            try:
                self.assertIsNone(competing, 'verification released its brain lifetime early')
            finally:
                if competing is not None:
                    competing.close()
        finally:
            released.set()
            await asyncio.gather(job, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertNotIn('execute', self.log)
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')

    async def test_cancellation_waits_for_inflight_start_and_closes_its_committed_call(self):
        entered, released = threading.Event(), threading.Event()
        slow_start = gated(self.f.trials.start_engine, released, entered, timeout=5, label='start')
        with patch.object(self.f.trials, 'start_engine', side_effect=slow_start):
            job = asyncio.create_task(self.run_trial())
            await self.cancel_twice_while_blocked(
                job,
                entered,
                released,
                5,
                'Runner must settle its owned transition before returning',
            )
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertNotIn('ack', self.log)
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.trial_status(), 'unknown')
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_cancellation_revokes_inflight_evaluation_before_waiting_for_its_thread(self):
        entered, released = threading.Event(), threading.Event()
        from improvement_trial_results import EVAL

        slow_evaluation = gated(EVAL.evaluate_trial, released, entered, timeout=5, label='finish')
        # The gate sits after finish has taken its leased snapshot and let go of
        # the database lock, so revocation can land while evaluation is running.
        with patch.object(EVAL, 'evaluate_trial', side_effect=slow_evaluation):
            job = asyncio.create_task(self.run_trial())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                job.cancel()
                for _ in range(100):
                    status = self.trial_status()
                    if status == 'unknown':
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(status, 'unknown')
                job.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(
                    job.done(), 'Runner cannot return with its evaluation thread in flight'
                )
            finally:
                released.set()
                await asyncio.gather(job, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(self.trial_status(), 'unknown')
        with self.assertRaises(PermissionError):
            self.f.trials.read_result(self.f.owner, self.trial['trial_id'], 1)
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_cancellation_during_claim_refunds_the_committed_lease_without_an_adapter(self):
        entered, released = threading.Event(), threading.Event()
        slow_claim = gated(
            self.f.trials.claim, released, entered, timeout=5, label='claim', call_first=True
        )
        with patch.object(self.f.trials, 'claim', side_effect=slow_claim):
            job = asyncio.create_task(self.run_trial())
            await self.cancel_twice_while_blocked(job, entered, released, 5)
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(self.adapters, [])
        self.assertEqual(self.trial_status(), 'not_run')
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')

    # Normal completion and ordering -------------------------------------------

    async def test_success_orders_marker_and_recorder_before_ack_and_cleanup_before_evaluation(
        self,
    ):
        stage_evaluation = self.f.trials.stage_evaluation

        def stage_after_cleanup(*args, **kwargs):
            self.assertTrue(self.closed.is_set())
            self.log.append('stage')
            return stage_evaluation(*args, **kwargs)

        with patch.object(self.f.trials, 'stage_evaluation', side_effect=stage_after_cleanup):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'completed')
        self.assertIsInstance(outcome['result'], dict)
        self.assertEqual(outcome['result']['usage']['coverage']['status'], 'partial')
        self.assertLess(self.log.index('recorder-created'), self.log.index('ack'))
        self.assertLess(self.log.index('closed'), self.log.index('stage'))
        self.assertEqual(self.recorders[0].finished, ['completed'])
        self.assertEqual(self.call()['status'], 'ok')
        with self.f.rs._conn() as conn:
            self.assertEqual(
                conn.execute('SELECT COUNT(*) FROM improvement_trial_observations').fetchone()[0],
                7,
            )

    async def test_repeated_terminal_run_returns_stored_result_without_another_adapter_or_call(
        self,
    ):
        first = await self.run_trial()
        again = await self.run_trial()
        self.assertEqual(first, again)
        self.assertEqual(len(self.adapters), 1)
        self.assertEqual(len(self.f.ledger.rows()), 1)

    async def test_real_usage_recorder_accepts_canonical_identity_and_preserves_unknown_telemetry(
        self,
    ):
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
        for _, keywords in recorded:
            self.assertEqual(
                keywords['execution']['execution_id'], 'improvement_trial:' + self.trial['trial_id']
            )
            self.assertEqual(keywords['execution']['attempt'], 1)
        last = recorded[-1][1]
        self.assertEqual(last['event_kind'], 'execution')
        self.assertFalse(last['usage_complete'])

    # The on_claimed host callback ---------------------------------------------

    async def test_host_claim_callback_observes_owned_lease_before_any_adapter(self):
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

    async def test_failing_host_claim_callback_refunds_owned_claim_without_query(self):
        def on_claimed(row):
            raise RuntimeError('synthetic claim observer failed')

        with self.assertRaises(RuntimeError):
            await self.runner().run(self.f.owner, self.trial['trial_id'], on_claimed=on_claimed)
        self.assertEqual(self.call()['status'], 'refunded')
        self.assertEqual(self.adapters, [])

    async def test_async_host_claim_callback_is_rejected_before_claim(self):
        async def on_claimed(row):
            pass

        with self.assertRaises(ValueError):
            await self.runner().run(self.f.owner, self.trial['trial_id'], on_claimed=on_claimed)
        self.assertEqual(self.f.trials.get(self.f.owner, self.trial['trial_id'])['generation'], 1)

    # Host dependencies and scope ----------------------------------------------

    async def test_unsupported_adapter_refunds_before_any_query_or_recorder(self):
        self.supported = False
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertNotIn('execute', self.log)
        self.assertEqual(self.recorders, [])
        self.assertEqual(self.call()['status'], 'refunded')

    async def test_host_callbacks_are_required_and_foreign_scope_cannot_query(self):
        for hook in ('context_loader', 'live_guard'):
            with self.assertRaises(ValueError):
                self.runner(**{hook: None})
        with self.assertRaises(PermissionError):
            await self.runner().run(self.f.other, self.trial['trial_id'])
        self.assertEqual(self.adapters, [])

    async def test_async_host_dependencies_are_rejected_before_claim(self):
        async def coroutine_function(*args, **kwargs):
            return None

        class AwaitableCallable:
            async def __call__(self, *args, **kwargs):
                return None

        for hook in HOST_CALLBACKS:
            for async_dependency in (coroutine_function, AwaitableCallable()):
                with self.assertRaises(ValueError):
                    self.runner(**{hook: async_dependency})
        self.assertEqual(self.trial_status(), 'reserved')

    # Authority withdrawn at different points ----------------------------------

    async def test_guard_revoked_at_ack_boundary_does_not_mark_or_release_query(self):
        self.before_ack = lambda: setattr(self, 'revoked', True)
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertNotIn('ack', self.log)
        self.assertTrue(self.closed.is_set())
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')

    async def test_policy_revoked_before_claim_refunds_unclaimed_reservation(self):
        self.f.assets.set_policy(
            self.f.owner, 'off', expected_version=0, event_key='synthetic-before-claim-policy-off'
        )
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'not_run')
        self.assertEqual(outcome['attempts'][-1]['failure_reason'], 'authority_changed')
        self.assertEqual(self.adapters, [])
        self.assertIsNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'refunded')

    async def test_postmarker_guard_revocation_cancels_closes_and_keeps_counted_usage(self):
        self.hang = True

        async def revoke_guard():
            self.revoked = True

        self.after_ack = revoke_guard
        with patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.01):
            outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'interrupted')
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')

    async def test_policy_revocation_is_detected_even_when_host_guard_hashes_match(self):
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
        with patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.01):
            outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_guard_rechecked_after_cleanup_before_evaluation(self):
        self.after_teardown = lambda: setattr(self, 'revoked', True)
        with patch.object(
            self.f.trials, 'stage_evaluation', wraps=self.f.trials.stage_evaluation
        ) as stage_evaluation:
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        stage_evaluation.assert_not_called()
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')

    # Stopping a running engine ------------------------------------------------

    async def test_external_cancellation_remains_terminal_and_stops_the_query(self):
        self.hang = True
        with patch.object(runner_module, 'HEARTBEAT_SECONDS', 0.01):
            job = asyncio.create_task(self.run_trial())
            await asyncio.wait_for(self.acked.wait(), 5)
            running = self.f.trials.get(self.f.owner, self.trial['trial_id'])
            self.f.trials.cancel(
                self.f.owner,
                self.trial['trial_id'],
                expected_generation=running['generation'],
                event_key='synthetic-external-cancel',
            )
            outcome = await asyncio.wait_for(job, 5)
        self.assertEqual(outcome['status'], 'cancelled')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_task_cancellation_awaits_generator_cleanup_before_abort(self):
        self.hang = True
        job = asyncio.create_task(self.run_trial())
        await asyncio.wait_for(self.acked.wait(), 5)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.trial_status(), 'unknown')
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_deadline_closes_started_query_without_refund(self):
        self.hang = True
        self.f.request['repeat'] = 2
        self.f.request['deadline_at'] = time.time() + 1.5
        self.trial = self.f.reserve(key='short-deadline-trial', **self.f.request)
        outcome = await asyncio.wait_for(self.run_trial(), 5)
        self.assertEqual(outcome['status'], 'unknown')
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_inflight_repeat_cannot_construct_a_second_adapter_or_steal_the_lease(self):
        self.hang = True
        job = asyncio.create_task(self.run_trial())
        await asyncio.wait_for(self.acked.wait(), 5)
        concurrent = await self.run_trial()
        self.assertEqual(concurrent['status'], 'running')
        self.assertEqual(len(self.adapters), 1)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job

    # Failures inside the run --------------------------------------------------

    async def test_append_failure_still_records_known_usage_and_never_requeries(self):
        append_observation = self.f.trials.append_observation
        self.allow_unpersisted_usage = True

        def append_failing_on_usage(*args, **kwargs):
            if args[2].get('event', {}).get('type') == 'observation':
                raise OSError('synthetic evidence disk failure')
            return append_observation(*args, **kwargs)

        with patch.object(self.f.trials, 'append_observation', side_effect=append_failing_on_usage):
            outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        self.assertEqual(self.recorders[0].observed[0][1]['usage']['input_tokens'], 3)
        self.assertEqual(self.recorders[0].finished[-1], 'unknown')
        await self.run_trial()
        self.assertEqual(len(self.adapters), 1)

    async def test_worker_cleanup_failure_after_complete_cannot_publish_a_result(self):
        self.cleanup_raises = True
        outcome = await self.run_trial()
        self.assertEqual(outcome['status'], 'unknown')
        self.assertIsNone(outcome['result'])
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_invalid_recorder_cannot_release_worker_ack_after_the_marker(self):
        outcome = await self.run_trial(recorder_factory=lambda *args, **kwargs: object())
        self.assertEqual(outcome['status'], 'unknown')
        self.assertNotIn('ack', self.log)
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call()['status'], 'interrupted')
        self.assertTrue(self.closed.is_set())


if __name__ == '__main__':
    unittest.main()
