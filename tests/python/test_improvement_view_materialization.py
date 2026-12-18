"""Genuine tuning inputs and workspaces; no model execution and no eligibility evidence."""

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


class ViewMaterializationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = reservations.ViewReservationTests.request
    load = reservations.ViewReservationTests.load
    bound = reservations.ViewReservationTests.bound
    live_request = reservations.ViewReservationTests.live_request

    def materialize(self, trials, metadata, position, key):
        req = self.live_request(metadata, position)
        reserved = trials.reserve(self.owner, req, event_key=key)
        asserted = trials.claim(
            self.owner, reserved['trial_id'], expected_generation=reserved['generation']
        )
        context = self.host.context_loader(self.owner, req)
        listing = trials.materialize(
            self.owner,
            reserved['trial_id'],
            expected_generation=asserted['generation'],
            lease_token=asserted['lease_token'],
            baseline_context=context,
        )
        return req, asserted, listing

    async def test_actual_pair_installs_exact_revision_and_candidate_without_canonical_bundle_fabrication(
        self,
    ):
        trials, meta_info = self.bound()
        skill = self.f.f.f.skill
        initial = skill.read_bytes()
        manifests = {}
        for slot in (0, 1):
            req, asserted, listing = self.materialize(
                trials, meta_info, slot, 'view-materialize-pair-' + str(slot)
            )
            manifests[req['variant']] = listing
            self.assertEqual(listing['version'], 3)
            self.assertEqual(listing['effective_view'], req['view'])
            with closing(self.assets.store._conn()) as conn:
                settled, _ = self.host._views.resolve_request(
                    self.owner,
                    req,
                    connection=conn,
                    require_link=True,
                    trial_id=asserted['trial_id'],
                )
                nominee_package = conn.execute(
                    'SELECT 1 FROM improvement_bundles WHERE manifest_hash=?',
                    (req['pins']['candidate_bundle_hash'],),
                ).fetchone()
            resource = settled.manifest['assets'][0]
            self.assertEqual(
                listing['assets'],
                [
                    {
                        'id': resource['id'],
                        'path': resource['canonical_ref'],
                        'hash': resource['content_hash'],
                        'content': settled.content.decode('utf-8'),
                    }
                ],
            )
            self.assertIsNone(nominee_package)
            self.assertEqual(
                hashlib.sha256(listing['assets'][0]['content'].encode()).hexdigest(),
                resource['content_hash'],
            )
            voucher = trials.workspace.prepare(asserted['trial_id'], 1, listing)
            try:
                self.assertEqual(trials.workspace.validate(voucher), listing)
                readied = trials.prepared(
                    self.owner,
                    asserted['trial_id'],
                    expected_generation=asserted['generation'],
                    lease_token=asserted['lease_token'],
                    receipt=voucher,
                )
                self.assertEqual(readied['status'], 'prepared')
            finally:
                trials.workspace.cleanup(asserted['trial_id'], 1)
        self.assertEqual(skill.read_bytes(), initial)
        self.assertEqual(
            manifests['baseline']['baseline_context'], manifests['candidate']['baseline_context']
        )
        self.assertEqual(manifests['baseline']['case'], manifests['candidate']['case'])
        self.assertNotEqual(
            manifests['baseline']['assets'][0]['id'], manifests['candidate']['assets'][0]['id']
        )

    async def test_source_changed_during_solver_read_rolls_back_exposure_and_materialization(self):
        trials, meta_info = self.bound()
        req = self.live_request(meta_info)
        reserved = trials.reserve(self.owner, req, event_key='view-materialize-source-race')
        asserted = trials.claim(
            self.owner, reserved['trial_id'], expected_generation=reserved['generation']
        )
        context = self.host.context_loader(self.owner, req)
        solver = trials.cases._solver
        with closing(self.assets.store._conn()) as conn:
            exposures = tuple(
                tuple(row)
                for row in conn.execute(
                    'SELECT * FROM improvement_case_exposures ORDER BY fingerprint'
                )
            )
        modified = False

        def skew(*args, **kwargs):
            nonlocal modified
            val = solver(*args, **kwargs)
            self.f.f.f.skill.write_bytes(
                self.f.f.f.skill.read_bytes() + b'\nOwner edit during solver read.\n'
            )
            modified = True
            return val

        with (
            patch.object(trials.cases, '_solver', side_effect=skew),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            trials.materialize(
                self.owner,
                reserved['trial_id'],
                expected_generation=asserted['generation'],
                lease_token=asserted['lease_token'],
                baseline_context=context,
            )
        self.assertTrue(
            modified, 'The test must reach the actual solver read before the source edit'
        )
        with closing(self.assets.store._conn()) as conn:
            tryout = conn.execute(
                'SELECT materialization_hash,engine_at,workspace_json FROM improvement_trial_attempts '
                'WHERE trial_id=?',
                (reserved['trial_id'],),
            ).fetchone()
            self.assertEqual(tuple(tryout), (None, None, None))
            self.assertEqual(
                tuple(
                    tuple(row)
                    for row in conn.execute(
                        'SELECT * FROM improvement_case_exposures ORDER BY fingerprint'
                    )
                ),
                exposures,
            )


class SandboxViewProtocolTests(unittest.TestCase):
    def test_view_input_rejects_malformed_or_multiple_primary_assets(self):
        from test_improvement_sandbox import SandboxTests

        active = SandboxTests().request() | {
            'version': 2,
            'effective_view': {
                'view_id': 'iv_actual',
                'view_hash': 'a' * 64,
                'binding_hash': 'b' * 64,
            },
        }
        for resources in (
            [],
            [None],
            [active['assets'][0], active['assets'][0]],
            [active['assets'][0] | {'path': 'agents/report.md'}],
        ):
            with self.subTest(assets=resources), self.assertRaises(ValueError):
                SB._manifest(active | {'assets': resources})

    def test_version1_hash_and_prompt_are_exact_and_version2_identity_is_bound(self):
        from test_improvement_sandbox import SandboxTests

        prev = SandboxTests().request()
        wanted = IM._hash(
            {
                'context': prev['baseline_context']['hash'],
                'bundle': prev['bundle_hash'],
                'assets': [
                    {key: asset[key] for key in ('id', 'path', 'hash')} for asset in prev['assets']
                ],
            }
        )
        self.assertEqual(SB._manifest(prev), prev)
        self.assertEqual(SB._effective_hash(prev), wanted)
        prompt = (
            prev['baseline_context']['content']
            + '\n\n<effective_assets>\n'
            + IM._json(prev['assets'])
            + '\n</effective_assets>\n\n<public_acceptance>\n'
            + IM._json(prev['public_contract']['content'])
            + '\n</public_acceptance>'
        )
        self.assertEqual(SB.trial_system_prompt(prev), prompt)
        active = copy.deepcopy(prev) | {
            'version': 2,
            'effective_view': {
                'view_id': 'iv_actual',
                'view_hash': 'a' * 64,
                'binding_hash': 'b' * 64,
            },
        }
        self.assertEqual(SB._manifest(active), active)
        self.assertNotEqual(SB._effective_hash(active), wanted)
        modified = copy.deepcopy(active)
        modified['effective_view']['view_hash'] = 'c' * 64
        self.assertNotEqual(SB._effective_hash(active), SB._effective_hash(modified))
        self.assertEqual(SB.trial_system_prompt(active), prompt)
        additional = copy.deepcopy(active)
        additional['effective_view']['extra'] = True
        incorrect_fingerprint = copy.deepcopy(active)
        incorrect_fingerprint['effective_view']['view_hash'] = 'invalid'
        for snapped in (
            additional,
            incorrect_fingerprint,
            prev | {'effective_view': active['effective_view']},
            active | {'version': True},
            {key: value for key, value in active.items() if key != 'effective_view'},
        ):
            with self.assertRaises(ValueError):
                SB._manifest(snapped)


if __name__ == '__main__':
    unittest.main()
