"""The compose controls of a real experiment, driven through its service facade.

Synthetic native packets are used to exercise the plumbing; they never count as proof that the
native side is ready.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import threading
import unittest
from contextlib import closing, aclosing
from unittest.mock import patch
import improvement_store as IM
from improvement_compose_permissions import ComposePermissions
from improvement_experiment_requests import validate
from improvement_experiment_service import ExperimentService
from improvement_trial_requests import TrialRequestError
from improvement_trial_service import OwnerTrialService
import test_improvement_compositions as publication

VERIFY = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
ALL_CONTROLS = ('compose-preview', 'compose-authorize', 'compose', 'compose-revoke')
CONTROLS_NEEDING_GRANT = ('compose', 'compose-revoke')
FORBIDDEN_EXTRA_FIELDS = (
    'input_hash',
    'definition_hash',
    'native_ready',
    'operation',
    'multiple_tests',
)
NOT_A_GENERATION = (True, 0, '1')


class Gate:
    """Two thread events that let a test park a worker inside a patched call.

    `wrap` returns a replacement for `original`. With `run_first` the real call happens before
    the worker parks (so its side effects are already done); otherwise it parks first.
    """

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def wrap(self, original, label, *, timeout=15, run_first=True):
        def parked(*args, **kwargs):
            if run_first:
                result = original(*args, **kwargs)
                self.park(label, timeout)
                return result
            self.park(label, timeout)
            return original(*args, **kwargs)

        return parked

    def park(self, label, timeout):
        self.entered.set()
        if not self.release.wait(timeout):
            raise AssertionError('Test did not release ' + label)


def adapter_factory_pausing_at_worker_ready(make_adapter, on_ready):
    """Wrap an adapter factory so execution stops right after the `worker_ready` packet.

    `on_ready` is awaited at that point; it decides how long the native run stays parked.
    """

    def factory(pin, *, workspace, before_engine_start):
        inner = make_adapter(pin, workspace=workspace, before_engine_start=before_engine_start)

        class PausingAdapter:
            def verify(self):
                return inner.verify()

            async def execute(self, request, receipt, *, on_closing_observations=None):
                stream = inner.execute(
                    request, receipt, on_closing_observations=on_closing_observations
                )
                async with aclosing(stream) as packets:
                    async for packet in packets:
                        yield packet
                        if packet['body']['type'] == 'worker_ready':
                            await on_ready()

        return PausingAdapter()

    return factory


class ComposeControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scaffold = publication.CompositionTests()
        # The borrowed fixture must hand its cleanups to this test, which owns the event loop.
        self.scaffold.addCleanup = self.addCleanup
        self.scaffold.setUp()
        self.owner = self.scaffold.owner
        self.assets = self.scaffold.assets
        self.saved = self.scaffold.saved
        self.experiment = self.saved['experiment_id']
        self.generation = self.saved['experiment_generation']
        trials = OwnerTrialService(self.scaffold.execution.plans.host)
        self.addAsyncCleanup(trials.close)
        self.service = ExperimentService(self.scaffold.execution.plans, trials)
        self.addAsyncCleanup(self.service.close)

    # Request helpers

    def payload(self, **changes):
        return {
            'expected_generation': self.generation,
            'event_key': 'owner-compose-facade',
            **changes,
        }

    async def control(self, operation, **changes):
        return await self.service.workflow(
            self.owner, self.experiment, operation, self.payload(**changes)
        )

    async def compose_with_saved_grant(self, **changes):
        return await self.control(
            'compose', authorization_id=self.saved['authorization_id'], **changes
        )

    def stop_request(self, event_key):
        """Read the current generation now and return the (not yet awaited) cancel call."""
        current = self.service.records.get(self.owner, self.experiment)
        return self.service.cancel(
            self.owner,
            self.experiment,
            expected_generation=current['generation'],
            event_key=event_key,
        )

    def authorization_count(self):
        return len(self.scaffold.rows('improvement_compose_authorizations'))

    def operations(self):
        return self.scaffold.rows('improvement_operations')

    def refuse_decrypt(self, reason):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(reason))

    def synthetic_native(self, *, qualified=True):
        # Only the labelled native controls of the fixture are reused; its runner is then bound
        # to this one real experiment's tasks and execution, so nothing bypasses the product path.
        self.scaffold.service(qualified_storage=qualified)
        self.scaffold.execution = self.service.execution
        from improvement_operation_runner import OperationRunner

        self.service.operation_tasks.runner = OperationRunner(
            self.service.execution, adapter_factory=self.scaffold.adapter
        )

    # Request shape and ownership

    async def test_closed_shapes_and_ownership_share_actual_tasks(self):
        for operation in ALL_CONTROLS:
            request = self.payload()
            if operation in CONTROLS_NEEDING_GRANT:
                request['authorization_id'] = self.saved['authorization_id']
            try:
                accepted = validate(request, operation)
            except TrialRequestError:
                accepted = None
            self.assertIsNotNone(accepted, 'Closed compose control is absent: ' + operation)
            for field in FORBIDDEN_EXTRA_FIELDS:
                with self.assertRaises(TrialRequestError):
                    validate({**request, field: True}, operation)
            for bad_generation in NOT_A_GENERATION:
                with self.assertRaises(TrialRequestError):
                    validate({**request, 'expected_generation': bad_generation}, operation)
        self.assertIs(self.service.composer.execution, self.service.execution)
        self.assertIs(self.service.composer.tasks, self.service.operation_tasks)

    async def test_foreign_authorization_path_or_brain_failures_prior_native(self):
        grant = self.saved['authorization_id']
        other_brain_owner = self.scaffold.f.f.f.host_files.other
        foreign_attempts = (
            (self.owner, 'foreign-experiment', 'compose', self.payload(authorization_id=grant)),
            (other_brain_owner, self.experiment, 'compose', self.payload(authorization_id=grant)),
            (
                self.owner,
                'foreign-experiment',
                'compose-revoke',
                self.payload(authorization_id=grant, expected_generation=1),
            ),
        )
        with patch(VERIFY, side_effect=AssertionError('Foreign scope cannot probe')):
            for principal, experiment, operation, request in foreign_attempts:
                with self.assertRaises(PermissionError):
                    await self.service.workflow(principal, experiment, operation, request)
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    # Preview and consent

    async def test_preview_refs_present_source_and_no_consent_or_native(self):
        grants_before = self.authorization_count()
        with patch(VERIFY, side_effect=AssertionError('Preview cannot probe')):
            result = await self.control('compose-preview')
            self.assertEqual(result['experiment_id'], self.experiment)
            self.assertEqual(len(result['candidate_refs']), 2)
            self.assertTrue(result['tuning_refs'])
            self.assertEqual(result['native_capability'], 'unknown')
            self.assertFalse(result['business_proof'])
            for hidden in ('data', 'baseline', 'observations'):
                self.assertNotIn(hidden, result)
            self.assertEqual(await self.control('compose-preview'), result)

            # Editing the owner's protected source must make the next preview refuse.
            protected = self.scaffold.f.f.f.host_files.protected
            original_source = protected.read_bytes()
            try:
                protected.write_bytes(original_source + b'\nCurrent owner source drift.\n')
                with self.assertRaises((PermissionError, IM.ConflictError)):
                    await self.control('compose-preview')
            finally:
                protected.write_bytes(original_source)
        self.assertEqual(self.authorization_count(), grants_before)
        self.assertEqual(self.operations(), [])

    async def test_consent_authorize_revoke_distinct_generations_and_cold_live_denial(self):
        consent = await self.control('compose-authorize')
        grant = consent['authorization_id']
        self.assertEqual(consent['experiment_generation'], self.generation)
        self.assertEqual(consent['generation'], 1)

        cold = ComposePermissions.from_existing(self.assets)
        revoke = dict(
            authorization_id=grant,
            expected_generation=1,
            event_key='owner-revoke-compose-facade',
        )
        with self.refuse_decrypt('Cold cannot decrypt'):
            # A cold reader can look up the grant but may not act on it.
            self.assertEqual(cold.get(self.owner, grant), consent)
            for action, event_key in (
                (cold.preview, 'cold-cannot-preview'),
                (cold.authorize, 'cold-cannot-authorize'),
            ):
                with self.assertRaises(PermissionError):
                    action(
                        self.owner,
                        self.experiment,
                        expected_generation=self.generation,
                        event_key=event_key,
                    )
            with closing(self.scaffold.store._conn()) as connection:
                with self.assertRaises(PermissionError):
                    cold.current(connection, self.owner, grant)

            # Revoking still works with the policy switched off, and replays identically.
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='facade-off-before-revoke'
            )
            revoked = await self.control('compose-revoke', **revoke)
            self.assertEqual((revoked['generation'], revoked['status']), (2, 'revoked'))
            self.assertEqual(await self.control('compose-revoke', **revoke), revoked)

        with self.refuse_decrypt('Consent retry cannot decrypt'):
            replayed_consent = await self.control('compose-authorize')
        self.assertEqual(
            (replayed_consent['generation'], replayed_consent['status']), (2, 'revoked')
        )
        self.assertEqual(cold.get(self.owner, grant)['status'], 'revoked')

    # Composing

    async def test_actual_publication_same_event_join_one_compose_and_stopped_cold_replay(self):
        self.synthetic_native()
        self.scaffold.raw = json.dumps(self.scaffold.output(), ensure_ascii=False)
        first, duplicate = await asyncio.gather(
            self.compose_with_saved_grant(), self.compose_with_saved_grant()
        )
        self.assertEqual(first, duplicate)
        self.assertEqual(first['status'], 'candidate_staged')
        self.assertEqual(self.scaffold.queries, 1)
        with self.assertRaises((PermissionError, ValueError, IM.ConflictError)):
            await self.compose_with_saved_grant(event_key='different-owner-compose-event')

        stopped = await self.stop_request('stop-facade-after-compose')
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='cold-facade-off-after-compose'
        )
        # Replaying a stopped experiment must come from history alone.
        no_observe = patch.object(
            self.service.plans.host,
            '_snapshot_observe',
            side_effect=AssertionError('Stopped history cannot observe'),
        )
        with self.refuse_decrypt('Stopped history cannot decrypt'), no_observe:
            self.assertEqual(await self.compose_with_saved_grant(), first)
        self.assertEqual(self.scaffold.queries, 1)

    async def test_default_unknown_publication_is_closed_through_facade(self):
        self.synthetic_native(qualified=False)
        try:
            result = await self.compose_with_saved_grant()
        except (PermissionError, ValueError, IM.ConflictError):
            result = None
        if result is not None:
            self.assertEqual(result['status'], 'native_incomplete')
        self.scaffold.assert_no_composition()
        self.assertEqual(self.scaffold.queries, 1)

    async def test_false_native_capability_creates_zero_operations_or_calls(self):
        with (
            patch('improvement_native_formats.input_version', return_value=2),
            patch(VERIFY, return_value={'supported': False}),
        ):
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                await self.compose_with_saved_grant()
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    async def test_interrupted_start_replays_after_stop_without_redispatch(self):
        self.synthetic_native()
        start_request = {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }
        started = await asyncio.to_thread(
            self.service.composer._begin, self.owner, start_request, 'owner-compose-facade'
        )
        self.assertIn('operation_id', started)
        cancelled = await self.stop_request('cancel-interrupted-start')
        self.assertEqual(cancelled['current']['phase'], 'cancelled')
        with (
            self.refuse_decrypt('Interrupted replay cannot decrypt'),
            patch(VERIFY, side_effect=AssertionError('Replay cannot verify')),
        ):
            replay = await self.compose_with_saved_grant()
        self.assertEqual(replay['status'], 'operation_recorded')
        self.assertEqual(replay['operation_id'], started['operation_id'])
        self.assertEqual(replay['operation_status'], 'cancelled')
        self.assertEqual(self.scaffold.queries, 0)

    # Stop while work is in flight

    async def test_stop_drains_blocked_preview_and_refuses_its_late_metadata(self):
        inputs = self.service.composer.permissions.inputs
        gate = Gate()
        with patch.object(inputs, 'build', side_effect=gate.wrap(inputs.build, 'preview')):
            preview = asyncio.create_task(self.control('compose-preview'))
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 10))
            stopping = asyncio.create_task(self.stop_request('stop-blocked-preview'))
            for _ in range(100):
                if self.service.records.get(self.owner, self.experiment)['phase'] == 'stopping':
                    break
                await asyncio.sleep(0.01)
            # The stop must wait for the parked preview rather than finish around it.
            self.assertFalse(stopping.done())
            gate.release.set()
            (outcome,) = await asyncio.gather(preview, return_exceptions=True)
            self.assertIsInstance(outcome, (PermissionError, IM.ConflictError))
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
        self.assertEqual(self.operations(), [])

    async def test_stop_drains_direct_composer_authorization_scope_before_operation_exists(self):
        self.synthetic_native()
        permissions = self.service.composer.permissions
        gate = Gate()
        stop_finishing = threading.Event()
        real_finish_stop = self.service._finish_stop

        def finish_stop_and_signal(*args, **kwargs):
            stop_finishing.set()
            return real_finish_stop(*args, **kwargs)

        with (
            patch.object(
                permissions,
                'current',
                side_effect=gate.wrap(permissions.current, 'composer admission'),
            ),
            patch.object(self.service, '_finish_stop', side_effect=finish_stop_and_signal),
        ):
            compose = asyncio.create_task(
                self.service.composer.compose(
                    self.owner,
                    self.saved['authorization_id'],
                    expected_generation=self.generation,
                    event_key='direct-composer-owned-scope',
                )
            )
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 10))
            stopping = asyncio.create_task(self.stop_request('stop-direct-composer-scope'))
            stop_finished_while_parked = await asyncio.to_thread(stop_finishing.wait, 2)
            gate.release.set()
            (outcome,) = await asyncio.gather(compose, return_exceptions=True)
            self.assertIsInstance(outcome, (PermissionError, IM.ConflictError))
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            self.assertFalse(
                stop_finished_while_parked,
                'Stop must map authorization scope and retain admission ownership',
            )
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    async def test_stop_cancels_actual_slow_native_task_and_drains_adapter(self):
        self.synthetic_native()
        worker_ready = asyncio.Event()

        async def park_forever():
            worker_ready.set()
            await asyncio.Future()

        runner = self.service.operation_tasks.runner
        runner.adapter_factory = adapter_factory_pausing_at_worker_ready(
            runner.adapter_factory, park_forever
        )
        compose = asyncio.create_task(self.compose_with_saved_grant())
        await asyncio.wait_for(worker_ready.wait(), 20)
        stopped = await self.stop_request('stop-slow-native-composer')
        await asyncio.gather(compose, return_exceptions=True)
        self.assertEqual(stopped['current']['phase'], 'cancelled')
        self.assertEqual(self.scaffold.adapter_closes, 1)
        self.assertEqual(self.service.operation_tasks._tasks, {})
        self.assertEqual(self.operations()[0]['status'], 'cancelled')
        self.scaffold.assert_no_composition()

    async def test_stop_waits_for_late_publication_thread_and_prevents_composition(self):
        self.synthetic_native()
        composer = self.service.composer
        gate = Gate()
        stop_finishing = threading.Event()
        real_finish_stop = self.service._finish_stop

        def finish_stop_and_signal(*args, **kwargs):
            stop_finishing.set()
            return real_finish_stop(*args, **kwargs)

        parked_publish = gate.wrap(composer._publish, 'publication', timeout=20, run_first=False)
        with (
            patch.object(composer, '_publish', side_effect=parked_publish),
            patch.object(self.service, '_finish_stop', side_effect=finish_stop_and_signal),
        ):
            compose = asyncio.create_task(self.compose_with_saved_grant())
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 30))
            stopping = asyncio.create_task(self.stop_request('stop-late-compose-publication'))
            stop_finished_early = await asyncio.to_thread(stop_finishing.wait, 1)
            gate.release.set()
            (outcome,) = await asyncio.gather(compose, return_exceptions=True)
            self.assertIsInstance(outcome, (PermissionError, IM.ConflictError))
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            self.assertFalse(stop_finished_early)
        self.scaffold.assert_no_composition()
        self.assertEqual(self.scaffold.queries, 1)

    # Close while work is in flight

    async def test_close_during_slow_authorize_cannot_create_a_late_grant(self):
        inputs = self.service.composer.permissions.inputs
        gate = Gate()
        grants_before = self.authorization_count()
        with patch.object(inputs, 'build', side_effect=gate.wrap(inputs.build, 'consent build')):
            authorize = asyncio.create_task(self.control('compose-authorize'))
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 10))
            close_task = asyncio.create_task(self.service.close())
            await asyncio.sleep(0.05)
            self.assertFalse(close_task.done())
            gate.release.set()
            (outcome,) = await asyncio.gather(authorize, return_exceptions=True)
            await close_task
            self.assertIsInstance(outcome, RuntimeError)
        self.assertEqual(
            self.authorization_count(),
            grants_before,
            'Closing a live owner cannot commit consent from its drained worker',
        )

    async def test_close_during_final_consent_source_fence_rolls_back_inserted_grant(self):
        permissions = self.service.composer.permissions
        grants_before = self.authorization_count()
        grant_inserted = threading.Event()
        gate = Gate()
        real_event = self.assets._event
        real_fence = permissions._fence

        def record_event(connection, principal, key, operation, payload, result):
            real_event(connection, principal, key, operation, payload, result)
            if operation == 'compose_authorize':
                grant_inserted.set()

        def fence_parking_after_insert(*args, **kwargs):
            # Only the fence that runs after the grant row exists is held.
            result = real_fence(*args, **kwargs)
            if grant_inserted.is_set():
                gate.park('final consent fence', 15)
            return result

        with (
            patch.object(self.assets, '_event', side_effect=record_event),
            patch.object(permissions, '_fence', side_effect=fence_parking_after_insert),
        ):
            authorize = asyncio.create_task(self.control('compose-authorize'))
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 10))
            close_task = asyncio.create_task(self.service.close())
            await asyncio.sleep(0.05)
            self.assertFalse(close_task.done())
            gate.release.set()
            (outcome,) = await asyncio.gather(authorize, return_exceptions=True)
            await close_task
            self.assertIsInstance(outcome, RuntimeError)
        self.assertEqual(
            self.authorization_count(),
            grants_before,
            'Final source/current revalidation must recheck concrete owner lifetime before committing consent',
        )

    async def test_close_drains_preview_thread_and_refuses_late_result(self):
        inputs = self.service.composer.permissions.inputs
        gate = Gate()
        parked_build = gate.wrap(inputs.build, 'preview thread', run_first=False)
        with patch.object(inputs, 'build', side_effect=parked_build):
            preview = asyncio.create_task(self.control('compose-preview'))
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 10))
            close_task = asyncio.create_task(self.service.close())
            await asyncio.sleep(0.05)
            self.assertFalse(close_task.done(), 'Owner must drain the blocked preview')
            gate.release.set()
            outcomes = await asyncio.gather(preview, return_exceptions=True)
            await close_task
            self.assertIsInstance(
                outcomes[0], RuntimeError, 'Closed owner cannot return late preview'
            )
        self.assertTrue(self.service.composer._closed)


if __name__ == '__main__':
    unittest.main()
