"""Solver lifetime, storage and usage for v3, fed only with made-up worker packets."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import subprocess
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

import test_improvement_preparation as fixture_module
from test_improvement_experiment_execution import _acl_only, _REAL_RUN, _REAL_POPEN
import improvement_store as improvement_store_mod
import improvement_evaluation as eval_mod
import usage_store as US
import usage_index as UI
from agent_ledger import CallLedger
from improvement_trial_runner import TrialRunner
from improvement_trial_tasks import TrialTasks
from improvement_trial_views import read_trial


class PreparationExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self, repeat_policy='feasibility'):
        self.f = fixture_module.PreparationTests()
        self.f.setUp(repeat_policy=repeat_policy)
        self.addCleanup(self.f.doCleanups)
        self.owner, self.assets, self.host = self.f.owner, self.f.assets, self.f.host
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        condition = self.f.f.f.root / 'preparation-usage'
        condition.mkdir()
        for obj, label, item_value in (
            (US, '_PATH', condition / 'usage.json'),
            (US, '_EVENTS_PATH', condition / 'events.jsonl'),
            (US, '_TELEMETRY_ERRORS', {}),
            (UI, '_EVENTS_PATH', condition / 'events.jsonl'),
            (UI, 'DB_PATH', condition / 'index.db'),
            (UI, '_claude_dir', lambda: str(condition / 'empty-native')),
            (UI, '_codex_dir', lambda: str(condition / 'empty-codex')),
        ):
            self.stack.enter_context(patch.object(obj, label, item_value))
        self.stack.enter_context(
            patch(
                'subprocess.run',
                side_effect=lambda *positional, **named: _acl_only(_REAL_RUN, *positional, **named),
            )
        )
        self.stack.enter_context(
            patch(
                'subprocess.Popen',
                side_effect=lambda *positional, **named: _acl_only(
                    _REAL_POPEN, *positional, **named
                ),
            )
        )
        self.f.freeze()
        self.admitted = self.f.admit()
        self.trials = self.f.service().trials
        self.closed = False
        self.starts = 0

    def factory(self, pin, *, workspace_root, before_engine_start):
        test = self

        class SyntheticAdapter:
            def verify(self):
                return {'supported': True, 'capability_hash': 'c' * 64}

            async def execute(self, native_request, workspace):
                ident_info = {
                    lookup_key: workspace[lookup_key]
                    for lookup_key in ('trial_id', 'attempt', 'input_hash')
                }

                def frame(sequence, kind, **fields):
                    return {
                        'version': 1,
                        'sequence': sequence,
                        'type': kind,
                        **ident_info,
                        **fields,
                    }

                try:
                    test.workspace_path = Path(workspace['path'])
                    spec = test.trials.workspace.validate(workspace)
                    test.assertEqual(
                        spec['assets'][0]['content'].encode(), test.f.f.f.skill.read_bytes()
                    )
                    yield frame(1, 'worker_ready', capability_hash='c' * 64)
                    if getattr(test, 'pause_before_start', False):
                        test.start_entered.set()
                        await test.start_release.wait()
                    await before_engine_start()
                    test.starts += 1
                    present = test.trials.get(test.owner, test.admitted.trial_id)
                    invocation = CallLedger(test.assets.store).get(
                        present['attempts'][0]['call_id']
                    )
                    test.assertIsNotNone(invocation['engine_at'])
                    yield frame(2, 'engine_start_requested')
                    asset_record = '{"value":"synthetic preparation baseline"}\r\n'
                    for sequence, occurrence in enumerate(
                        [
                            {
                                'type': 'native_system',
                                'subtype': 'init',
                                'data': {'session_id': 'synthetic-preparation'},
                            },
                            {
                                'type': 'observation',
                                'model': pin['model'],
                                'message_id': 'synthetic-preparation-request',
                                'session_id': 'synthetic-preparation',
                                'usage': {
                                    'input_tokens': 3,
                                    'output_tokens': 2,
                                    'cache_read_input_tokens': 0,
                                    'cache_creation_input_tokens': 0,
                                },
                            },
                            {
                                'type': 'artifact',
                                'content': asset_record,
                                'hash': hashlib.sha256(asset_record.encode()).hexdigest(),
                            },
                            {
                                'type': 'installation_receipt',
                                'receipt': {'label': 'synthetic-incomplete'},
                                'hash': improvement_store_mod._hash(
                                    {'label': 'synthetic-incomplete'}
                                ),
                            },
                            {
                                'type': 'terminal',
                                'subtype': 'success',
                                'is_error': False,
                                'artifact_status': 'observed',
                            },
                        ],
                        3,
                    ):
                        yield frame(sequence, 'engine_event', event=occurrence)
                    yield frame(8, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    test.closed = True

        return SyntheticAdapter()

    async def test_genuine_preparation_result_holds_exact_lineage_unknowns_and_fresh_history(self):
        exec_runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )
        outcome = await exec_runner.run(self.owner, self.admitted.trial_id)
        self.assertEqual(outcome['status'], 'completed', outcome)
        self.assertTrue(self.closed)
        summary = outcome['result']
        self.assertEqual(summary['version'], 3)
        self.assertEqual(
            summary['request_hash'], improvement_store_mod._hash(self.admitted.request)
        )
        self.assertEqual(summary['preparation_lineage'], self.admitted.request['preparation'])
        self.assertNotIn('experiment_lineage', summary)
        self.assertNotIn('execution_records', {db_row['id'] for db_row in summary['mandatory']})
        self.assertIn(summary['verdict'], ('unknown', 'fail'))
        self.assertEqual((summary['usage']['tokens_in'], summary['usage']['tokens_out']), (3, 2))
        self.assertIsNone(summary['usage']['requests'])
        self.assertEqual(summary['usage']['coverage']['status'], 'partial')
        self.assertEqual(
            (await exec_runner.run(self.owner, self.admitted.trial_id))['result'], summary
        )
        self.assertEqual(self.starts, 1)
        svc = self.f.service()
        self.assertTrue(
            callable(getattr(svc, 'complete', None)), 'Actual preparation completion is absent'
        )
        held = self.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(held)
        try:
            with self.assertRaises(improvement_store_mod.ConflictError):
                await asyncio.to_thread(
                    svc.complete,
                    self.owner,
                    'association-experiment',
                    expected_generation=2,
                    event_key='owner-complete-baseline-preparation',
                )
        finally:
            held.close()
        sealed = await asyncio.to_thread(
            svc.complete,
            self.owner,
            'association-experiment',
            expected_generation=2,
            event_key='owner-complete-baseline-preparation',
        )
        self.assertEqual((sealed['phase'], sealed['generation']), ('proposing', 3))
        self.assertEqual(len(sealed['result_refs']), 1)
        self.assertEqual(sealed['result_refs'][0]['trial_id'], self.admitted.trial_id)
        self.assertEqual(
            sealed['result_refs'][0]['result_hash'], improvement_store_mod._hash(summary)
        )
        self.f.plans.records.begin_stop(
            self.owner,
            'association-experiment',
            kind='cancelled',
            reason='owner_requested',
            expected_generation=3,
            event_key='stop-after-preparation-result',
        )
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Completion replay cannot decrypt'),
        ):
            self.assertEqual(
                svc.complete(
                    self.owner,
                    'association-experiment',
                    expected_generation=2,
                    event_key='owner-complete-baseline-preparation',
                ),
                sealed,
            )
        self.assertEqual(self.trials.read_result(self.owner, self.admitted.trial_id, 1), summary)
        projection = read_trial(self.assets, self.owner, self.admitted.trial_id)
        self.assertEqual(projection['preparation_lineage'], self.admitted.request['preparation'])
        from improvement_private_review import PrivateReview

        hidden = PrivateReview(
            self.assets,
            pack_state_dir=self.f.f.f.root / 'packs',
            fixture_observer=self.host.fixture_observer,
        )
        self.assertTrue(hidden.artifact(self.owner, self.admitted.trial_id, 1))

    async def test_stop_before_engine_flag_refunds_actual_preparation_without_query(self):
        self.pause_before_start = True
        self.start_entered, self.start_release = asyncio.Event(), asyncio.Event()
        exec_runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )
        job = asyncio.create_task(exec_runner.run(self.owner, self.admitted.trial_id))
        try:
            await asyncio.wait_for(self.start_entered.wait(), 10)
            await asyncio.to_thread(
                self.f.plans.records.begin_stop,
                self.owner,
                'association-experiment',
                kind='cancelled',
                reason='owner_requested',
                expected_generation=2,
                event_key='stop-before-preparation-marker',
            )
        finally:
            self.start_release.set()
        outcome = await asyncio.wait_for(job, 10)
        self.assertEqual(outcome['status'], 'not_run', outcome)
        self.assertEqual(self.starts, 0)
        self.assertTrue(self.closed)
        invocation = CallLedger(self.assets.store).get(outcome['attempts'][0]['call_id'])
        self.assertEqual(invocation['status'], 'refunded')
        self.assertIsNone(invocation['engine_at'])
        self.assertFalse(self.workspace_path.exists())

    async def test_stop_during_genuine_checker_stops_tardy_preparation_result(self):
        exec_runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )
        began, let_go = asyncio.Event(), threading.Event()
        event_loop, evaluate = asyncio.get_running_loop(), eval_mod.evaluate_trial

        def checker(*positional, **named):
            event_loop.call_soon_threadsafe(began.set)
            if not let_go.wait(10):
                raise AssertionError('Synthetic checker not released')
            return evaluate(*positional, **named)

        with patch.object(eval_mod, 'evaluate_trial', side_effect=checker):
            job = asyncio.create_task(exec_runner.run(self.owner, self.admitted.trial_id))
            try:
                await asyncio.wait_for(began.wait(), 10)
                await asyncio.to_thread(
                    self.f.plans.records.begin_stop,
                    self.owner,
                    'association-experiment',
                    kind='cancelled',
                    reason='owner_requested',
                    expected_generation=2,
                    event_key='stop-during-preparation-checker',
                )
            finally:
                let_go.set()
            outcome = await asyncio.wait_for(job, 10)
        self.assertEqual(outcome['status'], 'unknown', outcome)
        self.assertIsNone(outcome['result'])
        self.assertEqual(self.starts, 1)
        self.assertTrue(self.closed)
        invocation = CallLedger(self.assets.store).get(outcome['attempts'][0]['call_id'])
        self.assertEqual(invocation['status'], 'interrupted')
        self.assertFalse(self.workspace_path.exists())
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute(
                    'SELECT count(*) FROM improvement_trial_results WHERE trial_id=?',
                    (self.admitted.trial_id,),
                ).fetchone()[0],
                0,
            )

    async def test_present_dispatcher_owns_the_exact_preparation_admission_without_second_call(
        self,
    ):
        exec_runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )
        jobs = TrialTasks(self.trials, exec_runner)
        try:
            await jobs.start(
                self.owner, self.admitted.request, event_key=self.admitted.reserve_event_key
            )
            claimed = jobs._tasks.get((self.owner.brain_id, self.admitted.trial_id))
            if claimed is not None:
                await asyncio.wait_for(asyncio.shield(claimed[1]), 10)
            outcome = await exec_runner._response(self.owner, self.admitted.trial_id)
            self.assertEqual(outcome['status'], 'completed', outcome)
            self.assertEqual(outcome['result']['version'], 3)
            self.assertEqual(self.starts, 1)
            self.assertTrue(self.closed)
            with closing(self.assets.store._conn()) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM agent_calls').fetchone()[0], 1)
                self.assertEqual(
                    conn.execute('SELECT count(*) FROM improvement_trials').fetchone()[0], 1
                )
        finally:
            await jobs.close()


if __name__ == '__main__':
    unittest.main()
