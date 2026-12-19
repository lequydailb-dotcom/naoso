"""Compose controls of one real experiment, exercised through ExperimentService.

The native packets here are synthetic. They test the wiring only and are never evidence that the
native engine is ready.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import threading
import unittest
from contextlib import aclosing, closing
from unittest.mock import patch

from improvement_store import ConflictError
from improvement_compose_permissions import ComposePermissions
from improvement_experiment_requests import validate
from improvement_experiment_service import ExperimentService
from improvement_trial_requests import TrialRequestError
from improvement_trial_service import OwnerTrialService
import test_improvement_compositions as publication

PROBE = 'improvement_operation_adapter.ClaudeOperationAdapter.verify'
ALL_CONTROLS = ('compose-preview', 'compose-authorize', 'compose', 'compose-revoke')
CONTROLS_NEEDING_GRANT = {'compose', 'compose-revoke'}
SMUGGLED = ['input_hash', 'definition_hash', 'native_ready', 'operation', 'multiple_tests']
BAD_GENERATIONS = [True, 0, '1']
REFUSED = (PermissionError, ConflictError)


class Hold:
    """Parks a worker thread inside a patched call until the test lets it go."""

    def __init__(self):
        self.reached = threading.Event()
        self.go = threading.Event()

    def stop_here(self, what, limit=15):
        self.reached.set()
        if not self.go.wait(limit):
            raise AssertionError(f'Test did not release {what}')

    def around(self, real, what, *, limit=15, call_first=True):
        """Stand-in for `real` that parks after the real call, or before it when asked."""

        def held(*args, **kwargs):
            if not call_first:
                self.stop_here(what, limit)
                return real(*args, **kwargs)
            value = real(*args, **kwargs)
            self.stop_here(what, limit)
            return value

        return held

    async def wait_reached(self, seconds):
        return await asyncio.to_thread(self.reached.wait, seconds)


def adapter_factory_pausing_at_worker_ready(make_adapter, on_ready):
    """Adapter factory whose stream halts after `worker_ready` and awaits `on_ready` there."""

    class _Paused:
        def __init__(self, inner):
            self._inner = inner

        def verify(self):
            return self._inner.verify()

        async def execute(self, request, receipt, *, on_closing_observations=None):
            source = self._inner.execute(
                request, receipt, on_closing_observations=on_closing_observations
            )
            async with aclosing(source) as stream:
                async for item in stream:
                    yield item
                    if item['body']['type'] == 'worker_ready':
                        await on_ready()

    def build(pin, *, workspace, before_engine_start):
        made = make_adapter(pin, workspace=workspace, before_engine_start=before_engine_start)
        return _Paused(made)

    return build


class ComposeControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = publication.CompositionTests()
        # The borrowed fixture registers its cleanups here, where the event loop lives.
        base.addCleanup = self.addCleanup
        base.setUp()
        self.scaffold = base
        self.owner, self.assets, self.saved = base.owner, base.assets, base.saved
        self.experiment = self.saved['experiment_id']
        self.generation = self.saved['experiment_generation']
        plans = base.execution.plans
        trials = OwnerTrialService(plans.host)
        self.addAsyncCleanup(trials.close)
        self.service = ExperimentService(plans, trials)
        self.addAsyncCleanup(self.service.close)

    # Helpers

    def payload(self, **changes):
        body = {'expected_generation': self.generation, 'event_key': 'owner-compose-facade'}
        body.update(changes)
        return body

    async def control(self, operation, **changes):
        request = self.payload(**changes)
        return await self.service.workflow(self.owner, self.experiment, operation, request)

    async def compose_granted(self, **changes):
        grant = self.saved['authorization_id']
        return await self.control('compose', authorization_id=grant, **changes)

    def stop(self, event_key):
        """Cancel call built from the generation read right now; the caller awaits it."""
        record = self.service.records.get(self.owner, self.experiment)
        return self.service.cancel(
            self.owner,
            self.experiment,
            expected_generation=record['generation'],
            event_key=event_key,
        )

    async def until_phase(self, phase, tries):
        for _ in range(tries):
            if self.service.records.get(self.owner, self.experiment)['phase'] == phase:
                return
            await asyncio.sleep(0.01)

    def watch_finish_stop(self):
        """Event set once the stop starts finishing, plus the patch that sets it."""
        seen = threading.Event()
        real = self.service._finish_stop

        def signalled(*args, **kwargs):
            seen.set()
            return real(*args, **kwargs)

        return seen, patch.object(self.service, '_finish_stop', side_effect=signalled)

    async def close_while_held(self, hold, job):
        """Close the service while `hold` parks `job`; report whether close had to wait."""
        shutting = asyncio.create_task(self.service.close())
        await asyncio.sleep(0.05)
        waited = not shutting.done()
        hold.go.set()
        (outcome,) = await asyncio.gather(job, return_exceptions=True)
        await shutting
        return waited, outcome

    def grant_rows(self):
        return len(self.scaffold.rows('improvement_compose_authorizations'))

    def operations(self):
        return self.scaffold.rows('improvement_operations')

    def refuse_decrypt(self, reason):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(reason))

    def synthetic_native(self, *, qualified=True):
        from improvement_operation_runner import OperationRunner

        # Reuse only the fixture's labelled native controls, then bind its runner to this
        # experiment's own tasks and execution so the product path is not bypassed.
        self.scaffold.service(qualified_storage=qualified)
        execution = self.service.execution
        self.scaffold.execution = execution
        self.service.operation_tasks.runner = OperationRunner(
            execution, adapter_factory=self.scaffold.adapter
        )

    # Request shape and scope

    async def test_request_shapes_are_closed_and_composer_shares_service_parts(self):
        for name in ALL_CONTROLS:
            body = self.payload()
            if name in CONTROLS_NEEDING_GRANT:
                body['authorization_id'] = self.saved['authorization_id']
            try:
                checked = validate(body, name)
            except TrialRequestError:
                checked = None
            self.assertIsNotNone(checked, f'Closed compose control is absent: {name}')
            rejected = [{**body, extra: True} for extra in SMUGGLED]
            rejected += [{**body, 'expected_generation': g} for g in BAD_GENERATIONS]
            for bad in rejected:
                with self.assertRaises(TrialRequestError):
                    validate(bad, name)
        composer = self.service.composer
        self.assertIs(composer.execution, self.service.execution)
        self.assertIs(composer.tasks, self.service.operation_tasks)

    async def test_foreign_scope_is_refused_before_any_native_probe(self):
        grant = self.saved['authorization_id']
        stranger = self.scaffold.f.f.f.host_files.other
        revoke_body = self.payload(authorization_id=grant, expected_generation=1)
        cases = [
            (self.owner, 'foreign-experiment', 'compose', self.payload(authorization_id=grant)),
            (stranger, self.experiment, 'compose', self.payload(authorization_id=grant)),
            (self.owner, 'foreign-experiment', 'compose-revoke', revoke_body),
        ]
        with patch(PROBE, side_effect=AssertionError('Foreign scope cannot probe')):
            for who, target, name, body in cases:
                with self.assertRaises(PermissionError):
                    await self.service.workflow(who, target, name, body)
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    # Preview and consent

    async def test_preview_lists_refs_without_consent_or_native_and_refuses_drift(self):
        before = self.grant_rows()
        source = self.scaffold.f.f.f.host_files.protected
        with patch(PROBE, side_effect=AssertionError('Preview cannot probe')):
            shown = await self.control('compose-preview')
            self.assertEqual(shown['experiment_id'], self.experiment)
            self.assertEqual(len(shown['candidate_refs']), 2)
            self.assertTrue(shown['tuning_refs'])
            self.assertEqual(shown['native_capability'], 'unknown')
            self.assertFalse(shown['business_proof'])
            for key in ['data', 'baseline', 'observations']:
                self.assertNotIn(key, shown)
            self.assertEqual(await self.control('compose-preview'), shown)

            # Once the owner's protected source changes, the next preview has to refuse.
            kept = source.read_bytes()
            source.write_bytes(kept + b'\nThe owner edited this source.\n')
            try:
                with self.assertRaises(REFUSED):
                    await self.control('compose-preview')
            finally:
                source.write_bytes(kept)
        self.assertEqual(self.grant_rows(), before)
        self.assertEqual(self.operations(), [])

    async def test_grant_and_revoke_move_generations_and_cold_reader_cannot_act(self):
        granted = await self.control('compose-authorize')
        grant_id = granted['authorization_id']
        self.assertEqual(granted['experiment_generation'], self.generation)
        self.assertEqual(granted['generation'], 1)

        reader = ComposePermissions.from_existing(self.assets)
        revoke_body = {
            'authorization_id': grant_id,
            'expected_generation': 1,
            'event_key': 'owner-revoke-compose-facade',
        }
        attempts = [
            (reader.preview, 'cold-cannot-preview'),
            (reader.authorize, 'cold-cannot-authorize'),
        ]
        with self.refuse_decrypt('Cold cannot decrypt'):
            # The cold reader may look the grant up, never use it.
            self.assertEqual(reader.get(self.owner, grant_id), granted)
            for act, key in attempts:
                with self.assertRaises(PermissionError):
                    act(
                        self.owner,
                        self.experiment,
                        expected_generation=self.generation,
                        event_key=key,
                    )
            with closing(self.scaffold.store._conn()) as conn, self.assertRaises(PermissionError):
                reader.current(conn, self.owner, grant_id)

            # Revoking works even with the policy off, and a repeat returns the same record.
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='facade-off-before-revoke'
            )
            first_revoke = await self.control('compose-revoke', **revoke_body)
            self.assertEqual((first_revoke['generation'], first_revoke['status']), (2, 'revoked'))
            self.assertEqual(await self.control('compose-revoke', **revoke_body), first_revoke)

        with self.refuse_decrypt('Consent retry cannot decrypt'):
            again = await self.control('compose-authorize')
        self.assertEqual((again['generation'], again['status']), (2, 'revoked'))
        self.assertEqual(reader.get(self.owner, grant_id)['status'], 'revoked')

    # Composing

    async def test_same_event_runs_one_compose_and_stopped_replay_reads_history_only(self):
        self.synthetic_native()
        self.scaffold.raw = json.dumps(self.scaffold.output(), ensure_ascii=False)
        primary, twin = await asyncio.gather(self.compose_granted(), self.compose_granted())
        self.assertEqual(primary, twin)
        self.assertEqual(primary['status'], 'candidate_staged')
        self.assertEqual(self.scaffold.queries, 1)
        with self.assertRaises((PermissionError, ValueError, ConflictError)):
            await self.compose_granted(event_key='different-owner-compose-event')

        halted = await self.stop('stop-facade-after-compose')
        self.assertEqual(halted['current']['phase'], 'cancelled')
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='cold-facade-off-after-compose'
        )
        # A stopped experiment must replay from its history alone.
        blind = patch.object(
            self.service.plans.host,
            '_snapshot_observe',
            side_effect=AssertionError('Stopped history cannot observe'),
        )
        with blind, self.refuse_decrypt('Stopped history cannot decrypt'):
            self.assertEqual(await self.compose_granted(), primary)
        self.assertEqual(self.scaffold.queries, 1)

    async def test_unqualified_storage_keeps_publication_closed(self):
        self.synthetic_native(qualified=False)
        outcome = None
        try:
            outcome = await self.compose_granted()
        except (PermissionError, ValueError, ConflictError):
            pass
        if outcome is not None:
            self.assertEqual(outcome['status'], 'native_incomplete')
        self.scaffold.assert_no_composition()
        self.assertEqual(self.scaffold.queries, 1)

    async def test_unsupported_native_makes_no_operation_and_no_call(self):
        unsupported = patch(PROBE, return_value={'supported': False})
        with patch('improvement_native_formats.input_version', return_value=2), unsupported:
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                await self.compose_granted()
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    async def test_start_interrupted_by_stop_replays_without_dispatching_again(self):
        self.synthetic_native()
        begin = {
            'authorization_id': self.saved['authorization_id'],
            'expected_generation': self.generation,
        }
        opened = await asyncio.to_thread(
            self.service.composer._begin, self.owner, begin, 'owner-compose-facade'
        )
        self.assertIn('operation_id', opened)
        halted = await self.stop('cancel-interrupted-start')
        self.assertEqual(halted['current']['phase'], 'cancelled')
        no_probe = patch(PROBE, side_effect=AssertionError('Replay cannot verify'))
        with self.refuse_decrypt('Interrupted replay cannot decrypt'), no_probe:
            again = await self.compose_granted()
        self.assertEqual(again['status'], 'operation_recorded')
        self.assertEqual(again['operation_id'], opened['operation_id'])
        self.assertEqual(again['operation_status'], 'cancelled')
        self.assertEqual(self.scaffold.queries, 0)

    # Stopping while work is in flight

    async def test_stop_waits_for_parked_preview_then_refuses_it(self):
        builder = self.service.composer.permissions.inputs
        hold = Hold()
        with patch.object(builder, 'build', side_effect=hold.around(builder.build, 'preview')):
            preview = asyncio.create_task(self.control('compose-preview'))
            self.assertTrue(await hold.wait_reached(10))
            stopping = asyncio.create_task(self.stop('stop-blocked-preview'))
            await self.until_phase('stopping', tries=100)
            # The stop has to wait for the parked preview instead of finishing around it.
            self.assertFalse(stopping.done())
            hold.go.set()
            (failure,) = await asyncio.gather(preview, return_exceptions=True)
            self.assertIsInstance(failure, REFUSED)
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
        self.assertEqual(self.operations(), [])

    async def test_stop_holds_until_direct_composer_admission_is_released(self):
        self.synthetic_native()
        permissions = self.service.composer.permissions
        hold = Hold()
        finishing, watch = self.watch_finish_stop()
        admission = patch.object(
            permissions,
            'current',
            side_effect=hold.around(permissions.current, 'composer admission'),
        )
        with admission, watch:
            job = asyncio.create_task(
                self.service.composer.compose(
                    self.owner,
                    self.saved['authorization_id'],
                    expected_generation=self.generation,
                    event_key='direct-composer-owned-scope',
                )
            )
            self.assertTrue(await hold.wait_reached(10))
            stopping = asyncio.create_task(self.stop('stop-direct-composer-scope'))
            finished_early = await asyncio.to_thread(finishing.wait, 2)
            hold.go.set()
            (failure,) = await asyncio.gather(job, return_exceptions=True)
            self.assertIsInstance(failure, REFUSED)
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            self.assertFalse(
                finished_early,
                'Stop must map authorization scope and retain admission ownership',
            )
        self.assertEqual(self.operations(), [])
        self.scaffold.f.assert_no_new_call()

    async def test_stop_cancels_slow_native_run_and_closes_adapter(self):
        self.synthetic_native()
        ready = asyncio.Event()

        async def hang():
            ready.set()
            await asyncio.Future()

        runner = self.service.operation_tasks.runner
        runner.adapter_factory = adapter_factory_pausing_at_worker_ready(
            runner.adapter_factory, hang
        )
        job = asyncio.create_task(self.compose_granted())
        await asyncio.wait_for(ready.wait(), 20)
        halted = await self.stop('stop-slow-native-composer')
        await asyncio.gather(job, return_exceptions=True)
        self.assertEqual(halted['current']['phase'], 'cancelled')
        self.assertEqual(self.scaffold.adapter_closes, 1)
        self.assertEqual(self.service.operation_tasks._tasks, {})
        self.assertEqual(self.operations()[0]['status'], 'cancelled')
        self.scaffold.assert_no_composition()

    async def test_stop_waits_for_late_publication_thread_and_blocks_composition(self):
        self.synthetic_native()
        composer = self.service.composer
        hold = Hold()
        finishing, watch = self.watch_finish_stop()
        late = hold.around(composer._publish, 'publication', limit=20, call_first=False)
        with patch.object(composer, '_publish', side_effect=late), watch:
            job = asyncio.create_task(self.compose_granted())
            self.assertTrue(await hold.wait_reached(30))
            stopping = asyncio.create_task(self.stop('stop-late-compose-publication'))
            finished_early = await asyncio.to_thread(finishing.wait, 1)
            hold.go.set()
            (failure,) = await asyncio.gather(job, return_exceptions=True)
            self.assertIsInstance(failure, REFUSED)
            self.assertEqual((await stopping)['current']['phase'], 'cancelled')
            self.assertFalse(finished_early)
        self.scaffold.assert_no_composition()
        self.assertEqual(self.scaffold.queries, 1)

    # Closing while work is in flight

    async def test_closing_during_slow_authorize_leaves_no_late_grant(self):
        builder = self.service.composer.permissions.inputs
        hold = Hold()
        before = self.grant_rows()
        parked = hold.around(builder.build, 'consent build')
        with patch.object(builder, 'build', side_effect=parked):
            job = asyncio.create_task(self.control('compose-authorize'))
            self.assertTrue(await hold.wait_reached(10))
            waited, failure = await self.close_while_held(hold, job)
            self.assertTrue(waited)
            self.assertIsInstance(failure, RuntimeError)
        self.assertEqual(
            self.grant_rows(),
            before,
            'Closing a live owner cannot commit consent from its drained worker',
        )

    async def test_closing_at_final_consent_fence_rolls_the_new_grant_back(self):
        permissions = self.service.composer.permissions
        before = self.grant_rows()
        inserted = threading.Event()
        hold = Hold()
        real_event = self.assets._event
        real_fence = permissions._fence

        def record_event(connection, principal, key, operation, payload, result):
            real_event(connection, principal, key, operation, payload, result)
            if operation == 'compose_authorize':
                inserted.set()

        def fence_then_park(*args, **kwargs):
            # Only the fence that runs once the grant row exists is held.
            checked = real_fence(*args, **kwargs)
            if inserted.is_set():
                hold.stop_here('final consent fence', 15)
            return checked

        events = patch.object(self.assets, '_event', side_effect=record_event)
        with events, patch.object(permissions, '_fence', side_effect=fence_then_park):
            job = asyncio.create_task(self.control('compose-authorize'))
            self.assertTrue(await hold.wait_reached(10))
            waited, failure = await self.close_while_held(hold, job)
            self.assertTrue(waited)
            self.assertIsInstance(failure, RuntimeError)
        self.assertEqual(
            self.grant_rows(),
            before,
            'Final source/current revalidation must recheck concrete owner lifetime before committing consent',
        )

    async def test_closing_drains_preview_thread_and_drops_its_late_result(self):
        builder = self.service.composer.permissions.inputs
        hold = Hold()
        parked = hold.around(builder.build, 'preview thread', call_first=False)
        with patch.object(builder, 'build', side_effect=parked):
            job = asyncio.create_task(self.control('compose-preview'))
            self.assertTrue(await hold.wait_reached(10))
            waited, failure = await self.close_while_held(hold, job)
            self.assertTrue(waited, 'Owner must drain the blocked preview')
            self.assertIsInstance(failure, RuntimeError, 'Closed owner cannot return late preview')
        self.assertTrue(self.service.composer._closed)


if __name__ == '__main__':
    unittest.main()
