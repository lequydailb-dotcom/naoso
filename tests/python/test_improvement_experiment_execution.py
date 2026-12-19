"""A version-2 baseline driven end to end.

The trial runner, workspace, encryption and usage accounting are the real ones; only the
engine packets are synthetic.

Other test files import ``ExperimentExecutionTests`` as a fixture and reuse ``_acl_only``,
``_REAL_RUN`` and ``_REAL_POPEN``, so those names and the fixture attributes they read
(``h``, ``owner``, ``assets``, ``host``, ``stack``, ``trials``, ``trial``, ``executed``,
``closed``, ``factory``, ``workspace_path``) stay as they are.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import json
import subprocess
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

import test_improvement_experiment_lineage as fixtures
import improvement_store as IM
import improvement_evaluation as EVAL
import usage_store as US
import usage_index as UI
from agent_ledger import CallLedger
from improvement_trial_runner import TrialRunner
from improvement_trials import TrialStore
from improvement_experiment_admission import ExperimentAdmission
from improvement_claude import ClaudeTrialAdapter

# Captured before any test patches them, so the ACL guard can still reach the real calls.
_REAL_RUN, _REAL_POPEN = subprocess.run, subprocess.Popen

ACL_COMMANDS = {'whoami', 'whoami.exe', 'icacls', 'icacls.exe'}
EXPERIMENT_ID = 'association-experiment'
SUPPORTED = {'supported': True, 'capability_hash': 'd' * 64}


def _acl_only(initial, command, *args, **kwargs):
    """Let only the workspace ACL helpers through to ``initial``; anything else fails."""
    if Path(command[0]).name.lower() not in ACL_COMMANDS:
        raise AssertionError('Only disposable workspace ACL metadata commands are permitted')
    return initial(command, *args, **kwargs)


def synthetic_engine_events(model):
    """Engine events of a short successful run that leaves an unverifiable installation."""
    artifact_text = '{"value":"synthetic baseline"}\r\n'
    receipt = {'label': 'synthetic-incomplete'}
    session_id = 'synthetic-b-execution'
    return [
        {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': session_id}},
        {
            'type': 'observation',
            'model': model,
            'message_id': 'synthetic-b-request',
            'session_id': session_id,
            'usage': {
                'input_tokens': 3,
                'output_tokens': 2,
                'cache_read_input_tokens': 0,
                'cache_creation_input_tokens': 0,
            },
        },
        {
            'type': 'artifact',
            'content': artifact_text,
            'hash': hashlib.sha256(artifact_text.encode()).hexdigest(),
        },
        {'type': 'installation_receipt', 'receipt': receipt, 'hash': IM._hash(receipt)},
        {
            'type': 'terminal',
            'subtype': 'success',
            'is_error': False,
            'artifact_status': 'observed',
        },
    ]


class ExperimentExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = fixtures.LineageTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.owner = self.h.owner
        self.assets = self.h.assets
        self.host = self.h.h.host
        self.source = self.h.h.f
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.isolate_usage_state(self.source.root / 'usage-state')
        self.stack.enter_context(
            patch('subprocess.run', side_effect=lambda *a, **kw: _acl_only(_REAL_RUN, *a, **kw))
        )
        self.stack.enter_context(
            patch('subprocess.Popen', side_effect=lambda *a, **kw: _acl_only(_REAL_POPEN, *a, **kw))
        )

        self.trials = TrialStore(self.assets)
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=SUPPORTED):
            admitted = ExperimentAdmission(self.h.h.plans()).admit(
                self.owner,
                EXPERIMENT_ID,
                self.h.comparison['id'],
                self.h.request['lineage']['cell_position'],
                expected_generation=self.h.frozen['generation'],
                event_key='e2e-admit-baseline-v2',
            )
        self.h.request = admitted.request
        self.trial = self.trials.get(self.owner, admitted.trial_id)
        self.executed = 0
        self.closed = False

    def isolate_usage_state(self, state_dir):
        """Send every usage file and native log lookup into a private empty folder."""
        state_dir.mkdir()
        events_file = state_dir / 'usage-events.jsonl'
        replacements = (
            (US, '_PATH', state_dir / 'usage.json'),
            (US, '_EVENTS_PATH', events_file),
            (US, '_TELEMETRY_ERRORS', {}),
            (UI, '_EVENTS_PATH', events_file),
            (UI, 'DB_PATH', state_dir / 'usage_index.db'),
            (UI, '_claude_dir', lambda: str(state_dir / 'empty-native')),
            (UI, '_codex_dir', lambda: str(state_dir / 'empty-codex')),
        )
        for module, attribute, value in replacements:
            self.stack.enter_context(patch.object(module, attribute, value))

    def runner(self):
        return TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )

    def factory(self, pin, *, workspace_root, before_engine_start):
        """Adapter factory handed to the runner; it checks the workspace, then replays events."""
        test = self

        class SyntheticAdapter:
            def verify(self):
                return dict(SUPPORTED)

            async def execute(self, native_request, workspace):
                test.executed += 1
                identity = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}

                def packet(sequence, kind, **fields):
                    return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

                try:
                    test.workspace_path = Path(workspace['path'])
                    manifest = test.trials.workspace.validate(workspace)
                    installed = manifest['assets'][0]['content'].encode()
                    test.assertEqual(installed, test.source.skill.read_bytes())
                    test.assertEqual(manifest['bundle_hash'], test.h.value['base_bundle_hash'])
                    yield packet(1, 'worker_ready', capability_hash='d' * 64)

                    await before_engine_start()
                    # By now the runner must have stored the request and opened a ledger call.
                    active = await asyncio.to_thread(
                        test.trials.get, test.owner, native_request['trial_id']
                    )
                    test.assertEqual(active['request']['version'], 2)
                    test.assertEqual(active['request']['lineage'], test.h.request['lineage'])
                    call = CallLedger(test.assets.store).get(active['attempts'][0]['call_id'])
                    test.assertIsNotNone(call['engine_at'])
                    yield packet(2, 'engine_start_requested')

                    events = synthetic_engine_events(pin['model'])
                    for sequence, event in enumerate(events, 3):
                        yield packet(sequence, 'engine_event', event=event)
                    yield packet(8, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    test.closed = True

        return SyntheticAdapter()

    async def test_actual_v2_baseline_end_to_end_preserves_lineage_usage_and_unknowns(self):
        runner = self.runner()
        trial_id = self.trial['trial_id']
        outcome = await runner.run(self.owner, trial_id)
        self.assertEqual(outcome['status'], 'completed', outcome)
        self.assertTrue(self.closed)
        self.assertEqual(self.executed, 1)

        report = outcome['result']
        self.assertEqual(report['version'], 2)
        self.assertEqual(report['request_hash'], IM._hash(self.h.request))
        self.assertEqual(report['experiment_lineage'], self.h.request['lineage'])
        self.assertNotIn('execution_records', {check['id'] for check in report['mandatory']})
        self.assertIn(report['verdict'], ('unknown', 'fail'))
        usage = report['usage']
        self.assertEqual((usage['tokens_in'], usage['tokens_out']), (3, 2))
        self.assertIsNone(usage['requests'])
        self.assertEqual(usage['coverage']['status'], 'partial')

        # Running again replays the stored report instead of executing a second time.
        replay = await runner.run(self.owner, trial_id)
        self.assertEqual(replay['result'], report)
        self.assertEqual(self.executed, 1)

        self.h.h.plans().select(
            self.owner,
            EXPERIMENT_ID,
            'keep_base',
            ordinal=None,
            expected_generation=self.h.frozen['generation'],
            event_key='stop-after-technical-v2-result',
        )
        self.assertEqual(self.trials.read_result(self.owner, trial_id, 1), report)
        from improvement_private_review import PrivateReview

        review = PrivateReview(
            self.assets,
            pack_state_dir=self.source.root / 'packs',
            fixture_observer=self.host.fixture_observer,
        )
        self.assertTrue(review.artifact(self.owner, trial_id, 1))

    async def test_halt_during_actual_checker_work_blocks_late_outcome_and_settles_usage(self):
        runner = self.runner()
        checker_entered = asyncio.Event()
        release_checker = threading.Event()
        loop = asyncio.get_running_loop()
        real_evaluate = EVAL.evaluate_trial

        def checker_waiting_for_release(*args, **kwargs):
            loop.call_soon_threadsafe(checker_entered.set)
            if not release_checker.wait(10):
                raise AssertionError('Synthetic checker ownership was not released')
            return real_evaluate(*args, **kwargs)

        trial_id = self.trial['trial_id']
        with patch.object(EVAL, 'evaluate_trial', side_effect=checker_waiting_for_release):
            running = asyncio.create_task(runner.run(self.owner, trial_id))
            try:
                await asyncio.wait_for(checker_entered.wait(), 10)
                await asyncio.to_thread(
                    self.h.h.h.records().begin_stop,
                    self.owner,
                    EXPERIMENT_ID,
                    kind='cancelled',
                    reason='owner_requested',
                    expected_generation=self.h.frozen['generation'],
                    event_key='stop-during-v2-checker',
                )
            finally:
                release_checker.set()
            outcome = await asyncio.wait_for(running, 10)

        # A stop after the query keeps the existing abort rule: the outcome stays unknown.
        self.assertEqual(outcome['status'], 'unknown')
        self.assertIsNone(outcome['result'])
        self.assertEqual(self.executed, 1)
        self.assertTrue(self.closed)
        with closing(self.assets.store._conn()) as connection:
            stored_results = connection.execute(
                'SELECT COUNT(*) FROM improvement_trial_results WHERE trial_id=?', (trial_id,)
            ).fetchone()[0]
            self.assertEqual(stored_results, 0)
        call = CallLedger(self.assets.store).get(outcome['attempts'][0]['call_id'])
        self.assertEqual(call['status'], 'interrupted')
        self.assertFalse(self.workspace_path.exists())


if __name__ == '__main__':
    unittest.main()
