"""ViewQualification refuses a final claim it does not own, over real stores.

These are the denial paths only: a tuning comparison, a missing or foreign
comparison, a borrowed transaction, or a consumed qualification relabelled as
regression. None may read plaintext or leave a claim row behind. No eligible
final selection is invented here.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import sqlite3
import unittest
from contextlib import closing
from contextlib import contextmanager
from unittest.mock import patch

from resonance_store import Principal
from improvement_cases import CaseStore
import test_improvement_view_sources as sources
import test_improvement_view_qualification_schema as schema_fixtures

QUALIFICATION_TABLES = (
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_view_qualification_links',
)


def factory():
    """The real ViewQualification class, or None when the module is missing."""
    if importlib.util.find_spec('improvement_view_qualification') is None:
        return None
    module = importlib.import_module('improvement_view_qualification')
    return getattr(module, 'ViewQualification', None)


class SpecificQualifierTests(unittest.TestCase):
    def test_concrete_owned_qualifier_cannot_be_replaced_by_caller_objects(self):
        qualification_class = factory()
        self.assertTrue(
            callable(qualification_class), 'The concrete owned final qualifier is absent'
        )
        with self.assertRaisesRegex(TypeError, 'concrete_same_store_qualification_required'):
            qualification_class(object(), object())


class ViewQualificationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    definition = schema_fixtures.ViewQualificationSchemaTests.definition
    unrelated_claim = schema_fixtures.ViewQualificationSchemaTests.unrelated_claim

    def tallies_with_assertions(self):
        """Fixture row counts plus the three qualification tables."""
        with closing(self.assets.store._conn()) as conn:
            qualification_counts = tuple(
                conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in QUALIFICATION_TABLES
            )
        return self.counts() + qualification_counts

    def qualifier(self):
        qualification_class = factory()
        self.assertTrue(
            callable(qualification_class), 'The concrete owned final qualifier is absent'
        )
        views = self.views_service()
        self.freeze(views)
        return qualification_class(self.f.plans, views)

    @contextmanager
    def blob_reads_forbidden(self, message):
        with patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message)):
            yield

    async def test_real_tuning_comparison_cannot_claim_final_pool_before_private_read(self):
        qualification = self.qualifier()
        counts_before, generation = self.tallies_with_assertions(), self.generation()
        with self.assets.store._Tx(self.assets.store) as conn:
            with (
                self.blob_reads_forbidden('Tuning cannot read final authority'),
                self.assertRaisesRegex(PermissionError, 'view_final_comparison_required'),
            ):
                qualification._reserve_in(
                    conn, self.owner, self.comparison['id'], expected_generation=generation
                )
        self.assertEqual(self.tallies_with_assertions(), counts_before)

    async def test_missing_or_foreign_comparison_has_no_claim_or_plaintext_side_effect(self):
        qualification = self.qualifier()
        counts_before, generation = self.tallies_with_assertions(), self.generation()
        ungranted_owner = Principal('owner', 'owner', self.owner.brain_id + '-ungranted')
        refused_requests = (
            (self.owner, 'missing-final-comparison'),
            (ungranted_owner, self.comparison['id']),
        )
        for principal, comparison_id in refused_requests:
            with self.assets.store._Tx(self.assets.store) as conn:
                with (
                    self.blob_reads_forbidden('No scope may read plaintext'),
                    self.assertRaises(PermissionError),
                ):
                    qualification._reserve_in(
                        conn, principal, comparison_id, expected_generation=generation
                    )
        self.assertEqual(self.tallies_with_assertions(), counts_before)

    async def test_reservation_composition_requires_existing_exact_store_transaction(self):
        qualification = self.qualifier()
        counts_before = self.tallies_with_assertions()
        # A plain connection with no open transaction.
        with closing(self.assets.store._conn()) as conn:
            with (
                self.blob_reads_forbidden('No transaction cannot decrypt'),
                self.assertRaisesRegex(ValueError, 'case_store_transaction_required'),
            ):
                qualification._reserve_in(
                    conn,
                    self.owner,
                    self.comparison['id'],
                    expected_generation=self.generation(),
                )
        # An open transaction, but on some other database.
        with closing(sqlite3.connect(':memory:')) as foreign:
            foreign.execute('BEGIN')
            with (
                self.blob_reads_forbidden('Foreign DB cannot decrypt'),
                self.assertRaisesRegex(ValueError, 'case_store_transaction_mismatch'),
            ):
                qualification._reserve_in(
                    foreign,
                    self.owner,
                    self.comparison['id'],
                    expected_generation=self.generation(),
                )
        self.assertEqual(self.tallies_with_assertions(), counts_before)

    async def test_consumed_qualification_cannot_be_relabelled_as_regression_while_real_regression_remains_allowed(
        self,
    ):
        qualification, cases = self.qualifier(), CaseStore(self.assets)
        # The fixture's genuine regression set passes the alias check.
        with closing(self.assets.store._conn()) as conn:
            qualification._regression_aliases(
                conn, self.owner.brain_id, self.definition()['case_set_id']
            )
        claim = self.unrelated_claim()
        with closing(self.assets.store._conn()) as conn:
            pins = json.loads(
                conn.execute(
                    'SELECT pins_json FROM improvement_qualification WHERE id=?',
                    (claim['reservation_id'],),
                ).fetchone()[0]
            )
            claimed_case = json.loads(
                conn.execute(
                    'SELECT case_json FROM improvement_cases WHERE case_set_id=?',
                    (claim['case_set_id'],),
                ).fetchone()[0]
            )
        consumed = cases.consume_qualification(
            self.owner,
            claim['reservation_id'],
            pins,
            event_key='consume-unrelated-qualification-for-regression-alias',
        )
        self.assertEqual(consumed['status'], 'consumed')
        relabelled_case = {
            'id': 'renamed-consumed-regression',
            'family_key': 'renamed-consumed-family',
            'split': 'regression',
            'task': 'Untrusted relabelled qualification input.',
            'snapshot_ids': claimed_case['snapshot_ids'],
            'answer': {'value': 'technical'},
            'evaluator_refs': [],
        }
        relabelled_set = cases.put_case_set(
            self.owner,
            [relabelled_case],
            177,
            event_key='declare-consumed-qualification-regression-alias',
        )
        with closing(self.assets.store._conn()) as conn:
            with (
                self.blob_reads_forbidden('Regression alias checks are SQL only'),
                self.assertRaisesRegex(
                    PermissionError, 'view_final_regression_qualification_alias'
                ),
            ):
                qualification._regression_aliases(
                    conn, self.owner.brain_id, relabelled_set['case_set_id']
                )


if __name__ == '__main__':
    unittest.main()
