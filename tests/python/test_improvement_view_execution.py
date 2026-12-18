"""Real Runner, ledger, products and cleanup driven by an openly simulated engine adapter."""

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


class ViewExecutionTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    owned_service = next_fixtures.ViewNextTests.owned_service
    admit = next_fixtures.ViewNextTests.admit

    def view_adapter_factory(self, pin, *, workspace_root, before_engine_start):
        test = self

        class SimulatedAdapter:
            def verify(self):
                return {'supported': True, 'capability_hash': 'd' * 64}

            async def execute(self, native_request, workspace):
                test.executed += 1
                identity = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}

                def parcel(sequence, kind, **fields):
                    return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

                try:
                    test.workspaces[native_request['trial_id']] = workspace
                    listing = test.trials.workspace.validate(workspace)
                    active = test.trials.get(test.owner, native_request['trial_id'])
                    test.assertEqual(listing['effective_view'], active['request']['view'])
                    profile = native.TrialProfile(
                        {
                            key: pin[key]
                            for key in ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
                        },
                        SB.FixtureBroker(listing['case']['fixtures'], listing['grant_hash']),
                        SB.trial_system_prompt(listing),
                    )
                    profile.bind_installation(listing, workspace, 'd' * 64)
                    voucher = profile.installation_receipt('simulated-view-' + str(test.executed))
                    yield parcel(1, 'worker_ready', capability_hash='d' * 64)
                    await before_engine_start()
                    active = await asyncio.to_thread(
                        test.trials.get, test.owner, native_request['trial_id']
                    )
                    test.assertIsNotNone(
                        CallLedger(test.assets.store).get(active['attempts'][0]['call_id'])[
                            'engine_at'
                        ]
                    )
                    yield parcel(2, 'engine_start_requested')
                    deliverable = '{"value":"simulated view result"}\r\n'
                    occurrences = [
                        {
                            'type': 'native_system',
                            'subtype': 'init',
                            'data': {'session_id': voucher['session_id']},
                        },
                        {
                            'type': 'observation',
                            'model': pin['model'],
                            'message_id': 'simulated-view-' + native_request['trial_id'],
                            'session_id': voucher['session_id'],
                            'usage': {
                                'input_tokens': 3,
                                'output_tokens': 2,
                                'cache_read_input_tokens': 0,
                                'cache_creation_input_tokens': 0,
                            },
                        },
                        {
                            'type': 'artifact',
                            'content': deliverable,
                            'hash': hashlib.sha256(deliverable.encode()).hexdigest(),
                        },
                        {
                            'type': 'installation_receipt',
                            'receipt': voucher,
                            'hash': IM._hash(voucher),
                        },
                        {
                            'type': 'terminal',
                            'subtype': 'success',
                            'is_error': False,
                            'artifact_status': 'observed',
                        },
                    ]
                    for series, occurrence in enumerate(occurrences, 3):
                        yield parcel(series, 'engine_event', event=occurrence)
                    yield parcel(8, 'worker_complete', fixture_events=[], tool_denials=[])
                finally:
                    test.closed += 1

        return SimulatedAdapter()

    async def test_owned_pair_runs_real_pipeline_and_pins_v4_results_without_promoting_simulated_evidence(
        self,
    ):
        svc, meta_info = self.owned_service()
        self.trials, self.executed, self.closed, self.workspaces = svc.trials, 0, 0, {}
        initial, summaries = self.f.f.f.skill.read_bytes(), []
        prior = self.counts()[-1]
        for slot in (0, 1):
            with patch.object(
                native.ClaudeTrialAdapter,
                'verify',
                return_value={'supported': True, 'capability_hash': 'd' * 64},
            ):
                accepted = self.admit(svc, key='simulated-view-owned-next-' + str(slot))
            runner = TrialRunner(
                self.trials,
                context_loader=self.host.context_loader,
                live_guard=self.host.live_guard,
                adapter_factory=self.view_adapter_factory,
            )
            outcome = await runner.run(self.owner, accepted.trial_id)
            self.assertEqual(outcome['status'], 'completed', outcome)
            report = outcome['result']
            self.assertEqual(report['version'], 4)
            self.assertEqual(report['request_hash'], IM._hash(accepted.request))
            self.assertEqual(report['experiment_lineage'], accepted.request['lineage'])
            self.assertEqual(report['effective_view'], accepted.request['view'])
            self.assertEqual({row['id'] for row in report['mandatory']}, set(_NATIVE_CHECKS))
            self.assertNotEqual(report['verdict'], 'pass')
            for ident in ('actual_reasoning', 'asset_observed_use'):
                self.assertEqual(
                    next(row for row in report['mandatory'] if row['id'] == ident)['verdict'],
                    'unknown',
                )
            self.assertEqual((report['usage']['tokens_in'], report['usage']['tokens_out']), (3, 2))
            self.assertIsNone(report['usage']['requests'])
            self.assertTrue(
                self.trials.workspace.cleanup_proven(
                    accepted.trial_id, 1, self.workspaces[accepted.trial_id]
                )
            )
            with patch.object(
                self.host,
                '_snapshot_observe',
                side_effect=AssertionError('History cannot warm sources'),
            ):
                self.assertEqual(self.trials.read_result(self.owner, accepted.trial_id, 1), report)
            summaries.append(report)
        self.assertEqual((self.executed, self.closed), (2, 2))
        self.assertEqual(self.counts()[-1], prior + 2)
        self.assertEqual(self.f.f.f.skill.read_bytes(), initial)
        self.assertNotEqual(
            summaries[0]['effective_view']['view_hash'], summaries[1]['effective_view']['view_hash']
        )
        contrast = ComparisonResults(self.f.plans)
        stored = contrast.create(
            self.owner,
            self.comparison['id'],
            expected_generation=self.generation(),
            event_key='simulated-view-comparison-report',
        )
        merged = contrast.read(self.owner, stored['report_id'])
        self.assertFalse(merged['summary']['selection_supported'])
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='simulated-view-history-revoke',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='simulated-view-history-off'
        )
        with patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Revoked history cannot warm sources'),
        ):
            for report in summaries:
                self.assertEqual(self.trials.read_result(self.owner, report['trial_id'], 1), report)
            self.assertEqual(contrast.read(self.owner, stored['report_id']), merged)


if __name__ == '__main__':
    unittest.main()
