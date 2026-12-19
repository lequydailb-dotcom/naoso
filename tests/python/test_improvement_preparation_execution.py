"""Version 3 preparation runs through the real trial runner, storage and usage ledger.

Only the worker is fake: it replays a fixed stream of protocol packets, so every
check below exercises NAOTA's own lifetime, refund and result bookkeeping.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import subprocess
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

import test_improvement_preparation as preparation_base
from test_improvement_experiment_execution import _REAL_POPEN, _REAL_RUN, _acl_only
import improvement_store as IM
import improvement_evaluation as EVAL
import usage_store as US
import usage_index as UI
from agent_ledger import CallLedger
from improvement_trial_runner import TrialRunner
from improvement_trial_tasks import TrialTasks
from improvement_trial_views import read_trial

PLAN_ID = 'association-experiment'
CAPABILITY = 'c' * 64
SESSION = 'synthetic-preparation'
INCOMPLETE_RECEIPT = {'label': 'synthetic-incomplete'}


def _usage_redirects(state_dir):
    """Every usage-ledger global pointed at a private folder for one test."""
    events = state_dir / 'events.jsonl'
    return (
        (US, '_PATH', state_dir / 'usage.json'),
        (US, '_EVENTS_PATH', events),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', events),
        (UI, 'DB_PATH', state_dir / 'index.db'),
        (UI, '_claude_dir', lambda: str(state_dir / 'empty-native')),
        (UI, '_codex_dir', lambda: str(state_dir / 'empty-codex')),
    )


def _acl_guard(real):
    """Let only Windows ACL commands through to the real subprocess call."""
    return lambda *args, **kwargs: _acl_only(real, *args, **kwargs)


def _engine_events(model):
    """The engine half of the fake run: init, one usage sample, an artifact, a receipt."""
    artifact = '{"value":"synthetic preparation baseline"}\r\n'
    sample = dict.fromkeys(('cache_read_input_tokens', 'cache_creation_input_tokens'), 0)
    sample.update(input_tokens=3, output_tokens=2)
    return [
        {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': SESSION}},
        {
            'type': 'observation',
            'model': model,
            'message_id': f'{SESSION}-request',
            'session_id': SESSION,
            'usage': sample,
        },
        {
            'type': 'artifact',
            'content': artifact,
            'hash': hashlib.sha256(artifact.encode()).hexdigest(),
        },
        {
            'type': 'installation_receipt',
            'receipt': dict(INCOMPLETE_RECEIPT),
            'hash': IM._hash(INCOMPLETE_RECEIPT),
        },
        {
            'type': 'terminal',
            'subtype': 'success',
            'is_error': False,
            'artifact_status': 'observed',
        },
    ]


class PreparationExecutionTests(unittest.IsolatedAsyncioTestCase):
    # setUp and factory are borrowed by other test classes, so they must only lean on
    # module-level helpers and the attributes they set themselves.
    def setUp(self, repeat_policy='feasibility'):
        self.f = preparation_base.PreparationTests()
        self.f.setUp(repeat_policy=repeat_policy)
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.host = self.f.host
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        usage_dir = self.f.f.f.root / 'preparation-usage'
        usage_dir.mkdir()
        for target, attribute, replacement in _usage_redirects(usage_dir):
            self.stack.enter_context(patch.object(target, attribute, replacement))
        for name, real in (('subprocess.run', _REAL_RUN), ('subprocess.Popen', _REAL_POPEN)):
            self.stack.enter_context(patch(name, side_effect=_acl_guard(real)))
        self.f.freeze()
        self.admitted = self.f.admit()
        self.trials = self.f.service().trials
        self.closed = False
        self.starts = 0

    def factory(self, pin, *, workspace_root, before_engine_start):
        case = self

        class ScriptedWorker:
            def verify(self):
                return {'supported': True, 'capability_hash': CAPABILITY}

            async def execute(self, native_request, workspace):
                ids = {name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')}

                def frame(seq, kind, **body):
                    return {'version': 1, 'sequence': seq, 'type': kind, **ids, **body}

                try:
                    case.workspace_path = Path(workspace['path'])
                    staged = case.trials.workspace.validate(workspace)
                    case.assertEqual(
                        staged['assets'][0]['content'].encode(), case.f.f.f.skill.read_bytes()
                    )
                    yield frame(1, 'worker_ready', capability_hash=CAPABILITY)
                    if getattr(case, 'pause_before_start', False):
                        case.start_entered.set()
                        await case.start_release.wait()
                    await before_engine_start()
                    case.starts += 1
                    trial = case.trials.get(case.owner, case.admitted.trial_id)
                    ledger_row = CallLedger(case.assets.store).get(trial['attempts'][0]['call_id'])
                    case.assertIsNotNone(ledger_row['engine_at'])
                    yield frame(2, 'engine_start_requested')
                    for seq, event in enumerate(_engine_events(pin['model']), start=3):
                        yield frame(seq, 'engine_event', event=event)
                    yield frame(8, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    case.closed = True

        return ScriptedWorker()

    def _runner(self):
        return TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )

    def _stop(self, event_key, generation):
        self.f.plans.records.begin_stop(
            self.owner,
            PLAN_ID,
            kind='cancelled',
            reason='owner_requested',
            expected_generation=generation,
            event_key=event_key,
        )

    def _row_count(self, sql, *params):
        with closing(self.assets.store._conn()) as db:
            return db.execute(sql, params).fetchone()[0]

    def _call_row(self, result):
        return CallLedger(self.assets.store).get(result['attempts'][0]['call_id'])

    async def test_real_preparation_result_keeps_exact_lineage_unknowns_and_cold_history(self):
        runner = self._runner()
        trial_id = self.admitted.trial_id
        result = await runner.run(self.owner, trial_id)
        self.assertEqual(result['status'], 'completed', result)
        self.assertTrue(self.closed)

        report = result['result']
        lineage = self.admitted.request['preparation']
        self.assertEqual(report['version'], 3)
        self.assertEqual(report['request_hash'], IM._hash(self.admitted.request))
        self.assertEqual(report['preparation_lineage'], lineage)
        self.assertNotIn('experiment_lineage', report)
        self.assertNotIn('execution_records', {check['id'] for check in report['mandatory']})
        self.assertIn(report['verdict'], ('unknown', 'fail'))
        usage = report['usage']
        self.assertEqual((usage['tokens_in'], usage['tokens_out']), (3, 2))
        self.assertIsNone(usage['requests'])
        self.assertEqual(usage['coverage']['status'], 'partial')

        # A second run replays the stored result instead of starting the engine again.
        self.assertEqual((await runner.run(self.owner, trial_id))['result'], report)
        self.assertEqual(self.starts, 1)

        preparation = self.f.service()
        self.assertTrue(
            callable(getattr(preparation, 'complete', None)),
            'Actual preparation completion is absent',
        )
        complete_args = (self.owner, PLAN_ID)
        complete_kwargs = {
            'expected_generation': 2,
            'event_key': 'owner-complete-baseline-preparation',
        }
        lock = self.trials.workspace.acquire_brain_execution(self.owner.brain_id)
        self.assertIsNotNone(lock)
        try:
            with self.assertRaises(IM.ConflictError):
                await asyncio.to_thread(preparation.complete, *complete_args, **complete_kwargs)
        finally:
            lock.close()
        sealed = await asyncio.to_thread(preparation.complete, *complete_args, **complete_kwargs)
        self.assertEqual((sealed['phase'], sealed['generation']), ('proposing', 3))
        refs = sealed['result_refs']
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]['trial_id'], trial_id)
        self.assertEqual(refs[0]['result_hash'], IM._hash(report))

        # Replaying completion after a stop must come from the ledger, never from the blob.
        self._stop('stop-after-preparation-result', 3)
        no_decrypt = AssertionError('Completion replay cannot decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            self.assertEqual(preparation.complete(*complete_args, **complete_kwargs), sealed)
        self.assertEqual(self.trials.read_result(self.owner, trial_id, 1), report)
        view = read_trial(self.assets, self.owner, trial_id)
        self.assertEqual(view['preparation_lineage'], lineage)
        from improvement_private_review import PrivateReview

        review = PrivateReview(
            self.assets,
            pack_state_dir=self.f.f.f.root / 'packs',
            fixture_observer=self.host.fixture_observer,
        )
        self.assertTrue(review.artifact(self.owner, trial_id, 1))

    async def test_stop_before_engine_marker_refunds_actual_preparation_without_query(self):
        self.pause_before_start = True
        self.start_entered = asyncio.Event()
        self.start_release = asyncio.Event()
        running = asyncio.create_task(self._runner().run(self.owner, self.admitted.trial_id))
        try:
            await asyncio.wait_for(self.start_entered.wait(), 10)
            await asyncio.to_thread(self._stop, 'stop-before-preparation-marker', 2)
        finally:
            self.start_release.set()
        result = await asyncio.wait_for(running, 10)
        self.assertEqual(result['status'], 'not_run', result)
        self.assertEqual(self.starts, 0)
        self.assertTrue(self.closed)
        ledger_row = self._call_row(result)
        self.assertEqual(ledger_row['status'], 'refunded')
        self.assertIsNone(ledger_row['engine_at'])
        self.assertFalse(self.workspace_path.exists())

    async def test_stop_during_real_checker_prevents_late_preparation_result(self):
        runner = self._runner()
        checker_running = asyncio.Event()
        let_checker_finish = threading.Event()
        loop = asyncio.get_running_loop()
        real_evaluate = EVAL.evaluate_trial

        def held_checker(*args, **kwargs):
            loop.call_soon_threadsafe(checker_running.set)
            if not let_checker_finish.wait(10):
                raise AssertionError('Synthetic checker not released')
            return real_evaluate(*args, **kwargs)

        with patch.object(EVAL, 'evaluate_trial', side_effect=held_checker):
            running = asyncio.create_task(runner.run(self.owner, self.admitted.trial_id))
            try:
                await asyncio.wait_for(checker_running.wait(), 10)
                await asyncio.to_thread(self._stop, 'stop-during-preparation-checker', 2)
            finally:
                let_checker_finish.set()
            result = await asyncio.wait_for(running, 10)
        self.assertEqual(result['status'], 'unknown', result)
        self.assertIsNone(result['result'])
        self.assertEqual(self.starts, 1)
        self.assertTrue(self.closed)
        self.assertEqual(self._call_row(result)['status'], 'interrupted')
        self.assertFalse(self.workspace_path.exists())
        stored_results = self._row_count(
            'SELECT count(*) FROM improvement_trial_results WHERE trial_id=?',
            self.admitted.trial_id,
        )
        self.assertEqual(stored_results, 0)

    async def test_existing_dispatcher_owns_the_exact_preparation_admission_without_second_call(
        self,
    ):
        runner = self._runner()
        dispatcher = TrialTasks(self.trials, runner)
        try:
            await dispatcher.start(
                self.owner, self.admitted.request, event_key=self.admitted.reserve_event_key
            )
            entry = dispatcher._tasks.get((self.owner.brain_id, self.admitted.trial_id))
            if entry is not None:
                await asyncio.wait_for(asyncio.shield(entry[1]), 10)
            result = await runner._response(self.owner, self.admitted.trial_id)
            self.assertEqual(result['status'], 'completed', result)
            self.assertEqual(result['result']['version'], 3)
            self.assertEqual(self.starts, 1)
            self.assertTrue(self.closed)
            self.assertEqual(self._row_count('SELECT count(*) FROM agent_calls'), 1)
            self.assertEqual(self._row_count('SELECT count(*) FROM improvement_trials'), 1)
        finally:
            await dispatcher.close()


if __name__ == '__main__':
    unittest.main()
