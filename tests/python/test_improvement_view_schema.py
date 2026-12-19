"""Real schema6 view tables: upgrade, rollback and SQL guards. No engine or runtime authority."""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as store
import test_improvement_semantic_review as semantic_tests
from improvement_experiment_protocol import comparison_hash
from improvement_view_protocol import view_hash
from improvement_view_protocol import view_manifest

VARIANTS = ('baseline', 'candidate')
CANDIDATE_BASE_KEYS = ('base_revision_id', 'base_hash', 'base_generation')
TARGET_IDENTITY_KEYS = ('canonical_ref', 'identity', 'protected_hash', 'ownership')
DEFINITION_KEYS = (
    'engine_config_hash',
    'baseline_context_hash',
    'contract_hash',
    'case_set_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)
ASSET_COPY_KEYS = (
    'canonical_ref',
    'before_hash',
    'content_hash',
    'identity',
    'authority_hash',
    'origin',
)
VIEW_TABLES = (
    'improvement_effective_views',
    'improvement_effective_view_assets',
    'improvement_comparison_views',
)
GENERATION_OF_EXPERIMENT = (
    'SELECT generation FROM improvement_experiments WHERE id=? AND brain_id=?'
)
ANY_GENERATION = 'SELECT generation FROM improvement_experiments'


def pick(source, keys):
    return {key: source[key] for key in keys}


def first_value(connection, sql, params=()):
    return connection.execute(sql, params).fetchone()[0]


def row_by_id(connection, table, row_id):
    return dict(connection.execute('SELECT * FROM ' + table + ' WHERE id=?', (row_id,)).fetchone())


def history(database):
    """Every row of every improvement table, so a test can prove nothing was rewritten."""
    with closing(database._conn()) as connection:
        names = connection.execute(
            'SELECT name FROM sqlite_master '
            "WHERE type='table' AND name LIKE 'improvement_%' ORDER BY name"
        )
        snapshot = {}
        for (table,) in names.fetchall():
            rows = connection.execute('SELECT * FROM ' + table + ' ORDER BY rowid')
            snapshot[table] = [tuple(row) for row in rows]
        return snapshot


def authorize_bind_and_freeze(test, candidate, generation_query, event_keys):
    """Walk one staged candidate through diff authority, arm binding and comparison freeze.

    Module level on purpose: asyncSetUp is borrowed by other test classes that lack our methods.
    """
    authorize_key, bind_key, freeze_key = event_keys
    plans = test.f.plans
    authority = plans.authoring.authorize_diff(
        test.owner,
        candidate['candidate_id'],
        expected_generation=1,
        before_hash=candidate['base_hash'],
        after_hash=candidate['content_hash'],
        event_key=authorize_key,
    )
    with closing(test.assets.store._conn()) as connection:
        generation = first_value(connection, *generation_query)
    bound = plans.bind_arm(
        test.owner,
        'association-experiment',
        candidate['candidate_id'],
        authority['authority_id'],
        expected_generation=generation,
        event_key=bind_key,
    )
    return plans.freeze(
        test.owner,
        'association-experiment',
        bound['ordinal'],
        'tuning',
        expected_generation=bound['generation'],
        event_key=freeze_key,
    )


def manifest_for(variant, brain, proposal, target, definition, comparison, pins, receipt):
    """The view manifest one variant (baseline or candidate) would be executed under."""
    is_baseline = variant == 'baseline'
    asset = {
        'id': proposal['base_revision_id'] if is_baseline else proposal['id'],
        'canonical_ref': target['canonical_ref'],
        'before_hash': proposal['base_hash'],
        'content_hash': proposal['base_hash'] if is_baseline else proposal['content_hash'],
        'identity': target['identity'],
        'authority_hash': pins['source_authority_hash'],
        'origin': variant,
    }
    return view_manifest(
        {
            'version': 1,
            'evidence_class': 'technical',
            'brain_id': brain,
            'experiment_id': proposal['experiment_id'],
            'context_id': proposal['context_id'],
            'context_generation': definition['context_generation'],
            'comparison_id': comparison['id'],
            'comparison_hash': comparison_hash(comparison),
            'definition_hash': comparison['definition_hash'],
            'arm_ordinal': comparison['ordinal'],
            'arm_hash': comparison['arm_hash'],
            'candidate_id': proposal['id'],
            'variant': variant,
            'target': {
                'target_id': proposal['target_id'],
                **pick(proposal, CANDIDATE_BASE_KEYS),
                **pick(target, TARGET_IDENTITY_KEYS),
            },
            **pick(definition, DEFINITION_KEYS),
            'source_authority_hash': pins['source_authority_hash'],
            'semantic': {
                'receipt_id': receipt['id'],
                'binding_hash': receipt['binding_hash'],
                'assessment_hash': receipt['assessment_hash'],
                'dependency_hash': pins['dependency_hash'],
                'owner_event_key': None,
            },
            'assets': [asset],
        }
    )


class ViewScopeTests(unittest.IsolatedAsyncioTestCase):
    # The real preparation, admission and settled role publication, driven through an injected
    # synthetic SDK adapter. What this proves is SQL behaviour, never native qualification.
    _semantic = semantic_tests.SemanticReviewTests
    setUp = _semantic.setUp
    factory = _semantic.factory
    prepare = _semantic.prepare
    adapter = _semantic.adapter
    body_patch = _semantic.body_patch
    service = _semantic.service
    review = _semantic.review

    async def asyncSetUp(self):
        self.semantic_subject = await self.service()
        reviewed = await self.review(self.semantic_subject)
        brain = self.owner.brain_id
        frozen = authorize_bind_and_freeze(
            self,
            self.candidate,
            (GENERATION_OF_EXPERIMENT, ('association-experiment', brain)),
            (
                'views-authorize-exact-diff',
                'views-bind-actual-arm',
                'views-freeze-actual-comparison',
            ),
        )
        with closing(self.assets.store._conn()) as connection:
            self.comparison = row_by_id(
                connection, 'improvement_comparisons', frozen['comparison_id']
            )
            self.proposal = row_by_id(
                connection, 'improvement_skill_candidates', self.candidate['candidate_id']
            )
            self.target = row_by_id(connection, 'improvement_targets', self.proposal['target_id'])
            receipt = row_by_id(connection, 'improvement_semantic_receipts', reviewed['receipt_id'])
            definition = json.loads(
                first_value(connection, 'SELECT definition_json FROM improvement_experiments')
            )
            self.arm = dict(
                connection.execute('SELECT * FROM improvement_experiment_arms').fetchone()
            )
        pins = json.loads(self.assets.blobs.read(brain, receipt['binding_blob_hash']))
        proposal = self.proposal
        self.manifests = {}
        self.views = {}
        self.view_assets = {}
        for variant in VARIANTS:
            manifest = manifest_for(
                variant, brain, proposal, self.target, definition, self.comparison, pins, receipt
            )
            digest = self.assets.blobs.write(brain, store._json(manifest).encode())
            self.assertEqual(digest, view_hash(manifest))
            view_id = 'view_' + variant
            self.manifests[variant] = manifest
            self.views[variant] = {
                'id': view_id,
                'brain_id': brain,
                'experiment_id': proposal['experiment_id'],
                'target_id': proposal['target_id'],
                'context_id': proposal['context_id'],
                'comparison_id': self.comparison['id'],
                'variant': variant,
                'candidate_id': proposal['id'],
                **pick(proposal, CANDIDATE_BASE_KEYS),
                'source_authority_hash': pins['source_authority_hash'],
                'semantic_receipt_id': receipt['id'],
                'manifest_hash': digest,
                'manifest_blob_hash': digest,
                'created_at': 1.0,
            }
            asset = manifest['assets'][0]
            self.view_assets[variant] = {
                'view_id': view_id,
                'brain_id': brain,
                'position': 0,
                'asset_id': asset['id'],
                **pick(asset, ASSET_COPY_KEYS),
            }
        proof = {
            'comparison_id': self.comparison['id'],
            'base_view_id': 'view_baseline',
            'candidate_view_id': 'view_candidate',
            'semantic_receipt_id': receipt['id'],
            'manifest_hashes': [self.views[variant]['manifest_hash'] for variant in VARIANTS],
        }
        proof_hash = self.assets.blobs.write(brain, store._json(proof).encode())
        self.binding = dict(proof)
        del self.binding['manifest_hashes']
        self.binding['brain_id'] = brain
        self.binding['binding_hash'] = proof_hash
        self.binding['binding_blob_hash'] = proof_hash
        self.binding['created_at'] = 1.0
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_schema'),
            'Actual immutable view SQL is absent',
        )

    @staticmethod
    def insert(connection, table, row):
        columns = ','.join(row)
        placeholders = ','.join('?' * len(row))
        connection.execute(
            f'INSERT INTO {table}({columns}) VALUES({placeholders})', tuple(row.values())
        )

    def transaction(self):
        return self.assets.store._Tx(self.assets.store)

    def save(self, *, assets=True, binding=True):
        with self.transaction() as connection:
            for variant in VARIANTS:
                self.insert(connection, 'improvement_effective_views', self.views[variant])
                if assets:
                    self.insert(
                        connection, 'improvement_effective_view_assets', self.view_assets[variant]
                    )
            if binding:
                self.insert(connection, 'improvement_comparison_views', self.binding)

    def rejected(self, table, row):
        with self.assertRaises(sqlite3.IntegrityError), self.transaction() as connection:
            self.insert(connection, table, row)

    async def test_saved_pair_reads_back_cold_and_leaves_the_canonical_skill_untouched(self):
        skill_file = self.f.f.f.skill
        original_skill = skill_file.read_bytes()
        self.save()
        reader = store.read_existing(self.assets.store.path, self.assets.blobs)
        no_decrypt = patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Cold metadata cannot decrypt')
        )
        no_migration = patch.object(
            self.assets.store,
            '_backup_before',
            side_effect=AssertionError('Cold metadata cannot migrate'),
        )
        with no_decrypt, no_migration, closing(reader.store._conn()) as connection:
            stored_views = connection.execute(
                'SELECT * FROM improvement_effective_views ORDER BY variant'
            )
            self.assertEqual([dict(row) for row in stored_views], [self.views[v] for v in VARIANTS])
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            current_revision = first_value(
                connection,
                'SELECT current_revision_id FROM improvement_targets WHERE id=?',
                (self.target['id'],),
            )
            self.assertEqual(current_revision, self.proposal['base_revision_id'])
        for variant, manifest in self.manifests.items():
            blob = self.assets.blobs.read(
                self.owner.brain_id, self.views[variant]['manifest_blob_hash']
            )
            self.assertEqual(json.loads(blob), manifest)
        self.assertEqual(skill_file.read_bytes(), original_skill)

    async def test_view_rows_with_foreign_scope_or_source_fields_are_refused(self):
        wrong_values = {
            'brain_id': 'foreign-brain',
            'experiment_id': 'foreign-experiment',
            'target_id': 'foreign-target',
            'context_id': 'foreign-context',
            'comparison_id': 'foreign-comparison',
            'candidate_id': 'foreign-candidate',
            'semantic_receipt_id': 'foreign-receipt',
            'base_revision_id': 'foreign-base',
            'base_hash': '0' * 64,
            'base_generation': 99,
            'source_authority_hash': '0' * 64,
            'variant': 'live',
            'manifest_hash': '0' * 64,
        }
        for key, wrong in wrong_values.items():
            with self.subTest(key=key):
                self.rejected('improvement_effective_views', {**self.views['baseline'], key: wrong})

    async def test_asset_rows_must_match_body_source_origin_and_the_only_position(self):
        self.save(assets=False, binding=False)
        for variant in VARIANTS:
            opposite = 'candidate' if variant == 'baseline' else 'baseline'
            wrong_values = {
                'asset_id': 'foreign-asset',
                'brain_id': 'foreign-brain',
                'position': 1,
                'canonical_ref': 'skills/other/SKILL.md',
                'before_hash': '0' * 64,
                'content_hash': '0' * 64,
                'identity': '0' * 64,
                'authority_hash': '0' * 64,
                'origin': opposite,
            }
            for key, wrong in wrong_values.items():
                with self.subTest(variant=variant, key=key):
                    changed = {**self.view_assets[variant], key: wrong}
                    self.rejected('improvement_effective_view_assets', changed)

    async def test_binding_needs_both_complete_variants_and_the_exact_receipt(self):
        self.save(assets=False, binding=False)
        # Views without their asset rows cannot be bound yet.
        self.rejected('improvement_comparison_views', self.binding)
        with self.transaction() as connection:
            for asset_row in self.view_assets.values():
                self.insert(connection, 'improvement_effective_view_assets', asset_row)
        bad_bindings = (
            {'brain_id': 'foreign-brain'},
            {'base_view_id': 'view_candidate'},
            {'candidate_view_id': 'view_baseline'},
            {'semantic_receipt_id': 'foreign-receipt'},
            {'binding_hash': '0' * 64},
            {'comparison_id': 'foreign-comparison'},
        )
        for changes in bad_bindings:
            self.rejected('improvement_comparison_views', {**self.binding, **changes})
        with self.transaction() as connection:
            self.insert(connection, 'improvement_comparison_views', self.binding)

    async def test_saved_rows_never_change_and_each_variant_and_binding_is_unique(self):
        self.save()
        for table in VIEW_TABLES:
            for statement in ('UPDATE ' + table + ' SET brain_id=brain_id', 'DELETE FROM ' + table):
                with (
                    self.subTest(statement=statement),
                    self.assertRaisesRegex(sqlite3.IntegrityError, 'immutable'),
                    self.transaction() as connection,
                ):
                    connection.execute(statement)
        second_baseline = {**self.views['baseline'], 'id': 'duplicate_view'}
        self.rejected('improvement_effective_views', second_baseline)
        self.rejected('improvement_effective_view_assets', self.view_assets['baseline'])
        self.rejected('improvement_comparison_views', self.binding)

    async def test_parts_of_another_valid_candidate_cannot_be_spliced_into_the_binding(self):
        self.save()
        other = self.f.plans.authoring.stage(
            self.owner,
            'association-experiment',
            self.body_patch('Retain owner rules.\nVerify totals twice.\n'),
            event_key='views-second-actual-candidate',
        )
        with closing(self.assets.store._conn()) as connection:
            generation = first_value(connection, ANY_GENERATION)
        other_review = await self.semantic_subject.review(
            self.owner,
            other['candidate_id'],
            expected_generation=generation,
            event_key='views-second-actual-review',
        )
        other_frozen = authorize_bind_and_freeze(
            self,
            other,
            (ANY_GENERATION,),
            ('views-second-exact-diff', 'views-second-bind-arm', 'views-second-freeze-comparison'),
        )
        other_comparison = other_frozen['comparison_id']
        splices = (
            {'candidate_id': other['candidate_id']},
            {'semantic_receipt_id': other_review['receipt_id']},
            {'comparison_id': other_comparison},
            {'comparison_id': other_comparison, 'candidate_id': other['candidate_id']},
        )
        for changes in splices:
            spliced = {**self.views['candidate'], 'id': 'spliced_view', **changes}
            self.rejected('improvement_effective_views', spliced)

        other_view = dict(self.views['candidate'])
        other_view['id'] = 'other_candidate_view'
        other_view['comparison_id'] = other_comparison
        other_view['candidate_id'] = other['candidate_id']
        other_view['semantic_receipt_id'] = other_review['receipt_id']
        other_asset = dict(self.view_assets['candidate'])
        other_asset['view_id'] = other_view['id']
        other_asset['asset_id'] = other['candidate_id']
        other_asset['content_hash'] = other['content_hash']
        # These rows pass the SQL checks, yet that is no validated encrypted manifest and no
        # host execution authority: Task2 still has to authenticate the real plaintext.
        with self.transaction() as connection:
            self.insert(connection, 'improvement_effective_views', other_view)
            self.insert(connection, 'improvement_effective_view_assets', other_asset)
        mixed_binding = {**self.binding, 'candidate_view_id': other_view['id']}
        self.rejected('improvement_comparison_views', mixed_binding)

    async def test_a_dropped_view_trigger_is_refused_and_never_silently_repaired(self):
        schema = importlib.import_module('improvement_view_schema')
        with self.transaction() as connection:
            schema.assert_installed(connection)
            connection.execute('DROP TRIGGER improvement_effective_view_scope')
        rows_before = history(self.assets.store)
        with (
            closing(self.assets.store._conn()) as connection,
            self.assertRaisesRegex(store.ConflictError, 'view_schema_changed'),
        ):
            schema.assert_installed(connection)
        # The audit for the current version rejects the drifted tables rather than fixing them.
        with self.assertRaises(store.ConflictError):
            store.ensure(self.assets.store)
        self.assertEqual(history(self.assets.store), rows_before)
        with closing(self.assets.store._conn()) as connection:
            trigger = connection.execute(
                "SELECT name FROM sqlite_master WHERE name='improvement_effective_view_scope'"
            ).fetchone()
            self.assertIsNone(trigger)


if __name__ == '__main__':
    unittest.main()
