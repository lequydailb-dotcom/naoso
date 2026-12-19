"""A qualification domain marker that appears partway through an operation is refused.

The cases sit on the plain incomplete-report fixtures and drop in an immutable marker
that has no anchor. That marker is a negative control on purpose: it is not a valid
qualification run and says nothing about a product, a native run or quality. Cases on
the authenticated engineering store live in the product_boundaries tests.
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
RUN_HASH = 'a' * 64
EXPERIMENT = 'association-experiment'


def _is_report_blob(raw):
    """True only for the report blob, the one payload carrying both of these keys."""
    payload = json.loads(raw)
    return isinstance(payload, dict) and 'result_refs' in payload and 'summary' in payload


class QualificationProductRaceTests(unittest.TestCase):
    def setUp(self):
        reports = comparison_report_tests.ComparisonReportTests()
        reports.setUp()
        self.addCleanup(reports.doCleanups)
        self.fixture = reports
        self.assets, self.store, self.owner = reports.assets, reports.store, reports.owner

    def write_unanchored_marker(self, connection):
        # Not a real run, login or result. Normal use must reject an anchorless marker
        # outright; silently downgrading it would only hide the fault.
        self.assets._event(
            connection,
            self.owner,
            'native-qualification:' + RUN_HASH,
            'native_qualification_session',
            {'run_hash': RUN_HASH},
            {'unanchored_control_fixture': True},
        )

    def insert_marker(self):
        """Commit the anchorless marker in a transaction of its own."""
        store = self.store
        with store._Tx(store) as transaction:
            self.write_unanchored_marker(transaction)

    def refused(self):
        return self.assertRaisesRegex(PermissionError, ANCHOR_REQUIRED)

    def rows_in(self, table):
        with closing(self.store._conn()) as reader:
            (total,) = reader.execute('SELECT count(*) FROM ' + table).fetchone()
        return total

    def plans(self):
        return self.fixture.harness.plans()

    def test_domain_change_during_report_blob_write_stops_last_publication(self):
        real_write = self.assets.blobs.write
        marks = []

        def write_and_mark_report(brain, raw):
            digest = real_write(brain, raw)
            if _is_report_blob(raw):
                self.insert_marker()
                marks.append(True)
            return digest

        with patch.object(self.assets.blobs, 'write', side_effect=write_and_mark_report):
            with self.refused():
                self.fixture.create()  # the publish of the report itself is refused
        self.assertEqual(marks, [True])
        self.assertEqual(self.rows_in('improvement_comparison_reports'), 0)

    def test_domain_change_after_fresh_report_proof_stops_return(self):
        created = self.fixture.create()
        reports = self.fixture.reports()
        real_evidence = reports._evidence

        def evidence_and_mark(*args, **kwargs):
            proof = real_evidence(*args, **kwargs)
            self.insert_marker()
            return proof

        with patch.object(reports, '_evidence', side_effect=evidence_and_mark):
            with self.refused():
                reports.read(self.owner, created['report_id'])
        stored = self.rows_in('improvement_comparison_reports')
        self.assertEqual(stored, 1, 'original encrypted history remains')

    def test_domain_change_before_selection_transaction_stops_keep_base_publication(self):
        plans = self.plans()
        real_tx = self.store._Tx
        marks = []

        def commit_marker_then_open(store):
            # The marker commits in a transaction of its own; the selection then gets a
            # fresh one, so the marker lands immediately before the selection write.
            with real_tx(store) as connection:
                self.write_unanchored_marker(connection)
            marks.append(True)
            return real_tx(store)

        generation = self.fixture.lineage.frozen['generation']
        with patch.object(self.store, '_Tx', side_effect=commit_marker_then_open):
            with self.refused():
                plans.select(
                    self.owner,
                    EXPERIMENT,
                    'keep_base',
                    ordinal=None,
                    expected_generation=generation,
                    event_key='late-domain-selection',
                )
        self.assertEqual(marks, [True])
        self.assertEqual(self.rows_in('improvement_experiment_selections'), 0)

    def test_domain_change_while_owned_role_resolves_stops_result_return(self):
        async def owned_role_marks_late():
            plans = self.plans()
            execution = OperationExecution(plans, OwnerTrialService(plans.host))
            workflow = RoleWorkflow(
                execution, OperationTasks(execution, OperationRunner(execution))
            )

            async def mark_then_answer():
                self.insert_marker()
                return {'control_fixture': 'not a product or model result'}

            try:
                with self.refused():
                    await workflow._run_owned(
                        self.owner,
                        EXPERIMENT,
                        'late-domain-role-result',
                        {'control_fixture': True},
                        mark_then_answer,
                    )
            finally:
                await workflow.close()

        asyncio.run(owned_role_marks_late())


if __name__ == '__main__':
    unittest.main()
