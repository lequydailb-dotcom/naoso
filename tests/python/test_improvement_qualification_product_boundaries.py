"""The engineering M0 must not turn into an ordinary comparison, selection or role product.

The private Session, host, plans and prepared operation are borrowed. The declared
candidate and static observer, historical input1 and the internal records
reservation are the seams. No native verifier success, product or quality is invented.
Seeded immutable replay events and pending join tasks are control-flow fixtures; they
are neither eligible reports nor proof that a model ran.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from improvement_blobs import AssetUnavailable
from improvement_comparison_results import ComparisonResults
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from improvement_role_workflow import RoleWorkflow
import improvement_store as improvement_store_mod
import test_improvement_qualification_operation_binding as fixture


class QualificationProductBoundaryTests(unittest.TestCase):
    setUp = fixture.QualificationOperationBindingTests.setUp

    def experiment(self):
        return self.plans.records.get(self.owner, 'association-experiment')

    def count(self, table):
        with closing(self.store._conn()) as conn:
            return conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]

    def frozen_comparison(self):
        """Hand-authored A, arm and matrix only; no successful C is claimed."""
        destination = self.association.f.target
        unparsed = self.association.f.skill.read_bytes()
        begin = unparsed.index(b'Retain owner rules.')
        authority = self.plans.authoring.declare_region(
            self.owner,
            'association-experiment',
            destination['revision_id'],
            begin,
            len(unparsed),
            expected_target_generation=1,
            event_key='product-domain-declare-region',
        )
        contender = self.plans.authoring.stage(
            self.owner,
            'association-experiment',
            {
                'version': 1,
                'target_id': destination['target_id'],
                'base_revision_id': destination['revision_id'],
                'before_hash': destination['source_hash'],
                'operation': 'replace_body_region',
                'start': begin,
                'end': len(unparsed),
                'replacement': 'Retain owner rules.\nCheck every authorized row.\n',
                'hypothesis': 'A row check could prevent omissions.',
                'failure_signature': 'Synthetic unproven omission.',
                'expected_behavior': 'Each authorized row checked once.',
                'possible_regressions': ['Duplicate checks.'],
                'evidence_refs': [],
                'angle': 'execution',
            },
            event_key='product-domain-stage-unreviewed-candidate',
        )
        bound = self.plans.bind_arm(
            self.owner,
            'association-experiment',
            contender['candidate_id'],
            authority['authority_id'],
            expected_generation=self.experiment()['generation'],
            event_key='product-domain-bind-unreviewed-arm',
        )
        locked = self.plans.freeze(
            self.owner,
            'association-experiment',
            bound['ordinal'],
            'tuning',
            expected_generation=bound['generation'],
            event_key='product-domain-freeze-empty-matrix',
        )
        self.assertEqual(self.count('improvement_trials'), 0)
        self.assertEqual(
            self.count('agent_calls'),
            1,
            'only the declared upstream prepared operation call exists',
        )
        return locked

    def test_fresh_comparison_read_declines_anchored_unanchored_and_absent_root_before_report_lookup(
        self,
    ):
        consumer = ComparisonResults.from_existing(self.assets)
        earlier = self.count('improvement_events')
        with self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'):
            consumer.read(self.owner, 'icr_no_report_exists')
        regular = improvement_store_mod.ImprovementStore(self.store, self.assets.blobs)
        with self.assertRaisesRegex(PermissionError, 'qualification_store_anchor_required'):
            ComparisonResults.from_existing(regular).read(self.owner, 'icr_no_report_exists')
        self.assertEqual(self.count('improvement_events'), earlier)
        with self.store._Tx(self.store) as conn:
            conn.execute('DROP TRIGGER improvement_events_delete')
            conn.execute(
                "DELETE FROM improvement_events WHERE operation='native_qualification_session'"
            )
        with self.assertRaises(AssetUnavailable):
            consumer.read(self.owner, 'icr_no_report_exists')
        self.assertEqual(self.count('improvement_comparison_reports'), 0)

    def test_comparison_creation_may_not_publish_ordinary_inconclusive_no_cell_report(self):
        locked = self.frozen_comparison()
        earlier = self.experiment()
        with self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'):
            ComparisonResults(self.plans).create(
                self.owner,
                locked['comparison_id'],
                expected_generation=locked['generation'],
                event_key='product-domain-no-cell-report',
            )
        self.assertEqual(self.experiment(), earlier)
        self.assertEqual(self.count('improvement_comparison_reports'), 0)
        with closing(self.store._conn()) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM improvement_events WHERE event_key='product-domain-no-cell-report'"
                ).fetchone()
            )

    def test_comparison_rerun_event_is_not_a_domain_exemption(self):
        ident, lookup_key = (
            'icp_control_fixture_no_native_results',
            'product-domain-comparison-replay',
        )
        epoch = self.experiment()['generation']
        message_body = {'comparison_id': ident, 'expected_generation': epoch}
        # A genuine immutable M0 event stands in for an early return from history.
        # Its result deliberately carries no verdict, result or eligibility claim.
        with self.store._Tx(self.store) as conn:
            self.assets._event(
                conn,
                self.owner,
                lookup_key,
                'comparison_report',
                message_body,
                {'engineering_control_fixture': 'must never be returned as ordinary product'},
            )
        earlier = self.count('improvement_events')
        with self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'):
            ComparisonResults(self.plans).create(
                self.owner, ident, expected_generation=epoch, event_key=lookup_key
            )
        self.assertEqual(self.count('improvement_events'), earlier)
        self.assertEqual(self.count('improvement_comparison_reports'), 0)

    def test_selection_keep_base_and_both_rerun_choices_decline_without_phase_change(self):
        earlier = self.experiment()
        epoch = earlier['generation']
        with (
            self.subTest(path='new_keep_base'),
            self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
        ):
            self.plans.select(
                self.owner,
                'association-experiment',
                'keep_base',
                ordinal=None,
                expected_generation=epoch,
                event_key='product-domain-new-keep-base',
            )
        for choice, ordinal in (('keep_base', None), ('candidate', 1)):
            lookup_key = 'product-domain-replay-' + choice
            message_body = {
                'experiment_id': 'association-experiment',
                'choice': choice,
                'ordinal': ordinal,
                'expected_generation': epoch,
            }
            with self.store._Tx(self.store) as conn:
                self.assets._event(
                    conn,
                    self.owner,
                    lookup_key,
                    'experiment_select',
                    message_body,
                    {
                        'engineering_control_fixture': 'no candidate or baseline selection is claimed'
                    },
                )
            with (
                self.subTest(path='replay_' + choice),
                self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
            ):
                self.plans.select(
                    self.owner,
                    'association-experiment',
                    choice,
                    ordinal=ordinal,
                    expected_generation=epoch,
                    event_key=lookup_key,
                )
        self.assertEqual(self.experiment(), earlier)
        self.assertEqual(self.count('improvement_experiment_selections'), 0)

    def test_actual_owned_role_admission_and_present_join_never_cross_domain_boundary(self):
        async def exercise():
            pipeline = RoleWorkflow(
                self.execution, OperationTasks(self.execution, OperationRunner(self.execution))
            )
            message_body = {'engineering_control_fixture': 'no model or product'}
            invocations = []

            async def maker():
                invocations.append(True)
                return None

            joined = None
            try:
                with (
                    self.subTest(path='new_factory'),
                    self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
                ):
                    await pipeline._run_owned(
                        self.owner,
                        'association-experiment',
                        'product-domain-role-new',
                        message_body,
                        maker,
                    )
                joined = asyncio.create_task(asyncio.sleep(0, result=None))
                await joined
                lookup_key = self.owner.brain_id, 'product-domain-role-existing'
                pipeline._operations[lookup_key] = (
                    improvement_store_mod._hash(message_body),
                    joined,
                    'association-experiment',
                    self.owner,
                )
                with (
                    self.subTest(path='existing_join'),
                    self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
                ):
                    await pipeline._run_owned(
                        self.owner, 'association-experiment', lookup_key[1], message_body, maker
                    )
                self.assertEqual(
                    invocations,
                    [],
                    'ordinary admission factory must never run for this actual engineering store',
                )
            finally:
                pipeline._operations.clear()
                if joined is not None:
                    await asyncio.gather(joined, return_exceptions=True)
                await pipeline.close()

        asyncio.run(exercise())
        self.assertEqual(
            self.execution.ledger.get(self.row['attempts'][-1]['call_id'])['engine_at'], None
        )

    def test_role_product_and_last_fence_decline_before_any_product_row_or_artifact_read(self):
        pipeline = RoleWorkflow(
            self.execution, OperationTasks(self.execution, OperationRunner(self.execution))
        )
        # Take a snapshot of a real PREPARED row, attempt and call, not of a successful
        # native result. It only feeds the entrypoint of the final fence.
        with closing(self.store._conn()) as conn:
            db_row = self.execution._row(conn, self.owner, self.identifier)
            try_no = self.execution._attempt(conn, db_row)
            good = {
                'row': dict(db_row),
                'attempt': dict(try_no),
                'call': self.execution.bound_call(conn, db_row, try_no),
                'trace': [],
            }
        with patch.object(
            self.execution,
            '_row',
            side_effect=AssertionError('ordinary product row read before domain fence'),
        ):
            with closing(self.store._conn()) as conn:
                for file_path, step in {
                    'product': lambda: pipeline._product(conn, self.owner, self.identifier),
                    'final_fence': lambda: pipeline._product_fence(conn, self.owner, good),
                }.items():
                    with (
                        self.subTest(path=file_path),
                        self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
                    ):
                        step()
        self.assertEqual(self.count('improvement_operation_results'), 0)


if __name__ == '__main__':
    unittest.main()
