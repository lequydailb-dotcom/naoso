"""The real Runner, ledger, products and cleanup, driven by an openly simulated engine.

``view_adapter_factory`` is reused by other suites. It reads and writes ``trials``,
``executed``, ``closed`` and ``workspaces`` on the test case, so callers set those first.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import unittest
from unittest.mock import patch

from agent_ledger import CallLedger
import improvement_claude as native
import improvement_sandbox as SB
import improvement_store as IM
from improvement_trial_runner import TrialRunner
from improvement_comparison_results import _NATIVE_CHECKS, ComparisonResults
import test_improvement_view_sources as sources
import test_improvement_view_next as next_fixtures

CAPABILITY_HASH = 'd' * 64
PIN_PROFILE_KEYS = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
WORKSPACE_IDENTITY_KEYS = ('trial_id', 'attempt', 'input_hash')
SIMULATED_ARTIFACT = '{"value":"simulated view result"}\r\n'


def supported_capability():
    return {'supported': True, 'capability_hash': CAPABILITY_HASH}


def simulated_engine_events(pin, trial_id, receipt):
    """The engine stream a successful native run would emit, built by hand."""
    usage = {
        'input_tokens': 3,
        'output_tokens': 2,
        'cache_read_input_tokens': 0,
        'cache_creation_input_tokens': 0,
    }
    session_id = receipt['session_id']
    return [
        {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': session_id}},
        {
            'type': 'observation',
            'model': pin['model'],
            'message_id': 'simulated-view-' + trial_id,
            'session_id': session_id,
            'usage': usage,
        },
        {
            'type': 'artifact',
            'content': SIMULATED_ARTIFACT,
            'hash': hashlib.sha256(SIMULATED_ARTIFACT.encode()).hexdigest(),
        },
        {'type': 'installation_receipt', 'receipt': receipt, 'hash': IM._hash(receipt)},
        {
            'type': 'terminal',
            'subtype': 'success',
            'is_error': False,
            'artifact_status': 'observed',
        },
    ]


def mandatory_verdict(trial_report, check_id):
    """Verdict of the first mandatory row carrying ``check_id``."""
    return next(row for row in trial_report['mandatory'] if row['id'] == check_id)['verdict']


def history_cannot_warm(host, reason):
    """Reading stored results must never fall back to observing live sources."""
    return patch.object(host, '_snapshot_observe', side_effect=AssertionError(reason))


class ViewExecutionTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    owned_service = next_fixtures.ViewNextTests.owned_service
    admit = next_fixtures.ViewNextTests.admit

    def view_adapter_factory(self, pin, *, workspace_root, before_engine_start):
        case = self

        class SimulatedAdapter:
            def verify(self):
                return supported_capability()

            async def execute(self, native_request, workspace):
                case.executed += 1
                trial_id = native_request['trial_id']
                identity = {key: workspace[key] for key in WORKSPACE_IDENTITY_KEYS}

                def frame(sequence, kind, **fields):
                    return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

                try:
                    case.workspaces[trial_id] = workspace
                    manifest = case.trials.workspace.validate(workspace)
                    stored = case.trials.get(case.owner, trial_id)
                    case.assertEqual(manifest['effective_view'], stored['request']['view'])
                    profile = native.TrialProfile(
                        {key: pin[key] for key in PIN_PROFILE_KEYS},
                        SB.FixtureBroker(manifest['case']['fixtures'], manifest['grant_hash']),
                        SB.trial_system_prompt(manifest),
                    )
                    profile.bind_installation(manifest, workspace, CAPABILITY_HASH)
                    receipt = profile.installation_receipt('simulated-view-' + str(case.executed))
                    yield frame(1, 'worker_ready', capability_hash=CAPABILITY_HASH)

                    await before_engine_start()
                    # The runner must have stamped engine_at on the ledger call before it
                    # lets the engine start.
                    stored = await asyncio.to_thread(case.trials.get, case.owner, trial_id)
                    call_id = stored['attempts'][0]['call_id']
                    case.assertIsNotNone(CallLedger(case.assets.store).get(call_id)['engine_at'])
                    yield frame(2, 'engine_start_requested')

                    events = simulated_engine_events(pin, trial_id, receipt)
                    for sequence, event in enumerate(events, 3):
                        yield frame(sequence, 'engine_event', event=event)
                    yield frame(8, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    case.closed += 1

        return SimulatedAdapter()

    def run_one_cell(self, service, position):
        with patch.object(native.ClaudeTrialAdapter, 'verify', return_value=supported_capability()):
            reservation = self.admit(service, key='simulated-view-owned-next-' + str(position))
        runner = TrialRunner(
            self.trials,
            context_loader=self.host.context_loader,
            live_guard=self.host.live_guard,
            adapter_factory=self.view_adapter_factory,
        )
        return reservation, runner

    async def test_simulated_pair_runs_the_real_pipeline_but_never_earns_a_pass(
        self,
    ):
        service, metadata = self.owned_service()
        self.trials = service.trials
        self.executed = 0
        self.closed = 0
        self.workspaces = {}
        skill_bytes = self.f.f.f.skill.read_bytes()
        ledger_before = self.counts()[-1]
        trial_reports = []

        for position in (0, 1):
            reservation, runner = self.run_one_cell(service, position)
            run_outcome = await runner.run(self.owner, reservation.trial_id)
            self.assertEqual(run_outcome['status'], 'completed', run_outcome)
            trial_report = run_outcome['result']
            self.assertEqual(trial_report['version'], 4)
            self.assertEqual(trial_report['request_hash'], IM._hash(reservation.request))
            self.assertEqual(trial_report['experiment_lineage'], reservation.request['lineage'])
            self.assertEqual(trial_report['effective_view'], reservation.request['view'])
            self.assertEqual({row['id'] for row in trial_report['mandatory']}, set(_NATIVE_CHECKS))
            # A simulated engine may finish, but it must never earn a pass.
            self.assertNotEqual(trial_report['verdict'], 'pass')
            for unobservable in ('actual_reasoning', 'asset_observed_use'):
                self.assertEqual(mandatory_verdict(trial_report, unobservable), 'unknown')
            usage = trial_report['usage']
            self.assertEqual((usage['tokens_in'], usage['tokens_out']), (3, 2))
            self.assertIsNone(usage['requests'])
            workspace = self.workspaces[reservation.trial_id]
            self.assertTrue(
                self.trials.workspace.cleanup_proven(reservation.trial_id, 1, workspace)
            )
            with history_cannot_warm(self.host, 'History cannot warm sources'):
                self.assertEqual(
                    self.trials.read_result(self.owner, reservation.trial_id, 1), trial_report
                )
            trial_reports.append(trial_report)

        self.assertEqual((self.executed, self.closed), (2, 2))
        self.assertEqual(self.counts()[-1], ledger_before + 2)
        self.assertEqual(self.f.f.f.skill.read_bytes(), skill_bytes)
        first_view, second_view = (trial_report['effective_view'] for trial_report in trial_reports)
        self.assertNotEqual(first_view['view_hash'], second_view['view_hash'])

        comparison_results = ComparisonResults(self.f.plans)
        saved = comparison_results.create(
            self.owner,
            self.comparison['id'],
            expected_generation=self.generation(),
            event_key='simulated-view-comparison-report',
        )
        combined_report = comparison_results.read(self.owner, saved['report_id'])
        self.assertFalse(combined_report['summary']['selection_supported'])

        # After revocation and with the policy off, every stored report still reads back
        # unchanged, again without warming any live source.
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='simulated-view-history-revoke',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='simulated-view-history-off'
        )
        with history_cannot_warm(self.host, 'Revoked history cannot warm sources'):
            for trial_report in trial_reports:
                self.assertEqual(
                    self.trials.read_result(self.owner, trial_report['trial_id'], 1), trial_report
                )
            self.assertEqual(
                comparison_results.read(self.owner, saved['report_id']), combined_report
            )


if __name__ == '__main__':
    unittest.main()
