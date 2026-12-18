"""Comparison reports record which cells are missing and which are exact, without running a model.

test_improvement_qualification_product_races reuses ComparisonReportTests (setUp, create,
reports and the h/owner/assets/store attributes), so those names are fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_comparison_results as C
import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
import test_improvement_experiment_lineage as scaffolds

REPORTS_TABLE = 'improvement_comparison_reports'


def forbid(target, attribute, message):
    """Patch `attribute` so that any call fails the test with `message`."""
    return patch.object(target, attribute, side_effect=AssertionError(message))


class ComparisonReportTests(unittest.TestCase):
    def setUp(self):
        self.h = scaffolds.LineageTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.owner = self.h.owner
        self.assets = self.h.assets
        self.store = self.h.store

    def reports(self):
        factory = getattr(C, 'ComparisonResults', None)
        self.assertTrue(callable(factory), 'Concrete exact-result report store is absent')
        return factory(self.h.h.plans())

    def create(self, **changes):
        return self.reports().create(
            self.owner,
            self.h.comparison['id'],
            expected_generation=changes.pop('expected_generation', self.h.frozen['generation']),
            event_key=changes.pop('event_key', 'create-incomplete-comparison'),
            **changes,
        )

    def count(self, table):
        return self.h.h.count(table)

    def create_with(self, reports, event_key):
        return reports.create(
            self.owner,
            self.h.comparison['id'],
            expected_generation=self.h.frozen['generation'],
            event_key=event_key,
        )

    def test_complete_expected_schedule_is_reported_even_when_no_trials_exist(self):
        activity_before = (self.count('improvement_trials'), self.count('agent_calls'))
        with forbid(ClaudeTrialAdapter, 'verify', 'Reports cannot probe native'):
            stored = self.create()
        report = self.reports().read(self.owner, stored['report_id'])
        cell_count = self.h.frozen['cell_count']
        # Every expected cell is listed, each with no result yet.
        self.assertEqual(
            report['result_refs'], [[index, None, None] for index in range(cell_count)]
        )
        self.assertFalse(report['summary']['complete'])
        self.assertEqual(report['summary']['expected_cells'], cell_count)
        self.assertEqual(stored['report_hash'], IM._hash(report))
        self.assertEqual(stored['generation'], self.h.frozen['generation'] + 1)
        self.assertEqual(
            (self.count('improvement_trials'), self.count('agent_calls')), activity_before
        )
        self.assertEqual(self.count(REPORTS_TABLE), 1)

    def test_event_replay_is_cold_later_stop_and_present_source_revocation(self):
        stored = self.create()
        self.h.h.plans().select(
            self.owner,
            'association-experiment',
            'keep_base',
            ordinal=None,
            expected_generation=stored['generation'],
            event_key='stop-after-incomplete-report',
        )
        self.h.h.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='revoke-after-report',
        )
        host = self.h.h.host
        # Replaying the same event key answers from the record, touching neither blobs nor host.
        with (
            forbid(self.assets.blobs, 'read', 'Replay cannot decrypt'),
            forbid(host, '_snapshot_observe', 'Replay cannot observe'),
        ):
            self.assertEqual(self.create(), stored)
        with (
            forbid(host, '_snapshot_observe', 'Historical read cannot observe'),
            forbid(ClaudeTrialAdapter, 'verify', 'Historical read cannot probe'),
        ):
            summary = self.reports().read(self.owner, stored['report_id'])['summary']
            self.assertFalse(summary['complete'])

    def test_stale_generation_and_cross_brain_cannot_publish_or_read_reports(self):
        with self.assertRaises(IM.ConflictError):
            self.create(expected_generation=1)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

        stored = self.create()
        with self.assertRaises(PermissionError):
            self.reports().read(self.h.h.f.other, stored['report_id'])

    def test_publication_event_failure_rolls_back_report_and_generation(self):
        events_before = self.count('improvement_events')
        real_event = self.assets._event

        def fail_on_report(connection, principal, key, operation, payload, result):
            if operation == 'comparison_report':
                raise OSError('Synthetic report publication failure')
            return real_event(connection, principal, key, operation, payload, result)

        with (
            patch.object(self.assets, '_event', side_effect=fail_on_report),
            self.assertRaises(OSError),
        ):
            self.create()
        self.assertEqual(self.count(REPORTS_TABLE), 0)
        self.assertEqual(self.count('improvement_events'), events_before)
        with closing(self.store._conn()) as connection:
            generation = connection.execute(
                'SELECT generation FROM improvement_experiments'
            ).fetchone()[0]
            self.assertEqual(generation, self.h.frozen['generation'])

    def test_stop_during_slow_report_preparation_cannot_publish(self):
        reports = self.reports()
        real_read = self.assets.blobs.read
        stopped = []

        def read_then_stop(brain, digest):
            raw = real_read(brain, digest)
            if digest == self.h.comparison['matrix_blob_hash'] and not stopped:
                stopped.append(True)
                # The owner cancels while the report is still reading the matrix.
                self.h.h.h.records().begin_stop(
                    self.owner,
                    'association-experiment',
                    kind='cancelled',
                    reason='owner_requested',
                    expected_generation=self.h.frozen['generation'],
                    event_key='stop-during-report-read',
                )
            return raw

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read_then_stop),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            self.create_with(reports, 'no-late-report')
        self.assertTrue(stopped)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_source_change_during_final_policy_file_reads_cannot_publish_report(self):
        reports = self.reports()
        real_policy = reports._policy
        policy_reads = []

        def policy_then_edit(value):
            observed = real_policy(value)
            policy_reads.append(True)
            # Edit the protected file right after the second (final) policy read.
            if len(policy_reads) == 2:
                self.h.h.f.protected.write_bytes(
                    b'Protected instructions changed during final policy source I/O.\n'
                )
            return observed

        with (
            patch.object(reports, '_policy', side_effect=policy_then_edit),
            self.assertRaises(IM.ConflictError),
        ):
            self.create_with(reports, 'no-policy-source-race-report')
        self.assertEqual(len(policy_reads), 2)
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_report_byte_bound_counts_utf8_bytes_before_publication(self):
        reports = self.reports()
        # 530000 characters of a two-byte letter: under the limit in characters, over it in bytes.
        oversized = ([], {'technical': 'é' * 530000})
        with (
            patch.object(reports, '_evidence', return_value=oversized),
            self.assertRaisesRegex(ValueError, 'comparison_report_too_large'),
        ):
            self.create_with(reports, 'oversized-report')
        self.assertEqual(self.count(REPORTS_TABLE), 0)

    def test_cold_existing_reader_needs_no_host_plans_migration_or_native_factory(self):
        stored = self.create()
        factory = getattr(C.ComparisonResults, 'from_existing', None)
        self.assertTrue(callable(factory), 'Cold comparison history reader is absent')
        with (
            patch(
                'improvement_comparison_plans.ExperimentPlans.__init__',
                side_effect=AssertionError('GET cannot construct plans'),
            ),
            patch(
                'improvement_trial_host.HostContextStore.__init__',
                side_effect=AssertionError('GET cannot construct host'),
            ),
            forbid(IM, 'ensure', 'GET cannot migrate'),
            forbid(ClaudeTrialAdapter, 'verify', 'GET cannot probe native'),
        ):
            reader = factory(self.assets)
            self.assertFalse(reader.read(self.owner, stored['report_id'])['summary']['complete'])
            with self.assertRaisesRegex(PermissionError, 'write_unavailable'):
                reader.create(
                    self.owner,
                    self.h.comparison['id'],
                    expected_generation=stored['generation'],
                    event_key='no-cold-reader-write',
                )
        self.assertEqual(self.count(REPORTS_TABLE), 1)


class ActualResultReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from test_improvement_experiment_execution import ExperimentExecutionTests

        self.f = ExperimentExecutionTests()
        self.f.setUp()
        # The helper case has no asyncio runner of its own: its synchronous resources belong to
        # this running outer case. A cleanup error must therefore fail this test instead of being
        # swallowed by helper.doCleanups().
        self.addCleanup(self.cleanup_fixture)

    def cleanup_fixture(self):
        self.f.stack.close()
        self.assertTrue(self.f.h.doCleanups(), 'Nested execution fixture cleanup failed')

    async def run_baseline(self):
        from improvement_trial_runner import TrialRunner

        runner = TrialRunner(
            self.f.trials,
            context_loader=self.f.host.context_loader,
            live_guard=self.f.host.live_guard,
            adapter_factory=self.f.factory,
        )
        result = await runner.run(self.f.owner, self.f.trial['trial_id'])
        self.assertEqual(result['status'], 'completed', result)
        return C.ComparisonResults(self.f.h.h.plans())

    def create(self, reports, *, generation=None, key='actual-result-comparison'):
        if generation is None:
            generation = self.f.h.frozen['generation']
        return reports.create(
            self.f.owner, self.f.h.comparison['id'], expected_generation=generation, event_key=key
        )

    def reevaluate(self):
        trial = self.f.trials.get(self.f.owner, self.f.trial['trial_id'])
        self.f.trials.reevaluate(
            self.f.owner,
            trial['trial_id'],
            1,
            expected_generation=trial['generation'],
            event_key='actual-product-reevaluation',
            checker_registry={},
        )

    def trial_column(self, query):
        with closing(self.f.assets.store._conn()) as connection:
            return connection.execute(query, (self.f.trial['trial_id'],)).fetchone()[0]

    def blob_path(self, digest):
        return self.f.assets.blobs._path(self.f.owner.brain_id, digest)

    def artifact_path(self):
        digest = self.trial_column(
            'SELECT content_hash FROM improvement_trial_artifacts WHERE trial_id=?'
        )
        return self.blob_path(digest)

    async def test_actual_baseline_result_is_pinned_and_later_reevaluation_cannot_rewrite_report(
        self,
    ):
        reports = await self.run_baseline()
        stored = self.create(reports)
        before = reports.read(self.f.owner, stored['report_id'])
        exact = next(ref for ref in before['result_refs'] if ref[1] is not None)
        self.assertFalse(before['summary']['complete'])
        self.assertEqual(sum(ref[1] is not None for ref in before['result_refs']), 1)
        self.reevaluate()
        real_read = reports.results.read
        pinned_reads = []

        def read_pinned(*args, **kwargs):
            # The stored report must ask for its own result id, not the latest pointer.
            self.assertEqual(kwargs.get('result_id'), exact[1])
            pinned_reads.append(True)
            return real_read(*args, **kwargs)

        with patch.object(reports.results, 'read', side_effect=read_pinned):
            self.assertEqual(reports.read(self.f.owner, stored['report_id']), before)
        self.assertTrue(pinned_reads)
        newer = self.create(
            reports, generation=stored['generation'], key='report-after-real-reevaluation'
        )
        latest = reports.read(self.f.owner, newer['report_id'])
        self.assertNotEqual(next(ref for ref in latest['result_refs'] if ref[1] is not None), exact)
        self.assertEqual(self.f.executed, 1)

    async def test_outcome_pointer_change_during_report_read_cannot_publish_mixed_snapshot(self):
        reports = await self.run_baseline()
        real_read = reports.results.read
        reevaluated = []

        def read_then_reevaluate(*args, **kwargs):
            result = real_read(*args, **kwargs)
            if not reevaluated:
                reevaluated.append(True)
                self.reevaluate()
            return result

        with (
            patch.object(reports.results, 'read', side_effect=read_then_reevaluate),
            self.assertRaises(IM.ConflictError),
        ):
            self.create(reports)
        self.assertEqual(self.f.h.h.count(REPORTS_TABLE), 0)
        self.assertEqual(self.f.executed, 1)

    async def test_missing_actual_encrypted_artifact_cannot_remain_usable_outcome_evidence(self):
        reports = await self.run_baseline()
        path = self.artifact_path()
        self.assertTrue(path.is_relative_to(self.f.assets.blobs.root))
        path.rename(path.with_name(path.name + '.technical-unavailable'))
        stored = self.create(reports)
        report = reports.read(self.f.owner, stored['report_id'])
        self.assertEqual(report['summary']['integrity']['missing'], self.f.h.frozen['cell_count'])

    async def test_missing_real_call_marker_prevents_result_selection(self):
        reports = await self.run_baseline()
        with self.f.assets.store._Tx(self.f.assets.store) as connection:
            connection.execute(
                'UPDATE agent_calls SET engine_at=NULL WHERE id=(SELECT call_id FROM improvement_trial_attempts WHERE trial_id=?)',
                (self.f.trial['trial_id'],),
            )
        stored = self.create(reports)
        report = reports.read(self.f.owner, stored['report_id'])
        self.assertTrue(all(ref[1] is None for ref in report['result_refs']))

    async def test_corrupt_outcome_ciphertext_preserves_an_incomplete_expected_cell(self):
        reports = await self.run_baseline()
        result_blob = self.trial_column(
            'SELECT blob_hash FROM improvement_trial_results WHERE trial_id=?'
        )
        result_path = self.blob_path(result_blob)
        self.assertTrue(result_path.is_relative_to(self.f.assets.blobs.root))
        generation = self.f.h.frozen['generation']
        # Corrupt the result blob, then the artifact blob, one at a time.
        for index, target in enumerate((result_path, self.artifact_path())):
            original = target.read_bytes()
            try:
                target.write_text('enc:broken', encoding='ascii')
                stored = self.create(
                    reports, generation=generation, key='corrupt-encrypted-evidence-' + str(index)
                )
                summary = reports.read(self.f.owner, stored['report_id'])['summary']
                self.assertEqual(summary['integrity']['missing'], self.f.h.frozen['cell_count'])
                self.assertFalse(summary['complete'])
                generation = stored['generation']
            finally:
                target.write_bytes(original)


if __name__ == '__main__':
    unittest.main()
