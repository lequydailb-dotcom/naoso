"""View lineage stored in SQL and blobs is a historical record only.

It must never stand in for native evidence or for current source authority.
``ViewLineageTests.request`` and ``ViewLineageTests.load`` are borrowed by other suites,
so they only depend on ``SourceFixture`` state and module-level helpers.
"""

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

FROZEN_PIN_KEYS = (
    'experiment_id',
    'base_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)
CELL_KEYS = ('case_id', 'repeat', 'variant')
DEFINITION_SQL = 'SELECT definition_json FROM improvement_experiments WHERE id=? AND brain_id=?'
RECEIPT_SQL = 'SELECT * FROM improvement_semantic_receipts WHERE id=? AND brain_id=?'


def frozen_definition(fixture):
    """The experiment definition as it was frozen in SQL."""
    with closing(fixture.assets.store._conn()) as db:
        row = db.execute(
            DEFINITION_SQL, (fixture.comparison['experiment_id'], fixture.owner.brain_id)
        ).fetchone()
    return json.loads(row[0])


def blob_hashes_read(spy):
    return {call.args[1] for call in spy.call_args_list}


def other_variant(variant):
    return 'candidate' if variant == 'baseline' else 'baseline'


class ViewLineageTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def request(self, view_metadata, cell_index=0):
        definition = frozen_definition(self)
        comparison = self.comparison
        matrix_bytes = self.assets.blobs.read(self.owner.brain_id, comparison['matrix_blob_hash'])
        cell = matrix_cell(json.loads(matrix_bytes), cell_index)
        pins = {key: definition[key] for key in FROZEN_PIN_KEYS}
        pins |= {'candidate_bundle_hash': comparison['arm_hash']}
        variant_view = view_metadata['views'][cell['variant']]
        lineage = {
            'version': 1,
            'context_id': definition['context_id'],
            'definition_hash': comparison['definition_hash'],
            'comparison_id': comparison['id'],
            'comparison_hash': comparison_hash(comparison),
            'matrix_hash': comparison['matrix_hash'],
            'arm_ordinal': comparison['ordinal'],
            'arm_hash': comparison['arm_hash'],
            'candidate_id': self.proposal['id'],
            'pair_id': cell['pair_id'],
            'cell_position': cell_index,
        }
        return {
            'version': 4,
            'pins': pins,
            'case_set_id': definition['case_set_id'],
            **{key: cell[key] for key in CELL_KEYS},
            'engine_config': self.admitted.request['engine_config'],
            'baseline_context_hash': definition['baseline_context_hash'],
            'target_generations': {definition['target_id']: definition['base_generation']},
            'deadline_at': 1,
            'lineage': lineage,
            'view': {
                'view_id': variant_view['view_id'],
                'view_hash': variant_view['manifest_hash'],
                'binding_hash': view_metadata['binding_hash'],
            },
        }

    def load(self, request, *, current=True, require_link=False, brain=None, trial_id=None):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_view_lineage'),
            'Actual scoped view lineage reader is absent',
        )
        reader = importlib.import_module('improvement_view_lineage')
        with closing(self.assets.store._conn()) as db:
            return reader.load_view_lineage(
                db,
                brain or self.owner.brain_id,
                request,
                blobs=self.assets.blobs,
                current=current,
                require_link=require_link,
                trial_id=trial_id,
            )

    def frozen_request(self):
        return self.request(self.freeze(self.views_service()))

    def revoke_and_turn_off(self):
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='view-lineage-revoke',
        )
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='view-lineage-off')

    async def test_both_cells_prove_their_manifests_without_reading_content_or_adding_trials(
        self,
    ):
        view_metadata = self.freeze(self.views_service())
        snapshot = self.counts()
        content_hashes = {self.proposal['base_hash'], self.proposal['content_hash']}
        with patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as spy:
            for cell_index in (0, 1):
                request = self.request(view_metadata, cell_index)
                lineage_proof = self.load(request)
                proven_view = lineage_proof['view']
                self.assertEqual(proven_view['view_id'], request['view']['view_id'])
                self.assertEqual(proven_view['manifest_hash'], request['view']['view_hash'])
                self.assertEqual(proven_view['manifest']['variant'], request['variant'])
                self.assertEqual(lineage_proof['cell']['pair_id'], request['lineage']['pair_id'])
                # No trial has been linked to this view yet, so demanding a link fails.
                with self.assertRaisesRegex(PermissionError, 'view_trial_link_unavailable'):
                    self.load(request, require_link=True)
        self.assertFalse(content_hashes & blob_hashes_read(spy))
        self.assertEqual(self.counts(), snapshot)

    async def test_any_swapped_view_field_pair_or_legacy_version_is_refused(self):
        view_metadata = self.freeze(self.views_service())
        request = self.request(view_metadata)
        substitutions = (
            lambda req: req['view'].update(view_id='foreign-view'),
            lambda req: req['view'].update(view_hash='0' * 64),
            lambda req: req['view'].update(binding_hash='0' * 64),
            lambda req: req['view'].update(
                view_id=view_metadata['views'][other_variant(req['variant'])]['view_id']
            ),
            lambda req: req['lineage'].update(pair_id='0' * 64),
            lambda req: req['lineage'].update(candidate_id='foreign-candidate'),
        )
        for substitute in substitutions:
            tampered = copy.deepcopy(request)
            substitute(tampered)
            with (
                self.subTest(altered=tampered['view']),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                self.load(tampered)
        with self.assertRaises(PermissionError):
            self.load(request, brain='foreign-brain')

        # A version 2 request carries no view at all; the plain lineage reader refuses it.
        legacy_request = {key: value for key, value in request.items() if key != 'view'}
        legacy_request |= {'version': 2}
        from improvement_experiment_lineage import load_lineage

        with (
            closing(self.assets.store._conn()) as db,
            self.assertRaisesRegex(PermissionError, 'view_trial_version_required'),
        ):
            load_lineage(
                db,
                self.owner.brain_id,
                legacy_request,
                blobs=self.assets.blobs,
                current=False,
                require_link=False,
            )

    async def test_historical_read_outlives_revocation_without_observing_sources(self):
        request = self.frozen_request()
        self.revoke_and_turn_off()
        observe_forbidden = patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('History cannot observe sources'),
        )
        with observe_forbidden:
            historical = self.load(request, current=False)
            self.assertEqual(historical['view']['view_id'], request['view']['view_id'])
            with self.assertRaises(PermissionError):
                self.load(request)

    async def test_corrupting_any_manifest_or_receipt_blob_breaks_historical_reads(self):
        view_metadata = self.freeze(self.views_service())
        request = self.request(view_metadata)
        with closing(self.assets.store._conn()) as db:
            receipt = db.execute(
                RECEIPT_SQL, (view_metadata['semantic_receipt_id'], self.owner.brain_id)
            ).fetchone()
        guarded_digests = (
            view_metadata['binding_hash'],
            view_metadata['views']['baseline']['manifest_hash'],
            view_metadata['views']['candidate']['manifest_hash'],
            receipt['binding_blob_hash'],
            receipt['blob_hash'],
        )
        genuine_read = self.assets.blobs.read
        for target in guarded_digests:

            def read_with_one_corrupted(brain, key, target=target):
                original = genuine_read(brain, key)
                return b'{}' if key == target else original

            with (
                self.subTest(digest=target),
                patch.object(self.assets.blobs, 'read', side_effect=read_with_one_corrupted),
                self.assertRaises((IM.ConflictError, PermissionError, AssetUnavailable)),
            ):
                self.load(request, current=False)

    async def test_rows_written_without_publishing_are_never_trusted_as_history(self):
        # Write the view rows straight into SQL, skipping the publishing step entirely.
        insert_row = schema_fixtures.ViewScopeTests.insert
        with self.assets.store._Tx(self.assets.store) as db:
            for variant in ('baseline', 'candidate'):
                insert_row(db, 'improvement_effective_views', self.views[variant])
                insert_row(db, 'improvement_effective_view_assets', self.view_assets[variant])
            insert_row(db, 'improvement_comparison_views', self.binding)
        view_metadata = self.views_service().read_existing(self.owner, self.comparison['id'])
        with (
            patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as spy,
            self.assertRaisesRegex(PermissionError, 'comparison_view_publication_unavailable'),
        ):
            self.load(self.request(view_metadata), current=False)
        unpublished_hashes = {view_metadata['binding_hash']}
        unpublished_hashes.update(view['manifest_hash'] for view in view_metadata['views'].values())
        self.assertFalse(unpublished_hashes & blob_hashes_read(spy))


class ExplicitModeTests(unittest.TestCase):
    def test_mode_flags_must_be_real_booleans_and_trial_id_needs_a_link_proof(self):
        from improvement_view_lineage import load_view_lineage

        ambiguous_modes = (
            {'current': 1, 'require_link': False},
            {'current': False, 'require_link': 1},
            {'current': False, 'require_link': False, 'trial_id': 'unverified-trial'},
        )
        for modes in ambiguous_modes:
            with (
                self.subTest(modes=modes),
                self.assertRaisesRegex(ValueError, 'explicit_view_lineage_mode_required'),
            ):
                load_view_lineage(None, 'shape-only', None, blobs=None, **modes)


class OwnerHistoryTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = ViewLineageTests.request
    load = ViewLineageTests.load

    async def service(self):
        return await sources.SourceFixture.service(self, verdict='owner_required')

    async def test_owner_event_is_kept_in_history_while_live_verdict_stays_unknown(self):
        subject = self.semantic_subject
        proposal_id = self.proposal['id']
        evidence = subject.current_evidence(self.owner, proposal_id)
        owner_event_key = 'view-history-exact-synthetic-owner'
        subject.arbitrate(
            self.owner,
            proposal_id,
            evidence['receipt_id'],
            verdict='pass',
            reason='Synthetic isolated history fixture; no human business acceptance.',
            expected_binding_hash=evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key=owner_event_key,
        )
        lineage_proof = self.load(self.request(self.freeze(self.views_service())), current=False)
        self.assertEqual(
            lineage_proof['view']['manifest']['semantic']['owner_event_key'], owner_event_key
        )
        # The owner's pass is recorded in history but the live evidence stays unknown.
        self.assertEqual(subject.current_evidence(self.owner, proposal_id)['verdict'], 'unknown')


if __name__ == '__main__':
    unittest.main()
