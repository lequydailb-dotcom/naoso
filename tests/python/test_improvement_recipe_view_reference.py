"""Real SQL, Fernet and source owners; synthetic fixtures say nothing about native readiness."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store as improvement_store_mod
from improvement_blobs import AssetUnavailable
from improvement_trial_context import ContextSource, capture_context
from improvement_trial_semantics import capture_semantics
import test_improvement_host_snapshots as source_module
import test_improvement_preparation as fixture_module
import test_improvement_experiment_selection as selection_module
import test_improvement_improver_inputs as prepared_module
from test_improvement_recipe_archive import semantic_capture, traced_selection_cells

import test_improvement_view_sources as view_sources
import test_improvement_view_execution as view_execution


class RecipeViewReferenceTests(view_sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    owned_service = view_execution.ViewExecutionTests.owned_service
    admit = view_execution.ViewExecutionTests.admit
    view_adapter_factory = view_execution.ViewExecutionTests.view_adapter_factory

    def setUp(self):
        with patch.object(source_module.HostSnapshotTests, 'context_capture', semantic_capture):
            view_sources.SourceFixture.setUp(self)

    async def finished_views(self):
        import improvement_claude as native
        from improvement_trial_runner import TrialRunner
        from improvement_comparison_results import ComparisonResults
        from improvement_recipe_archive import RecipeArchive

        svc, _ = self.owned_service()
        self.trials, self.executed, self.closed, self.workspaces = svc.trials, 0, 0, {}
        observed_value = []
        for offset in (0, 1):
            with patch.object(
                native.ClaudeTrialAdapter,
                'verify',
                return_value={'supported': True, 'capability_hash': 'd' * 64},
            ):
                accepted = self.admit(svc, key='archive-view-storage-cell-' + str(offset))
            outcome = await TrialRunner(
                self.trials,
                context_loader=self.host.context_loader,
                live_guard=self.host.live_guard,
                adapter_factory=self.view_adapter_factory,
            ).run(self.owner, accepted.trial_id)
            self.assertEqual(outcome['status'], 'completed', outcome)
            observed_value.append(accepted.trial_id)
        summaries = ComparisonResults(self.f.plans)
        summaries.create(
            self.owner,
            self.comparison['id'],
            expected_generation=self.generation(),
            event_key='archive-view-storage-report',
        )
        bundle = RecipeArchive(self.f.plans)
        epoch = self.generation()
        with closing(self.assets.store._conn()) as conn:
            captured = bundle._capture(
                conn, self.owner, 'association-experiment', self.proposal['id'], epoch, 1
            )
            self.assertTrue(
                set(observed_value) <= {reference['trial_id'] for reference in captured['refs']}
            )
            self.assertTrue(
                all(
                    json.loads(
                        conn.execute(
                            'SELECT request_json FROM improvement_trials WHERE id=?', (experiment,)
                        ).fetchone()[0]
                    )['version']
                    == 4
                    for experiment in observed_value
                )
            )
        return bundle, observed_value, epoch

    def grab_view(self, archive, generation, key, *, principal=None):
        return archive.capture(
            self.owner if principal is None else principal,
            'association-experiment',
            self.proposal['id'],
            {
                'kind': 'procedure',
                'cue': 'When checking view evidence',
                'procedure': 'Check the controlling subtotal.',
                'applicability': [],
                'exclusions': [],
                'expires_at': time.time() + 4000000,
            },
            expected_generation=generation,
            expected_context_generation=1,
            event_key=key,
        )

    def no_view_publication(self):
        with closing(self.assets.store._conn()) as conn:
            for relation in (
                'improvement_recipes',
                'improvement_recipe_states',
                'improvement_recipe_trial_refs',
            ):
                self.assertEqual(
                    conn.execute('SELECT count(*) FROM ' + relation).fetchone()[0], 0, relation
                )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM improvement_events WHERE operation='recipe_capture'"
                ).fetchone()[0],
                0,
            )

    def tampered_stored(self, table, column, value, identifier, key='trial_id'):
        # Negative case only (forensic corruption): ordinary writers cannot produce
        # this state. Every SQL guard goes back before the public reader runs.
        with self.assets.store._Tx(self.assets.store) as conn:
            triggers = list(
                conn.execute(
                    "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                    (table,),
                )
            )
            for cause in triggers:
                conn.execute('DROP TRIGGER ' + cause['name'])
            conn.execute(
                'UPDATE ' + table + ' SET ' + column + '=? WHERE ' + key + '=?', (value, identifier)
            )
            for cause in triggers:
                conn.execute(cause['sql'])

    def assert_sql_refusal(self, row, pin):
        with closing(self.assets.store._conn()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'recipe_trial_scope_mismatch'):
                    conn.execute(
                        'INSERT INTO improvement_recipes('
                        + ','.join(row)
                        + ') VALUES('
                        + ','.join('?' for _ in row)
                        + ')',
                        list(row.values()),
                    )
                    conn.execute(
                        'INSERT INTO improvement_recipe_trial_refs VALUES(?,?,?,?,?,?,?,?,?)',
                        (
                            row['id'],
                            self.owner.brain_id,
                            0,
                            pin['trial_id'],
                            pin['attempt'],
                            pin['result_id'],
                            pin['result_hash'],
                            pin['trace_hash'],
                            pin['trace_count'],
                        ),
                    )
            finally:
                conn.rollback()

    async def test_actual_archive_declines_stored_view_comparison_binding_source_result_cell_and_request_deviation(
        self,
    ):
        bundle, observed_value, epoch = await self.finished_views()
        with closing(self.assets.store._conn()) as conn:
            hyperlink = dict(
                conn.execute(
                    "SELECT * FROM improvement_view_trial_links WHERE variant='candidate'"
                ).fetchone()
            )
            experiment = dict(
                conn.execute(
                    'SELECT * FROM improvement_trials WHERE id=?', (hyperlink['trial_id'],)
                ).fetchone()
            )
            baseline = conn.execute(
                "SELECT id FROM improvement_effective_views WHERE variant='baseline'"
            ).fetchone()[0]
            asset_entry = dict(
                conn.execute(
                    'SELECT * FROM improvement_effective_view_assets WHERE view_id=?',
                    (hyperlink['view_id'],),
                ).fetchone()
            )
            outcome = dict(
                conn.execute(
                    'SELECT * FROM improvement_trial_results WHERE trial_id=?',
                    (hyperlink['trial_id'],),
                ).fetchone()
            )
        req = json.loads(experiment['request_json'])
        foreign_comparison = copy.deepcopy(req)
        foreign_comparison['lineage']['comparison_id'] = 'foreign-comparison'
        edits = [
            (
                'improvement_view_trial_links',
                'view_id',
                baseline,
                hyperlink['view_id'],
                hyperlink['trial_id'],
                'trial_id',
            ),
            (
                'improvement_view_trial_links',
                'binding_hash',
                '0' * 64,
                hyperlink['binding_hash'],
                hyperlink['trial_id'],
                'trial_id',
            ),
            (
                'improvement_view_trial_links',
                'cell_position',
                3999,
                hyperlink['cell_position'],
                hyperlink['trial_id'],
                'trial_id',
            ),
            (
                'improvement_effective_view_assets',
                'authority_hash',
                '0' * 64,
                asset_entry['authority_hash'],
                hyperlink['view_id'],
                'view_id',
            ),
            (
                'improvement_trial_results',
                'result_hash',
                '0' * 64,
                outcome['result_hash'],
                outcome['id'],
                'id',
            ),
            (
                'improvement_trials',
                'request_json',
                improvement_store_mod._json(foreign_comparison),
                experiment['request_json'],
                experiment['id'],
                'id',
            ),
            (
                'improvement_trials',
                'request_hash',
                '0' * 64,
                experiment['request_hash'],
                experiment['id'],
                'id',
            ),
        ]
        for relation, column, broken, pristine, ident, lookup_key in edits:
            with self.subTest(table=relation, column=column):
                try:
                    self.tampered_stored(relation, column, broken, ident, lookup_key)
                    if column == 'request_json':
                        self.tampered_stored(
                            'improvement_trials',
                            'request_hash',
                            improvement_store_mod._hash(foreign_comparison),
                            experiment['id'],
                            'id',
                        )
                    with self.assertRaises(
                        (
                            PermissionError,
                            improvement_store_mod.ConflictError,
                            AssetUnavailable,
                            ValueError,
                        )
                    ):
                        self.grab_view(bundle, epoch, 'archive-corrupt-view-' + column)
                    self.no_view_publication()
                finally:
                    self.tampered_stored(relation, column, pristine, ident, lookup_key)
                    if column == 'request_json':
                        self.tampered_stored(
                            'improvement_trials',
                            'request_hash',
                            experiment['request_hash'],
                            experiment['id'],
                            'id',
                        )
        from resonance_store import Principal

        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Foreign brain cannot decrypt archive evidence'),
        ):
            with self.assertRaises(PermissionError):
                self.grab_view(
                    bundle,
                    epoch,
                    'archive-foreign-view-brain',
                    principal=Principal('owner', 'foreign-owner', 'foreign-brain'),
                )
        self.no_view_publication()
        # The valid graph stays readable after each of the corruption controls.
        persisted = self.grab_view(bundle, epoch, 'archive-restored-view-graph')
        self.assertEqual(persisted['kind'], 'recorded')

    async def test_view_archive_current_withdrawal_and_tardy_trace_during_last_blob_write_decline(
        self,
    ):
        from improvement_trial_evidence import _packet

        bundle, observed_value, epoch = await self.finished_views()
        experiment = observed_value[-1]
        with closing(self.assets.store._conn()) as conn:
            series = conn.execute(
                'SELECT max(sequence)+1 FROM improvement_trial_observations WHERE trial_id=?',
                (experiment,),
            ).fetchone()[0]
        _, raw = _packet(
            {
                'version': 1,
                'sequence': series,
                'type': 'worker_error',
                'reason': 'late_view_storage_observation',
                'error_type': 'SyntheticFixture',
            }
        )
        checksum = self.assets.blobs.write(self.owner.brain_id, raw)
        do_write, injected = self.assets.blobs.write, False

        def tardy(brain, raw):
            nonlocal injected
            persisted = do_write(brain, raw)
            if json.loads(raw).get('kind') == 'recipe' and not injected:
                injected = True
                with self.assets.store._Tx(self.assets.store) as conn:
                    conn.execute(
                        'INSERT INTO improvement_trial_observations VALUES(?,?,1,?,?,?,?,1,?)',
                        (
                            experiment,
                            brain,
                            series,
                            'worker_error',
                            checksum,
                            improvement_store_mod._json([checksum]),
                            time.time(),
                        ),
                    )
            return persisted

        with (
            patch.object(self.assets.blobs, 'write', side_effect=tardy),
            self.assertRaises((improvement_store_mod.ConflictError, AssetUnavailable)),
        ):
            self.grab_view(bundle, epoch, 'archive-late-view-trace')
        self.assertTrue(injected)
        self.no_view_publication()
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='archive-revoked-current-view-source',
        )
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Revoked current authority cannot decrypt'),
        ):
            with self.assertRaises((PermissionError, improvement_store_mod.ConflictError)):
                self.grab_view(bundle, epoch, 'archive-revoked-current-view')
        self.no_view_publication()

    async def test_last_source_callback_may_not_change_authenticated_view_asset_sql_before_publication(
        self,
    ):
        bundle, observed_value, epoch = await self.finished_views()
        with closing(self.assets.store._conn()) as connection:
            asset_entry = dict(
                connection.execute(
                    'SELECT a.* FROM improvement_effective_view_assets a '
                    "JOIN improvement_effective_views v ON v.id=a.view_id WHERE v.variant='candidate'"
                ).fetchone()
            )
            cause = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='improvement_effective_view_assets_update'"
            ).fetchone()[0]
        author_guard, observe = bundle.authoring._guard, self.host._snapshot_observe
        active, calls, injected = None, 0, False

        def remember(connection, *positional):
            nonlocal active
            outcome = author_guard(connection, *positional)
            active = connection
            return outcome

        def last_callback(*positional):
            nonlocal calls, injected
            outcome = observe(*positional)
            if active is not None:
                calls += 1
                if calls == 2:
                    # Negative case only: corrupt through the connection the final callback
                    # owns, and put every guard back before the archive's SQL-only
                    # publication fence runs.
                    active.execute('DROP TRIGGER improvement_effective_view_assets_update')
                    active.execute(
                        'UPDATE improvement_effective_view_assets SET authority_hash=? WHERE view_id=?',
                        ('0' * 64, asset_entry['view_id']),
                    )
                    active.execute(cause)
                    injected = True
            return outcome

        with (
            patch.object(bundle.authoring, '_guard', side_effect=remember),
            patch.object(self.host, '_snapshot_observe', side_effect=last_callback),
            self.assertRaisesRegex(improvement_store_mod.ConflictError, 'recipe_authority_changed'),
        ):
            self.grab_view(bundle, epoch, 'archive-last-callback-view-asset')
        self.assertTrue(injected)
        self.no_view_publication()
        with closing(self.assets.store._conn()) as connection:
            self.assertEqual(
                connection.execute(
                    'SELECT authority_hash FROM improvement_effective_view_assets WHERE view_id=?',
                    (asset_entry['view_id'],),
                ).fetchone()[0],
                asset_entry['authority_hash'],
            )

    async def test_current_ten_archives_all_actual_view_before_after_refs_without_promoting_grade(
        self,
    ):
        bundle, observed_value, epoch = await self.finished_views()
        persisted = self.grab_view(bundle, epoch, 'archive-view-current-ten')
        spec = json.loads(self.assets.blobs.read(self.owner.brain_id, persisted['manifest_hash']))
        wanted = set(observed_value) | {
            reference['trial_id']
            for reference in spec['source_basis']['preparation']['result_refs']
        }
        self.assertEqual(wanted, {reference['trial_id'] for reference in spec['trial_refs']})
        self.assertEqual(spec['verdict'], 'confounded')
        self.assertFalse(spec['confidence_basis']['business_proof'])
        self.assertEqual(spec['confidence_basis']['transfer'], 'unverified')
        with closing(self.assets.store._conn()) as conn:
            canonical = [
                dict(db_row)
                for db_row in conn.execute(
                    'SELECT * FROM improvement_recipe_trial_refs ORDER BY position'
                )
            ]
            for offset, reference in enumerate(spec['trial_refs']):
                self.assertEqual(
                    canonical[offset],
                    {
                        'recipe_id': persisted['recipe_id'],
                        'brain_id': self.owner.brain_id,
                        'position': offset,
                        **{
                            lookup_key: item_value
                            for lookup_key, item_value in reference.items()
                            if lookup_key != 'request_hash'
                        },
                    },
                )
            self.assertEqual(
                conn.execute(
                    'SELECT count(*) FROM improvement_experiment_trial_links WHERE trial_id IN (?,?)',
                    observed_value,
                ).fetchone()[0],
                0,
            )
            formula = dict(
                conn.execute(
                    'SELECT * FROM improvement_recipes WHERE id=?', (persisted['recipe_id'],)
                ).fetchone()
            )
            hyperlink = dict(
                conn.execute(
                    "SELECT * FROM improvement_view_trial_links WHERE variant='candidate'"
                ).fetchone()
            )
            anchor = next(
                reference
                for reference in spec['trial_refs']
                if reference['trial_id'] == hyperlink['trial_id']
            )
        # Check the new normalized SQL boundary without the host reader,
        # against negative-only corruption of an owned link.
        for attribute_name, item_value in (
            ('binding_hash', '0' * 64),
            ('view_hash', '0' * 64),
            ('cell_position', 3999),
            ('request_hash', '0' * 64),
        ):
            try:
                self.tampered_stored(
                    'improvement_view_trial_links',
                    attribute_name,
                    item_value,
                    hyperlink['trial_id'],
                )
                db_row = {
                    **formula,
                    'id': 'ir_sql_bad_' + attribute_name,
                    'manifest_hash': 'f' * 64,
                    'manifest_blob_hash': 'f' * 64,
                }
                with self.subTest(sql_guard=attribute_name):
                    self.assert_sql_refusal(db_row, anchor)
            finally:
                self.tampered_stored(
                    'improvement_view_trial_links',
                    attribute_name,
                    hyperlink[attribute_name],
                    hyperlink['trial_id'],
                )
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_recipes').fetchone()[0], 1
            )
            experiment = dict(
                conn.execute(
                    'SELECT * FROM improvement_trials WHERE id=?', (hyperlink['trial_id'],)
                ).fetchone()
            )
        pristine = json.loads(experiment['request_json'])
        # Not even a forensic request/link hash pair can relabel the pins of the
        # frozen v4 experiment bundle, contract and case set at this SQL boundary.
        for attribute_name in (
            'base_bundle_hash',
            'candidate_bundle_hash',
            'contract_hash',
            'case_set_hash',
        ):
            altered = copy.deepcopy(pristine)
            altered['pins'][attribute_name] = '0' * 64
            checksum = improvement_store_mod._hash(altered)
            try:
                self.tampered_stored(
                    'improvement_trials',
                    'request_json',
                    improvement_store_mod._json(altered),
                    experiment['id'],
                    'id',
                )
                self.tampered_stored(
                    'improvement_trials', 'request_hash', checksum, experiment['id'], 'id'
                )
                self.tampered_stored(
                    'improvement_view_trial_links', 'request_hash', checksum, experiment['id']
                )
                db_row = {
                    **formula,
                    'id': 'ir_sql_bad_' + attribute_name,
                    'manifest_hash': 'f' * 64,
                    'manifest_blob_hash': 'f' * 64,
                }
                with self.subTest(sql_request_pin=attribute_name):
                    self.assert_sql_refusal(db_row, anchor)
            finally:
                self.tampered_stored(
                    'improvement_trials',
                    'request_json',
                    experiment['request_json'],
                    experiment['id'],
                    'id',
                )
                self.tampered_stored(
                    'improvement_trials',
                    'request_hash',
                    experiment['request_hash'],
                    experiment['id'],
                    'id',
                )
                self.tampered_stored(
                    'improvement_view_trial_links',
                    'request_hash',
                    hyperlink['request_hash'],
                    experiment['id'],
                )
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_recipes').fetchone()[0], 1
            )

    async def test_exact_past_nine_still_declines_actual_view_refs_atomically(self):
        import improvement_recipe_schema as nine

        bundle, observed_value, epoch = await self.finished_views()
        # Fixture of a historical schema only: owned view and result rows stay unchanged.
        with self.assets.store._Tx(self.assets.store) as conn:
            conn.execute('DROP TRIGGER improvement_recipe_trial_scope')
            conn.execute(
                next(
                    statement
                    for statement in nine.statements()
                    if statement.startswith('CREATE TRIGGER improvement_recipe_trial_scope ')
                )
            )
            conn.execute('UPDATE improvement_schema SET version=9')
            nine.assert_installed(conn)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'recipe_trial_scope_mismatch'):
            self.grab_view(bundle, epoch, 'archive-view-historical-nine')
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_recipes').fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM improvement_events WHERE operation='recipe_capture'"
                ).fetchone()[0],
                0,
            )


if __name__ == '__main__':
    unittest.main()
