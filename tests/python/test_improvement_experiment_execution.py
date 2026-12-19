"""Run a version-2 baseline trial from admission to stored result.

Everything here is the real machinery (trial runner, disposable workspace, encryption,
usage accounting) except the engine itself, whose packets are replayed from a script.

This module doubles as a fixture. Other test files build ``ExperimentExecutionTests``
directly and import ``_acl_only``, ``_REAL_RUN`` and ``_REAL_POPEN``; they also read the
attributes ``h``, ``owner``, ``assets``, ``host``, ``stack``, ``trials``, ``trial``,
``executed``, ``closed``, ``factory`` and ``workspace_path``. Keep all of those names.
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

import improvement_evaluation as EVAL
import improvement_store as IM
import test_improvement_experiment_lineage as fixtures
import usage_index as UI
import usage_store as US
from agent_ledger import CallLedger
from improvement_claude import ClaudeTrialAdapter
from improvement_experiment_admission import ExperimentAdmission
from improvement_trial_runner import TrialRunner
from improvement_trials import TrialStore

# Saved at import time, before any case swaps them out, so the guard can call the originals.
_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen

EXPERIMENT = 'association-experiment'
CAPABILITY = {'supported': True, 'capability_hash': 'd' * 64}
PERMITTED_PROGRAMS = frozenset({'whoami', 'whoami.exe', 'icacls', 'icacls.exe'})
REPLAYED_SESSION = 'synthetic-b-execution'
REPLAYED_ARTIFACT = '{"value":"synthetic baseline"}\r\n'


def _acl_only(initial, command, *args, **kwargs):
    """Forward to ``initial`` only for the workspace permission tools; refuse the rest."""
    program = Path(command[0]).name.lower()
    if program in PERMITTED_PROGRAMS:
        return initial(command, *args, **kwargs)
    raise AssertionError('Only disposable workspace ACL metadata commands are permitted')


def scripted_engine_run(model):
    """The events of one short, successful engine run whose install cannot be verified."""
    receipt = {'label': 'synthetic-incomplete'}
    token_counts = {
        'input_tokens': 3,
        'output_tokens': 2,
        'cache_read_input_tokens': 0,
        'cache_creation_input_tokens': 0,
    }
    started = {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': REPLAYED_SESSION}}
    observed = {
        'type': 'observation',
        'model': model,
        'message_id': 'synthetic-b-request',
        'session_id': REPLAYED_SESSION,
        'usage': token_counts,
    }
    artifact = {
        'type': 'artifact',
        'content': REPLAYED_ARTIFACT,
        'hash': hashlib.sha256(REPLAYED_ARTIFACT.encode()).hexdigest(),
    }
    installed = {'type': 'installation_receipt', 'receipt': receipt, 'hash': IM._hash(receipt)}
    finished = {
        'type': 'terminal',
        'subtype': 'success',
        'is_error': False,
        'artifact_status': 'observed',
    }
    return [started, observed, artifact, installed, finished]


def framed(identity, sequence, kind, **fields):
    """Wrap one worker packet with its sequence number and the workspace identity."""
    return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}


class ReplayingAdapter:
    """Stands in for the native adapter: checks the workspace, then replays a fixed run."""

    def __init__(self, case, model, before_engine_start):
        self.case = case
        self.model = model
        self.before_engine_start = before_engine_start

    def verify(self):
        return dict(CAPABILITY)

    async def execute(self, native_request, workspace):
        case = self.case
        case.executed += 1
        identity = {name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')}
        try:
            case.workspace_path = Path(workspace['path'])
            manifest = case.trials.workspace.validate(workspace)
            installed_skill = manifest['assets'][0]['content'].encode()
            case.assertEqual(installed_skill, case.skill_fixture.skill.read_bytes())
            case.assertEqual(manifest['bundle_hash'], case.h.value['base_bundle_hash'])
            yield framed(identity, 1, 'worker_ready', capability_hash='d' * 64)

            await self.before_engine_start()
            await self.confirm_request_recorded(native_request['trial_id'])
            yield framed(identity, 2, 'engine_start_requested')

            engine_events = scripted_engine_run(self.model)
            for offset, event in enumerate(engine_events):
                yield framed(identity, 3 + offset, 'engine_event', event=event)
            yield framed(identity, 8, 'worker_complete', fixture_events=[], tool_denials=[])
        finally:
            case.closed = True

    async def confirm_request_recorded(self, trial_id):
        """Before the engine starts, the runner must have saved the request and opened a call."""
        case = self.case
        active = await asyncio.to_thread(case.trials.get, case.owner, trial_id)
        case.assertEqual(active['request']['version'], 2)
        case.assertEqual(active['request']['lineage'], case.h.request['lineage'])
        ledger_call = CallLedger(case.assets.store).get(active['attempts'][0]['call_id'])
        case.assertIsNotNone(ledger_call['engine_at'])


class ExperimentExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        lineage = fixtures.LineageTests()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)
        self.h = lineage
        self.owner = lineage.owner
        self.assets = lineage.assets
        self.host = lineage.h.host
        self.skill_fixture = lineage.h.f
        stack = ExitStack()
        self.stack = stack
        self.addCleanup(stack.close)
        self.redirect_usage_files(self.skill_fixture.root / 'usage-state')
        self.allow_only_acl_commands()

        self.trials = TrialStore(self.assets)
        admission = ExperimentAdmission(lineage.h.plans())
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=CAPABILITY):
            admitted = admission.admit(
                self.owner,
                EXPERIMENT,
                lineage.comparison['id'],
                lineage.request['lineage']['cell_position'],
                expected_generation=lineage.frozen['generation'],
                event_key='e2e-admit-baseline-v2',
            )
        lineage.request = admitted.request
        self.trial = self.trials.get(self.owner, admitted.trial_id)
        self.executed = 0
        self.closed = False

    def redirect_usage_files(self, folder):
        """Point every usage file and native log lookup at a fresh private folder."""
        folder.mkdir()
        event_log = folder / 'usage-events.jsonl'
        overrides = [
            (US, '_PATH', folder / 'usage.json'),
            (US, '_EVENTS_PATH', event_log),
            (US, '_TELEMETRY_ERRORS', {}),
            (UI, '_EVENTS_PATH', event_log),
            (UI, 'DB_PATH', folder / 'usage_index.db'),
            (UI, '_claude_dir', lambda: str(folder / 'empty-native')),
            (UI, '_codex_dir', lambda: str(folder / 'empty-codex')),
        ]
        for target, name, replacement in overrides:
            self.stack.enter_context(patch.object(target, name, replacement))

    def allow_only_acl_commands(self):
        for name, original in (('subprocess.run', _REAL_RUN), ('subprocess.Popen', _REAL_POPEN)):
            guard = self.guarded(original)
            self.stack.enter_context(patch(name, side_effect=guard))

    @staticmethod
    def guarded(original):
        return lambda *args, **kwargs: _acl_only(original, *args, **kwargs)

    def make_runner(self):
        return TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.factory,
        )

    def factory(self, pin, *, workspace_root, before_engine_start):
        """The adapter factory the runner calls; ``workspace_root`` is not needed here."""
        return ReplayingAdapter(self, pin['model'], before_engine_start)

    def stored_result_count(self, trial_id):
        sql = 'SELECT COUNT(*) FROM improvement_trial_results WHERE trial_id=?'
        with closing(self.assets.store._conn()) as connection:
            return connection.execute(sql, (trial_id,)).fetchone()[0]

    async def test_v2_baseline_keeps_lineage_usage_and_unknowns_through_replay(self):
        runner = self.make_runner()
        trial_id = self.trial['trial_id']
        outcome = await runner.run(self.owner, trial_id)
        self.assertEqual(outcome['status'], 'completed', outcome)
        self.assertTrue(self.closed)
        self.assertEqual(self.executed, 1)

        result = outcome['result']
        self.assertEqual(result['version'], 2)
        self.assertEqual(result['request_hash'], IM._hash(self.h.request))
        self.assertEqual(result['experiment_lineage'], self.h.request['lineage'])
        mandatory_ids = {check['id'] for check in result['mandatory']}
        self.assertNotIn('execution_records', mandatory_ids)
        self.assertIn(result['verdict'], ('unknown', 'fail'))
        usage = result['usage']
        self.assertEqual((usage['tokens_in'], usage['tokens_out']), (3, 2))
        self.assertIsNone(usage['requests'])
        self.assertEqual(usage['coverage']['status'], 'partial')

        # A second run serves the saved result; the engine is not called again.
        second = await runner.run(self.owner, trial_id)
        self.assertEqual(second['result'], result)
        self.assertEqual(self.executed, 1)

        self.h.h.plans().select(
            self.owner,
            EXPERIMENT,
            'keep_base',
            ordinal=None,
            expected_generation=self.h.frozen['generation'],
            event_key='stop-after-technical-v2-result',
        )
        self.assertEqual(self.trials.read_result(self.owner, trial_id, 1), result)
        from improvement_private_review import PrivateReview

        review = PrivateReview(
            self.assets,
            pack_state_dir=self.skill_fixture.root / 'packs',
            fixture_observer=self.host.fixture_observer,
        )
        self.assertTrue(review.artifact(self.owner, trial_id, 1))

    async def test_stop_while_checker_runs_drops_its_outcome_and_settles_the_call(self):
        runner = self.make_runner()
        trial_id = self.trial['trial_id']
        checker_started = asyncio.Event()
        checker_may_finish = threading.Event()
        event_loop = asyncio.get_running_loop()
        evaluate_for_real = EVAL.evaluate_trial

        def parked_checker(*args, **kwargs):
            event_loop.call_soon_threadsafe(checker_started.set)
            if checker_may_finish.wait(10):
                return evaluate_for_real(*args, **kwargs)
            raise AssertionError('Synthetic checker ownership was not released')

        stop_request = {
            'kind': 'cancelled',
            'reason': 'owner_requested',
            'expected_generation': self.h.frozen['generation'],
            'event_key': 'stop-during-v2-checker',
        }
        with patch.object(EVAL, 'evaluate_trial', side_effect=parked_checker):
            run_task = asyncio.create_task(runner.run(self.owner, trial_id))
            try:
                await asyncio.wait_for(checker_started.wait(), 10)
                records = self.h.h.h.records()
                await asyncio.to_thread(records.begin_stop, self.owner, EXPERIMENT, **stop_request)
            finally:
                checker_may_finish.set()
            outcome = await asyncio.wait_for(run_task, 10)

        # The stop landed after the engine query, so the usual abort rule applies: unknown.
        self.assertEqual(outcome['status'], 'unknown')
        self.assertIsNone(outcome['result'])
        self.assertEqual(self.executed, 1)
        self.assertTrue(self.closed)
        self.assertEqual(self.stored_result_count(trial_id), 0)
        ledger_call = CallLedger(self.assets.store).get(outcome['attempts'][0]['call_id'])
        self.assertEqual(ledger_call['status'], 'interrupted')
        self.assertFalse(self.workspace_path.exists())


if __name__ == '__main__':
    unittest.main()
