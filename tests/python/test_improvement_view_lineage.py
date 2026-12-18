"""SQL/blob view lineage is only history, never native or current source authority."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_experiment_protocol import comparison_hash, matrix_cell
import test_improvement_view_sources as sources
import test_improvement_view_schema as schema_fixtures


class ViewLineageTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def request(self, metadata, position=0):
        with closing(self.assets.store._conn()) as conn:
            locked = json.loads(
                conn.execute(
                    'SELECT definition_json FROM improvement_experiments WHERE id=? AND brain_id=?',
                    (self.comparison['experiment_id'], self.owner.brain_id),
                ).fetchone()[0]
            )
        grid = json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.comparison['matrix_blob_hash'])
        )
        cell = matrix_cell(grid, position)
        return {
            'version': 4,
            'pins': {
                key: locked[key]
                for key in (
                    'experiment_id',
                    'base_bundle_hash',
                    'contract_hash',
                    'case_set_hash',
                    'engine_config_hash',
                    'grant_hash',
                    'scope_hash',
                    'policy_version',
                )
            }
            | {'candidate_bundle_hash': self.comparison['arm_hash']},
            'case_set_id': locked['case_set_id'],
            **{key: cell[key] for key in ('case_id', 'repeat', 'variant')},
            'engine_config': self.admitted.request['engine_config'],
            'baseline_context_hash': locked['baseline_context_hash'],
            'target_generations': {locked['target_id']: locked['base_generation']},
            'deadline_at': 1,
            'lineage': {
                'version': 1,
                'context_id': locked['context_id'],
                'definition_hash': self.comparison['definition_hash'],
                'comparison_id': self.comparison['id'],
                'comparison_hash': comparison_hash(self.comparison),
                'matrix_hash': self.comparison['matrix_hash'],
                'arm_ordinal': self.comparison['ordinal'],
                'arm_hash': self.comparison['arm_hash'],
                'candidate_id': self.proposal['id'],
                'pair_id': cell['pair_id'],
                'cell_position': position,
            },
            'view': {
                'view_id': metadata['views'][cell['variant']]['view_id'],
                'view_hash': metadata['views'][cell['variant']]['manifest_hash'],
                'binding_hash': metadata['binding_hash'],
            },
        }

    def load(self, request, *, current=True, require_link=False, brain=None, trial_id=None):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_lineage'),
            'Actual scoped view lineage reader is absent',
        )
        module = importlib.import_module('improvement_view_lineage')
        with closing(self.assets.store._conn()) as conn:
            return module.load_view_lineage(
                conn,
                brain or self.owner.brain_id,
                request,
                blobs=self.assets.blobs,
                current=current,
                require_link=require_link,
                trial_id=trial_id,
            )

    async def test_real_pair_authenticates_both_manifests_without_content_answers_or_new_trials(
        self,
    ):
        meta_info = self.freeze(self.views_service())
        prior = self.counts()
        content = {self.proposal['base_hash'], self.proposal['content_hash']}
        with patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads:
            for slot in (0, 1):
                req = self.request(meta_info, slot)
                proof = self.load(req)
                self.assertEqual(proof['view']['view_id'], req['view']['view_id'])
                self.assertEqual(proof['view']['manifest_hash'], req['view']['view_hash'])
                self.assertEqual(proof['view']['manifest']['variant'], req['variant'])
                self.assertEqual(proof['cell']['pair_id'], req['lineage']['pair_id'])
                with self.assertRaisesRegex(PermissionError, 'view_trial_link_unavailable'):
                    self.load(req, require_link=True)
        self.assertFalse(content & {call.args[1] for call in reads.call_args_list})
        self.assertEqual(self.counts(), prior)

    async def test_foreign_view_variant_hash_pair_and_legacy_substitutions_reject(self):
        meta_info = self.freeze(self.views_service())
        req = self.request(meta_info)
        for edit in (
            lambda r: r['view'].update(view_id='foreign-view'),
            lambda r: r['view'].update(view_hash='0' * 64),
            lambda r: r['view'].update(binding_hash='0' * 64),
            lambda r: r['view'].update(
                view_id=meta_info['views'][
                    'candidate' if r['variant'] == 'baseline' else 'baseline'
                ]['view_id']
            ),
            lambda r: r['lineage'].update(pair_id='0' * 64),
            lambda r: r['lineage'].update(candidate_id='foreign-candidate'),
        ):
            tweaked = copy.deepcopy(req)
            edit(tweaked)
            with (
                self.subTest(altered=tweaked['view']),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                self.load(tweaked)
        with self.assertRaises(PermissionError):
            self.load(req, brain='foreign-brain')
        legacy = {key: value for key, value in req.items() if key != 'view'} | {'version': 2}
        from improvement_experiment_lineage import load_lineage

        with (
            closing(self.assets.store._conn()) as conn,
            self.assertRaisesRegex(PermissionError, 'view_trial_version_required'),
        ):
            load_lineage(
                conn,
                self.owner.brain_id,
                legacy,
                blobs=self.assets.blobs,
                current=False,
                require_link=False,
            )

    async def test_history_survives_revocation_without_source_or_native_observation(self):
        meta_info = self.freeze(self.views_service())
        req = self.request(meta_info)
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='view-lineage-revoke',
        )
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='view-lineage-off')
        with patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('History cannot observe sources'),
        ):
            self.assertEqual(
                self.load(req, current=False)['view']['view_id'], req['view']['view_id']
            )
            with self.assertRaises(PermissionError):
                self.load(req)

    async def test_tampered_manifest_proof_and_receipt_bytes_fail_historical_integrity(self):
        meta_info = self.freeze(self.views_service())
        req = self.request(meta_info)
        with closing(self.assets.store._conn()) as conn:
            voucher = conn.execute(
                'SELECT * FROM improvement_semantic_receipts WHERE id=? AND brain_id=?',
                (meta_info['semantic_receipt_id'], self.owner.brain_id),
            ).fetchone()
        consumer = self.assets.blobs.read
        for checksum in (
            meta_info['binding_hash'],
            meta_info['views']['baseline']['manifest_hash'],
            meta_info['views']['candidate']['manifest_hash'],
            voucher['binding_blob_hash'],
            voucher['blob_hash'],
        ):

            def damaged(brain, key):
                plain = consumer(brain, key)
                return b'{}' if key == checksum else plain

            with (
                self.subTest(digest=checksum),
                patch.object(self.assets.blobs, 'read', side_effect=damaged),
                self.assertRaises((IM.ConflictError, PermissionError, AssetUnavailable)),
            ):
                self.load(req, current=False)

    async def test_sql_metadata_without_real_publication_never_becomes_historical_authority(self):
        with self.assets.store._Tx(self.assets.store) as conn:
            for flavor in ('baseline', 'candidate'):
                schema_fixtures.ViewScopeTests.insert(
                    conn, 'improvement_effective_views', self.views[flavor]
                )
                schema_fixtures.ViewScopeTests.insert(
                    conn, 'improvement_effective_view_assets', self.view_assets[flavor]
                )
            schema_fixtures.ViewScopeTests.insert(
                conn, 'improvement_comparison_views', self.binding
            )
        meta_info = self.views_service().read_existing(self.owner, self.comparison['id'])
        with (
            patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads,
            self.assertRaisesRegex(PermissionError, 'comparison_view_publication_unavailable'),
        ):
            self.load(self.request(meta_info), current=False)
        barred = {
            meta_info['binding_hash'],
            *(item['manifest_hash'] for item in meta_info['views'].values()),
        }
        self.assertFalse(barred & {call.args[1] for call in reads.call_args_list})


class OvertModeTests(unittest.TestCase):
    def test_modes_are_typed_and_trial_identity_requires_link_verification(self):
        from improvement_view_lineage import load_view_lineage

        for regimes in (
            {'current': 1, 'require_link': False},
            {'current': False, 'require_link': 1},
            {'current': False, 'require_link': False, 'trial_id': 'unverified-trial'},
        ):
            with (
                self.subTest(modes=regimes),
                self.assertRaisesRegex(ValueError, 'explicit_view_lineage_mode_required'),
            ):
                load_view_lineage(None, 'shape-only', None, blobs=None, **regimes)


class OwnerTrailTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = ViewLineageTests.request
    load = ViewLineageTests.load

    async def service(self):
        return await sources.SourceFixture.service(self, verdict='owner_required')

    async def test_exact_synthetic_owner_event_survives_history_without_erasing_unknown(self):
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        label = 'view-history-exact-synthetic-owner'
        self.semantic_subject.arbitrate(
            self.owner,
            self.proposal['id'],
            evidence['receipt_id'],
            verdict='pass',
            reason='Synthetic isolated history fixture; no human business acceptance.',
            expected_binding_hash=evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key=label,
        )
        meta_info = self.freeze(self.views_service())
        req = self.request(meta_info)
        proof = self.load(req, current=False)
        self.assertEqual(proof['view']['manifest']['semantic']['owner_event_key'], label)
        self.assertEqual(
            self.semantic_subject.current_evidence(self.owner, self.proposal['id'])['verdict'],
            'unknown',
        )


if __name__ == '__main__':
    unittest.main()
