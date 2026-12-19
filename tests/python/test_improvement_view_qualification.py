"""Final qualification claims are refused by the owned qualifier itself, against real stores.

Every refusal must leave the claim tables untouched and must never decrypt private
plaintext; nothing here hand-builds an eligible selection.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from resonance_store import Principal
from improvement_cases import CaseStore
import test_improvement_view_sources as sources
import test_improvement_view_qualification_schema as schema_fixtures

CLAIM_TABLES = (
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_view_qualification_links',
)


def load_qualifier_class():
    """Return the shipped ViewQualification class, or None when the module is missing."""
    if importlib.util.find_spec('improvement_view_qualification') is None:
        return None
    module = importlib.import_module('improvement_view_qualification')
    return getattr(module, 'ViewQualification', None)


class OwnedQualifierConstructionTests(unittest.TestCase):
    def test_foreign_collaborators_are_rejected_at_construction(self):
        qualifier_class = load_qualifier_class()
        self.assertTrue(callable(qualifier_class), 'The concrete owned final qualifier is absent')
        with self.assertRaisesRegex(TypeError, 'concrete_same_store_qualification_required'):
            qualifier_class(object(), object())


class ViewQualificationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    definition = schema_fixtures.ViewQualificationSchemaTests.definition
    unrelated_claim = schema_fixtures.ViewQualificationSchemaTests.unrelated_claim

    def claim_row_counts(self):
        """Fixture counts plus the row count of every qualification claim table."""
        with closing(self.assets.store._conn()) as connection:
            claim_counts = [
                connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in CLAIM_TABLES
            ]
        return self.counts() + tuple(claim_counts)

    def build_qualifier(self):
        qualifier_class = load_qualifier_class()
        self.assertTrue(callable(qualifier_class), 'The concrete owned final qualifier is absent')
        views = self.views_service()
        self.freeze(views)
        return qualifier_class(self.f.plans, views)

    def forbid_blob_reads(self, reason):
        """Make any plaintext read fail loudly with the given reason."""
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(reason))

    def fetch_json(self, connection, sql, key):
        return json.loads(connection.execute(sql, (key,)).fetchone()[0])

    async def test_tuning_comparison_is_refused_before_any_private_read(self):
        qualifier = self.build_qualifier()
        before = self.claim_row_counts()
        generation = self.generation()
        with self.assets.store._Tx(self.assets.store) as connection:
            with (
                self.forbid_blob_reads('Tuning cannot read final authority'),
                self.assertRaisesRegex(PermissionError, 'view_final_comparison_required'),
            ):
                qualifier._reserve_in(
                    connection, self.owner, self.comparison['id'], expected_generation=generation
                )
        self.assertEqual(self.claim_row_counts(), before)

    async def test_unknown_or_ungranted_comparison_leaves_no_trace(self):
        qualifier = self.build_qualifier()
        before = self.claim_row_counts()
        generation = self.generation()
        stranger = Principal('owner', 'owner', self.owner.brain_id + '-ungranted')
        attempts = [
            (self.owner, 'missing-final-comparison'),
            (stranger, self.comparison['id']),
        ]
        for principal, comparison_id in attempts:
            with self.assets.store._Tx(self.assets.store) as connection:
                with (
                    self.forbid_blob_reads('No scope may read plaintext'),
                    self.assertRaises(PermissionError),
                ):
                    qualifier._reserve_in(
                        connection, principal, comparison_id, expected_generation=generation
                    )
        self.assertEqual(self.claim_row_counts(), before)

    async def test_reserving_needs_an_open_transaction_on_the_same_store(self):
        qualifier = self.build_qualifier()
        before = self.claim_row_counts()
        with closing(self.assets.store._conn()) as plain_connection:
            with (
                self.forbid_blob_reads('No transaction cannot decrypt'),
                self.assertRaisesRegex(ValueError, 'case_store_transaction_required'),
            ):
                qualifier._reserve_in(
                    plain_connection,
                    self.owner,
                    self.comparison['id'],
                    expected_generation=self.generation(),
                )
        with closing(sqlite3.connect(':memory:')) as other_database:
            other_database.execute('BEGIN')
            with (
                self.forbid_blob_reads('Foreign DB cannot decrypt'),
                self.assertRaisesRegex(ValueError, 'case_store_transaction_mismatch'),
            ):
                qualifier._reserve_in(
                    other_database,
                    self.owner,
                    self.comparison['id'],
                    expected_generation=self.generation(),
                )
        self.assertEqual(self.claim_row_counts(), before)

    async def test_consumed_qualification_cannot_return_disguised_as_a_regression_set(self):
        qualifier = self.build_qualifier()
        case_store = CaseStore(self.assets)
        # A genuine regression set must still pass the alias check.
        with closing(self.assets.store._conn()) as connection:
            qualifier._regression_aliases(
                connection, self.owner.brain_id, self.definition()['case_set_id']
            )
        claim = self.unrelated_claim()
        with closing(self.assets.store._conn()) as connection:
            claim_pins = self.fetch_json(
                connection,
                'SELECT pins_json FROM improvement_qualification WHERE id=?',
                claim['reservation_id'],
            )
            claimed_case = self.fetch_json(
                connection,
                'SELECT case_json FROM improvement_cases WHERE case_set_id=?',
                claim['case_set_id'],
            )
        consumed = case_store.consume_qualification(
            self.owner,
            claim['reservation_id'],
            claim_pins,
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
        disguised_set = case_store.put_case_set(
            self.owner,
            [relabelled_case],
            177,
            event_key='declare-consumed-qualification-regression-alias',
        )
        with closing(self.assets.store._conn()) as connection:
            with (
                self.forbid_blob_reads('Regression alias checks are SQL only'),
                self.assertRaisesRegex(
                    PermissionError, 'view_final_regression_qualification_alias'
                ),
            ):
                qualifier._regression_aliases(
                    connection, self.owner.brain_id, disguised_set['case_set_id']
                )


if __name__ == '__main__':
    unittest.main()
