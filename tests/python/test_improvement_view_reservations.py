"""Genuine v4 reservations in the existing ledger; no native query readiness."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_trials import TrialStore
from improvement_trial_views import read_trial
import test_improvement_view_sources as sources
import test_improvement_view_lineage as lineage_fixtures


class ViewReservationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    request = lineage_fixtures.ViewLineageTests.request
    load = lineage_fixtures.ViewLineageTests.load

    def bound(self):
        unit = self.views_service()
        meta_info = self.freeze(unit)
        trials = self.f.plans.admission.trials
        trials.bind_views(unit)
        self.host.bind_views(unit)
        return trials, meta_info

    def live_request(self, metadata, position=0):
        return self.request(metadata, position) | {'deadline_at': time.time() + 120}

    async def test_actual_v4_pair_reserves_existing_calls_links_and_cold_replay(self):
        trials, meta_info = self.bound()
        prior = self.counts()[-1]
        stored = []
        for slot in (0, 1):
            req = self.live_request(meta_info, slot)
            label = 'view-reserve-real-cell-' + str(slot)
            reserved = trials.reserve(self.owner, req, event_key=label)
            stored.append((req, label, reserved))
            self.assertEqual(reserved['request'], req)
            self.assertEqual(trials.reserve(self.owner, req, event_key=label), reserved)
            self.assertEqual(
                self.load(req, require_link=True, trial_id=reserved['trial_id'])['cell']['variant'],
                req['variant'],
            )
            with closing(self.assets.store._conn()) as conn:
                invocation = conn.execute(
                    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
                    'WHERE a.trial_id=? AND a.brain_id=?',
                    (reserved['trial_id'], self.owner.brain_id),
                ).fetchone()
            self.assertEqual(invocation['purpose'], 'improve_probe')
            self.assertIsNone(invocation['engine_at'])
            with patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Cold metadata cannot decrypt'),
            ):
                self.assertEqual(
                    read_trial(self.assets, self.owner, reserved['trial_id'])['effective_view'],
                    req['view'],
                )
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_view_trial_links').fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_experiment_trial_links').fetchone()[
                    0
                ],
                0,
            )
        self.assertEqual(self.counts()[-1], prior + 2)
        self.host.revoke(
            self.owner,
            self.comparison['experiment_id'],
            expected_generation=1,
            event_key='view-reserve-pair-revoke',
        )
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='view-reserve-pair-policy-off'
        )
        with patch.object(
            self.assets.blobs,
            'read',
            side_effect=AssertionError('Historical replay cannot decrypt'),
        ):
            for req, label, reserved in stored:
                self.assertEqual(trials.reserve(self.owner, req, event_key=label), reserved)
                self.assertEqual(
                    read_trial(self.assets, self.owner, reserved['trial_id'])['effective_view'],
                    req['view'],
                )

    async def test_unbound_lower_store_cannot_reserve_view_work_before_any_plaintext(self):
        meta_info = self.freeze(self.views_service())
        req, tallies = self.live_request(meta_info), self.counts()
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Missing concrete resolver cannot decrypt'),
            ),
            self.assertRaisesRegex(PermissionError, 'view_resolver_unavailable'),
        ):
            TrialStore(self.assets).reserve(
                self.owner, req, event_key='deny-unbound-view-reservation'
            )
        self.assertEqual(self.counts(), tallies)

    async def test_protected_source_edit_after_real_call_reservation_rolls_back_all_new_ownership(
        self,
    ):
        trials, meta_info = self.bound()
        req, tallies = self.live_request(meta_info), self.counts()
        hold = trials.ledger.reserve

        def skew(*args, **kwargs):
            outcome = hold(*args, **kwargs)
            self.f.f.f.skill.write_bytes(
                self.f.f.f.skill.read_bytes() + b'\nUnreviewed owner edit during reservation.\n'
            )
            return outcome

        with (
            patch.object(trials.ledger, 'reserve', side_effect=skew),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            trials.reserve(self.owner, req, event_key='deny-view-drift-during-ledger-reserve')
        self.assertEqual(self.counts(), tallies)
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute('SELECT count(*) FROM improvement_view_trial_links').fetchone()[0],
                0,
            )

    async def test_view_materialization_rejects_wrong_context_before_plaintext(self):
        trials, meta_info = self.bound()
        req = self.live_request(meta_info)
        reserved = trials.reserve(self.owner, req, event_key='view-reserve-materialization-closed')
        asserted = trials.claim(
            self.owner, reserved['trial_id'], expected_generation=reserved['generation']
        )
        context = self.host.context_loader(self.owner, req)
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Wrong context cannot decrypt'),
            ),
            self.assertRaisesRegex(IM.ConflictError, 'trial_context_drift'),
        ):
            trials.materialize(
                self.owner,
                reserved['trial_id'],
                expected_generation=asserted['generation'],
                lease_token=asserted['lease_token'],
                baseline_context=context | {'content': 'Wrong context'},
            )
        with closing(self.assets.store._conn()) as conn:
            tryout = conn.execute(
                'SELECT * FROM improvement_trial_attempts WHERE trial_id=?', (reserved['trial_id'],)
            ).fetchone()
        self.assertIsNone(tryout['engine_at'])
        self.assertIsNone(tryout['workspace_json'])

    async def test_wrong_view_descriptor_denies_before_plaintext_or_call(self):
        trials, meta_info = self.bound()
        req, tallies = self.live_request(meta_info), self.counts()
        req['view']['view_hash'] = '0' * 64
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Wrong descriptor cannot decrypt'),
            ),
            self.assertRaisesRegex(IM.ConflictError, 'comparison_view_request_changed'),
        ):
            trials.reserve(self.owner, req, event_key='deny-wrong-descriptor-before-private-read')
        self.assertEqual(self.counts(), tallies)

    async def test_source_edit_after_actual_history_blob_proof_denies_before_reservation(self):
        import improvement_view_lineage as lineage

        trials, meta_info = self.bound()
        req, tallies = self.live_request(meta_info), self.counts()
        read = lineage.load_view_lineage

        def skew(*args, **kwargs):
            outcome = read(*args, **kwargs)
            self.f.f.f.skill.write_bytes(
                self.f.f.f.skill.read_bytes() + b'\nOwner edit after actual history read.\n'
            )
            return outcome

        with (
            patch.object(lineage, 'load_view_lineage', side_effect=skew),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            trials.reserve(self.owner, req, event_key='deny-view-edit-after-history-proof')
        self.assertEqual(self.counts(), tallies)


class NativeFootprintTests(unittest.TestCase):
    def test_old_308_registration_does_not_qualify_reachable_v4(self):
        from improvement_claude import PROFILE_SOURCES, PROFILE_VERSION, profile_hash
        from improvement_native_qualifications import profile_qualification

        pin = {
            'cli_version': '2.1.308',
            'cli_hash': 'c9796ba22a9221586b36371b36f5b66198d66eb4badf6a4cf4a5f7b07becea53',
            'sdk_version': '0.2.116',
            'profile_version': PROFILE_VERSION,
            'profile_hash': '9dcf718470e70957d07454bb8b50fbde79575a3b23d8c06e24cc9b749051116b',
        }
        self.assertIsNotNone(profile_qualification(pin, 'win32'))
        self.assertNotEqual(profile_hash(), pin['profile_hash'])
        self.assertIsNone(profile_qualification(pin | {'profile_hash': profile_hash()}, 'win32'))
        self.assertTrue(
            {
                'improvement_trials.py',
                'improvement_trial_host.py',
                'improvement_views.py',
                'improvement_view_sources.py',
                'improvement_view_history.py',
                'improvement_view_lineage.py',
                'improvement_view_trial_protocol.py',
                'improvement_view_protocol.py',
                'improvement_comparison_schedule.py',
                'improvement_view_admission.py',
                'improvement_view_materialization.py',
            }
            <= set(PROFILE_SOURCES)
        )


if __name__ == '__main__':
    unittest.main()
