"""Who owns a view format: guards checked against real Trial and CallLedger rows.

Every case starts from the view-source fixture, which has already admitted one
ordinary (pre-view) trial. The checks make sure the old and the new link tables
can never both claim the same comparison.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_experiment_admission import ExperimentAdmission
from improvement_experiment_protocol import matrix_cell
import test_improvement_view_sources as sources
import test_improvement_view_schema as schema_fixtures

LINK_TABLE_QUERY = "SELECT name FROM sqlite_master WHERE name='improvement_view_trial_links'"
VIEW_VARIANTS = ('baseline', 'candidate')


def raw_insert(connection, table, row):
    """Write one row straight into a table, skipping every service guard."""
    schema_fixtures.ViewScopeTests.insert(connection, table, row)


class ViewFormatOwnershipTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def first_baseline_position(self):
        """Return (position, cell) of the first matrix cell running the baseline."""
        stored = self.assets.blobs.read(self.owner.brain_id, self.comparison['matrix_blob_hash'])
        matrix = json.loads(stored)
        baseline_cells = (
            (position, matrix_cell(matrix, position))
            for position in range(self.comparison['cell_count'])
        )
        return next(pair for pair in baseline_cells if pair[1]['variant'] == 'baseline')

    def admit_cell(self, position, event_key):
        return ExperimentAdmission(self.f.plans).admit(
            self.owner,
            self.comparison['experiment_id'],
            self.comparison['id'],
            position,
            expected_generation=self.generation(),
            event_key=event_key,
        )

    async def test_v3_preparation_trial_is_refused_as_a_view_trial_link(self):
        frozen = self.freeze(self.views_service())
        position, cell = self.first_baseline_position()
        store = self.assets.store
        with closing(store._conn()) as connection:
            self.assertIsNotNone(
                connection.execute(LINK_TABLE_QUERY).fetchone(),
                'Actual immutable view Trial link table is absent',
            )
            trial_row = connection.execute(
                'SELECT * FROM improvement_trials WHERE id=?', (self.admitted.trial_id,)
            ).fetchone()
            prepared = dict(trial_row)
        self.assertEqual(json.loads(prepared['request_json'])['version'], 3)

        baseline_view = frozen['views']['baseline']
        forged_link = dict(
            comparison_id=self.comparison['id'],
            brain_id=self.owner.brain_id,
            experiment_id=self.comparison['experiment_id'],
            cell_position=position,
            trial_id=prepared['id'],
            request_hash=prepared['request_hash'],
        )
        forged_link.update(cell)
        forged_link.update(
            view_id=baseline_view['view_id'],
            view_hash=baseline_view['manifest_hash'],
            binding_hash=frozen['binding_hash'],
            created_at=1.0,
        )
        with self.assertRaises(sqlite3.IntegrityError), store._Tx(store) as connection:
            raw_insert(connection, 'improvement_view_trial_links', forged_link)

    async def test_legacy_admission_fails_on_a_view_bound_comparison_before_any_decrypt(self):
        self.freeze(self.views_service())
        position, _ = self.first_baseline_position()
        rows_before = self.counts()
        no_decrypt = patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Legacy fallback cannot decrypt')
        )
        no_probe = patch.object(
            ClaudeTrialAdapter,
            'verify',
            side_effect=AssertionError('Legacy fallback cannot probe native'),
        )
        with (
            no_decrypt,
            no_probe,
            self.assertRaisesRegex(PermissionError, 'view_trial_version_required'),
        ):
            self.admit_cell(position, 'deny-legacy-after-bound-views')
        self.assertEqual(self.counts(), rows_before)

    async def test_existing_legacy_link_blocks_raw_sql_view_binding_as_one_transaction(self):
        position, _ = self.first_baseline_position()
        capable = {'supported': True, 'capability_hash': 'c' * 64}
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=capable):
            legacy = self.admit_cell(position, 'real-legacy-before-view-binding')
        store = self.assets.store
        with closing(store._conn()) as connection:
            self.assertIsNotNone(
                connection.execute(
                    'SELECT 1 FROM improvement_experiment_trial_links WHERE trial_id=?',
                    (legacy.trial_id,),
                ).fetchone()
            )
        rows_before = self.counts()
        with self.assertRaises(sqlite3.IntegrityError), store._Tx(store) as connection:
            for variant in VIEW_VARIANTS:
                raw_insert(connection, 'improvement_effective_views', self.views[variant])
                raw_insert(
                    connection, 'improvement_effective_view_assets', self.view_assets[variant]
                )
            raw_insert(connection, 'improvement_comparison_views', self.binding)
        # The partial inserts above must have been rolled back together.
        self.assertEqual(self.counts(), rows_before)


class LegacyLineageShapeTests(unittest.TestCase):
    def test_bad_lineage_value_is_a_shape_error_before_sql_or_decrypt(self):
        from improvement_experiment_lineage import require_experiment_version

        with closing(sqlite3.connect(':memory:')) as memory_db:
            for broken_lineage in (None, {}, False):
                request = {'version': 2, 'pins': {}, 'lineage': broken_lineage}
                with self.subTest(lineage=broken_lineage), self.assertRaises(ValueError):
                    require_experiment_version(memory_db, 'shape-only-brain', request)


if __name__ == '__main__':
    unittest.main()
