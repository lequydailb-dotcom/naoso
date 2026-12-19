"""Real tuning inputs and workspaces, with no model run and no eligibility evidence.

Other suites reuse ``ViewMaterializationTests`` methods and reach ``SourceFixture``
through this module's ``sources`` name, so both stay as they are.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import improvement_sandbox as SB
import test_improvement_view_reservations as reservations
import test_improvement_view_sources as sources

CANDIDATE_BUNDLE_SQL = 'SELECT 1 FROM improvement_bundles WHERE manifest_hash=?'
EXPOSURES_SQL = 'SELECT * FROM improvement_case_exposures ORDER BY fingerprint'
ATTEMPT_PRODUCTS_SQL = (
    'SELECT materialization_hash,engine_at,workspace_json FROM improvement_trial_attempts '
    'WHERE trial_id=?'
)
SAMPLE_EFFECTIVE_VIEW = {
    'view_id': 'iv_actual',
    'view_hash': 'a' * 64,
    'binding_hash': 'b' * 64,
}


def case_exposures(db):
    """Every exposure row as plain tuples, in a stable order."""
    return tuple(tuple(row) for row in db.execute(EXPOSURES_SQL))


def claim_reserved(trials, owner, trial_request, event_key):
    reserved = trials.reserve(owner, trial_request, event_key=event_key)
    claimed = trials.claim(owner, reserved['trial_id'], expected_generation=reserved['generation'])
    return reserved, claimed


def expected_installed_assets(resolved):
    """What the workspace manifest should list for the single resolved primary asset."""
    primary = resolved.manifest['assets'][0]
    entry = {
        'id': primary['id'],
        'path': primary['canonical_ref'],
        'hash': primary['content_hash'],
        'content': resolved.content.decode('utf-8'),
    }
    return primary, [entry]


def sandbox_request():
    from test_improvement_sandbox import SandboxTests

    return SandboxTests().request()


def with_effective_view(workspace_manifest):
    """A version 2 copy of ``manifest`` bound to the sample effective view."""
    return workspace_manifest | {'version': 2, 'effective_view': dict(SAMPLE_EFFECTIVE_VIEW)}


class ViewMaterializationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = reservations.ViewReservationTests.request
    load = reservations.ViewReservationTests.load
    bound = reservations.ViewReservationTests.bound
    live_request = reservations.ViewReservationTests.live_request

    def materialize(self, trials, view_metadata, cell_index, key):
        trial_request = self.live_request(view_metadata, cell_index)
        reserved, claimed = claim_reserved(trials, self.owner, trial_request, key)
        baseline = self.host.context_loader(self.owner, trial_request)
        workspace_manifest = trials.materialize(
            self.owner,
            reserved['trial_id'],
            expected_generation=claimed['generation'],
            lease_token=claimed['lease_token'],
            baseline_context=baseline,
        )
        return trial_request, claimed, workspace_manifest

    def check_prepared_workspace(self, trials, claimed, workspace_manifest):
        trial_id = claimed['trial_id']
        receipt = trials.workspace.prepare(trial_id, 1, workspace_manifest)
        try:
            self.assertEqual(trials.workspace.validate(receipt), workspace_manifest)
            prepared = trials.prepared(
                self.owner,
                trial_id,
                expected_generation=claimed['generation'],
                lease_token=claimed['lease_token'],
                receipt=receipt,
            )
            self.assertEqual(prepared['status'], 'prepared')
        finally:
            trials.workspace.cleanup(trial_id, 1)

    async def test_both_cells_install_the_exact_view_asset_without_inventing_a_bundle(
        self,
    ):
        trials, view_metadata = self.bound()
        skill_file = self.f.f.f.skill
        skill_bytes = skill_file.read_bytes()
        by_variant = {}
        for cell_index in (0, 1):
            event_key = 'view-materialize-pair-' + str(cell_index)
            trial_request, claimed, workspace_manifest = self.materialize(
                trials, view_metadata, cell_index, event_key
            )
            by_variant[trial_request['variant']] = workspace_manifest
            self.assertEqual(workspace_manifest['version'], 3)
            self.assertEqual(workspace_manifest['effective_view'], trial_request['view'])
            with closing(self.assets.store._conn()) as db:
                resolved, _ = self.host._views.resolve_request(
                    self.owner,
                    trial_request,
                    connection=db,
                    require_link=True,
                    trial_id=claimed['trial_id'],
                )
                bundle_row = db.execute(
                    CANDIDATE_BUNDLE_SQL, (trial_request['pins']['candidate_bundle_hash'],)
                ).fetchone()
            primary, expected_assets = expected_installed_assets(resolved)
            self.assertEqual(workspace_manifest['assets'], expected_assets)
            # The candidate is installed from the view, never from a fabricated bundle row.
            self.assertIsNone(bundle_row)
            installed_text = workspace_manifest['assets'][0]['content']
            self.assertEqual(
                hashlib.sha256(installed_text.encode()).hexdigest(), primary['content_hash']
            )
            self.check_prepared_workspace(trials, claimed, workspace_manifest)

        self.assertEqual(skill_file.read_bytes(), skill_bytes)
        baseline, candidate = by_variant['baseline'], by_variant['candidate']
        self.assertEqual(baseline['baseline_context'], candidate['baseline_context'])
        self.assertEqual(baseline['case'], candidate['case'])
        self.assertNotEqual(baseline['assets'][0]['id'], candidate['assets'][0]['id'])

    async def test_skill_edit_during_the_solver_read_undoes_exposures_and_materialization(self):
        trials, view_metadata = self.bound()
        trial_request = self.live_request(view_metadata)
        reserved, claimed = claim_reserved(
            trials, self.owner, trial_request, 'view-materialize-source-race'
        )
        baseline = self.host.context_loader(self.owner, trial_request)
        real_solver = trials.cases._solver
        with closing(self.assets.store._conn()) as db:
            exposures_before = case_exposures(db)
        edited = False

        def solve_then_edit_skill(*args, **kwargs):
            # Let the solver read the source, then change the skill file underneath it.
            nonlocal edited
            solution = real_solver(*args, **kwargs)
            skill_file = self.f.f.f.skill
            skill_file.write_bytes(skill_file.read_bytes() + b'\nOwner edit during solver read.\n')
            edited = True
            return solution

        with (
            patch.object(trials.cases, '_solver', side_effect=solve_then_edit_skill),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            trials.materialize(
                self.owner,
                reserved['trial_id'],
                expected_generation=claimed['generation'],
                lease_token=claimed['lease_token'],
                baseline_context=baseline,
            )
        self.assertTrue(edited, 'The test must reach the actual solver read before the source edit')
        with closing(self.assets.store._conn()) as db:
            attempt = db.execute(ATTEMPT_PRODUCTS_SQL, (reserved['trial_id'],)).fetchone()
            self.assertEqual(tuple(attempt), (None, None, None))
            self.assertEqual(case_exposures(db), exposures_before)


class WorkspaceViewProtocolTests(unittest.TestCase):
    def test_view_manifest_needs_exactly_one_well_formed_primary_asset(self):
        viewed = with_effective_view(sandbox_request())
        primary = viewed['assets'][0]
        bad_asset_lists = (
            [],
            [None],
            [primary, primary],
            [primary | {'path': 'agents/report.md'}],
        )
        for assets in bad_asset_lists:
            with self.subTest(assets=assets), self.assertRaises(ValueError):
                SB._manifest(viewed | {'assets': assets})

    def test_v1_hash_and_prompt_are_stable_and_v2_binds_the_view_identity(self):
        legacy = sandbox_request()
        asset_keys = ('id', 'path', 'hash')
        legacy_hash = IM._hash(
            {
                'context': legacy['baseline_context']['hash'],
                'bundle': legacy['bundle_hash'],
                'assets': [{key: asset[key] for key in asset_keys} for asset in legacy['assets']],
            }
        )
        self.assertEqual(SB._manifest(legacy), legacy)
        self.assertEqual(SB._effective_hash(legacy), legacy_hash)
        expected_prompt = ''.join(
            (
                legacy['baseline_context']['content'],
                '\n\n<effective_assets>\n',
                IM._json(legacy['assets']),
                '\n</effective_assets>\n\n<public_acceptance>\n',
                IM._json(legacy['public_contract']['content']),
                '\n</public_acceptance>',
            )
        )
        self.assertEqual(SB.trial_system_prompt(legacy), expected_prompt)

        # Version 2 binds the view into the hash but leaves the prompt text untouched.
        viewed = with_effective_view(copy.deepcopy(legacy))
        self.assertEqual(SB._manifest(viewed), viewed)
        self.assertNotEqual(SB._effective_hash(viewed), legacy_hash)
        other_view = copy.deepcopy(viewed)
        other_view['effective_view']['view_hash'] = 'c' * 64
        self.assertNotEqual(SB._effective_hash(viewed), SB._effective_hash(other_view))
        self.assertEqual(SB.trial_system_prompt(viewed), expected_prompt)

        extra_field = copy.deepcopy(viewed)
        extra_field['effective_view']['extra'] = True
        bad_hash = copy.deepcopy(viewed)
        bad_hash['effective_view']['view_hash'] = 'invalid'
        malformed = (
            extra_field,
            bad_hash,
            legacy | {'effective_view': viewed['effective_view']},
            viewed | {'version': True},
            {key: value for key, value in viewed.items() if key != 'effective_view'},
        )
        for broken in malformed:
            with self.assertRaises(ValueError):
                SB._manifest(broken)


if __name__ == '__main__':
    unittest.main()
