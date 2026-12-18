"""Holdout aliases declared in the real case store keep the improver away from view tuning.

If the owner later files a qualification or regression case that shares a tuning case's source
fingerprint under a new name, no current effective view may use it, while history stays readable.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from unittest.mock import patch

from improvement_cases import CaseStore
import test_improvement_view_sources as sources
import test_improvement_view_reservations as reservations

HOLDOUT_ALIAS = 'improver_holdout_alias'


class ViewHoldoutTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    # Borrowed from the reservations tests, which call each other by these names.
    request = reservations.ViewReservationTests.request
    load = reservations.ViewReservationTests.load
    bound = reservations.ViewReservationTests.bound
    live_request = reservations.ViewReservationTests.live_request

    def _first_tuning_case(self):
        with closing(self.assets.store._conn()) as conn:
            experiment = json.loads(
                conn.execute(
                    'SELECT definition_json FROM improvement_experiments WHERE id=? AND brain_id=?',
                    (self.comparison['experiment_id'], self.owner.brain_id),
                ).fetchone()[0]
            )
            return json.loads(
                conn.execute(
                    'SELECT case_json FROM improvement_cases WHERE case_set_id=? AND brain_id=? '
                    "AND split='tuning' ORDER BY id LIMIT 1",
                    (experiment['case_set_id'], self.owner.brain_id),
                ).fetchone()[0]
            )

    def _declare_holdout_alias(self, split):
        """File a renamed copy of a tuning case under `split` through the real owner API.

        The new id and family differ, yet the snapshots are the same, so the true source
        fingerprint is shared. No future final trial, claim or report is invented.
        """
        tuning_case = self._first_tuning_case()
        alias = {
            'id': 'renamed-' + split,
            'family_key': 'renamed-family-' + split,
            'split': split,
            'task': 'Isolated owner-declared holdout alias.',
            'snapshot_ids': tuning_case['snapshot_ids'],
            'answer': {'value': 'independent owner check'},
            'evaluator_refs': [],
        }
        return CaseStore(self.assets).put_case_set(
            self.owner, [alias], 190, event_key='owner-declare-view-holdout-' + split
        )

    def _forbid_decrypt(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def _assert_freeze_refused(self, split):
        views = self.views_service()
        counts_before = self.counts()
        generation_before = self.generation()
        self._declare_holdout_alias(split)
        with (
            self._forbid_decrypt('Holdout alias must reject before plaintext'),
            self.assertRaisesRegex(PermissionError, HOLDOUT_ALIAS),
        ):
            self.freeze(views, key='deny-view-holdout-publication-' + split)
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.generation(), generation_before)

    async def test_new_view_publication_rejects_global_qualification_alias_before_plaintext(self):
        self._assert_freeze_refused('qualification')

    async def test_new_view_publication_rejects_global_regression_alias_before_plaintext(self):
        self._assert_freeze_refused('regression')

    async def test_later_holdout_declaration_blocks_frozen_view_runtime_without_invalidating_cold_history(
        self,
    ):
        trials, metadata = self.bound()
        request = self.live_request(metadata)
        counts_before = self.counts()
        views = self.host._views
        history = views.read_existing(self.owner, self.comparison['id'])
        self._declare_holdout_alias('regression')
        # The alias check runs on SQL metadata alone, so nothing gets decrypted.
        with self._forbid_decrypt('Current alias guard is SQL only'):
            with self.assertRaisesRegex(PermissionError, HOLDOUT_ALIAS):
                views.load_current(self.owner, self.comparison['id'], 'baseline')
            with self.assertRaisesRegex(PermissionError, HOLDOUT_ALIAS):
                trials.reserve(self.owner, request, event_key='deny-frozen-view-holdout-runtime')
            self.assertEqual(views.read_existing(self.owner, self.comparison['id']), history)
        self.assertEqual(self.counts(), counts_before)


if __name__ == '__main__':
    unittest.main()
