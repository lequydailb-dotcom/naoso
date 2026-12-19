"""Comparison reports pin which cells are missing or exact, without running any model."""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_comparison_results as comparison_results
import improvement_store as store_module
from improvement_claude import ClaudeTrialAdapter
import test_improvement_experiment_lineage as fixtures

REPORTS_TABLE = 'improvement_comparison_reports'


def refuse(message):
    return AssertionError(message)


class ComparisonReportTests(unittest.TestCase):
    def setUp(self):
        self.lineage = fixtures.LineageTests()
        self.lineage.setUp()
        self.addCleanup(self.lineage.doCleanups)
        self.owner = self.lineage.owner
        self.assets = self.lineage.assets
        self.store = self.lineage.store
        self.harness = self.lineage.h

    def count(self, table):
        return self.harness.count(table)

    @property
    def frozen_generation(self):
        return self.lineage.frozen['generation']

    def reports(self):
        report_class = getattr(comparison_results, 'ComparisonResults', None)
        self.assertTrue(callable(report_class), 'Concrete exact-result report store is absent')
        return report_class(self.harness.plans())

    def create(self, **changes):
        generation = changes.pop('expected_generation', self.frozen_generation)
        key = changes.pop('event_key', 'create-incomplete-comparison')
        return self.reports().create(
            self.owner,
            self.lineage.comparison['id'],
            expected_generation=generation,
            event_key=key,
            **changes,
        )

    def create_with(self, reports, key):
        return reports.create(
            self.owner,
            self.lineage.comparison['id'],
            expected_generation=self.frozen_generation,
            event_key=key,
        )

    def test_complete_expected_schedule_is_reported_even_when_no_trials_exist(self):
        counts_before = (self.count('improvement_trials'), self.count('agent_calls'))
        with patch.object(
            ClaudeTrialAdapter, 'verify', side_effect=refuse('Reports cannot probe native')
        ):
            saved = self.create()
        report = self.reports().read(self.owner, saved['report_id'])
        cell_count = self.lineage.frozen['cell_count']
        self.assertEqual(report['result_refs'], [[cell, None, None] for cell in range(cell_count)])
        summary = report['summary']
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['expected_cells'], cell_count)
        self.assertEqual(saved['report_hash'], store_module._hash(report))
        self.assertEqual(saved['generation'], self.frozen_generation + 1)
        self.assertEqual(
            (self.count('improvement_trials'), self.count('agent_calls')), counts_before
        )
        self.assertEqual(self.count(REPORTS_TABLE), 1)

    def test_event_replay_is_cold_after_stop_and_current_source_revocation(self):
        saved = self.create()
        self.harness.plans().select(
            self.owner,
            'association-experiment',
            'keep_base',
            ordinal=None,
            expected_generation=saved['generation'],
            event_key='stop-after-incomplete-report',
        )
        self.harness.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='revoke-after-report',
        )
        host = self.harness.host
        with (
            patch.object(self.assets.blobs, 'read', side_effect=refuse('Replay cannot decrypt')),
            patch.object(host, '_snapshot_observe', side_effect=refuse('Replay cannot observe')),
        ):
            self.assertEqual(self.create(), saved)
        with (
            patch.object(
                host, '_snapshot_observe', side_effect=refuse('Historical read cannot observe')
            ),
            patch.object(
                ClaudeTrialAdapter, 'verify', side_effect=refuse('Historical read cannot probe')
            ),
        ):
            historical = self.reports().read(self.owner, saved['report_id'])
            self.assertFalse(historical['summary']['complete'])

    def test_stale_generation_and_cross_brain_cannot_publish_or_read_reports(self):
        with self.assertRaises(store_module.ConflictError):
            self.create(expected_generation=1)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

        saved = self.create()
        with self.assertRaises(PermissionError):
            self.reports().read(self.harness.f.other, saved['report_id'])

    def test_publication_event_failure_rolls_back_report_and_generation(self):
        events_before = self.count('improvement_events')
        real_event = self.assets._event

        def failing_event(connection, principal, key, operation, payload, result):
            if operation == 'comparison_report':
                raise OSError('Synthetic report publication failure')
            return real_event(connection, principal, key, operation, payload, result)

        with (
            patch.object(self.assets, '_event', side_effect=failing_event),
            self.assertRaises(OSError),
        ):
            self.create()
        self.assertEqual(self.count(REPORTS_TABLE), 0)
        self.assertEqual(self.count('improvement_events'), events_before)
        with closing(self.store._conn()) as connection:
            row = connection.execute('SELECT generation FROM improvement_experiments').fetchone()
            self.assertEqual(row[0], self.frozen_generation)

    def test_stop_during_slow_report_preparation_cannot_publish(self):
        reports = self.reports()
        real_read = self.assets.blobs.read
        stopped = []

        def read_then_stop(brain, digest):
            raw = real_read(brain, digest)
            if digest == self.lineage.comparison['matrix_blob_hash'] and not stopped:
                stopped.append(True)
                self.harness.h.records().begin_stop(
                    self.owner,
                    'association-experiment',
                    kind='cancelled',
                    reason='owner_requested',
                    expected_generation=self.frozen_generation,
                    event_key='stop-during-report-read',
                )
            return raw

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read_then_stop),
            self.assertRaises((PermissionError, store_module.ConflictError)),
        ):
            self.create_with(reports, 'no-late-report')
        self.assertTrue(stopped)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_source_change_during_final_policy_file_reads_cannot_publish_report(self):
        reports = self.reports()
        real_policy = reports._policy
        policy_reads = []

        def policy_with_drift(value):
            observed = real_policy(value)
            policy_reads.append(True)
            if len(policy_reads) == 2:
                self.harness.f.protected.write_bytes(
                    b'Protected instructions changed during final policy source I/O.\n'
                )
            return observed

        with (
            patch.object(reports, '_policy', side_effect=policy_with_drift),
            self.assertRaises(store_module.ConflictError),
        ):
            self.create_with(reports, 'no-policy-source-race-report')
        self.assertEqual(len(policy_reads), 2)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_report_byte_bound_counts_utf8_bytes_before_publication(self):
        reports = self.reports()
        oversized = ([], {'technical': 'é' * 530000})
        with (
            patch.object(reports, '_evidence', return_value=oversized),
            self.assertRaisesRegex(ValueError, 'comparison_report_too_large'),
        ):
            self.create_with(reports, 'oversized-report')
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_cold_existing_reader_needs_no_host_plans_migration_or_native_factory(self):
        saved = self.create()
        cold_reader = getattr(comparison_results.ComparisonResults, 'from_existing', None)
        self.assertTrue(callable(cold_reader), 'Cold comparison history reader is absent')
        with (
            patch(
                'improvement_comparison_plans.ExperimentPlans.__init__',
                side_effect=refuse('GET cannot construct plans'),
            ),
            patch(
                'improvement_trial_host.HostContextStore.__init__',
                side_effect=refuse('GET cannot construct host'),
            ),
            patch.object(store_module, 'ensure', side_effect=refuse('GET cannot migrate')),
            patch.object(
                ClaudeTrialAdapter, 'verify', side_effect=refuse('GET cannot probe native')
            ),
        ):
            reader = cold_reader(self.assets)
            self.assertFalse(reader.read(self.owner, saved['report_id'])['summary']['complete'])
            with self.assertRaisesRegex(PermissionError, 'write_unavailable'):
                reader.create(
                    self.owner,
                    self.lineage.comparison['id'],
                    expected_generation=saved['generation'],
                    event_key='no-cold-reader-write',
                )
        self.assertEqual(self.count(REPORTS_TABLE), 1)


class ActualResultReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from test_improvement_experiment_execution import ExperimentExecutionTests

        self.execution = ExperimentExecutionTests()
        self.execution.setUp()
        # The helper case has no asyncio runner of its own. Its synchronous resources belong to the
        # outer case that is really running, so cleanup errors must fail this test instead of being
        # swallowed by helper.doCleanups().
        self.addCleanup(self.cleanup_fixture)

    def cleanup_fixture(self):
        self.execution.stack.close()
        self.assertTrue(self.execution.h.doCleanups(), 'Nested execution fixture cleanup failed')

    @property
    def owner(self):
        return self.execution.owner

    @property
    def trial_id(self):
        return self.execution.trial['trial_id']

    @property
    def cell_count(self):
        return self.execution.h.frozen['cell_count']

    async def run_baseline(self):
        from improvement_trial_runner import TrialRunner

        host = self.execution.host
        runner = TrialRunner(
            self.execution.trials,
            context_loader=host.context_loader,
            live_guard=host.live_guard,
            adapter_factory=self.execution.factory,
        )
        outcome = await runner.run(self.owner, self.trial_id)
        self.assertEqual(outcome['status'], 'completed', outcome)
        return comparison_results.ComparisonResults(self.execution.h.h.plans())

    def create(self, reports, *, generation=None, key='actual-result-comparison'):
        if generation is None:
            generation = self.execution.h.frozen['generation']
        return reports.create(
            self.owner,
            self.execution.h.comparison['id'],
            expected_generation=generation,
            event_key=key,
        )

    def reevaluate(self):
        trial = self.execution.trials.get(self.owner, self.trial_id)
        self.execution.trials.reevaluate(
            self.owner,
            trial['trial_id'],
            1,
            expected_generation=trial['generation'],
            event_key='actual-product-reevaluation',
            checker_registry={},
        )

    def scalar(self, query):
        with closing(self.execution.assets.store._conn()) as connection:
            return connection.execute(query, (self.trial_id,)).fetchone()[0]

    def blob_path(self, digest):
        blobs = self.execution.assets.blobs
        path = blobs._path(self.owner.brain_id, digest)
        self.assertTrue(path.is_relative_to(blobs.root))
        return path

    async def test_actual_baseline_result_is_pinned_and_later_reevaluation_cannot_rewrite_report(
        self,
    ):
        reports = await self.run_baseline()
        saved = self.create(reports)
        pinned = reports.read(self.owner, saved['report_id'])
        exact_ref = next(ref for ref in pinned['result_refs'] if ref[1] is not None)
        self.assertFalse(pinned['summary']['complete'])
        self.assertEqual(sum(ref[1] is not None for ref in pinned['result_refs']), 1)
        self.reevaluate()
        real_read = reports.results.read
        explicit_reads = []

        def read_by_pinned_id(*args, **kwargs):
            self.assertEqual(kwargs.get('result_id'), exact_ref[1])
            explicit_reads.append(True)
            return real_read(*args, **kwargs)

        with patch.object(reports.results, 'read', side_effect=read_by_pinned_id):
            self.assertEqual(reports.read(self.owner, saved['report_id']), pinned)
        self.assertTrue(explicit_reads)
        newer = self.create(
            reports, generation=saved['generation'], key='report-after-real-reevaluation'
        )
        latest = reports.read(self.owner, newer['report_id'])
        self.assertNotEqual(
            next(ref for ref in latest['result_refs'] if ref[1] is not None), exact_ref
        )
        self.assertEqual(self.execution.executed, 1)

    async def test_result_pointer_change_during_report_read_cannot_publish_mixed_snapshot(self):
        reports = await self.run_baseline()
        real_read = reports.results.read
        swapped = []

        def read_then_reevaluate(*args, **kwargs):
            result = real_read(*args, **kwargs)
            if not swapped:
                swapped.append(True)
                self.reevaluate()
            return result

        with (
            patch.object(reports.results, 'read', side_effect=read_then_reevaluate),
            self.assertRaises(store_module.ConflictError),
        ):
            self.create(reports)
        self.assertEqual(self.execution.h.h.count(REPORTS_TABLE), 0)
        self.assertEqual(self.execution.executed, 1)

    async def test_missing_actual_encrypted_artifact_cannot_remain_usable_result_evidence(self):
        reports = await self.run_baseline()
        artifact = self.scalar(
            'SELECT content_hash FROM improvement_trial_artifacts WHERE trial_id=?'
        )
        path = self.blob_path(artifact)
        path.rename(path.with_name(path.name + '.technical-unavailable'))
        saved = self.create(reports)
        report = reports.read(self.owner, saved['report_id'])
        self.assertEqual(report['summary']['integrity']['missing'], self.cell_count)

    async def test_missing_real_call_marker_prevents_result_selection(self):
        reports = await self.run_baseline()
        store = self.execution.assets.store
        with store._Tx(store) as connection:
            connection.execute(
                'UPDATE agent_calls SET engine_at=NULL WHERE id=(SELECT call_id FROM improvement_trial_attempts WHERE trial_id=?)',
                (self.trial_id,),
            )
        saved = self.create(reports)
        report = reports.read(self.owner, saved['report_id'])
        self.assertTrue(all(ref[1] is None for ref in report['result_refs']))

    async def test_corrupt_result_ciphertext_preserves_an_incomplete_expected_cell(self):
        reports = await self.run_baseline()
        result_blob = self.blob_path(
            self.scalar('SELECT blob_hash FROM improvement_trial_results WHERE trial_id=?')
        )
        artifact = self.scalar(
            'SELECT content_hash FROM improvement_trial_artifacts WHERE trial_id=?'
        )
        generation = self.execution.h.frozen['generation']
        targets = (result_blob, self.execution.assets.blobs._path(self.owner.brain_id, artifact))
        for index, target in enumerate(targets):
            original = target.read_bytes()
            try:
                target.write_text('enc:broken', encoding='ascii')
                saved = self.create(
                    reports, generation=generation, key='corrupt-encrypted-evidence-' + str(index)
                )
                report = reports.read(self.owner, saved['report_id'])
                self.assertEqual(report['summary']['integrity']['missing'], self.cell_count)
                self.assertFalse(report['summary']['complete'])
                generation = saved['generation']
            finally:
                target.write_bytes(original)


if __name__ == '__main__':
    unittest.main()
