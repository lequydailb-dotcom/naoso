"""A qualification domain marker that shows up mid-operation is refused.

These cases reuse the plain incomplete-report fixtures and slip in an immutable marker with no
anchor. That marker is a deliberate negative control: it is not a valid qualification run and
proves nothing about a product, a native run or quality. Cases that sit on the authenticated
engineering store are in the product_boundaries tests.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import unittest
from contextlib import closing
from unittest.mock import patch

from improvement_operation_execution import OperationExecution
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from improvement_role_workflow import RoleWorkflow
from improvement_trial_service import OwnerTrialService
import test_improvement_comparison_reports as comparison_report_tests

ANCHOR_REQUIRED = 'qualification_store_anchor_required'
UNANCHORED_RUN_HASH = 'a' * 64


class QualificationProductRaceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = comparison_report_tests.ComparisonReportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.assets = self.fixture.assets
        self.store = self.fixture.store
        self.owner = self.fixture.owner

    def write_unanchored_marker(self, conn):
        # Nothing here pretends to be a real run, login or result. Ordinary use has to refuse a
        # marker without an anchor outright; quietly downgrading it would hide the problem.
        self.assets._event(
            conn,
            self.owner,
            'native-qualification:' + UNANCHORED_RUN_HASH,
            'native_qualification_session',
            {'run_hash': UNANCHORED_RUN_HASH},
            {'unanchored_control_fixture': True},
        )

    def mark_domain(self):
        with self.store._Tx(self.store) as conn:
            self.write_unanchored_marker(conn)

    def assert_refused_for_missing_anchor(self):
        return self.assertRaisesRegex(PermissionError, ANCHOR_REQUIRED)

    def row_count(self, table):
        with closing(self.store._conn()) as conn:
            return conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def test_domain_change_during_report_blob_write_stops_last_publication(self):
        real_write = self.assets.blobs.write
        marked = []

        def write_then_mark(brain, raw):
            digest = real_write(brain, raw)
            payload = json.loads(raw)
            # Only the report blob itself (it carries both keys) triggers the late marker.
            is_report = (
                isinstance(payload, dict) and 'result_refs' in payload and 'summary' in payload
            )
            if is_report:
                self.mark_domain()
                marked.append(True)
            return digest

        with patch.object(self.assets.blobs, 'write', side_effect=write_then_mark):
            with self.assert_refused_for_missing_anchor():
                self.fixture.create()
        self.assertEqual(marked, [True])
        self.assertEqual(self.row_count('improvement_comparison_reports'), 0)

    def test_domain_change_after_fresh_report_proof_stops_return(self):
        report = self.fixture.create()
        reports = self.fixture.reports()
        real_evidence = reports._evidence

        def evidence_then_mark(*args, **kwargs):
            evidence = real_evidence(*args, **kwargs)
            self.mark_domain()
            return evidence

        with patch.object(reports, '_evidence', side_effect=evidence_then_mark):
            with self.assert_refused_for_missing_anchor():
                reports.read(self.owner, report['report_id'])
        self.assertEqual(
            self.row_count('improvement_comparison_reports'),
            1,
            'original encrypted history remains',
        )

    def test_domain_change_before_selection_transaction_stops_keep_base_publication(self):
        plans = self.fixture.harness.plans()
        real_tx = self.store._Tx
        marked = []

        def mark_then_open_tx(store):
            # Commit the marker in its own transaction, then hand back a fresh one for the
            # selection, so the marker lands just before the selection is written.
            with real_tx(store) as conn:
                self.write_unanchored_marker(conn)
            marked.append(True)
            return real_tx(store)

        with patch.object(self.store, '_Tx', side_effect=mark_then_open_tx):
            with self.assert_refused_for_missing_anchor():
                plans.select(
                    self.owner,
                    'association-experiment',
                    'keep_base',
                    ordinal=None,
                    expected_generation=self.fixture.lineage.frozen['generation'],
                    event_key='late-domain-selection',
                )
        self.assertEqual(marked, [True])
        self.assertEqual(self.row_count('improvement_experiment_selections'), 0)

    def test_domain_change_while_owned_role_resolves_stops_result_return(self):
        async def run_role_that_marks_late():
            plans = self.fixture.harness.plans()
            execution = OperationExecution(plans, OwnerTrialService(plans.host))
            tasks = OperationTasks(execution, OperationRunner(execution))
            workflow = RoleWorkflow(execution, tasks)

            async def mark_then_answer():
                self.mark_domain()
                return {'control_fixture': 'not a product or model result'}

            try:
                with self.assert_refused_for_missing_anchor():
                    await workflow._run_owned(
                        self.owner,
                        'association-experiment',
                        'late-domain-role-result',
                        {'control_fixture': True},
                        mark_then_answer,
                    )
            finally:
                await workflow.close()

        asyncio.run(run_role_that_marks_late())


if __name__ == '__main__':
    unittest.main()
